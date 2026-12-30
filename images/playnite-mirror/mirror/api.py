"""HTTP API. Every JSON body is ASCII-escaped: pushed keys may hold lone surrogates, which
the default (UTF-8) encoding cannot represent."""
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import metrics
from .auth import require
from .blobs import SLOTS, BlobStore, Unavailable, is_sha256, profile_hashes
from .config import Config, TokenInfo
from .normalize import IMAGE_FIELDS, METADATA_FIELDS, STATE_FIELDS
from .records import Store
from .snapshot import Maintenance
from .warmup import Warmup

MAX_PUSH_BYTES = 8 * 1024 * 1024
MAX_PUSH_GAMES = 500
MAX_PUSH_OPS = 5000
MAX_REPORT_BYTES = 64 * 1024
MAX_CHANGES_LIMIT = 500
MAX_HISTORY_LIMIT = 1000
MAX_BLOB_BYTES = 50 * 1024 * 1024
# A rendition that cannot be answered now (blobs.Unavailable): when the host should ask again.
RETRY_AFTER_SECONDS = 60

log = logging.getLogger(__name__)


class AsciiJSONResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        return json.dumps(content, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("ascii")


async def read_body(request: Request, limit: int) -> bytes:
    """Read at most `limit` bytes of the real body; Content-Length is only a shortcut."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"body over {limit} bytes")
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, f"body over {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _json_object(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    # ValueError includes UnicodeDecodeError; a deeply nested body is a RecursionError.
    except (ValueError, RecursionError, MemoryError):
        raise HTTPException(400, "body is not valid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    return body


def _own_host(host: str, info: TokenInfo) -> None:
    if host != info.host:
        raise HTTPException(403, "token belongs to another host")


def _require_writer(request: Request) -> TokenInfo:
    """Pushing and reporting need `publish` or `state`; a read-only token is no host."""
    for scope in ("publish", "state"):
        try:
            return require(scope)(request)
        except HTTPException as e:
            if e.status_code == 401:
                raise
    raise HTTPException(403, "token lacks the 'publish' or 'state' scope")


def _check_sha(sha256: str) -> None:
    if not is_sha256(sha256):
        raise HTTPException(400, "sha256 must be 64 lowercase hex characters")


def _check_slot(slot: str | None) -> None:
    if slot is not None and slot not in SLOTS:
        raise HTTPException(400, "slot must be cover, background or icon")


def _accepted_image_op(body: dict, result: dict) -> bool:
    """Whether a push that went through accepted an op on an image field."""
    for entry, outcome in zip(body["games"], result["results"]):
        for op, op_result in zip(entry.get("ops", []), outcome["ops"]):
            if op_result["result"] == "accepted" and op.get("field") in IMAGE_FIELDS:
                return True
    return False


def create_app(config: Config, store: Store | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        maintenance = Maintenance(app.state.store, config.db_path)
        warmup = Warmup(app.state.store, blobs, config.profiles)
        maintenance.start()
        warmup.start()
        app.state.warmup = warmup
        try:
            yield
        finally:
            app.state.warmup = None
            await run_in_threadpool(warmup.stop)
            await run_in_threadpool(maintenance.stop)

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False,
                  default_response_class=AsciiJSONResponse, lifespan=lifespan)
    app.state.config = config
    app.state.warmup = None  # the rendition warm-up, while the lifespan runs
    app.state.store = store if store is not None else Store(
        config.db_path, config.keyed_plugins, config.key_allowlist,
        config.brake_games_per_hour, config.brake_games_per_push)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException):
        return AsciiJSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                                 headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError):
        return AsciiJSONResponse({"detail": jsonable_encoder(exc.errors(), custom_encoder={
            Exception: str})}, status_code=422)

    def db() -> Store:
        return app.state.store

    blobs = BlobStore(config.blob_dir, config.cache_dir)
    renditions = metrics.RenditionCounts()

    def blob_row(sha256: str) -> dict | None:
        """The blob's row if it is stored. Both halves: a push needs the row, a download needs the
        file. The row also gives the content type and the master's size."""
        row = db().blob_row(sha256)
        return row if row is not None and blobs.exists(sha256) else None

    def save_blob(sha256: str, data: bytes) -> None:
        info = blobs.put(sha256, data)
        db().add_blob_row(info.sha256, info.size, info.content_type)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    writers = sorted({info.host for info in config.tokens.values()
                      if info.scopes & {"publish", "state"}})

    # No token: the gateway does not route it, and the output holds no keys or values.
    @app.get("/metrics")
    def prometheus():
        return Response(metrics.render(db(), config.db_path, writers, renditions=renditions,
                                       warmup=app.state.warmup, blobs=blobs),
                        media_type=metrics.CONTENT_TYPE)

    # Parsing a body of several MiB and writing it both block, so each runs off the event loop.
    def apply_push(info: TokenInfo, raw: bytes) -> tuple[int, dict]:
        body = _json_object(raw)
        games = body.get("games")
        if not isinstance(games, list):
            raise HTTPException(400, "games must be a list")
        if len(games) > MAX_PUSH_GAMES:
            raise HTTPException(400, f"more than {MAX_PUSH_GAMES} games")
        if sum(len(g["ops"]) for g in games
               if isinstance(g, dict) and isinstance(g.get("ops"), list)) > MAX_PUSH_OPS:
            raise HTTPException(400, f"more than {MAX_PUSH_OPS} ops")
        try:
            status_code, result = db().apply_push(info.host, info.scopes, body, datetime.now(UTC))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        # After the push's transaction: a new image gets its renditions soon, not at a request.
        warmup = app.state.warmup
        if warmup is not None and status_code == 200 and _accepted_image_op(body, result):
            warmup.nudge()
        return status_code, result

    def store_report(info: TokenInfo, raw: bytes) -> None:
        _json_object(raw)
        try:
            db().save_report(info.host, raw)
        except ValueError:
            raise HTTPException(400, "report is not storable") from None

    @app.post("/v1/hosts/{host}/push")
    async def push(host: str, request: Request,
                   info: Annotated[TokenInfo, Depends(_require_writer)]):
        _own_host(host, info)
        raw = await read_body(request, MAX_PUSH_BYTES)
        status_code, result = await run_in_threadpool(apply_push, info, raw)
        return AsciiJSONResponse(result, status_code=status_code)

    @app.post("/v1/hosts/{host}/report")
    async def report(host: str, request: Request,
                     info: Annotated[TokenInfo, Depends(_require_writer)]):
        _own_host(host, info)
        raw = await read_body(request, MAX_REPORT_BYTES)
        await run_in_threadpool(store_report, info, raw)
        return {"ok": True}

    @app.head("/v1/blobs/{sha256}")
    def head_blob(sha256: str, info: Annotated[TokenInfo, Depends(require("read"))],
                  slot: str | None = None):
        _check_sha(sha256)
        _check_slot(slot)
        row = blob_row(sha256)
        if row is None:
            return Response(status_code=404)
        # The body GET would send, without it: a dry run projects download bytes from this length.
        # Starlette keeps an explicit Content-Length when the body is empty. The master (no slot)
        # and a memoised rendition answer without reading or decoding a file.
        try:
            served = blobs.head(sha256, row["content_type"], row["size"],
                                config.profiles.get(info.host, {}), slot)
        except Unavailable as e:
            if e.rendition:
                renditions.add("HEAD", "unavailable")
            log.warning("HEAD %s slot %s: 503, %s", sha256, slot, e)
            return Response(status_code=503, headers={"Retry-After": str(RETRY_AFTER_SECONDS)})
        if served.outcome is not None:
            renditions.add("HEAD", served.outcome)
        return Response(media_type=served.content_type,
                        headers={"ETag": served.etag, "Content-Length": str(served.size)})

    @app.put("/v1/blobs/{sha256}", dependencies=[Depends(require("publish"))])
    async def put_blob(sha256: str, request: Request):
        _check_sha(sha256)
        data = await read_body(request, MAX_BLOB_BYTES)
        try:
            await run_in_threadpool(save_blob, sha256, data)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True}

    @app.get("/v1/blobs/{sha256}")
    def get_blob(sha256: str, info: Annotated[TokenInfo, Depends(require("read"))],
                 slot: str | None = None):
        _check_sha(sha256)
        _check_slot(slot)
        row = blob_row(sha256)
        if row is None:
            raise HTTPException(404, "no such blob")
        try:
            served = blobs.get(sha256, row["content_type"], config.profiles.get(info.host, {}),
                               slot)
        except Unavailable as e:
            if e.rendition:
                renditions.add("GET", "unavailable")
            log.warning("GET %s slot %s: 503, %s", sha256, slot, e)
            raise HTTPException(503, "image not available now; retry later", headers={
                "Retry-After": str(RETRY_AFTER_SECONDS)}) from None
        if served.outcome is not None:
            renditions.add("GET", served.outcome)
        return Response(served.data, media_type=served.content_type,
                        headers={"ETag": served.etag})

    @app.get("/v1/changes")
    def changes(info: Annotated[TokenInfo, Depends(require("read"))],
                since: Annotated[int, Query(ge=0)] = 0,
                limit: Annotated[int, Query(ge=1, le=MAX_CHANGES_LIMIT)] = MAX_CHANGES_LIMIT,
                dry_run: bool = False):
        result = db().changes(since, limit)
        # A dry-run pull does not count, so a host stuck in dry-run still shows as stale.
        if "state" in info.scopes and not dry_run:
            db().record_pull(info.host, since)
        return result

    @app.get("/v1/games")
    def game(key: str, info: Annotated[TokenInfo, Depends(require("read"))]):
        record = db().get(key)
        if record is None:
            raise HTTPException(404, "no such game")
        return record

    @app.get("/v1/history", dependencies=[Depends(require("read"))])
    def game_history(
            game_key: str,
            limit: Annotated[int, Query(ge=1, le=MAX_HISTORY_LIMIT)] = MAX_HISTORY_LIMIT):
        return {"entries": db().history(game_key, limit)}

    @app.get("/v1/config")
    def host_config(info: Annotated[TokenInfo, Depends(require("read"))]):
        profile = config.profiles.get(info.host, {})
        return {"mirror_id": db().mirror_id(), "host": info.host,
                "role": config.roles.get(info.host, "subscriber"),
                "local_tags": config.local_tags, "local_features": config.local_features,
                "local_categories": config.local_categories,
                "keyed_plugins": config.keyed_plugins, "profile": profile,
                "profile_hashes": profile_hashes(profile),
                "metadata_fields": list(METADATA_FIELDS), "state_fields": list(STATE_FIELDS),
                "brake": {"games_per_hour": config.brake_games_per_hour,
                          "games_per_push": config.brake_games_per_push}}

    @app.get("/v1/status")
    def status(info: Annotated[TokenInfo, Depends(require("read"))]):
        return db().status()

    return app
