"""HTTP layer: authentication, validation and status codes over the pure modules."""
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response

from .auth import Principal, principal_from
from . import lookup, manual, review
from .collection import xbox_rows
from .config import Settings
from .copies import FORMATS, STATUSES
from .db import connect, migrate
from .games import record_type
from .igdb import Igdb, IgdbError, Throttle, Transport, urllib_transport
from .ingest import IngestRefused, apply_snapshot, report_failed_attempt
from .match.rules import matcher_scope
from .metrics import IgdbStats, render as render_metrics
from .overrides import UnknownEntry, set_ignored, set_title
from .readiness import all_states
from .resolve import Worker, mark_missing
from .sources import ensure_sources
from .timeutil import fmt_ts
from .titles import title_rows


log = logging.getLogger("gamelib.api")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


LISTS = ("library", "wishlist")
TITLE_QUERY_KEYS = {"list", "status", "exclude_format", "require"}
MATCH_QUERY_KEYS = {"title", "require", "kind"}
MATCH_BODY_KEYS = {"titles", "aliases", "require", "kind"}
GAMES_QUERY_KEYS = {"q", "list", "wishlist_store", "owned", "status", "platform", "format", "kind", "limit", "offset"}
REVIEW_QUERY_KEYS = {"source", "limit", "offset"}
# Measured on the real library (~3,200 held games): each spelling costs ~0.7 s on a full core and ~1.5 s at a
# 500m CPU limit, 98% of it difflib scoring in rules.match_title against every indexed title. A full batch can
# therefore pass the gateway's timeout; the README tells clients to send at most ~10 titles per request.
MAX_MATCH_TITLES = 50
MAX_MATCH_ALIASES = 50  # spellings added by `aliases`, over the whole batch
DEFAULT_PAGE, MAX_PAGE = 50, 500
MAX_JSON_DEPTH = 32  # real payloads nest 4 deep; json and the content hash recurse per level
_JSON_OUTSIDE = re.compile(r'["\[\]{}]')  # next quote or bracket outside a string
_JSON_INSIDE = re.compile(r'[^"\\]*+(?:\\.[^"\\]*+)*+', re.DOTALL)  # a string's body, escapes included
CONFLICT_CODES = {"older_generation", "generation_conflict", "stale_success",
                  "held_shrink", "held_empty"}


def _csv(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


def _values(raw: list[str] | None) -> list[str] | None:
    """Repeated and comma-separated values, empty pieces dropped; None when absent."""
    if raw is None:
        return None
    return [p for v in raw for p in _csv(v)]


def _json_depth(text: str) -> int:
    """Deepest container nesting in JSON text, in one linear, non-recursive pass without parsing.

    Brackets count only outside strings; a backslash escapes the next character inside one.
    Stops once the depth exceeds MAX_JSON_DEPTH, once it goes negative (more closing than
    opening brackets), or at an unterminated string (the parser then rejects the body). Each string is consumed by one anchored, possessive match.
    """
    depth = deepest = pos = 0
    while (m := _JSON_OUTSIDE.search(text, pos)) is not None:
        ch, pos = m.group(), m.end()
        if ch == '"':
            pos = _JSON_INSIDE.match(text, pos).end()
            if pos >= len(text) or text[pos] != '"':
                break  # unterminated string (or a final lone backslash)
            pos += 1  # the closing quote
        elif ch in "[{":
            depth += 1
            deepest = max(deepest, depth)
            if deepest > MAX_JSON_DEPTH:
                break
        else:
            depth -= 1
            if depth < 0:
                break  # unbalanced: not JSON, and the parser rejects it
    return deepest


def _bad_query(error: str, message: str) -> HTTPException:
    return HTTPException(400, {"error": error, "message": message})


def _invalid(message: str) -> HTTPException:
    return HTTPException(422, {"error": "invalid", "message": message})


def _encodable(text: str) -> bool:
    """False for a lone surrogate, which the JSON parser accepts but SQLite cannot store."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _no_extra_keys(request: Request, allowed: set[str]) -> None:
    extra = sorted(set(request.query_params.keys()) - allowed)
    if extra:
        raise _bad_query("bad_query", f"unknown query parameter {extra}")


def _page(limit: list[str] | None, offset: list[str] | None) -> tuple[int, int]:
    """`limit` 1..MAX_PAGE (default DEFAULT_PAGE) and `offset` >= 0, each given at most once."""
    def one(raw, name, default):
        if raw is None:
            return default
        if len(raw) != 1 or not raw[0].strip().isdigit():
            raise _bad_query("bad_page", f"{name} must be one non-negative integer")
        return int(raw[0])
    lim, off = one(limit, "limit", DEFAULT_PAGE), one(offset, "offset", 0)
    if not 1 <= lim <= MAX_PAGE:
        raise _bad_query("bad_page", f"limit must be 1 to {MAX_PAGE}")
    return lim, off


def _kinds(raw: list[str] | None) -> tuple[str, ...]:
    kinds = _values(raw)
    if kinds is None:
        return ("game",)
    bad = [k for k in kinds if k not in lookup.KINDS]
    if bad or not kinds:
        raise _bad_query("bad_kind", f"unknown kind {bad or raw!r}")
    return tuple(kinds)


def _strings(value, name: str, *, max_items: int | None = None) -> list[str]:
    """A JSON list of non-blank strings, or 422."""
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise _invalid(f"{name} must be a list of non-empty strings")
    if max_items is not None and len(value) > max_items:
        raise _invalid(f"{name} holds more than {max_items} items")
    return value


def _match_body(payload) -> tuple[list[str], dict[str, list[str]], list[str], list[str] | None]:
    """(titles, aliases, require, kind) of a POST /v1/match body, or 422."""
    if not isinstance(payload, dict):
        raise _invalid("body must be a JSON object")
    extra = sorted(set(payload) - MATCH_BODY_KEYS)
    if extra:
        raise _invalid(f"unknown keys {extra}")
    titles = _strings(payload.get("titles"), "titles", max_items=MAX_MATCH_TITLES)
    if not titles:
        raise _invalid("titles must not be empty")
    if not all(_encodable(t) for t in titles):  # titles are echoed back; a lone surrogate cannot be encoded
        raise _invalid("titles must be valid Unicode")
    aliases = payload.get("aliases", {})
    if not isinstance(aliases, dict):
        raise _invalid("aliases must be an object of title -> list of spellings")
    known = set(titles)
    for title, spellings in aliases.items():
        if title not in known:
            raise _invalid("every aliases key must be one of the titles")
        _strings(spellings, "each aliases value")
    if sum(len(v) for v in aliases.values()) > MAX_MATCH_ALIASES:
        raise _invalid(f"aliases hold more than {MAX_MATCH_ALIASES} spellings")
    require = _strings(payload.get("require", []), "require")
    kind = _strings(payload["kind"], "kind") if "kind" in payload else None
    if kind is not None and (not kind or any(k not in lookup.KINDS for k in kind)):
        raise _invalid(f"kind must be among {list(lookup.KINDS)}")
    return titles, aliases, require, kind


def _check_snapshot_shape(payload) -> None:
    """Reject wrong JSON types here so they never reach ingest as a 500."""
    if not isinstance(payload, dict):
        raise _invalid("body must be a JSON object")
    entries = payload.get("entries")
    if isinstance(entries, list):
        for e in entries:
            if not isinstance(e, dict):
                continue  # ingest reports malformed entries as invalid
            for name in ("title", "kind"):
                if e.get(name) is not None and not isinstance(e[name], str):
                    raise _invalid(f"entry {name} must be a string or null")


def create_app(settings: Settings, clock: Callable[[], datetime] = utc_now,
               igdb_transport: Transport | None = None) -> FastAPI:
    """With IGDB credentials the app holds one `Igdb` client for review imports (used under a lock) and,
    when `settings.resolver` is on, runs the resolver `Worker` (its own `Igdb` and connections) from start-up
    to shutdown. Both report to one `IgdbStats` for `/metrics`, share the SQLite response cache, and space
    their requests through one `Throttle`, so together they stay at the 2 requests a second the service
    allows itself."""
    stats = IgdbStats(clock)
    throttle = Throttle()
    transport = igdb_transport if igdb_transport is not None else (urllib_transport() if settings.has_igdb else None)

    def new_igdb() -> Igdb:
        return Igdb(lambda: connect(settings.db_path), settings.igdb_client_id, settings.igdb_client_secret,
                    transport, clock, time.sleep, observer=stats.observe, throttle=throttle)

    review_igdb = new_igdb() if settings.has_igdb else None
    review_igdb_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_app):
        with closing(connect(settings.db_path)) as conn:
            migrate(conn)
            ensure_sources(conn, settings.sources)
            marked = mark_missing(conn, clock())  # entries from before the upgrade: queryable at once, resolver or not
        worker = None
        if settings.resolver:
            worker = Worker(lambda: connect(settings.db_path), new_igdb, clock=clock)
            worker.start()
        log.info("started: %d sources, resolver %s, %d stored entries newly pending", len(settings.sources),
                 "on" if worker is not None else "off", marked)
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    # No slash redirects: behind the TLS proxy they named a plain-http URL.
    app = FastAPI(title="game-library", lifespan=lifespan, redirect_slashes=False)
    enabled = set(settings.sources)

    @app.exception_handler(HTTPException)
    async def _http_error(_req, exc: HTTPException):
        body = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_req, exc: RequestValidationError):
        return JSONResponse({"error": "invalid", "message": "request validation failed"}, status_code=422)

    def who(request: Request) -> Principal:
        return principal_from(request, settings)

    def known_source(source_id: str) -> str:
        if source_id not in enabled:
            raise HTTPException(404, {"error": "unknown_source"})
        return source_id

    def ingest_guard(source_id: str, who: Principal = Depends(who)) -> Principal:
        known_source(source_id)  # a typo is a 404, not a 403
        if source_id == manual.SOURCE:
            raise HTTPException(403, {"error": "forbidden"})
        who.require_ingest(source_id)
        return who

    def admin_guard(source_id: str, who: Principal = Depends(who)) -> Principal:
        known_source(source_id)
        who.require_admin()
        return who

    def require_admin(who: Principal = Depends(who)) -> None:
        who.require_admin()

    def manual_guard(_authorization: None = Depends(require_admin)) -> None:
        known_source(manual.SOURCE)

    @app.exception_handler(manual.Invalid)
    async def _invalid_manual(_req, exc: manual.Invalid):
        return JSONResponse(_invalid(str(exc)).detail, status_code=422)

    @app.exception_handler(manual.Missing)
    async def _missing_manual(_req, exc: manual.Missing):
        return JSONResponse({"error": exc.code}, status_code=404)

    @app.exception_handler(manual.Conflict)
    async def _conflicting_manual(_req, exc: manual.Conflict):
        return JSONResponse({"error": exc.code, "message": str(exc)}, status_code=409)

    async def json_body(request: Request):
        limit = settings.max_body_bytes
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, {"error": "too_large"})
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > limit:
                raise HTTPException(413, {"error": "too_large"})
        try:
            raw = bytes(data)
            text = raw.decode(json.detect_encoding(raw), "surrogatepass")  # as json.loads(bytes) does
            # Measure before parsing: the parser recurses per level and can overflow a thread's stack.
            if _json_depth(text) > MAX_JSON_DEPTH:
                raise _invalid(f"body nests more than {MAX_JSON_DEPTH} levels deep")
            return json.loads(text)
        except (ValueError, RecursionError) as e:
            raise _invalid("body is not valid JSON") from e

    @app.get("/", include_in_schema=False)
    def browser_home():
        return RedirectResponse("/ui/")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics():
        with closing(connect(settings.db_path)) as conn:
            text = render_metrics(conn, clock(), frozenset(enabled), stats)
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    @app.put("/v1/sources/{source_id}/snapshot", dependencies=[Depends(ingest_guard)])
    def put_snapshot(source_id: str, payload=Depends(json_body)):
        _check_snapshot_shape(payload)
        with closing(connect(settings.db_path)) as conn:
            try:
                r = apply_snapshot(conn, source_id, payload, clock())
            except IngestRefused as e:
                if e.code == "invalid":
                    raise _invalid(e.message) from e
                if e.code in CONFLICT_CODES:
                    raise HTTPException(409, {"error": e.code, "message": e.message}) from e
                raise
        return {"outcome": r.outcome, "complete": r.complete,
                "added": r.added, "updated": r.updated, "removed": r.removed}

    @app.post("/v1/sources/{source_id}/attempts", dependencies=[Depends(ingest_guard)])
    def post_attempt(source_id: str, payload=Depends(json_body)):
        if not isinstance(payload, dict):
            raise _invalid("body must be a JSON object")
        if payload.get("outcome") != "failed":
            raise _invalid("outcome must be 'failed'")
        stage, reason = payload.get("stage", ""), payload.get("reason", "")
        if not isinstance(stage, str) or not isinstance(reason, str):
            raise _invalid("stage and reason must be strings")
        if not _encodable(stage) or not _encodable(reason):
            raise _invalid("stage and reason must be valid Unicode")
        with closing(connect(settings.db_path)) as conn:
            try:
                applied = report_failed_attempt(conn, source_id, payload.get("attempt_at"),
                                                stage, reason, clock())
            except IngestRefused as e:
                raise _invalid(e.message) from e
        return {"applied": applied}

    @app.get("/v1/sources")
    def get_sources(who: Principal = Depends(who)):
        who.require_read()
        now = clock()
        with closing(connect(settings.db_path)) as conn:
            states = [s for s in all_states(conn, now) if s.id in enabled]
        return {"generated_at": fmt_ts(now), "sources": [s.as_dict() for s in states]}

    @app.get("/v1/collection/xbox")
    def xbox_collection(request: Request, who: Principal = Depends(who)):
        who.require_read()
        _no_extra_keys(request, set())
        required = ["xbox-microsoft", "manual"]
        include_seed = "xbox-ta" in enabled
        if include_seed:
            required.append("xbox-ta")
        now = clock()
        with closing(connect(settings.db_path)) as conn, conn:
            conn.execute("BEGIN")
            states = [s for s in all_states(conn, now) if s.id in enabled]
            gate = not_ready_response(states, required, now)
            if gate is not None:
                return gate
            rows = xbox_rows(conn, include_seed)
        return {"count": len(rows), "rows": rows}

    @app.get("/v1/titles")
    def get_titles(request: Request, who: Principal = Depends(who),
                   list_: list[str] | None = Query(None, alias="list"),
                   status: list[str] | None = Query(None),
                   exclude_format: list[str] | None = Query(None),
                   require: list[str] | None = Query(None)):
        who.require_read()
        extra = sorted(set(request.query_params.keys()) - TITLE_QUERY_KEYS)
        if extra:
            raise _bad_query("bad_query", f"unknown query parameter {extra}")
        lists = _values(list_)
        if lists is None:
            lists = list(LISTS)
        bad = [x for x in lists if x not in LISTS]
        if bad or not lists:
            raise _bad_query("bad_list", f"unknown list {bad or list_!r}")
        statuses = _values(status)
        if statuses is None:
            statuses = ["owned"]
        bad = [x for x in statuses if x not in STATUSES]
        if bad or not statuses:
            raise _bad_query("bad_status", f"unknown status {bad or status!r}")
        excluded = _values(exclude_format) or []
        bad = [x for x in excluded if x not in FORMATS]
        if bad:
            raise _bad_query("bad_format", f"unknown format {bad}")
        required = checked_require(_values(require) or [])
        now = clock()
        with closing(connect(settings.db_path)) as conn:
            conn.execute("BEGIN")
            try:
                states = [s for s in all_states(conn, now) if s.id in enabled]
                rows = title_rows(conn, lists=tuple(lists), statuses=tuple(statuses),
                                  exclude_formats=tuple(excluded), sources=enabled)
            finally:
                conn.execute("COMMIT")
        gate = not_ready_response(states, required, now)
        if gate is not None:
            return gate
        return {"generated_at": fmt_ts(now), "sources": [s.as_dict() for s in states],
                "rows": [r.as_dict() for r in rows]}

    def checked_require(required: list[str]) -> list[str]:
        unknown = [x for x in required if x not in enabled]
        if unknown:
            raise _bad_query("bad_require", f"unknown source {unknown}")
        return required

    def not_ready_response(states, required: list[str], now: datetime) -> JSONResponse | None:
        """503 naming every required source that is not ok, else None."""
        # Built from what was required, so a required source with no state row fails closed.
        by_id = {s.id: s for s in states}
        not_ready = []
        for sid in sorted(set(required)):
            s = by_id.get(sid)
            state, reason = (s.state, s.reason) if s else ("never_imported", "")
            if state != "ok":
                not_ready.append({"id": sid, "state": state, "reason": reason})
        if not_ready:
            return JSONResponse({"error": "sources_not_ready", "generated_at": fmt_ts(now),
                                 "not_ready": not_ready}, status_code=503)
        return None

    def run_match(queries: list[tuple[str, list[str]]], required: list[str], kinds) -> dict | JSONResponse:
        """Each (title, spellings) against the local index, in one read transaction with the source states.
        Never calls IGDB."""
        now = clock()
        with closing(connect(settings.db_path)) as conn:
            conn.execute("BEGIN")
            try:
                states = [s for s in all_states(conn, now) if s.id in enabled]
                gate = not_ready_response(states, required, now)
                if gate is not None:
                    return gate
                index = lookup.build_index(conn, enabled, kinds)
                described: dict = {}  # candidate game -> its facts, shared by the batch
                with matcher_scope():  # one batch's matchers, freed when it ends
                    answers = [lookup.answer(conn, index, title, lookup.match_spellings(index, title, spellings),
                                             enabled, described) for title, spellings in queries]
            finally:
                conn.execute("COMMIT")
        sources = [{"id": s.id, "list": s.list, "state": s.state, "data_at": s.data_at, "mode": s.mode,
                    "snapshot": s.snapshot} for s in states]
        not_ready = [s.id for s in states if s.state != "ok"]
        return {"generated_at": fmt_ts(now),
                "results": [{**a, "sources": sources, "not_ready_sources": not_ready} for a in answers]}

    @app.get("/v1/match")
    def get_match(request: Request, who: Principal = Depends(who),
                  title: list[str] | None = Query(None), require: list[str] | None = Query(None),
                  kind: list[str] | None = Query(None)):
        who.require_read()
        _no_extra_keys(request, MATCH_QUERY_KEYS)
        if not title or len(title) != 1 or not title[0].strip():
            raise _bad_query("bad_title", "give one non-empty title")
        out = run_match([(title[0], [])], checked_require(_values(require) or []), _kinds(kind))
        if isinstance(out, JSONResponse):
            return out
        return {**out["results"][0], "generated_at": out["generated_at"]}

    @app.post("/v1/match")
    def post_match(who: Principal = Depends(who), payload=Depends(json_body)):
        who.require_read()
        titles, aliases, require_, kind = _match_body(payload)
        required = checked_require([p for v in require_ for p in _csv(v)])
        return run_match([(t, aliases.get(t, [])) for t in titles], required, tuple(kind) if kind else ("game",))

    @app.get("/v1/games")
    def get_games(request: Request, who: Principal = Depends(who), q: list[str] | None = Query(None),
                  list_: list[str] | None = Query(None, alias="list"), status: list[str] | None = Query(None),
                  platform: list[str] | None = Query(None), format_: list[str] | None = Query(None, alias="format"),
                  wishlist_store: list[str] | None = Query(None), owned: list[str] | None = Query(None),
                  kind: list[str] | None = Query(None), limit: list[str] | None = Query(None),
                  offset: list[str] | None = Query(None)):
        who.require_read()
        _no_extra_keys(request, GAMES_QUERY_KEYS)
        lists = _values(list_) or []
        bad = [x for x in lists if x not in LISTS]
        if bad or (list_ is not None and not lists):
            raise _bad_query("bad_list", f"unknown list {bad or list_!r}")
        statuses = _values(status) or []
        bad = [x for x in statuses if x not in STATUSES]
        if bad or (status is not None and not statuses):
            raise _bad_query("bad_status", f"unknown status {bad or status!r}")
        platforms = _values(platform) or []
        if platform is not None and not platforms:
            raise _bad_query("bad_platform", "platform needs a value")
        formats = _values(format_) or []
        bad = [x for x in formats if x not in FORMATS]
        if bad or (format_ is not None and not formats):
            raise _bad_query("bad_format", f"unknown format {bad or format_!r}")
        if q is not None and len(q) != 1:
            raise _bad_query("bad_query", "give q at most once")
        if wishlist_store is not None and (len(wishlist_store) != 1 or wishlist_store[0] not in {"steam", "xbox"}):
            raise _bad_query("bad_wishlist_store", "give one wishlist_store: steam or xbox")
        if owned is not None and owned not in (["true"], ["false"]):
            raise _bad_query("bad_owned", "give one owned value: true or false")
        lim, off = _page(limit, offset)
        with closing(connect(settings.db_path)) as conn:
            conn.execute("BEGIN")
            try:
                total, games = lookup.list_games(conn, enabled, q=q[0] if q else None, lists=lists,
                                                 statuses=statuses, platforms=platforms, formats=formats,
                                                 wishlist_source=f"{wishlist_store[0]}-wishlist" if wishlist_store else None,
                                                 owned=None if owned is None else owned == ["true"],
                                                 kinds=_kinds(kind), limit=lim, offset=off)
            finally:
                conn.execute("COMMIT")
        return {"total": total, "limit": lim, "offset": off, "games": games}

    @app.get("/v1/games/{game_id}")
    def get_game(game_id: int, who: Principal = Depends(who)):
        who.require_read()
        with closing(connect(settings.db_path)) as conn:
            conn.execute("BEGIN")
            try:
                return lookup.game_detail(conn, game_id, enabled)
            except KeyError as e:
                raise HTTPException(404, {"error": "unknown_game"}) from e
            finally:
                conn.execute("COMMIT")

    @app.post("/v1/manual", status_code=201, dependencies=[Depends(manual_guard)])
    def post_manual(payload=Depends(json_body)):
        with closing(connect(settings.db_path)) as conn:
            return {"id": manual.create(conn, payload, enabled, clock())}

    @app.patch("/v1/manual/{record_id}", dependencies=[Depends(manual_guard)])
    def patch_manual(record_id: str, payload=Depends(json_body)):
        with closing(connect(settings.db_path)) as conn:
            manual.edit(conn, record_id, payload, clock())
        return {"id": record_id}

    @app.delete("/v1/manual/{record_id}", status_code=204, dependencies=[Depends(manual_guard)])
    def delete_manual(record_id: str):
        with closing(connect(settings.db_path)) as conn:
            manual.delete(conn, record_id, clock())
        return Response(status_code=204)

    @app.post("/v1/aliases", dependencies=[Depends(require_admin)])
    def post_alias(payload=Depends(json_body)):
        with closing(connect(settings.db_path)) as conn:
            return manual.alias(conn, payload)

    @app.get("/v1/review")
    def get_review(request: Request, who: Principal = Depends(who), source: list[str] | None = Query(None),
                   limit: list[str] | None = Query(None), offset: list[str] | None = Query(None)):
        who.require_read()
        _no_extra_keys(request, REVIEW_QUERY_KEYS)
        wanted = _values(source)
        if wanted is not None and (not wanted or any(x not in enabled for x in wanted)):
            raise _bad_query("bad_source", f"unknown source {source!r}")
        lim, off = _page(limit, offset)
        with closing(connect(settings.db_path)) as conn, conn:
            conn.execute("BEGIN")
            total, entries = review.review_list(conn, wanted or enabled, lim, off,
                                                corrections=manual.SOURCE in enabled)
        return {"total": total, "limit": lim, "offset": off, "entries": entries}

    @app.post("/v1/review/{source_id}/{key}", dependencies=[Depends(admin_guard)])
    def post_review(source_id: str, key: str, payload=Depends(json_body)):
        if not isinstance(payload, dict) or len(payload) != 1:
            raise _invalid("body must be one of {game_id}, {igdb_id}, {keep_local: true}, {ignore: true}")
        (action, value), = payload.items()
        is_id = isinstance(value, int) and not isinstance(value, bool) and value > 0
        if not ((action in ("game_id", "igdb_id") and is_id) or (action in ("keep_local", "ignore") and value is True)):
            raise _invalid("body must be one of {game_id}, {igdb_id}, {keep_local: true}, {ignore: true}")
        now = clock()
        with closing(connect(settings.db_path)) as conn:
            try:
                if action == "game_id":
                    return review.pin_game(conn, source_id, key, value, now)
                if action == "keep_local":
                    return review.keep_local(conn, source_id, key, now)
                if action == "ignore":
                    return review.ignore(conn, source_id, key, now)
                review.require_decidable(conn, source_id, key)  # no IGDB call for an unknown or ignored entry
                record, children = fetch_igdb_game(value)
                return review.pin_igdb(conn, source_id, key, record, children, now)
            except UnknownEntry as e:
                raise HTTPException(404, {"error": "unknown_entry"}) from e
            except review.UnknownGame as e:
                raise HTTPException(404, {"error": "unknown_game"}) from e
            except review.Untitled as e:
                raise _invalid("the entry has no title to keep as a local game") from e
            except review.OthersLocalGame as e:
                raise HTTPException(409, {"error": "not_this_entrys_local_game",
                                          "message": "that game is another entry's own title"}) from e
            except review.Ignored as e:
                raise HTTPException(409, {"error": "entry_ignored",
                                          "message": "lift the entry's ignore override before deciding it"}) from e

    def fetch_igdb_game(igdb_id: int) -> tuple[dict, list[dict] | None]:
        """The named IGDB record (and a bundle's contents), fetched before any write transaction."""
        if review_igdb is None:
            raise HTTPException(503, {"error": "igdb_not_configured"})
        try:
            with review_igdb_lock:
                record = next((r for r in review_igdb.games([igdb_id])
                               if r.get("id") == igdb_id and isinstance(r.get("name"), str) and r["name"]), None)
                children = None
                if record is not None and record_type(record) == "bundle":
                    children = review_igdb.bundle_contents(igdb_id)
        except IgdbError as e:
            raise HTTPException(502, {"error": "igdb_failed", "message": "IGDB request failed"}) from e
        if record is None:
            raise HTTPException(502, {"error": "igdb_unknown_game", "message": "IGDB returned no named record"})
        return record, children

    def override(source_id: str, key: str, apply) -> dict:
        with closing(connect(settings.db_path)) as conn:
            try:
                apply(conn)
            except (KeyError, UnknownEntry) as e:
                raise HTTPException(404, {"error": "unknown_entry"}) from e
        return {"ok": True}

    @app.put("/v1/entries/{source_id}/{key}/title", dependencies=[Depends(admin_guard)])
    def put_title(source_id: str, key: str, payload=Depends(json_body)):
        if not isinstance(payload, dict) or not isinstance(payload.get("title"), str):
            raise _invalid("title must be a string")
        if not _encodable(payload["title"]):
            raise _invalid("title must be valid Unicode")
        return override(source_id, key, lambda c: set_title(c, source_id, key, payload["title"], clock()))

    @app.put("/v1/entries/{source_id}/{key}/ignore", dependencies=[Depends(admin_guard)])
    def put_ignore(source_id: str, key: str, payload=Depends(json_body)):
        if not isinstance(payload, dict) or not isinstance(payload.get("ignored"), bool):
            raise _invalid("ignored must be a boolean")
        return override(source_id, key, lambda c: set_ignored(c, source_id, key, payload["ignored"], clock()))

    return app
