"""Settings, read from the environment."""
from collections.abc import Mapping
from dataclasses import dataclass, field

from .sources import REGISTRY


def _csv(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


_ON = {"1", "true", "yes", "on"}
_OFF = {"0", "false", "no", "off"}


def _flag(name: str, raw: str | None) -> bool | None:
    """A boolean setting, None when unset or blank. The value is never echoed in the error."""
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if value in _ON | _OFF:
        return value in _ON
    raise ValueError(f"{name}: expected one of 1, 0, true, false, yes, no, on, off")


@dataclass(frozen=True)
class Settings:
    """Credentials (tokens, IGDB client id and secret) are kept out of `repr`. The IGDB credentials come
    both or neither; `resolver` (the background resolver) needs them."""
    db_path: str
    read_tokens: frozenset[str] = field(repr=False)
    admin_tokens: frozenset[str] = field(repr=False)
    ingest_tokens: dict[str, frozenset[str]] = field(repr=False)  # source id -> tokens allowed to ingest it
    sources: tuple[str, ...]
    max_body_bytes: int
    port: int
    igdb_client_id: str | None = field(default=None, repr=False)
    igdb_client_secret: str | None = field(default=None, repr=False)
    resolver: bool = False

    def __post_init__(self):
        if (self.igdb_client_id is None) != (self.igdb_client_secret is None):
            missing = "GAMELIB_IGDB_CLIENT_ID" if self.igdb_client_id is None else "GAMELIB_IGDB_CLIENT_SECRET"
            raise ValueError(f"{missing} is not set: set both IGDB credentials or neither")
        if self.resolver and self.igdb_client_id is None:
            raise ValueError("GAMELIB_RESOLVER is on but GAMELIB_IGDB_CLIENT_ID and GAMELIB_IGDB_CLIENT_SECRET "
                             "are not set")

    @property
    def has_igdb(self) -> bool:
        return self.igdb_client_id is not None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        sources = tuple(_csv(env["GAMELIB_SOURCES"])) if env.get("GAMELIB_SOURCES") else tuple(REGISTRY)
        for sid in sources:
            if sid not in REGISTRY:
                raise ValueError(f"GAMELIB_SOURCES: unknown source {sid!r}")
        ingest: dict[str, set[str]] = {}
        # Any part of an entry may be a token, so errors name the entry by position, never by content.
        for n, item in enumerate(_csv(env.get("GAMELIB_INGEST_TOKENS", "")), start=1):
            ids, sep, token = item.partition("=")
            token = token.strip()
            if not sep or not token:
                raise ValueError(f"GAMELIB_INGEST_TOKENS: entry {n} is not 'source+source=token'")
            sids = [s.strip() for s in ids.split("+") if s.strip()]
            if not sids:
                raise ValueError(f"GAMELIB_INGEST_TOKENS: entry {n} names no source before '='")
            for sid in sids:
                if sid not in REGISTRY:
                    raise ValueError(f"GAMELIB_INGEST_TOKENS: entry {n} names an unknown source")
                ingest.setdefault(sid, set()).add(token)
        client_id = (env.get("GAMELIB_IGDB_CLIENT_ID") or "").strip() or None
        client_secret = (env.get("GAMELIB_IGDB_CLIENT_SECRET") or "").strip() or None
        resolver = _flag("GAMELIB_RESOLVER", env.get("GAMELIB_RESOLVER"))
        return cls(
            db_path=env.get("GAMELIB_DB") or "/data/library.sqlite",
            read_tokens=frozenset(_csv(env.get("GAMELIB_READ_TOKENS", ""))),
            admin_tokens=frozenset(_csv(env.get("GAMELIB_ADMIN_TOKENS", ""))),
            ingest_tokens={k: frozenset(v) for k, v in ingest.items()},
            sources=sources,
            max_body_bytes=int(env.get("GAMELIB_MAX_BODY_BYTES") or 2097152),
            port=int(env.get("GAMELIB_PORT") or 8080),
            igdb_client_id=client_id,
            igdb_client_secret=client_secret,
            resolver=client_id is not None if resolver is None else resolver,
        )
