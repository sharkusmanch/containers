"""The record store: the change feed, records, history reads, blobs and host bookkeeping. The
write path (push, brake, revert) and the merge rules are in ops.py."""
import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import db, history
from .config import (
    DEFAULT_BRAKE_PER_HOUR,
    DEFAULT_BRAKE_PER_PUSH,
    DEFAULT_KEYED_PLUGINS,
)
from .normalize import format_timestamp, is_encodable, name_sort_key
from .ops import PushOps

# The distinct masters the records hold in one image field; uses the fields_by_field index.
IMAGE_SHAS_SQL = ("SELECT DISTINCT json_extract(value, '$.sha256') FROM fields"
                  " WHERE field = ? AND value != 'null'")


class Store(PushOps):
    def __init__(self, path: str | Path, keyed_plugins: Iterable[str] = DEFAULT_KEYED_PLUGINS,
                 key_allowlist: Iterable[str] | None = None,
                 brake_games_per_hour: int = DEFAULT_BRAKE_PER_HOUR,
                 brake_games_per_push: int = DEFAULT_BRAKE_PER_PUSH):
        self._db = db.connect(path)
        # One connection, so every use of it (reads included) goes through this lock: a read
        # can never see another thread's half-applied push.
        self._lock = threading.Lock()
        self._keyed_plugins = frozenset(keyed_plugins)
        self._allowlist = None if key_allowlist is None else frozenset(key_allowlist)
        self._brake_games_per_hour = brake_games_per_hour
        self._brake_games_per_push = brake_games_per_push

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                # A failed COMMIT can leave the transaction open; a failed ROLLBACK must not
                # hide the original error.
                if self._db.in_transaction:
                    try:
                        self._db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise

    @contextmanager
    def _read(self) -> Iterator[None]:
        # A read transaction so multi-query reads (records plus head) see one snapshot.
        with self._lock:
            self._db.execute("BEGIN")
            try:
                yield
            finally:
                self._db.execute("COMMIT")

    # ---- blobs -------------------------------------------------------------------------------

    def add_blob_row(self, sha256: str, size: int, content_type: str,
                     now: datetime | None = None) -> None:
        stamp = format_timestamp(now or datetime.now(UTC))
        with self._write():
            self._db.execute(
                "INSERT INTO blobs (sha256, size, content_type, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (sha256) DO NOTHING",
                (sha256.lower(), size, content_type, stamp))

    def blob_row(self, sha256: str) -> dict | None:
        with self._read():
            row = self._db.execute("SELECT sha256, size, content_type FROM blobs WHERE sha256 = ?",
                                   (sha256.lower(),)).fetchone()
        return dict(row) if row else None

    def image_shas(self, field: str) -> list[str]:
        """The distinct masters the records hold in one image field, for the rendition warm-up."""
        with self._read():
            rows = self._db.execute(IMAGE_SHAS_SQL, (field,)).fetchall()
        return sorted(r[0] for r in rows if isinstance(r[0], str))

    def _allowed(self, key: str) -> bool:
        return self._allowlist is None or key in self._allowlist

    # ---- feed and records --------------------------------------------------------------------

    def _meta(self, key: str):
        return self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()[0]

    def mirror_id(self) -> str:
        with self._read():
            return self._meta("mirror_id")

    @staticmethod
    def _written(row) -> dict:
        return {"rev": row["rev"], "changed_at": row["changed_at"],
                "source_host": row["source_host"], "bulk": bool(row["bulk"])}

    def _record(self, game) -> dict:
        key = game["key"]
        fields = {
            r["field"]: {"value": json.loads(r["value"]), **self._written(r)}
            for r in self._db.execute("SELECT * FROM fields WHERE key = ? ORDER BY field", (key,))
        }
        categories = sorted(
            ({"name": r["name"], "present": bool(r["present"]), **self._written(r)}
             for r in self._db.execute("SELECT * FROM categories WHERE key = ?", (key,))),
            key=lambda c: name_sort_key(c["name"]))
        return {"game_key": key, "seq": game["seq"],
                "categories_complete": bool(game["categories_complete"]),
                "fields": fields, "categories": categories}

    def get(self, key: str) -> dict | None:
        if not self._allowed(key):
            return None
        with self._read():
            game = self._db.execute("SELECT * FROM games WHERE key = ?", (key,)).fetchone()
            return self._record(game) if game else None

    def changes(self, since: int, limit: int) -> dict:
        where, params = "seq > ?", [since]
        if self._allowlist is not None:
            where += " AND key IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sorted(self._allowlist)))
        with self._read():
            games = self._db.execute(f"SELECT * FROM games WHERE {where} ORDER BY seq LIMIT ?",
                                     (*params, limit)).fetchall()
            records = [self._record(g) for g in games]
            head, mirror_id = self._meta("seq"), self._meta("mirror_id")
        if len(records) == limit:
            following = records[-1]["seq"]
        else:
            # Nothing more to send, including past records the allowlist hides.
            following = max(since, head)
        return {"mirror_id": mirror_id, "records": records, "next": following, "head": head}

    # ---- history -------------------------------------------------------------------------------

    def history(self, key: str, limit: int) -> list[dict]:
        if not self._allowed(key):
            return []
        with self._read():
            return history.entries(self._db, key, limit)

    def prune_history(self, now: datetime) -> None:
        with self._write():
            history.prune(self._db, now)

    # ---- metrics -------------------------------------------------------------------------------

    def metrics(self, flapping_since: str) -> dict:
        """Everything `/metrics` reports from the database, as of one moment."""
        with self._read():
            records = self._db.execute("SELECT count(*) FROM games").fetchone()[0]
            blob_bytes = self._db.execute("SELECT coalesce(sum(size), 0) FROM blobs").fetchone()[0]
            hosts = {r["host"]: dict(r) for r in self._db.execute(
                "SELECT host, last_push, last_pull, report, brake_trips FROM hosts")}
            ops = [tuple(r) for r in self._db.execute(
                "SELECT host, result, n FROM op_counts ORDER BY host, result")]
            flapping = history.flapping_fields(self._db, flapping_since)
        return {"records": records, "blob_bytes": blob_bytes, "hosts": hosts, "ops": ops,
                "flapping_fields": flapping}

    # ---- hosts -------------------------------------------------------------------------------

    def _touch_host(self, host: str, **columns) -> None:
        names = list(columns)
        self._db.execute(
            f"INSERT INTO hosts (host, {', '.join(names)})"
            f" VALUES (?, {', '.join('?' for _ in names)}) ON CONFLICT (host) DO UPDATE SET "
            + ", ".join(f"{n} = excluded.{n}" for n in names),
            (host, *columns.values()))

    def record_pull(self, host: str, since: int, now: datetime | None = None) -> None:
        """Called only for tokens with the `state` scope, so read-only agents are no host."""
        with self._write():
            self._touch_host(host, last_pull=format_timestamp(now or datetime.now(UTC)),
                             last_pull_seq=since)

    def save_report(self, host: str, body, now: datetime | None = None) -> None:
        """Store a host's report verbatim: raw JSON text/bytes as given, anything else dumped.

        Raises ValueError for text SQLite cannot store (invalid UTF-8, lone surrogates).
        """
        if isinstance(body, bytes):
            body = body.decode()  # UnicodeDecodeError is a ValueError
        # A dumped body escapes non-ASCII, so a lone surrogate in it is stored as \ud800.
        text = body if isinstance(body, str) else json.dumps(body)
        if not is_encodable(text):
            raise ValueError("report text is not valid UTF-8")
        with self._write():
            self._touch_host(host, report=text,
                             report_at=format_timestamp(now or datetime.now(UTC)))

    def status(self) -> dict:
        with self._read():
            records, complete = self._db.execute(
                "SELECT count(*), coalesce(sum(categories_complete), 0) FROM games").fetchone()
            rows = self._db.execute(
                "SELECT host, last_push, last_pull, last_pull_seq, report, report_at, brake_trips"
                " FROM hosts ORDER BY host").fetchall()
        hosts = {}
        for r in rows:
            report = r["report"]
            if report is not None:
                try:
                    report = json.loads(report)
                except ValueError:
                    pass  # stored verbatim; hand back the text
            hosts[r["host"]] = {"last_push": r["last_push"], "last_pull": r["last_pull"],
                                "last_pull_seq": r["last_pull_seq"], "report": report,
                                "report_at": r["report_at"], "brake_trips": r["brake_trips"]}
        return {"records": records, "categories_complete_records": complete, "hosts": hosts}
