"""Offline OCR for question screenshots.

RapidOCR runs on ONNX Runtime, so recognizing a screenshot never sends the image
to a third party. The extracted text is appended to the model prompt next to the
image itself: the vision model keeps the layout, while the text removes most
character-level mistakes on code, numbers and formulas.

When the dependency is missing the endpoint answers ``ocr_unavailable`` and the
caller keeps sending the image alone, so OCR stays an enhancement rather than a
hard requirement.
"""

import time

from .errors import APIError

MAX_IMAGE_BYTES = 6 * 1024 * 1024
MAX_TEXT_CHARS = 4000
MIN_CONFIDENCE = 0.5

_engine = None
_engine_failed = False


def engine_available():
    """Reports whether the offline OCR engine can be loaded."""
    return _load_engine() is not None


def _load_engine():
    global _engine, _engine_failed
    if _engine is not None:
        return _engine
    if _engine_failed:
        return None
    try:
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR()
    except Exception:
        _engine_failed = True
        return None
    return _engine


def extract_text(payload):
    """Recognizes text in PNG/JPEG image and returns reading-ordered lines."""
    if not isinstance(payload, (bytes, bytearray)):
        raise APIError(400, "题图数据无效。", "invalid_image")
    if not payload:
        raise APIError(400, "题图内容为空。", "invalid_image")
    if len(payload) > MAX_IMAGE_BYTES:
        raise APIError(413, "题图超过 6 MiB，请缩小截图范围。", "image_too_large")

    engine = _load_engine()
    if engine is None:
        raise APIError(501, "离线 OCR 依赖未安装，请运行 start.cmd 完成环境安装。", "ocr_unavailable")

    started = time.perf_counter()
    try:
        result, _ = engine(bytes(payload))
    except APIError:
        raise
    except Exception as exc:
        raise APIError(502, "题图文字识别失败，请换一张更清晰的截图。", "ocr_failed") from exc

    lines = []
    for item in result or []:
        box, text, confidence = item[0], item[1], item[2]
        text = str(text or "").strip()
        if not text or float(confidence or 0) < MIN_CONFIDENCE:
            continue
        ys = [point[1] for point in box]
        xs = [point[0] for point in box]
        lines.append({"top": min(ys), "left": min(xs), "text": text})

    lines.sort(key=lambda line: (round(line["top"] / 12), line["left"]))
    merged, previous_top = [], None
    for line in lines:
        row = round(line["top"] / 12)
        if previous_top == row and merged:
            merged[-1] += " " + line["text"]
        else:
            merged.append(line["text"])
        previous_top = row

    text = "\n".join(merged)[:MAX_TEXT_CHARS]
    return {
        "text": text,
        "lines": len(merged),
        "engine": "rapidocr",
        "elapsedMs": int((time.perf_counter() - started) * 1000),
    }
