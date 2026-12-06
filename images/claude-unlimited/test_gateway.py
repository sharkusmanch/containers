import http.client
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import gateway


class Daemon(BaseHTTPRequestHandler):
    requests = []
    protocol_version = "HTTP/1.1"
    finish_stream = threading.Event()

    def reply(self, status, payload, headers):
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.requests.append(("GET", self.path))
        self.reply(200, json.dumps({"token": "daemon-fixture"}).encode(), {})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.requests.append(("POST", self.path, dict(self.headers), body))
        if body == b'{"stream":true}':
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            ping = b"event: ping\ndata: {}\n\n"
            self.wfile.write(f"{len(ping):x}\r\n".encode() + ping + b"\r\n")
            self.finish_stream.wait(3)
            self.wfile.write(b"0\r\n\r\n")
            return
        self.reply(429, b"event: error\ndata: {}\n\n",
                   {"Content-Type": "text/event-stream", "Retry-After": "90"})


class GatewayTest(unittest.TestCase):
    def run_server(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        self.upstream = self.run_server(Daemon)
        Daemon.requests.clear()
        Daemon.finish_stream.clear()
        self.addCleanup(Daemon.finish_stream.set)
        tokens = tempfile.TemporaryDirectory()
        self.addCleanup(tokens.cleanup)
        self.tokens = Path(tokens.name)
        (self.tokens / "paseo").write_text("caller-fixture\n")
        self.scheduled = self.tokens / "scheduled"
        self.scheduled.mkdir()
        (self.scheduled / "job").write_text("job-fixture")
        self.proxy = self.run_server(
            gateway.inference_handler(self.tokens, upstream_port=self.upstream.server_port, scheduled_directory=self.scheduled)
        )

    def request(self, method, url, headers=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=3)
        self.addCleanup(connection.close)
        connection.request(method, url, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.headers), response.read()

    def test_mcp_client_route_preserves_protocol_and_isolates_credentials(self):
        status, headers, body = self.request(
            "POST", "/v1/messages?beta=true",
            {"Authorization": "Bearer caller-fixture", "x-api-key": "discard",
             "anthropic-beta": "test", "Content-Type": "application/json"},
            b"{}",
        )
        self.assertEqual((status, body), (429, b"event: error\ndata: {}\n\n"))
        self.assertEqual(headers["Retry-After"], "90")
        self.assertEqual(Daemon.requests[0], ("GET", "/api/placeholder-token"))
        method, path, upstream_headers, payload = Daemon.requests[1]
        self.assertEqual((method, path, payload), ("POST", "/v1/messages?beta=true", b"{}"))
        self.assertEqual(upstream_headers["Authorization"], "Bearer daemon-fixture")
        self.assertEqual(upstream_headers["anthropic-beta"], "test")
        self.assertNotIn("x-api-key", upstream_headers)

    def test_only_scheduler_credentials_select_the_plan(self):
        for token, supplied, expected in [("job-fixture", "0", "1"), ("caller-fixture", "1", None)]:
            headers = {"Authorization": "Bearer " + token, "X-CU-ChatGPT-Only": supplied}
            self.request("POST", "/v1/messages", headers, b"{}")
            self.assertEqual(Daemon.requests[-1][2].get("X-CU-ChatGPT-Only"), expected)

    def test_shared_and_revoked_scheduler_bearers_fail_closed(self):
        (self.tokens / "ambiguous").write_text("job-fixture")
        self.assertEqual(self.request("POST", "/v1/messages", {"Authorization": "Bearer job-fixture"}, b"{}")[0], 401)
        (self.tokens / "ambiguous").unlink()
        (self.scheduled / "job").unlink()
        self.assertEqual(self.request("POST", "/v1/messages", {"Authorization": "Bearer job-fixture"}, b"{}")[0], 401)
        self.assertFalse(Daemon.requests)

    def test_invalid_bearer_and_admin_paths_never_contact_daemon(self):
        self.assertEqual(self.request("POST", "/v1/messages", body=b"{}")[0], 401)
        for path in ("/api/placeholder-token", "/v1/messages/../api", "//v1/messages", "/v1%2Fmessages"):
            self.assertEqual(self.request("POST", path, {"Authorization": "Bearer caller-fixture"}, b"{}")[0], 404)
        self.assertEqual(self.request("GET", "/api/placeholder-token")[0], 404)
        self.assertFalse(Daemon.requests)

    def test_rejects_unsupported_request_encoding(self):
        self.assertEqual(self.request("POST", "/v1/messages", {
            "Authorization": "Bearer caller-fixture", "Content-Encoding": "gzip",
        }, b"{}")[0], 415)
        self.assertFalse(Daemon.requests)

    def test_rejects_non_ascii_content_length(self):
        self.assertEqual(self.request("POST", "/v1/messages", {
            "Authorization": "Bearer caller-fixture", "Content-Length": "²",
        }, b"{}")[0], 400)
        self.assertFalse(Daemon.requests)

    def test_stream_keepalive_reaches_client_before_upstream_finishes(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=2)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/messages", b'{"stream":true}',
                           {"Authorization": "Bearer caller-fixture"})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        ping = b"event: ping\ndata: {}\n\n"
        self.assertEqual(response.read(len(ping)), ping)
        self.assertFalse(Daemon.finish_stream.is_set())
        Daemon.finish_stream.set()
        self.assertEqual(response.read(), b"")

    def test_caller_revocation_takes_effect_without_gateway_restart(self):
        (self.tokens / "paseo").unlink()
        (self.tokens / "scheduler").write_text("replacement-fixture")
        self.assertEqual(self.request("POST", "/v1/messages",
                         {"Authorization": "Bearer caller-fixture"}, b"{}")[0], 401)
        self.assertFalse(Daemon.requests)
        self.assertEqual(self.request("POST", "/v1/messages",
                         {"Authorization": "Bearer replacement-fixture"}, b"{}")[0], 429)
