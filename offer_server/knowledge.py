"""Document ingestion and local hybrid retrieval with source citations."""

import io
import json
import math
import re
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

from .errors import APIError
from .relay import embeddings

MAX_DOCUMENT = 20 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
SUPPORTED = {".txt", ".md", ".csv", ".log", ".pdf", ".docx", ".xlsx", ".pptx", ".xmind"}


def _limited_text(text):
    text = text.replace("\x00", "").strip()
    if not text:
        raise APIError(400, "文档中没有可检索的文字；扫描件请先完成 OCR。", "empty_document")
    if len(text) > MAX_TEXT_CHARS:
        raise APIError(413, "文档解析后的文字超过 200 万字符，请拆分上传。", "document_too_large")
    return text


def extract_text(filename, payload):
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED:
        raise APIError(415, "支持 TXT、Markdown、CSV、PDF、Word、Excel、PPT 和 XMind。", "unsupported_document")
    if not payload or len(payload) > MAX_DOCUMENT:
        raise APIError(413, "单份资料需小于 20 MiB。", "document_too_large")
    try:
        if suffix in (".txt", ".md", ".csv", ".log"):
            return _limited_text(payload.decode("utf-8-sig"))
        if suffix == ".pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                raise APIError(501, "PDF 解析依赖未安装，请运行 start.cmd 完成环境安装。", "parser_missing") from None
            reader = PdfReader(io.BytesIO(payload))
            if len(reader.pages) > 300:
                raise APIError(413, "PDF 页数不能超过 300 页。", "document_too_large")
            return _limited_text("\n\n".join((page.extract_text() or "") for page in reader.pages))
        if suffix == ".docx":
            try:
                from docx import Document
            except ImportError:
                raise APIError(501, "Word 解析依赖未安装，请运行 start.cmd 完成环境安装。", "parser_missing") from None
            document = Document(io.BytesIO(payload))
            paragraphs = [paragraph.text for paragraph in document.paragraphs]
            for table in document.tables:
                paragraphs.extend(" | ".join(cell.text for cell in row.cells) for row in table.rows)
            return _limited_text("\n".join(paragraphs))
        if suffix == ".xlsx":
            try:
                from openpyxl import load_workbook
            except ImportError:
                raise APIError(501, "Excel 解析依赖未安装，请运行 start.cmd 完成环境安装。", "parser_missing") from None
            workbook = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
            lines, char_count, stopped = [], 0, False
            for sheet in workbook.worksheets:
                lines.append("【工作表】" + sheet.title)
                for row in sheet.iter_rows(values_only=True):
                    values = [str(value) for value in row if value is not None]
                    if values:
                        line = " | ".join(values)
                        lines.append(line)
                        char_count += len(line)
                    if char_count > MAX_TEXT_CHARS:
                        stopped = True
                        break
                if stopped:
                    break
            workbook.close()
            return _limited_text("\n".join(lines))
        if suffix == ".pptx":
            try:
                from pptx import Presentation
            except ImportError:
                raise APIError(501, "PPT 解析依赖未安装，请运行 start.cmd 完成环境安装。", "parser_missing") from None
            presentation = Presentation(io.BytesIO(payload))
            lines = []
            for index, slide in enumerate(presentation.slides, 1):
                lines.append(f"【第 {index} 页】")
                lines.extend(shape.text for shape in slide.shapes if hasattr(shape, "text") and shape.text)
            return _limited_text("\n".join(lines))
        return _extract_xmind(payload)
    except APIError:
        raise
    except (ValueError, OSError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        raise APIError(400, "文档解析失败，请确认文件未损坏且未加密。", "document_parse_failed") from exc


def _extract_xmind(payload):
    titles = []
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if "content.json" in archive.namelist():
            raw = archive.read("content.json", pwd=None)
            if len(raw) > 10 * 1024 * 1024:
                raise APIError(413, "XMind 内容过大。", "document_too_large")
            data = json.loads(raw)
            def visit(value):
                if isinstance(value, dict):
                    for key, item in value.items():
                        if key in ("title", "text") and isinstance(item, str):
                            titles.append(item)
                        elif key not in ("image", "resourceReferences"):
                            visit(item)
                elif isinstance(value, list):
                    for item in value:
                        visit(item)
            visit(data)
        elif "content.xml" in archive.namelist():
            raw = archive.read("content.xml", pwd=None)
            if len(raw) > 10 * 1024 * 1024:
                raise APIError(413, "XMind 内容过大。", "document_too_large")
            root = ElementTree.fromstring(raw)
            titles.extend(element.text for element in root.iter()
                          if element.tag.endswith("title") and element.text)
    return _limited_text("\n".join(titles))


def chunk_text(text, target=1100, overlap=140):
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks, current = [], ""
    def flush():
        nonlocal current
        if current.strip():
            chunks.append(current.strip())
        current = current[-overlap:] if overlap and current else ""
    for paragraph in paragraphs:
        while len(paragraph) > target * 1.5:
            if current:
                flush()
            chunks.append(paragraph[:target])
            paragraph = paragraph[target - overlap:]
        if len(current) + len(paragraph) + 2 > target and current:
            flush()
        current += ("\n\n" if current else "") + paragraph
    if current.strip():
        chunks.append(current.strip())
    if len(chunks) > 2500:
        raise APIError(413, "文档分片过多，请拆分后上传。", "document_too_large")
    return chunks


def prepare_chunks(text, config=None, embedding_model=""):
    pieces = chunk_text(text)
    vectors, warning = None, ""
    if config and embedding_model:
        try:
            vectors = []
            for start in range(0, len(pieces), 32):
                vectors.extend(embeddings(config, embedding_model, pieces[start:start + 32]))
        except APIError as exc:
            warning = "向量索引未建立，已自动保留本地关键词检索：" + str(exc)
    return [{"text": text, "embedding": vectors[index] if vectors else None}
            for index, text in enumerate(pieces)], warning


def tokens(text):
    words = re.findall(r"[a-zA-Z0-9_+#.]{2,}|[\u4e00-\u9fff]+", text.lower())
    result = []
    for word in words:
        if re.fullmatch(r"[\u4e00-\u9fff]+", word):
            result.extend(word[index:index + 2] for index in range(len(word) - 1))
            if len(word) == 1:
                result.append(word)
        else:
            result.append(word)
    return result


def cosine(left, right):
    if not left or not right or len(left) != len(right):
        return 0.0
    try:
        dot = sum(float(a) * float(b) for a, b in zip(left, right))
        left_norm = math.sqrt(sum(float(a) ** 2 for a in left))
        right_norm = math.sqrt(sum(float(b) ** 2 for b in right))
        return dot / (left_norm * right_norm) if left_norm and right_norm else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def retrieve(db, user_id, query, config=None, embedding_model="", limit=5):
    chunks = db.chunks_for_user(user_id)
    if not chunks or not query.strip():
        return [], ""
    query_tokens = Counter(tokens(query))
    if not query_tokens:
        return [], ""
    document_frequency = Counter()
    chunk_tokens = []
    for chunk in chunks:
        counts = Counter(tokens(chunk["text"]))
        chunk_tokens.append(counts)
        document_frequency.update(counts.keys())
    total = len(chunks)
    lexical_scores = []
    for chunk, counts in zip(chunks, chunk_tokens):
        length_norm = 1 + sum(counts.values()) / 500
        score = 0.0
        for token, query_count in query_tokens.items():
            if counts[token]:
                inverse_frequency = math.log(1 + (total - document_frequency[token] + 0.5) /
                                           (document_frequency[token] + 0.5))
                score += query_count * (1 + math.log(counts[token])) * inverse_frequency / length_norm
        lexical_scores.append(score)
    vector_scores = [0.0] * len(chunks)
    warning = ""
    if config and embedding_model and any(chunk["embedding"] for chunk in chunks):
        try:
            query_vector = embeddings(config, embedding_model, [query[:8000]])[0]
            vector_scores = [max(0.0, cosine(query_vector, chunk["embedding"])) for chunk in chunks]
        except APIError:
            warning = "本次向量检索不可用，已使用本地关键词检索。"
    max_lexical = max(lexical_scores, default=0) or 1
    ranked = []
    for index, chunk in enumerate(chunks):
        lexical = lexical_scores[index] / max_lexical
        vector = vector_scores[index]
        score = (0.65 * vector + 0.35 * lexical) if vector else lexical
        if score > 0:
            ranked.append((score, chunk))
    ranked.sort(key=lambda item: item[0], reverse=True)
    sources = []
    for rank, (score, chunk) in enumerate(ranked[:limit], 1):
        sources.append({"rank": rank, "chunkId": chunk["id"], "documentId": chunk["documentId"],
                        "documentName": chunk["documentName"], "ordinal": chunk["ordinal"] + 1,
                        "score": round(score, 4), "text": chunk["text"][:2400],
                        "excerpt": chunk["text"][:280]})
    return sources, warning


def knowledge_system_message(sources):
    if not sources:
        return None
    blocks = []
    for source in sources:
        blocks.append(f"[资料{source['rank']}] {source['documentName']} · 第 {source['ordinal']} 段\n{source['text']}")
    return {
        "role": "system",
        "content": "以下是从用户知识库检索出的资料。仅在相关时使用，不得编造资料中没有的经历。"
                   "使用资料时在对应句末标注 [资料1] 这样的引用编号；通用知识不需要引用。\n\n" + "\n\n".join(blocks),
    }
