import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from gamelib.ui import create_app


@pytest.fixture
def browser(tmp_path):
    hits = []
    behavior = {"status": 200, "body": {"games": [], "total": 0}}

    class Origin(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, self.headers))
            self.send_response(behavior["status"])
            self.send_header("Content-Type", behavior.get("type", "application/json"))
            self.send_header("Location", "/forbidden")
            self.send_header("Set-Cookie", "private=upstream")
            self.end_headers()
            self.wfile.write(json.dumps(behavior["body"]).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    (tmp_path / "index.html").write_text("<h1>library</h1>")
    (tmp_path / "favicon.svg").write_text("<svg/>")
    try:
        app = create_app(f"http://127.0.0.1:{server.server_port}", "ui-test-secret", assets=tmp_path)
        with TestClient(app) as client:
            yield client, hits, behavior
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_browser_assets_and_health_are_local(browser):
    client, hits, _ = browser
    assert client.get("/ui/").text == "<h1>library</h1>"
    assert client.get("/ui/favicon.svg").headers["content-type"].startswith("image/svg+xml")
    assert client.get("/favicon.ico").content == client.get("/ui/favicon.svg").content
    assert client.get("/ui", follow_redirects=False).headers["location"] == "/ui/"
    assert client.get("/healthz").status_code == 200
    assert not hits


@pytest.mark.parametrize(("path", "target"), [
    ("/ui/data/games?q=AC+%26+IV&platform=xbox-one&platform=windows&offset=0",
     "/v1/games?q=AC+%26+IV&platform=xbox-one&platform=windows&offset=0"),
    ("/ui/data/games?list=wishlist&wishlist_store=xbox&owned=false",
     "/v1/games?list=wishlist&wishlist_store=xbox&owned=false"),
    ("/ui/data/games?list=library&owned=true&limit=1",  # the Library tab's owned count
     "/v1/games?list=library&owned=true&limit=1"),
    ("/ui/data/games/2", "/v1/games/2"),
    ("/ui/data/sources", "/v1/sources"),
])
def test_browser_gets_only_library_json_with_its_own_credentials(browser, path, target):
    client, hits, state = browser
    response = client.get(path, headers={"Cookie": "session=browser", "Authorization": "Bearer unrelated"})
    assert response.status_code == 200 and response.json() == state["body"]
    assert len(hits) == 1
    requested, headers = hits[0]
    assert requested == target
    assert headers["Authorization"] == "Bearer ui-test-secret"
    assert not headers.get("Cookie")
    assert "set-cookie" not in response.headers
    assert "location" not in response.headers
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/ui/data/games"), ("PUT", "/ui/data/games/11"), ("GET", "/ui/data/review"),
    ("GET", "/ui/data/games/11/aliases"), ("GET", "/openapi.json"), ("GET", "/v1/sources"),
    ("GET", "/ui/data/games?unexpected=1"), ("GET", "/ui/data/games/1?admin=true"),
    ("GET", "/ui/data/sources?anything=1"), ("GET", "/ui/data/games/0"),
    ("GET", "/ui/data/games/555555555555555555555555"),
    ("GET", "/ui/data/games/" + "1" * 4400),
])
def test_other_routes_and_methods_do_not_reach_library(browser, method, path):
    client, hits, _ = browser
    assert 400 <= client.request(method, path).status_code < 500
    assert not hits


@pytest.mark.parametrize(("upstream", "expected"), [(302, 502), (404, 404), (503, 503), (401, 502)])
def test_redirects_and_upstream_errors_are_sanitized(browser, upstream, expected):
    client, hits, state = browser
    state.update(status=upstream, body={"error": "private server diagnostic"})
    response = client.get("/ui/data/games/1")
    assert response.status_code == expected
    assert len(hits) == 1 and "location" not in response.headers
    assert "private server diagnostic" not in response.text


def test_new_answer_fields_pass_through_unchanged(browser):
    client, _, state = browser
    state["body"] = {"total": 1, "games": [{"id": 1, "match_state": "needs_review", "snapshot_only": True,
                                            "snapshot_as_of": "2026-12-01T01:07:32.000000Z"}]}
    assert client.get("/ui/data/games").json() == state["body"]


def test_unexpected_upstream_content_is_not_served_as_data(browser):
    client, _, state = browser
    state.update(type="text/html", body="signed out")
    assert client.get("/ui/data/games").status_code == 502


def test_collection_tabs_link_to_the_full_collection():
    from html.parser import HTMLParser
    from urllib.parse import urljoin, urlsplit

    from gamelib.ui import ASSETS

    class CollectionLinks(HTMLParser):
        def __init__(self):
            super().__init__()
            self.destinations = {}

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "a" and "data-list" in attrs:
                current = "https://library.test/ui/?q=Grand+theft&status=owned&offset=30"
                self.destinations[attrs["data-list"]] = urlsplit(urljoin(current, attrs["href"])).query

    links = CollectionLinks()
    links.feed((ASSETS / "index.html").read_text())
    assert links.destinations == {"": "", "library": "list=library", "wishlist": "list=wishlist"}


def test_browser_q_with_surrogate_bytes_is_not_a_500(browser):
    client, hits, _ = browser
    # Recorded, not changed: the bytes decode to U+FFFD, which is forwarded re-encoded.
    response = client.get("/ui/data/games?q=x%ED%A0%80")
    assert response.status_code == 200
    assert hits[-1][0] == "/v1/games?q=x" + "%EF%BF%BD" * 3
