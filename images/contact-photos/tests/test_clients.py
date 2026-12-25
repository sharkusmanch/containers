import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from contact_photos import clients

SECRET = "s3cret-value"
CARD = "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:u-1\r\nFN:Caf\u00e9 & Co\r\nEND:VCARD\r\n"


@pytest.fixture
def server():
    """Replies from .replies[(method, path)], and keeps every request in .seen."""
    class Handler(BaseHTTPRequestHandler):
        def handle_any(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            httpd.seen.append((self.command, self.path, dict(self.headers), body))
            code, headers, reply = httpd.replies.get((self.command, self.path), (404, {}, b"nope"))
            self.send_response(code)
            for key, value in {**headers, "Content-Length": str(len(reply))}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(reply)
        do_GET = do_PUT = do_POST = do_PATCH = do_REPORT = handle_any

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    httpd.replies, httpd.seen = {}, []
    httpd.url = f"http://127.0.0.1:{httpd.server_port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()


def dav(server):
    return clients.Dav(server.url + "/user/contacts/", "robot", SECRET)


def test_immich_downloads(server):
    server.replies["GET", "/api/assets/a-1/thumbnail?size=preview"] = (200, {}, b"small")
    server.replies["GET", "/api/assets/a-1/original"] = (200, {}, b"big")
    immich = clients.Immich(server.url + "/api", SECRET)
    assert (immich.preview("a-1"), immich.original("a-1")) == (b"small", b"big")
    assert all(headers["X-Api-Key"] == SECRET for _, _, headers, _ in server.seen)


def test_the_cover_is_set_by_photo(server):
    server.replies["PATCH", "/api/people/p-1"] = (200, {}, b"{}")
    clients.Immich(server.url + "/api", SECRET).set_cover("p-1", "a-1")
    (_, _, headers, body), = server.seen
    assert (headers["X-Api-Key"], headers["Content-Type"], json.loads(body)) == (SECRET, "application/json", {"featureFaceAssetId": "a-1"})


def test_listing_reads_the_etag_with_the_card(server):
    server.replies["REPORT", "/user/contacts/"] = (207, {}, b"""<?xml version="1.0"?>
      <multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav"><response><href>/user/contacts/a%20b.vcf</href>
      <propstat><prop><getetag>"e1"</getetag><C:address-data>BEGIN:VCARD\nUID:u-1\nEND:VCARD\n</C:address-data></prop>
      </propstat></response></multistatus>""")
    server.replies["GET", "/user/contacts/a%20b.vcf"] = (200, {"ETag": '"e2"'}, CARD.encode())
    hrefs = dav(server).list()
    assert hrefs == {"u-1": "/user/contacts/a%20b.vcf"}
    card = dav(server).get(hrefs["u-1"])
    assert (card.etag, card.text) == ('"e2"', CARD)
    method, _, headers, body = server.seen[0]
    assert headers["Depth"] == "1" and b"addressbook-query" in body
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"robot:" + SECRET.encode()).decode()


def test_two_cards_with_one_uid_are_refused(server):
    item = """<response><href>/%s.vcf</href><propstat><prop><getetag>"e"</getetag><C:address-data>BEGIN:VCARD
UID:u-1
END:VCARD</C:address-data></prop></propstat></response>"""
    xml = '<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">' + item % "a" + item % "b" + "</multistatus>"
    server.replies["REPORT", "/user/contacts/"] = (207, {}, xml.encode())
    assert dav(server).list() == {"u-1": None}


def test_put_sends_if_match(server):
    server.replies["PUT", "/c.vcf"] = (201, {"ETag": '"e2"'}, b"")
    assert dav(server).put(clients.Card("/c.vcf", '"e1"', "old"), CARD) == '"e2"'
    method, _, headers, body = server.seen[0]
    assert headers["If-Match"] == '"e1"' and headers["Content-Type"].startswith("text/vcard")
    assert body.decode() == CARD


def test_put_on_a_changed_card(server):
    server.replies["PUT", "/c.vcf"] = (412, {}, b"")
    with pytest.raises(clients.Conflict):
        dav(server).put(clients.Card("/c.vcf", '"e1"', "old"), CARD)


def test_a_card_without_an_etag_is_never_written(server):
    with pytest.raises(clients.HttpError):
        dav(server).put(clients.Card("/c.vcf", "", "old"), CARD)
    assert server.seen == []


@pytest.mark.parametrize("code", [302, 401, 404, 500])
def test_errors_name_the_request_but_no_secret(server, code):
    server.replies["GET", "/api/assets/a-1/original"] = (code, {"Location": "http://other.test/"}, SECRET.encode())
    with pytest.raises(clients.HttpError) as error:
        clients.Immich(server.url + "/api", SECRET).original("a-1")
    assert str(error.value) == f"GET /api/assets/a-1/original: HTTP {code}"
    assert error.value.status == code


def test_no_answer_is_an_http_error():
    with pytest.raises(clients.HttpError) as error:
        clients.Immich("http://127.0.0.1:1/api", SECRET).original("a-1")
    assert SECRET not in str(error.value) and error.value.status is None


def test_notification(server):
    server.replies["POST", "/notify/key"] = (200, {}, b"")
    clients.notify(server.url + "/notify/key", "Title", ["one", "two"])
    assert json.loads(server.seen[0][3]) == {"title": "Title", "body": "one\ntwo", "type": "info", "format": "markdown"}
