"""使用临时数据库、本机 HTTP 服务和模拟中转站检查工作台。"""

import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from server import Database, Handler, LocalServer
from offer_server.errors import APIError


class MeteringTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1_800_000_000
        self.db = Database(Path(directory.name) / "meter.db", clock=lambda: self.now)
        self.user_id = self.db.register("meter@example.test", "计时测试", "test-only-password")["id"]
        self.usage_id = self.db.start_usage(self.user_id, "practice")["usageId"]

    def test_last_second_closes_meter(self):
        with self.db.connect() as connection:
            connection.execute("UPDATE users SET seconds_balance=20 WHERE id=?", (self.user_id,))
        self.now += 20
        result = self.db.settle_usage(self.user_id, self.usage_id)
        self.assertEqual(result["user"]["secondsBalance"], 0)
        self.assertFalse(result["active"])
        with self.assertRaises(APIError):
            self.db.require_active_usage(self.user_id, self.usage_id)

    def test_no_request_after_balance_runs_out_between_heartbeats(self):
        with self.db.connect() as connection:
            connection.execute("UPDATE users SET seconds_balance=5 WHERE id=?", (self.user_id,))
        self.now += 5
        with self.assertRaises(APIError) as raised:
            self.db.require_active_usage(self.user_id, self.usage_id)
        self.assertEqual(raised.exception.code, "insufficient_minutes")
        self.assertEqual(self.db.public_user(self.user_id)["secondsBalance"], 0)

    def test_long_interruption_stops_meter_and_caps_settlement(self):
        before = self.db.public_user(self.user_id)["secondsBalance"]
        self.now += 301
        with self.assertRaises(APIError) as raised:
            self.db.require_active_usage(self.user_id, self.usage_id)
        self.assertEqual(raised.exception.code, "usage_required")
        result = self.db.settle_usage(self.user_id, self.usage_id, close=True)
        self.assertFalse(result["active"])
        self.assertEqual(result["user"]["secondsBalance"], before - 120)


class Relay(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.endswith("/audio/transcriptions"):
            if b"audio demo" not in body or not any(
                name in body for name in (b'filename="segment.wav"', b'filename="segment.webm"')
            ):
                self.send_error(400)
                return
            self.reply("application/json", {"text": "练习录音"})
            return
        if not self.path.endswith("/chat/completions"):
            self.send_error(404)
            return
        if self.headers.get("Authorization") != "Bearer fake-test-key":
            self.send_error(401)
            return
        data = json.loads(body)
        if data["model"] == "redirect":
            self.send_response(307)
            self.send_header("Location", "/leak-target")
            self.end_headers()
            return
        if data["model"] == "legacy" and data["stream"]:
            self.send_error(400)
            return
        if not data["stream"]:
            self.reply("application/json", {"choices": [{"message": {"content": "非流式应答"}}]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for word in ("模拟", "回答"):
            chunk = {"choices": [{"delta": {"content": word}}]}
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\r\n\r\n")
        self.wfile.write(b"data: [DONE]\r\n\r\n")

    def reply(self, content_type, data):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.database = Database(Path(directory.name) / "test.db")
        cls.relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        cls.app = LocalServer(("127.0.0.1", 0), Handler, cls.database)
        for server in (cls.relay, cls.app):
            cls.addClassCleanup(server.server_close)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.addClassCleanup(server.shutdown)

    def setUp(self):
        self.cookie = ""
        self.credentials = {"email": self._testMethodName + "@example.test",
                            "displayName": "练习者", "password": "test-only-password"}
        status, body = self.request("/api/auth/register", self.credentials)
        self.assertEqual(status, 201, body)
        self.assertTrue(self.cookie)
        status, body = self.request("/api/usage/start", {"kind": "interview"})
        self.assertEqual(status, 200, body)
        self.usage_id = json.loads(body)["usageId"]

    def request(self, path, data=None, headers=None):
        headers = dict(headers or {})
        if self.cookie:
            headers["Cookie"] = self.cookie
        if isinstance(data, dict):
            data = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        connection = HTTPConnection("127.0.0.1", self.app.server_port, timeout=8)
        try:
            connection.request("GET" if data is None else "POST", path, body=data, headers=headers)
            response = connection.getresponse()
            if cookie := response.getheader("Set-Cookie"):
                self.cookie = cookie.split(";", 1)[0]
            return response.status, response.read().decode("utf-8")
        finally:
            connection.close()

    def config(self, model="mock"):
        return {
            "baseUrl": f"http://127.0.0.1:{self.relay.server_port}/third-party/v1/chat/completions",
            "apiKey": "fake-test-key", "model": model,
        }

    def chat(self, model="mock", headers=None):
        data = {**self.config(model), "usageId": self.usage_id,
                "messages": [{"role": "user", "content": "试讲一下"}]}
        return self.request("/api/chat", data, headers)

    def test_account_and_metering(self):
        usage = {"usageId": self.usage_id}
        self.assertTrue(json.loads(self.request("/api/usage/heartbeat", usage)[1])["active"])
        self.assertFalse(json.loads(self.request("/api/usage/stop", usage)[1])["active"])
        self.assertEqual(self.chat()[0], 402)
        self.assertEqual(self.request("/api/auth/logout", {})[0], 200)
        self.assertIsNone(json.loads(self.request("/api/auth/me")[1])["user"])
        self.assertEqual(self.chat()[0], 401)
        self.assertEqual(self.request("/api/auth/login", self.credentials)[0], 200)
        self.assertEqual(json.loads(self.request("/api/auth/me")[1])["user"]["displayName"], "练习者")
        self.assertEqual(self.request("/api/chat", self.config())[0], 402)

    def test_stream(self):
        origin = f"http://127.0.0.1:{self.app.server_port}"
        status, body = self.chat(headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200, body)
        packets = [line[6:] for line in body.splitlines() if line.startswith("data: ")]
        events = [json.loads(item) for item in packets[:-1]]
        self.assertEqual(events[0]["type"], "meta")
        self.assertEqual([e["text"] for e in events if e["type"] == "text"], ["模拟", "回答"])
        self.assertEqual(packets[-1], "[DONE]")

    def test_second_instance_cannot_take_the_same_port(self):
        with self.assertRaises(OSError):
            with LocalServer(self.app.server_address, Handler, self.database):
                self.fail("同一地址不能同时运行多个实例")

    def test_nonstream_fallback(self):
        status, body = self.chat("legacy")
        self.assertEqual(status, 200, body)
        self.assertIn("非流式应答", body)
        self.assertIn("data: [DONE]", body)

    def test_connection_check_and_credential_failure(self):
        cfg = self.config()
        self.assertEqual(self.request("/api/test", cfg), (200, '{"ok": true}'))
        cfg["apiKey"] = "bad-key-for-test"
        status, body = self.request("/api/test", cfg)
        self.assertEqual(status, 401)
        self.assertNotIn(cfg["apiKey"], body)

    def test_redirect_and_cross_origin(self):
        status, body = self.chat("redirect")
        self.assertEqual(status, 502)
        self.assertIn("跳转", body)
        status, body = self.chat(headers={"Origin": "https://other.invalid"})
        self.assertEqual(status, 403)
        status, body = self.chat(headers={"Host": "other.invalid"})
        self.assertEqual(status, 403)

    def test_multipart_transcription(self):
        blocks = []
        for field, value in {**self.config("transcribe"), "language": "zh", "usageId": self.usage_id}.items():
            blocks += [f'--sample\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n'
                       f'{value}\r\n'.encode()]
        blocks += [b'--sample\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"'
                   b'\r\nContent-Type: audio/wav\r\n\r\naudio demo\r\n--sample--\r\n']
        status, body = self.request("/api/transcribe", b"".join(blocks),
                                    {"Content-Type": "multipart/form-data; boundary=sample"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["text"], "练习录音")


if __name__ == "__main__":
    unittest.main()
