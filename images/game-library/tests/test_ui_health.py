"""The browser's health-only listener: it relays one GET /healthz to the browser process and
answers nothing else, so an uptime prober allowed to reach it cannot read library data."""
import http.client
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gamelib import ui

OK = b'{"status":"ok"}'
UNAVAILABLE = b'{"status":"unavailable"}'


class Stub:
    """Upstream stand-in that records every request line it receives."""

    def __init__(self, status=200, body=b'{"status":"ok","extra":"secret"}'):
        self.requests = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def handle_one_request(self):
                super().handle_one_request()
                if self.requestline:
                    stub.requests.append(self.requestline)

            def do_GET(self):
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("X-Upstream", "leak")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def relay():
    started = []

    def start(upstream_port, **kwargs):
        server = ui.serve_health(upstream_port=upstream_port, port=0, host="127.0.0.1", **kwargs)
        started.append(server)
        return server.server_address[1]

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


@pytest.fixture
def stub():
    servers = []

    def make(**kwargs):
        s = Stub(**kwargs)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


def call(port, method="GET", target="/healthz"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, target)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def test_upstream_ok_is_relayed_with_the_fixed_body(relay, stub):
    upstream = stub()
    status, headers, body = call(relay(upstream.port))
    assert (status, body) == (200, OK)
    assert headers["Content-Type"] == "application/json"
    assert "X-Upstream" not in headers
    assert upstream.requests == ["GET /healthz HTTP/1.1"]


def test_upstream_error_is_unavailable(relay, stub):
    upstream = stub(status=500, body=b"boom")
    status, headers, body = call(relay(upstream.port))
    assert (status, body) == (503, UNAVAILABLE)
    assert headers["Content-Type"] == "application/json"


def test_upstream_status_alone_decides(relay, stub):
    upstream = stub(status=200, body=b"<html>not json</html>")
    assert call(relay(upstream.port))[::2] == (200, OK)


def test_closed_upstream_port_is_unavailable(relay):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    assert call(relay(closed))[::2] == (503, UNAVAILABLE)


def test_silent_upstream_times_out_as_unavailable(relay):
    with socket.socket() as silent:  # accepts into the backlog, never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen(8)
        port = relay(silent.getsockname()[1], timeout=0.2)
        started = time.monotonic()
        assert call(port)[::2] == (503, UNAVAILABLE)
        assert time.monotonic() - started < 1.5


def test_malformed_upstream_response_is_unavailable(relay):
    with socket.socket() as bad:
        bad.bind(("127.0.0.1", 0))
        bad.listen(8)

        def garbage():
            conn, _ = bad.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(b"not http at all\r\n\r\n")

        threading.Thread(target=garbage, daemon=True).start()
        assert call(relay(bad.getsockname()[1]))[::2] == (503, UNAVAILABLE)


@pytest.mark.parametrize("target", [
    "/healthz?x=1", "/healthz/", "//healthz", "/", "/ui/", "/ui/data/games", "/ui/data/sources",
    "http://127.0.0.1:8081/ui/data/games", "http://127.0.0.1:8081/healthz",
])
def test_other_targets_are_not_found_without_upstream_calls(relay, stub, target):
    upstream = stub()
    status, _, body = call(relay(upstream.port), target=target)
    assert status == 404
    assert b"secret" not in body
    assert upstream.requests == []


@pytest.mark.parametrize("method", ["POST", "HEAD", "DELETE", "PUT", "OPTIONS"])
def test_other_methods_are_not_allowed_without_upstream_calls(relay, stub, method):
    upstream = stub()
    assert call(relay(upstream.port), method=method)[0] == 405
    assert upstream.requests == []


def test_server_header_hides_python(relay, stub):
    upstream = stub()
    port = relay(upstream.port)
    for target in ("/healthz", "/nope"):
        server = call(port, target=target)[1].get("Server", "")
        assert "Python" not in server
    assert "Python" not in call(port, method="POST")[1].get("Server", "")


def test_per_connection_timeout_is_five_seconds(relay, stub):
    upstream = stub()
    server_port = relay(upstream.port)
    assert server_port
    assert ui.HealthHandler.timeout == 5


def test_main_validates_before_listening(monkeypatch):
    calls = []
    monkeypatch.setattr(ui, "serve_health", lambda **kw: calls.append("serve_health"))
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: calls.append("uvicorn"))
    monkeypatch.setenv("GAMELIB_UI_API_URL", "ftp://nope")
    monkeypatch.setenv("GAMELIB_UI_READ_TOKEN", "test")
    with pytest.raises(ValueError):
        ui.main()
    assert calls == []


def test_main_starts_health_listener_before_uvicorn(monkeypatch):
    calls = []
    monkeypatch.setattr(ui, "serve_health", lambda **kw: calls.append(("serve_health", kw)))
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: calls.append(("uvicorn", kw)))
    monkeypatch.setenv("GAMELIB_UI_API_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("GAMELIB_UI_READ_TOKEN", "test")
    ui.main()
    assert [name for name, _ in calls] == ["serve_health", "uvicorn"]
    assert calls[1][1] == {"host": "0.0.0.0", "port": 8081}


def raw(port, request: bytes) -> bytes:
    """Send bytes as-is (http.client would normalise the target) and read until the server closes."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request)
        chunks = []
        while chunk := s.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks)


@pytest.mark.parametrize("target", [b"//healthz", b"///healthz"])
def test_leading_slashes_are_not_found_without_upstream_calls(relay, stub, target):
    upstream = stub()
    reply = raw(relay(upstream.port), b"GET " + target + b" HTTP/1.1\r\nHost: x\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 404 ")
    assert upstream.requests == []


def test_http09_request_is_not_relayed(relay, stub):
    upstream = stub()
    reply = raw(relay(upstream.port), b"GET /healthz\r\n")
    assert reply == b""  # closed without an answer: HTTP/0.9 has no status line to send
    assert upstream.requests == []


# --- HTTP/1.1, one request per connection (v0.9.2): blackbox probers reject HTTP/1.0 ----------

def responses(data: bytes) -> list[tuple[bytes, dict[str, str], bytes]]:
    """Split a byte stream into (status line, headers, body) responses using Content-Length.
    Bytes after the last complete response (if any) come back as a final ("", {}, rest) entry."""
    out = []
    while data:
        head, sep, rest = data.partition(b"\r\n\r\n")
        if not sep or not head.startswith(b"HTTP/"):
            out.append((b"", {}, data))
            break
        status, *lines = head.split(b"\r\n")
        headers = {k.strip().lower(): v.strip() for k, _, v in (l.decode("latin-1").partition(":") for l in lines)}
        length = int(headers.get("content-length", "0"))
        out.append((status, headers, rest[:length]))
        data = rest[length:]
    return out


def exchange(port, request: bytes, *, timeout=5.0) -> tuple[bytes, float]:
    """Send bytes as-is, read until the server closes; also return how long the close took."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        start = time.monotonic()
        s.sendall(request)
        chunks = []
        while chunk := s.recv(4096):
            chunks.append(chunk)
        return b"".join(chunks), time.monotonic() - start


def one_reply(data: bytes):
    replies = responses(data)
    assert len(replies) == 1, replies
    status, headers, body = replies[0]
    assert status, data
    return status, headers, body


GET = b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"


@pytest.mark.parametrize("case, request_bytes, code", [
    ("ok", GET, b"200"),
    ("down", GET, b"503"),
    ("not found", b"GET /ui/data/sources HTTP/1.1\r\nHost: x\r\n\r\n", b"404"),
    ("not allowed", b"POST /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n", b"405"),
    ("malformed", b"GET /healthz extra HTTP/1.1\r\nHost: x\r\n\r\n", b"400"),
])
def test_every_reply_is_http11_with_close_and_exact_length(relay, stub, case, request_bytes, code):
    if case == "down":
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            upstream_port = s.getsockname()[1]
    else:
        upstream_port = stub().port
    data, _ = exchange(relay(upstream_port), request_bytes)  # returns only once the server closes
    status, headers, body = one_reply(data)
    assert status.startswith(b"HTTP/1.1 " + code + b" ")
    assert headers["connection"] == "close"
    assert int(headers["content-length"]) == len(body) == len(data.partition(b"\r\n\r\n")[2])


@pytest.mark.parametrize("request_bytes, code", [
    (b"GET /healthz HTTP/x.y\r\n\r\n", b"400"),               # unreadable version
    (b"GARBAGE\r\n\r\n", b"400"),                              # wrong word count (one)
    (b"GET /healthz HTTP/1.1 extra\r\n\r\n", b"400"),          # wrong word count (four), unreadable version
    (b"POST /healthz\r\n", b"400"),                              # two words, not GET
    (b"GET /healthz HTTP/2.0\r\nHost: x\r\n\r\n", b"505"),     # version 2.0
    (b"GET /" + b"a" * 65536 + b" HTTP/1.1\r\n\r\n", b"414"),   # over-long request line
    (b"GET /healthz HTTP/1.1\r\nX: " + b"a" * 65536 + b"\r\n\r\n", b"431"),  # over-long header
])
def test_stdlib_error_replies_are_full_http11_replies(relay, stub, request_bytes, code):
    """Each std-lib send_error path, on any Python version: HTTP/1.1 status line, Connection: close,
    an exact Content-Length, and a close. No assertion on the reason text, which differs by release."""
    upstream = stub()
    data, _ = exchange(relay(upstream.port), request_bytes)  # returns only once the server closes
    status, headers, body = one_reply(data)
    assert status.startswith(b"HTTP/1.1 " + code + b" ")
    assert headers["connection"] == "close" and int(headers["content-length"]) == len(body)
    assert upstream.requests == []


def test_pipelined_second_request_after_health_is_ignored(relay, stub):
    upstream = stub()
    data, _ = exchange(relay(upstream.port), GET + b"GET /ui/data/sources HTTP/1.1\r\nHost: x\r\n\r\n")
    status, _, body = one_reply(data)
    assert status.startswith(b"HTTP/1.1 200 ") and body == OK
    assert upstream.requests == ["GET /healthz HTTP/1.1"]


def test_pipelined_health_after_another_path_is_ignored(relay, stub):
    upstream = stub()
    data, _ = exchange(relay(upstream.port), b"GET /ui/data/sources HTTP/1.1\r\nHost: x\r\n\r\n" + GET)
    status, _, _ = one_reply(data)
    assert status.startswith(b"HTTP/1.1 404 ")
    assert upstream.requests == []


def test_refused_post_body_is_never_read_as_a_request(relay, stub):
    upstream = stub()
    smuggled = b"GET /healthz HTTP/1.1\r\n\r\n"
    request = (b"POST /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: " + str(len(smuggled)).encode()
               + b"\r\n\r\n" + smuggled)
    data, _ = exchange(relay(upstream.port), request)
    status, _, _ = one_reply(data)
    assert status.startswith(b"HTTP/1.1 405 ")
    assert upstream.requests == []


@pytest.mark.parametrize("method, extra", [(b"GET", b""), (b"POST", b"Content-Length: 4\r\n")])
def test_expect_100_continue_gets_no_interim_response(relay, stub, method, extra):
    upstream = stub()
    request = method + b" /healthz HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\n" + extra + b"\r\n"
    data, _ = exchange(relay(upstream.port), request)
    assert b" 100 " not in data.split(b"\r\n", 1)[0]
    status, _, _ = one_reply(data)
    assert status.startswith(b"HTTP/1.1 200 " if method == b"GET" else b"HTTP/1.1 405 ")


def test_http10_client_gets_an_http11_status_line_and_a_close(relay, stub):
    upstream = stub()
    data, _ = exchange(relay(upstream.port), b"GET /healthz HTTP/1.0\r\n\r\n")
    status, headers, body = one_reply(data)
    assert status.startswith(b"HTTP/1.1 200 ") and body == OK
    assert headers["connection"] == "close"


def test_idle_connection_is_closed_by_the_socket_timeout(relay, stub, monkeypatch):
    monkeypatch.setattr(ui.HealthHandler, "timeout", 0.3)  # instead of waiting the real 5 s
    upstream = stub()
    data, waited = exchange(relay(upstream.port), b"")
    assert data == b"" and 0.2 < waited < 2
    assert upstream.requests == []


def test_http09_style_line_with_another_method_is_an_http11_400(relay, stub):
    upstream = stub()
    data, _ = exchange(relay(upstream.port), b"POST /healthz\r\n")  # returns only once the server closes
    status, headers, body = one_reply(data)
    assert status.startswith(b"HTTP/1.1 400 ")
    assert headers["connection"] == "close" and int(headers["content-length"]) == len(body)
    assert upstream.requests == []
