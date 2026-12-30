"""SQLite connection and schema. One connection per Store; the Store serialises access."""
import secrets
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value NOT NULL  -- untyped: integers stay integers, the mirror_id stays text
) WITHOUT ROWID;

-- One row per game key. seq is the global seq of the record's latest change.
CREATE TABLE IF NOT EXISTS games (
    key                 TEXT PRIMARY KEY,
    seq                 INTEGER NOT NULL,
    categories_complete INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
CREATE UNIQUE INDEX IF NOT EXISTS games_by_seq ON games (seq);

-- A row exists once the field was written. value is canonical JSON of the normalised value,
-- rev counts its accepted changes, times are YYYY-MM-DDTHH:MM:SS.fffZ in server time.
CREATE TABLE IF NOT EXISTS fields (
    key         TEXT NOT NULL REFERENCES games (key),
    field       TEXT NOT NULL,
    value       TEXT NOT NULL,
    rev         INTEGER NOT NULL,
    changed_at  TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_host TEXT NOT NULL,
    bulk        INTEGER NOT NULL,
    PRIMARY KEY (key, field)
) WITHOUT ROWID;
-- The rendition warm-up reads one image field across all records (records.IMAGE_SHAS_SQL).
-- Not (field, value): values include long descriptions.
CREATE INDEX IF NOT EXISTS fields_by_field ON fields (field);

-- Per-element category state. name_lc is the case-insensitive key, name the latest spelling.
CREATE TABLE IF NOT EXISTS categories (
    key         TEXT NOT NULL REFERENCES games (key),
    name_lc     TEXT NOT NULL,
    name        TEXT NOT NULL,
    present     INTEGER NOT NULL,
    rev         INTEGER NOT NULL,
    changed_at  TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_host TEXT NOT NULL,
    bulk        INTEGER NOT NULL,
    PRIMARY KEY (key, name_lc)
) WITHOUT ROWID;

-- Final results by op_id, so a retried op is never applied twice.
CREATE TABLE IF NOT EXISTS ops (
    op_id       TEXT PRIMARY KEY,
    host        TEXT NOT NULL,
    received_at TEXT NOT NULL,
    result_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ops_by_received ON ops (received_at);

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
    report_at     TEXT,
    brake_trips   INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

-- Ops received per host and result since the database was made; never pruned (/metrics).
CREATE TABLE IF NOT EXISTS op_counts (
    host   TEXT NOT NULL,
    result TEXT NOT NULL,
    n      INTEGER NOT NULL,
    PRIMARY KEY (host, result)
) WITHOUT ROWID;

-- Every op received, rejected ones too, and one row per game of a braked push (history.py).
CREATE TABLE IF NOT EXISTS history (
    id          INTEGER PRIMARY KEY,
    op_id       TEXT,
    key         TEXT,
    field       TEXT,
    name        TEXT,
    old         TEXT,
    new         TEXT,
    host        TEXT NOT NULL,
    changed_at  TEXT,
    received_at TEXT NOT NULL,
    result      TEXT NOT NULL,
    rev         INTEGER,
    fill        INTEGER NOT NULL,
    bulk        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS history_by_key ON history (key, id);
CREATE INDEX IF NOT EXISTS history_by_changed ON history (host, changed_at);
CREATE INDEX IF NOT EXISTS history_by_host ON history (host, received_at);
CREATE INDEX IF NOT EXISTS history_by_received ON history (received_at);
"""


def new_mirror_id() -> str:
    """128 random bits: hosts compare it to notice that the mirror was restored or wiped."""
    return secrets.token_hex(16)


def rotate_mirror_id(path: str | Path) -> None:
    conn = connect(path)
    try:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'mirror_id'", (new_mirror_id(),))
    finally:
        conn.close()


def _check_version(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'meta'").fetchone():
        return
    version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if version is not None and version[0] != SCHEMA_VERSION:
        raise RuntimeError(f"database schema {version[0]} does not match this build "
                           f"({SCHEMA_VERSION}); there is no migration")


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
        # Before the schema statements: there is no migration, and on another version's tables
        # they would fail with an error that does not say why.
        _check_version(conn)
        # Statement by statement: executescript() would COMMIT the open transaction first.
        for statement in SCHEMA.split(";\n"):
            if statement.strip():
                conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('seq', 0)")
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('mirror_id', ?)",
                     (new_mirror_id(),))
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                     (SCHEMA_VERSION,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        conn.close()
        raise
    return conn
