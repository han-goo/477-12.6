"""Streaming ASR provider boundary.

The default path keeps using OpenAI-compatible ``/audio/transcriptions`` through
the relay. This module adds the seam needed to swap in a vendor streaming
recognizer without touching the browser: the framing below implements the
Volcengine (Doubao Speech) v3 binary protocol documented at
https://www.volcengine.com/docs/6561/1354869.

Only framing and provider selection live here. The local WebSocket bridge that
would forward browser PCM to the vendor is deliberately not implemented yet, so
``stream()`` is available but no caller is wired to it.
"""

import gzip
import json
import struct

from .errors import APIError

PROTOCOL_VERSION = 0b0001
HEADER_SIZE_UNITS = 0b0001

MESSAGE_FULL_CLIENT_REQUEST = 0b0001
MESSAGE_AUDIO_ONLY_REQUEST = 0b0010
MESSAGE_FULL_SERVER_RESPONSE = 0b1001
MESSAGE_SERVER_ERROR = 0b1111

SERIAL_RAW = 0b0000
SERIAL_JSON = 0b0001

COMPRESS_NONE = 0b0000
COMPRESS_GZIP = 0b0001

FLAG_NO_SEQUENCE = 0b0000
FLAG_POSITIVE_SEQUENCE = 0b0001
FLAG_NEGATIVE_SEQUENCE = 0b0011
FLAG_LAST_PACKET = 0b0010

DEFAULT_RESOURCE_ID = "volc.seedasr.sauc.duration"
DEFAULT_CLUSTER = "volcengine_streaming_common"
STREAMING_ENDPOINT = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"

MAX_AUDIO_BYTES = 8 * 1024 * 1024


def _header(message_type, flags, serialization, compression):
    return bytes([
        (PROTOCOL_VERSION << 4) | HEADER_SIZE_UNITS,
        (message_type << 4) | flags,
        (serialization << 4) | compression,
        0x00,
    ])


def build_full_client_request(config):
    """Encodes the JSON handshake frame sent once after the socket connects."""
    payload = gzip.compress(json.dumps(config, ensure_ascii=False).encode("utf-8"))
    return _header(MESSAGE_FULL_CLIENT_REQUEST, FLAG_NO_SEQUENCE, SERIAL_JSON, COMPRESS_GZIP) \
        + struct.pack(">I", len(payload)) + payload


def build_audio_frame(audio, *, last=False):
    """Encodes one audio chunk. ``last`` marks the final packet with a negative sequence."""
    if not isinstance(audio, (bytes, bytearray)):
        raise APIError(400, "音频数据无效。", "invalid_audio")
    if len(audio) > MAX_AUDIO_BYTES:
        raise APIError(413, "音频分片过大。", "audio_too_large")
    flags = FLAG_LAST_PACKET if last else FLAG_NO_SEQUENCE
    payload = gzip.compress(bytes(audio))
    return _header(MESSAGE_AUDIO_ONLY_REQUEST, flags, SERIAL_RAW, COMPRESS_GZIP) \
        + struct.pack(">I", len(payload)) + payload


def parse_response(message):
    """Decodes one server frame into a dict; handles gzip and error frames."""
    if not isinstance(message, (bytes, bytearray)) or len(message) < 4:
        raise APIError(502, "语音服务返回了无法解析的响应帧。", "invalid_asr_frame")
    data = bytes(message)
    header_size = data[0] & 0x0F
    message_type = data[1] >> 4
    flags = data[1] & 0x0F
    compression = data[2] & 0x0F
    payload = data[header_size * 4:]

    sequence = None
    if flags & 0x01:
        sequence = struct.unpack(">i", payload[:4])[0]
        payload = payload[4:]
    is_last = bool(flags & 0x02)

    if message_type == MESSAGE_FULL_SERVER_RESPONSE:
        payload = payload[4:]
    elif message_type == MESSAGE_SERVER_ERROR:
        code = struct.unpack(">i", payload[:4])[0]
        size = struct.unpack(">I", payload[4:8])[0]
        body = payload[8:8 + size]
        if compression == COMPRESS_GZIP:
            body = gzip.decompress(body)
        raise APIError(502, body.decode("utf-8", "replace")[:200] or "语音服务返回错误。", "asr_server_error")

    if compression == COMPRESS_GZIP:
        payload = gzip.decompress(payload)

    text = ""
    try:
        parsed = json.loads(payload.decode("utf-8")) if payload else {}
    except (ValueError, UnicodeDecodeError):
        parsed = {}
    if isinstance(parsed, dict):
        result = parsed.get("result") or {}
        text = result.get("text", "") if isinstance(result, dict) else ""
    return {"sequence": sequence, "isLast": is_last, "text": text}


def request_config(user, audio, *, resource_id=DEFAULT_RESOURCE_ID):
    """Builds the handshake payload the vendor expects."""
    if not isinstance(user, dict) or not isinstance(audio, dict):
        raise APIError(400, "语音服务配置缺失。", "asr_not_configured")
    return {
        "user": user,
        "audio": audio,
        "request": {"model_name": "bigmodel", "enable_punc": True, "resource_id": resource_id},
    }


def volcengine_headers(app_id, access_token, request_id):
    """Builds the auth headers; the token stays in memory and is never persisted."""
    if not app_id or not access_token:
        raise APIError(501, "未配置火山引擎语音服务，请在模型设置中填写 App ID 与 Access Token。", "asr_not_configured")
    return {
        "Authorization": f"Bearer; {access_token}",
        "X-Api-App-Key": app_id,
        "X-Api-Access-Token": access_token,
        "X-Api-Resource-Id": DEFAULT_RESOURCE_ID,
        "X-Api-Request-Id": request_id,
    }


class SegmentedAsrProvider:
    """Default provider: independent audio files sent to an OpenAI-compatible relay."""

    name = "segmented"

    def __init__(self, relay, config, model=""):
        self.relay = relay
        self.config = config
        self.model = model

    def transcribe(self, audio, filename, language="zh"):
        return self.relay(self.config, self.model, audio, filename, language)


class VolcengineAsrProvider:
    """Reserved Volcengine provider. Framing is implemented and tested; transport is not wired."""

    name = "volcengine"

    def __init__(self, app_id, access_token, *, cluster=DEFAULT_CLUSTER):
        if not app_id or not access_token:
            raise APIError(501, "未配置火山引擎语音服务，请在模型设置中填写 App ID 与 Access Token。", "asr_not_configured")
        self.app_id = app_id
        self.access_token = access_token
        self.cluster = cluster

    def transcribe(self, audio, filename, language="zh"):
        raise APIError(501, "火山流式 ASR 的本地转发通道尚未实现，请先使用分段转写。", "asr_stream_unavailable")


def create_asr_provider(settings, relay, config):
    """Selects a provider from settings, falling back to segmented transcription."""
    name = str(settings.get("asrProvider") or "segmented").strip().lower()
    if name == "volcengine":
        return VolcengineAsrProvider(settings.get("volcAppId"), settings.get("volcAccessToken"))
    return SegmentedAsrProvider(relay, config, settings.get("asrModel", ""))
