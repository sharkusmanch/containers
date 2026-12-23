"""Environment configuration. Tokens are parsed once; the spec never reaches a log."""
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

SCOPES = frozenset({"publish", "state", "read"})

DEFAULT_LOCAL_TAGS = [
    "[EMT] *", "[UPS] *", "[PA] *", "[DH] *", "[Ludusavi] *", "[GGDeals] *", "[HLTB] *",
    "[SS] *", "[SSV] *", "Undesired *", "Aspect ratio: *", "No Media: *", "Missing Trailer",
    "Missing Microtrailer", "Missing Game Music", "Audit: *",
]
# Distinct games a host may change before the brake refuses a push (ops.py).
DEFAULT_BRAKE_PER_HOUR = 50
DEFAULT_BRAKE_PER_PUSH = 200
# The host `revert` writes as (ops.py), so no token may claim it.
REVERT_HOST = "revert"
ROMM_PLUGIN = "9700aa21-447d-41b4-a989-acd38f407d9f"
# Library plugins whose GameId names the same game on every host.
DEFAULT_KEYED_PLUGINS = [
    "cb91dfc9-b977-43bf-8e70-55f46e410fab",  # Steam
    "aebe8b7c-6dc3-4a66-af31-e7375c6b5e9e",  # GOG
    "00000002-dbd1-46c6-b5d0-b1ba559d10e4",  # Epic
    "7e4fbb5e-2ae3-48d4-8ba0-6b30e7a4e287",  # Xbox
    "402674cd-4af6-4886-b6ec-0e695bfa0688",  # Amazon
    "96e8c4bc-ec5c-4c8b-87e7-18ee5a690626",  # Humble
    "c2f038e5-8b92-4877-91f1-da9094155fc5",  # Ubisoft Connect
    "85dd7072-2f20-4e76-a007-41035e390724",  # EA app
    "e3c26a3d-d695-4cb7-a769-5ff7612c7edd",  # Battle.net
    ROMM_PLUGIN,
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
        if host == REVERT_HOST:
            raise ValueError(f"MIRROR_TOKENS: host {REVERT_HOST!r} is reserved")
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


def _strings(env: Mapping[str, str], name: str, default):
    value = _json(env, name, list, default)
    if value is not None and not all(isinstance(v, str) for v in value):
        raise ValueError(f"{name} must be a list of strings")
    return value


@dataclass(frozen=True)
class Config:
    tokens: dict[str, TokenInfo]
    roles: dict[str, str]
    profiles: dict[str, dict] = field(default_factory=dict)
    local_tags: list[str] = field(default_factory=lambda: list(DEFAULT_LOCAL_TAGS))
    local_features: list[str] = field(default_factory=list)
    local_categories: list[str] = field(default_factory=list)
    keyed_plugins: list[str] = field(default_factory=lambda: list(DEFAULT_KEYED_PLUGINS))
    key_allowlist: list[str] | None = None  # None: every keyed game
    brake_games_per_hour: int = DEFAULT_BRAKE_PER_HOUR
    brake_games_per_push: int = DEFAULT_BRAKE_PER_PUSH
    db_path: Path = Path("/data/mirror.sqlite")
    blob_dir: Path = Path("/data/blobs")
    cache_dir: Path = Path("/cache")
    port: int = 8080

    @property
    def data_dir(self) -> Path:
        """Where the database, its snapshots and the server lock live."""
        return self.db_path.parent

    @classmethod
    def from_env(cls, env: Mapping[str, str], serving: bool = True) -> "Config":
        """`serving=False` (pod-side commands) reads no tokens: a maintenance pod has none."""
        tokens = parse_tokens(env.get("MIRROR_TOKENS", "")) if serving else {}
        roles: dict[str, str] = {}
        for info in tokens.values():
            if "publish" in info.scopes:
                roles[info.host] = "publisher"
            else:
                roles.setdefault(info.host, "subscriber")
        keyed = _strings(env, "MIRROR_KEYED_PLUGINS", list(DEFAULT_KEYED_PLUGINS))
        try:
            port = int(env.get("MIRROR_PORT", "8080"))
        except ValueError as e:
            raise ValueError("MIRROR_PORT must be an integer") from e
        return cls(
            tokens=tokens,
            roles=roles,
            profiles=_json(env, "MIRROR_PROFILES", dict, {}),
            local_tags=_strings(env, "MIRROR_LOCAL_TAGS", list(DEFAULT_LOCAL_TAGS)),
            local_features=_strings(env, "MIRROR_LOCAL_FEATURES", []),
            local_categories=_strings(env, "MIRROR_LOCAL_CATEGORIES", []),
            keyed_plugins=[p.lower() for p in keyed],
            key_allowlist=_strings(env, "MIRROR_KEY_ALLOWLIST", None),
            db_path=Path(env.get("MIRROR_DB", "/data/mirror.sqlite")),
            blob_dir=Path(env.get("MIRROR_BLOBS", "/data/blobs")),
            cache_dir=Path(env.get("MIRROR_CACHE", "/cache")),
            port=port,
        )
