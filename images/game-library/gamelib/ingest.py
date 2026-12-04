"""Apply a delivered snapshot to the database, in upstream-generation order."""
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from .completeness import InvalidSnapshot, check
from .mapping import InvalidEntry, Mapped, map_entry
from .resolve import mark_changed
from .sources import REGISTRY
from .timeutil import fmt_ts, parse_ts

SHRINK_FRACTION = 0.20
SHRINK_FLOOR = 10
FUTURE_TOLERANCE_S = 300  # a producer clock may run this far ahead of ours

CODES = ("older_generation", "generation_conflict", "stale_success",
         "held_shrink", "held_empty", "invalid")


@dataclass(frozen=True)
class IngestResult:
    outcome: str  # "applied" | "noop"
    complete: bool
    added: int
    updated: int
    removed: int


class IngestRefused(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


def _content_hash(entries: list[dict], completeness) -> str:
    body = {"entries": sorted(entries, key=lambda e: e["key"]), "completeness": completeness}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _not_future(name: str, ts: datetime, now: datetime) -> None:
    if ts > now + timedelta(seconds=FUTURE_TOLERANCE_S):
        raise IngestRefused("invalid", f"{name} is more than {FUTURE_TOLERANCE_S} s in the future")


def _parse(payload: dict):
    """Validate the payload's shape; return (generation, attempt_at, completeness, entries)."""
    if not isinstance(payload, dict):
        raise IngestRefused("invalid", "payload must be an object")
    try:
        generation = parse_ts(payload.get("generation"))
        attempt_at = parse_ts(payload.get("attempt_at"))
    except ValueError as e:
        raise IngestRefused("invalid", str(e)) from e
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise IngestRefused("invalid", "entries must be a list")
    completeness = payload.get("completeness")
    if completeness is not None and not isinstance(completeness, dict):
        raise IngestRefused("invalid", "completeness must be an object or null")
    return generation, attempt_at, completeness, entries


def apply_snapshot(conn: sqlite3.Connection, source_id: str, payload: dict,
                   now: datetime) -> IngestResult:
    definition = REGISTRY[source_id]  # unknown source: the caller's bug
    generation, attempt_at, completeness, entries = _parse(payload)
    _not_future("generation", generation, now)
    _not_future("attempt_at", attempt_at, now)
    try:
        verdict = check(definition, completeness, entries)
        mapped = [map_entry(source_id, e) for e in entries]  # before the lock: a bad entry changes nothing
        digest = _content_hash(entries, completeness)  # UnicodeEncodeError (a ValueError) on a lone surrogate
    except (InvalidSnapshot, InvalidEntry, AttributeError, TypeError, OverflowError, ValueError) as e:
        raise IngestRefused("invalid", str(e)) from e

    force = payload.get("force") is True
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = _apply(conn, source_id, generation, attempt_at, verdict.complete,
                        digest, entries, mapped, now, force)
        conn.execute("COMMIT")
        return result
    except IngestRefused as e:
        # A held refusal's only change is the marker written by _apply: keep it.
        conn.execute("COMMIT" if e.code in ("held_shrink", "held_empty") else "ROLLBACK")
        raise
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _hold(conn, source_id, generation, code, message):
    """Record the held marker (never replacing a newer one) and refuse."""
    conn.execute("UPDATE source SET held_generation=?, held_reason=? WHERE id=? "
                 "AND (held_generation IS NULL OR held_generation < ?)",
                 (fmt_ts(generation), code, source_id, fmt_ts(generation)))
    raise IngestRefused(code, message)


def _apply(conn, source_id, generation, attempt_at, complete, digest, entries,
           mapped_entries: list[Mapped], now, force=False) -> IngestResult:
    src = conn.execute("SELECT * FROM source WHERE id=?", (source_id,)).fetchone()
    if src is None:
        raise KeyError(source_id)
    if src["accepted_generation"] is not None:
        accepted = parse_ts(src["accepted_generation"])
        if generation < accepted:
            raise IngestRefused("older_generation", "a newer generation is already accepted")
        if generation == accepted:
            if src["accepted_hash"] != digest:
                raise IngestRefused("generation_conflict", "same generation, different content")
            if parse_ts(src["accepted_attempt_at"]) != attempt_at:
                raise IngestRefused("stale_success", "same data re-delivered under a new attempt time")
            return IngestResult("noop", bool(src["latest_complete"]), 0, 0, 0)

    absent: list[str] = []
    if complete:
        active = [r[0] for r in conn.execute(
            "SELECT source_key FROM entry WHERE source_id=? AND gone_at IS NULL", (source_id,))]
        listed = {e["key"] for e in entries}
        absent = [k for k in active if k not in listed]
        if not force:
            if not entries and active:
                _hold(conn, source_id, generation, "held_empty",
                      "a complete generation with no entries")
            if len(absent) > SHRINK_FRACTION * len(active) and len(absent) > SHRINK_FLOOR:
                _hold(conn, source_id, generation, "held_shrink",
                      f"would remove {len(absent)} of {len(active)} active entries")

    ts = fmt_ts(now)
    added = updated = 0
    for e, mapped in zip(entries, mapped_entries, strict=True):
        existing = conn.execute("SELECT 1 FROM entry WHERE source_id=? AND source_key=?",
                                (source_id, e["key"])).fetchone()
        fields = json.dumps(e["fields"], sort_keys=True, ensure_ascii=False)
        if existing:
            updated += 1
            conn.execute(
                "UPDATE entry SET title=CASE WHEN ?<>'' THEN ? ELSE title END, kind=COALESCE(?, kind), fields=?, "
                "last_seen=?, gone_at=NULL WHERE source_id=? AND source_key=?",
                (mapped.title, mapped.title, mapped.kind, fields, ts, source_id, e["key"]))
        else:
            added += 1
            conn.execute(
                "INSERT INTO entry (source_id, source_key, title, kind, fields, first_seen, last_seen) "
                "VALUES (?,?,?,?,?,?,?)",
                (source_id, e["key"], mapped.title, mapped.kind or "game", fields, ts, ts))
        live_ids = []
        for c in mapped.copies:
            cid = f"{source_id}/{e['key']}#{c.format}"
            live_ids.append(cid)
            conn.execute(
                "INSERT INTO copy (copy_id, source_id, source_key, format, status, status_detail, storefront, "
                "platforms, platform_families, platform_basis, evidence, acquired_at, gone_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL) ON CONFLICT(copy_id) DO UPDATE SET "
                "status=excluded.status, status_detail=excluded.status_detail, storefront=excluded.storefront, "
                "platforms=excluded.platforms, platform_families=excluded.platform_families, "
                "platform_basis=excluded.platform_basis, evidence=excluded.evidence, "
                "acquired_at=excluded.acquired_at, gone_at=NULL",
                (cid, source_id, e["key"], c.format, c.status, c.status_detail or "", c.storefront or "",
                 json.dumps(list(c.platforms)), json.dumps(list(c.platform_families)),
                 c.platform_basis, c.evidence, c.acquired_at))
        marks = ",".join("?" * len(live_ids))
        conn.execute(
            f"UPDATE copy SET gone_at=? WHERE source_id=? AND source_key=? AND gone_at IS NULL"
            + (f" AND copy_id NOT IN ({marks})" if live_ids else ""),
            (ts, source_id, e["key"], *live_ids))
        mark_changed(conn, source_id, e["key"], now)  # new or re-titled: the resolver's work, in this transaction
        if mapped.unmapped_label is not None:
            conn.execute(
                "INSERT INTO counter (name, source_id, value) VALUES ('unmapped_status', ?, 1) "
                "ON CONFLICT(name, source_id) DO UPDATE SET value=value+1", (source_id,))

    for k in absent:
        conn.execute("UPDATE entry SET gone_at=? WHERE source_id=? AND source_key=?",
                     (ts, source_id, k))
        conn.execute("UPDATE copy SET gone_at=? WHERE source_id=? AND source_key=? AND gone_at IS NULL",
                     (ts, source_id, k))

    # Only a generation at or after the held one clears the hold (stored times sort like times).
    conn.execute(
        "UPDATE source SET accepted_generation=?, accepted_attempt_at=?, accepted_hash=?, accepted_at=?, "
        "latest_complete=?, last_complete_at=CASE WHEN ? THEN ? ELSE last_complete_at END, "
        "held_reason=CASE WHEN held_generation <= ? THEN NULL ELSE held_reason END, "
        "held_generation=CASE WHEN held_generation <= ? THEN NULL ELSE held_generation END WHERE id=?",
        (fmt_ts(generation), fmt_ts(attempt_at), digest, ts, int(complete), int(complete),
         fmt_ts(generation), fmt_ts(generation), fmt_ts(generation), source_id))
    latest = src["latest_attempt_at"]
    if latest is None or attempt_at > parse_ts(latest):
        conn.execute("UPDATE source SET latest_attempt_at=?, latest_attempt_outcome='success', "
                     "last_error=NULL WHERE id=?", (fmt_ts(attempt_at), source_id))
    return IngestResult("applied", complete, added, updated, len(absent))


def report_failed_attempt(conn: sqlite3.Connection, source_id: str, attempt_at: str,
                          stage: str, reason: str, now: datetime) -> bool:
    """Record a failed attempt unless a later attempt is already stored.

    Touches only the latest-attempt columns, never entries, copies or the
    accepted generation. Returns True when the report replaced the latest attempt.
    A report dated more than FUTURE_TOLERANCE_S after `now` is refused as invalid.
    """
    try:
        attempt = parse_ts(attempt_at)
    except ValueError as e:
        raise IngestRefused("invalid", str(e)) from e
    _not_future("attempt_at", attempt, now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        src = conn.execute("SELECT latest_attempt_at FROM source WHERE id=?", (source_id,)).fetchone()
        if src is None:
            raise KeyError(source_id)
        latest = src["latest_attempt_at"]
        replaced = latest is None or attempt > parse_ts(latest)
        if replaced:
            conn.execute("UPDATE source SET latest_attempt_at=?, latest_attempt_outcome='failed', "
                         "last_error=? WHERE id=?", (fmt_ts(attempt), f"{stage}: {reason}", source_id))
        conn.execute("COMMIT")
        return replaced
    except BaseException:
        conn.execute("ROLLBACK")
        raise
