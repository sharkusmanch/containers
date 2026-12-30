"""Rendition memos: what a request for a slot with a spec serves, and how little it reads to
know it."""
import hashlib
import io
import json
import pathlib
import stat
import threading
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from mirror import blobs as blobs_mod
from mirror.api import create_app
from mirror.config import Config
from mirror.records import Store

TOKENS = "apollo:publish+state+read=aaa,ally-x20:state+read=bbb"
BACKGROUND = {"fit": "1920x1080", "mode": "contain"}
PROFILES = {"apollo": {}, "ally-x20": {"background": BACKGROUND}}
APOLLO = {"Authorization": "Bearer aaa"}
ALLY = {"Authorization": "Bearer bbb"}


@pytest.fixture
def config(tmp_path):
    return Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_PROFILES": json.dumps(PROFILES),
                            "MIRROR_DB": str(tmp_path / "m.sqlite"),
                            "MIRROR_BLOBS": str(tmp_path / "blobs"),
                            "MIRROR_CACHE": str(tmp_path / "cache")})


@pytest.fixture
def client(config):
    store = Store(config.db_path)
    yield TestClient(create_app(config, store))
    store.close()


@pytest.fixture
def forbidden(monkeypatch):
    """Paths whose bytes may not be read: add a path and any read of it raises."""
    paths: set[pathlib.Path] = set()
    real_read, real_open = pathlib.Path.read_bytes, pathlib.Path.open

    def read_bytes(self):
        if self in paths:
            raise PermissionError(f"test forbids reading {self}")
        return real_read(self)

    def open_(self, *args, **kwargs):
        if self in paths:
            raise PermissionError(f"test forbids opening {self}")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes)
    monkeypatch.setattr(pathlib.Path, "open", open_)
    return paths


@pytest.fixture
def decodes(monkeypatch):
    """Every call of `_open` and `_render` from here on."""
    calls = []
    real_open, real_render = blobs_mod._open, blobs_mod._render

    def counting_open(*args):
        calls.append("open")
        return real_open(*args)

    def counting_render(*args):
        calls.append("render")
        return real_render(*args)

    monkeypatch.setattr(blobs_mod, "_open", counting_open)
    monkeypatch.setattr(blobs_mod, "_render", counting_render)
    return calls


def image(size, fmt="JPEG", mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, size, "red").save(buf, fmt)
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def upload(client, data) -> str:
    assert client.put(f"/v1/blobs/{sha(data)}", content=data, headers=APOLLO).status_code == 200
    return sha(data)


def spec_hash(spec) -> str:
    """The cache key as the service has always computed it: existing renditions keep their path."""
    canonical = json.dumps([blobs_mod.RENDER_VERSION, spec], sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def rendition_path(tmp_path, digest, spec=BACKGROUND):
    return tmp_path / "cache" / digest / spec_hash(spec)


def memo_path(tmp_path, digest, spec=BACKGROUND):
    return tmp_path / "cache" / digest / f"{spec_hash(spec)}.json"


def memo(tmp_path, digest, spec=BACKGROUND):
    return json.loads(memo_path(tmp_path, digest, spec).read_bytes())


def master_path(tmp_path, digest):
    return tmp_path / "blobs" / digest[:2] / digest


def url(digest, slot="background"):
    return f"/v1/blobs/{digest}?slot={slot}"


# ---- S1: the memo ------------------------------------------------------------------------------

def test_rendition_memo_written_with_the_rendition(client, tmp_path):
    digest = upload(client, image((3840, 2160)))
    r = client.get(url(digest), headers=ALLY)
    assert r.status_code == 200
    assert rendition_path(tmp_path, digest).read_bytes() == r.content
    assert memo(tmp_path, digest) == {"kind": "rendition", "etag": sha(r.content),
                                      "size": len(r.content)}
    for path in (rendition_path(tmp_path, digest), memo_path(tmp_path, digest)):
        assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_no_memo_when_the_rendition_could_not_be_written(client, tmp_path, monkeypatch):
    """The rendition is written first: a memo never names a rendition that is not complete."""
    digest = upload(client, image((3840, 2160)))
    real = blobs_mod._write_atomic

    def write(path, data):
        if path == rendition_path(tmp_path, digest):
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(blobs_mod, "_write_atomic", write)
    r = client.get(url(digest), headers=ALLY)
    assert r.status_code == 200 and r.headers["etag"] == f'"{sha(r.content)}"'
    assert not memo_path(tmp_path, digest).exists()
    assert not rendition_path(tmp_path, digest).exists()


def test_fitting_master_gets_a_fits_memo_and_is_not_decoded_again(client, tmp_path, decodes,
                                                                   forbidden):
    data = image((800, 600))
    digest = upload(client, data)
    decodes.clear()
    first = client.get(url(digest), headers=ALLY)
    assert first.content == data and first.headers["etag"] == f'"{digest}"'
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "fits"}
    assert "render" in decodes
    decodes.clear()
    second = client.get(url(digest), headers=ALLY)
    assert second.content == data and second.headers["etag"] == f'"{digest}"'
    assert decodes == []
    forbidden.add(master_path(tmp_path, digest))
    head = client.head(url(digest), headers=ALLY)
    assert head.status_code == 200 and decodes == []
    assert head.headers["etag"] == f'"{digest}"'
    assert int(head.headers["content-length"]) == len(data)
    assert head.headers["content-type"] == "image/jpeg"


def test_unrenderable_master_gets_a_not_renderable_memo(client, tmp_path):
    data = image((3840, 2160), "GIF")
    digest = upload(client, data)
    assert client.get(url(digest), headers=ALLY).content == data
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "not_renderable"}
    assert not rendition_path(tmp_path, digest).exists()


def test_unparseable_memo_counts_as_none_and_is_overwritten(client, tmp_path, decodes):
    digest = upload(client, image((3840, 2160)))
    first = client.get(url(digest), headers=ALLY)
    for broken in (b"{not json", b"[]", b'{"kind": "rendition", "etag": "x", "size": 1}',
                   b'{"kind": "master", "reason": "tired"}'):
        memo_path(tmp_path, digest).write_bytes(broken)
        decodes.clear()
        again = client.get(url(digest), headers=ALLY)
        assert again.content == first.content and "render" in decodes
        assert memo(tmp_path, digest)["kind"] == "rendition"


@pytest.mark.parametrize("damage", ["missing", "resized"])
def test_rendition_memo_without_its_file_counts_as_none(client, tmp_path, decodes, damage):
    digest = upload(client, image((3840, 2160)))
    first = client.get(url(digest), headers=ALLY)
    path = rendition_path(tmp_path, digest)
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(first.content[:100])
    decodes.clear()
    head = client.head(url(digest), headers=ALLY)
    assert "render" in decodes
    assert int(head.headers["content-length"]) == len(first.content)
    assert head.headers["etag"] == first.headers["etag"]
    assert path.read_bytes() == first.content


# ---- S2: no master read when the memo answers --------------------------------------------------

def test_cached_rendition_served_without_reading_the_master(client, tmp_path, forbidden):
    digest = upload(client, image((3840, 2160)))
    first = client.get(url(digest), headers=ALLY)
    master = master_path(tmp_path, digest)
    master.chmod(0o000)  # no effect when the tests run as root; `forbidden` covers that
    forbidden.add(master)
    try:
        got = client.get(url(digest), headers=ALLY)
        head = client.head(url(digest), headers=ALLY)
    finally:
        master.chmod(0o644)
    assert got.status_code == 200 and got.content == first.content
    assert got.headers["etag"] == first.headers["etag"] == f'"{sha(first.content)}"'
    assert head.status_code == 200 and head.content == b""
    assert head.headers["etag"] == first.headers["etag"]
    assert int(head.headers["content-length"]) == len(first.content)


def test_head_with_a_memo_reads_no_file(client, tmp_path, decodes, forbidden):
    digest = upload(client, image((3840, 2160)))
    first = client.get(url(digest), headers=ALLY)
    forbidden.update({master_path(tmp_path, digest), rendition_path(tmp_path, digest)})
    decodes.clear()
    head = client.head(url(digest), headers=ALLY)
    assert head.status_code == 200 and decodes == []
    assert head.headers["etag"] == first.headers["etag"]
    assert int(head.headers["content-length"]) == len(first.content)


def test_head_with_a_memo_does_not_call_render(client, monkeypatch):
    digest = upload(client, image((3840, 2160)))
    first = client.get(url(digest), headers=ALLY)

    def boom(*args):
        raise AssertionError("HEAD rendered")

    monkeypatch.setattr(blobs_mod, "_render", boom)
    monkeypatch.setattr(blobs_mod, "_open", boom)
    head = client.head(url(digest), headers=ALLY)
    assert head.status_code == 200 and head.headers["etag"] == first.headers["etag"]


def test_head_without_a_memo_renders_once_and_writes_it(client, tmp_path, decodes):
    digest = upload(client, image((3840, 2160)))
    decodes.clear()
    head = client.head(url(digest), headers=ALLY)
    assert decodes.count("render") == 1
    assert memo(tmp_path, digest)["etag"] == head.headers["etag"].strip('"')
    got = client.get(url(digest), headers=ALLY)
    assert decodes.count("render") == 1
    assert got.headers["etag"] == head.headers["etag"]
    assert len(got.content) == int(head.headers["content-length"])


def test_content_type_comes_from_the_blob_row(client):
    """A rendition keeps the master's format, so the row's type is the answer's: no decode."""
    big, small = image((3840, 2160)), image((800, 600))
    for data in (big, small):
        digest = upload(client, data)
        client.app.state.store._db.execute(
            "UPDATE blobs SET content_type = 'image/png' WHERE sha256 = ?", (digest,))
        for path in (url(digest), url(digest), url(digest, "cover"), f"/v1/blobs/{digest}"):
            assert client.get(path, headers=ALLY).headers["content-type"] == "image/png"
            assert client.head(path, headers=ALLY).headers["content-type"] == "image/png"


def test_slots_without_a_spec_serve_the_master(client, tmp_path):
    data = image((3840, 2160))
    digest = upload(client, data)
    for path, headers in ((url(digest, "cover"), ALLY), (url(digest), APOLLO),
                          (f"/v1/blobs/{digest}", ALLY)):
        r = client.get(path, headers=headers)
        assert r.content == data and r.headers["etag"] == f'"{digest}"'
        head = client.head(path, headers=headers)
        assert int(head.headers["content-length"]) == len(data)
    assert not (tmp_path / "cache").exists()


# ---- S7: one render per (sha, spec) at a time ---------------------------------------------------

def test_two_threads_missing_the_same_pair_render_once(tmp_path, monkeypatch):
    store = blobs_mod.BlobStore(tmp_path / "blobs", tmp_path / "cache")
    data = image((3840, 2160))
    store.put(sha(data), data)
    calls = []
    real = blobs_mod._render

    def slow(*args):
        calls.append(1)
        time.sleep(0.2)
        return real(*args)

    monkeypatch.setattr(blobs_mod, "_render", slow)
    start = threading.Barrier(2)
    served = []

    def fetch():
        start.wait()
        served.append(store.get(sha(data), "image/jpeg", PROFILES["ally-x20"], "background"))

    threads = [threading.Thread(target=fetch) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert served[0].data == served[1].data and served[0].etag == served[1].etag
    assert store._render_locks.idle()


def test_different_pairs_render_in_parallel(tmp_path, monkeypatch):
    store = blobs_mod.BlobStore(tmp_path / "blobs", tmp_path / "cache")
    masters = [image((3840, 2160), fmt) for fmt in ("JPEG", "PNG")]
    for data in masters:
        store.put(sha(data), data)
    lock, running, peak = threading.Lock(), [0], [0]
    real = blobs_mod._render

    def slow(*args):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.2)
        with lock:
            running[0] -= 1
        return real(*args)

    monkeypatch.setattr(blobs_mod, "_render", slow)
    threads = [threading.Thread(target=store.get,
                                args=(sha(d), "image/jpeg", PROFILES["ally-x20"], "background"))
               for d in masters]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 2


# ---- S3: render failures ------------------------------------------------------------------------

def test_deterministic_failure_memoised_master_served_one_warning(client, tmp_path, monkeypatch,
                                                                  caplog):
    data = image((3840, 2160))
    digest = upload(client, data)
    calls = []

    def broken(*args):
        calls.append(1)
        raise ValueError("Pillow could not resize this")

    monkeypatch.setattr(blobs_mod, "_render", broken)
    for _ in range(2):
        r = client.get(url(digest), headers=ALLY)
        assert r.status_code == 200 and r.content == data
        assert r.headers["etag"] == f'"{digest}"'
    head = client.head(url(digest), headers=ALLY)
    assert head.status_code == 200 and int(head.headers["content-length"]) == len(data)
    assert head.headers["etag"] == f'"{digest}"'
    assert calls == [1]
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "failed"}
    assert not rendition_path(tmp_path, digest).exists()
    warnings = [r for r in caplog.records if "could not render" in r.getMessage()]
    assert len(warnings) == 1 and digest in warnings[0].getMessage()
    assert "bbb" not in caplog.text


def test_decompression_bomb_at_render_is_deterministic(client, tmp_path, monkeypatch):
    digest = upload(client, image((3840, 2160)))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    assert client.get(url(digest), headers=ALLY).status_code == 200
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "failed"}


def assert_unavailable(response):
    assert response.status_code == 503
    assert response.headers["retry-after"] == "60"


def test_oserror_reading_the_master_is_503_without_a_memo(client, tmp_path, forbidden):
    digest = upload(client, image((3840, 2160)))
    forbidden.add(master_path(tmp_path, digest))
    assert_unavailable(client.get(url(digest), headers=ALLY))
    assert_unavailable(client.head(url(digest), headers=ALLY))
    assert not memo_path(tmp_path, digest).exists()
    forbidden.clear()
    assert client.get(url(digest), headers=ALLY).status_code == 200
    assert memo(tmp_path, digest)["kind"] == "rendition"


def test_memory_error_in_render_is_503_without_a_memo(client, tmp_path, monkeypatch):
    digest = upload(client, image((3840, 2160)))

    def fail(*args):
        raise MemoryError("not now")

    monkeypatch.setattr(blobs_mod, "_render", fail)
    assert_unavailable(client.get(url(digest), headers=ALLY))
    assert_unavailable(client.head(url(digest), headers=ALLY))
    assert not memo_path(tmp_path, digest).exists()


def test_oserror_in_render_is_a_render_failure(client, tmp_path, monkeypatch):
    """`_render` works on bytes in memory: Pillow's OSError there is about the image."""
    data = image((3840, 2160))
    digest = upload(client, data)

    def fail(*args):
        raise OSError("image file is truncated")

    monkeypatch.setattr(blobs_mod, "_render", fail)
    r = client.get(url(digest), headers=ALLY)
    assert r.status_code == 200 and r.content == data and r.headers["etag"] == f'"{digest}"'
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "failed"}


def test_render_failure_on_a_corrupt_read_writes_no_memo(client, tmp_path, monkeypatch):
    """Bytes that are not the stored ones never become a lasting `failed` memo."""
    data = image((3840, 2160))
    digest = upload(client, data)
    master = master_path(tmp_path, digest)
    real_read = pathlib.Path.read_bytes

    def bad_read(self):
        got = real_read(self)
        return bytes(len(got)) if self == master else got  # zeros, as a bad replica reads

    def fail(*args):
        raise OSError("broken data stream")

    monkeypatch.setattr(pathlib.Path, "read_bytes", bad_read)
    monkeypatch.setattr(blobs_mod, "_render", fail)
    assert_unavailable(client.get(url(digest), headers=ALLY))
    assert not memo_path(tmp_path, digest).exists()
    assert scrape(client)["playnite_mirror_blob_corrupt_total"] == 1
    monkeypatch.setattr(pathlib.Path, "read_bytes", real_read)
    assert client.get(url(digest), headers=ALLY).status_code == 200
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "failed"}


def test_master_memo_with_an_unreadable_master_is_503_for_get_only(client, tmp_path, forbidden):
    data = image((800, 600))
    digest = upload(client, data)
    client.get(url(digest), headers=ALLY)
    forbidden.add(master_path(tmp_path, digest))
    assert_unavailable(client.get(url(digest), headers=ALLY))
    head = client.head(url(digest), headers=ALLY)
    assert head.status_code == 200 and int(head.headers["content-length"]) == len(data)
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "fits"}


def cache_unwritable(monkeypatch, tmp_path):
    real = blobs_mod._write_atomic

    def write(path, data):
        if (tmp_path / "cache") in path.parents:
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(blobs_mod, "_write_atomic", write)


def test_cache_write_failure_after_a_render_serves_the_rendition(client, tmp_path, monkeypatch):
    digest = upload(client, image((3840, 2160)))
    cache_unwritable(monkeypatch, tmp_path)
    r = client.get(url(digest), headers=ALLY)
    assert r.status_code == 200 and r.headers["etag"] == f'"{sha(r.content)}"'
    assert Image.open(io.BytesIO(r.content)).size == (1920, 1080)
    head = client.head(url(digest), headers=ALLY)
    assert head.status_code == 200 and head.headers["etag"] == r.headers["etag"]
    assert not memo_path(tmp_path, digest).exists()


@pytest.mark.parametrize("size,fmt", [((800, 600), "JPEG"), ((3840, 2160), "GIF")])
def test_memo_write_failure_for_a_master_answer_serves_the_master(client, tmp_path, monkeypatch,
                                                                  size, fmt):
    data = image(size, fmt)
    digest = upload(client, data)
    cache_unwritable(monkeypatch, tmp_path)
    r = client.get(url(digest), headers=ALLY)
    assert r.status_code == 200 and r.content == data and r.headers["etag"] == f'"{digest}"'
    head = client.head(url(digest), headers=ALLY)
    assert head.status_code == 200 and head.headers["etag"] == f'"{digest}"'
    assert int(head.headers["content-length"]) == len(data)
    assert not memo_path(tmp_path, digest).exists()


def test_failed_render_without_a_memo_warns_every_time(client, tmp_path, monkeypatch, caplog):
    """With nothing remembered, each request renders and fails again: never silently."""
    data = image((3840, 2160))
    digest = upload(client, data)

    def broken(*args):
        raise ValueError("cannot resize")

    monkeypatch.setattr(blobs_mod, "_render", broken)
    cache_unwritable(monkeypatch, tmp_path)
    for _ in range(2):
        r = client.get(url(digest), headers=ALLY)
        assert r.status_code == 200 and r.content == data
    warnings = [r for r in caplog.records if "could not render" in r.getMessage()]
    assert len(warnings) == 2 and all(digest in w.getMessage() for w in warnings)
    assert not memo_path(tmp_path, digest).exists()


# ---- Fix round 1, F1: the master answers from its row, and is verified when sent ---------------

def scrape(client) -> dict[str, float]:
    samples = {}
    for line in client.get("/metrics").text.splitlines():
        if not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            samples[name] = float(value)
    return samples


def unavailable_count(client, method="GET"):
    return scrape(client)[
        f'playnite_mirror_renditions_served_total{{method="{method}",outcome="unavailable"}}']


def test_head_for_a_slot_without_a_spec_answers_from_the_row(client, tmp_path, forbidden):
    data = image((3840, 2160))
    digest = upload(client, data)
    forbidden.add(master_path(tmp_path, digest))
    for path, headers in ((url(digest, "cover"), ALLY), (url(digest), APOLLO),
                          (f"/v1/blobs/{digest}", ALLY)):
        head = client.head(path, headers=headers)
        assert head.status_code == 200 and head.content == b""
        assert head.headers["etag"] == f'"{digest}"'
        assert int(head.headers["content-length"]) == len(data)
        assert head.headers["content-type"] == "image/jpeg"


def test_get_of_a_corrupt_master_is_503_and_counted(client, tmp_path, caplog):
    data = image((800, 600))
    digest = upload(client, data)
    assert client.get(url(digest), headers=ALLY).status_code == 200  # a `fits` memo
    master = master_path(tmp_path, digest)
    master.write_bytes(data[:-1] + bytes([data[-1] ^ 0xFF]))  # same length, one byte off
    for path in (f"/v1/blobs/{digest}", url(digest, "cover"), url(digest)):
        assert_unavailable(client.get(path, headers=ALLY))
    # HEAD trusts the row and the memo: it reads nothing.
    assert client.head(url(digest), headers=ALLY).status_code == 200
    samples = scrape(client)
    assert samples["playnite_mirror_blob_corrupt_total"] == 3
    # Only the request whose slot has a spec is a rendition answer.
    assert unavailable_count(client) == 1
    errors = [r for r in caplog.records if r.levelname == "ERROR" and digest in r.getMessage()]
    assert len(errors) == 3
    assert memo(tmp_path, digest) == {"kind": "master", "reason": "fits"}


def test_get_of_an_unreadable_master_is_503(client, tmp_path, forbidden):
    digest = upload(client, image((800, 600)))
    forbidden.add(master_path(tmp_path, digest))
    for path in (f"/v1/blobs/{digest}", url(digest, "cover")):
        assert_unavailable(client.get(path, headers=ALLY))
    assert unavailable_count(client) == 0


# ---- Fix round 1, F7: a cached rendition is checked when it is sent -----------------------------

def test_rendition_corrupted_in_place_is_rendered_again(client, tmp_path, decodes, caplog):
    digest = upload(client, image((3840, 2160)))
    first = client.get(url(digest), headers=ALLY)
    path = rendition_path(tmp_path, digest)
    good = path.read_bytes()
    path.write_bytes(bytes(len(good)))  # same size, all zeros: a bad replica's read
    # HEAD keeps trusting the memo.
    decodes.clear()
    head = client.head(url(digest), headers=ALLY)
    assert head.headers["etag"] == first.headers["etag"] and decodes == []
    again = client.get(url(digest), headers=ALLY)
    assert again.status_code == 200 and again.content == first.content
    assert again.headers["etag"] == f'"{sha(again.content)}"'
    assert decodes.count("render") == 1
    assert path.read_bytes() == good
    assert memo(tmp_path, digest)["etag"] == sha(good)
    assert scrape(client)["playnite_mirror_rendition_cache_corrupt_total"] == 1
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and digest in r.getMessage()
                and "corrupt" in r.getMessage()]
    assert len(warnings) == 1
    decodes.clear()
    assert client.get(url(digest), headers=ALLY).content == first.content and decodes == []


# ---- Fix round 1, F8: the warm-up and a request on the same pair --------------------------------

def test_request_waits_for_the_warmups_render_and_reads_its_memo(tmp_path, monkeypatch):
    store = blobs_mod.BlobStore(tmp_path / "blobs", tmp_path / "cache")
    data = image((3840, 2160))
    store.put(sha(data), data)
    calls, rendering = [], threading.Event()
    real = blobs_mod._render

    def slow(*args):
        calls.append(threading.current_thread().name)
        rendering.set()
        time.sleep(0.3)
        return real(*args)

    monkeypatch.setattr(blobs_mod, "_render", slow)
    warm = threading.Thread(target=store.ensure, args=(sha(data), BACKGROUND), name="warm-up")
    warm.start()
    assert rendering.wait(5)
    served = store.get(sha(data), "image/jpeg", PROFILES["ally-x20"], "background")
    warm.join()
    assert calls == ["warm-up"]
    assert served.outcome == "rendition"
    assert served.data == rendition_path(tmp_path, sha(data)).read_bytes()
    assert served.etag == f'"{memo(tmp_path, sha(data))["etag"]}"'
