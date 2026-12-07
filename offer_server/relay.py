"""Strict OpenAI-compatible relay client with SSE, transcription and embeddings."""

import base64
import ipaddress
import json
import re
import socket
import uuid
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .errors import APIError

MIB = 1024 * 1024
MAX_RESPONSE = 8 * MIB
MAX_SSE_LINE = MIB
MAX_AUDIO = 12 * MIB
RELAY_TIMEOUT = 100
IMAGE_PREFIXES = {
    "data:image/png;base64,": "png", "data:image/jpeg;base64,": "jpeg",
    "data:image/webp;base64,": "webp", "data:image/gif;base64,": "gif",
}


@dataclass(frozen=True)
class RelayConfig:
    parsed: object
    key: str
    local: bool


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def clean_string(value, max_length, label, *, required=True):
    if not isinstance(value, str):
        raise APIError(400, f"{label}格式无效。", "invalid_config")
    value = value.strip()
    if (required and not value) or len(value) > max_length:
        raise APIError(400, f"请检查{label}。", "invalid_config")
    return value


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def config_from(settings):
    if not isinstance(settings, dict):
        raise APIError(400, "模型配置格式无效。", "invalid_config")
    base = clean_string(settings.get("baseUrl", ""), 2048, " API 地址")
    key = clean_string(settings.get("apiKey", ""), 4096, " API Key", required=False)
    if any(not 33 <= ord(char) <= 126 for char in key):
        raise APIError(400, "API Key 含有无效字符。", "invalid_config")
    if any(char.isspace() or ord(char) < 32 for char in base):
        raise APIError(400, "API 地址中含有无效字符。", "invalid_config")
    try:
        parsed = urlsplit(base)
        host = parsed.hostname
        parsed.port
    except ValueError:
        raise APIError(400, "API 地址格式无效。", "invalid_config") from None
    if (not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or "\\" in base):
        raise APIError(400, "请输入 API 基础地址或完整接口地址。", "invalid_config")
    local = is_loopback(host)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise APIError(400, "远程 API 地址需要 HTTPS，本机地址可以使用 HTTP。", "invalid_config")
    if not key and not local:
        raise APIError(400, "请输入中转站 API Key。", "invalid_config")
    return RelayConfig(parsed, key, local)


def endpoint(parsed, operation):
    path = parsed.path.rstrip("/")
    for suffix in ("/chat/completions", "/audio/transcriptions", "/embeddings"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parsed.scheme, parsed.netloc, (path or "/v1") + "/" + operation, "", ""))


def json_bytes(payload):
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def relay_error(status):
    if status in (301, 302, 303, 307, 308):
        return APIError(502, "API 地址发生跳转，请填写跳转后的正式地址。", "relay_redirect")
    if status in (401, 403):
        return APIError(status, "中转站拒绝请求，请检查 API Key 及模型权限。", "relay_auth")
    if status == 404:
        return APIError(404, "中转站未找到接口或模型，请检查地址和模型名。", "relay_not_found")
    if status == 429:
        return APIError(429, "中转站限流或额度不足，请检查余额或稍后重试。", "relay_rate_limit")
    if status in (400, 415, 422):
        return APIError(status, "中转站拒绝请求，请检查模型或请求内容是否受支持。", "relay_rejected")
    return APIError(502, f"中转站请求失败（HTTP {status}）。", "relay_error")


def open_relay(config, operation, data, content_type="application/json", accept="application/json"):
    target = endpoint(config.parsed, operation)
    headers = {"Content-Type": content_type, "Accept": accept, "User-Agent": "OfferPilot/2.0"}
    if config.key:
        headers["Authorization"] = "Bearer " + config.key
    request = Request(target, data=data, headers=headers, method="POST")
    handlers = [NoRedirects()]
    if config.local:
        handlers.append(ProxyHandler({}))
    try:
        return build_opener(*handlers).open(request, timeout=RELAY_TIMEOUT)
    except HTTPError:
        raise
    except (TimeoutError, socket.timeout):
        raise APIError(504, "等待中转站响应超时，请稍后重试。", "relay_timeout") from None
    except (URLError, OSError, ValueError, UnicodeError):
        raise APIError(502, "无法连接中转站，请检查地址、网络和证书。", "relay_unreachable") from None


def relay_json(response):
    data = response.read(MAX_RESPONSE + 1)
    if len(data) > MAX_RESPONSE:
        raise APIError(502, "中转站返回内容过大。", "relay_response_too_large")
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError):
        raise APIError(502, "中转站返回了无法解析的内容。", "relay_invalid_response") from None
    if not isinstance(payload, dict) or payload.get("error"):
        raise APIError(502, "中转站返回了错误，请检查模型配置。", "relay_invalid_response")
    return payload


def event_data(stream):
    parts, size = [], 0
    while True:
        line = stream.readline(MAX_SSE_LINE + 1)
        if len(line) > MAX_SSE_LINE:
            raise APIError(502, "中转站流式消息过大。", "relay_response_too_large")
        if not line:
            if parts:
                yield b"\n".join(parts)
            return
        line = line.rstrip(b"\r\n")
        if not line:
            if parts:
                yield b"\n".join(parts)
                parts, size = [], 0
        elif line.startswith(b"data:"):
            size += len(line)
            if size > MAX_SSE_LINE:
                raise APIError(502, "中转站流式消息过大。", "relay_response_too_large")
            parts.append(line[5:].lstrip(b" "))


def completion_text(payload, streaming):
    if not isinstance(payload, dict):
        return ""
    if payload.get("error"):
        raise APIError(502, "中转站返回了错误，请检查模型配置。", "relay_invalid_response")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    choice = choices[0]
    key = "delta" if streaming else "message"
    content = choice.get(key)
    if isinstance(content, dict):
        content = content.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(item["text"] for item in content
                       if isinstance(item, dict) and isinstance(item.get("text"), str))
    return choice.get("text", "") if isinstance(choice.get("text"), str) else ""


def text_chunks(response):
    if response.headers.get_content_type() != "text/event-stream":
        chunk = completion_text(relay_json(response), streaming=False)
        if chunk:
            yield chunk
        return
    stream_size = 0
    for data in event_data(response):
        stream_size += len(data)
        if stream_size > MAX_RESPONSE:
            raise APIError(502, "中转站返回内容过大。", "relay_response_too_large")
        if data.strip() == b"[DONE]":
            return
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            raise APIError(502, "中转站返回了无法解析的流式消息。", "relay_invalid_response") from None
        chunk = completion_text(payload, streaming=True)
        if chunk:
            yield chunk


def validate_image_url(url):
    if not isinstance(url, str):
        raise APIError(400, "题图格式无效。", "invalid_image")
    prefix = next((item for item in IMAGE_PREFIXES if url.startswith(item)), None)
    if not prefix:
        raise APIError(400, "仅支持 PNG、JPG、WebP 或 GIF 题图。", "invalid_image")
    try:
        raw = base64.b64decode(url[len(prefix):], validate=True)
    except (ValueError, UnicodeError):
        raise APIError(400, "题图 Base64 内容无效。", "invalid_image") from None
    if not raw or len(raw) > 6 * MIB:
        raise APIError(400, "单张题图需小于 6 MiB。", "invalid_image")
    signatures = {
        "png": raw.startswith(b"\x89PNG\r\n\x1a\n"),
        "jpeg": raw.startswith(b"\xff\xd8\xff"),
        "webp": raw.startswith(b"RIFF") and raw[8:12] == b"WEBP",
        "gif": raw.startswith((b"GIF87a", b"GIF89a")),
    }
    if not signatures[IMAGE_PREFIXES[prefix]]:
        raise APIError(400, "题图内容与声明格式不一致。", "invalid_image")
    return url


def validated_messages(messages):
    if not isinstance(messages, list) or not 1 <= len(messages) <= 64:
        raise APIError(400, "会话需包含 1–64 条模型消息。", "invalid_messages")
    parsed = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("system", "user", "assistant"):
            raise APIError(400, "消息角色格式不受支持。", "invalid_messages")
        role, content = message["role"], message.get("content")
        if isinstance(content, str):
            if len(content) > 120_000:
                raise APIError(400, "单条消息过长，请缩短后重试。", "message_too_large")
            parsed.append({"role": role, "content": content})
            continue
        if role != "user" or not isinstance(content, list) or not 1 <= len(content) <= 8:
            raise APIError(400, "消息内容格式不受支持。", "invalid_messages")
        parts, image_count = [], 0
        for part in content:
            if not isinstance(part, dict):
                raise APIError(400, "消息内容格式不受支持。", "invalid_messages")
            if part.get("type") == "text" and isinstance(part.get("text"), str) and len(part["text"]) <= 120_000:
                parts.append({"type": "text", "text": part["text"]})
            elif part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
                image_count += 1
                if image_count > 6:
                    raise APIError(400, "每次最多提交 6 张题图。", "too_many_images")
                url = validate_image_url(part["image_url"].get("url"))
                parts.append({"type": "image_url", "image_url": {"url": url}})
            else:
                raise APIError(400, "消息内容格式不受支持。", "invalid_messages")
        parsed.append({"role": role, "content": parts})
    return parsed


def chat_response(config, model, messages):
    payload = {"model": clean_string(model, 256, "模型名称"), "messages": messages, "stream": True}
    try:
        return open_relay(config, "chat/completions", json_bytes(payload),
                          accept="text/event-stream, application/json")
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if status not in (400, 415, 422, 501):
            raise relay_error(status) from None
    payload["stream"] = False
    return open_relay(config, "chat/completions", json_bytes(payload))


def test_connection(config, model):
    payload = {"model": clean_string(model, 256, "模型名称"), "stream": False,
               "messages": [{"role": "user", "content": "Reply only with OK."}]}
    with open_relay(config, "chat/completions", json_bytes(payload)) as response:
        if not any(text_chunks(response)):
            raise APIError(502, "模型未返回文本，请确认选择的是聊天模型。", "empty_model_response")


def transcribe(config, model, audio, filename, language="zh"):
    if not audio or len(audio) > MAX_AUDIO:
        raise APIError(413, "单个音频分片需小于 12 MiB。", "audio_too_large")
    extension = Path(filename).suffix.lower()
    allowed = {".flac": "audio/flac", ".mp3": "audio/mpeg", ".mp4": "audio/mp4",
               ".mpeg": "audio/mpeg", ".mpga": "audio/mpeg", ".m4a": "audio/mp4",
               ".ogg": "audio/ogg", ".wav": "audio/wav", ".webm": "audio/webm"}
    if extension not in allowed:
        raise APIError(400, "音频格式不受支持。", "invalid_audio")
    if language and not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z]{2,8})?", language):
        raise APIError(400, "语言代码无效。", "invalid_language")
    boundary = ("offerpilot" + uuid.uuid4().hex).encode("ascii")
    marker = b"--" + boundary + b"\r\n"
    fields = {"model": clean_string(model, 256, "语音模型"), "response_format": "json"}
    if language:
        fields["language"] = language
    blocks = []
    for name, value in fields.items():
        blocks.extend((marker, f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                       value.encode("utf-8"), b"\r\n"))
    header = (f'Content-Disposition: form-data; name="file"; filename="segment{extension}"\r\n'
              f"Content-Type: {allowed[extension]}\r\n\r\n").encode("ascii")
    blocks.extend((marker, header, audio, b"\r\n--", boundary, b"--\r\n"))
    with open_relay(config, "audio/transcriptions", b"".join(blocks),
                    "multipart/form-data; boundary=" + boundary.decode("ascii")) as response:
        text = relay_json(response).get("text")
    if not isinstance(text, str):
        raise APIError(502, "转写模型未返回文本。", "invalid_transcription")
    return text.strip()


def embeddings(config, model, texts):
    if not texts or len(texts) > 64:
        raise APIError(400, "向量请求需包含 1–64 个文本分片。", "invalid_embedding_request")
    payload = {"model": clean_string(model, 256, "向量模型"), "input": texts}
    with open_relay(config, "embeddings", json_bytes(payload)) as response:
        result = relay_json(response).get("data")
    if not isinstance(result, list):
        raise APIError(502, "向量接口返回格式不兼容。", "invalid_embedding_response")
    vectors = {}
    for item in result:
        if isinstance(item, dict) and isinstance(item.get("index"), int) and isinstance(item.get("embedding"), list):
            vectors[item["index"]] = item["embedding"]
    if len(vectors) != len(texts):
        raise APIError(502, "向量接口未返回完整结果。", "invalid_embedding_response")
    return [vectors[index] for index in range(len(texts))]


def parse_multipart(content_type, body, max_file_size=MAX_AUDIO):
    if any(char in content_type for char in "\r\n"):
        raise APIError(400, "上传格式无效。", "invalid_multipart")
    raw = b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    mime = BytesParser(policy=policy.default).parsebytes(raw)
    if not mime.is_multipart() or mime.defects:
        raise APIError(400, "上传格式无效。", "invalid_multipart")
    fields, files = {}, {}
    for part in mime.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes) or not name:
            raise APIError(400, "上传格式无效。", "invalid_multipart")
        filename = part.get_filename()
        if filename is not None:
            if name in files or len(payload) > max_file_size:
                raise APIError(413, "上传文件过大或重复。", "upload_too_large")
            files[name] = (payload, Path(filename).name, part.get_content_type())
        else:
            if name in fields or len(payload) > 16_384:
                raise APIError(400, "上传字段无效。", "invalid_multipart")
            try:
                fields[name] = payload.decode("utf-8")
            except UnicodeError:
                raise APIError(400, "上传字段编码无效。", "invalid_multipart") from None
    return fields, files
