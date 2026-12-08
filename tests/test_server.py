"""Exercise the real local server against an isolated compatible relay."""

import json
import threading
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from server import Handler, LocalServer


class Relay(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.endswith("/audio/transcriptions"):
            if b"audio demo" not in body or b'filename="segment.webm"' not in body:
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
        cls.relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        cls.app = LocalServer(("127.0.0.1", 0), Handler)
        for server in (cls.relay, cls.app):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.relay, cls.app):
            server.shutdown()
            server.server_close()

    def request(self, path, data, headers=None):
        if isinstance(data, dict):
            data = json.dumps(data).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        connection = HTTPConnection("127.0.0.1", self.app.server_port, timeout=8)
        try:
            connection.request("POST", path, body=data, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            connection.close()

    def get(self, path):
        connection = HTTPConnection("127.0.0.1", self.app.server_port, timeout=8)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            connection.close()

    def config(self, model="mock"):
        return {
            "baseUrl": f"http://127.0.0.1:{self.relay.server_port}/third-party/v1/chat/completions",
            "apiKey": "fake-test-key", "model": model,
        }

    def chat(self, model="mock", headers=None):
        data = {**self.config(model), "messages": [{"role": "user", "content": "试讲一下"}]}
        return self.request("/api/chat", data, headers)

    def test_stream(self):
        origin = f"http://127.0.0.1:{self.app.server_port}"
        status, body = self.chat(headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200, body)
        packets = [line[6:] for line in body.splitlines() if line.startswith("data: ")]
        events = [json.loads(item) for item in packets[:-1]]
        self.assertEqual(events[0]["type"], "meta")
        self.assertEqual(
            [event["text"] for event in events if event.get("type") == "text"],
            ["模拟", "回答"],
        )
        self.assertEqual(packets[-1], "[DONE]")

    def test_second_instance_cannot_take_the_same_port(self):
        with self.assertRaises(OSError):
            with LocalServer(self.app.server_address, Handler):
                self.fail("Two instances must not listen on the same address")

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

    def test_local_health_has_no_account_or_billing_dependency(self):
        status, body = self.get("/api/health")
        self.assertEqual(status, 200, body)
        health = json.loads(body)
        self.assertEqual(health["mode"], "local")
        self.assertEqual(health["storage"], "browser")
        self.assertFalse(health["paymentConfigured"])
        self.assertNotIn("billing", health["capabilities"])

    def test_unfinished_account_routes_are_isolated(self):
        for path in ("/api/auth/register", "/api/usage/start", "/api/billing/orders"):
            with self.subTest(path=path):
                status, body = self.request(path, {})
                self.assertEqual(status, 404, body)
                self.assertEqual(json.loads(body)["code"], "local_mode")
        status, body = self.get("/api/catalog")
        self.assertEqual(status, 404, body)

    def test_account_mode_cannot_start_without_a_database(self):
        with self.assertRaises(ValueError):
            LocalServer(("127.0.0.1", 0), Handler, local_mode=False)

    def test_multipart_transcription(self):
        blocks = []
        for field, value in {**self.config("transcribe"), "language": "zh"}.items():
            blocks += [f'--sample\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n'
                       f'{value}\r\n'.encode()]
        blocks += [b'--sample\r\nContent-Disposition: form-data; name="file"; filename="recording.webm"'
                   b'\r\nContent-Type: audio/webm\r\n\r\naudio demo\r\n--sample--\r\n']
        status, body = self.request("/api/transcribe", b"".join(blocks),
                                    {"Content-Type": "multipart/form-data; boundary=sample"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["text"], "练习录音")


if __name__ == "__main__":
    unittest.main()
