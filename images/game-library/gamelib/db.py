"""SQLite connection and schema."""
import sqlite3

SCHEMA_VERSION = "1"

_SCHEMA_V1 = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE source (
  id TEXT PRIMARY KEY, list TEXT NOT NULL, mode TEXT NOT NULL, expected_interval_s INTEGER NOT NULL,
  accepted_generation TEXT, accepted_attempt_at TEXT, accepted_hash TEXT, accepted_at TEXT,
  latest_complete INTEGER NOT NULL DEFAULT 0, last_complete_at TEXT,
  latest_attempt_at TEXT, latest_attempt_outcome TEXT, last_error TEXT,
  held_generation TEXT, held_reason TEXT);
CREATE TABLE entry (
  source_id TEXT NOT NULL REFERENCES source(id), source_key TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'game', fields TEXT NOT NULL DEFAULT '{}',
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, gone_at TEXT,
  PRIMARY KEY (source_id, source_key));
CREATE TABLE copy (
  copy_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_key TEXT NOT NULL,
  format TEXT NOT NULL, status TEXT NOT NULL, status_detail TEXT NOT NULL DEFAULT '',
  storefront TEXT NOT NULL, platforms TEXT NOT NULL, platform_families TEXT NOT NULL,
  platform_basis TEXT NOT NULL, evidence TEXT, acquired_at TEXT, gone_at TEXT,
  FOREIGN KEY (source_id, source_key) REFERENCES entry(source_id, source_key));
CREATE TABLE entry_override (
  source_id TEXT NOT NULL, source_key TEXT NOT NULL, title TEXT, ignored INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL, PRIMARY KEY (source_id, source_key));
CREATE TABLE counter (name TEXT NOT NULL, source_id TEXT NOT NULL, value INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (name, source_id));
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Create the schema if absent; safe to call repeatedly."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone()
    if has_meta:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-check under the write lock so concurrent migrators don't both create.
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone():
            for stmt in _SCHEMA_V1.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,)
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
