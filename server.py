"""Loopback server and OpenAI-compatible relay client for 477-12.6."""

import argparse
import ipaddress
import json
import mimetypes
import re
import socket
import sys
import uuid
import webbrowser
from email import policy
from email.parser import BytesParser
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


WEB = (Path(__file__).resolve().parent / "web").resolve()
MIB = 1024 * 1024
MAX_JSON = 12 * MIB
MAX_AUDIO = 25 * MIB
MAX_RESPONSE = 4 * MIB
MAX_SSE_LINE = MIB
RELAY_TIMEOUT = 90


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def clean_string(value, max_length, label, *, required=True):
    if not isinstance(value, str):
        raise APIError(400, f"{label}格式无效。")
    value = value.strip()
    if (required and not value) or len(value) > max_length:
        raise APIError(400, f"请检查{label}。")
    return value


def config_from(settings):
    base = clean_string(settings.get("baseUrl", ""), 2048, " API 地址")
    model = clean_string(settings.get("model", ""), 256, "模型名称")
    key = clean_string(settings.get("apiKey", ""), 4096, " API Key", required=False)
    if any(not 33 <= ord(char) <= 126 for char in key):
        raise APIError(400, "API Key 含有无效字符。")
    if any(char.isspace() or ord(char) < 32 for char in base):
        raise APIError(400, "API 地址中含有无效字符。")
    try:
        parsed = urlsplit(base)
        host = parsed.hostname
        parsed.port  # Validate the explicit port.
    except ValueError:
        raise APIError(400, "API 地址格式无效。") from None
    if (not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or "\\" in base):
        raise APIError(400, "请输入 API 基础地址或完整接口地址。")
    local = is_loopback(host)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise APIError(400, "远程 API 地址需要 HTTPS。本机 API 地址可以使用 HTTP。")
    if not key and not local:
        raise APIError(400, "请输入中转站 API Key。")
    return parsed, key, model, local


def endpoint(parsed, operation):
    path = parsed.path.rstrip("/")
    for suffix in ("/chat/completions", "/audio/transcriptions"):
        if path.endswith(suffix):
            # A full URL supplied by the user keeps its actual prefix.
            path = path[:-len(suffix)]
            return urlunsplit((parsed.scheme, parsed.netloc, path + "/" + operation, "", ""))
    return urlunsplit((parsed.scheme, parsed.netloc, (path or "/v1") + "/" + operation, "", ""))


def relay_error(status):
    if status in (301, 302, 303, 307, 308):
        return APIError(502, "API 地址发生跳转，请填写跳转后的正式 API 地址。")
    if status in (401, 403):
        return APIError(status, "中转站拒绝请求，请检查 API Key 及模型权限。")
    if status == 404:
        return APIError(404, "中转站未找到接口或模型，请检查 API 地址和模型名。")
    if status == 429:
        return APIError(429, "中转站限流或额度不足，请检查余额或稍后重试。")
    if status in (400, 415, 422):
        return APIError(status, "中转站拒绝了请求，请检查模型或请求内容是否受支持。")
    return APIError(502, f"中转站请求失败（HTTP {status}）。")


def open_relay(config, operation, data, content_type="application/json", accept="application/json"):
    parsed, key, _, local = config
    target = endpoint(parsed, operation)
    headers = {"Content-Type": content_type, "Accept": accept}
    if key:
        headers["Authorization"] = "Bearer " + key
    request = Request(target, data=data, headers=headers, method="POST")
    # Loopback providers should stay reachable with a system proxy enabled.
    handlers = [NoRedirects()]
    if local:
        handlers.append(ProxyHandler({}))
    try:
        return build_opener(*handlers).open(request, timeout=RELAY_TIMEOUT)
    except HTTPError:
        raise
    except (TimeoutError, socket.timeout):
        raise APIError(504, "等待中转站响应超时，请稍后重试。") from None
    except (URLError, OSError, ValueError, UnicodeError):
        raise APIError(502, "无法连接中转站，请检查地址、网络和证书。") from None


def json_bytes(payload):
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def relay_json(response):
    data = response.read(MAX_RESPONSE + 1)
    if len(data) > MAX_RESPONSE:
        raise APIError(502, "中转站返回的内容过大。")
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError):
        raise APIError(502, "中转站返回了无法解析的内容。") from None
    if not isinstance(payload, dict) or payload.get("error"):
        raise APIError(502, "中转站返回了错误，请检查模型配置。")
    return payload


def event_data(stream):
    parts = []
    size = 0
    while True:
        line = stream.readline(MAX_SSE_LINE + 1)
        if len(line) > MAX_SSE_LINE:
            raise APIError(502, "中转站返回的流式消息过大。")
        if not line:
            if parts:
                yield b"\n".join(parts)
            return
        line = line.rstrip(b"\r\n")
        if not line:
            if parts:
                yield b"\n".join(parts)
                parts.clear()
                size = 0
        elif line.startswith(b"data:"):
            size += len(line)
            if size > MAX_SSE_LINE:
                raise APIError(502, "中转站返回的流式消息过大。")
            parts.append(line[5:].lstrip(b" "))


def completion_text(payload, streaming):
    if not isinstance(payload, dict):
        return ""
    if payload.get("error"):
        raise APIError(502, "中转站返回了错误，请检查模型配置。")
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
        return "".join(
            item["text"] for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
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
            raise APIError(502, "中转站返回的内容过大。")
        if data.strip() == b"[DONE]":
            return
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            raise APIError(502, "中转站返回了无法解析的流式消息。") from None
        chunk = completion_text(payload, streaming=True)
        if chunk:
            yield chunk


def validated_messages(messages):
    if not isinstance(messages, list) or not 1 <= len(messages) <= 64:
        raise APIError(400, "请填写问题，且会话最多包含 64 条模型消息。")
    parsed = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("system", "user", "assistant"):
            raise APIError(400, "消息角色格式不受支持。")
        role = message["role"]
        content = message.get("content")
        if isinstance(content, str):
            parsed.append({"role": role, "content": content})
            continue
        if role != "user" or not isinstance(content, list) or not 1 <= len(content) <= 12:
            raise APIError(400, "消息内容格式不受支持。")
        parts = []
        for part in content:
            if not isinstance(part, dict):
                raise APIError(400, "消息内容格式不受支持。")
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                parts.append({"type": "text", "text": part["text"]})
            elif part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
                url = part["image_url"].get("url")
                allowed = ("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,",
                           "data:image/gif;base64,")
                if not isinstance(url, str) or not url.startswith(allowed):
                    raise APIError(400, "请从电脑导入 PNG、JPG、WebP 或 GIF 图片。")
                parts.append({"type": "image_url", "image_url": {"url": url}})
            else:
                raise APIError(400, "消息内容格式不受支持。")
        parsed.append({"role": role, "content": parts})
    return parsed


def multipart_fields(content_type, body):
    if any(char in content_type for char in "\r\n"):
        raise APIError(400, "上传格式无效。")
    raw = b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    mime = BytesParser(policy=policy.default).parsebytes(raw)
    if not mime.is_multipart() or mime.defects:
        raise APIError(400, "上传格式无效。")
    settings, audio = {}, None
    for part in mime.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            raise APIError(400, "上传格式无效。")
        if name == "file":
            if audio is not None or len(payload) > MAX_AUDIO:
                raise APIError(413, "上传单个不超过 25 MiB 的录音。")
            audio = payload, part.get_filename() or ""
        elif name in ("baseUrl", "apiKey", "model", "language"):
            if name in settings or len(payload) > 4096:
                raise APIError(400, "上传的配置无效。")
            settings[name] = payload.decode("utf-8")
    if not audio or not audio[0]:
        raise APIError(400, "请选择录音文件。")
    return settings, audio


def relay_multipart(model, language, audio):
    payload, filename = audio
    extension = Path(filename).suffix.lower()
    allowed_types = {
        ".flac": "audio/flac", ".mp3": "audio/mpeg", ".mp4": "audio/mp4",
        ".mpeg": "audio/mpeg", ".mpga": "audio/mpeg", ".m4a": "audio/mp4",
        ".ogg": "audio/ogg", ".wav": "audio/wav", ".webm": "audio/webm",
    }
    if extension not in allowed_types:
        raise APIError(400, "录音格式无效，请选择 WAV、MP3、M4A、WebM、OGG 或 FLAC。")
    if language and not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z]{2,8})?", language):
        raise APIError(400, "语言代码无效，请使用 zh 或 en 等语言代码。")
    boundary = ("477126" + uuid.uuid4().hex).encode("ascii")
    marker = b"--" + boundary + b"\r\n"
    fields = {"model": model, "response_format": "json"}
    if language:
        fields["language"] = language
    blocks = []
    for name, value in fields.items():
        blocks.extend((marker, f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                       value.encode("utf-8"), b"\r\n"))
    safe_type = allowed_types[extension]
    headers = (f'Content-Disposition: form-data; name="file"; filename="recording{extension}"\r\n'
               f"Content-Type: {safe_type}\r\n\r\n").encode("ascii")
    blocks.extend((marker, headers, payload, b"\r\n--", boundary, b"--\r\n"))
    return b"".join(blocks), "multipart/form-data; boundary=" + boundary.decode("ascii")


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"
    allow_reuse_port = False


class Handler(BaseHTTPRequestHandler):
    server_version = "477-12.6"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(RELAY_TIMEOUT + 10)

    def log_message(self, format, *args):
        # Browser-supplied paths and relay configuration stay out of logs.
        pass

    def _local_request(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts.update(("127.0.0.1", "localhost"))
        if self.headers.get("Host") not in hosts:
            raise APIError(403, "请从本机应用地址打开此页面。")
        origin = self.headers.get("Origin")
        if origin is not None and origin != "http://" + self.headers["Host"]:
            raise APIError(403, "仅接受应用页面发起的同源请求。")
        if self.command == "POST" and self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            raise APIError(403, "仅接受应用页面发起的同源请求。")

    def _body(self, limit):
        try:
            size = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            size = -1
        if size < 0 or self.headers.get("Transfer-Encoding"):
            raise APIError(411, "请求需要有效的内容长度。")
        if size > limit:
            raise APIError(413, "请求内容超过应用可接受的大小。")
        body = self.rfile.read(size)
        if len(body) != size:
            raise APIError(400, "请求内容不完整。")
        return body

    def _settings(self):
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "请求需要 JSON 格式。")
        try:
            data = json.loads(self._body(MAX_JSON))
        except (ValueError, UnicodeError, RecursionError):
            raise APIError(400, "请求内容不是有效的 JSON。") from None
        if not isinstance(data, dict):
            raise APIError(400, "请求 JSON 需要对象格式。")
        return data

    def _headers(self, status, kind, length=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _json(self, status, payload):
        data = json_bytes(payload)
        self._headers(status, "application/json; charset=utf-8", len(data))
        self.wfile.write(data)

    def _event(self, data):
        fragment = data if isinstance(data, bytes) else json_bytes(data)
        self.wfile.write(b"data: " + fragment + b"\n\n")
        self.wfile.flush()

    def _chat_response(self, config, model, messages):
        payload = {"model": model, "messages": messages, "stream": True}
        try:
            return open_relay(config, "chat/completions", json_bytes(payload),
                              accept="text/event-stream, application/json")
        except HTTPError as exc:
            status = exc.code
            exc.close()
            if status not in (400, 415, 422, 501):
                raise relay_error(status) from None
        # Some compatible gateways implement only non-streaming completions.
        payload["stream"] = False
        return open_relay(config, "chat/completions", json_bytes(payload))

    def _chat(self):
        settings = self._settings()
        config = config_from(settings)
        messages = validated_messages(settings.get("messages"))
        with self._chat_response(config, config[2], messages) as response:
            self._headers(200, "text/event-stream; charset=utf-8")
            try:
                has_text = False
                for chunk in text_chunks(response):
                    has_text = True
                    self._event({"text": chunk})
                if not has_text:
                    self._event({"error": "模型未返回文本，请确认选择的是可生成文字的聊天模型。"})
            except APIError as exc:
                self._event({"error": str(exc)})
            except TimeoutError:
                self._event({"error": "等待中转站响应超时，请稍后重试。"})
            except HTTPException:
                self._event({"error": "中转站连接提前中断，请稍后重试。"})
            self._event(b"[DONE]")

    def _test(self):
        config = config_from(self._settings())
        payload = {"model": config[2], "stream": False,
                   "messages": [{"role": "user", "content": "Reply only with OK."}]}
        with open_relay(config, "chat/completions", json_bytes(payload)) as response:
            if not any(text_chunks(response)):
                raise APIError(502, "模型未返回文本，请确认选择的是聊天模型。")
        self._json(200, {"ok": True})

    def _transcribe(self):
        if self.headers.get_content_type() != "multipart/form-data":
            raise APIError(415, "请使用表单上传录音。")
        settings, audio = multipart_fields(self.headers["Content-Type"], self._body(MAX_AUDIO + MIB))
        config = config_from(settings)
        body, mime_type = relay_multipart(config[2], settings.get("language", ""), audio)
        with open_relay(config, "audio/transcriptions", body, mime_type) as response:
            transcript = relay_json(response).get("text")
            if not isinstance(transcript, str):
                raise APIError(502, "中转站未返回转录文本，请检查语音模型。")
        self._json(200, {"text": transcript})

    def do_POST(self):
        try:
            self._local_request()
            actions = {"/api/chat": self._chat, "/api/test": self._test, "/api/transcribe": self._transcribe}
            action = actions.get(self.path)
            if action is None:
                raise APIError(404, "未找到应用接口。")
            action()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except HTTPError as exc:
            error = relay_error(exc.code)
            exc.close()
            self._json(error.status, {"error": str(error)})
        except APIError as exc:
            self._json(exc.status, {"error": str(exc)})
        except TimeoutError:
            self._json(504, {"error": "等待中转站响应超时，请稍后重试。"})
        except HTTPException:
            self._json(502, {"error": "中转站连接提前中断，请稍后重试。"})
        except (ValueError, UnicodeError):
            self._json(400, {"error": "请求包含无效数据。"})

    def do_GET(self):
        try:
            self._local_request()
            path = unquote(urlsplit(self.path).path)
            if path == "/api/health":
                self._json(200, {"ok": True})
                return
            requested = (WEB / (path.lstrip("/") or "index.html")).resolve()
            if not requested.is_relative_to(WEB) or not requested.is_file():
                raise APIError(404, "文件不存在。")
            kind = ("text/javascript" if requested.suffix == ".js"
                    else mimetypes.guess_type(requested.name)[0] or "application/octet-stream")
            if kind.startswith("text/") or kind in ("application/javascript", "application/json"):
                kind += "; charset=utf-8"
            data = requested.read_bytes()
            self._headers(200, kind, len(data))
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except APIError as exc:
            self._json(exc.status, {"error": str(exc)})
        except (OSError, ValueError):
            self._json(404, {"error": "文件不存在。"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port (default 8765)")
    parser.add_argument("--open", action="store_true", help="Open the application in your browser")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        server = LocalServer(("127.0.0.1", args.port), Handler)
    except OSError:
        print("无法启动应用。请用 --port 指定另一个端口。", file=sys.stderr)
        return 1
    with server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"477-12.6 运行在 {url}", flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
