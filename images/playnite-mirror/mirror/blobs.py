"""Content-addressed image masters on disk, plus cached per-host renditions.

Masters live at `blob_dir/<sha[:2]>/<sha>` and are never rewritten. A rendition exists only for a
`{"fit": "WxH", "mode": "contain"|"cover"}` slot spec and is cached at
`cache_dir/<sha>/<spec-hash>`. `contain` keeps the whole picture and its aspect ratio; `cover`
fills the box's shape and crops the rest. Neither upscales.

Next to it, `cache_dir/<sha>/<spec-hash>.json` is the pair's memo, which says what to serve
without opening the master: `{"kind": "rendition", "etag": <sha256 hex>, "size": <bytes>}` (the
cached file), or `{"kind": "master", "reason": "fits"|"not_renderable"|"failed"}` (the master
as it is). The rendition is written before its memo, so a memo never names a file that was not
complete. A memo is only removed by the cache cleanup (a spec or `RENDER_VERSION` that is no
longer configured) or when its rendition is found corrupt, so a `failed` render is not tried
again until then.

What each request reads: HEAD for the master (no slot, or a slot without a spec) reads no file,
the caller's blob row answers it; HEAD with a memo reads the memo and `stat`s the rendition.
GET reads the memo, if any, and the one file it sends, and checks it: a master must hash to its
sha, a rendition to its memo's ETag (if not, the memo and the file are deleted and the pair is
rendered again).

`BlobStore.clean_cache` deletes the entries of specs (and renderer versions) no longer
configured and old partial writes; the warm-up (warmup.py) runs it.

`Unavailable` (a 503 with Retry-After) means nothing was memoised and the host should ask again
later rather than be given a master it would install at full size. It is raised when the
master cannot be read (an OSError or MemoryError; `MasterMissing` when its file is gone), when
its bytes do not hash to its sha, and when rendering runs out of memory. Any other render
failure, OSError included, is the image's: a `failed` memo. A cache write that fails is logged
and the answer is still served, without a memo.
"""
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 100_000_000

SLOTS = frozenset({"cover", "background", "icon"})
CONTENT_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp",
                 "ICO": "image/x-icon", "BMP": "image/bmp", "GIF": "image/gif"}
RENDERABLE = frozenset({"PNG", "JPEG", "WEBP"})
_SHA = re.compile(r"[0-9a-f]{64}")
_FIT = re.compile(r"([1-9]\d{0,4})x([1-9]\d{0,4})")
_EXIF_ORIENTATION = 0x0112
RENDER_VERSION = 2  # part of the cache key: bump when a change alters rendered bytes
_DECODES = threading.BoundedSemaphore(2)  # a full decode can take hundreds of MB
_PARTIAL_AGE = 3600.0  # a `.tmp-*` file older than this is left over from a crash

log = logging.getLogger(__name__)


# What `_render` returns instead of bytes when the master is served as it is.
FITS = "fits"
NOT_RENDERABLE = "not_renderable"
FAILED = "failed"  # a master memo's reason when Pillow could not render it
# Outcomes of a full decode (the others read only the header, or nothing).
DECODED = frozenset({"rendition", f"master_{FAILED}"})


class Unavailable(Exception):
    """The request could not be answered now, for a reason that may pass; nothing was memoised.
    `rendition` is False when no rendition spec applied (the master itself was asked for).
    `rendered` is True when a full decode was spent on it all the same (the warm-up rests)."""

    def __init__(self, message: str, rendition: bool = True, rendered: bool = False):
        super().__init__(message)
        self.rendition = rendition
        self.rendered = rendered


class MasterMissing(Unavailable):
    """The master's file is gone, though the database still has its row."""


@dataclass(frozen=True)
class BlobInfo:
    sha256: str
    size: int
    content_type: str


@dataclass(frozen=True)
class Served:
    """The answer to one blob request. `data` is None for HEAD."""
    data: bytes | None
    size: int
    content_type: str
    etag: str  # quoted
    # For a slot with a rendition spec: rendition, master_fits, master_not_renderable or
    # master_failed.
    outcome: str | None = None


@dataclass(frozen=True)
class _Decision:
    outcome: str
    data: bytes  # the rendition, or the master
    etag: str  # unquoted
    memoised: bool = True


def is_sha256(value: str) -> bool:
    return _SHA.fullmatch(value) is not None


def _open(data: bytes) -> Image.Image:
    """Open one of the accepted formats, refusing anything over the pixel limit."""
    img = Image.open(io.BytesIO(data), formats=list(CONTENT_TYPES))
    if img.width * img.height > Image.MAX_IMAGE_PIXELS:
        raise Image.DecompressionBombError("image has too many pixels")
    return img


def _format(img: Image.Image) -> str:
    # Pillow reports multi-picture JPEGs (common from phone cameras) as MPO.
    return "JPEG" if img.format == "MPO" else img.format


def _sniff(data: bytes) -> str:
    try:
        with _open(data) as img:
            img.verify()
        # verify() barely checks some formats (JPEG not at all): decode once as well.
        with _DECODES, _open(data) as img:
            img.load()
            return _format(img)
    except Exception as e:  # Pillow raises many unrelated types on hostile input
        raise ValueError("not a decodable PNG, JPEG, WebP, ICO, BMP or GIF image") from e


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    except FileNotFoundError:
        # The cache cleanup removed the directory while it was empty: make it again.
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            # mkstemp makes 0600 files, which the backup job (another uid) could not read.
            os.fchmod(f.fileno(), 0o644)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)  # only still there if something failed


def _target(spec) -> tuple[int, int, str] | None:
    """(width, height, mode) of a slot spec that asks for a rendition."""
    if not isinstance(spec, dict) or spec.get("mode") not in ("contain", "cover"):
        return None
    match = _FIT.fullmatch(str(spec.get("fit", "")))
    if match is None:
        log.warning("ignoring profile slot with a bad 'fit' value")
        return None
    return int(match[1]), int(match[2]), spec["mode"]


def encode_image(img: Image.Image, fmt: str, icc_profile: bytes | None) -> bytes:
    options = {"JPEG": {"quality": 92}, "PNG": {"optimize": True}, "WEBP": {"quality": 92}}[fmt]
    if icc_profile:
        options["icc_profile"] = icc_profile
    if fmt == "JPEG" and img.mode == "RGBA":
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, fmt, **options)
    return out.getvalue()


def _render(data: bytes, width: int, height: int, mode: str) -> bytes | str:
    """The downscaled rendition, or why the master is served as it is (FITS, NOT_RENDERABLE)."""
    with _DECODES, _open(data) as img:
        fmt = _format(img)
        # Animations would be flattened to their first frame.
        if fmt not in RENDERABLE or (img.format != "MPO" and getattr(img, "is_animated", False)):
            return NOT_RENDERABLE
        w, h = img.size
        if img.getexif().get(_EXIF_ORIENTATION) in (5, 6, 7, 8):
            w, h = h, w
        if w <= width and h <= height:
            return FITS
        if mode == "cover":
            # A master short in one dimension gets a smaller box of the same shape: never
            # upscale. `contain` needs none of this: here one side exceeds the box, so it
            # only shrinks.
            scale = min(1.0, w / width, h / height)
            width, height = max(1, round(width * scale)), max(1, round(height * scale))
        icc_profile = img.info.get("icc_profile")
        ImageOps.exif_transpose(img, in_place=True)  # no second full-size copy
        upright = img
        # Palette and bilevel images only resize with NEAREST.
        if upright.mode in ("P", "1") or "transparency" in upright.info:
            upright = upright.convert("RGBA")
        resize = ImageOps.contain if mode == "contain" else ImageOps.fit
        resized = resize(upright, (width, height), Image.Resampling.LANCZOS)
        return encode_image(resized, fmt, icc_profile)


def spec_hash(spec) -> str:
    """A rendition's cache key: its slot spec and the renderer version."""
    canonical = json.dumps([RENDER_VERSION, spec], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def configured_spec_hashes(profiles: dict) -> set[str]:
    """The spec hash of every slot spec in the profiles: the cache entries to keep."""
    return {spec_hash(profile[slot]) for profile in profiles.values() if isinstance(profile, dict)
            for slot in SLOTS if profile.get(slot) is not None}


def rendition_spec(profile, slot: str | None) -> tuple[dict, tuple[int, int, str]] | None:
    """(spec, target) when the profile asks for a rendition in this slot, else None."""
    spec = profile.get(slot) if slot and isinstance(profile, dict) else None
    target = _target(spec)
    return (spec, target) if target else None


def _valid_memo(memo) -> bool:
    if not isinstance(memo, dict):
        return False
    if memo.get("kind") == "rendition":
        size = memo.get("size")
        return (isinstance(memo.get("etag"), str) and is_sha256(memo["etag"])
                and type(size) is int and size >= 0)
    return memo.get("kind") == "master" and memo.get("reason") in (FITS, NOT_RENDERABLE, FAILED)


class _KeyLocks:
    """One lock per key, so concurrent misses for the same rendition render it once. An entry
    lives only while someone holds or waits for it."""

    def __init__(self):
        self._guard = threading.Lock()
        self._locks: dict[object, list] = {}  # key -> [lock, holders and waiters]

    @contextmanager
    def hold(self, key) -> Iterator[None]:
        with self._guard:
            entry = self._locks.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._locks[key]

    def idle(self) -> bool:
        with self._guard:
            return not self._locks


def profile_hashes(profile) -> dict[str, str]:
    """Per slot, a hash that changes when that slot's renditions would: a host compares it to
    know which images to fetch again."""
    profile = profile if isinstance(profile, dict) else {}
    hashes = {}
    for slot in ("cover", "background", "icon"):
        spec = profile.get(slot)
        text = "none:" if spec is None else json.dumps(spec, sort_keys=True,
                                                       separators=(",", ":"))
        hashes[slot] = hashlib.sha256(f"{text}{RENDER_VERSION}".encode()).hexdigest()
    return hashes


class BlobStore:
    """All methods do blocking file and Pillow work: call them off the event loop. Content types
    and sizes come from the caller (the database's blob row): this class reads no database."""

    def __init__(self, blob_dir: Path, cache_dir: Path):
        self.blob_dir = Path(blob_dir)
        self.cache_dir = Path(cache_dir)
        self._render_locks = _KeyLocks()
        self._counts_lock = threading.Lock()
        # Reads whose bytes did not match their sha (a master) or memo (a rendition), /metrics.
        self._corrupt = {"blob": 0, "rendition_cache": 0}

    def corrupt_counts(self) -> dict[str, int]:
        with self._counts_lock:
            return dict(self._corrupt)

    def _count_corrupt(self, kind: str) -> None:
        with self._counts_lock:
            self._corrupt[kind] += 1

    def path(self, sha: str) -> Path:
        if not is_sha256(sha):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return self.blob_dir / sha[:2] / sha

    def put(self, sha: str, data: bytes) -> BlobInfo:
        path = self.path(sha)
        if hashlib.sha256(data).hexdigest() != sha:
            raise ValueError("body does not match the sha256 in the path")
        fmt = _sniff(data)
        if not path.exists():
            _write_atomic(path, data)
        return BlobInfo(sha, len(data), CONTENT_TYPES[fmt])

    def exists(self, sha: str) -> bool:
        return self.path(sha).is_file()

    def get(self, sha: str, content_type: str, profile: dict | None = None,
            slot: str | None = None) -> Served:
        """The body for GET. `Unavailable` (a 503) when it cannot be answered now: the master
        cannot be read or does not hash to its sha (`MasterMissing` when its file is gone), or a
        rendition cannot be made."""
        wanted = rendition_spec(profile, slot)
        if wanted is None:
            data = self._read_master(sha, rendition=False)
            return Served(data, len(data), content_type, f'"{sha}"')
        outcome, data, etag, _ = self._answer(sha, *wanted, with_body=True)
        return Served(data, len(data), content_type, f'"{etag}"', outcome)

    def head(self, sha: str, content_type: str, size: int, profile: dict | None = None,
             slot: str | None = None) -> Served:
        """What GET would send, without the body. `size` is the master's (its blob row). The
        master (no slot, or a slot without a spec) answers from the row alone."""
        wanted = rendition_spec(profile, slot)
        if wanted is None:
            return Served(None, size, content_type, f'"{sha}"')
        outcome, _, etag, served_size = self._answer(sha, *wanted, with_body=False)
        return Served(None, size if served_size is None else served_size, content_type,
                      f'"{etag}"', outcome)

    def ensure(self, sha: str, spec: dict) -> str | None:
        """Give the pair a memo if it has none (the warm-up): the outcome, or None when a memo
        file was there already (only its presence is checked). `Unavailable` when it could not
        be memoised now."""
        target = _target(spec)
        if target is None:
            raise ValueError("the spec asks for no rendition")
        key = spec_hash(spec)
        memo = self._memo_path(sha, key)
        if memo.exists():
            return None
        with self._render_locks.hold((sha, key)):
            if memo.exists():  # a request made it while this waited
                return None
            made = self._make(sha, key, target)
        if not made.memoised:
            raise Unavailable("rendered, but the rendition cache could not be written"
                              if made.outcome == "rendition"
                              else f"{made.outcome}, but its memo could not be written",
                              rendered=made.outcome in DECODED)
        return made.outcome

    def clean_cache(self, keep: set[str], now: float | None = None) -> dict[str, int]:
        """Delete renditions and memos whose spec hash is not in `keep` (`stale`), `.tmp-*`
        partial writes older than an hour (`partial`), and the sha directories left empty
        (`dirs`); the counts. Only `cache_dir/<sha>/` directories are looked into, and in them
        only those names, so nothing of the blob directory is touched even if it lies inside
        the cache. Renditions of masters no record uses any more are kept."""
        now = time.time() if now is None else now
        counts = {"stale": 0, "partial": 0, "dirs": 0}
        try:
            with os.scandir(self.cache_dir) as found:
                folders = [e.path for e in found
                           if is_sha256(e.name) and e.is_dir(follow_symlinks=False)]
        except FileNotFoundError:
            return counts
        for folder in folders:
            try:
                with os.scandir(folder) as found:
                    entries = [e for e in found if e.is_file(follow_symlinks=False)]
            except FileNotFoundError:
                continue
            for entry in entries:
                if entry.name.startswith(".tmp-"):
                    kind = "partial"
                    try:
                        if now - entry.stat(follow_symlinks=False).st_mtime <= _PARTIAL_AGE:
                            continue
                    except FileNotFoundError:
                        continue
                else:
                    key = entry.name.removesuffix(".json")
                    if not is_sha256(key) or key in keep:
                        continue
                    kind = "stale"
                try:
                    os.unlink(entry.path)
                except FileNotFoundError:
                    continue
                counts[kind] += 1
            try:
                os.rmdir(folder)  # only succeeds when it is empty
                counts["dirs"] += 1
            except OSError:
                pass
        return counts

    # ---- renditions ---------------------------------------------------------------------------

    def _rendition_path(self, sha: str, key: str) -> Path:
        return self.cache_dir / sha / key

    def _memo_path(self, sha: str, key: str) -> Path:
        return self.cache_dir / sha / f"{key}.json"

    def _read_memo(self, sha: str, key: str) -> dict | None:
        """The pair's memo, or None if there is none or it is unreadable (then it is rewritten)."""
        try:
            memo = json.loads(self._memo_path(sha, key).read_bytes())
        except (OSError, ValueError, RecursionError):
            return None
        return memo if _valid_memo(memo) else None

    def _from_memo(self, sha: str, key: str, with_body: bool, repair: bool = False):
        """(outcome, body or None, etag, size or None for the master's) as the memo says, or None
        when there is no usable memo. Reads only the file that is served, none without a body.
        A rendition read for a body must hash to the memo's ETag; when it does not and `repair`
        is set (the caller holds the pair's lock), the memo and the file are deleted."""
        memo = self._read_memo(sha, key)
        if memo is None:
            return None
        if memo["kind"] == "master":
            data = self._read_master(sha) if with_body else None
            return f"master_{memo['reason']}", data, sha, None
        path = self._rendition_path(sha, key)
        try:
            if with_body:
                data = path.read_bytes()
                size = len(data)
            else:
                data, size = None, path.stat().st_size
        except OSError:  # gone or unreadable: make it again
            return None
        except MemoryError as e:
            raise Unavailable("no memory to read the rendition") from e
        if size != memo["size"]:
            return None
        if with_body and hashlib.sha256(data).hexdigest() != memo["etag"]:
            if repair:
                self._count_corrupt("rendition_cache")
                log.warning("rendition %s of %s is corrupt in the cache; rendering it again",
                            key, sha)
                for path in (self._memo_path(sha, key), self._rendition_path(sha, key)):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        log.warning("could not delete %s", path, exc_info=True)
            return None
        return "rendition", data, memo["etag"], size

    def _answer(self, sha: str, spec: dict, target: tuple[int, int, str], with_body: bool):
        """`_from_memo`'s answer, rendering and memoising the pair first if it has no memo."""
        key = spec_hash(spec)
        found = self._from_memo(sha, key, with_body)
        if found is None:
            with self._render_locks.hold((sha, key)):
                # A request that held the lock before this one may have just written the memo.
                found = self._from_memo(sha, key, with_body, repair=True)
                if found is None:
                    made = self._make(sha, key, target)
                    found = made.outcome, made.data, made.etag, len(made.data)
        return found

    def _write_memo(self, sha: str, key: str, memo: dict) -> None:
        _write_atomic(self._memo_path(sha, key),
                      json.dumps(memo, sort_keys=True, separators=(",", ":")).encode())

    def _read_master(self, sha: str, rendition: bool = True) -> bytes:
        """The master's bytes, only if they hash to its sha: never serve or render others."""
        try:
            data = self.path(sha).read_bytes()
        except FileNotFoundError as e:
            raise MasterMissing("the master's file is gone", rendition) from e
        except (OSError, MemoryError) as e:
            raise Unavailable(f"could not read the master: {type(e).__name__}: {e}",
                              rendition) from e
        if hashlib.sha256(data).hexdigest() != sha:
            self._count_corrupt("blob")
            log.error("master %s: the bytes read do not match its sha256", sha)
            raise Unavailable("the master read back corrupt", rendition)
        return data

    def _make(self, sha: str, key: str, target: tuple[int, int, str]) -> _Decision:
        """Render the pair from its master, then write the rendition and the memo. The master's
        bytes were checked against its sha, so a render failure is the image's, not the read's:
        only running out of memory may pass."""
        master = self._read_master(sha)
        failure = None
        try:
            result = _render(master, *target)
        except MemoryError as e:
            raise Unavailable("could not render: out of memory", rendered=True) from e
        except Exception as e:  # Pillow raises many types, OSError included, on what it cannot do
            failure, result = e, FAILED
        if isinstance(result, str):
            made = _Decision(f"master_{result}", master, sha)
            memo = {"kind": "master", "reason": result}
        else:
            made = _Decision("rendition", result, hashlib.sha256(result).hexdigest())
            memo = {"kind": "rendition", "etag": made.etag, "size": len(result)}
        try:
            if made.outcome == "rendition":
                _write_atomic(self._rendition_path(sha, key), result)
            self._write_memo(sha, key, memo)
        except OSError:
            # The answer is right; only the next request pays for it again.
            log.warning("could not write the rendition cache entry of %s", sha, exc_info=True)
            made = _Decision(made.outcome, made.data, made.etag, memoised=False)
        if failure is not None:
            log.warning("could not render %s; serving the master %s", sha,
                        "until its memo is removed" if made.memoised
                        else "(no memo written: the next request tries again)",
                        exc_info=failure)
        return made
