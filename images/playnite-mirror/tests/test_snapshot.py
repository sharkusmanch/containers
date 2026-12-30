"""Snapshots, their verification, and the thread that takes them."""
import hashlib
import os
import sqlite3
import stat
import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from helpers import NOW, game, k, op, push

from mirror import cli, snapshot
from mirror.api import create_app
from mirror.config import Config
from mirror.records import Store

DATA = b"not really a png"
SHA = hashlib.sha256(DATA).hexdigest()


@pytest.fixture
def env(tmp_path):
    return {"MIRROR_DB": str(tmp_path / "mirror.sqlite"), "MIRROR_BLOBS": str(tmp_path / "blobs")}


@pytest.fixture
def store(env):
    s = Store(env["MIRROR_DB"])
    yield s
    s.close()


def snapshots(tmp_path):
    return sorted(p.name for p in (tmp_path / "snapshots").iterdir())


def records(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT count(*) FROM games").fetchone()[0]
    finally:
        conn.close()


def test_snapshot_consistent_and_rotated(store, tmp_path):
    db = tmp_path / "mirror.sqlite"
    assert snapshot.latest_snapshot_time(db) is None
    push(store, game(op("name", "a"), key=k(1)), game(op("name", "b"), key=k(2)))
    one = snapshot.take_snapshot(db, NOW)
    assert records(one) == 2 == store.status()["records"]
    two = snapshot.take_snapshot(db, NOW + timedelta(hours=6))
    assert snapshots(tmp_path) == [one.name, two.name]
    three = snapshot.take_snapshot(db, NOW + timedelta(hours=12))
    assert snapshots(tmp_path) == [two.name, three.name]
    assert snapshot.latest_snapshot_time(db) == NOW + timedelta(hours=12)


@pytest.mark.parametrize("name", [
    "mirror-restored.sqlite", "mirror-20261220T120000000000Z.sqlite.bak",
    "mirror-20261220T120000000000Z-copy.sqlite"])
def test_other_files_are_not_snapshots(store, tmp_path, name):
    db = tmp_path / "mirror.sqlite"
    (tmp_path / "snapshots").mkdir()
    (tmp_path / "snapshots" / name).write_bytes(b"x")
    assert snapshot.latest_snapshot_time(db) is None
    taken = [snapshot.take_snapshot(db, NOW + timedelta(hours=h)).name for h in (0, 6, 12)]
    assert snapshots(tmp_path) == sorted([name, *taken[1:]])
    assert snapshot.latest_snapshot_time(db) == NOW + timedelta(hours=12)


def test_snapshot_file_mode_0644(store, tmp_path):
    old = os.umask(0o077)
    try:
        path = snapshot.take_snapshot(tmp_path / "mirror.sqlite")
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o755


def test_failed_snapshot_leaves_no_file(store, tmp_path, monkeypatch):
    def boom(*args):
        raise OSError("disk full")

    monkeypatch.setattr(snapshot.os, "replace", boom)
    with pytest.raises(OSError):
        snapshot.take_snapshot(tmp_path / "mirror.sqlite")
    assert snapshots(tmp_path) == []


def test_stale_partial_snapshot_is_removed(store, tmp_path):
    folder = tmp_path / "snapshots"
    folder.mkdir()
    old, new = folder / "mirror-a.sqlite.tmp", folder / "mirror-b.sqlite.tmp"
    for f in (old, new):
        f.write_bytes(b"x")
    os.utime(old, (0, 0))
    snapshot.take_snapshot(tmp_path / "mirror.sqlite")
    assert not old.exists() and new.exists()  # a recent one may be another process writing


def with_cover(store, tmp_path):
    blob = tmp_path / "blobs" / SHA[:2] / SHA
    blob.parent.mkdir(parents=True)
    blob.write_bytes(DATA)
    store.add_blob_row(SHA, len(DATA), "image/png")
    push(store, game(op("cover", {"sha256": SHA}), op("icon", None), op("name", "a")))
    return blob


def test_verify_snapshot_detects_missing_blob(store, env, tmp_path, capsys):
    blob = with_cover(store, tmp_path)
    path = str(snapshot.take_snapshot(tmp_path / "mirror.sqlite"))
    assert cli.main(["verify-snapshot", path], env) == 0
    assert capsys.readouterr().out == "referenced=1 missing=0 corrupt=0\n"
    blob.write_bytes(b"other")
    assert cli.main(["verify-snapshot", path], env) == 1
    assert capsys.readouterr().out == "referenced=1 missing=0 corrupt=1\n"
    blob.unlink()
    assert cli.main(["verify-snapshot", path], env) == 1
    assert capsys.readouterr().out == "referenced=1 missing=1 corrupt=0\n"


def test_verify_snapshot_works_from_a_read_only_directory(store, env, tmp_path):
    with_cover(store, tmp_path)
    path = snapshot.take_snapshot(tmp_path / "mirror.sqlite")
    before = snapshots(tmp_path)
    path.parent.chmod(0o555)
    try:
        assert cli.main(["verify-snapshot", str(path)], env) == 0
    finally:
        path.parent.chmod(0o755)
    assert snapshots(tmp_path) == before


@pytest.mark.parametrize("content", [None, b"not a database" * 100, b""])
def test_verify_snapshot_rejects_a_broken_file(env, tmp_path, capsys, content):
    path = tmp_path / "bad.sqlite"
    if content is not None:
        path.write_bytes(content)
    assert cli.main(["verify-snapshot", str(path)], env) == 1
    assert "cannot read" in capsys.readouterr().err
    assert path.exists() == (content is not None)


def test_snapshot_command(store, env, tmp_path, capsys):
    assert cli.main(["snapshot"], env) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "snapshots" / snapshots(tmp_path)[0])


def maintenance_threads():
    return [t for t in threading.enumerate() if t.name == "maintenance"]


def wait_for(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def test_app_snapshots_and_prunes_at_start_up_and_stops_cleanly(tmp_path):
    # The cache too: the app's rendition warm-up cleans it at start-up.
    config = Config.from_env({"MIRROR_DB": str(tmp_path / "mirror.sqlite"),
                              "MIRROR_CACHE": str(tmp_path / "cache"),
                              "MIRROR_TOKENS": "apollo:publish+state+read=aaa"})
    store = Store(config.db_path)
    push(store, game(op("name", "a")))
    store._db.execute("UPDATE history SET received_at = '2000-01-01T00:00:00.000Z'")
    with TestClient(create_app(config, store)):
        wait_for(lambda: snapshot.latest_snapshot_time(config.db_path) is not None)
        wait_for(lambda: store.history("cb91dfc9-b977-43bf-8e70-55f46e410fab:1145360", 1) == [])
        assert len(maintenance_threads()) == 1
    assert maintenance_threads() == []
    store.close()


def test_maintenance_repeats_and_survives_failures(store, tmp_path, monkeypatch):
    taken, pruned = [], []

    def take(path):
        taken.append(path)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(snapshot, "take_snapshot", take)
    monkeypatch.setattr(store, "prune_history", lambda now: pruned.append(now))
    thread = snapshot.Maintenance(store, tmp_path / "mirror.sqlite", interval=0.01,
                                  prune_interval=3600)
    thread.start()
    wait_for(lambda: len(taken) >= 3)
    thread.stop()
    assert len(pruned) == 1 and not thread.is_alive()
