import sqlite3

import pytest

from gamelib import db
from gamelib.db import SchemaTooNew, migrate
from gamelib.db import connect as _connect

_opened = []


def connect(path):
    """gamelib.db.connect, remembering the connection so the test's teardown closes it."""
    conn = _connect(path)
    _opened.append(conn)
    return conn


@pytest.fixture(autouse=True)
def _close_connections():
    yield
    while _opened:
        _opened.pop().close()

V1_DDL = """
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

NEW_TABLES = ("game", "alias", "relation", "resolution", "igdb_cache")
V1_TABLES = ("meta", "source", "entry", "copy", "entry_override", "counter")


def _tables(c):
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _version(c):
    return c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]


def _dump(c):
    return {t: [tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in V1_TABLES}


def _v1_db(path):
    c = connect(path)
    for stmt in V1_DDL.split(";"):
        if stmt.strip():
            c.execute(stmt)
    c.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    c.execute("INSERT INTO source (id, list, mode, expected_interval_s) VALUES ('s1', 'owned', 'snapshot', 60)")
    for key in ("a", "b"):
        c.execute("INSERT INTO entry (source_id, source_key, title, first_seen, last_seen) "
                  "VALUES ('s1', ?, ?, 't0', 't1')", (key, "Title " + key))
    for cid, key in (("c1", "a"), ("c2", "a"), ("c3", "b")):
        c.execute("INSERT INTO copy (copy_id, source_id, source_key, format, status, storefront, platforms, "
                  "platform_families, platform_basis) VALUES (?, 's1', ?, 'digital', 'owned', 'x', '[]', '[]', 'b')",
                  (cid, key))
    c.execute("INSERT INTO entry_override VALUES ('s1', 'a', 'Renamed', 0, 't2')")
    c.execute("INSERT INTO counter VALUES ('n', 's1', 5)")
    return c


def test_fresh_database_is_v3_with_every_table(tmp_path):
    c = connect(str(tmp_path / "f.sqlite"))
    migrate(c)
    assert db.SCHEMA_VERSION == "3"
    assert _version(c) == "3"
    assert set(V1_TABLES + NEW_TABLES) <= _tables(c)


def test_v1_upgrades_keeping_every_row(tmp_path):
    c = _v1_db(str(tmp_path / "u.sqlite"))
    before = _dump(c)
    assert before["entry"] and before["copy"] and before["entry_override"]
    migrate(c)
    assert _version(c) == "3"
    after = _dump(c)
    after["meta"] = [r for r in after["meta"] if r[0] != "schema_version"]
    before["meta"] = [r for r in before["meta"] if r[0] != "schema_version"]
    assert after == before
    for t in NEW_TABLES:
        assert c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


def _relation_by_other(c):
    return [r["name"] for r in c.execute("PRAGMA index_info('relation_by_other')")]


def test_relation_is_indexed_by_its_other_side_fresh_and_after_upgrade(tmp_path):
    fresh = connect(str(tmp_path / "f.sqlite"))
    migrate(fresh)
    upgraded = _v1_db(str(tmp_path / "u.sqlite"))
    migrate(upgraded)
    assert _relation_by_other(fresh) == _relation_by_other(upgraded) == ["other_id", "kind"]


def test_migrate_twice_is_a_noop(tmp_path):
    c = connect(str(tmp_path / "i.sqlite"))
    migrate(c)
    before = c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    migrate(c)
    assert _version(c) == "3"
    assert c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == before


def test_newer_schema_is_refused(tmp_path):
    c = connect(str(tmp_path / "n.sqlite"))
    migrate(c)
    c.execute("UPDATE meta SET value='4' WHERE key='schema_version'")
    with pytest.raises(SchemaTooNew):
        migrate(c)
    assert issubclass(SchemaTooNew, RuntimeError)
    assert _version(c) == "4"


def test_failed_upgrade_leaves_v1_untouched(tmp_path, monkeypatch):
    c = _v1_db(str(tmp_path / "x.sqlite"))
    monkeypatch.setattr(db, "_SCHEMA_V2_ADDITIONS", db._SCHEMA_V2_ADDITIONS + "; CREATE TABLE broken (")
    with pytest.raises(sqlite3.OperationalError):
        migrate(c)
    assert _version(c) == "1"
    assert not (set(NEW_TABLES) & _tables(c))
    assert not c.in_transaction


def test_resolution_requires_an_existing_entry(tmp_path):
    c = connect(str(tmp_path / "fk.sqlite"))
    migrate(c)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO resolution (source_id, source_key, state, basis) VALUES ('s', 'k', 'pending', 'b')")


def test_app_startup_refuses_a_newer_schema(tmp_path):
    from fastapi.testclient import TestClient

    from gamelib.api import create_app
    from gamelib.config import Settings
    from gamelib.sources import REGISTRY

    path = str(tmp_path / "v4.sqlite")
    c = connect(path)
    migrate(c)
    c.execute("UPDATE meta SET value='4' WHERE key='schema_version'")
    c.close()
    settings = Settings(db_path=path, read_tokens=frozenset({"r"}), admin_tokens=frozenset({"a"}),
                        ingest_tokens={}, sources=tuple(REGISTRY), max_body_bytes=1000, port=8080)
    with pytest.raises(SchemaTooNew):
        with TestClient(create_app(settings)):
            pass


def _v2_db(path):
    conn = _v1_db(path)
    db._run(conn, db._SCHEMA_V2_ADDITIONS)
    conn.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    conn.execute("INSERT INTO game (id, igdb_id, name, updated_at) VALUES (17, 23, 'Title a', 't2')")
    conn.execute("INSERT INTO alias VALUES (17, 'title a', 'name')")
    conn.execute("INSERT INTO resolution (source_id, source_key, game_id, state, basis) "
                 "VALUES ('s1', 'a', 17, 'resolved', 'b')")
    return conn


def test_v2_upgrades_without_changing_entries_copies_or_identity(tmp_path):
    c = _v2_db(str(tmp_path / "upgrade.sqlite"))
    before = {table: c.execute(f"SELECT * FROM {table}").fetchall()
              for table in ("entry", "copy", "game", "alias", "resolution")}
    migrate(c)
    assert _version(c) == "3"
    assert {table: c.execute(f"SELECT * FROM {table}").fetchall() for table in before} == before
    original = c.execute("SELECT copy_id, status FROM effective_copy ORDER BY copy_id").fetchall()
    assert [tuple(r) for r in original] == [("c1", "owned"), ("c2", "owned"), ("c3", "owned")]
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []


def test_failed_v3_upgrade_rolls_back_to_v2(tmp_path, monkeypatch):
    c = _v2_db(str(tmp_path / "rollback.sqlite"))
    before = c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    monkeypatch.setattr(db, "_SCHEMA_V3_ADDITIONS", db._SCHEMA_V3_ADDITIONS + "; CREATE TABLE broken (")
    with pytest.raises(sqlite3.OperationalError):
        migrate(c)
    assert _version(c) == "2"
    assert c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == before
    assert not c.in_transaction
