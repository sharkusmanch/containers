"""Manual title and ignore overrides; ingest never writes entry_override."""
import sqlite3
from datetime import datetime

from .timeutil import fmt_ts


class UnknownEntry(LookupError):
    pass


def _require(conn: sqlite3.Connection, source_id: str, source_key: str) -> None:
    if not conn.execute("SELECT 1 FROM source WHERE id=?", (source_id,)).fetchone():
        raise KeyError(source_id)
    if not conn.execute("SELECT 1 FROM entry WHERE source_id=? AND source_key=?",
                        (source_id, source_key)).fetchone():
        raise UnknownEntry(f"{source_id}/{source_key}")


def set_title(conn: sqlite3.Connection, source_id: str, source_key: str, title: str,
              now: datetime) -> None:
    """Set a manual title; a blank title clears it."""
    _require(conn, source_id, source_key)
    value = title.strip() or None
    conn.execute(
        "INSERT INTO entry_override (source_id, source_key, title, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(source_id, source_key) DO UPDATE SET title=excluded.title, "
        "updated_at=excluded.updated_at",
        (source_id, source_key, value, fmt_ts(now)))


def set_ignored(conn: sqlite3.Connection, source_id: str, source_key: str, ignored: bool,
                now: datetime) -> None:
    _require(conn, source_id, source_key)
    conn.execute(
        "INSERT INTO entry_override (source_id, source_key, ignored, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(source_id, source_key) DO UPDATE SET ignored=excluded.ignored, "
        "updated_at=excluded.updated_at",
        (source_id, source_key, 1 if ignored else 0, fmt_ts(now)))
