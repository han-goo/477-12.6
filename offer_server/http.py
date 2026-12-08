"""Loopback HTTP API and static web host for OfferPilot."""

import json
import logging
import mimetypes
import re
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .asr import create_asr_provider
from .errors import APIError
from .knowledge import extract_text, knowledge_system_message, prepare_chunks, retrieve
from .ocr import engine_available as ocr_available, extract_text as ocr_text
from .payments import payment_provider
from .plans import PLANS, public_plans
from .relay import (chat_response, config_from, parse_multipart, relay_error, test_connection,
                    text_chunks, transcribe, validated_messages)

MIB = 1024 * 1024
MAX_JSON = 48 * MIB
MAX_UPLOAD_BODY = 24 * MIB
MAX_AUDIO_BODY = 14 * MIB
WEB = (Path(__file__).resolve().parent.parent / "web").resolve()
SESSION_COOKIE = "offerpilot_session"


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"
    allow_reuse_port = False

    def __init__(self, address, handler, database=None, *, local_mode=True):
        if not local_mode and database is None:
            raise ValueError("Account mode requires a database")
        self.database = database
        self.local_mode = local_mode
        self.auth_rate = {}
        self.auth_rate_lock = threading.Lock()
        super().__init__(address, handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "OfferPilot"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(120)

    @property
    def db(self):
        return self.server.database

    def log_message(self, format, *args):
        # Avoid writing request URLs, user content or relay configuration to logs.
        pass

    def _local_request(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts.update(("127.0.0.1", "localhost"))
        if self.headers.get("Host") not in hosts:
            raise APIError(403, "请从本机应用地址打开此页面。", "invalid_host")
        origin = self.headers.get("Origin")
        if origin is not None and origin != "http://" + self.headers["Host"]:
            raise APIError(403, "仅接受应用页面发起的同源请求。", "cross_origin")
        if self.command == "POST" and self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            raise APIError(403, "仅接受应用页面发起的同源请求。", "cross_origin")

    def _body(self, limit):
        try:
            size = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            size = -1
        if size < 0 or self.headers.get("Transfer-Encoding"):
            raise APIError(411, "请求需要有效的内容长度。", "invalid_content_length")
        if size > limit:
            raise APIError(413, "请求内容超过应用可接受的大小。", "request_too_large")
        body = self.rfile.read(size)
        if len(body) != size:
            raise APIError(400, "请求内容不完整。", "incomplete_request")
        return body

    def _json_body(self, limit=MAX_JSON):
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "请求需要 JSON 格式。", "json_required")
        try:
            data = json.loads(self._body(limit))
        except (ValueError, UnicodeError, RecursionError):
            raise APIError(400, "请求内容不是有效的 JSON。", "invalid_json") from None
        if not isinstance(data, dict):
            raise APIError(400, "请求 JSON 需要对象格式。", "invalid_json")
        return data

    def _headers(self, status, kind, length=None, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), geolocation=(), payment=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _json(self, status, payload, extra_headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(data), extra_headers)
        self.wfile.write(data)

    def _event(self, payload):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.wfile.write(b"data: " + data + b"\n\n")
        self.wfile.flush()

    def _token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            return cookie[SESSION_COOKIE].value if SESSION_COOKIE in cookie else ""
        except Exception:
            return ""

    def _user_id(self, required=True):
        if self.server.local_mode:
            return "local"
        user_id = self.db.user_for_token(self._token())
        if required and not user_id:
            raise APIError(401, "请先登录；新账号可获得 15 分钟体验时长。", "auth_required")
        return user_id

    def _isolate_account_features(self, path):
        """Keep unfinished account, metering and billing surfaces out of local mode."""
        account_prefixes = ("/api/auth/", "/api/library/", "/api/history/",
                            "/api/usage/", "/api/billing/")
        if self.server.local_mode and (
                path == "/api/catalog" or path.startswith(account_prefixes)):
            raise APIError(404, "本地免登录模式未启用该账户功能。", "local_mode")

    def _session_cookie(self, token, clear=False):
        if clear:
            return f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
        return f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"

    def _rate_limit(self, action, identity):
        now = time.time()
        key = action + ":" + identity
        with self.server.auth_rate_lock:
            recent = [stamp for stamp in self.server.auth_rate.get(key, []) if now - stamp < 300]
            if len(recent) >= 12:
                raise APIError(429, "尝试过于频繁，请 5 分钟后重试。", "auth_rate_limit")
            recent.append(now)
            self.server.auth_rate[key] = recent

    def _register(self):
        data = self._json_body(32 * 1024)
        email = str(data.get("email", "")).strip().lower()
        name = str(data.get("displayName", "")).strip()
        password = data.get("password", "")
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
            raise APIError(400, "请输入有效邮箱。", "invalid_email")
        if not 1 <= len(name) <= 40:
            raise APIError(400, "昵称需为 1–40 个字符。", "invalid_display_name")
        if not isinstance(password, str) or not 10 <= len(password) <= 128:
            raise APIError(400, "密码长度需为 10–128 个字符。", "invalid_password")
        self._rate_limit("register", self.client_address[0])
        user = self.db.register(email, name, password)
        token = self.db.create_auth_session(user["id"])
        self._json(201, {"user": user}, {"Set-Cookie": self._session_cookie(token)})

    def _login(self):
        data = self._json_body(32 * 1024)
        email = str(data.get("email", "")).strip().lower()
        password = data.get("password", "")
        if not isinstance(password, str) or len(password) > 128:
            raise APIError(401, "邮箱或密码不正确。", "invalid_credentials")
        self._rate_limit("login", self.client_address[0] + ":" + email)
        user = self.db.authenticate(email, password)
        token = self.db.create_auth_session(user["id"])
        self._json(200, {"user": user}, {"Set-Cookie": self._session_cookie(token)})

    def _logout(self):
        token = self._token()
        self.db.delete_auth_session(token)
        self._json(200, {"ok": True}, {"Set-Cookie": self._session_cookie("", clear=True)})

    def _test(self):
        data = self._json_body(64 * 1024)
        config = config_from(data)
        test_connection(config, data.get("model", ""))
        self._json(200, {"ok": True})

    @staticmethod
    def _query_text(messages):
        for message in reversed(messages):
            if message["role"] != "user":
                continue
            content = message["content"]
            if isinstance(content, str):
                return content[-12000:]
            return "\n".join(part.get("text", "") for part in content if part.get("type") == "text")[-12000:]
        return ""

    def _chat(self):
        user_id = self._user_id()
        data = self._json_body()
        if not self.server.local_mode:
            self.db.require_active_usage(user_id, data.get("usageId"))
        config = config_from(data)
        messages = validated_messages(data.get("messages"))
        sources, knowledge_warning = [], ""
        if not self.server.local_mode and data.get("useKnowledge", True):
            sources, knowledge_warning = retrieve(
                self.db, user_id, self._query_text(messages), config,
                str(data.get("embeddingModel", "")).strip(), limit=5,
            )
        knowledge_message = knowledge_system_message(sources)
        if knowledge_message:
            if messages and messages[0]["role"] == "system":
                messages = [messages[0], knowledge_message, *messages[1:]]
            else:
                messages = [knowledge_message, *messages]
        try:
            response = chat_response(config, data.get("model", ""), messages)
        except HTTPError as exc:
            error = relay_error(exc.code)
            exc.close()
            raise error from None
        with response:
            self._headers(200, "text/event-stream; charset=utf-8")
            public_sources = [{key: value for key, value in source.items() if key != "text"}
                              for source in sources]
            self._event({"type": "meta", "sources": public_sources, "warning": knowledge_warning})
            try:
                has_text = False
                for chunk in text_chunks(response):
                    has_text = True
                    self._event({"type": "text", "text": chunk})
                if not has_text:
                    self._event({"type": "error", "error": "模型未返回文本，请检查模型配置。"})
            except APIError as exc:
                self._event({"type": "error", "error": str(exc), "code": exc.code})
            except (TimeoutError, OSError):
                self._event({"type": "error", "error": "中转站连接中断，已保留收到的片段。"})
            self._event(b"[DONE]")

    def _transcribe(self):
        user_id = self._user_id()
        if self.headers.get_content_type() != "multipart/form-data":
            raise APIError(415, "请使用表单上传音频。", "multipart_required")
        fields, files = parse_multipart(self.headers["Content-Type"], self._body(MAX_AUDIO_BODY))
        if not self.server.local_mode:
            self.db.require_active_usage(user_id, fields.get("usageId"))
        if "file" not in files:
            raise APIError(400, "请选择录音分片。", "audio_required")
        audio, filename, _ = files["file"]
        provider_name = str(fields.get("asrProvider") or "segmented").strip().lower()
        # Volcengine streams directly to the vendor, so no relay key is required.
        config = config_from(fields) if provider_name != "volcengine" else None
        provider = create_asr_provider({
            "asrProvider": provider_name,
            "asrModel": fields.get("model", ""),
            "volcAppId": fields.get("volcAppId", ""),
            "volcAccessToken": fields.get("volcAccessToken", ""),
        }, transcribe, config)
        text = provider.transcribe(audio, filename, fields.get("language", "zh"))
        self._json(200, {"text": text})

    def _ocr(self):
        self._user_id()
        if self.headers.get_content_type() != "multipart/form-data":
            raise APIError(415, "请使用表单上传题图。", "multipart_required")
        fields, files = parse_multipart(
            self.headers["Content-Type"], self._body(MAX_UPLOAD_BODY), max_file_size=6 * MIB
        )
        if "file" not in files:
            raise APIError(400, "请选择题图。", "image_required")
        payload, _filename, _media_type = files["file"]
        self._json(200, ocr_text(payload))

    def _library_upload(self):
        user_id = self._user_id()
        if self.headers.get_content_type() == "multipart/form-data":
            fields, files = parse_multipart(
                self.headers["Content-Type"], self._body(MAX_UPLOAD_BODY), max_file_size=20 * MIB
            )
            if "file" not in files:
                raise APIError(400, "请选择资料文件。", "document_required")
            payload, filename, media_type = files["file"]
            text = extract_text(filename, payload)
            byte_size = len(payload)
        else:
            fields = self._json_body(4 * MIB)
            filename = str(fields.get("name", "粘贴资料.md")).strip()[:160]
            text = str(fields.get("text", "")).strip()
            if not filename.lower().endswith((".txt", ".md", ".csv", ".log")):
                filename += ".md"
            text = extract_text(filename, text.encode("utf-8"))
            payload, media_type = text.encode("utf-8"), "text/markdown"
            byte_size = len(payload)
        config = None
        if fields.get("baseUrl") and fields.get("embeddingModel"):
            config = config_from(fields)
        chunks, warning = prepare_chunks(text, config, fields.get("embeddingModel", ""))
        document = self.db.add_document(user_id, filename, media_type, byte_size, text, chunks)
        self._json(201, {"document": document, "warning": warning,
                         "indexMode": "hybrid" if config and not warning else "lexical"})

    def _usage(self, action):
        user_id = self._user_id()
        data = self._json_body(32 * 1024)
        if action == "start":
            result = self.db.start_usage(user_id, data.get("kind", "interview"))
        elif action in ("heartbeat", "stop"):
            result = self.db.settle_usage(user_id, str(data.get("usageId", "")), close=action == "stop")
        else:
            raise APIError(404, "计时接口不存在。", "not_found")
        self._json(200, result)

    def do_POST(self):
        try:
            self._local_request()
            self._isolate_account_features(self.path)
            routes = {
                "/api/auth/register": self._register, "/api/auth/login": self._login,
                "/api/auth/logout": self._logout, "/api/test": self._test,
                "/api/chat": self._chat, "/api/transcribe": self._transcribe,
                "/api/library/upload": self._library_upload,
                "/api/ocr": self._ocr,
            }
            action = routes.get(self.path)
            if action:
                action()
                return
            user_id = self._user_id()
            if self.path == "/api/library/search":
                data = self._json_body(128 * 1024)
                config = config_from(data) if data.get("baseUrl") and data.get("embeddingModel") else None
                sources, warning = retrieve(
                    self.db, user_id, str(data.get("query", "")), config,
                    str(data.get("embeddingModel", "")), limit=5,
                )
                self._json(200, {"sources": sources, "warning": warning})
            elif self.path == "/api/library/delete":
                data = self._json_body(32 * 1024)
                self.db.delete_document(user_id, str(data.get("documentId", "")))
                self._json(200, {"ok": True})
            elif self.path == "/api/history/session":
                data = self._json_body(32 * 1024)
                self._json(201, {"session": self.db.create_session(
                    user_id, data.get("mode", "interview"), str(data.get("title", "新会话"))[:120]
                )})
            elif self.path == "/api/history/entry":
                data = self._json_body(2 * MIB)
                result = self.db.add_entry(
                    user_id, str(data.get("sessionId", "")), str(data.get("mode", "interview")),
                    str(data.get("question", "")), str(data.get("answer", "")),
                    str(data.get("candidateAnswer", "")), data.get("sources", []),
                )
                self._json(201, result)
            elif self.path == "/api/history/delete":
                data = self._json_body(32 * 1024)
                self.db.delete_session(user_id, str(data.get("sessionId", "")))
                self._json(200, {"ok": True})
            elif self.path in ("/api/usage/start", "/api/usage/heartbeat", "/api/usage/stop"):
                self._usage(self.path.rsplit("/", 1)[-1])
            elif self.path == "/api/billing/orders":
                data = self._json_body(32 * 1024)
                order = self.db.create_order(user_id, str(data.get("planId", "")))
                self._json(201, {"order": order})
            elif self.path == "/api/billing/checkout":
                data = self._json_body(32 * 1024)
                order = self.db.order(user_id, str(data.get("orderId", "")))
                payment_provider().create_checkout(order, PLANS[order["planId"]])
            else:
                raise APIError(404, "应用接口不存在。", "not_found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except HTTPError as exc:
            error = relay_error(exc.code)
            exc.close()
            self._json(error.status, {"error": str(error), "code": error.code})
        except APIError as exc:
            self._json(exc.status, {"error": str(exc), "code": exc.code})
        except (ValueError, UnicodeError):
            self._json(400, {"error": "请求包含无效数据。", "code": "invalid_data"})
        except Exception:
            logging.exception("Unhandled OfferPilot request failure: %s", self.path)
            self._json(500, {"error": "本地服务处理失败，请查看启动终端。", "code": "internal_error"})

    def do_GET(self):
        try:
            self._local_request()
            parsed = urlsplit(self.path)
            path = parsed.path
            self._isolate_account_features(path)
            if path == "/api/health":
                capabilities = ["interview", "written", "knowledge", "history"]
                if not self.server.local_mode:
                    capabilities.append("billing")
                self._json(200, {"ok": True, "version": __version__, "product": "OfferPilot",
                                 "mode": "local" if self.server.local_mode else "account",
                                 "storage": "browser" if self.server.local_mode else "server",
                                 "paymentConfigured": False if self.server.local_mode else payment_provider().configured,
                                 "ocrAvailable": ocr_available(), "capabilities": capabilities})
                return
            if path == "/api/catalog":
                self._json(200, {"plans": public_plans(), "trialMinutes": 15,
                                 "paymentConfigured": payment_provider().configured})
                return
            if path == "/api/auth/me":
                user_id = self._user_id(required=False)
                self._json(200, {"user": self.db.public_user(user_id) if user_id else None})
                return
            if not path.startswith("/api/"):
                requested = (WEB / (unquote(path).lstrip("/") or "index.html")).resolve()
                if not requested.is_relative_to(WEB) or not requested.is_file():
                    raise APIError(404, "文件不存在。", "not_found")
                kind = ("text/javascript" if requested.suffix == ".js"
                        else mimetypes.guess_type(requested.name)[0] or "application/octet-stream")
                if kind.startswith("text/") or kind in ("application/javascript", "application/json"):
                    kind += "; charset=utf-8"
                data = requested.read_bytes()
                self._headers(200, kind, len(data))
                self.wfile.write(data)
                return
            user_id = self._user_id()
            if path == "/api/library/documents":
                self._json(200, {"documents": self.db.list_documents(user_id)})
            elif path == "/api/history/sessions":
                query = parse_qs(parsed.query).get("q", [""])[0][:100]
                self._json(200, {"sessions": self.db.list_sessions(user_id, query)})
            elif path == "/api/history/session":
                session_id = parse_qs(parsed.query).get("id", [""])[0]
                self._json(200, self.db.session_entries(user_id, session_id))
            elif path == "/api/billing/orders":
                self._json(200, {"orders": self.db.list_orders(user_id)})
            else:
                raise APIError(404, "应用接口不存在。", "not_found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except APIError as exc:
            self._json(exc.status, {"error": str(exc), "code": exc.code})
        except (OSError, ValueError):
            self._json(404, {"error": "文件不存在。", "code": "not_found"})
        except Exception:
            logging.exception("Unhandled OfferPilot GET failure: %s", self.path)
            self._json(500, {"error": "本地服务处理失败。", "code": "internal_error"})
