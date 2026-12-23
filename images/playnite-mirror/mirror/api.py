"""HTTP API. Every JSON body is ASCII-escaped: pushed keys may hold lone surrogates, which
the default (UTF-8) encoding cannot represent."""
import json
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .auth import require
from .blobs import SLOTS, BlobStore, is_sha256
from .config import Config, TokenInfo
from .normalize import METADATA_FIELDS, STATE_FIELDS
from .records import Store

MAX_PUSH_BYTES = 8 * 1024 * 1024
MAX_PUSH_GAMES = 500
MAX_REPORT_BYTES = 64 * 1024
MAX_CHANGES_LIMIT = 500
MAX_BLOB_BYTES = 50 * 1024 * 1024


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
    except ValueError:  # includes UnicodeDecodeError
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


def create_app(config: Config, store: Store | None = None) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False,
                  default_response_class=AsciiJSONResponse)
    app.state.config = config
    app.state.store = store if store is not None else Store(config.db_path)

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

    def has_blob(sha256: str) -> bool:
        # Both halves: a push needs the row, a download needs the file.
        return db().blob_row(sha256) is not None and blobs.exists(sha256)

    def save_blob(sha256: str, data: bytes) -> None:
        info = blobs.put(sha256, data)
        db().add_blob_row(info.sha256, info.size, info.content_type)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.post("/v1/hosts/{host}/push")
    async def push(host: str, request: Request,
                   info: Annotated[TokenInfo, Depends(_require_writer)]):
        _own_host(host, info)
        body = _json_object(await read_body(request, MAX_PUSH_BYTES))
        games = body.get("games")
        if not isinstance(games, list):
            raise HTTPException(400, "games must be a list")
        if len(games) > MAX_PUSH_GAMES:
            raise HTTPException(400, f"more than {MAX_PUSH_GAMES} games")
        try:
            return db().apply_push(info.host, frozenset(info.scopes), games, datetime.now(UTC))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/v1/hosts/{host}/report")
    async def report(host: str, request: Request,
                     info: Annotated[TokenInfo, Depends(_require_writer)]):
        _own_host(host, info)
        raw = await read_body(request, MAX_REPORT_BYTES)
        _json_object(raw)
        try:
            db().save_report(info.host, raw)
        except ValueError:
            raise HTTPException(400, "report is not storable") from None
        return {"ok": True}

    @app.head("/v1/blobs/{sha256}", dependencies=[Depends(require("read"))])
    def head_blob(sha256: str):
        _check_sha(sha256)
        return Response(status_code=200 if has_blob(sha256) else 404)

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
        if slot is not None and slot not in SLOTS:
            raise HTTPException(400, "slot must be cover, background or icon")
        if not has_blob(sha256):
            raise HTTPException(404, "no such blob")
        data, content_type, etag = blobs.get(sha256, config.profiles.get(info.host, {}), slot)
        return Response(data, media_type=content_type, headers={"ETag": etag})

    @app.get("/v1/changes")
    def changes(info: Annotated[TokenInfo, Depends(require("read"))],
                since: Annotated[int, Query(ge=0)] = 0,
                limit: Annotated[int, Query(ge=1, le=MAX_CHANGES_LIMIT)] = MAX_CHANGES_LIMIT):
        result = db().changes(since, limit)
        if "state" in info.scopes:
            db().record_pull(info.host, since)
        return result

    @app.get("/v1/games")
    def game(key: str, info: Annotated[TokenInfo, Depends(require("read"))]):
        record = db().get(key)
        if record is None:
            raise HTTPException(404, "no such game")
        return record

    @app.get("/v1/config")
    def host_config(info: Annotated[TokenInfo, Depends(require("read"))]):
        return {"host": info.host, "role": config.roles.get(info.host, "subscriber"),
                "local_tags": config.local_tags, "profile": config.profiles.get(info.host, {}),
                "metadata_fields": list(METADATA_FIELDS), "state_fields": list(STATE_FIELDS)}

    @app.get("/v1/status")
    def status(info: Annotated[TokenInfo, Depends(require("read"))]):
        return db().status()

    return app
