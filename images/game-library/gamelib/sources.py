"""Registry of known sources and their ingest plan."""
import sqlite3
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class SourceDef:
    id: str
    list: str
    mode: str
    expected_interval_s: int
    proof: str
    required_chains: tuple[str, ...] = ()
    # A one-time import that is never refreshed: its facts describe its `data_at`, not the present.
    snapshot: bool = False


REGISTRY: dict[str, SourceDef] = {
    s.id: s
    for s in (
        SourceDef("manual", "library", "manual", 0, "count"),
        SourceDef("xbox-ta", "library", "manual", 0, "count", snapshot=True),
        SourceDef("xbox-microsoft", "library", "push", 86400, "pagination", ("licences", "orders")),
        SourceDef("steam", "library", "pull", 86400, "count"),
        SourceDef("xbox-wishlist", "wishlist", "pull", 900, "count"),
        SourceDef("steam-wishlist", "wishlist", "pull", 900, "ids"),
    )
}


def ensure_sources(conn: sqlite3.Connection, enabled: Iterable[str]) -> None:
    """Insert missing source rows; refresh static columns of existing ones only."""
    for sid in enabled:
        d = REGISTRY[sid]
        conn.execute(
            "INSERT INTO source (id, list, mode, expected_interval_s) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET list=excluded.list, mode=excluded.mode, "
            "expected_interval_s=excluded.expected_interval_s",
            (d.id, d.list, d.mode, d.expected_interval_s),
        )
