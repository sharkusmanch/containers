"""Prometheus text for `/metrics`, read from the database at scrape time so that it survives
restarts. The route has no token: only counts, times and host ids go out, never a game key, a
value or a report's text. The rendition series are the exception: they count this process's
requests and its warm-up thread, so they start again at 0 with the process."""
import json
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import snapshot
from .normalize import format_timestamp, parse_timestamp
from .records import Store

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
FLAPPING_WINDOW = timedelta(hours=24)
_MAX_COUNT = 2**63
# How a request for a slot with a rendition spec was answered (blobs.Served.outcome, or 503).
RENDITION_OUTCOMES = ("rendition", "master_fits", "master_not_renderable", "master_failed",
                      "unavailable")
_METHODS = ("GET", "HEAD")
# Warm-up gauges of its latest pass: suffix and `Warmup.last_pass` key.
_WARMUP = (("needed", "Renditions the profiles need."),
           ("rendered", "Renditions it rendered."),
           ("failed", "Masters it could not render (served as they are from then on)."),
           ("pending", "Needed renditions still without a memo file at its end (only the "
                       "file's presence is checked, not that it is valid)."),
           ("missing", "Needed renditions without a memo whose master file is gone (not "
                       "pending). Pairs with a memo are not checked: not a lost-master check."))
# Metric suffix and report key of the host's own counts.
_COUNTS = (
    ("host_outbox", "outbox", "Ops waiting in the host's outbox, from its latest report."),
    ("host_conflicts", "conflicts", "Conflicts in the host's latest report."),
    ("host_held", "held", "Held differences in the host's latest report."),
)


class RenditionCounts:
    """Requests for a slot with a rendition spec, by method and outcome."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counts = {(m, o): 0 for m in _METHODS for o in RENDITION_OUTCOMES}

    def add(self, method: str, outcome: str) -> None:
        with self._lock:
            self._counts[(method, outcome)] += 1

    def items(self) -> list[tuple[tuple[str, str], int]]:
        with self._lock:
            return list(self._counts.items())


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _family(lines: list[str], name: str, kind: str, text: str,
            samples: Iterable[tuple[dict, float]]) -> None:
    name = f"playnite_mirror_{name}"
    body = []
    for labels, value in samples:
        pairs = ",".join(f'{k}="{_label(v)}"' for k, v in labels.items())
        body.append(f"{name}{{{pairs}}} {value}" if pairs else f"{name} {value}")
    if body:
        lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}", *body]


def _report(text: str | None) -> dict:
    """A host's stored report; empty if there is none or it is not a JSON object."""
    try:
        report = json.loads(text) if text is not None else {}
    except (ValueError, RecursionError):
        return {}
    return report if isinstance(report, dict) else {}


def _count(value) -> int | None:
    return value if type(value) is int and 0 <= value < _MAX_COUNT else None


def _braked(report: dict) -> int | None:
    value = report.get("braked")
    return int(value) if isinstance(value, bool) else None


def _stalled(report: dict) -> int | None:
    if "stalled_reason" not in report:
        return None
    value = report["stalled_reason"]
    if value is None:
        return 0
    return int(value != "") if isinstance(value, str) else None


def render(store: Store, db_path: Path, writers: Iterable[str],
           now: datetime | None = None, renditions: RenditionCounts | None = None,
           warmup=None, blobs=None) -> str:
    """`writers`: the hosts that have a token able to push, listed before they first do.
    `warmup`: the running `warmup.Warmup`, None before it starts. `blobs`: the `BlobStore`."""
    now = now or datetime.now(UTC)
    data = store.metrics(format_timestamp(now - FLAPPING_WINDOW))
    hosts = data["hosts"]
    reports = {host: _report(row["report"]) for host, row in hosts.items()}
    lines: list[str] = []

    def per_host(name, kind, text, value_of) -> None:
        values = ((host, value_of(host)) for host in sorted(hosts))
        _family(lines, name, kind, text,
                (({"host": h}, v) for h, v in values if v is not None))

    _family(lines, "records", "gauge", "Game records.", [({}, data["records"])])
    _family(lines, "blob_bytes", "gauge", "Bytes of image masters.", [({}, data["blob_bytes"])])
    for column in ("last_push", "last_pull"):
        per_host(f"host_{column}_timestamp_seconds", "gauge", f"Time of the host's {column}.",
                 lambda h, c=column: parse_timestamp(hosts[h][c]).timestamp()
                 if hosts[h][c] else None)
    for name, key, text in _COUNTS:
        per_host(name, "gauge", text, lambda h, k=key: _count(reports[h].get(k)))
    per_host("host_braked", "gauge", "1 while the host's latest report says braked.",
             lambda h: _braked(reports[h]))
    per_host("host_stalled", "gauge", "1 while the host's latest report has a stalled_reason.",
             lambda h: _stalled(reports[h]))
    _family(lines, "ops_total", "counter", "Ops received, by outcome.",
            (({"host": h, "result": r}, n) for h, r, n in data["ops"]))
    trips = {**dict.fromkeys(writers, 0), **{h: row["brake_trips"] for h, row in hosts.items()}}
    _family(lines, "brake_trips_total", "counter", "Pushes refused by the service brake.",
            (({"host": h}, n) for h, n in sorted(trips.items())))
    _family(lines, "flapping_fields", "gauge",
            "Fields changed by alternating hosts at least 6 times in 24 h.",
            [({}, data["flapping_fields"])])
    taken = snapshot.latest_snapshot_time(db_path)
    # 0 rather than no series, so that an age alert fires when snapshots never succeed.
    _family(lines, "snapshot_timestamp_seconds", "gauge",
            "Time of the newest snapshot, 0 if there is none.",
            [({}, taken.timestamp() if taken else 0)])
    if blobs is not None:
        corrupt = blobs.corrupt_counts()
        _family(lines, "blob_corrupt_total", "counter",
                "Master reads whose bytes did not match the sha (answered 503).",
                [({}, corrupt["blob"])])
        _family(lines, "rendition_cache_corrupt_total", "counter",
                "Cached renditions whose bytes did not match their memo (deleted, rendered again).",
                [({}, corrupt["rendition_cache"])])
    if renditions is not None:
        _family(lines, "renditions_served_total", "counter",
                "Requests for a slot with a rendition spec, by how they were answered.",
                (({"method": m, "outcome": o}, n) for (m, o), n in renditions.items()))
    last_pass = warmup.last_pass if warmup is not None else None
    # 0 rather than no series, as for snapshots: an age alert also fires when no pass ends.
    _family(lines, "rendition_warmup_last_pass_timestamp_seconds", "gauge",
            "End of the rendition warm-up's latest pass, 0 if none has ended.",
            [({}, last_pass["time"] if last_pass else 0)])
    if last_pass:
        for name, text in _WARMUP:
            _family(lines, f"rendition_warmup_last_pass_{name}", "gauge",
                    f"Rendition warm-up, latest pass: {text}", [({}, last_pass[name])])
    deleted = dict(warmup.deleted) if warmup is not None else {"stale": 0, "partial": 0}
    _family(lines, "rendition_cache_deleted_total", "counter",
            "Rendition cache files deleted: stale (a spec or renderer version no longer "
            "configured) or partial (a write cut short).",
            (({"kind": kind}, n) for kind, n in sorted(deleted.items())))
    return "\n".join(lines) + "\n"
