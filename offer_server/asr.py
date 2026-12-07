"""Streaming ASR provider boundary.

The default path keeps using OpenAI-compatible ``/audio/transcriptions`` through
the relay. Selecting the Volcengine provider instead opens a streaming WebSocket
to the vendor, forwards the captured audio as v3 binary frames and returns the
final transcript. Frames follow the Volcengine (Doubao Speech) v3 binary protocol
documented at https://www.volcengine.com/docs/6561/1354869.

Uploaded browser blobs are decoded to 16 kHz mono PCM through ffmpeg, so the
browser keeps its existing upload flow and no change is required there.
"""

import asyncio
import gzip
import json
import struct
import subprocess
import uuid

from .errors import APIError

try:  # Optional at import time so framing tests run on machines without websockets.
    import websockets
except ImportError:  # pragma: no cover - exercised only in minimal environments
    websockets = None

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


def merge_stream_text(previous, incoming):
    """Merges vendor streaming text, tolerating cumulative or per-segment payloads."""
    if not incoming:
        return previous
    if not previous:
        return incoming
    if incoming.startswith(previous) or previous.endswith(incoming):
        return incoming if len(incoming) >= len(previous) else previous
    return previous + incoming


def decode_to_pcm(audio):
    """Decodes an uploaded audio blob to 16 kHz mono 16-bit PCM through ffmpeg."""
    command = ["ffmpeg", "-nostdin", "-v", "error", "-i", "pipe:0",
               "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "pipe:1"]
    try:
        finished = subprocess.run(command, input=audio, capture_output=True, timeout=60)
    except FileNotFoundError:
        raise APIError(501, "未找到 ffmpeg，无法解码录音；请安装 ffmpeg 或改用分段转写。",
                       "ffmpeg_missing") from None
    except subprocess.TimeoutExpired:
        raise APIError(504, "录音解码超时，请缩短分片后重试。", "decode_timeout") from None
    if finished.returncode != 0 or not finished.stdout:
        raise APIError(400, "录音解码失败，请确认录音内容有效。", "decode_failed")
    return finished.stdout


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
    """Streams audio to Volcengine through the local bridge and returns the transcript."""

    name = "volcengine"
    FRAME_BYTES = 6400  # about 200 ms of 16 kHz mono 16-bit audio
    RESPONSE_TIMEOUT = 20
    MAX_RESPONSES = 4000

    def __init__(self, app_id, access_token, *, cluster=DEFAULT_CLUSTER, endpoint=STREAMING_ENDPOINT):
        if not app_id or not access_token:
            raise APIError(501, "未配置火山引擎语音服务，请在模型设置中填写 App ID 与 Access Token。", "asr_not_configured")
        self.app_id = app_id
        self.access_token = access_token
        self.cluster = cluster
        self.endpoint = endpoint

    def _headers(self):
        return volcengine_headers(self.app_id, self.access_token, uuid.uuid4().hex)

    def _config(self):
        return {
            "user": {"uid": "offerpilot"},
            "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
            "request": {"model_name": "bigmodel", "enable_punc": True,
                        "resource_id": DEFAULT_RESOURCE_ID, "cluster": self.cluster},
        }

    def transcribe(self, audio, filename, language="zh"):
        pcm = decode_to_pcm(audio)
        if not pcm:
            return ""
        if len(pcm) > MAX_AUDIO_BYTES * 4:
            raise APIError(413, "录音分片过长，请缩短后重试。", "audio_too_large")
        return asyncio.run(self._stream(pcm))

    async def _stream(self, pcm):
        if websockets is None:
            raise APIError(501, "未安装 websockets 依赖，无法连接语音服务，请运行 start.cmd 安装依赖。",
                           "dependency_missing")

        text, received = "", 0
        try:
            async with websockets.connect(
                self.endpoint, additional_headers=self._headers(), open_timeout=15,
                close_timeout=10, max_size=4 * 1024 * 1024, ping_interval=20, ping_timeout=20,
            ) as socket:
                await socket.send(build_full_client_request(self._config()))
                for start in range(0, len(pcm), self.FRAME_BYTES):
                    last = start + self.FRAME_BYTES >= len(pcm)
                    await socket.send(build_audio_frame(pcm[start:start + self.FRAME_BYTES], last=last))
                while received < self.MAX_RESPONSES:
                    message = await asyncio.wait_for(socket.recv(), timeout=self.RESPONSE_TIMEOUT)
                    received += 1
                    parsed = parse_response(message)
                    text = merge_stream_text(text, parsed["text"])
                    if parsed["isLast"]:
                        break
        except APIError:
            raise
        except asyncio.TimeoutError:
            raise APIError(504, "等待语音服务响应超时，请稍后重试。", "asr_timeout") from None
        except OSError as exc:
            raise APIError(502, "无法连接语音服务，请检查网络、App ID 与 Access Token。", "asr_unreachable") from exc
        except Exception as exc:
            # Vendor handshake and protocol rejections land here; surface them as readable errors.
            detail = _websocket_detail(exc)
            raise APIError(502, detail or "语音服务拒绝了连接，请检查 App ID 与 Access Token。",
                           "asr_rejected") from exc
        return text.strip()


def _websocket_detail(exc):
    """Extracts the vendor HTTP status from a websockets handshake failure."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not status:
        return ""
    if status in (401, 403):
        return f"语音服务拒绝连接（HTTP {status}），请检查 App ID 与 Access Token 是否正确。"
    if status == 404:
        return "语音服务接口地址不可用，请确认已开通对应流式识别资源。"
    return f"语音服务拒绝了连接（HTTP {status}），请检查凭证、资源包与接口权限。"


def create_asr_provider(settings, relay, config):
    """Selects a provider from settings, falling back to segmented transcription."""
    name = str(settings.get("asrProvider") or "segmented").strip().lower()
    if name == "volcengine":
        return VolcengineAsrProvider(settings.get("volcAppId"), settings.get("volcAccessToken"))
    return SegmentedAsrProvider(relay, config, settings.get("asrModel", ""))
