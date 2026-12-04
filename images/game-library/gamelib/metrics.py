"""Prometheus text exposition of source readiness and the resolver. Reads the database, takes the time; the
IGDB request counts come from the process (`IgdbStats`) and start at zero on every start."""
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from .readiness import all_states
from .review import pending_count
from .timeutil import fmt_ts, parse_ts

STATES = ("never_imported", "failed", "held", "partial", "titles_pending", "stale", "ok")
RESOLUTION_STATES = ("pending", "resolved", "needs_review", "local", "ignored")
IGDB_OUTCOMES = ("ok", "cached", "error")
OVERDUE_AFTER = timedelta(hours=1)  # a pending entry's wait may lapse this long before it counts as overdue


class IgdbStats:
    """What every `Igdb` client of the process reports through its `observer`; safe across threads."""

    def __init__(self, clock: Callable[[], datetime]):
        self._clock = clock
        self._lock = threading.Lock()
        self._counts = dict.fromkeys(IGDB_OUTCOMES, 0)
        self._last_success: datetime | None = None

    def observe(self, outcome: str) -> None:
        with self._lock:
            self._counts[outcome] = self._counts.get(outcome, 0) + 1
            if outcome == "ok":
                self._last_success = self._clock()

    def snapshot(self) -> tuple[dict[str, int], datetime | None]:
        with self._lock:
            return dict(self._counts), self._last_success


def _secs(ts: str | None) -> int:
    return int(parse_ts(ts).timestamp()) if ts else 0


def render(conn: sqlite3.Connection, now: datetime, sources: frozenset[str] | None = None,
           igdb: IgdbStats | None = None) -> str:
    """One block per series. `sources` limits the export (None means every source). Resolutions are counted
    over present entries by their stored state (no row yet counts as `pending`); `review_pending` is the
    length of the review list."""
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
    resolutions = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT e.source_id, CASE WHEN COALESCE(o.ignored, 0) = 1 THEN 'ignored' ELSE COALESCE(r.state, 'pending') "
        "END, COUNT(*) FROM entry e LEFT JOIN resolution r ON r.source_id = e.source_id AND r.source_key = e.source_key "
        "LEFT JOIN entry_override o ON o.source_id = e.source_id AND o.source_key = e.source_key "
        "WHERE e.gone_at IS NULL GROUP BY 1, 2")}
    add("game_library_resolution_entries", "gauge", "Present entries by resolution state.",
        lambda s: [(f',state="{st}"', resolutions.get((s.id, st), 0)) for st in RESOLUTION_STATES])
    overdue = {r[0]: r[1] for r in conn.execute(
        "SELECT e.source_id, COUNT(*) FROM entry e "
        "LEFT JOIN resolution r ON r.source_id = e.source_id AND r.source_key = e.source_key "
        "LEFT JOIN entry_override o ON o.source_id = e.source_id AND o.source_key = e.source_key "
        "WHERE e.gone_at IS NULL AND COALESCE(o.ignored, 0) = 0 AND (r.source_id IS NULL OR "
        "(r.state = 'pending' AND (r.next_try_at IS NULL OR r.next_try_at < ?))) GROUP BY 1",
        (fmt_ts(now - OVERDUE_AFTER),))}
    add("game_library_resolution_overdue", "gauge",
        "Present, not ignored entries with no resolution, or pending with no wait set or a wait that ended "
        "over an hour ago.", one(lambda s: overdue.get(s.id, 0)))

    counts, last_success = igdb.snapshot() if igdb is not None else (dict.fromkeys(IGDB_OUTCOMES, 0), None)
    series.append(("game_library_review_pending", "gauge", "Entries on the review list.",
                   [("", pending_count(conn, [s.id for s in states]))]))
    series.append(("game_library_igdb_requests_total", "counter",
                   "IGDB queries since start-up by outcome (cached: answered from the cache).",
                   [(f'outcome="{o}"', counts.get(o, 0)) for o in IGDB_OUTCOMES]))
    series.append(("game_library_igdb_last_success_timestamp_seconds", "gauge",
                   "Last query IGDB answered since start-up, Unix seconds (0: none yet).",
                   [("", int(last_success.timestamp()) if last_success is not None else 0)]))

    out: list[str] = []
    for name, kind, help_, samples in series:
        out += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
        out += [f"{name}{{{labels}}} {value}" if labels else f"{name} {value}" for labels, value in samples]
    return "\n".join(out) + "\n"
