"""Environment configuration. Tokens are parsed once; the spec never reaches a log."""
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

SCOPES = frozenset({"publish", "state", "read"})

DEFAULT_LOCAL_TAGS = [
    "[EMT] *", "[UPS] *", "[PA] *", "[DH] *", "[Ludusavi] *", "[GGDeals] *",
    "Undesired *", "Aspect ratio: *", "Missing Trailer", "Missing Game Music", "Audit: *",
]


@dataclass(frozen=True)
class TokenInfo:
    host: str
    scopes: frozenset[str]


def parse_tokens(spec: str) -> dict[str, TokenInfo]:
    """`host:scope+scope=token,host:scope=token` -> {token: TokenInfo}."""
    tokens: dict[str, TokenInfo] = {}
    for item in spec.split(","):
        item = item.strip()
        left, sep, token = item.rpartition("=")
        host, colon, scope_text = left.partition(":")
        if not sep or not colon or not token or not host:
            raise ValueError("MIRROR_TOKENS entries must look like host:scope+scope=token")
        scopes = frozenset(s for s in scope_text.split("+"))
        if not scopes or not scopes <= SCOPES:
            raise ValueError(f"MIRROR_TOKENS: unknown scope for host {host!r} "
                             f"(allowed: {', '.join(sorted(SCOPES))})")
        if token in tokens:
            raise ValueError("MIRROR_TOKENS: duplicate token value")
        tokens[token] = TokenInfo(host, scopes)
    return tokens


def _json(env: Mapping[str, str], name: str, kind: type, default):
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"{name} is not valid JSON") from e
    if not isinstance(value, kind):
        raise ValueError(f"{name} must be a JSON {kind.__name__}")
    return value


@dataclass(frozen=True)
class Config:
    tokens: dict[str, TokenInfo]
    roles: dict[str, str]
    profiles: dict[str, dict] = field(default_factory=dict)
    local_tags: list[str] = field(default_factory=lambda: list(DEFAULT_LOCAL_TAGS))
    db_path: Path = Path("/data/mirror.sqlite")
    blob_dir: Path = Path("/data/blobs")
    cache_dir: Path = Path("/cache")
    port: int = 8080

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Config":
        tokens = parse_tokens(env.get("MIRROR_TOKENS", ""))
        roles: dict[str, str] = {}
        for info in tokens.values():
            if "publish" in info.scopes:
                roles[info.host] = "publisher"
            else:
                roles.setdefault(info.host, "subscriber")
        local_tags = _json(env, "MIRROR_LOCAL_TAGS", list, list(DEFAULT_LOCAL_TAGS))
        if not all(isinstance(t, str) for t in local_tags):
            raise ValueError("MIRROR_LOCAL_TAGS must be a list of strings")
        try:
            port = int(env.get("MIRROR_PORT", "8080"))
        except ValueError as e:
            raise ValueError("MIRROR_PORT must be an integer") from e
        return cls(
            tokens=tokens,
            roles=roles,
            profiles=_json(env, "MIRROR_PROFILES", dict, {}),
            local_tags=local_tags,
            db_path=Path(env.get("MIRROR_DB", "/data/mirror.sqlite")),
            blob_dir=Path(env.get("MIRROR_BLOBS", "/data/blobs")),
            cache_dir=Path(env.get("MIRROR_CACHE", "/cache")),
            port=port,
        )
