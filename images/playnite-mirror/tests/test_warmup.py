"""The rendition warm-up: the thread that memoises every rendition a host profile will ask for."""
import hashlib
import io
import json
import logging
import os
import pathlib
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient
from helpers import game, k, op, push, ts
from PIL import Image

from mirror import blobs as blobs_mod
from mirror import records as records_mod
from mirror import warmup as warmup_mod
from mirror.api import create_app
from mirror.blobs import BlobStore
from mirror.config import Config
from mirror.records import Store

BACKGROUND = {"fit": "1920x1080", "mode": "contain"}
PROFILES = {"apollo": {}, "ally-x20": {"background": BACKGROUND}}
TOKENS = "apollo:publish+state+read=aaa,ally-x20:state+read=bbb"
APOLLO = {"Authorization": "Bearer aaa"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "m.sqlite")
    yield s
    s.close()


@pytest.fixture
def blobs(tmp_path):
    return BlobStore(tmp_path / "blobs", tmp_path / "cache")


@pytest.fixture
def renders(monkeypatch):
    """The masters `_render` is called with, from here on."""
    calls = []
    real = blobs_mod._render

    def counting(data, *args):
        calls.append(data)
        return real(data, *args)

    monkeypatch.setattr(blobs_mod, "_render", counting)
    return calls


def image(size, n=0, fmt="JPEG"):
    buf = io.BytesIO()
    # Colours far apart, so that no two masters encode to the same bytes.
    Image.new("RGB", size, (25 * n % 256, 90 * n % 256, 200)).save(buf, fmt)
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def spec_hash(spec):
    canonical = json.dumps([blobs_mod.RENDER_VERSION, spec], sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def memo_path(tmp_path, digest, spec=BACKGROUND):
    return tmp_path / "cache" / digest / f"{spec_hash(spec)}.json"


def add(store, blobs, data, n, slot="background") -> str:
    """Store a master and a record (game key n) that holds it in `slot`."""
    digest = sha(data)
    info = blobs.put(digest, data)
    store.add_blob_row(digest, info.size, info.content_type)
    push(store, game(op(slot, {"sha256": digest}), key=k(n)))
    return digest


def wait_for(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def warmup_threads():
    return [t for t in threading.enumerate() if t.name == "rendition-warmup"]


def test_needed_pairs_one_query_per_slot(store, blobs, monkeypatch):
    backgrounds = [add(store, blobs, image((3840, 2160), n), n) for n in range(3)]
    cover = add(store, blobs, image((600, 900), 9), 9, slot="cover")
    push(store, game(op("background", {"sha256": backgrounds[0]}), key=k(50)))  # again
    push(store, game(op("background", None), key=k(51)))  # cleared
    cover_spec = {"fit": "300x450", "mode": "cover"}
    profiles = {"apollo": {}, "ally-x20": {"background": BACKGROUND},
                "deck": {"background": dict(BACKGROUND), "cover": cover_spec},
                "odd": {"icon": {"fit": "huge", "mode": "contain"}, "background": None},
                "junk": 5}
    queries = []
    real = store.image_shas
    monkeypatch.setattr(store, "image_shas", lambda slot: queries.append(slot) or real(slot))
    pairs = warmup_mod.needed_pairs(store, profiles)
    assert sorted(queries) == ["background", "cover"]
    assert sorted((digest, spec_hash(spec)) for digest, spec in pairs) == sorted(
        [(d, spec_hash(BACKGROUND)) for d in backgrounds] + [(cover, spec_hash(cover_spec))])


def test_pass_renders_every_needed_pair_once_then_skips_memoised(store, blobs, tmp_path,
                                                                 renders, caplog):
    digests = [add(store, blobs, image((3840, 2160), n), n) for n in range(3)]
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    caplog.set_level(logging.INFO, logger="mirror.warmup")
    assert warmup.run_pass() == {"needed": 3, "memoised": 0, "rendered": 3, "fits": 0,
                                 "not_renderable": 0, "failed": 0, "transient": 0,
                                 "missing": 0}
    assert len(renders) == 3
    for digest in digests:
        assert json.loads(memo_path(tmp_path, digest).read_bytes())["kind"] == "rendition"
    assert warmup.run_pass()["memoised"] == 3 and len(renders) == 3
    # The memo is the request path's: a HEAD answers from it without rendering.
    served = blobs.head(digests[0], "image/jpeg", 1, PROFILES["ally-x20"], "background")
    assert served.outcome == "rendition" and len(renders) == 3
    assert "rendition warm-up: 3 needed, 3 already memoised, 0 rendered" in caplog.text
    assert warmup.last_pass["pending"] == 0


def test_pass_counts_each_outcome_and_retries_transient_errors_next_pass(
        store, blobs, tmp_path, monkeypatch, caplog):
    rendered = add(store, blobs, image((3840, 2160), 1), 1)
    fits = add(store, blobs, image((800, 600), 2), 2)
    gif = add(store, blobs, image((3840, 2160), 3, "GIF"), 3)
    broken_data = image((3840, 2160), 4, "PNG")
    broken = add(store, blobs, broken_data, 4)
    unreadable = add(store, blobs, image((3840, 2160), 5), 5)
    real_render, real_read = blobs_mod._render, pathlib.Path.read_bytes
    blocked = {blobs.path(unreadable)}

    def picky(data, *args):
        if data == broken_data:
            raise ValueError("cannot resize this")
        return real_render(data, *args)

    def read_bytes(self):
        if self in blocked:
            raise OSError(5, "Input/output error")
        return real_read(self)

    monkeypatch.setattr(blobs_mod, "_render", picky)
    monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    caplog.set_level(logging.INFO, logger="mirror.warmup")
    assert warmup.run_pass() == {"needed": 5, "memoised": 0, "rendered": 1, "fits": 1,
                                 "not_renderable": 1, "failed": 1, "transient": 1,
                                 "missing": 0}
    assert warmup.last_pass["pending"] == 1 and warmup.last_pass["failed"] == 1
    assert not memo_path(tmp_path, unreadable).exists()
    reasons = {d: json.loads(memo_path(tmp_path, d).read_bytes()).get("reason")
               for d in (rendered, fits, gif, broken)}
    assert reasons == {rendered: None, fits: "fits", gif: "not_renderable", broken: "failed"}
    assert "2 master (1 fit, 1 not renderable), 1 failed, 1 transient errors" in caplog.text
    blocked.clear()
    assert warmup.run_pass() == {"needed": 5, "memoised": 4, "rendered": 1, "fits": 0,
                                 "not_renderable": 0, "failed": 0, "transient": 0,
                                 "missing": 0}
    assert warmup.last_pass["pending"] == 0


def test_pair_whose_master_file_is_gone_is_missing_not_pending(store, blobs, tmp_path, caplog):
    kept = add(store, blobs, image((3840, 2160), 1), 1)
    gone = add(store, blobs, image((3840, 2160), 2), 2)
    blobs.path(gone).unlink()  # the row and the record stay: say, a NAS share restored too old
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    caplog.set_level(logging.INFO, logger="mirror.warmup")
    counts = warmup.run_pass()
    assert (counts["rendered"], counts["transient"], counts["missing"]) == (1, 0, 1)
    assert warmup.last_pass["pending"] == 0 and warmup.last_pass["missing"] == 1
    assert "0 transient errors, 1 missing masters" in caplog.text and gone in caplog.text
    assert memo_path(tmp_path, kept).exists() and not memo_path(tmp_path, gone).exists()


def test_rendition_that_cannot_be_cached_is_a_transient_error(store, blobs, tmp_path,
                                                              monkeypatch):
    digest = add(store, blobs, image((3840, 2160)), 1)

    def full(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(blobs_mod, "_write_atomic", full)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    assert warmup.run_pass()["transient"] == 1
    assert warmup.last_pass["pending"] == 1
    assert not memo_path(tmp_path, digest).exists()


def test_master_answer_whose_memo_cannot_be_written_is_a_transient_error(
        store, blobs, tmp_path, monkeypatch, caplog):
    digest = add(store, blobs, image((800, 600)), 1)

    def full(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(blobs_mod, "_write_atomic", full)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    assert warmup.run_pass()["transient"] == 1
    assert "master_fits, but its memo could not be written" in caplog.text
    assert not memo_path(tmp_path, digest).exists()


def test_start_up_pass_then_periodic_passes(store, blobs, tmp_path):
    digest = add(store, blobs, image((3840, 2160)), 1)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=0.05, spacing=0)
    warmup.start()
    try:
        wait_for(lambda: warmup.passes >= 3)
    finally:
        warmup.stop()
    assert memo_path(tmp_path, digest).exists() and not warmup.is_alive()


def test_a_failing_pass_is_logged_and_the_thread_carries_on(store, blobs, monkeypatch, caplog):
    def locked(slot):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "image_shas", locked)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=0.05, spacing=0)
    warmup.start()
    try:
        wait_for(lambda: warmup.passes >= 2)
    finally:
        warmup.stop()
    assert "warm-up pass failed" in caplog.text


def test_nudges_are_debounced_into_one_pass(store, blobs):
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=3600, debounce=0.3,
                               spacing=0)
    warmup.start()
    try:
        wait_for(lambda: warmup.passes == 1)
        for _ in range(5):
            warmup.nudge()
        time.sleep(0.15)
        assert warmup.passes == 1  # still waiting out the debounce
        wait_for(lambda: warmup.passes == 2)
        time.sleep(0.5)
        assert warmup.passes == 2
    finally:
        warmup.stop()


def test_stop_returns_within_a_second_while_a_pass_runs(store, blobs, monkeypatch):
    for n in range(10):
        add(store, blobs, image((64, 64), n), n)
    started = threading.Event()

    def slow(*args):
        started.set()
        time.sleep(0.3)
        return blobs_mod.FITS

    monkeypatch.setattr(blobs_mod, "_render", slow)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=3600)
    warmup.start()
    assert started.wait(5)
    begun = time.monotonic()
    warmup.stop()
    assert time.monotonic() - begun < 1.0
    assert not warmup.is_alive()


def test_push_with_an_image_op_nudges_the_app_warmup(tmp_path, monkeypatch):
    monkeypatch.setattr(warmup_mod, "DEBOUNCE", 0.05)
    monkeypatch.setattr(warmup_mod, "SPACING", 0)
    config = Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_PROFILES": json.dumps(PROFILES),
                              "MIRROR_DB": str(tmp_path / "m.sqlite"),
                              "MIRROR_BLOBS": str(tmp_path / "blobs"),
                              "MIRROR_CACHE": str(tmp_path / "cache")})
    store = Store(config.db_path)
    app = create_app(config, store)

    def send(*ops, n):
        body = {"mirror_id": store.mirror_id(), "cursor": 0, "bulk": False, "sent_at": ts(0),
                "games": [game(*ops, key=k(n))]}
        r = client.post("/v1/hosts/apollo/push", json=body, headers=APOLLO)
        assert r.status_code == 200, r.text
        return r.json()

    with TestClient(app) as client:
        assert len(warmup_threads()) == 1
        wait_for(lambda: app.state.warmup.passes == 1)  # the start-up pass
        send(op("name", "No images"), n=1)
        time.sleep(0.3)
        assert app.state.warmup.passes == 1
        data = image((3840, 2160))
        assert client.put(f"/v1/blobs/{sha(data)}", content=data,
                          headers=APOLLO).status_code == 200
        result = send(op("background", {"sha256": sha(data)}), n=2)
        assert result["results"][0]["ops"][0]["result"] == "accepted"
        wait_for(lambda: app.state.warmup.passes == 2)
        assert memo_path(tmp_path, sha(data)).exists()
    assert warmup_threads() == []
    store.close()


# ---- S5: cache cleanup ---------------------------------------------------------------------------

def write(path, data=b"x", age=0.0):
    """A file with these bytes, last modified `age` seconds ago."""
    path.write_bytes(data)
    then = time.time() - age
    os.utime(path, (then, then))
    return path


@pytest.mark.parametrize("blob_place", ["beside", "inside", "same"])
def test_cleanup_removes_old_entries_and_partials_only(tmp_path, monkeypatch, blob_place):
    cache = tmp_path / "cache"
    blob_dir = {"beside": tmp_path / "blobs", "inside": cache / "blobs", "same": cache}[blob_place]
    blobs = BlobStore(blob_dir, cache)
    data = image((3840, 2160))
    digest = sha(data)
    blobs.put(digest, data)
    old_spec = {"fit": "1280x800", "mode": "contain"}
    for spec in (BACKGROUND, old_spec):
        assert blobs.ensure(digest, spec) == "rendition"
    monkeypatch.setattr(blobs_mod, "RENDER_VERSION", blobs_mod.RENDER_VERSION - 1)
    assert blobs.ensure(digest, BACKGROUND) == "rendition"  # an older renderer's entry
    monkeypatch.undo()
    folder = cache / digest
    write(folder / ".tmp-crashed", b"half", age=2 * 3600)
    write(folder / ".tmp-writing", b"in flight")
    write(folder / "notes.txt", b"not ours")
    # Partial writes are only ever made inside a sha directory; nothing else is the cache's.
    write(cache / ".tmp-top", age=2 * 3600)
    only_old = cache / ("e" * 64)
    only_old.mkdir()
    write(only_old / spec_hash(old_spec))
    write(only_old / f"{spec_hash(old_spec)}.json", b"{}")
    empty = cache / ("f" * 64)
    empty.mkdir()
    lost = cache / "lost+found"
    lost.mkdir()
    write(lost / ("a" * 64), b"kept")
    # Files in the blob directory that look like cache files are never touched.
    blob_partial = write(blobs.path(digest).parent / ".tmp-upload", b"upload", age=2 * 3600)
    blob_files = sorted(p for p in blob_dir.rglob("*") if p.is_file()
                        and (blob_place != "same" or len(p.parent.name) == 2))
    keep = blobs_mod.configured_spec_hashes(PROFILES)
    assert keep == {spec_hash(BACKGROUND)}
    counts = blobs.clean_cache(keep)
    # Stale: the removed spec's rendition and memo, the old renderer's two, and only_old's two.
    assert counts == {"stale": 6, "partial": 1, "dirs": 2}
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [spec_hash(BACKGROUND), f"{spec_hash(BACKGROUND)}.json", ".tmp-writing", "notes.txt"])
    assert not only_old.exists() and not empty.exists()
    assert (lost / ("a" * 64)).exists() and (cache / ".tmp-top").exists()
    assert blobs.path(digest).read_bytes() == data and blob_partial.exists()
    assert all(p.exists() for p in blob_files)
    # The current entry still answers.
    assert blobs.head(digest, "image/jpeg", len(data), PROFILES["ally-x20"],
                      "background").outcome == "rendition"


def test_cleanup_of_a_missing_cache_does_nothing(tmp_path):
    blobs = BlobStore(tmp_path / "blobs", tmp_path / "nowhere")
    assert blobs.clean_cache(set()) == {"stale": 0, "partial": 0, "dirs": 0}
    assert not (tmp_path / "nowhere").exists()


def test_write_survives_its_directory_being_cleaned_away(tmp_path, monkeypatch):
    """The cleanup removes an empty sha directory a request may have just made."""
    path = tmp_path / "cache" / ("a" * 64) / "entry"
    real_mkstemp = blobs_mod.tempfile.mkstemp
    calls = []

    def racing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            path.parent.rmdir()
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(blobs_mod.tempfile, "mkstemp", racing)
    blobs_mod._write_atomic(path, b"data")
    assert path.read_bytes() == b"data" and len(calls) == 2


def test_warmup_cleans_at_start_up_and_after_a_pass_when_due(store, blobs, tmp_path, caplog):
    digest = add(store, blobs, image((3840, 2160)), 1)
    stale = tmp_path / "cache" / digest / ("d" * 64)
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")
    events = []
    real_clean, real_ensure = blobs.clean_cache, blobs.ensure

    def clean(keep):
        events.append("clean")
        return real_clean(keep)

    def ensure(*args):
        events.append("ensure")
        return real_ensure(*args)

    blobs.clean_cache, blobs.ensure = clean, ensure
    caplog.set_level(logging.INFO, logger="mirror.warmup")
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=0.05, spacing=0,
                               clean_interval=0)
    warmup.start()
    try:
        wait_for(lambda: warmup.passes >= 2)
    finally:
        warmup.stop()
    assert events[:5] == ["clean", "ensure", "clean", "ensure", "clean"]
    assert not stale.exists()
    assert "rendition cache cleanup: 1 stale files, 0 partial writes" in caplog.text
    assert "0 cache files deleted" in caplog.text
    assert warmup.deleted == {"stale": 1, "partial": 0}


# ---- Fix round 1, F5: the field index, pass spacing and an hourly cleanup ------------------------

def test_image_shas_query_uses_the_field_index(store):
    plan = store._db.execute("EXPLAIN QUERY PLAN " + records_mod.IMAGE_SHAS_SQL,
                             ("background",)).fetchall()
    assert any("USING INDEX fields_by_field" in row["detail"] for row in plan), [
        row["detail"] for row in plan]


def test_an_existing_database_gets_the_field_index(tmp_path):
    path = tmp_path / "old.sqlite"
    Store(path).close()
    conn = sqlite3.connect(path)
    conn.execute("DROP INDEX fields_by_field")
    conn.commit()
    conn.close()
    Store(path).close()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index'"
                            " AND name = 'fields_by_field'").fetchone()
    finally:
        conn.close()


def timed_passes(warmup):
    """(start, end) of every pass from here on."""
    spans = []
    real = warmup.run_pass

    def run_pass():
        began = time.monotonic()
        try:
            return real()
        finally:
            spans.append((began, time.monotonic()))

    warmup.run_pass = run_pass
    return spans


def test_a_nudge_waits_until_the_passes_are_far_enough_apart(store, blobs):
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=3600, debounce=0.01,
                               spacing=0.5)
    spans = timed_passes(warmup)
    warmup.start()
    try:
        wait_for(lambda: len(spans) == 1)
        warmup.nudge()
        time.sleep(0.3)
        assert len(spans) == 1  # nudged, but within the spacing
        wait_for(lambda: len(spans) == 2)
    finally:
        warmup.stop()
    assert spans[1][0] - spans[0][1] >= 0.5


def test_periodic_passes_keep_the_spacing_too(store, blobs):
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=0.01, spacing=0.2)
    spans = timed_passes(warmup)
    warmup.start()
    try:
        wait_for(lambda: len(spans) >= 3)
    finally:
        warmup.stop()
    assert all(later[0] - earlier[1] >= 0.2 for earlier, later in zip(spans, spans[1:]))


def test_cleanup_runs_at_start_up_then_at_most_once_an_interval(store, blobs):
    cleans = []
    real = blobs.clean_cache
    blobs.clean_cache = lambda keep: cleans.append(time.monotonic()) or real(keep)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=0.01, spacing=0,
                               clean_interval=3600)
    warmup.start()
    try:
        wait_for(lambda: warmup.passes >= 5)
    finally:
        warmup.stop()
    assert len(cleans) == 1  # the start-up one
    cleans.clear()
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=0.01, spacing=0,
                               clean_interval=0.25)
    warmup.start()
    try:
        wait_for(lambda: len(cleans) >= 3)
    finally:
        warmup.stop()
    assert all(b - a >= 0.25 for a, b in zip(cleans, cleans[1:]))


# ---- Fix round 1, F6: at most half the CPU -------------------------------------------------------

def fake_render(monkeypatch, seconds, result):
    """`_render` that takes `seconds` and returns `result`; the times it was called."""
    calls = []

    def render(*args):
        calls.append(time.monotonic())
        time.sleep(seconds)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(blobs_mod, "_render", render)
    return calls


def test_after_each_render_the_warmup_rests_as_long(store, blobs, monkeypatch):
    for n in range(4):
        add(store, blobs, image((64, 64), n), n)
    calls = fake_render(monkeypatch, 0.1, b"a rendition")
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    began = time.monotonic()
    assert warmup.run_pass()["rendered"] == 4
    assert time.monotonic() - began >= 0.75
    assert all(b - a >= 0.2 for a, b in zip(calls, calls[1:]))
    began = time.monotonic()
    assert warmup.run_pass()["memoised"] == 4  # answered from memos: no rest
    assert time.monotonic() - began < 0.2


def test_fits_checks_and_missing_masters_do_not_rest(store, blobs, monkeypatch):
    for n in range(4):
        add(store, blobs, image((64, 64), n), n)
    blobs.path(add(store, blobs, image((64, 64), 9), 9)).unlink()
    fake_render(monkeypatch, 0.1, blobs_mod.FITS)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    began = time.monotonic()
    counts = warmup.run_pass()
    assert (counts["fits"], counts["missing"]) == (4, 1)
    assert time.monotonic() - began < 0.7


def record_rests(warmup):
    """The timeouts the warm-up waited on its stop event for, in order: its rests."""
    rests, wait = [], warmup._stopping.wait

    def recording(timeout=None):
        rests.append(timeout)
        return wait(timeout)

    warmup._stopping.wait = recording
    return rests


@pytest.mark.parametrize("result", [b"a rendition", RuntimeError("Pillow could not"),
                                    MemoryError()],
                         ids=["rendition", "render failed", "out of memory"])
def test_a_render_whose_answer_could_not_be_memoised_still_rests(store, blobs, monkeypatch,
                                                                 result):
    # Review I1: a full cache volume must not make the warm-up decode flat out.
    for n in range(3):
        add(store, blobs, image((64, 64), n), n)
    fake_render(monkeypatch, 0.05, result)

    def full(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(blobs_mod, "_write_atomic", full)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    rests = record_rests(warmup)
    assert warmup.run_pass()["transient"] == 3
    assert len(rests) == 3 and all(rest >= 0.05 for rest in rests)


def test_a_master_that_cannot_be_read_does_not_rest(store, blobs, monkeypatch):
    for n in range(3):
        add(store, blobs, image((64, 64), n), n)
    calls = fake_render(monkeypatch, 0.05, b"a rendition")

    def unreadable(self, sha, rendition=True):
        raise blobs_mod.Unavailable("could not read the master: OSError: stale handle")

    monkeypatch.setattr(blobs_mod.BlobStore, "_read_master", unreadable)
    warmup = warmup_mod.Warmup(store, blobs, PROFILES)
    rests = record_rests(warmup)
    assert warmup.run_pass()["transient"] == 3
    assert rests == [] and calls == []


def test_stop_interrupts_the_rest(store, blobs, monkeypatch):
    for n in range(3):
        add(store, blobs, image((64, 64), n), n)
    calls = fake_render(monkeypatch, 0.6, b"a rendition")
    warmup = warmup_mod.Warmup(store, blobs, PROFILES, interval=3600)
    warmup.start()
    wait_for(lambda: calls)
    time.sleep(0.8)  # the render is done; the warm-up rests
    begun = time.monotonic()
    warmup.stop()
    assert time.monotonic() - begun < 0.3 and len(calls) == 1



# ---- Fix round 1, F8: which pushes nudge --------------------------------------------------------

class Recorder:
    def __init__(self):
        self.nudges = 0

    def nudge(self):
        self.nudges += 1


@pytest.fixture
def nudged(tmp_path):
    """An app (no lifespan) whose warm-up only records nudges, with a brake of one game."""
    config = Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_PROFILES": json.dumps(PROFILES),
                              "MIRROR_DB": str(tmp_path / "m.sqlite"),
                              "MIRROR_BLOBS": str(tmp_path / "blobs"),
                              "MIRROR_CACHE": str(tmp_path / "cache")})
    store = Store(config.db_path, brake_games_per_hour=1, brake_games_per_push=1)
    app = create_app(config, store)
    app.state.warmup = Recorder()
    client = TestClient(app)

    def send(*games):
        body = {"mirror_id": store.mirror_id(), "cursor": 0, "bulk": False, "sent_at": ts(0),
                "games": list(games)}
        return client.post("/v1/hosts/apollo/push", json=body, headers=APOLLO)

    yield client, send, app.state.warmup
    store.close()


def test_refused_image_op_does_not_nudge(nudged):
    client, send, recorder = nudged
    r = send(game(op("background", {"sha256": "a" * 64}), key=k(1)))
    assert r.status_code == 200 and r.json()["results"][0]["ops"][0]["result"] == "missing_blob"
    assert recorder.nudges == 0
    data = image((64, 64))
    assert client.put(f"/v1/blobs/{sha(data)}", content=data, headers=APOLLO).status_code == 200
    assert send(game(op("background", {"sha256": sha(data)}), key=k(1))).status_code == 200
    assert recorder.nudges == 1


def test_braked_push_does_not_nudge(nudged):
    client, send, recorder = nudged
    data = image((64, 64))
    assert client.put(f"/v1/blobs/{sha(data)}", content=data, headers=APOLLO).status_code == 200
    r = send(game(op("favorite", True), op("background", {"sha256": sha(data)}), key=k(1)),
             game(op("favorite", True), key=k(2)))
    assert r.status_code == 409 and r.json()["error"] == "brake"
    assert recorder.nudges == 0
