"""Decide what the collector sends for one source, from what it read. Pure."""
import re
from dataclasses import dataclass
from datetime import datetime

from gamelib.collect.feeds import FeedProblem, Snapshot, Status
from gamelib.timeutil import fmt_ts, parse_ts

MIXED = "feed and metadata disagree"
_ERROR = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")  # a producer error worth forwarding: a short class-like word


@dataclass(frozen=True)
class Send:
    kind: str  # "snapshot" or "failure"
    body: dict


class Retry(Exception):
    """The files read do not belong together yet; read them again."""


def _collector_failure(reason: str, now: datetime) -> list[Send]:
    return [Send("failure", {"attempt_at": fmt_ts(now), "outcome": "failed", "stage": "collector", "reason": reason})]


def _producer_reason(error: str | None) -> str:
    """The producer's error when it is a short class-like word; anything else (a sentence, a URL) is "failed"."""
    return error if error is not None and _ERROR.fullmatch(error) else "failed"


def _snapshot(snapshot: Snapshot) -> Send:
    return Send("snapshot", {"generation": snapshot.generation, "attempt_at": snapshot.generation,
                             "completeness": snapshot.completeness, "entries": snapshot.entries})


def decide(snapshot: Snapshot | None, status: Status | None, problem: FeedProblem | None,
           now: datetime) -> list[Send]:
    if problem is not None and problem.reason == MIXED:
        raise Retry(MIXED)
    if problem is not None or snapshot is None:
        return _collector_failure(problem.reason if problem is not None else "feed unavailable", now)
    try:
        generation = parse_ts(snapshot.generation)
        if status is None:
            return [_snapshot(snapshot)]
        if status.outcome == "ok":
            if status.generation is None:
                raise ValueError("success without generation")
            if parse_ts(status.generation) != generation:
                raise Retry("success marker and feed are from different runs")
            return [_snapshot(snapshot)]
        sends = [_snapshot(snapshot)]
        if parse_ts(status.attempt_at) > generation:
            sends.append(Send("failure", {"attempt_at": status.attempt_at, "outcome": "failed",
                                          "stage": "producer", "reason": _producer_reason(status.error)}))
        return sends
    except ValueError:
        return _collector_failure("unexpected shape", now)
