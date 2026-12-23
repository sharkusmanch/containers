"""The write path: parse a push and merge its ops, one transaction per push, and `revert`,
which writes through the same merge.

Merge rules (spec "Merge rules"):
- only keyed games are stored (keyed-plugin allowlist, optional key allowlist), else `scope`.
- metadata needs the `publish` scope and replaces. An op that is not a fast-forward is `older`
  if the stored value came from the same host with a later time. An equal value is always
  accepted and changes nothing, provenance included.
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
- every op received is appended to the history table (history.py), a replayed one excepted.

The brake, for a push not marked `bulk`: counting games with an accepted non-fill state or
category op in this push or in the host's non-bulk history, more than `brake_games_per_hour`
edited within the last hour, or more than `brake_games_per_push` received within it, refuses
the push. It only refuses a push that itself adds to the count.

One push is one transaction, refused whole if it names another mirror, a cursor past `head` or
trips the brake; a braked push leaves only its `brake` history rows and the host's trip count.
"""
import json
import logging
import re
import uuid
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta

from . import history
from .config import REVERT_HOST, ROMM_PLUGIN
from .normalize import (
    ALL_FIELDS,
    IMAGE_FIELDS,
    LIST_FIELDS,
    MAX_GAME_KEY_LENGTH,
    METADATA_FIELDS,
    STATE_FIELDS,
    fold,
    format_timestamp,
    is_encodable,
    normalize_value,
    parse_timestamp,
    to_utc_ms,
)

MAX_OP_ID_LENGTH = 64
OP_RETENTION = timedelta(days=30)
BRAKE_WINDOW = timedelta(hours=1)
CATEGORY = history.CATEGORY
_METADATA = frozenset(METADATA_FIELDS)
_STATE = frozenset({*STATE_FIELDS, CATEGORY})
# What `revert` writes where there was no value before; every other state field gets null. A
# category's is "not in the game".
_STATE_DEFAULTS = {"favorite": False}
_ROMM_GAME_ID = re.compile(r"[0-9]+:[0-9a-f]{40}")
log = logging.getLogger(__name__)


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
        raise ValueError("mirror_id must be a string")  # noqa: TRY004 - ValueError is the 400 contract
    if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
        raise ValueError("cursor must be a non-negative integer")
    if not isinstance(bulk, bool):
        raise ValueError("bulk must be true or false")  # noqa: TRY004 - ValueError is the 400 contract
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


class _Braked(Exception):
    """Rolls the push back."""

    def __init__(self, games: int):
        self.games = games


class _DryRun(Exception):
    """Rolls a revert back once it has been counted."""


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
    # Games this push counts for the brake, and those of them edited within its window.
    counted: set[str] = dataclass_field(default_factory=set)
    recent: set[str] = dataclass_field(default_factory=set)


class PushOps:
    """The write side of the Store, which provides `_db`, `_write`, `_meta`, `_allowed`,
    `_touch_host`, `_keyed_plugins` and the two brake limits."""

    # ---- push --------------------------------------------------------------------------------

    def apply_push(self, host: str, scopes: frozenset[str], body: dict,
                   now: datetime) -> tuple[int, dict]:
        """(HTTP status, response body); ValueError for a malformed push."""
        mirror_id, sent_at, cursor, bulk, games = _parse_push(body)
        now = to_utc_ms(now)
        received = format_timestamp(now)
        try:
            with self._write():
                own_id, head = self._meta("mirror_id"), self._meta("seq")
                if mirror_id != own_id or cursor > head:
                    return 409, {"error": "mirror_mismatch", "mirror_id": own_id}
                self._db.execute("DELETE FROM ops WHERE received_at < ?",
                                 (format_timestamp(now - OP_RETENTION),))
                push = _Push(host, scopes, now, received, sent_at, bulk, head)
                results = [self._apply_game(push, entry) for entry in games]
                if not bulk:
                    self._check_brake(push)
                self._db.execute("UPDATE meta SET value = ? WHERE key = 'seq'", (push.seq,))
                self._touch_host(host, last_push=received)
        except _Braked as braked:
            try:
                self._record_brake(host, sorted(push.counted), received)
            except Exception:  # the host must still hear `brake`, not a 500 it would retry
                log.exception("could not record a brake trip for %s", host)
            return 409, {"error": "brake", "games": braked.games}
        return 200, {"mirror_id": own_id, "seq": push.seq, "results": results}

    def _check_brake(self, push: _Push) -> None:
        """Run after the ops, so "would be accepted" is exactly what the merge did."""
        since = format_timestamp(push.now - BRAKE_WINDOW)
        for pushed, column, limit in (
                (push.recent, "changed_at", self._brake_games_per_hour),
                (push.counted, "received_at", self._brake_games_per_push)):
            if pushed:
                games = history.brake_games(self._db, push.host, column, since)
                if games > limit:
                    raise _Braked(games)

    def _record_brake(self, host: str, keys: list[str], received: str) -> None:
        with self._write():
            for key in keys:
                history.record(self._db, host=host, key=key, received_at=received,
                               result="brake")
            self._db.execute(
                "INSERT INTO hosts (host, brake_trips) VALUES (?, 1)"
                " ON CONFLICT (host) DO UPDATE SET brake_trips = brake_trips + 1", (host,))

    def revert(self, host: str, since: datetime, until: datetime, now: datetime,
               dry_run: bool) -> dict[str, int]:
        """Write back, as `revert`, what each state field and category held before the host's
        first change in the window (its default if it held nothing), unless anything changed it
        after the host's last one."""
        now = to_utc_ms(now)
        received = format_timestamp(now)
        counts = dict.fromkeys(
            ("reverted", "reverted_to_default", "changed_later", "refused"), 0)
        try:
            with self._write():
                push = _Push(REVERT_HOST, frozenset({"state"}), now, received, now, True,
                             self._meta("seq"))
                for change in history.window_changes(
                        self._db, host, format_timestamp(since), format_timestamp(until)):
                    op = {"op_id": str(uuid.uuid4()), "field": change["field"],
                          "base_rev": change["rev"], "require_base": True, "at_server": received}
                    absent = change["old"] is None
                    old = None if absent else json.loads(change["old"])
                    if change["field"] == CATEGORY:
                        op.update(name=change["name"], present=bool(old))
                    else:
                        op["value"] = _STATE_DEFAULTS.get(change["field"]) if absent else old
                    key = change["key"]
                    result = self._apply_op(push, key, self._key_refusal(key), op)["result"]
                    accepted = "reverted_to_default" if absent else "reverted"
                    counts[{"accepted": accepted, "older": "changed_later"}.get(
                        result, "refused")] += 1
                self._db.execute("UPDATE meta SET value = ? WHERE key = 'seq'", (push.seq,))
                if dry_run:
                    raise _DryRun
        except _DryRun:
            pass
        return counts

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

    def _apply_op(self, push: _Push, key, refusal: str | None, op: dict) -> dict:
        op_id = op.get("op_id")
        if (not isinstance(op_id, str) or not 0 < len(op_id) <= MAX_OP_ID_LENGTH
                or not is_encodable(op_id)):
            op_id = None
        else:
            done = self._db.execute("SELECT result_json FROM ops WHERE op_id = ?",
                                    (op_id,)).fetchone()
            if done:
                return json.loads(done["result_json"])
        target = self._find(key, op)
        row = None
        if target and isinstance(key, str) and is_encodable(key):
            table, ident = target
            row = self._db.execute(
                f"SELECT * FROM {table} WHERE " + " AND ".join(f"{c} = ?" for c in ident),
                tuple(ident.values())).fetchone()
        if op_id is None:
            # Nothing to acknowledge it by, so nothing is applied or stored.
            result = _outcome(None, "invalid_value")
        elif refusal or target is None:
            unnamed = "invalid_value" if op.get("field") == CATEGORY else "unknown_field"
            result = _outcome(op_id, refusal or unnamed)
        else:
            result = self._merge(push, key, op_id, op, *target, row)
        if op_id is not None and result["result"] != "missing_blob":
            self._db.execute(
                "INSERT INTO ops (op_id, host, received_at, result_json) VALUES (?, ?, ?, ?)",
                (op_id, push.host, push.received, json.dumps(result)))
        self._log_op(push, key, op, row, result)
        return result

    def _find(self, key, op: dict) -> tuple[str, dict] | None:
        """(table, identifying columns) of what the op names, or None if it names nothing."""
        name = op.get("field")
        if name == CATEGORY:
            label = op.get("name")
            if not isinstance(label, str) or not is_encodable(label) or not label.strip():
                return None
            return "categories", {"key": key, "name_lc": fold(label.strip())}
        if isinstance(name, str) and name in ALL_FIELDS:
            return "fields", {"key": key, "field": name}
        return None

    def _log_op(self, push: _Push, key, op: dict, row, result: dict) -> None:
        """Append the op to history and, if it was accepted state, count it for the brake."""
        name, label = op.get("field"), None
        old = new = history.ABSENT
        if name == CATEGORY:
            label = op.get("name")
            if isinstance(label, str):
                label = label.strip()
            new = op.get("present", history.ABSENT)
            if row is not None:
                old = bool(row["present"])
        else:
            if "value" in op:
                new = op["value"]
                if isinstance(name, str) and name in ALL_FIELDS:
                    try:
                        new = normalize_value(name, new)
                    except ValueError:
                        pass  # keep what was sent
            if row is not None:
                old = json.loads(row["value"])
        try:
            changed_at = _event_time(op, push.sent_at, push.now)
        except _Refused:
            changed_at = None
        accepted = result["result"] == "accepted"
        fill = op.get("fill") is True
        history.record(self._db, host=push.host, received_at=push.received, key=key,
                       op_id=result["op_id"], field=name, name=label, old=old, new=new,
                       changed_at=changed_at, result=result["result"],
                       rev=result["rev"] if accepted else None, fill=fill, bulk=push.bulk)
        if accepted and not fill and name in _STATE:
            push.counted.add(key)
            if changed_at >= format_timestamp(push.now - BRAKE_WINDOW):
                push.recent.add(key)

    def _merge(self, push: _Push, key: str, op_id: str, op: dict, table: str, ident: dict,
               row) -> dict:
        name = op["field"]
        metadata = name in _METADATA
        try:
            if ("publish" if metadata else "state") not in push.scopes:
                raise _Refused("scope")
            if name == CATEGORY:
                value = op.get("present")
                if not isinstance(value, bool):
                    raise _Refused("invalid_value")
                columns = {"name": op["name"].strip(), "present": int(value)}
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

        if unchanged:
            # Not news: the stored field stays as it was written.
            return _outcome(op_id, "accepted", row)
        # A fast-forward never moves the stored time backwards.
        if row is not None and fast_forward:
            changed_at = max(changed_at, row["changed_at"])
        rev = row["rev"] + 1 if row else 1
        columns.update(rev=rev, bulk=int(push.bulk), changed_at=changed_at,
                       received_at=push.received, source_host=push.host)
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
                # A delayed retry of this host's own earlier edit; a fast-forward is a new one.
                if (not unchanged and not fast_forward and row["source_host"] == push.host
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
