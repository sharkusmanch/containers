"""The `history` table: one row per op received (and per game of a braked push), and the
questions asked of it: a game's history, the brake's counts and what `revert` would undo.

`old` and `new` are JSON text; NULL means there was no value, which `null` does not. A row keeps
the op's own corrected time in `changed_at`, and the field's rev after it only if it was accepted.
"""
import json
import sqlite3
from datetime import datetime, timedelta

from .normalize import MAX_GAME_KEY_LENGTH, STATE_FIELDS, fold, format_timestamp

RETENTION = timedelta(days=180)
CATEGORY = "category"
_STATE = (*STATE_FIELDS, CATEGORY)
_STATE_SQL = f"field IN ({', '.join('?' for _ in _STATE)})"
ABSENT = object()
# A field "flaps" once this many changes in a row each came from another host than the last.
FLAPPING_CHANGES = 6


def _text(value, limit: int | None = None) -> str | None:
    """A request's string as something SQLite can store; anything else is not kept."""
    if not isinstance(value, str):
        return None
    return value[:limit].encode("utf-8", "backslashreplace").decode("utf-8")


def _json(value) -> str | None:
    if value is ABSENT:
        return None
    try:
        # ASCII escapes keep a lone surrogate storable.
        return json.dumps(value, allow_nan=False, separators=(",", ":"))
    except ValueError:  # NaN and Infinity, which no response could carry
        return json.dumps(repr(value))


def record(db: sqlite3.Connection, *, host: str, received_at: str, result: str, key,
           op_id: str | None = None, field=None, name=None, old=ABSENT, new=ABSENT,
           changed_at: str | None = None, rev: int | None = None, fill: bool = False,
           bulk: bool = False) -> None:
    db.execute(
        "INSERT INTO history (op_id, key, field, name, old, new, host, changed_at, received_at,"
        " result, rev, fill, bulk) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        # The key repeats on every op of its game: cut an oversized one to the longest valid.
        (op_id, _text(key, MAX_GAME_KEY_LENGTH), _text(field), _text(name), _json(old), _json(new),
         host, changed_at, received_at, result, rev, int(fill), int(bulk)))
    if result != "brake":  # a braked push's rows are per game, not ops
        # Counted apart from the rows: pruning must not make a counter fall.
        db.execute("INSERT INTO op_counts (host, result, n) VALUES (?, ?, 1)"
                   " ON CONFLICT (host, result) DO UPDATE SET n = n + 1", (host, result))


def entries(db: sqlite3.Connection, key: str, limit: int) -> list[dict]:
    """One game's history, newest first."""
    rows = db.execute("SELECT * FROM history WHERE key = ? ORDER BY id DESC LIMIT ?",
                      (key, limit))
    out = []
    for r in rows:
        entry = {"op_id": r["op_id"], "field": r["field"]}
        if r["field"] == CATEGORY:
            entry["name"] = r["name"]
        for column in ("old", "new"):
            entry[column] = None if r[column] is None else json.loads(r[column])
        entry.update({c: r[c] for c in ("host", "changed_at", "received_at", "result")})
        out.append(entry)
    return out


def flapping_fields(db: sqlite3.Connection, since: str) -> int:
    """How many fields and category names had `FLAPPING_CHANGES` changes in a row, received at or
    after `since`, each from another host than the one before. A change is an accepted op that
    made a new rev."""
    recent = "result = 'accepted' AND received_at >= ?"
    rows = db.execute(
        # The inner query keeps the walk off fields that cannot qualify: a seed is one host's.
        f"SELECT key, field, name, host, rev FROM history WHERE {recent} AND (key, field) IN"
        f" (SELECT key, field FROM history WHERE {recent} GROUP BY key, field"
        " HAVING count(*) >= ? AND count(DISTINCT host) > 1) ORDER BY id",
        (since, since, FLAPPING_CHANGES))
    last: dict[tuple, tuple] = {}  # field -> (host, rev, length of the alternating run)
    flapping = set()
    for r in rows:
        ident = r["key"], r["field"], None if r["name"] is None else fold(r["name"])
        host, rev, run = last.get(ident, (None, None, 0))
        if r["rev"] == rev:
            continue
        run = run + 1 if r["host"] != host else 1
        last[ident] = r["host"], r["rev"], run
        if run >= FLAPPING_CHANGES:
            flapping.add(ident)
    return len(flapping)


def prune(db: sqlite3.Connection, now: datetime) -> None:
    db.execute("DELETE FROM history WHERE received_at < ?",
               (format_timestamp(now - RETENTION),))


def brake_games(db: sqlite3.Connection, host: str, column: str, since: str) -> int:
    """Distinct games in the host's accepted non-fill, non-bulk state history whose `column`
    (`changed_at` or `received_at`, a literal from the caller) is at or after `since`."""
    return db.execute(
        "SELECT count(DISTINCT key) FROM history WHERE host = ? AND result = 'accepted'"
        f" AND fill = 0 AND bulk = 0 AND {_STATE_SQL} AND {column} >= ?",
        (host, *_STATE, since)).fetchone()[0]


def window_changes(db: sqlite3.Connection, host: str, since: str, until: str) -> list[dict]:
    """Per state field and category name the host changed in the window (by receipt time):
    `old`, the JSON text of the value before its first change (None: there was none), and
    `rev`, the rev its last change made."""
    rows = db.execute(
        "SELECT key, field, name, old, rev FROM history WHERE host = ? AND result = 'accepted'"
        f" AND {_STATE_SQL} AND received_at >= ? AND received_at <= ? ORDER BY id",
        (host, *_STATE, since, until))
    changes: dict[tuple, dict] = {}
    for r in rows:
        ident = r["key"], r["field"], None if r["name"] is None else fold(r["name"])
        change = changes.setdefault(ident, {"key": r["key"], "field": r["field"],
                                            "old": r["old"]})
        change.update(name=r["name"], rev=r["rev"])
    return list(changes.values())
