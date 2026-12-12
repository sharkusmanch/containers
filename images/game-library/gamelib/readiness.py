"""Per-source readiness, computed read-only from stored facts."""
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime

from .sources import REGISTRY
from .timeutil import parse_ts

# Every state `_judge` can return, in the order metrics exports them.
STATES = ("never_imported", "failed", "held", "partial", "titles_pending", "stale", "ok")

EFFECTIVE_TITLE = "COALESCE(NULLIF(TRIM(o.title), ''), NULLIF(TRIM(e.title), ''), '')"

_COUNTS = f"""
SELECT COALESCE(SUM(1), 0) AS entries,
       COALESCE(SUM(CASE WHEN {EFFECTIVE_TITLE} = '' THEN 1 ELSE 0 END), 0) AS untitled
FROM entry e LEFT JOIN entry_override o
  ON o.source_id = e.source_id AND o.source_key = e.source_key
WHERE e.source_id = ? AND e.gone_at IS NULL AND COALESCE(o.ignored, 0) = 0
"""


@dataclass(frozen=True)
class SourceState:
    id: str
    list: str
    state: str
    reason: str
    latest_complete: bool
    untitled_count: int
    data_at: str | None
    last_complete_at: str | None
    latest_attempt_at: str | None
    latest_attempt_outcome: str | None
    last_error: str | None
    entries: int
    mode: str
    snapshot: bool

    def as_dict(self) -> dict:
        return asdict(self)


def _judge(row, untitled: int, now: datetime) -> tuple[str, str]:
    if row["id"] == "manual":
        return ("titles_pending", f"{untitled} untitled") if untitled else ("ok", "")
    if row["accepted_generation"] is None:
        return "never_imported", ""
    if row["latest_attempt_outcome"] == "failed":
        return "failed", row["last_error"] or ""
    if row["held_generation"]:
        return "held", row["held_reason"] or ""
    if not row["latest_complete"]:
        return "partial", "latest generation incomplete"
    if untitled > 0:
        return "titles_pending", f"{untitled} untitled"
    if (row["mode"] != "manual"
            and (now - parse_ts(row["accepted_generation"])).total_seconds()
            > 2 * row["expected_interval_s"]):
        return "stale", "data is stale"
    return "ok", ""


def _state(conn: sqlite3.Connection, row, now: datetime) -> SourceState:
    counts = conn.execute(_COUNTS, (row["id"],)).fetchone()
    state, reason = _judge(row, counts["untitled"], now)
    return SourceState(
        id=row["id"], list=row["list"], state=state, reason=reason,
        latest_complete=row["id"] == "manual" or bool(row["latest_complete"]), untitled_count=counts["untitled"],
        data_at=row["accepted_generation"], last_complete_at=row["last_complete_at"],
        latest_attempt_at=row["latest_attempt_at"],
        latest_attempt_outcome=row["latest_attempt_outcome"], last_error=row["last_error"],
        entries=counts["entries"], **_registry_facts(row))


def _registry_facts(row) -> dict:
    known = REGISTRY.get(row["id"])
    return {"mode": known.mode if known else row["mode"], "snapshot": bool(known and known.snapshot)}


def evidence_dates(conn: sqlite3.Connection) -> dict[str, tuple[bool, str | None]]:
    """source id -> (snapshot, data_at): how dated each source's evidence is (contract v0.9.0 section 1)."""
    return {row["id"]: (_registry_facts(row)["snapshot"], row["accepted_generation"])
            for row in conn.execute("SELECT id, mode, accepted_generation FROM source")}


def copy_dating(source_id: str, owner_status: bool, dates: dict[str, tuple[bool, str | None]]
                ) -> tuple[bool, str | None]:
    """(snapshot, as_of) of one copy: its source's, unless a manual correction sets its status. Then the
    status is the owner's word, not dated evidence, and no time is recorded for it: (False, None)."""
    if owner_status:
        return False, None
    return dates.get(source_id, (False, None))


def snapshot_only(verdict: str, dating_of_verdict) -> tuple[bool, str | None]:
    """(snapshot_only, snapshot_as_of) for an answer whose verdict is backed by copies dated
    `dating_of_verdict` ((snapshot, as_of) of every counting copy whose status equals the verdict, from
    `copy_dating`). True only for a copy-status verdict whose every such copy is a snapshot; `as_of` is then
    the oldest of their dates."""
    if verdict not in SNAPSHOT_VERDICTS:
        return False, None
    found = list(dating_of_verdict)
    if not found or not all(snap for snap, _ in found):
        return False, None
    stamps = sorted(at for _, at in found if at is not None)
    return True, (stamps[0] if stamps else None)


SNAPSHOT_VERDICTS = ("owned", "subscription", "unconfirmed", "no_longer_have")


def source_state(conn: sqlite3.Connection, source_id: str, now: datetime) -> SourceState:
    row = conn.execute("SELECT * FROM source WHERE id=?", (source_id,)).fetchone()
    if row is None:
        raise KeyError(source_id)
    return _state(conn, row, now)


def all_states(conn: sqlite3.Connection, now: datetime) -> list[SourceState]:
    return [_state(conn, r, now) for r in conn.execute("SELECT * FROM source ORDER BY id")]
