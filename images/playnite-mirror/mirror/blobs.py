"""Content-addressed image masters on disk, plus cached per-host renditions.

Masters live at `blob_dir/<sha[:2]>/<sha>` and are never rewritten. A rendition exists only for a
`{"fit": "WxH", "mode": "contain"|"cover"}` slot spec and is cached at
`cache_dir/<sha>/<spec-hash>`. `contain` keeps the whole picture and its aspect ratio; `cover`
fills the box's shape and crops the rest. Neither upscales.
"""
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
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

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BlobInfo:
    sha256: str
    size: int
    content_type: str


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


def _render(data: bytes, width: int, height: int, mode: str) -> bytes | None:
    """The downscaled rendition, or None when the master should be served as it is."""
    with _DECODES, _open(data) as img:
        fmt = _format(img)
        # Animations would be flattened to their first frame.
        if fmt not in RENDERABLE or (img.format != "MPO" and getattr(img, "is_animated", False)):
            return None
        w, h = img.size
        if img.getexif().get(_EXIF_ORIENTATION) in (5, 6, 7, 8):
            w, h = h, w
        if w <= width and h <= height:
            return None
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
    """All methods do blocking file and Pillow work: call them off the event loop."""

    def __init__(self, blob_dir: Path, cache_dir: Path):
        self.blob_dir = Path(blob_dir)
        self.cache_dir = Path(cache_dir)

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

    def get(self, sha: str, profile: dict, slot: str | None) -> tuple[bytes, str, str]:
        """(bytes, content type, etag); FileNotFoundError for an unknown blob."""
        data = self.path(sha).read_bytes()
        with _open(data) as img:
            content_type = CONTENT_TYPES[_format(img)]
        spec = profile.get(slot) if slot and isinstance(profile, dict) else None
        target = _target(spec)
        if target:
            data = self._rendition(sha, data, spec, target)
        return data, content_type, f'"{hashlib.sha256(data).hexdigest()}"'

    def _rendition(self, sha: str, master: bytes, spec: dict,
                   target: tuple[int, int, str]) -> bytes:
        canonical = json.dumps([RENDER_VERSION, spec], sort_keys=True, separators=(",", ":"))
        path = self.cache_dir / sha / hashlib.sha256(canonical.encode()).hexdigest()
        try:
            return path.read_bytes()
        except FileNotFoundError:
            pass
        try:
            rendered = _render(master, *target)
        except Exception:  # the master is still a usable answer
            log.warning("could not render %s; serving the master", sha, exc_info=True)
            return master
        if rendered is None:
            return master
        try:
            _write_atomic(path, rendered)
        except OSError:
            log.warning("could not cache a rendition", exc_info=True)
        return rendered
