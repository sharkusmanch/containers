"""SQLite connection and schema. One connection per Store; the Store serialises access."""
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
) WITHOUT ROWID;

-- One row per game_key. seq is the global seq of the record's latest change.
CREATE TABLE IF NOT EXISTS games (
    game_key   TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) WITHOUT ROWID;
CREATE UNIQUE INDEX IF NOT EXISTS games_by_seq ON games (seq);

-- value is canonical JSON of the normalised value. Times are YYYY-MM-DDTHH:MM:SS.fffZ.
CREATE TABLE IF NOT EXISTS fields (
    game_key    TEXT NOT NULL REFERENCES games (game_key),
    field       TEXT NOT NULL,
    value       TEXT NOT NULL,
    changed_at  TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_host TEXT NOT NULL,
    explicit    INTEGER NOT NULL,
    PRIMARY KEY (game_key, field)
) WITHOUT ROWID;

-- Per-element category state. name_key is the case-insensitive key, name the latest spelling.
CREATE TABLE IF NOT EXISTS categories (
    game_key    TEXT NOT NULL REFERENCES games (game_key),
    name_key    TEXT NOT NULL,
    name        TEXT NOT NULL,
    present     INTEGER NOT NULL,
    changed_at  TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_host TEXT NOT NULL,
    PRIMARY KEY (game_key, name_key)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS blobs (
    sha256       TEXT PRIMARY KEY,
    size         INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    created_at   TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS hosts (
    host          TEXT PRIMARY KEY,
    last_push     TEXT,
    last_pull     TEXT,
    last_pull_seq INTEGER,
    report        TEXT,
    report_at     TEXT
) WITHOUT ROWID;
"""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the database in WAL mode with the schema in place.

    Autocommit mode: callers open their own transactions with BEGIN IMMEDIATE.
    """
    conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # A push is acknowledged to the host, which then drops it from its queue: keep it on disk.
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Statement by statement: executescript() would COMMIT the open transaction first.
        for statement in SCHEMA.split(";\n"):
            if statement.strip():
                conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('seq', 0)")
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if version is None:
            conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                         (SCHEMA_VERSION,))
        elif version[0] > SCHEMA_VERSION:
            raise RuntimeError(f"database schema {version[0]} is newer than this build "
                               f"({SCHEMA_VERSION})")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        conn.close()
        raise
    return conn
