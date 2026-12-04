"""Resolve entries to games: by store id, then by title, with review and retry (spec "Resolving entries to
games").

Which entries need work (`resolve_pending`): active entries whose resolution is not pinned and that have no
resolution row, a `pending` one, a `basis` that differs from the entry's current `basis_of`, a flipped ignore
override, or a `next_try_at` that has passed. While a `next_try_at` lies ahead the entry waits unless its
basis changed. Entries with fewer failed attempts go first, so one that keeps failing queues behind the rest.
A pinned resolution is never recomputed, and ingest never touches it.

Ingest (`mark_changed`, in its transaction) makes a new or re-titled entry `pending`. An entry that is not
resolved to an IGDB game and has a title always points at a provisional game of its own (pending, in review,
local), so it stays queryable by its own title; an untitled or ignored one has no game.

For one entry (`resolve_one`):

1. An ignored entry is skipped: no IGDB call; its resolution is marked `ignored` so it is not revisited
   until the override or the basis changes.
2. Id lookup when `ids_for` gives ids: `by_external`, then the game record itself (`games`). An id IGDB has
   no named record for counts as a miss (a stub is never resolved to), and so does a store id IGDB maps to
   more than one game (`by_external` leaves it out). Hit: `resolved`, method
   `id:<store>`, confidence 1.0. A DLC-type game resolved by id, or a bundle whose contents are all DLC,
   makes the entry's effective kind `dlc` (`EFFECTIVE_KIND`); the entry's own `kind` column is not changed.
3. Title: try an exact manual alias on a canonical game. Match it against the known canonical games
   to account for rivals that share its signature. A blocked or competing manual alias goes to review.
   Without a manual alias, run `search(effective title)`;
   the named results and each one's
   `same_identity` family already known locally (stubs excluded by `candidates`) go to `match_title`.
   `match` resolves (method `title`, with the rule and confidence) unless the game is a DLC type, which goes
   to review; `uncertain` goes to `needs_review` with the candidates; `none` goes `local`. An entry in
   review or local gets a provisional game of its own, so it stays queryable by its own title. `local` is
   tried again after `LOCAL_RETRY` (31 days, past the IGDB cache's 30: a game may be added); `needs_review` waits for
   a person.
4. A resolved bundle gets its contents (`bundle_contents` → `add_bundle_contents`). A bundle reached by title
   whose contents are DLC only goes to review instead, its contents unlinked: resolved, it would make the entry
   `dlc` and hide an owned game on the strength of a title guess. By id it resolves as above.
5. No title and no id hit: the entry stays `pending` and waits `UNTITLED_RETRY` (a title arriving changes
   its basis, which ends the wait at once).

An `IgdbError` at any stage leaves the entry `pending` (attempts + 1, `next_try_at = now + retry_after`, its
provisional game): an outage never sends an entry to review or local. A transient error (outage, rate limit,
token) stops the batch; a non-transient one (IGDB rejected that query, ruling I11) defers only that entry and
the batch goes on, and its wait doubles with each attempt up to `MAX_BACKOFF` (7 days). Any other exception while resolving one entry is logged (its type only) and that entry
waits `ERROR_RETRY` the same way, so one entry that cannot be handled never blocks the rest; a database
error (`sqlite3.Error`) is not the entry's fault and ends the pass without touching it. Network calls run
outside any write transaction; each entry's writes are short `BEGIN IMMEDIATE` transactions. The worker's
stop event is checked between entries.

After the entries, leftover budget back-fills stub games (`stub_igdb_ids`). An id IGDB does not return (or
a rejected request for it) stays a stub, stamped with the time, and is asked for again after `STUB_RETRY`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .games import (BUNDLE_LINKS, DLC_SQL, DLC_TYPES, STUB_WHERE, add_bundle_contents, candidates, game_child_sql,
                    is_stub, provisional_game, record_type, same_identities, stub_igdb_ids, upsert_igdb_game)
from .igdb import IgdbError
from .match.rules import match_title
from .normalize import norm
from .readiness import EFFECTIVE_TITLE
from .timeutil import fmt_ts

log = logging.getLogger("gamelib.resolve")

BUSY_DELAY = 30.0  # seconds between passes while entries are still waiting
IDLE_DELAY = 300.0  # seconds between passes when nothing is left (and after a crashed pass)
UNTITLED_RETRY = timedelta(days=1)
STUB_RETRY = timedelta(days=1)
ERROR_RETRY = timedelta(hours=1)  # an entry whose resolution raised something other than IgdbError
LOCAL_RETRY = timedelta(days=31)  # past the IGDB cache's 30 days, so the retry is not answered from the cache
MAX_BACKOFF = timedelta(days=7)  # longest wait for an entry whose query IGDB keeps rejecting
COUNT_KEYS = ("resolved", "needs_review", "local", "deferred", "waiting", "failed", "skipped", "stubs_filled")

# source -> (IGDB external_game_source ids, store name for the method)
_LOOKUP: dict[str, tuple[tuple[int, ...], str]] = {
    "steam": ((1,), "steam"),
    "steam-wishlist": ((1,), "steam"),
    "xbox-microsoft": ((11, 54), "microsoft"),
    "xbox-wishlist": ((11, 54), "microsoft"),
}
_COUNT_OF = {"resolved": "resolved", "needs_review": "needs_review", "local": "local", "pending": "waiting"}

# A bundle `g` whose known contents are all DLC (ruling I12): a linked child that is a DLC type now, and no
# linked child that is a game now (either link kind, judged by the child's current type). A bundle whose
# contents were not fetched has no links and is not DLC-only.
DLC_ONLY_BUNDLE = (
    "g.game_type = 'bundle' AND EXISTS (SELECT 1 FROM relation x JOIN game xc ON xc.id = x.other_id "
    f"WHERE x.game_id = g.id AND x.kind IN {BUNDLE_LINKS} AND xc.game_type IN ({DLC_SQL})) "
    "AND NOT EXISTS (SELECT 1 FROM relation x JOIN game xc ON xc.id = x.other_id "
    f"WHERE x.game_id = g.id AND x.kind IN {BUNDLE_LINKS} AND {game_child_sql('xc')})")

# An entry's kind after resolution. Needs `entry e`, `LEFT JOIN resolution r` and `LEFT JOIN game g ON
# g.id = r.game_id`. Only a resolved entry takes its game's DLC type (by title a DLC type goes to review), or
# the DLC kind of a bundle whose contents are all DLC; a mixed bundle stays a game.
EFFECTIVE_KIND = (f"CASE WHEN r.state = 'resolved' AND (g.game_type IN ({DLC_SQL}) OR ({DLC_ONLY_BUNDLE})) "
                  "THEN 'dlc' ELSE e.kind END")

_ENTRY_SQL = f"""
SELECT e.source_id, e.source_key, e.fields, e.gone_at, {EFFECTIVE_TITLE} AS title, COALESCE(o.ignored, 0) AS ignored,
       r.source_id IS NOT NULL AS has_row, r.state, r.basis, r.next_try_at, COALESCE(r.pinned, 0) AS pinned,
       COALESCE(r.attempts, 0) AS attempts
FROM entry e
LEFT JOIN entry_override o ON o.source_id = e.source_id AND o.source_key = e.source_key
LEFT JOIN resolution r ON r.source_id = e.source_id AND r.source_key = e.source_key
"""


def _field_uid(source_id: str, fields: dict) -> str | None:
    """A lookup id carried in the entry's fields (not its key): the Steam appid."""
    if source_id != "steam-wishlist":
        return None
    appid = fields.get("appid")
    if isinstance(appid, int) and not isinstance(appid, bool):
        return str(appid)
    if isinstance(appid, str) and appid.strip().isdigit():
        return appid.strip()
    return None


def ids_for(source_id: str, key: str, fields: dict) -> tuple[tuple[int, ...], str] | None:
    """(IGDB external_game_source ids, uid) to look the entry up by, or None (TA rows carry no store id)."""
    lookup = _LOOKUP.get(source_id)
    if lookup is None:
        return None
    uid = _field_uid(source_id, fields) if source_id == "steam-wishlist" else (key or None)
    return (lookup[0], uid) if uid else None


def basis_of(source_id: str, title: str, fields: dict) -> str:
    """sha256 hex of what a resolution depends on: the normalised effective title (`norm`, or the trimmed,
    case-folded title when `norm` leaves nothing, as the title list does), the source's IGDB external
    sources, and a lookup id carried in the fields (the Steam wishlist app ID). An entry's key is its
    identity and never changes, so key-based ids are excluded."""
    title = title or ""
    lookup = _LOOKUP.get(source_id)
    payload = {"title": norm(title) or title.strip().casefold(),
               "sources": list(lookup[0]) if lookup else [],
               "uid": _field_uid(source_id, fields)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _own_game(conn, source_id: str, key: str, title: str, now: datetime) -> int | None:
    """The entry's provisional game (created or re-titled), or None for an untitled entry."""
    return provisional_game(conn, source_id, key, title, now) if title and title.strip() else None


def _follow_title(conn, source_id: str, key: str, row, now: datetime) -> None:
    """Refresh the display name and source alias when this entry still points to its own provisional game."""
    if row["ignored"] or not row["title"].strip():
        return
    held = conn.execute("SELECT 1 FROM resolution r JOIN game g ON g.id = r.game_id WHERE r.source_id = ? "
                        "AND r.source_key = ? AND g.provisional_source = r.source_id AND g.provisional_key = "
                        "r.source_key AND g.name <> ?", (source_id, key, row["title"])).fetchone()
    if held is not None:
        provisional_game(conn, source_id, key, row["title"], now)


def mark_changed(conn, source_id: str, key: str, now: datetime) -> None:
    """Make the entry's resolution `pending`, pointing at its provisional game (none when the entry is
    untitled or ignored), when it has none or its basis changed; a pinned one keeps its decision (a
    pinned `local` entry's provisional game takes the new title, `_follow_title`). Runs in the caller's
    transaction (ingest's); no network."""
    row = conn.execute(_ENTRY_SQL + " WHERE e.source_id = ? AND e.source_key = ?", (source_id, key)).fetchone()
    basis = basis_of(source_id, row["title"], json.loads(row["fields"]))
    if row["has_row"] and row["pinned"]:
        _follow_title(conn, source_id, key, row, now)
        return
    if row["has_row"] and row["basis"] == basis:
        if source_id == "manual":  # a casing or punctuation edit keeps the basis
            _follow_title(conn, source_id, key, row, now)
        return
    # an ignored entry gets no game: the resolver would orphan it, and a title lookup would find the entry
    game_id = None if row["ignored"] else _own_game(conn, source_id, key, row["title"], now)
    conn.execute(
        "INSERT INTO resolution (source_id, source_key, game_id, state, basis) VALUES (?, ?, ?, 'pending', ?) "
        "ON CONFLICT(source_id, source_key) DO UPDATE SET state = 'pending', basis = excluded.basis, "
        "game_id = excluded.game_id, method = NULL, confidence = NULL, rule = NULL, candidates = '[]', "
        "attempts = 0, next_try_at = NULL, resolved_at = NULL WHERE resolution.pinned = 0",
        (source_id, key, game_id, basis))


def mark_missing(conn, now: datetime) -> int:
    """`mark_changed` for every present entry that has no resolution row, in one `BEGIN IMMEDIATE`: entries
    delivered before the upgrade to schema 2, or by v0.1.x after a rollback, which never went through the
    resolver-aware ingest. They become `pending` on their provisional game, so `/v1/match` finds them under their
    own title before the resolver reaches them. Run at start-up; returns how many it marked (0 the next time)."""
    with _transaction(conn):
        keys = conn.execute("SELECT e.source_id, e.source_key FROM entry e LEFT JOIN resolution r "
                            "ON r.source_id = e.source_id AND r.source_key = e.source_key "
                            "WHERE e.gone_at IS NULL AND r.source_id IS NULL").fetchall()
        for source_id, key in keys:
            mark_changed(conn, source_id, key, now)
    return len(keys)


def effective_kind(conn, source_id: str, key: str) -> str:
    return conn.execute(
        f"SELECT {EFFECTIVE_KIND} FROM entry e "
        "LEFT JOIN resolution r ON r.source_id = e.source_id AND r.source_key = e.source_key "
        "LEFT JOIN game g ON g.id = r.game_id WHERE e.source_id = ? AND e.source_key = ?",
        (source_id, key)).fetchone()[0]


@contextmanager
def _transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


@dataclass(frozen=True)
class _Decision:
    state: str  # resolved, needs_review, local
    game_id: int | None  # the IGDB game when resolved
    method: str
    confidence: float | None
    rule: str | None
    candidates: tuple[dict, ...]


def _upsert_named(conn, records: list[dict], now: datetime) -> list[int]:
    """Upsert the records that carry an id and a name; a nameless one would only be a stub."""
    named = [r for r in records if isinstance(r.get("id"), int) and r.get("name")]
    if not named:
        return []
    with _transaction(conn):
        return [upsert_igdb_game(conn, r, now) for r in named]


def _by_id(conn, igdb, source_id: str, ids: tuple[tuple[int, ...], str], now: datetime) -> _Decision | None:
    source_ids, uid = ids
    igdb_id = igdb.by_external(source_ids, [uid]).get(uid)
    if igdb_id is None:
        return None
    records = [r for r in igdb.games([igdb_id]) if r.get("id") == igdb_id and r.get("name")]
    if not records:  # unknown to IGDB, or nameless: never resolve to a stub
        return None
    (gid,) = _upsert_named(conn, records[:1], now)
    return _Decision("resolved", gid, f"id:{_LOOKUP[source_id][1]}", 1.0, None, ())


def _by_manual_alias(conn, title: str) -> _Decision | None:
    spelling = norm(title)
    rows = conn.execute(
        f"SELECT g.id, g.name, (g.game_type IN ({DLC_SQL}) OR ({DLC_ONLY_BUNDLE})) AS dlc "
        "FROM alias a JOIN game g ON g.id = a.game_id "
        "WHERE a.alias_norm = ? AND a.kind = 'manual' AND g.igdb_id IS NOT NULL AND g.name <> ''",
        (spelling,)).fetchall()
    if not rows:
        return None
    manual = {r["id"]: r for r in rows}
    canonical = [r[0] for r in conn.execute("SELECT id FROM game WHERE igdb_id IS NOT NULL AND name <> ''")]
    result = match_title(title, candidates(conn, game_ids=canonical))
    game = manual.get(result.game_id)
    if result.outcome == "match" and result.rule == "exact-alias" and game is not None and not game["dlc"]:
        return _Decision("resolved", result.game_id, "alias", result.confidence, result.rule, result.candidates)

    listed = {candidate["game_id"]: candidate for candidate in result.candidates}
    for gid, target in manual.items():
        listed.setdefault(gid, {"game_id": gid, "name": target["name"], "confidence": None, "rule": "manual-alias"})
    return _Decision("needs_review", None, "alias", result.confidence, "manual-alias", tuple(listed.values()))


def _by_title(conn, igdb, title: str, now: datetime) -> _Decision:
    pool = same_identities(conn, _upsert_named(conn, igdb.search(title), now))
    result = match_title(title, candidates(conn, game_ids=pool) if pool else [])
    listed = tuple(result.candidates)
    if result.outcome == "match":
        g = conn.execute("SELECT name, igdb_id, game_type FROM game WHERE id = ?", (result.game_id,)).fetchone()
        if g is not None and not is_stub(g) and g["igdb_id"] is not None and g["game_type"] not in DLC_TYPES:
            return _Decision("resolved", result.game_id, "title", result.confidence, result.rule, listed)
        return _Decision("needs_review", None, "title", result.confidence, result.rule, listed)
    if result.outcome == "uncertain":
        return _Decision("needs_review", None, "title", result.confidence, result.rule, listed)
    return _Decision("local", None, "title", None, None, listed)


def _write(conn, source_id: str, key: str, basis: str, *, state: str, game_id=None, method=None,
           confidence=None, rule=None, candidates=(), attempts_add: int | None = None, next_try_at=None,
           resolved_at=None) -> None:
    """Upsert the resolution row; `attempts_add` None resets attempts to 0, else adds to them."""
    attempts = "0" if attempts_add is None else f"resolution.attempts + {int(attempts_add)}"
    conn.execute(
        "INSERT INTO resolution (source_id, source_key, game_id, state, method, confidence, rule, candidates, "
        "basis, attempts, next_try_at, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id, source_key) DO UPDATE SET game_id = excluded.game_id, state = excluded.state, "
        "method = excluded.method, confidence = excluded.confidence, rule = excluded.rule, "
        f"candidates = excluded.candidates, basis = excluded.basis, attempts = {attempts}, "
        "next_try_at = excluded.next_try_at, resolved_at = excluded.resolved_at",
        (source_id, key, game_id, state, method, confidence, rule, json.dumps(list(candidates)), basis,
         attempts_add or 0, next_try_at, resolved_at))


def _held(conn, source_id: str, key: str):
    return conn.execute(_ENTRY_SQL + " WHERE e.source_id = ? AND e.source_key = ?", (source_id, key)).fetchone()


def _superseded(row, basis: str, *, ignored: bool = False) -> str | None:
    """Keep a decision, removal or entry change made while the resolver was working."""
    if row is None or row["gone_at"] is not None:
        return "gone"
    if row["pinned"]:
        return row["state"]
    current = basis_of(row["source_id"], row["title"], json.loads(row["fields"]))
    if current != basis or bool(row["ignored"]) != ignored:
        return "pending"
    return None


def _wait(conn, source_id: str, key: str, basis: str, wait: timedelta, failed: bool,
          now: datetime, back_off: bool = False) -> str:
    """Leave the entry pending for `wait`, on its provisional game (a pin that landed meanwhile wins).
    `failed` counts an attempt; `back_off` (a rejected query) doubles the wait per attempt, counting this
    one: `min(wait * 2**(attempts - 1), MAX_BACKOFF)`."""
    with _transaction(conn):
        held = _held(conn, source_id, key)
        if superseded := _superseded(held, basis):
            return superseded
        if back_off:
            attempts = held["attempts"] + 1
            wait = min(wait * 2 ** min(attempts - 1, 32), MAX_BACKOFF)
        _write(conn, source_id, key, basis, state="pending", game_id=_own_game(conn, source_id, key, held["title"], now),
               attempts_add=1 if failed else 0, next_try_at=fmt_ts(now + wait))
    return "pending"


def _commit(conn, source_id: str, key: str, basis: str, d: _Decision, children, now) -> str:
    with _transaction(conn):
        held = _held(conn, source_id, key)
        if superseded := _superseded(held, basis):
            return superseded
        game_id = d.game_id
        if children is not None:
            add_bundle_contents(conn, game_id, children, now)
        if d.state != "resolved":
            game_id = provisional_game(conn, source_id, key, held["title"], now)
        _write(conn, source_id, key, basis, state=d.state, game_id=game_id, method=d.method,
               confidence=d.confidence, rule=d.rule, candidates=d.candidates, resolved_at=fmt_ts(now),
               next_try_at=fmt_ts(now + LOCAL_RETRY) if d.state == "local" else None)
    return d.state


def _dlc_only(children: list[dict]) -> bool:
    """Bundle contents with a DLC-type child and no game child: what `add_bundle_contents` would link so that
    `DLC_ONLY_BUNDLE` holds (a child's type as `record_type` reads it; a nested bundle is neither)."""
    types = {record_type(c) for c in children}
    return bool(types & DLC_TYPES) and not (types - DLC_TYPES - {"bundle"})


def _resolve(conn, igdb, row, now: datetime) -> str:
    source_id, key, title = row["source_id"], row["source_key"], row["title"]
    fields = json.loads(row["fields"])
    basis = basis_of(source_id, title, fields)
    if row["ignored"]:
        with _transaction(conn):
            held = _held(conn, source_id, key)
            if superseded := _superseded(held, basis, ignored=True):
                return superseded
            _write(conn, source_id, key, basis, state="ignored", method="override", resolved_at=fmt_ts(now))
        return "ignored"
    try:
        decision = None
        ids = ids_for(source_id, key, fields)
        if ids is not None:
            decision = _by_id(conn, igdb, source_id, ids, now)
        if decision is None:
            if not title.strip():
                return _wait(conn, source_id, key, basis, UNTITLED_RETRY, failed=False, now=now)
            decision = _by_manual_alias(conn, title) or _by_title(conn, igdb, title, now)
        children = None
        if decision.state == "resolved":
            g = conn.execute("SELECT igdb_id, game_type FROM game WHERE id = ?", (decision.game_id,)).fetchone()
            if g["game_type"] == "bundle":
                children = igdb.bundle_contents(g["igdb_id"])
                if decision.method in ("title", "alias") and _dlc_only(children):
                    decision, children = replace(decision, state="needs_review", game_id=None), None
    except IgdbError as e:
        _wait(conn, source_id, key, basis, timedelta(seconds=e.retry_after), failed=True, now=now,
              back_off=not e.transient)
        raise
    return _commit(conn, source_id, key, basis, decision, children, now)


def resolve_one(conn, igdb, source_id: str, key: str, now: datetime) -> str:
    """Resolve one entry now and return its new state (`resolved`, `needs_review`, `local`, `ignored`, or
    `pending` when it has no title to search). A pinned resolution is returned as it is. An `IgdbError` is
    recorded on the entry (pending, attempts + 1, `next_try_at`) and raised."""
    row = conn.execute(_ENTRY_SQL + " WHERE e.source_id = ? AND e.source_key = ?", (source_id, key)).fetchone()
    if row is None:
        raise KeyError(f"{source_id}/{key}")
    if row["pinned"]:
        return row["state"]
    return _resolve(conn, igdb, row, now)


def _needs_work(row, now_s: str) -> bool:
    if not row["has_row"]:
        return True
    if bool(row["ignored"]) != (row["state"] == "ignored"):
        return True
    if row["ignored"]:
        return False
    changed = row["basis"] != basis_of(row["source_id"], row["title"], json.loads(row["fields"]))
    if row["next_try_at"] is not None and row["next_try_at"] > now_s:
        return changed  # waiting out an outage or a missing title; a real change ends the wait
    return changed or row["state"] == "pending" or row["next_try_at"] is not None


def _back_fill(conn, igdb, now: datetime, limit: int) -> int:
    """Fetch up to `limit` stub games. An id IGDB does not return, or all of them when IGDB rejects the
    request (non-transient), stays a stub stamped with `now` and waits STUB_RETRY; a transient error is
    raised and changes nothing."""
    ids = stub_igdb_ids(conn, limit, older_than=now - STUB_RETRY)
    if not ids:
        return 0
    try:
        records = {r["id"]: r for r in igdb.games(ids) if isinstance(r.get("id"), int) and r.get("name")}
    except IgdbError as e:
        if e.transient:
            raise
        log.warning("IGDB rejected a stub request; those stubs wait %s", STUB_RETRY)
        records = {}
    with _transaction(conn):
        for igdb_id in ids:
            if igdb_id in records:
                upsert_igdb_game(conn, records[igdb_id], now)
            else:  # still a stub (STUB_WHERE does not look at updated_at); asked again after STUB_RETRY
                conn.execute(f"UPDATE game SET updated_at = ? WHERE igdb_id = ? AND {STUB_WHERE}",
                             (fmt_ts(now), igdb_id))
    return sum(1 for i in ids if i in records)


@dataclass(frozen=True)
class _Pass:
    counts: dict[str, int]
    retry_after: float | None  # set when IGDB failed transiently
    more: bool  # entries or due stubs still wait for a pass


def _pass(conn, igdb, now: datetime, budget: int, stop: threading.Event | None = None) -> _Pass:
    def stopped() -> bool:
        return stop is not None and stop.is_set()

    counts = dict.fromkeys(COUNT_KEYS, 0)
    now_s = fmt_ts(now)
    rows = [r for r in conn.execute(_ENTRY_SQL + " WHERE e.gone_at IS NULL AND COALESCE(r.pinned, 0) = 0 "
                                    "ORDER BY COALESCE(r.attempts, 0), e.first_seen, e.source_id, e.source_key"
                                    ).fetchall()
            if _needs_work(r, now_s)]
    work = [r for r in rows if not r["ignored"]]
    for r in rows:
        if r["ignored"]:
            if stopped():
                return _Pass(counts, None, True)
            _resolve(conn, igdb, r, now)
            counts["skipped"] += 1
    for r in work[:budget]:
        if stopped():
            return _Pass(counts, None, True)
        try:
            state = _resolve(conn, igdb, r, now)
        except IgdbError as e:  # the entry is already deferred (pending, attempts + 1, next_try_at)
            counts["deferred"] += 1
            if e.transient:
                log.info("IGDB unavailable, resolver waits %s s", e.retry_after)
                return _Pass(counts, e.retry_after, True)
            log.warning("IGDB rejected one entry's query; that entry waits, backing off")
            continue
        except sqlite3.Error:
            raise  # the database, not the entry: end the pass and leave the entry as it is
        except Exception as e:  # one entry that cannot be handled must not block the ones behind it
            log.warning("resolving one entry failed (%s); it waits %s", type(e).__name__, ERROR_RETRY)
            log.debug("resolving %s/%s failed", r["source_id"], r["source_key"], exc_info=True)
            _wait(conn, r["source_id"], r["source_key"],
                  basis_of(r["source_id"], r["title"], json.loads(r["fields"])), ERROR_RETRY,
                  failed=True, now=now)
            counts["failed"] += 1
            continue
        if state in _COUNT_OF:
            counts[_COUNT_OF[state]] += 1
    more = len(work) > budget
    remaining = budget - min(len(work), budget)
    if remaining > 0 and not stopped():
        try:
            counts["stubs_filled"] = _back_fill(conn, igdb, now, remaining)
        except IgdbError as e:
            log.info("IGDB unavailable during stub back-fill, resolver waits %s s", e.retry_after)
            return _Pass(counts, e.retry_after, more)
    # stubs still due (the budget ran out, or entries added new ones) are more work: the next pass comes soon
    more = more or bool(stub_igdb_ids(conn, 1, older_than=now - STUB_RETRY))
    return _Pass(counts, None, more)


def resolve_pending(conn, igdb, now: datetime, budget: int = 50) -> dict[str, int]:
    """Resolve up to `budget` entries that need work, then back-fill stubs with what is left of it (one
    unit per entry and per stub id). Returns counts, every key always present: resolved, needs_review,
    local; deferred (an `IgdbError`, transient or not, deferred the entry); waiting (no title and no id
    hit); failed (resolving the entry raised something else); skipped (ignored); stubs_filled."""
    return _pass(conn, igdb, now, budget).counts


class Worker:
    """Background resolver: a pass, then a wait of BUSY_DELAY while entries or due stubs remain, IDLE_DELAY
    when none do, or the IGDB `retry_after` after an outage.

    It opens its own connection per pass through `conn_factory` and makes its one `Igdb` with
    `igdb_factory` on first use, so nothing is shared with other threads. `sleep` defaults to the stop
    event's wait, so `stop()` returns promptly; a pass checks the event between entries, so after `stop()`
    returns at most the entry in flight has been written. `run_once()` runs one pass synchronously and
    returns the wait that follows it."""

    def __init__(self, conn_factory: Callable, igdb_factory: Callable, clock: Callable[[], datetime],
                 sleep: Callable[[float], object] | None = None, budget: int = 50):
        self._conn_factory = conn_factory
        self._igdb_factory = igdb_factory
        self._clock = clock
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait
        self._budget = budget
        self._igdb = None
        self._thread: threading.Thread | None = None

    def run_once(self) -> float:
        try:
            if self._igdb is None:
                self._igdb = self._igdb_factory()
            conn = self._conn_factory()
            try:
                done = _pass(conn, self._igdb, self._clock(), self._budget, self._stop)
            finally:
                conn.close()
        except Exception as e:  # one bad pass must not end the worker
            log.warning("resolver pass failed (%s); next pass in %s s", type(e).__name__, IDLE_DELAY)
            log.debug("resolver pass failure", exc_info=True)
            return IDLE_DELAY
        delay = done.retry_after if done.retry_after is not None else BUSY_DELAY if done.more else IDLE_DELAY
        log.info("resolver pass: %s; next pass in %g s", " ".join(f"{k}={done.counts[k]}" for k in COUNT_KEYS), delay)
        return delay

    def _loop(self) -> None:
        while not self._stop.is_set():
            delay = self.run_once()
            if self._stop.is_set():
                break
            self._sleep(delay)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="game-library-resolver", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
