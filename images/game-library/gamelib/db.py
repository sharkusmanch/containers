"""SQLite connection and schema."""
import sqlite3

SCHEMA_VERSION = "2"


class SchemaTooNew(RuntimeError):
    """The database was written by a newer version of this service."""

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


_SCHEMA_V2_ADDITIONS = """
CREATE TABLE game (id INTEGER PRIMARY KEY, igdb_id INTEGER UNIQUE, name TEXT NOT NULL, slug TEXT,
  game_type TEXT NOT NULL DEFAULT 'unknown', release_year INTEGER, version_parent INTEGER,
  provisional_source TEXT, provisional_key TEXT, updated_at TEXT NOT NULL,
  UNIQUE (provisional_source, provisional_key));
CREATE TABLE alias (game_id INTEGER NOT NULL REFERENCES game(id) ON DELETE CASCADE,
  alias_norm TEXT NOT NULL, kind TEXT NOT NULL, PRIMARY KEY (game_id, alias_norm, kind));
CREATE INDEX alias_by_norm ON alias(alias_norm);
CREATE TABLE relation (game_id INTEGER NOT NULL REFERENCES game(id) ON DELETE CASCADE, kind TEXT NOT NULL,
  other_id INTEGER NOT NULL REFERENCES game(id) ON DELETE CASCADE, PRIMARY KEY (game_id, kind, other_id));
CREATE INDEX IF NOT EXISTS relation_by_other ON relation(other_id, kind);
CREATE TABLE resolution (source_id TEXT NOT NULL, source_key TEXT NOT NULL, game_id INTEGER REFERENCES game(id),
  state TEXT NOT NULL, method TEXT, confidence REAL, rule TEXT, candidates TEXT NOT NULL DEFAULT '[]',
  basis TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  next_try_at TEXT, resolved_at TEXT, PRIMARY KEY (source_id, source_key),
  FOREIGN KEY (source_id, source_key) REFERENCES entry(source_id, source_key));
CREATE INDEX IF NOT EXISTS resolution_by_game ON resolution(game_id);
CREATE TABLE igdb_cache (request_hash TEXT PRIMARY KEY, endpoint TEXT NOT NULL, body TEXT NOT NULL,
  fetched_at TEXT NOT NULL);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _run(conn: sqlite3.Connection, script: str) -> None:
    for stmt in script.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def _version(conn: sqlite3.Connection) -> str | None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
        return None
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    return row[0] if row else None


def _check_not_newer(version: str | None) -> None:
    if version is not None and int(version) > int(SCHEMA_VERSION):
        raise SchemaTooNew(
            f"database schema version {version} is newer than supported {SCHEMA_VERSION}")


def migrate(conn: sqlite3.Connection) -> None:
    """Create or upgrade the schema to SCHEMA_VERSION; safe to call repeatedly and concurrently.

    Raises SchemaTooNew for a database written by a newer service."""
    version = _version(conn)
    _check_not_newer(version)
    if version == SCHEMA_VERSION:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-check under the write lock so concurrent migrators don't both create or upgrade.
        version = _version(conn)
        _check_not_newer(version)
        if version is None:
            _run(conn, _SCHEMA_V1)
            _run(conn, _SCHEMA_V2_ADDITIONS)
            conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        elif version == "1":
            _run(conn, _SCHEMA_V2_ADDITIONS)
            conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (SCHEMA_VERSION,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
