"""Throttled, cached IGDB client (Twitch client-credentials, Apicalypse over urllib)."""

from __future__ import annotations

import hashlib
import http.client
import math
import time
from email.utils import parsedate_to_datetime
import json
import logging
import re
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Callable

from .normalize import QUOTES, TRADEMARKS
from .timeutil import fmt_ts, parse_ts

log = logging.getLogger("gamelib.igdb")

Transport = Callable[[str, str, bytes, dict[str, str]], "tuple[int, bytes, dict[str, str]]"]

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
API_URL = "https://api.igdb.com/v4/"
GAME_FIELDS = ("name,slug,game_type,first_release_date,version_parent,version_title,parent_game,"
               "alternative_names.name,alternative_names.comment,game_localizations.name,"
               "bundles,remasters,remakes,ports,expanded_games")
# main game, bundle, standalone expansion, remake, remaster, expanded game, port
# (ids confirmed against IGDB's game_types endpoint: tests/fixtures/igdb/game_types.json)
SEARCH_TYPES = (0, 3, 4, 8, 9, 10, 11)
_BATCH = 100
_MAX_TOKEN_TTL = 86400 * 60  # longest token life used (Twitch's own varies around it)


class IgdbError(Exception):
    """An IGDB call failed; the caller should wait `retry_after` seconds before trying again.

    `transient` (the default) means IGDB or the way to it is unwell (outage, rate limit, token trouble):
    every call would fail alike, so a batch should stop. False means IGDB rejected this query itself (a
    4xx other than 401/429 from the API): other queries may well succeed (ruling I11)."""

    def __init__(self, message: str, retry_after: float, transient: bool = True):
        super().__init__(message)
        self.retry_after = retry_after
        self.transient = transient


class Throttle:
    """Request spacing shared by several `Igdb` clients (threads): the lock is held while a client waits
    for its turn, so no two of them send requests closer than their `min_interval`."""

    def __init__(self):
        self.lock = threading.Lock()
        self.last: float | None = None  # monotonic time of the latest request any sharer sent


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def urllib_transport(timeout: float = 20.0) -> Transport:
    opener = urllib.request.build_opener(_NoRedirect)

    def send(method: str, url: str, body: bytes, headers: dict[str, str]):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            try:
                with opener.open(req, timeout=timeout) as r:
                    return r.status, r.read(), {k.lower(): v for k, v in r.headers.items()}
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as e:
            name = type(e).__name__
        raise OSError(name)

    return send


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# Typographic quotes as ASCII ones, trademark signs dropped: IGDB's search finds nothing for TA's
# "Assassin’s Creed® IV: Black Flag" (Task 9, recorded) but finds "Assassin's Creed IV: Black Flag".
_SEARCH_FOLD = str.maketrans({**QUOTES, **dict.fromkeys(TRADEMARKS)})


def _search_text(text: str) -> str:
    return text.translate(_SEARCH_FOLD).strip()


def _ascii_fragments(text: str) -> list[str]:
    """Plain-ASCII runs (3+ chars) of `text` when it has non-ASCII letters, else []."""
    if all(ord(c) < 128 or not unicodedata.category(c).startswith("L") for c in text):
        return []
    runs = (r.strip() for r in re.findall(r"[\x20-\x7e]+", text))
    return [r for r in runs if len(r) >= 3]


def _retry_after(value: str | None, now: datetime) -> float:
    """Seconds from a Retry-After header (delta-seconds or HTTP-date): finite, > 0, at most 3600."""
    if value:
        try:
            wait = float(value.strip())
        except ValueError:
            try:
                wait = (parsedate_to_datetime(value) - now).total_seconds()
            except (TypeError, ValueError, IndexError):
                wait = 0.0
        if math.isfinite(wait) and wait > 0:
            return min(wait, 3600.0)
    return 10.0


class Igdb:
    def __init__(self, conn_factory, client_id: str, client_secret: str, transport: Transport,
                 clock: Callable[[], datetime], sleep: Callable[[float], None],
                 min_interval: float = 0.5, cache_days: int = 30,
                 monotonic: Callable[[], float] = time.monotonic,
                 observer: Callable[[str], None] | None = None, throttle: Throttle | None = None):
        """`observer`, when given, hears every `query`'s outcome: `ok` (IGDB answered), `cached` (served
        from the cache) or `error` (an `IgdbError` was raised). `throttle`, when given, spaces this client's
        requests together with every other client sharing it; without it the client spaces only its own."""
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
        self._monotonic = monotonic
        self._last_request: float | None = None
        self._observer = observer
        self._shared = throttle

    def __repr__(self) -> str:
        return "Igdb()"

    def _observe(self, outcome: str) -> None:
        if self._observer is not None:
            self._observer(outcome)

    # -- plumbing -----------------------------------------------------------------------------
    def _fail(self, what: str, status: int | None, headers: dict[str, str] | None = None,
              query: bool = False) -> IgdbError:
        """The error for a failed call; `query` marks an API query (not the token request), whose 4xx
        rejection is specific to that query and so not transient."""
        if status == 429:
            wait = _retry_after((headers or {}).get("retry-after"), self._clock())
            return IgdbError(f"IGDB rate limited ({what})", wait)
        if status is None:
            return IgdbError(f"IGDB unreachable or truncated response ({what})", 60)
        if status >= 500:
            return IgdbError(f"IGDB unavailable ({what}, status {status})", 60)
        log.error("IGDB %s answered %s", what, status)
        rejected = query and 400 <= status < 500 and status not in (401, 429)
        return IgdbError(f"IGDB rejected {what} with status {status}", 3600, transient=not rejected)

    def _send(self, method: str, url: str, body: bytes, headers: dict[str, str]):
        """(status, body, headers), or None when the transport could not complete."""
        try:
            return self._transport(method, url, body, headers)
        except OSError:
            return None

    def _get_token(self, now: datetime) -> str:
        if self._token and self._token_expires and now < self._token_expires:
            return self._token
        form = urllib.parse.urlencode({"client_id": self._client_id, "client_secret": self._client_secret,
                                       "grant_type": "client_credentials"}).encode()
        what = "token request"
        resp = self._send("POST", TOKEN_URL, form, {"Content-Type": "application/x-www-form-urlencoded"})
        if resp is None:
            raise self._fail(what, None)
        status, data, hdrs = resp
        if status != 200:
            raise self._fail(what, status, hdrs)
        token = ttl = None
        try:
            payload = json.loads(data)
            token, ttl = payload["access_token"], float(payload.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError, AttributeError):
            token = None
        if token is not None and not (math.isfinite(ttl) and ttl > 0):
            token = None
        if token is None:
            raise IgdbError("IGDB token response unreadable", 60)
        ttl = min(ttl, _MAX_TOKEN_TTL)  # Twitch answers ~55-65 days; a longer life is cut, never refused
        self._token = token
        self._token_expires = now + timedelta(seconds=max(ttl - 60, 0))
        return token

    def _throttle(self) -> None:
        if self._shared is not None:
            with self._shared.lock:
                if self._shared.last is not None:
                    wait = self._min_interval - (self._monotonic() - self._shared.last)
                    if wait > 0:
                        self._sleep(min(wait, self._min_interval))
                self._shared.last = self._monotonic()
            return
        if self._last_request is not None:
            wait = self._min_interval - (self._monotonic() - self._last_request)
            if wait > 0:
                self._sleep(min(wait, self._min_interval))
        self._last_request = self._monotonic()

    def _fetch(self, endpoint: str, body: str) -> str:
        what = f"/{endpoint}"
        for attempt in (0, 1):
            token = self._get_token(self._clock())
            self._throttle()
            headers = {"Client-ID": self._client_id, "Authorization": f"Bearer {token}",
                       "Accept": "application/json", "Content-Type": "text/plain"}
            resp = self._send("POST", API_URL + endpoint, body.encode(), headers)
            if resp is None:
                raise self._fail(what, None)
            status, data, hdrs = resp
            if status == 200:
                text = None
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    pass
                if text is None:
                    raise IgdbError(f"IGDB {what} returned undecodable text", 60)
                return text
            if status == 401 and attempt == 0:
                self._token = None
                continue
            raise self._fail(what, status, hdrs, query=True)
        raise AssertionError("unreachable")

    # -- public -------------------------------------------------------------------------------
    def query(self, endpoint: str, body: str) -> list[dict]:
        key = hashlib.sha256((endpoint + body).encode()).hexdigest()
        now = self._clock()
        conn = self._conn_factory()
        try:
            cur = conn.execute("SELECT body, fetched_at FROM igdb_cache WHERE request_hash=?", (key,))
            row = cur.fetchone()
            cur.fetchall()
            cur.close()
            if row is not None:
                cached = None
                try:
                    if now - parse_ts(row["fetched_at"]) < self._cache_ttl:
                        cached = json.loads(row["body"])
                except ValueError:
                    pass  # unreadable cache row: refetch
                if cached is not None:
                    self._observe("cached")
                    return cached
            try:
                text = self._fetch(endpoint, body)
                result = None
                try:
                    result = json.loads(text)
                except ValueError:
                    pass
                if result is None:
                    raise IgdbError(f"IGDB /{endpoint} returned unreadable JSON", 60)
                if not isinstance(result, list):
                    raise IgdbError(f"IGDB /{endpoint} returned an unexpected shape", 60)
            except IgdbError:
                self._observe("error")
                raise
            self._observe("ok")
            conn.execute("INSERT OR REPLACE INTO igdb_cache (request_hash, endpoint, body, fetched_at) "
                         "VALUES (?, ?, ?, ?)", (key, endpoint, text, fmt_ts(now)))
            return result
        finally:
            conn.close()

    def by_external(self, source_ids: tuple[int, ...], uids: list[str]) -> dict[str, int]:
        """uid -> IGDB game id. A uid whose rows name more than one game is left out: picking one would be a
        guess reported at confidence 1.0, so the title path decides instead."""
        if not source_ids or not uids:
            return {}
        sources = ",".join(str(int(s)) for s in source_ids)
        found: dict[str, set[int]] = {}
        for i in range(0, len(uids), _BATCH):
            listing = ",".join(_quote(u) for u in uids[i:i + _BATCH])
            body = (f"fields game,uid,external_game_source; where uid = ({listing}) & "
                    f"external_game_source = ({sources}); sort id asc; limit 500;")
            for r in self.query("external_games", body):
                game = r.get("game")
                if isinstance(game, int) and r.get("uid") is not None:
                    found.setdefault(str(r["uid"]), set()).add(game)
        return {uid: next(iter(games)) for uid, games in found.items() if len(games) == 1}

    def games(self, ids: list[int]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(ids), _BATCH):
            listing = ",".join(str(int(g)) for g in ids[i:i + _BATCH])
            out += self.query("games", f"fields {GAME_FIELDS}; where id = ({listing}); limit 500;")
        return out

    def bundle_contents(self, bundle_id: int) -> list[dict]:
        return self.query("games", f"fields {GAME_FIELDS}; where bundles = ({int(bundle_id)}); limit 500;")

    def search(self, text: str, limit: int = 10) -> list[dict]:
        """Games whose name IGDB's search matches, of the `SEARCH_TYPES`; [] without a request when nothing
        is left of `text` once folded (`_search_text`)."""
        text = _search_text(text)
        if not text:
            return []
        types = ",".join(str(t) for t in SEARCH_TYPES)
        found = self.query("games", f"search {_quote(text)}; fields {GAME_FIELDS}; "
                                    f"where game_type = ({types}); limit {int(limit)};")
        fragments = _ascii_fragments(text)
        if fragments:
            match = " & ".join(f"name ~ *{_quote(f)}*" for f in fragments)
            more = self.query("games", f"fields {GAME_FIELDS}; where {match} & "
                                       f"game_type = ({types}); limit {int(limit)};")
            seen = {g.get("id") for g in found}
            found = found + [g for g in more if g.get("id") not in seen]
        return found
