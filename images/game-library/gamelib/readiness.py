"""Per-source readiness, computed read-only from stored facts."""
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime

from .timeutil import parse_ts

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
        entries=counts["entries"])


def source_state(conn: sqlite3.Connection, source_id: str, now: datetime) -> SourceState:
    row = conn.execute("SELECT * FROM source WHERE id=?", (source_id,)).fetchone()
    if row is None:
        raise KeyError(source_id)
    return _state(conn, row, now)


def all_states(conn: sqlite3.Connection, now: datetime) -> list[SourceState]:
    return [_state(conn, r, now) for r in conn.execute("SELECT * FROM source ORDER BY id")]
