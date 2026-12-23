"""History, the brake, revert, and the offline commands (rotate-id, wipe)."""
import fcntl
import os
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import KEY, NOW, PUB, SHA_A, cat, game, k, op, push, results, ts

from mirror import __main__ as entry
from mirror import cli
from mirror import history as history_module
from mirror.api import create_app
from mirror.config import Config
from mirror.records import Store

TOKENS = "apollo:publish+state+read=aaa,ally-x20:state+read=bbb,agent:read=ccc"
AGENT = {"Authorization": "Bearer ccc"}
HOST = "ally-x20"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "mirror.sqlite")
    yield s
    s.close()


@pytest.fixture
def env(tmp_path):
    return {"MIRROR_DB": str(tmp_path / "mirror.sqlite"), "MIRROR_BLOBS": str(tmp_path / "blobs"),
            "MIRROR_CACHE": str(tmp_path / "cache")}


def at(minutes):
    return NOW + timedelta(minutes=minutes)


def try_push(store, *games, host=HOST, now=NOW, **extra):
    scopes = PUB if host == "apollo" else frozenset({"state", "read"})
    body = {"mirror_id": store.mirror_id(), "sent_at": ts((now - NOW).total_seconds() / 60),
            "cursor": 0, "bulk": False, "games": list(games), **extra}
    return store.apply_push(host, scopes, body, now)


def toggles(numbers, **extra):
    return [game(op("favorite", True, **extra), key=k(i)) for i in numbers]


def history(store, key=KEY):
    return store.history(key, 1000)


def value(store, name, key=KEY):
    return store.get(key)["fields"][name]["value"]


def revert(store, since=0, until=60, host=HOST, dry_run=False):
    return store.revert(host, at(since), at(until), now=at(120), dry_run=dry_run)


def counts(reverted=0, reverted_to_default=0, changed_later=0, refused=0):
    return {"reverted": reverted, "reverted_to_default": reverted_to_default,
            "changed_later": changed_later, "refused": refused}


# ---- history -----------------------------------------------------------------------------------

def test_history_records_every_op(store):
    first_edit = op("favorite", True, at=-3)
    push(store, game(first_edit, cat("Couch", at=-2)), host=HOST)
    push(store, game(op("favorite", False, at=-30), op("name", "x"), op("hidden", True),
                     op("user_score", 900), op("cover", {"sha256": SHA_A})), host=HOST,
         now=at(1), sent_at=ts(1))
    rows = list(reversed(history(store)))
    assert [(r["field"], r["result"]) for r in rows] == [
        ("favorite", "accepted"), ("category", "accepted"), ("favorite", "older"),
        ("name", "scope"), ("hidden", "unknown_field"), ("user_score", "invalid_value"),
        ("cover", "scope")]
    assert rows[0] == {"op_id": first_edit["op_id"], "field": "favorite", "old": None,
                       "new": True, "host": HOST, "changed_at": ts(-3), "received_at": ts(0),
                       "result": "accepted"}
    assert rows[1]["name"] == "Couch" and rows[1]["old"] is None and rows[1]["new"] is True
    assert rows[2]["old"] is True and rows[2]["new"] is False and rows[2]["changed_at"] == ts(-30)
    assert rows[2]["received_at"] == ts(1) and rows[5]["new"] == 900


def test_history_records_missing_blob_and_unkeyed(store):
    push(store, game(op("cover", {"sha256": SHA_A})))
    push(store, game(op("favorite", True), key="nope:1"))
    assert [r["result"] for r in history(store)] == ["missing_blob"]
    assert [r["result"] for r in history(store, "nope:1")] == ["scope"]


def test_history_survives_hostile_values(tmp_path):
    config = Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_DB": str(tmp_path / "m.sqlite")})
    client = TestClient(create_app(config))
    store = client.app.state.store
    hostile = [op("notes", "bad \ud800"), op("critic_score", float("nan")),
               op("f\udc00", float("inf")), cat("x\ud800"), {"op_id": 7, "field": ["a"]}]
    assert results(push(store, game(*hostile))) == [
        "invalid_value", "invalid_value", "unknown_field", "invalid_value", "invalid_value"]
    r = client.get("/v1/history", params={"game_key": KEY}, headers=AGENT)
    assert r.status_code == 200 and len(r.json()["entries"]) == 5
    store.close()


def test_history_endpoint_newest_first(tmp_path):
    config = Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_DB": str(tmp_path / "m.sqlite")})
    client = TestClient(create_app(config))
    store = client.app.state.store
    push(store, game(op("notes", "a")))
    push(store, game(op("notes", "b", base=1)))
    get = lambda **p: client.get("/v1/history", params=p, headers=AGENT)
    assert [e["new"] for e in get(game_key=KEY).json()["entries"]] == ["b", "a"]
    assert [e["new"] for e in get(game_key=KEY, limit=1).json()["entries"]] == ["b"]
    assert get(game_key=k("other")).json() == {"entries": []}
    assert get().status_code == 422
    assert get(game_key=KEY, limit=1001).status_code == 422
    assert client.get("/v1/history", params={"game_key": KEY}).status_code == 401
    store.close()


def test_history_hidden_outside_key_allowlist(tmp_path):
    store = Store(tmp_path / "m.sqlite", key_allowlist=[k(1)])
    push(store, game(op("favorite", True), key=KEY))
    assert history(store) == []
    store.close()


def test_history_pruned_after_180_days(store):
    push(store, game(op("favorite", True)))
    push(store, game(op("favorite", False, base=1)), now=at(60), sent_at=ts(60))
    store.prune_history(NOW + timedelta(days=180))
    assert len(history(store)) == 2
    store.prune_history(NOW + timedelta(days=180, minutes=30))
    assert [r["new"] for r in history(store)] == [False]


# ---- brake -------------------------------------------------------------------------------------

def test_brake_blocks_51st_game_in_hour(store):
    assert try_push(store, *toggles(range(30)))[0] == 200
    assert try_push(store, *toggles(range(30, 50)), now=at(10))[0] == 200
    head = store.changes(0, 1)["head"]
    edit = op("favorite", True, at=20)
    assert try_push(store, game(edit, key=k(50)), now=at(20)) == (
        409, {"error": "brake", "games": 51})
    assert store.get(k(50)) is None and store.changes(0, 1)["head"] == head
    # A game already counted is not a new one, and another host has its own budget.
    assert try_push(store, game(op("favorite", False, at=21, base=1), key=k(0)),
                    now=at(21))[0] == 200
    assert try_push(store, game(op("favorite", True, at=22), key=k(60)), host="apollo",
                    now=at(22))[0] == 200
    # An hour later the earlier edits are out of the window, and the refused op still applies.
    status, response = try_push(store, game(edit, key=k(50)), now=at(90))
    assert status == 200 and results(response) == ["accepted"]


def store_path(store):
    return Path(store._db.execute("PRAGMA database_list").fetchone()["file"])


def test_brake_200_games_any_age(store):
    week = -7 * 24 * 60
    assert try_push(store, *toggles(range(201), at=week)) == (
        409, {"error": "brake", "games": 201})
    assert store.status()["records"] == 0
    assert try_push(store, *toggles(range(200), at=week))[0] == 200
    other = Store(store_path(store).with_name("other.sqlite"))
    assert try_push(other, *toggles(range(201), at=week), bulk=True)[0] == 200
    other.close()


def test_brake_200_budget_across_requests(store):
    old = -30 * 24 * 60
    assert try_push(store, *toggles(range(100), at=old))[0] == 200
    assert try_push(store, *toggles(range(100, 200), at=old), now=at(20))[0] == 200
    assert try_push(store, *toggles(range(200, 300), at=old), now=at(40)) == (
        409, {"error": "brake", "games": 300})
    # The budget is by receipt time: an hour after the first push it is free again.
    assert try_push(store, *toggles(range(200, 300), at=old), now=at(61))[0] == 200


def test_brake_bulk_exempt(store):
    assert try_push(store, *toggles(range(51)), bulk=True)[0] == 200
    assert store.status()["hosts"][HOST]["brake_trips"] == 0


def test_brake_metadata_never_counts(store):
    names = [game(op("name", "x"), op("genres", ["a"]), key=k(i)) for i in range(201)]
    assert try_push(store, *names, host="apollo")[0] == 200
    # Nor is a metadata push refused while the host's state budget is exhausted.
    store._brake_games_per_hour = 0
    assert try_push(store, game(op("name", "y", base=1), key=k(0)), host="apollo")[0] == 200


def test_brake_counts_only_would_accept(store):
    push(store, *toggles(range(60)), bulk=True)
    stale = [game(op("favorite", False, at=-10), key=k(i)) for i in range(60)]
    status, response = try_push(store, *stale, *toggles(range(100, 150)))
    assert status == 200 and results(response).count("older") == 60


def test_brake_fills_exempt(store):
    fills = [game(op("favorite", True, fill=True), key=k(i)) for i in range(201)]
    assert try_push(store, *fills)[0] == 200
    assert try_push(store, *toggles(range(300, 350)))[0] == 200


def test_brake_rows_recorded_though_push_refused(store):
    edits = toggles(range(51))
    edits[0]["ops"].append(op("name", "n"))
    assert try_push(store, *edits)[0] == 409
    assert try_push(store, *edits)[0] == 409
    rows = history(store, k(7))
    assert [(r["result"], r["host"], r["field"], r["op_id"]) for r in rows] == [
        ("brake", HOST, None, None)] * 2
    assert store.status()["hosts"][HOST]["brake_trips"] == 2
    assert store.status()["hosts"][HOST]["last_push"] is None
    assert store.status()["records"] == 0
    assert store._db.execute("SELECT count(*) FROM ops").fetchone()[0] == 0


def test_brake_still_refuses_when_recording_it_fails(store, monkeypatch, caplog):
    def boom(*args, **kwargs):
        if kwargs["result"] == "brake":
            raise sqlite3.OperationalError("database or disk is full")
        record(*args, **kwargs)

    record = history_module.record
    monkeypatch.setattr(history_module, "record", boom)
    assert try_push(store, *toggles(range(51))) == (409, {"error": "brake", "games": 51})
    assert "could not record a brake trip" in caplog.text
    assert not store._db.in_transaction and store.status()["records"] == 0
    monkeypatch.undo()
    assert try_push(store, *toggles(range(50)))[0] == 200


def test_brake_ignores_prior_bulk(store):
    push(store, *toggles(range(300)), host=HOST, bulk=True)
    assert try_push(store, *toggles(range(300, 350)))[0] == 200


def test_revert_never_counts_for_brake(store):
    push(store, *[game(op("favorite", False, at=-90), key=k(i)) for i in range(60)], bulk=True,
         now=at(-90), sent_at=ts(-90))
    push(store, *toggles(range(60), base=1), host=HOST, bulk=True)
    assert store.revert(HOST, at(0), at(1), now=at(2), dry_run=False) == counts(reverted=60)
    # Neither the host whose edits were undone nor `revert` itself is charged for it.
    assert try_push(store, *toggles(range(100, 150), at=3), now=at(3))[0] == 200


# ---- revert ------------------------------------------------------------------------------------

def seed(store, *ops, key=KEY):
    push(store, game(*ops, key=key), now=at(-60), sent_at=ts(-60))


def edit(store, *ops, minutes, host=HOST, key=KEY, **extra):
    return push(store, game(*ops, key=key), host=host, now=at(minutes), sent_at=ts(minutes),
                **extra)


def test_revert_restores_pre_window_values(store):
    seed(store, op("favorite", False, at=-60), op("notes", "mine", at=-60),
         op("user_score", None, at=-60), op("completion_status", "Beaten", at=-60),
         cat("Couch", True, at=-60))
    edit(store, op("favorite", True, at=1, base=1), op("notes", "junk", at=1, base=1),
         cat("Couch", False, at=1, base=1), cat("Spam", True, at=1), minutes=1)
    edit(store, op("notes", "junk 2", at=2, base=2), op("user_score", 10, at=2, base=1),
         minutes=2)
    seq = store.changes(0, 1)["head"]
    assert revert(store) == counts(reverted=4, reverted_to_default=1)  # Spam was not there
    record = store.get(KEY)
    assert {n: f["value"] for n, f in record["fields"].items()} == {
        "favorite": False, "notes": "mine", "user_score": None, "completion_status": "Beaten"}
    assert {c["name"]: c["present"] for c in record["categories"]} == {
        "Couch": True, "Spam": False}
    # It shows in the feed, as `revert` and bulk, and in history.
    assert record["seq"] == seq + 1 == store.changes(seq, 10)["head"]
    notes = record["fields"]["notes"]
    assert (notes["source_host"], notes["bulk"], notes["rev"]) == ("revert", True, 4)
    newest = [r for r in history(store) if r["host"] == "revert"]
    assert len(newest) == 5 and {r["result"] for r in newest} == {"accepted"}


def test_revert_absent_before_window_writes_default(store):
    edit(store, op("favorite", True, at=1), op("completion_status", "Beaten", at=1),
         op("notes", "junk", at=1), op("user_score", 10, at=1), cat("Spam", True, at=1),
         minutes=1)
    # The default replaces what the last change in the window left, not only the first.
    edit(store, op("notes", "more junk", at=2, base=1), minutes=2)
    assert revert(store) == counts(reverted_to_default=5)
    record = store.get(KEY)
    assert {n: f["value"] for n, f in record["fields"].items()} == {
        "favorite": False, "completion_status": None, "notes": None, "user_score": None}
    assert [(c["name"], c["present"]) for c in record["categories"]] == [("Spam", False)]
    assert record["fields"]["notes"]["rev"] == 3
    assert {f["source_host"] for f in record["fields"].values()} == {"revert"}


def test_revert_absent_before_window_keeps_a_later_change(store):
    edit(store, op("favorite", True, at=1), cat("Spam", True, at=1), minutes=1)
    edit(store, op("favorite", True, at=90, base=1), cat("Spam", True, at=90, base=1),
         minutes=90, host="apollo")
    assert revert(store) == counts(changed_later=2)
    assert value(store, "favorite") is True
    assert store.get(KEY)["categories"][0]["present"] is True


def test_revert_skips_metadata(store):
    push(store, game(op("name", "Hades", at=-60), op("favorite", False, at=-60)),
         now=at(-60), sent_at=ts(-60))
    edit(store, op("name", "Junk", at=1, base=1), op("favorite", True, at=1, base=1),
         minutes=1, host="apollo")
    assert revert(store, host="apollo") == counts(reverted=1)
    assert value(store, "name") == "Junk" and value(store, "favorite") is False


def test_revert_skips_later_other_host_change(store):
    seed(store, op("notes", "v0", at=-60))
    edit(store, op("notes", "v1", at=1, base=1), minutes=1)
    edit(store, op("notes", "other", at=90, base=2), minutes=90, host="apollo")
    assert revert(store) == counts(changed_later=1)
    assert value(store, "notes") == "other"


def test_revert_skips_later_same_host_change(store):
    seed(store, op("notes", "v0", at=-60))
    edit(store, op("notes", "v1", at=1, base=1), minutes=1)
    edit(store, op("notes", "fixed", at=90, base=2), minutes=90)
    assert revert(store) == counts(changed_later=1)
    assert value(store, "notes") == "fixed"


def test_revert_base_rev_is_last_window_rev(store):
    seed(store, op("notes", "v0", at=-60))
    edit(store, op("notes", "h1", at=1, base=1), minutes=1)
    edit(store, op("notes", "other", at=2, base=2), minutes=2, host="apollo")
    edit(store, op("notes", "h2", at=3, base=3), minutes=3)
    # Rev 4 is the host's last change in the window, though its first made rev 2.
    assert revert(store) == counts(reverted=1)
    assert value(store, "notes") == "v0" and store.get(KEY)["fields"]["notes"]["rev"] == 5


def test_revert_skips_other_host_change_after_last_window_change(store):
    seed(store, op("notes", "v0", at=-60))
    edit(store, op("notes", "h1", at=1, base=1), minutes=1)
    edit(store, op("notes", "other", at=2, base=2), minutes=2, host="apollo")
    assert revert(store) == counts(changed_later=1)


def test_revert_window_is_by_receipt_and_inclusive(store):
    seed(store, op("notes", "v0", at=-60))
    # Edited long ago, received inside the window: it is part of what the host did then.
    edit(store, op("notes", "offline", at=-30, base=1), minutes=5)
    assert revert(store, since=6, until=60) == counts()
    assert revert(store, since=0, until=4) == counts()
    assert revert(store, since=5, until=5) == counts(reverted=1)


def test_revert_dry_run_writes_nothing(store):
    seed(store, op("favorite", False, at=-60))
    edit(store, op("favorite", True, at=1, base=1), minutes=1)
    before = list(store._db.iterdump())
    assert revert(store, dry_run=True) == counts(reverted=1)
    assert list(store._db.iterdump()) == before


def test_revert_command_prints_counts_only(env, capsys):
    store = Store(env["MIRROR_DB"])
    seed(store, op("notes", "secret-old", at=-60))
    edit(store, op("notes", "secret-new", at=1, base=1), minutes=1)
    store.close()
    argv = ["revert", "--host", HOST, "--since", ts(0), "--until", ts(60)]
    assert cli.main([*argv, "--dry-run"], env) == 0
    assert cli.main(argv, env) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "dry run: reverted=1 reverted_to_default=0 changed_later=0 refused=0",
        "reverted=1 reverted_to_default=0 changed_later=0 refused=0"]
    store = Store(env["MIRROR_DB"])
    assert value(store, "notes") == "secret-old"
    store.close()


@pytest.mark.parametrize("argv", [
    ["revert", "--host", "h", "--since", "yesterday"],
    ["revert", "--since", "2026-12-20T00:00:00Z"],
    ["wipe"],
    [],
])
def test_bad_command_line_exits_non_zero(env, argv):
    with pytest.raises(SystemExit) as e:
        cli.main(argv, env)
    assert e.value.code != 0


@pytest.mark.parametrize("argv", [
    ["snapshot"], ["rotate-id"], ["revert", "--host", "h", "--since", "2026-12-20T00:00:00Z"]])
def test_command_never_creates_a_missing_database(env, argv, tmp_path, capsys):
    assert cli.main(argv, env) == 1
    assert not (tmp_path / "mirror.sqlite").exists()
    assert "no database" in capsys.readouterr().err


# ---- mirror id and the server lock ---------------------------------------------------------------

def test_mirror_id_is_128_bit_hex(store):
    assert len(store.mirror_id()) == 32 and int(store.mirror_id(), 16) >= 0


def held_lock(tmp_path):
    fd = os.open(tmp_path / "server.lock", os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def mirror_id(env):
    store = Store(env["MIRROR_DB"])
    try:
        return store.mirror_id()
    finally:
        store.close()


def test_rotate_id_refuses_while_server_lock_held(env, tmp_path, capsys):
    before = mirror_id(env)
    fd = held_lock(tmp_path)
    try:
        assert cli.main(["rotate-id"], env) != 0
    finally:
        os.close(fd)
    assert "service running" in capsys.readouterr().err
    assert mirror_id(env) == before


def test_rotate_id_offline(env):
    before = mirror_id(env)
    assert cli.main(["rotate-id"], env) == 0
    after = mirror_id(env)
    assert after != before and len(after) == 32


def filled(env, tmp_path):
    store = Store(env["MIRROR_DB"])
    push(store, game(op("favorite", True)))
    before = store.mirror_id()
    store.close()
    files = [tmp_path / "mirror.sqlite-wal", tmp_path / "mirror.sqlite-shm",
             tmp_path / "snapshots" / "mirror-x.sqlite", tmp_path / "blobs" / "aa" / SHA_A,
             tmp_path / "cache" / SHA_A / "spec"]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    return before, files


def test_wipe_refuses_while_server_lock_held(env, tmp_path, capsys):
    before, files = filled(env, tmp_path)
    for f in files[:2]:
        f.unlink()  # not a real WAL: SQLite must be able to open the database again
    fd = held_lock(tmp_path)
    try:
        assert cli.main(["wipe", "--yes"], env) != 0
    finally:
        os.close(fd)
    assert "service running" in capsys.readouterr().err
    assert all(f.exists() for f in files[2:]) and mirror_id(env) == before


def test_wipe_offline(env, tmp_path):
    before, files = filled(env, tmp_path)
    (tmp_path / "cache" / "lost+found").mkdir()
    assert cli.main(["wipe", "--yes"], env) == 0
    assert not any(f.exists() for f in files) and not (tmp_path / "mirror.sqlite").exists()
    assert (tmp_path / "cache" / "lost+found").is_dir()
    assert mirror_id(env) != before


def test_server_holds_the_lock_while_serving(env, tmp_path, monkeypatch):
    seen = []

    def run(app, **kwargs):
        seen.append(cli.main(["rotate-id"], env))
        app.state.store.close()

    monkeypatch.setattr(entry.uvicorn, "run", run)
    monkeypatch.setattr(entry.os, "environ", {**env, "MIRROR_TOKENS": TOKENS})
    entry.main([])
    assert seen == [1]
    assert cli.main(["rotate-id"], env) == 0  # released with the process


def test_server_refuses_to_start_while_lock_held(env, tmp_path, monkeypatch):
    monkeypatch.setattr(entry.os, "environ", {**env, "MIRROR_TOKENS": TOKENS})
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **k: pytest.fail("served"))
    fd = held_lock(tmp_path)
    try:
        with pytest.raises(SystemExit) as e:
            entry.main([])
    finally:
        os.close(fd)
    assert e.value.code != 0 and not (tmp_path / "mirror.sqlite").exists()


def test_main_dispatches_commands(env, monkeypatch):
    mirror_id(env)
    monkeypatch.setattr(entry.os, "environ", env)
    with pytest.raises(SystemExit) as e:
        entry.main(["rotate-id"])
    assert e.value.code == 0


def test_revert_of_a_key_no_longer_allowed_is_counted(tmp_path):
    store = Store(tmp_path / "m.sqlite")
    seed(store, op("favorite", False, at=-60))
    edit(store, op("favorite", True, at=1, base=1), minutes=1)
    store.close()
    store = Store(tmp_path / "m.sqlite", key_allowlist=[k(1)])
    assert revert(store) == counts(refused=1)
    store.close()


def test_brake_counts_category_ops(store):
    assert try_push(store, *[game(cat("A"), key=k(i)) for i in range(51)])[0] == 409


def test_revert_of_a_very_long_category_name(store):
    name = "n" * 600
    edit(store, cat(name, at=1), minutes=1)
    assert revert(store) == counts(reverted_to_default=1)
    assert [(c["name"], c["present"]) for c in store.get(KEY)["categories"]] == [(name, False)]


def test_history_caps_the_game_key(store):
    # It repeats on every op of its game, so an oversized one must not multiply the database.
    push(store, game(op("favorite", True), op("notes", "x"), key="k" * 10_000))
    assert [len(r[0]) for r in store._db.execute("SELECT key FROM history")] == [512, 512]
