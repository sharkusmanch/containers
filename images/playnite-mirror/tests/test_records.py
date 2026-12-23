"""Store mechanics: paging, normalised storage, persistence, concurrency, hostile input.
The merge rules are in test_ops.py."""
import sqlite3
import threading
from datetime import timedelta

import pytest
from helpers import KEY, NOW, SHA_A, cat, game, k, op, push, results, ts

from mirror.records import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "mirror.sqlite")
    yield s
    s.close()


def test_offline_edit_from_days_ago_loses(store):
    push(store, game(op("completion_status", "Beaten", at=-10)))
    r = push(store, game(op("completion_status", "Playing", at=-3 * 24 * 60)), host="ally-x20")
    assert results(r) == ["older"]
    assert store.get(KEY)["fields"]["completion_status"]["value"] == "Beaten"


def test_changes_paging(store):
    for i in range(5):
        push(store, game(op("name", f"G{i}"), key=k(i)))
    page = store.changes(0, 2)
    assert [r["game_key"] for r in page["records"]] == [k(0), k(1)]
    assert page["next"] == 2 and page["head"] == 5
    page = store.changes(page["next"], 2)
    assert [r["seq"] for r in page["records"]] == [3, 4] and page["next"] == 4
    page = store.changes(4, 2)
    assert [r["game_key"] for r in page["records"]] == [k(4)] and page["next"] == 5
    page = store.changes(5, 2)
    assert page["records"] == [] and page["next"] == 5 and page["head"] == 5
    # A changed record moves to the end of the feed, once.
    push(store, game(op("name", "G1b", base=1), key=k(1)))
    page = store.changes(0, 500)
    assert [r["game_key"] for r in page["records"]] == [k(0), k(2), k(3), k(4), k(1)]
    assert page["records"][-1]["fields"]["name"]["value"] == "G1b"


def test_list_normalisation(store):
    r = push(store, game(op("genres", [" RPG", "rpg", "Action", ""])))
    assert results(r) == ["accepted"]
    assert store.get(KEY)["fields"]["genres"]["value"] == ["Action", "RPG"]
    # The same set in another order, with duplicates and padding, is not a change.
    assert push(store, game(op("genres", ["RPG", "Action ", "rpg"], at=1, base=1)))["seq"] == 1


def test_invalid_values(store):
    missing = op("favorite", True)
    del missing["value"]
    r = push(store, game(op("critic_score", 101), op("release_date", "2003-13"),
                         op("cover", {"size": 3}), missing, op("name", "ok")))
    assert results(r) == ["invalid_value"] * 4 + ["accepted"]
    assert set(store.get(KEY)["fields"]) == {"name"}


def test_status_hosts_and_reports(store):
    push(store, game(op("name", "A")))
    store.record_pull("ally-x20", 1, now=NOW + timedelta(seconds=1))
    store.save_report("ally-x20", {"version": "0.1.0", "pending": 0},
                      now=NOW + timedelta(seconds=2))
    s = store.status()
    assert s["records"] == 1 and s["categories_complete_records"] == 0
    assert s["hosts"]["apollo"] == {"last_push": ts(0), "last_pull": None,
                                    "last_pull_seq": None, "report": None, "report_at": None,
                                    "brake_trips": 0}
    ally = s["hosts"]["ally-x20"]
    assert ally["last_pull"] == "2026-12-20T12:00:01.000Z" and ally["last_pull_seq"] == 1
    assert ally["report"] == {"version": "0.1.0", "pending": 0}
    assert ally["report_at"] == "2026-12-20T12:00:02.000Z" and ally["last_push"] is None


def test_persists_across_reopen(tmp_path):
    s = Store(tmp_path / "m.sqlite")
    s.add_blob_row(SHA_A, 1, "image/png")
    edit = op("icon", {"sha256": SHA_A})
    push(s, game(edit, op("tags", ["b", "A"])))
    s.close()
    s = Store(tmp_path / "m.sqlite")
    assert s.get(KEY)["fields"]["tags"]["value"] == ["A", "b"]
    assert s.changes(0, 10)["head"] == 1
    assert s.blob_row(SHA_A) == {"sha256": SHA_A, "size": 1, "content_type": "image/png"}
    # The op is still known: replaying it changes nothing.
    assert push(s, game(edit))["seq"] == 1
    s.close()


def test_concurrent_pushes_keep_seq_consistent(store):
    def worker(n):
        for i in range(20):
            push(store, game(op("name", "x"), key=k(f"{n}-{i}")))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    feed = store.changes(0, 500)
    assert feed["head"] == 80
    assert [r["seq"] for r in feed["records"]] == list(range(1, 81))


def test_lone_surrogate_is_invalid_not_a_poison_pill(store):
    # Json.NET emits a .NET string with a lone surrogate as "\ud800"; SQLite cannot encode it.
    r = push(store,
             game(op("notes", "bad \ud800"), op("favorite", True)),
             game(op("notes", "fine"), key=k(2)),
             game(op("notes", "x"), key=k("bad\udc00")),
             game(cat("ok"), cat("x\ud800"), key=k(4)),
             game(op("tags", ["a", "\udfff"]), op("links", [{"name": "\ud800", "url": "u"}]),
                  key=k(5)),
             host="ally-x20")
    assert results(r) == ["invalid_value", "accepted", "accepted", "invalid_value", "accepted",
                          "invalid_value", "scope", "scope"]
    assert r["seq"] == 3
    assert "notes" not in store.get(KEY)["fields"]
    assert store.get(k(2))["fields"]["notes"]["value"] == "fine"
    assert [c["name"] for c in store.get(k(4))["categories"]] == ["ok"]


def test_failed_commit_leaves_store_usable(store):
    # A deferred foreign key fails at COMMIT, which leaves SQLite's transaction open.
    with pytest.raises(sqlite3.IntegrityError), store._write():
        store._db.execute("PRAGMA defer_foreign_keys = ON")
        store._db.execute(
            "INSERT INTO fields VALUES ('nogame', 'name', '\"x\"', 1, 'a', 'b', 'c', 0)")
    assert not store._db.in_transaction
    r = push(store, game(op("name", "A")))
    assert r["seq"] == 1 and store.get("nogame") is None


def test_failed_push_applies_nothing(store, monkeypatch):
    edit = op("favorite", True)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(store, "_touch_host", boom)
    with pytest.raises(sqlite3.OperationalError):
        push(store, game(edit))
    monkeypatch.undo()
    assert store.get(KEY) is None
    r = push(store, game(edit))
    assert results(r) == ["accepted"] and r["seq"] == 1


def test_report_with_lone_surrogate(store):
    # A parsed body is stored with the surrogate escaped; raw text that SQLite cannot store is
    # a ValueError (the API answers 400), never an error inside the transaction.
    store.save_report("ally-x20", {"last_error": "x\ud800"}, now=NOW)
    assert store.status()["hosts"]["ally-x20"]["report"] == {"last_error": "x\ud800"}
    with pytest.raises(ValueError):
        store.save_report("ally-x20", '{"last_error": "x\ud800"}', now=NOW)
    with pytest.raises(ValueError):
        store.save_report("ally-x20", b'{"x": "\xff"}', now=NOW)


def test_older_schema_version_is_refused(tmp_path):
    Store(tmp_path / "m.sqlite").close()
    conn = sqlite3.connect(tmp_path / "m.sqlite")
    with conn:
        conn.execute("UPDATE meta SET value = 1 WHERE key = 'schema_version'")
    conn.close()
    with pytest.raises(RuntimeError, match="schema 1"):
        Store(tmp_path / "m.sqlite")


def test_a2_database_is_refused_clearly(tmp_path):
    # The A2/A3 layout had the same table names with other columns.
    conn = sqlite3.connect(tmp_path / "m.sqlite")
    with conn:
        conn.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL) WITHOUT ROWID;"
            "CREATE TABLE games (game_key TEXT PRIMARY KEY, seq INTEGER NOT NULL) WITHOUT ROWID;"
            "INSERT INTO meta VALUES ('schema_version', 1);")
    conn.close()
    with pytest.raises(RuntimeError, match="schema 1"):
        Store(tmp_path / "m.sqlite")
