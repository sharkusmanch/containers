"""The record store: merge rules for ops, the change feed, host bookkeeping.

A push is a list of ops, each one changed field (or one category name) of one game. Every field
has a `rev`, bumped on each accepted change, and an op names the `base_rev` its host last saw.

Merge rules (spec "Merge rules"):
- only keyed games are stored (keyed-plugin allowlist, optional key allowlist), else `scope`.
- metadata needs the `publish` scope and replaces, unless the stored value came from the same
  host with a later time (`older`). An equal value is always accepted, without a new rev.
- state and categories need `state`. `base_rev` equal to the current rev fast-forwards whatever
  the time; anything else is concurrent and the later corrected time wins, a tie keeping the
  stored value. Every accepted op bumps the rev, equal value or not.
- `require_base` refuses (`older`) instead of merging when the field has moved.
- `fill` is accepted only while the field was never written.
- times are server time: `received_at - (sent_at - changed_at)`, or `at_server` as it is,
  neither later than `received_at`.
- an image value must name a blob the store already has (`missing_blob`, retried).
- a result is kept by `op_id` for 30 days and returned again; `missing_blob` is not final.
- a game gets one new global `seq` per push that changes a rev or its `categories_complete`.

One push is one transaction, refused whole if it names another mirror or a cursor past `head`.
"""
import json
import re
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import db
from .config import DEFAULT_KEYED_PLUGINS, ROMM_PLUGIN
from .normalize import (
    ALL_FIELDS,
    IMAGE_FIELDS,
    LIST_FIELDS,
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
MAX_OP_ID_LENGTH = 64
OP_RETENTION = timedelta(days=30)
CATEGORY = "category"
_METADATA = frozenset(METADATA_FIELDS)
_ROMM_GAME_ID = re.compile(r"[0-9]+:[0-9a-f]{40}")


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _same_value(field: str, stored: str, value) -> bool:
    """Equality of metadata values: list items compare case-folded."""
    old = json.loads(stored)
    if field in LIST_FIELDS:
        return [fold(v) for v in old] == [fold(v) for v in value]
    return old == value


def _outcome(op_id, result: str, row=None) -> dict:
    """A per-op result, reporting the field as `row` (its stored row, or None) has it."""
    return {"op_id": op_id, "result": result, "rev": row["rev"] if row else None,
            "changed_at": row["changed_at"] if row else None}


def _parse_push(body: dict) -> tuple[str, datetime, int, bool, list[dict]]:
    """Check the envelope; ValueError for a push no well-formed host sends."""
    mirror_id, cursor = body.get("mirror_id"), body.get("cursor")
    bulk, games = body.get("bulk", False), body.get("games")
    if not isinstance(mirror_id, str):
        raise ValueError("mirror_id must be a string")
    if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
        raise ValueError("cursor must be a non-negative integer")
    if not isinstance(bulk, bool):
        raise ValueError("bulk must be true or false")
    try:
        sent_at = parse_timestamp(body.get("sent_at"))
    except ValueError as e:
        raise ValueError(f"sent_at: {e}") from None
    if not isinstance(games, list):
        raise ValueError("games must be a list")
    for entry in games:
        if (not isinstance(entry, dict) or not isinstance(entry.get("ops", []), list)
                or not all(isinstance(o, dict) for o in entry.get("ops", []))
                or not isinstance(entry.get("categories_complete", False), bool)):
            raise ValueError("each game needs an object with a list of op objects")
    return mirror_id, sent_at, cursor, bulk, games


class _Refused(Exception):
    def __init__(self, result: str):
        self.result = result


def _event_time(op: dict, sent_at: datetime, now: datetime) -> str:
    """When the edit happened, in server time and never in the future."""
    if ("changed_at" in op) == ("at_server" in op):
        raise _Refused("invalid_value")
    try:
        if "at_server" in op:
            at = parse_timestamp(op["at_server"])
        else:
            # The edit's age as the host's own clock measured it, applied to ours.
            at = now - (sent_at - parse_timestamp(op["changed_at"]))
    except (ValueError, OverflowError):
        raise _Refused("invalid_value") from None
    return format_timestamp(min(at, now))


@dataclass
class _Push:
    """What every op of one push shares, plus the seq bookkeeping."""
    host: str
    scopes: frozenset[str]
    now: datetime
    received: str
    sent_at: datetime
    bulk: bool
    seq: int
    bumped: set[str] = dataclass_field(default_factory=set)


class Store:
    def __init__(self, path: str | Path, keyed_plugins: Iterable[str] = DEFAULT_KEYED_PLUGINS,
                 key_allowlist: Iterable[str] | None = None):
        self._db = db.connect(path)
        # One connection, so every use of it (reads included) goes through this lock: a read
        # can never see another thread's half-applied push.
        self._lock = threading.Lock()
        self._keyed_plugins = frozenset(keyed_plugins)
        self._allowlist = None if key_allowlist is None else frozenset(key_allowlist)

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

    def apply_push(self, host: str, scopes: frozenset[str], body: dict,
                   now: datetime) -> tuple[int, dict]:
        """(HTTP status, response body); ValueError for a malformed push."""
        mirror_id, sent_at, cursor, bulk, games = _parse_push(body)
        now = to_utc_ms(now)
        received = format_timestamp(now)
        with self._write():
            own_id, head = self._meta("mirror_id"), self._meta("seq")
            if mirror_id != own_id or cursor > head:
                return 409, {"error": "mirror_mismatch", "mirror_id": own_id}
            self._db.execute("DELETE FROM ops WHERE received_at < ?",
                             (format_timestamp(now - OP_RETENTION),))
            push = _Push(host, scopes, now, received, sent_at, bulk, head)
            results = [self._apply_game(push, entry) for entry in games]
            self._db.execute("UPDATE meta SET value = ? WHERE key = 'seq'", (push.seq,))
            self._touch_host(host, last_push=received)
        return 200, {"mirror_id": own_id, "seq": push.seq, "results": results}

    def _apply_game(self, push: _Push, entry: dict) -> dict:
        key = entry.get("game_key")
        refusal = self._key_refusal(key)
        ops = [self._apply_op(push, key, refusal, op) for op in entry.get("ops", [])]
        if entry.get("categories_complete") and refusal is None and "publish" in push.scopes:
            self._mark_complete(push, key)
        return {"game_key": key if isinstance(key, str) else None, "ops": ops}

    def _key_refusal(self, key) -> str | None:
        if (not isinstance(key, str) or not 0 < len(key) <= MAX_GAME_KEY_LENGTH
                or not is_encodable(key)):
            return "invalid_value"
        plugin, _, game_id = key.partition(":")
        if (plugin not in self._keyed_plugins or not game_id
                or (plugin == ROMM_PLUGIN and not _ROMM_GAME_ID.fullmatch(game_id))
                or not self._allowed(key)):
            return "scope"
        return None

    def _allowed(self, key: str) -> bool:
        return self._allowlist is None or key in self._allowlist

    def _apply_op(self, push: _Push, key, refusal: str | None, op: dict) -> dict:
        op_id = op.get("op_id")
        if (not isinstance(op_id, str) or not 0 < len(op_id) <= MAX_OP_ID_LENGTH
                or not is_encodable(op_id)):
            # Nothing to acknowledge it by, so nothing is applied or stored.
            return _outcome(None, "invalid_value")
        done = self._db.execute("SELECT result_json FROM ops WHERE op_id = ?",
                                (op_id,)).fetchone()
        if done:
            return json.loads(done["result_json"])
        result = _outcome(op_id, refusal) if refusal else self._merge(push, key, op_id, op)
        if result["result"] != "missing_blob":
            self._db.execute(
                "INSERT INTO ops (op_id, host, received_at, result_json) VALUES (?, ?, ?, ?)",
                (op_id, push.host, push.received, json.dumps(result)))
        return result

    def _merge(self, push: _Push, key: str, op_id: str, op: dict) -> dict:
        name = op.get("field")
        if name == CATEGORY:
            label = op.get("name")
            if not isinstance(label, str) or not is_encodable(label) or not label.strip():
                return _outcome(op_id, "invalid_value")
            label = label.strip()
            table, ident = "categories", {"key": key, "name_lc": fold(label)}
        elif isinstance(name, str) and name in ALL_FIELDS:
            table, ident = "fields", {"key": key, "field": name}
        else:
            return _outcome(op_id, "unknown_field")
        row = self._db.execute(
            f"SELECT * FROM {table} WHERE " + " AND ".join(f"{c} = ?" for c in ident),
            tuple(ident.values())).fetchone()
        metadata = name in _METADATA
        try:
            if ("publish" if metadata else "state") not in push.scopes:
                raise _Refused("scope")
            if name == CATEGORY:
                value = op.get("present")
                if not isinstance(value, bool):
                    raise _Refused("invalid_value")
                columns = {"name": label, "present": int(value)}
            else:
                if "value" not in op:
                    raise _Refused("invalid_value")
                try:
                    value = normalize_value(name, op["value"])
                except ValueError:
                    raise _Refused("invalid_value") from None
                columns = {"value": _canonical(value)}
            unchanged = metadata and row is not None and _same_value(name, row["value"], value)
            changed_at, fast_forward = self._decide(push, op, row, metadata, unchanged)
            # Checked last so a value that loses anyway never makes the host re-upload it.
            if name in IMAGE_FIELDS and value is not None and not self._db.execute(
                    "SELECT 1 FROM blobs WHERE sha256 = ?", (value["sha256"],)).fetchone():
                raise _Refused("missing_blob")
        except _Refused as e:
            result = _outcome(op_id, e.result, row)
            if e.result == "older":
                if row is None:
                    result["value"] = None
                elif name == CATEGORY:
                    result["value"] = bool(row["present"])
                else:
                    result["value"] = json.loads(row["value"])
            return result

        # A fast-forward (and a republished value) never moves the stored time backwards.
        if row is not None and (fast_forward or unchanged):
            changed_at = max(changed_at, row["changed_at"])
        columns.update(changed_at=changed_at, received_at=push.received, source_host=push.host)
        if unchanged:
            # Not news: same value, rev, bulk mark and seq.
            del columns["value"]
            rev = row["rev"]
        else:
            rev = row["rev"] + 1 if row else 1
            columns.update(rev=rev, bulk=int(push.bulk))
            self._bump(push, key)
        self._upsert(table, ident, columns, exists=row is not None)
        return {"op_id": op_id, "result": "accepted", "rev": rev, "changed_at": changed_at}

    def _decide(self, push: _Push, op: dict, row, metadata: bool,
                unchanged: bool) -> tuple[str, bool]:
        """(the op's time, whether it fast-forwards), or _Refused if it must not win."""
        base = op.get("base_rev")
        fill, require_base = op.get("fill", False), op.get("require_base", False)
        if ((base is not None and (not isinstance(base, int) or isinstance(base, bool)))
                or not isinstance(fill, bool) or not isinstance(require_base, bool)):
            raise _Refused("invalid_value")
        changed_at = _event_time(op, push.sent_at, push.now)
        if fill and row is not None:
            raise _Refused("fill_present")
        fast_forward = base == (row["rev"] if row else None)
        if require_base and not fast_forward:
            raise _Refused("older")
        if row is not None:
            if metadata:
                # A delayed retry of this host's own earlier edit.
                if (not unchanged and row["source_host"] == push.host
                        and row["changed_at"] > changed_at):
                    raise _Refused("older")
            elif not fast_forward and changed_at <= row["changed_at"]:
                raise _Refused("older")
        return changed_at, fast_forward

    def _upsert(self, table: str, ident: dict, columns: dict, exists: bool) -> None:
        # Table and column names are literals from this module, never from the request.
        if exists:
            self._db.execute(
                f"UPDATE {table} SET " + ", ".join(f"{c} = ?" for c in columns)
                + " WHERE " + " AND ".join(f"{c} = ?" for c in ident),
                (*columns.values(), *ident.values()))
        else:
            row = {**ident, **columns}
            self._db.execute(
                f"INSERT INTO {table} ({', '.join(row)})"
                f" VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))

    def _bump(self, push: _Push, key: str) -> None:
        """Give the record one new seq per push, creating it on its first change."""
        if key in push.bumped:
            return
        push.seq += 1
        push.bumped.add(key)
        self._db.execute("INSERT INTO games (key, seq) VALUES (?, ?)"
                         " ON CONFLICT (key) DO UPDATE SET seq = excluded.seq", (key, push.seq))

    def _mark_complete(self, push: _Push, key: str) -> None:
        row = self._db.execute("SELECT categories_complete FROM games WHERE key = ?",
                               (key,)).fetchone()
        if row and row["categories_complete"]:
            return
        self._bump(push, key)
        self._db.execute("UPDATE games SET categories_complete = 1 WHERE key = ?", (key,))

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
        return {"records": records, "categories_complete_records": complete, "hosts": hosts}
