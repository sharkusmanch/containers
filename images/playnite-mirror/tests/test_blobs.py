import hashlib
import io
import json
import os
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

TOKENS = "apollo:publish+state+read=aaa,ally-x20:state+read=bbb,agent:read=ccc"
PROFILES = json.dumps({"ally-x20": {"background": {"fit": "1920x1080", "mode": "cover"},
                                    "icon": {"fit": "64x64", "mode": "cover"}}})
APOLLO = {"Authorization": "Bearer aaa"}
ALLY = {"Authorization": "Bearer bbb"}
AGENT = {"Authorization": "Bearer ccc"}


@pytest.fixture
def client(tmp_path):
    config = Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_PROFILES": PROFILES,
                              "MIRROR_DB": str(tmp_path / "m.sqlite"),
                              "MIRROR_BLOBS": str(tmp_path / "blobs"),
                              "MIRROR_CACHE": str(tmp_path / "cache")})
    store = Store(config.db_path)
    yield TestClient(create_app(config, store))
    store.close()


def image(size, fmt="JPEG", mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, size, "red").save(buf, fmt)
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def put(client, data, headers=APOLLO, digest=None):
    return client.put(f"/v1/blobs/{digest or sha(data)}", content=data, headers=headers)


def test_put_hash_mismatch_400(client):
    data = image((10, 10))
    assert put(client, data, digest="0" * 64).status_code == 400


def test_put_unknown_type_400(client):
    assert put(client, b"not an image").status_code == 400


def test_put_requires_publish(client):
    data = image((10, 10))
    assert put(client, data, headers=ALLY).status_code == 403
    assert put(client, data, headers={}).status_code == 401


def test_head_exists(client):
    data = image((10, 10))
    assert client.head(f"/v1/blobs/{sha(data)}", headers=ALLY).status_code == 404
    assert put(client, data).status_code == 200
    assert client.head(f"/v1/blobs/{sha(data)}", headers=ALLY).status_code == 200
    assert client.app.state.store.blob_row(sha(data))["size"] == len(data)


def test_head_content_length_is_blob_size(client):
    # A dry run projects download bytes from HEAD: the length is the body GET would send.
    data = image((3840, 2160))
    put(client, data)
    rendition = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY).content
    assert len(rendition) != len(data)
    r = client.head(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    assert r.status_code == 200 and r.content == b""
    assert int(r.headers["content-length"]) == len(rendition)
    assert r.headers["etag"] == f'"{sha(rendition)}"'
    cover = client.head(f"/v1/blobs/{sha(data)}?slot=cover", headers=ALLY)
    assert int(cover.headers["content-length"]) == len(data)
    master = client.head(f"/v1/blobs/{sha(data)}", headers=ALLY)
    assert int(master.headers["content-length"]) == len(data)


def test_head_master_reads_only_the_row(client, monkeypatch):
    # HEAD for the master (no slot) answers from the blob's row: no file read, no image decode.
    data = image((3840, 2160))
    put(client, data)
    got = client.get(f"/v1/blobs/{sha(data)}", headers=ALLY)
    calls = []
    real_open = blobs_mod._open
    real_read = blobs_mod.BlobStore.get

    def counting_open(raw):
        calls.append("open")
        return real_open(raw)

    def counting_get(self, *args, **kwargs):
        calls.append("get")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(blobs_mod, "_open", counting_open)
    monkeypatch.setattr(blobs_mod.BlobStore, "get", counting_get)
    r = client.head(f"/v1/blobs/{sha(data)}", headers=ALLY)
    assert calls == []
    assert r.status_code == 200 and r.content == b""
    assert int(r.headers["content-length"]) == len(data)
    assert r.headers["etag"] == got.headers["etag"]
    assert r.headers["content-type"] == got.headers["content-type"]


def test_put_idempotent_no_rewrite(client, tmp_path):
    data = image((10, 10))
    assert put(client, data).status_code == 200
    path = tmp_path / "blobs" / sha(data)[:2] / sha(data)
    mtime = path.stat().st_mtime_ns
    assert put(client, data).status_code == 200
    assert path.stat().st_mtime_ns == mtime


def test_background_3840x2160_rendered_1920x1080_for_ally(client):
    data = image((3840, 2160))
    put(client, data)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(r.content)).size == (1920, 1080)
    master = client.get(f"/v1/blobs/{sha(data)}", headers=ALLY)
    assert master.content == data
    # a host without a profile gets the master even with a slot
    assert client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=APOLLO).content == data


def test_master_smaller_than_fit_returned_unchanged(client):
    data = image((800, 600))
    put(client, data)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    assert r.content == data


def test_cover_unchanged_under_background_profile(client):
    data = image((3840, 2160))
    put(client, data)
    assert client.get(f"/v1/blobs/{sha(data)}?slot=cover", headers=ALLY).content == data


def test_bad_slot_400_and_unknown_404(client):
    data = image((10, 10))
    put(client, data)
    assert client.get(f"/v1/blobs/{sha(data)}?slot=banner", headers=ALLY).status_code == 400
    assert client.get(f"/v1/blobs/{'1' * 64}", headers=ALLY).status_code == 404


def test_etag_is_sha_of_returned_bytes(client):
    data = image((3840, 2160))
    put(client, data)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    assert r.headers["etag"] == f'"{sha(r.content)}"'
    m = client.get(f"/v1/blobs/{sha(data)}", headers=ALLY)
    assert m.headers["etag"] == f'"{sha(data)}"'


def test_rendition_cached_second_call_no_reencode(client, monkeypatch):
    data = image((3840, 2160))
    put(client, data)
    url = f"/v1/blobs/{sha(data)}?slot=background"
    first = client.get(url, headers=ALLY)
    calls = []
    real = blobs_mod.encode_image
    monkeypatch.setattr(blobs_mod, "encode_image", lambda *a, **k: calls.append(1) or real(*a, **k))
    second = client.get(url, headers=ALLY)
    assert second.content == first.content and calls == []


def test_png_rgba_and_ico_never_rendered(client):
    png = image((200, 200), "PNG", "RGBA")
    put(client, png)
    r = client.get(f"/v1/blobs/{sha(png)}?slot=icon", headers=ALLY)
    out = Image.open(io.BytesIO(r.content))
    assert r.headers["content-type"] == "image/png" and out.size == (64, 64) and out.mode == "RGBA"
    ico = image((256, 256), "ICO", "RGBA")
    put(client, ico)
    assert client.get(f"/v1/blobs/{sha(ico)}?slot=icon", headers=ALLY).content == ico


def test_decompression_bomb_400(client, monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    assert put(client, image((100, 100))).status_code == 400


def test_413_over_50mib(client):
    r = client.put(f"/v1/blobs/{'a' * 64}", content=b"x" * (50 * 1024 * 1024 + 1), headers=APOLLO)
    assert r.status_code == 413


def test_bad_sha_path_400(client):
    for bad in ("abc", "A" * 64, "g" * 64):
        assert client.get(f"/v1/blobs/{bad}", headers=ALLY).status_code == 400
        assert client.head(f"/v1/blobs/{bad}", headers=ALLY).status_code == 400
        assert client.put(f"/v1/blobs/{bad}", content=b"x", headers=APOLLO).status_code == 400


def test_truncated_image_400_and_not_stored(client):
    data = image((400, 400))[:300]
    assert put(client, data).status_code == 400
    assert client.head(f"/v1/blobs/{sha(data)}", headers=ALLY).status_code == 404


def test_reput_restores_missing_row(client):
    """A crash between the file write and the row must not make HEAD claim the blob."""
    data = image((10, 10))
    put(client, data)
    store = client.app.state.store
    store._db.execute("DELETE FROM blobs")
    assert client.head(f"/v1/blobs/{sha(data)}", headers=ALLY).status_code == 404
    assert put(client, data).status_code == 200
    assert client.head(f"/v1/blobs/{sha(data)}", headers=ALLY).status_code == 200


@pytest.mark.parametrize("size,expected", [((3000, 500), (889, 500)),
                                           ((1000, 2000), (1000, 562))])
def test_one_dimension_larger_crops_without_upscaling(client, size, expected):
    data = image(size)
    put(client, data)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    assert Image.open(io.BytesIO(r.content)).size == expected


@pytest.mark.parametrize("fmt,mime", [("WEBP", "image/webp"), ("PNG", "image/png")])
def test_rendition_keeps_format(client, fmt, mime):
    data = image((3840, 2160), fmt)
    put(client, data)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    out = Image.open(io.BytesIO(r.content))
    assert r.headers["content-type"] == mime and out.format == fmt and out.size == (1920, 1080)


def test_palette_png_keeps_transparency(client):
    buf = io.BytesIO()
    img = Image.new("P", (200, 200), 0)
    img.putpalette([255, 0, 0])
    img.save(buf, "PNG", transparency=0)
    data = buf.getvalue()
    put(client, data)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=icon", headers=ALLY)
    assert Image.open(io.BytesIO(r.content)).convert("RGBA").getpixel((5, 5))[3] == 0


def test_exif_rotation_applied_to_rendition(client):
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6  # stored landscape, displayed portrait
    Image.new("RGB", (3840, 2160), "red").save(buf, "JPEG", exif=exif)
    data = buf.getvalue()
    put(client, data)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    assert Image.open(io.BytesIO(r.content)).size == (1920, 1080)
    assert Image.open(io.BytesIO(r.content)).getexif().get(0x0112) is None


@pytest.mark.parametrize("fmt", ["GIF", "BMP"])
def test_gif_and_bmp_never_rendered(client, fmt):
    data = image((3840, 2160), fmt)
    assert put(client, data).status_code == 200
    assert client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY).content == data


def test_blobs_and_cache_files_are_world_readable(client, tmp_path):
    """The backup job reads them as another uid with all capabilities dropped."""
    data = image((3840, 2160))
    old = os.umask(0o022)
    try:
        put(client, data)
        client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    finally:
        os.umask(old)
    files = [p for d in ("blobs", "cache") for p in (tmp_path / d).rglob("*") if p.is_file()]
    assert len(files) == 3  # the master, its rendition and the rendition's memo
    assert [stat.S_IMODE(p.stat().st_mode) for p in files] == [0o644, 0o644, 0o644]


def test_render_version_in_cache_key(client, tmp_path, monkeypatch):
    data = image((3840, 2160))
    put(client, data)
    url = f"/v1/blobs/{sha(data)}?slot=background"
    client.get(url, headers=ALLY)
    monkeypatch.setattr(blobs_mod, "RENDER_VERSION", blobs_mod.RENDER_VERSION + 1)
    client.get(url, headers=ALLY)
    # A rendition and its memo per version.
    assert len(list((tmp_path / "cache" / sha(data)).iterdir())) == 4


def test_render_failure_serves_master(client, tmp_path, monkeypatch, caplog):
    data = image((3840, 2160))
    put(client, data)

    def boom(*args):
        raise RuntimeError("renderer broke")

    monkeypatch.setattr(blobs_mod, "_render", boom)
    r = client.get(f"/v1/blobs/{sha(data)}?slot=background", headers=ALLY)
    assert r.status_code == 200 and r.content == data
    assert r.headers["etag"] == f'"{sha(data)}"'
    assert "could not render" in caplog.text and "bbb" not in caplog.text
    # Remembered as a failure (a master memo), never as a rendition.
    assert [p.suffix for p in (tmp_path / "cache" / sha(data)).iterdir()] == [".json"]


def test_decodes_are_bounded_to_two(monkeypatch):
    data = image((3840, 2160))
    lock, running, peak = threading.Lock(), [0], [0]
    real = blobs_mod.encode_image

    def slow(*args):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return real(*args)

    monkeypatch.setattr(blobs_mod, "encode_image", slow)
    threads = [threading.Thread(target=blobs_mod._render, args=(data, 192, 108, "cover"))
               for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 2


def test_413_chunked_body_without_content_length(client):
    chunks = (b"x" * (1024 * 1024) for _ in range(51))
    r = client.put(f"/v1/blobs/{'a' * 64}", content=chunks, headers=APOLLO)
    assert "content-length" not in r.request.headers
    assert r.status_code == 413


@pytest.mark.parametrize("size,expected", [((3840, 1240), (1920, 620)),
                                           ((3000, 500), (1920, 320)),
                                           ((1000, 2000), (540, 1080)),
                                           ((800, 600), None)])
def test_contain_never_crops(tmp_path, size, expected):
    """The whole picture at its own aspect ratio; a master that already fits is untouched."""
    store = blobs_mod.BlobStore(tmp_path / "blobs", tmp_path / "cache")
    buf = io.BytesIO()
    master = Image.new("RGB", size, "red")
    # A blue band along each short edge survives only if nothing is cropped.
    band = size[0] // 20
    master.paste((0, 0, 255), (0, 0, band, size[1]))
    master.paste((0, 0, 255), (size[0] - band, 0, size[0], size[1]))
    master.save(buf, "PNG")
    data = buf.getvalue()
    store.put(sha(data), data)
    profile = {"background": {"fit": "1920x1080", "mode": "contain"}}
    served = store.get(sha(data), "image/png", profile, "background")
    out, etag = served.data, served.etag
    assert etag == f'"{sha(out)}"'
    if expected is None:
        assert out == data
        return
    rendered = Image.open(io.BytesIO(out)).convert("RGB")
    assert rendered.size == expected
    for x in (2, expected[0] - 3):
        assert rendered.getpixel((x, expected[1] // 2)) == (0, 0, 255)


def test_contain_changes_the_profile_hashes(monkeypatch):
    """Bumped with `contain`, so hosts holding version 1 hashes fetch again."""
    spec = {"background": {"fit": "1920x1080", "mode": "contain"}}
    current = blobs_mod.profile_hashes(spec)["background"]
    monkeypatch.setattr(blobs_mod, "RENDER_VERSION", 1)
    assert blobs_mod.profile_hashes(spec)["background"] != current
