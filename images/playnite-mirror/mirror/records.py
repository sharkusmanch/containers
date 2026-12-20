"""The record store: merge rules for pushes, the change feed, host bookkeeping.

Merge rules (spec "Service"):
- metadata fields need the `publish` scope; a publisher's value replaces the stored one whatever
  its `changed_at`. State fields need `state` and merge per field, last writer wins on
  `changed_at`, equal times going to the later received write.
- a `changed_at` more than 5 minutes ahead of the server is clamped to the server time.
- `fill: true` is accepted only while the field is not explicit (never set); every accepted value
  sets `explicit`.
- categories merge per element (case-insensitive name, latest spelling kept), last writer wins.
- an image value must name a blob the store already has.
- a game with at least one changed field or category gets one new global `seq` per push; a push
  that changes nothing moves nothing.

A value that wins but equals what is stored is acknowledged as accepted and its `changed_at` is
kept (so later older writes still lose), but it is not a change: no seq bump, no feed entry.
"""
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import db
from .normalize import (
    ALL_FIELDS,
    IMAGE_FIELDS,
    METADATA_FIELDS,
    fold,
    format_timestamp,
    is_encodable,
    name_sort_key,
    normalize_value,
    parse_timestamp,
    to_utc_ms,
)

MAX_GAME_KEY_LENGTH = 512
FUTURE_ALLOWANCE = timedelta(minutes=5)
_METADATA = frozenset(METADATA_FIELDS)


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class _Ignored(Exception):
    def __init__(self, reason: str):
        self.reason = reason


class Store:
    def __init__(self, path: str | Path):
        self._db = db.connect(path)
        # One connection, so every use of it (reads included) goes through this lock: a read
        # can never see another thread's half-applied push.
        self._lock = threading.Lock()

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

    # ---- push --------------------------------------------------------------------------------

    def apply_push(self, host: str, scopes: frozenset[str], games: list[dict],
                   now: datetime) -> dict:
        if not isinstance(games, list):
            raise ValueError("games must be a list")
        now = to_utc_ms(now)
        received = format_timestamp(now)
        with self._write():
            seq = self._head()
            bumped: set[str] = set()
            results = []
            for entry in games:
                result, writes, changed = self._plan_game(host, scopes, entry, now)
                results.append(result)
                if not writes:
                    continue
                key = result["game_key"]
                if changed and key not in bumped:
                    seq += 1
                    bumped.add(key)
                    self._db.execute(
                        "INSERT INTO games (game_key, seq, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?) ON CONFLICT (game_key) DO UPDATE"
                        " SET seq = excluded.seq, updated_at = excluded.updated_at",
                        (key, seq, received, received))
                for write in writes:
                    write(key, host, received)
            self._db.execute("UPDATE meta SET value = ? WHERE key = 'seq'", (seq,))
            self._touch_host(host, last_push=received)
        return {"seq": seq, "results": results}

    def _plan_game(self, host, scopes, entry, now):
        """Decide every field of one entry. Returns (result, writes, changed)."""
        key = entry.get("game_key") if isinstance(entry, dict) else None
        result = {"game_key": key, "accepted": [], "ignored": {}}
        if (not isinstance(key, str) or not 0 < len(key) <= MAX_GAME_KEY_LENGTH
                or not is_encodable(key)):
            result["ignored"]["game_key"] = "invalid_value"
            return result, [], False
        fields = entry.get("fields")
        if fields is None:
            fields = {}
        elif not isinstance(fields, dict):
            result["ignored"]["fields"] = "invalid_value"
            return result, [], False
        writes, changed = [], False
        for name, spec in fields.items():
            try:
                write, is_change = self._plan_field(key, name, spec, scopes, now)
            except _Ignored as e:
                result["ignored"][name] = e.reason
                continue
            result["accepted"].append(name)
            writes.append(write)
            changed |= is_change
        if entry.get("categories") is not None:
            try:
                cat_writes, is_change = self._plan_categories(key, entry["categories"], scopes,
                                                              now)
            except _Ignored as e:
                result["ignored"]["categories"] = e.reason
            else:
                if cat_writes:
                    result["accepted"].append("categories")
                    writes.extend(cat_writes)
                    changed |= is_change
        return result, writes, changed

    @staticmethod
    def _clamped(raw, now: datetime) -> datetime:
        try:
            at = parse_timestamp(raw)
        except ValueError:
            raise _Ignored("invalid_value") from None
        return now if at > now + FUTURE_ALLOWANCE else at

    def _plan_field(self, key, name, spec, scopes, now):
        if name not in ALL_FIELDS:
            raise _Ignored("unknown_field")
        metadata = name in _METADATA
        if ("publish" if metadata else "state") not in scopes:
            raise _Ignored("scope")
        if not isinstance(spec, dict) or "value" not in spec:
            raise _Ignored("invalid_value")
        fill = spec.get("fill", False)
        if not isinstance(fill, bool):
            raise _Ignored("invalid_value")
        try:
            value = normalize_value(name, spec["value"])
        except ValueError:
            raise _Ignored("invalid_value") from None
        changed_at = format_timestamp(self._clamped(spec.get("changed_at"), now))
        row = self._db.execute(
            "SELECT value, changed_at, explicit FROM fields WHERE game_key = ? AND field = ?",
            (key, name)).fetchone()
        if fill and row is not None and row["explicit"]:
            raise _Ignored("fill_explicit")
        # Publisher metadata replaces whatever its time; state is last-writer-wins.
        if not metadata and not fill and row is not None and changed_at < row["changed_at"]:
            raise _Ignored("older")
        # Checked last so a value that loses anyway never makes the host re-upload its image.
        if name in IMAGE_FIELDS and value is not None and not self._db.execute(
                "SELECT 1 FROM blobs WHERE sha256 = ?", (value["sha256"],)).fetchone():
            raise _Ignored("missing_blob")
        stored = _canonical(value)
        is_change = row is None or row["value"] != stored or not row["explicit"]

        def write(game_key, host, received):
            self._db.execute(
                "INSERT INTO fields (game_key, field, value, changed_at, received_at,"
                " source_host, explicit) VALUES (?, ?, ?, ?, ?, ?, 1)"
                " ON CONFLICT (game_key, field) DO UPDATE SET value = excluded.value,"
                " changed_at = excluded.changed_at, received_at = excluded.received_at,"
                " source_host = excluded.source_host, explicit = 1",
                (game_key, name, stored, changed_at, received, host))

        return write, is_change

    def _plan_categories(self, key, spec, scopes, now):
        if "state" not in scopes:
            raise _Ignored("scope")
        if not isinstance(spec, dict):
            raise _Ignored("invalid_value")
        added = [] if spec.get("added") is None else spec["added"]
        removed = [] if spec.get("removed") is None else spec["removed"]
        fill = spec.get("fill", False)
        if (not isinstance(added, list) or not isinstance(removed, list)
                or not all(isinstance(n, str) and is_encodable(n) for n in added + removed)
                or not isinstance(fill, bool)):
            raise _Ignored("invalid_value")
        ops: dict[str, tuple[str, bool]] = {}
        for names, present in ((added, True), (removed, False)):
            for n in names:
                n = n.strip()
                if not n:
                    continue
                k = fold(n)
                if k in ops and ops[k][1] != present:
                    raise _Ignored("invalid_value")  # added and removed at the same time
                ops.setdefault(k, (n, present))
        if not ops:
            return [], False
        changed_at = format_timestamp(self._clamped(spec.get("changed_at"), now))
        writes, is_change, skipped = [], False, None
        for k, (n, present) in ops.items():
            row = self._db.execute(
                "SELECT name, present, changed_at FROM categories"
                " WHERE game_key = ? AND name_key = ?", (key, k)).fetchone()
            if fill and row is not None:
                skipped = "fill_explicit"
                continue
            if not fill and row is not None and changed_at < row["changed_at"]:
                skipped = "older"
                continue
            is_change |= row is None or row["name"] != n or bool(row["present"]) != present
            writes.append(self._category_write(k, n, present, changed_at))
        if not writes:
            raise _Ignored(skipped)
        return writes, is_change

    def _category_write(self, name_key, name, present, changed_at):
        def write(game_key, host, received):
            self._db.execute(
                "INSERT INTO categories (game_key, name_key, name, present, changed_at,"
                " received_at, source_host) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (game_key, name_key) DO UPDATE SET name = excluded.name,"
                " present = excluded.present, changed_at = excluded.changed_at,"
                " received_at = excluded.received_at, source_host = excluded.source_host",
                (game_key, name_key, name, int(present), changed_at, received, host))
        return write

    # ---- feed and records --------------------------------------------------------------------

    def _head(self) -> int:
        return self._db.execute("SELECT value FROM meta WHERE key = 'seq'").fetchone()[0]

    def _record(self, game_key: str, seq: int) -> dict:
        fields = {
            r["field"]: {"value": json.loads(r["value"]), "changed_at": r["changed_at"],
                         "explicit": bool(r["explicit"])}
            for r in self._db.execute(
                "SELECT field, value, changed_at, explicit FROM fields WHERE game_key = ?"
                " ORDER BY field", (game_key,))
        }
        categories = sorted(
            ({"name": r["name"], "present": bool(r["present"]), "changed_at": r["changed_at"]}
             for r in self._db.execute(
                 "SELECT name, present, changed_at FROM categories WHERE game_key = ?",
                 (game_key,))),
            key=lambda c: name_sort_key(c["name"]))
        return {"game_key": game_key, "seq": seq, "fields": fields, "categories": categories}

    def get(self, game_key: str) -> dict | None:
        with self._read():
            row = self._db.execute("SELECT seq FROM games WHERE game_key = ?",
                                   (game_key,)).fetchone()
            return self._record(game_key, row["seq"]) if row else None

    def changes(self, since: int, limit: int) -> dict:
        with self._read():
            rows = self._db.execute(
                "SELECT game_key, seq FROM games WHERE seq > ? ORDER BY seq LIMIT ?",
                (since, limit)).fetchall()
            records = [self._record(r["game_key"], r["seq"]) for r in rows]
            head = self._head()
        return {"records": records, "next": records[-1]["seq"] if records else since,
                "head": head}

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
            records = self._db.execute("SELECT count(*) FROM games").fetchone()[0]
            rows = self._db.execute(
                "SELECT host, last_push, last_pull, last_pull_seq, report, report_at FROM hosts"
                " ORDER BY host").fetchall()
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
                                "report_at": r["report_at"]}
        return {"records": records, "hosts": hosts}
