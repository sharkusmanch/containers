"""Bearer-token scopes. A scope with no tokens is unusable."""
import hmac
from collections.abc import Iterable

from fastapi import HTTPException, Request

from .config import Settings


def _matches(token: str, allowed: Iterable[str]) -> bool:
    found = False
    for candidate in allowed:  # no early exit: constant work per configured token
        if hmac.compare_digest(token.encode(), candidate.encode()):
            found = True
    return found


def _unauthorized() -> HTTPException:
    return HTTPException(401, {"error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})


class Principal:
    """A recognised token and what it may do."""

    def __init__(self, settings: Settings, token: str):
        self._settings = settings
        self.is_admin = _matches(token, settings.admin_tokens)
        self.can_read = self.is_admin or _matches(token, settings.read_tokens)
        self.ingest = {sid for sid, toks in settings.ingest_tokens.items() if _matches(token, toks)}
        if not (self.can_read or self.ingest):
            raise _unauthorized()

    def require_read(self) -> None:
        if not self.can_read:
            raise HTTPException(403, {"error": "forbidden"})

    def require_admin(self) -> None:
        if not self.is_admin:
            raise HTTPException(403, {"error": "forbidden"})

    def require_ingest(self, source_id: str) -> None:
        if source_id not in self.ingest:
            raise HTTPException(403, {"error": "forbidden"})


def principal_from(request: Request, settings: Settings) -> Principal:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized()
    return Principal(settings, token)
