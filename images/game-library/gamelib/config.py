"""Settings, read from the environment."""
from collections.abc import Mapping
from dataclasses import dataclass

from .sources import REGISTRY


def _csv(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


@dataclass(frozen=True)
class Settings:
    db_path: str
    read_tokens: frozenset[str]
    admin_tokens: frozenset[str]
    ingest_tokens: dict[str, frozenset[str]]  # source id -> tokens allowed to ingest it
    sources: tuple[str, ...]
    max_body_bytes: int
    port: int

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        sources = tuple(_csv(env["GAMELIB_SOURCES"])) if env.get("GAMELIB_SOURCES") else tuple(REGISTRY)
        for sid in sources:
            if sid not in REGISTRY:
                raise ValueError(f"GAMELIB_SOURCES: unknown source {sid!r}")
        ingest: dict[str, set[str]] = {}
        for item in _csv(env.get("GAMELIB_INGEST_TOKENS", "")):
            ids, sep, token = item.partition("=")
            token = token.strip()
            if not sep or not token:
                raise ValueError(f"GAMELIB_INGEST_TOKENS: bad entry {item!r}")
            for sid in (s.strip() for s in ids.split("+") if s.strip()):
                if sid not in REGISTRY:
                    raise ValueError(f"GAMELIB_INGEST_TOKENS: unknown source {sid!r}")
                ingest.setdefault(sid, set()).add(token)
        return cls(
            db_path=env.get("GAMELIB_DB") or "/data/library.sqlite",
            read_tokens=frozenset(_csv(env.get("GAMELIB_READ_TOKENS", ""))),
            admin_tokens=frozenset(_csv(env.get("GAMELIB_ADMIN_TOKENS", ""))),
            ingest_tokens={k: frozenset(v) for k, v in ingest.items()},
            sources=sources,
            max_body_bytes=int(env.get("GAMELIB_MAX_BODY_BYTES") or 16777216),
            port=int(env.get("GAMELIB_PORT") or 8080),
        )
