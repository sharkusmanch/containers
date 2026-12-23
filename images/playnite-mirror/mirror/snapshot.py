"""Consistent copies of the database, their verification, and the thread that keeps them.

The live files are not a consistent backup, so a file backup takes `snapshots/` next to the
database, written with `VACUUM INTO` on a connection of its own.
"""
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .blobs import BlobStore
from .normalize import IMAGE_FIELDS

INTERVAL = 6 * 3600.0
PRUNE_INTERVAL = 24 * 3600.0
KEEP = 2
_PARTIAL_AGE = timedelta(hours=1)  # older than any VACUUM still running
_NAME = "mirror-%Y%m%dT%H%M%S%fZ.sqlite"
_NAME_PATTERN = re.compile(r"mirror-\d{8}T\d{12}Z\.sqlite")

log = logging.getLogger(__name__)


def snapshot_dir(db_path: Path) -> Path:
    return Path(db_path).parent / "snapshots"


def _snapshots(db_path: Path) -> list[Path]:
    """Those `take_snapshot` wrote, oldest first (the names sort by time). Anything else put
    there, a restored copy say, is never rotated or parsed."""
    return sorted(p for p in snapshot_dir(db_path).glob("mirror-*.sqlite")
                  if _NAME_PATTERN.fullmatch(p.name))


def take_snapshot(db_path: Path, now: datetime | None = None) -> Path:
    folder = snapshot_dir(db_path)
    folder.mkdir(exist_ok=True)
    folder.chmod(0o755)  # the backup job reads as another uid, whatever the umask
    for partial in folder.glob("*.tmp"):
        try:
            if time.time() - partial.stat().st_mtime > _PARTIAL_AGE.total_seconds():
                partial.unlink()
        except FileNotFoundError:
            pass
    path = folder / (now or datetime.now(UTC)).strftime(_NAME)
    tmp = path.with_name(path.name + ".tmp")
    # mode=rw: never create an empty database where there is none.
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=rw", uri=True, timeout=30)
    try:
        conn.execute("VACUUM INTO ?", (str(tmp),))
        tmp.chmod(0o644)
        os.replace(tmp, path)
    finally:
        conn.close()
        tmp.unlink(missing_ok=True)  # only still there if something failed
    for old in _snapshots(db_path)[:-KEEP]:
        old.unlink(missing_ok=True)
    return path


def latest_snapshot_time(db_path: Path) -> datetime | None:
    found = _snapshots(db_path)
    if not found:
        return None
    return datetime.strptime(found[-1].name, _NAME).replace(tzinfo=UTC)


def verify_snapshot(path: Path, blob_dir: Path) -> dict[str, int]:
    """How many blobs the snapshot's records reference, and how many of those are missing or do
    not hash to their name. sqlite3.Error if the file is not a readable mirror database."""
    # immutable: nothing writes a snapshot, and no -wal or -shm may be created beside it.
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT json_extract(value, '$.sha256') FROM fields"
            f" WHERE field IN ({', '.join('?' for _ in IMAGE_FIELDS)}) AND value != 'null'",
            tuple(IMAGE_FIELDS)).fetchall()
    finally:
        conn.close()
    blobs = BlobStore(blob_dir, Path())
    counts = {"referenced": len(rows), "missing": 0, "corrupt": 0}
    for (sha,) in rows:
        if not blobs.exists(sha):
            counts["missing"] += 1
            continue
        with blobs.path(sha).open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != sha:
                counts["corrupt"] += 1
    return counts


class Maintenance(threading.Thread):
    """Snapshots at start-up and every `interval` seconds, and prunes history at start-up and
    daily. A failure is logged and retried at the next turn."""

    def __init__(self, store, db_path: Path, interval: float = INTERVAL,
                 prune_interval: float = PRUNE_INTERVAL):
        super().__init__(name="maintenance", daemon=True)
        self._store = store
        self._db_path = db_path
        self._interval = interval
        self._prune_interval = prune_interval
        self._stopping = threading.Event()

    def run(self) -> None:
        next_snapshot = next_prune = time.monotonic()
        while not self._stopping.wait(max(0, min(next_snapshot, next_prune) - time.monotonic())):
            if time.monotonic() >= next_prune:
                next_prune = time.monotonic() + self._prune_interval
                try:
                    self._store.prune_history(datetime.now(UTC))
                except Exception:
                    log.exception("could not prune history")
            if time.monotonic() >= next_snapshot:
                next_snapshot = time.monotonic() + self._interval
                try:
                    take_snapshot(self._db_path)
                except Exception:
                    log.exception("could not take a snapshot")

    def stop(self) -> None:
        self._stopping.set()
        self.join()
