"""Throttled, cached IGDB client (Twitch client-credentials, Apicalypse over urllib)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Callable

from .timeutil import fmt_ts, parse_ts

log = logging.getLogger("gamelib.igdb")

Transport = Callable[[str, str, bytes, dict], "tuple[int, bytes]"]

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
API_URL = "https://api.igdb.com/v4/"
GAME_FIELDS = ("name,slug,game_type,first_release_date,version_parent,version_title,parent_game,"
               "alternative_names.name,alternative_names.comment,game_localizations.name,"
               "bundles,remasters,remakes,ports,expanded_games")
# main game, bundle, standalone expansion, remake, remaster, expanded game, port
# (confirm against IGDB's game_types endpoint in Task 9)
SEARCH_TYPES = (0, 3, 4, 8, 9, 10, 11)
_BATCH = 100


class IgdbError(Exception):
    """An IGDB call failed; the caller should wait `retry_after` seconds before trying again."""

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def urllib_transport(timeout: float = 20.0) -> Transport:
    opener = urllib.request.build_opener(_NoRedirect)

    def send(method: str, url: str, body: bytes, headers: dict) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                if e.code == 429:  # the Transport contract has no headers: carry Retry-After as the body
                    return 429, (e.headers.get("Retry-After") or "").encode()
                return e.code, e.read()
        except (urllib.error.URLError, TimeoutError) as e:
            raise OSError(type(e).__name__) from None

    return send


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ascii_fragment(text: str) -> str | None:
    """Longest run of plain ASCII in `text` when it has non-ASCII letters, else None."""
    if all(ord(c) < 128 or not unicodedata.category(c).startswith("L") for c in text):
        return None
    runs = re.findall(r"[\x20-\x7e]+", text)
    best = max((r.strip() for r in runs), key=len, default="")
    return best if len(best) >= 3 else None


class Igdb:
    def __init__(self, conn_factory, client_id: str, client_secret: str, transport: Transport,
                 clock: Callable[[], datetime], sleep: Callable[[float], None],
                 min_interval: float = 0.5, cache_days: int = 30):
        self._conn_factory = conn_factory
        self._client_id = client_id
        self._client_secret = client_secret
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._min_interval = min_interval
        self._cache_ttl = timedelta(days=cache_days)
        self._token: str | None = None
        self._token_expires: datetime | None = None
        self._last_request: datetime | None = None

    def __repr__(self) -> str:
        return "Igdb()"

    # -- plumbing -----------------------------------------------------------------------------
    def _fail(self, what: str, status: int | None, data: bytes = b"") -> IgdbError:
        if status == 429:
            try:
                wait = float(data.decode().strip())
            except ValueError:
                wait = 10.0
            return IgdbError(f"IGDB rate limited ({what})", wait if wait > 0 else 10.0)
        if status is None or status >= 500:
            return IgdbError(f"IGDB unavailable ({what}, status {status})", 60)
        log.error("IGDB %s answered %s", what, status)
        return IgdbError(f"IGDB rejected {what} with status {status}", 3600)

    def _send(self, method: str, url: str, body: bytes, headers: dict, what: str) -> bytes:
        try:
            status, data = self._transport(method, url, body, headers)
        except OSError:
            raise self._fail(what, None) from None
        if status == 200:
            return data
        raise _Status(status, data)

    def _get_token(self, now: datetime) -> str:
        if self._token and self._token_expires and now < self._token_expires:
            return self._token
        form = urllib.parse.urlencode({"client_id": self._client_id, "client_secret": self._client_secret,
                                       "grant_type": "client_credentials"}).encode()
        try:
            data = self._send("POST", TOKEN_URL, form,
                              {"Content-Type": "application/x-www-form-urlencoded"}, "token request")
            payload = json.loads(data)
            token, ttl = payload["access_token"], float(payload.get("expires_in", 3600))
        except _Status as e:
            raise self._fail("token request", e.status, e.data) from None
        except (ValueError, KeyError, TypeError):
            raise IgdbError("IGDB token response unreadable", 60) from None
        self._token = token
        self._token_expires = now + timedelta(seconds=max(ttl - 60, 0))
        return token

    def _throttle(self) -> None:
        if self._last_request is not None:
            elapsed = (self._clock() - self._last_request).total_seconds()
            wait = self._min_interval - elapsed
            if wait > 0:
                self._sleep(min(wait, self._min_interval))  # clamp if the clock stepped backwards
        self._last_request = self._clock()

    def _fetch(self, endpoint: str, body: str) -> str:
        what = f"/{endpoint}"
        for attempt in (0, 1):
            token = self._get_token(self._clock())
            self._throttle()
            headers = {"Client-ID": self._client_id, "Authorization": f"Bearer {token}",
                       "Accept": "application/json", "Content-Type": "text/plain"}
            try:
                data = self._send("POST", API_URL + endpoint, body.encode(), headers, what)
                return data.decode("utf-8")
            except _Status as e:
                if e.status == 401 and attempt == 0:
                    self._token = None
                    continue
                raise self._fail(what, e.status, e.data) from None
        raise AssertionError("unreachable")

    # -- public -------------------------------------------------------------------------------
    def query(self, endpoint: str, body: str) -> list[dict]:
        key = hashlib.sha256((endpoint + body).encode()).hexdigest()
        now = self._clock()
        conn = self._conn_factory()
        try:
            row = conn.execute("SELECT body, fetched_at FROM igdb_cache WHERE request_hash=?",
                               (key,)).fetchone()
            if row is not None:
                try:
                    if now - parse_ts(row["fetched_at"]) < self._cache_ttl:
                        return json.loads(row["body"])
                except ValueError:
                    pass  # unreadable cache row: refetch
            text = self._fetch(endpoint, body)
            try:
                result = json.loads(text)
            except ValueError:
                raise IgdbError(f"IGDB /{endpoint} returned unreadable JSON", 60) from None
            if not isinstance(result, list):
                raise IgdbError(f"IGDB /{endpoint} returned an unexpected shape", 60)
            conn.execute("INSERT OR REPLACE INTO igdb_cache (request_hash, endpoint, body, fetched_at) "
                         "VALUES (?, ?, ?, ?)", (key, endpoint, text, fmt_ts(now)))
            return result
        finally:
            conn.close()

    def by_external(self, source_ids: tuple[int, ...], uids: list[str]) -> dict[str, int]:
        sources = ",".join(str(int(s)) for s in source_ids)
        out: dict[str, int] = {}
        for i in range(0, len(uids), _BATCH):
            chunk = uids[i:i + _BATCH]
            listing = ",".join(_quote(u) for u in chunk)
            body = (f"fields game,uid,external_game_source; where uid = ({listing}) & "
                    f"external_game_source = ({sources}); limit 500;")
            for r in self.query("external_games", body):
                game = r.get("game")
                if isinstance(game, int) and r.get("uid") is not None:
                    out.setdefault(str(r["uid"]), game)
        return out

    def games(self, ids: list[int]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(ids), _BATCH):
            listing = ",".join(str(int(g)) for g in ids[i:i + _BATCH])
            out += self.query("games", f"fields {GAME_FIELDS}; where id = ({listing}); limit 500;")
        return out

    def bundle_contents(self, bundle_id: int) -> list[dict]:
        return self.query("games", f"fields {GAME_FIELDS}; where bundles = ({int(bundle_id)}); limit 500;")

    def search(self, text: str, limit: int = 10) -> list[dict]:
        types = ",".join(str(t) for t in SEARCH_TYPES)
        found = self.query("games", f"search {_quote(text)}; fields {GAME_FIELDS}; "
                                    f"where game_type = ({types}); limit {int(limit)};")
        fragment = _ascii_fragment(text)
        if fragment:
            more = self.query("games", f"fields {GAME_FIELDS}; where name ~ *{_quote(fragment)}* & "
                                       f"game_type = ({types}); limit {int(limit)};")
            seen = {g.get("id") for g in found}
            found = found + [g for g in more if g.get("id") not in seen]
        return found


class _Status(Exception):
    def __init__(self, status: int, data: bytes):
        self.status = status
        self.data = data
