"""The photo library's files, the address book and the push service, over HTTP."""
import base64
import json
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from . import vcard

DAV = "{DAV:}"
CARD = "{urn:ietf:params:xml:ns:carddav}"
QUERY = (b'<c:addressbook-query xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
         b"<prop><getetag/><c:address-data/></prop></c:addressbook-query>")


class HttpError(Exception):
    """Says which request failed, never what was sent or received."""

    def __init__(self, request, status, detail=""):
        super().__init__(f"{request}: " + (f"HTTP {status}" if status else detail or "no answer"))
        self.status = status


class Conflict(Exception):
    """The card changed after it was read."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):    # a redirect would carry the credentials along
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _request(method, url, headers, body=None):
    request = urllib.request.Request(url, body, headers, method=method)
    label = f"{method} {urllib.parse.urlsplit(url).path}"
    try:
        with _opener.open(request, timeout=60) as reply:
            return reply.headers, reply.read()
    except urllib.error.HTTPError as error:
        error.close()
        raise HttpError(label, error.code) from None
    except (OSError, EOFError) as error:
        raise HttpError(label, None, f"no answer ({type(error).__name__})") from None


class Immich:
    def __init__(self, api, key):
        self._api, self._headers = api.rstrip("/"), {"x-api-key": key}

    def preview(self, asset):
        return _request("GET", f"{self._api}/assets/{asset}/thumbnail?size=preview", self._headers)[1]

    def original(self, asset):
        return _request("GET", f"{self._api}/assets/{asset}/original", self._headers)[1]

    def set_cover(self, person, asset):
        """Show this photo for the person in Immich, cut to their face."""
        body = json.dumps({"featureFaceAssetId": asset}).encode()
        _request("PATCH", f"{self._api}/people/{person}", {**self._headers, "Content-Type": "application/json"}, body)


@dataclass(frozen=True)
class Card:
    href: str
    etag: str
    text: str


class Dav:
    """One address book."""

    def __init__(self, url, user, password):
        self._url = url
        self._headers = {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}

    def list(self):
        """{UID: href}; the href is None when several cards share the UID."""
        headers = {**self._headers, "Depth": "1", "Content-Type": "application/xml; charset=utf-8"}
        out = {}
        for item in ET.fromstring(_request("REPORT", self._url, headers, QUERY)[1]).iter(DAV + "response"):
            text = item.findtext(f".//{CARD}address-data")
            if text:
                uid = vcard.value(text, "UID")
                out[uid] = None if uid in out else item.findtext(DAV + "href")
        return out

    def get(self, href):
        headers, body = _request("GET", urllib.parse.urljoin(self._url, href), self._headers)
        return Card(href, headers.get("ETag") or "", body.decode())

    def put(self, card, text):
        """Replace the card, only if it is still the version that was read. Returns the new ETag, "" if the server sends none."""
        if not card.etag:
            raise HttpError(f"PUT {card.href}", None, "not sent, the card has no ETag")
        headers = {**self._headers, "If-Match": card.etag, "Content-Type": "text/vcard; charset=utf-8"}
        try:
            return _request("PUT", urllib.parse.urljoin(self._url, card.href), headers, text.encode())[0].get("ETag") or ""
        except HttpError as error:
            if error.status == 412:
                raise Conflict(str(error)) from None
            raise


def notify(url, title, lines):
    body = json.dumps({"title": title, "body": "\n".join(lines), "type": "info", "format": "markdown"}).encode()
    _request("POST", url, {"Content-Type": "application/json"}, body)
