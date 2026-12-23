"""Commands run in a pod, and the lock that keeps the offline ones away from a running service.

`revert` and `snapshot` run beside the server (SQLite's write transaction serialises them);
`rotate-id` and `wipe` run only while nothing holds `server.lock`.
"""
import argparse
import fcntl
import os
import shutil
import sqlite3
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import db, snapshot
from .config import Config
from .normalize import parse_timestamp
from .records import Store

LOCK_NAME = "server.lock"


class ServiceRunning(RuntimeError):
    pass


@contextmanager
def server_lock(config: Config) -> Iterator[None]:
    """Exclusive `flock` in the data directory, never waiting; ServiceRunning if it is held."""
    fd = os.open(config.data_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ServiceRunning("service running: the server lock is held") from None
        yield
    finally:
        os.close(fd)  # releases the lock


def _timestamp(text: str) -> datetime:
    try:
        return parse_timestamp(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mirror")
    commands = parser.add_subparsers(dest="command", required=True)
    revert = commands.add_parser("revert", help="undo a host's state and category changes")
    revert.add_argument("--host", required=True)
    revert.add_argument("--since", required=True, type=_timestamp,
                        help="ISO-8601 with offset, by the time the change was received")
    revert.add_argument("--until", type=_timestamp, help="default: now")
    revert.add_argument("--dry-run", action="store_true")
    commands.add_parser("snapshot", help="take a database snapshot now")
    verify = commands.add_parser("verify-snapshot", help="check the blobs a snapshot references")
    verify.add_argument("file", type=Path)
    commands.add_parser("rotate-id", help="new mirror_id; service stopped only")
    wipe = commands.add_parser("wipe", help="delete everything; service stopped only")
    wipe.add_argument("--yes", action="store_true", required=True)
    return parser


def _revert(config: Config, args) -> int:
    store = Store(config.db_path, config.keyed_plugins, config.key_allowlist)
    try:
        now = datetime.now(UTC)
        counts = store.revert(args.host, args.since, args.until or now, now=now,
                              dry_run=args.dry_run)
    finally:
        store.close()
    # Counts only: values must not end up in a pod log or a terminal transcript.
    prefix = "dry run: " if args.dry_run else ""
    print(prefix + " ".join(f"{name}={n}" for name, n in counts.items()))
    return 0


def _verify(config: Config, args) -> int:
    try:
        counts = snapshot.verify_snapshot(args.file, config.blob_dir)
    except (sqlite3.Error, OSError) as e:
        print(f"cannot read the snapshot: {e}", file=sys.stderr)
        return 1
    print(" ".join(f"{name}={n}" for name, n in counts.items()))
    return 1 if counts["missing"] or counts["corrupt"] else 0


def _empty(folder: Path) -> None:
    """Delete a directory's contents, not the directory: it may be a volume's mount point."""
    if not folder.is_dir():
        return
    for child in folder.iterdir():
        if child.name == "lost+found":  # root's, on a fresh ext4 volume
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _wipe(config: Config) -> None:
    # The database first: whatever fails after it, the next start makes a new mirror_id.
    for suffix in ("", "-wal", "-shm"):
        config.db_path.with_name(config.db_path.name + suffix).unlink(missing_ok=True)
    for folder in (snapshot.snapshot_dir(config.db_path), config.blob_dir, config.cache_dir):
        _empty(folder)


def main(argv: list[str], env: Mapping[str, str]) -> int:
    args = _parser().parse_args(argv)
    config = Config.from_env(env, serving=False)
    if args.command == "verify-snapshot":
        return _verify(config, args)
    if args.command != "wipe" and not config.db_path.is_file():
        print(f"no database at {config.db_path}", file=sys.stderr)
        return 1
    if args.command == "revert":
        return _revert(config, args)
    if args.command == "snapshot":
        print(snapshot.take_snapshot(config.db_path))
        return 0
    try:
        with server_lock(config):
            if args.command == "rotate-id":
                db.rotate_mirror_id(config.db_path)
            else:
                _wipe(config)
    except ServiceRunning as e:
        print(e, file=sys.stderr)
        return 1
    return 0
