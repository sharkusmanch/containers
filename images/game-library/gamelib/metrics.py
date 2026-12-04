"""Prometheus text exposition of source readiness. Pure: reads the database, takes the time."""
import sqlite3
from datetime import datetime

from .readiness import all_states
from .timeutil import parse_ts

STATES = ("never_imported", "failed", "held", "partial", "titles_pending", "stale", "ok")


def _secs(ts: str | None) -> int:
    return int(parse_ts(ts).timestamp()) if ts else 0


def render(conn: sqlite3.Connection, now: datetime, sources: frozenset[str] | None = None) -> str:
    """One block per series. `sources` limits the export (None means every source)."""
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM source")}
    unmapped = {r["source_id"]: r["value"] for r in conn.execute(
        "SELECT source_id, value FROM counter WHERE name='unmapped_status'")}
    states = [s for s in all_states(conn, now) if sources is None or s.id in sources]

    series: list[tuple[str, str, str, list[tuple[str, int]]]] = []

    def add(name, kind, help_, fn):
        series.append((name, kind, help_, [(f'source="{s.id}"' + extra, v)
                                           for s in states for extra, v in fn(s)]))

    def one(fn):
        return lambda s: [("", fn(s))]

    def success_at(s):
        row = rows[s.id]
        if row["latest_attempt_outcome"] == "success":
            return _secs(row["latest_attempt_at"])
        return _secs(row["accepted_attempt_at"])

    add("game_library_source_ready", "gauge", "1 when the source state is ok.",
        one(lambda s: int(s.state == "ok")))
    add("game_library_source_state", "gauge", "1 for the source's current state, 0 for the others.",
        lambda s: [(f',state="{st}"', int(s.state == st)) for st in STATES])
    add("game_library_source_data_timestamp_seconds", "gauge", "Accepted generation, Unix seconds.",
        one(lambda s: _secs(s.data_at)))
    add("game_library_source_last_success_timestamp_seconds", "gauge",
        "Latest successful attempt, Unix seconds.", one(success_at))
    add("game_library_source_last_complete_timestamp_seconds", "gauge",
        "Last complete generation accepted, Unix seconds.", one(lambda s: _secs(s.last_complete_at)))
    add("game_library_source_expected_interval_seconds", "gauge",
        "Expected seconds between imports.", one(lambda s: int(rows[s.id]["expected_interval_s"])))
    add("game_library_source_latest_complete", "gauge", "1 when the latest generation was complete.",
        one(lambda s: int(s.latest_complete)))
    add("game_library_source_untitled_entries", "gauge", "Active entries still without a title.",
        one(lambda s: s.untitled_count))
    add("game_library_source_last_attempt_failed", "gauge", "1 when the latest attempt failed.",
        one(lambda s: int(s.latest_attempt_outcome == "failed")))
    add("game_library_source_entries", "gauge", "Active, non-ignored entries.",
        lambda s: [(f',list="{s.list}"', s.entries)])
    add("game_library_unmapped_status_total", "counter", "Ownership or media labels with no mapping.",
        one(lambda s: int(unmapped.get(s.id, 0))))

    out: list[str] = []
    for name, kind, help_, samples in series:
        out += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
        out += [f"{name}{{{labels}}} {value}" for labels, value in samples]
    return "\n".join(out) + "\n"
