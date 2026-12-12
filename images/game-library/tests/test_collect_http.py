"""The collector's urllib clients against a throwaway server on the loopback interface."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gamelib.collect.run import _urllib_api, _urllib_fetch, collect, main
from test_collect_run import SW, XW, at, full_feeds


class Script:
    """What the server answers, and what it was asked."""

    def __init__(self):
        self.reply = (200, {}, b"{}")
        self.seen = []
        self.auth = []


@pytest.fixture
def server():
    script = Script()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            self.seen_body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            script.seen.append((self.command, self.path))
            script.auth.append(self.headers.get("Authorization"))
            status, headers, body = script.reply
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if "Content-Length" not in headers:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_PUT = do_POST = _answer

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    script.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield script
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


# --- The API client ---------------------------------------------------------------------
def test_api_client_does_not_follow_a_redirect(server):
    # POST + 302 is the case urllib would follow (as a GET) if a redirect handler were installed
    server.reply = (302, {"Location": server.url + "/elsewhere"}, b"")
    status, body = _urllib_api(server.url, "tok")("POST", "/v1/sources/s/attempts", {})
    assert (status, body) == (302, {})
    assert server.seen == [("POST", "/v1/sources/s/attempts")]


def test_a_redirecting_api_is_exit_1_and_the_collector_still_visits_both_sources(server, capsys):
    server.reply = (302, {"Location": server.url + "/login"}, b"")
    assert collect(full_feeds(), _urllib_api(server.url, "tok"), "https://feeds.example", lambda: at("10:00")) == 1
    assert [p for _, p in server.seen] == [f"/v1/sources/{SW}/snapshot", f"/v1/sources/{XW}/snapshot"]
    assert len(capsys.readouterr().out.strip().splitlines()) == 2


@pytest.mark.parametrize("body", [b"<html>oops</html>", b"", b"\xff\xfe", b"[1, 2]", b"7", b'{"a": '])
def test_a_200_that_is_not_a_json_object_reads_as_an_empty_answer(server, body):
    server.reply = (200, {}, body)
    assert _urllib_api(server.url, "tok")("POST", "/v1/sources/s/attempts", {}) == (200, {})


def test_a_200_that_is_not_json_is_exit_1(server):
    server.reply = (200, {}, b"<html>oops</html>")
    assert collect(full_feeds(), _urllib_api(server.url, "tok"), "https://feeds.example", lambda: at("10:00")) == 1


def test_a_json_object_answer_is_passed_through_with_its_status(server):
    server.reply = (409, {}, b'{"error": "older_generation"}')
    assert _urllib_api(server.url, "tok")("PUT", "/p", {}) == (409, {"error": "older_generation"})


def test_an_answer_cut_short_surfaces_as_oserror(server):
    # Content-Length promises 100 bytes, the body has 3: http.client raises IncompleteRead, an HTTPException
    server.reply = (200, {"Content-Length": "100"}, b"{}\n")
    with pytest.raises(OSError):
        _urllib_api(server.url, "tok")("PUT", "/p", {})


# --- The fetch client ---------------------------------------------------------------------
def test_fetch_answers_a_redirect_to_another_origin_as_its_status(server):
    server.reply = (302, {"Location": "http://example.invalid/x"}, b"")
    got = _urllib_fetch(server.url + "/wishlist.json")
    assert (got.status, got.body) == (302, b"")
    assert server.seen == [("GET", "/wishlist.json")]


def test_fetch_with_redirects_off_answers_even_a_same_origin_redirect_as_its_status(server):
    server.reply = (302, {"Location": server.url + "/b"}, b"")
    assert _urllib_fetch(server.url + "/a", follow_same_host_redirects=False).status == 302
    assert server.seen == [("GET", "/a")]


def test_fetch_answers_a_200_with_its_body_and_last_modified(server):
    server.reply = (200, {"Last-Modified": "Thu, 03 Dec 2026 17:30:06 GMT"}, b"[]")
    got = _urllib_fetch(server.url + "/wishlist.json")
    assert (got.status, got.body, got.modified) == (200, b"[]", "Thu, 03 Dec 2026 17:30:06 GMT")


def test_fetch_of_an_answer_cut_short_surfaces_as_oserror(server):
    server.reply = (200, {"Content-Length": "100"}, b"[]")
    with pytest.raises(OSError):
        _urllib_fetch(server.url + "/wishlist.json")


def test_the_token_reaches_the_service_and_never_the_output(server, capsys):
    """Through main(): the token goes into the Authorization header and nowhere into stdout or stderr."""
    token = "tok-9f3a1c-do-not-print"
    server.reply = (409, {}, b'{"error": "surprise", "message": "' + token.encode() + b'"}')
    env = {"GAMELIB_FEEDS_BASE": server.url, "GAMELIB_API_URL": server.url, "GAMELIB_COLLECT_TOKEN": token}
    assert main(env) == 1
    assert f"Bearer {token}" in server.auth  # the code under test did receive and send the token
    cap = capsys.readouterr()
    assert cap.out.strip() and token not in cap.out + cap.err
