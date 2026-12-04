"""HTTP layer: authentication, validation and status codes over the pure modules."""
import json
import re
from collections.abc import Callable
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse

from .auth import Principal, principal_from
from .config import Settings
from .db import connect, migrate
from .ingest import IngestRefused, apply_snapshot, report_failed_attempt
from .metrics import render as render_metrics
from .overrides import UnknownEntry, set_ignored, set_title
from .readiness import all_states
from .sources import ensure_sources
from .timeutil import fmt_ts
from .titles import title_rows


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


LISTS = ("library", "wishlist")
STATUSES = ("owned", "subscription", "no_longer_have", "unconfirmed")
FORMATS = ("digital", "disc", "disc-to-digital", "cartridge", "rom", "unknown")
TITLE_QUERY_KEYS = {"list", "status", "exclude_format", "require"}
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
    Stops once the depth exceeds MAX_JSON_DEPTH, or at an unterminated string (the parser
    then rejects the body). Each string is consumed by one anchored, possessive match.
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
    return deepest


def _bad_query(error: str, message: str) -> HTTPException:
    return HTTPException(400, {"error": error, "message": message})


def _invalid(message: str) -> HTTPException:
    return HTTPException(422, {"error": "invalid", "message": message})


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


def create_app(settings: Settings, clock: Callable[[], datetime] = utc_now) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app):
        with closing(connect(settings.db_path)) as conn:
            migrate(conn)
            ensure_sources(conn, settings.sources)
        yield

    app = FastAPI(title="game-library", lifespan=lifespan)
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
        who.require_ingest(source_id)
        return who

    def admin_guard(source_id: str, who: Principal = Depends(who)) -> Principal:
        known_source(source_id)
        who.require_admin()
        return who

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

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics():
        with closing(connect(settings.db_path)) as conn:
            text = render_metrics(conn, clock(), frozenset(enabled))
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
        required = _values(require) or []
        unknown = [x for x in required if x not in enabled]
        if unknown:
            raise _bad_query("bad_require", f"unknown source {unknown}")
        now = clock()
        with closing(connect(settings.db_path)) as conn:
            conn.execute("BEGIN")
            try:
                states = [s for s in all_states(conn, now) if s.id in enabled]
                rows = title_rows(conn, lists=tuple(lists), statuses=tuple(statuses),
                                  exclude_formats=tuple(excluded), sources=enabled)
            finally:
                conn.execute("COMMIT")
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
        return {"generated_at": fmt_ts(now), "sources": [s.as_dict() for s in states],
                "rows": [r.as_dict() for r in rows]}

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
        return override(source_id, key, lambda c: set_title(c, source_id, key, payload["title"], clock()))

    @app.put("/v1/entries/{source_id}/{key}/ignore", dependencies=[Depends(admin_guard)])
    def put_ignore(source_id: str, key: str, payload=Depends(json_body)):
        if not isinstance(payload, dict) or not isinstance(payload.get("ignored"), bool):
            raise _invalid("ignored must be a boolean")
        return override(source_id, key, lambda c: set_ignored(c, source_id, key, payload["ignored"], clock()))

    return app
