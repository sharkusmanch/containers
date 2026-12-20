"""Bearer-token authentication. The Config lives on `app.state.config`."""
import hmac
from collections.abc import Callable

from fastapi import HTTPException, Request

from .config import TokenInfo


def lookup(tokens: dict[str, TokenInfo], presented: str) -> TokenInfo | None:
    """Compare against every token in constant time per comparison, without early exit."""
    found = None
    probe = presented.encode()
    for token, info in tokens.items():
        if hmac.compare_digest(probe, token.encode()):
            found = info
    return found


def require(scope: str) -> Callable[[Request], TokenInfo]:
    def dependency(request: Request) -> TokenInfo:
        header = request.headers.get("authorization", "")
        kind, _, presented = header.partition(" ")
        info = lookup(request.app.state.config.tokens, presented.strip()) \
            if kind.lower() == "bearer" and presented.strip() else None
        if info is None:
            raise HTTPException(401, "missing or unknown token",
                                headers={"WWW-Authenticate": "Bearer"})
        if scope not in info.scopes:
            raise HTTPException(403, f"token lacks the {scope!r} scope")
        return info
    return dependency
