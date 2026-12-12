import pytest
from gamelib.collect.decide import Retry, decide
from gamelib.collect.feeds import FeedProblem, Snapshot, Status
from gamelib.timeutil import parse_ts

NOW = parse_ts("2026-12-03T10:16:00Z")
SNAP = Snapshot("2026-12-03T10:00:00Z", [{"key": "1", "title": "One", "kind": "game", "fields": {}}], {"proof": "ids", "expected": 1})
ok = lambda gen, at=None: Status(at or gen, "ok", None, gen)

def test_matching_success_sends_the_snapshot_with_its_generation_as_the_attempt():
    [s] = decide(SNAP, ok("2026-12-03T10:00:00+00:00"), None, NOW)       # same instant, different notation
    assert s.kind == "snapshot" and s.body == {"generation": "2026-12-03T10:00:00Z", "attempt_at": "2026-12-03T10:00:00Z",
                                               "completeness": SNAP.completeness, "entries": SNAP.entries}

def test_old_body_with_a_newer_success_marker_is_not_sent():
    with pytest.raises(Retry):
        decide(SNAP, ok("2026-12-03T10:15:00Z"), None, NOW)

def test_producer_failure_behind_a_fresh_file_sends_the_data_then_the_failure():
    sends = decide(SNAP, Status("2026-12-03T10:15:00Z", "failed", "HTTPError", "2026-12-03T10:00:00Z"), None, NOW)
    assert [s.kind for s in sends] == ["snapshot", "failure"]
    assert sends[1].body == {"attempt_at": "2026-12-03T10:15:00Z", "outcome": "failed", "stage": "producer", "reason": "HTTPError"}

def test_a_failure_older_than_the_data_is_not_reported():
    sends = decide(SNAP, Status("2026-12-03T09:45:00Z", "failed", "HTTPError", None), None, NOW)
    assert [s.kind for s in sends] == ["snapshot"]

def test_no_status_file_sends_the_snapshot_alone():
    assert [s.kind for s in decide(SNAP, None, None, NOW)] == ["snapshot"]

def test_mixed_feed_pair_is_retried_not_reported():
    with pytest.raises(Retry):
        decide(None, None, FeedProblem("feed and metadata disagree"), NOW)

def test_unreadable_feed_is_a_collector_failure_at_the_collectors_time():
    [s] = decide(None, None, FeedProblem("not JSON"), NOW)
    assert s.kind == "failure" and s.body == {"attempt_at": "2026-12-03T10:16:00.000000Z", "outcome": "failed",
                                              "stage": "collector", "reason": "not JSON"}

def test_unparsable_timestamps_are_a_collector_failure():
    bad = Snapshot("yesterday", [], {"proof": "ids", "expected": 0})
    [s] = decide(bad, ok("yesterday"), None, NOW)
    assert s.kind == "failure" and s.body["reason"] == "unexpected shape"

def test_missing_snapshot_without_a_problem_is_feed_unavailable():
    [s] = decide(None, None, None, NOW)
    assert s.body["reason"] == "feed unavailable"

def test_success_marker_without_generation_is_a_shape_failure():
    [a] = decide(SNAP, Status("2026-12-03T10:00:00Z", "ok", None, None), None, NOW)
    assert (a.kind, a.body["stage"], a.body["reason"]) == ("failure", "collector", "unexpected shape")

def test_failed_status_with_an_unparsable_attempt_time_is_a_shape_failure():
    [b] = decide(SNAP, Status("later", "failed", "X", None), None, NOW)
    assert (b.kind, b.body["stage"], b.body["reason"]) == ("failure", "collector", "unexpected shape")

@pytest.mark.parametrize("generation", ["2026-12-03T09:00:00Z", "2026-12-03T11:00:00Z", None])
def test_a_failed_status_is_not_matched_against_the_snapshots_generation(generation):
    # only a success marker must name the snapshot's generation; a failure's own generation is not compared
    sends = decide(SNAP, Status("2026-12-03T10:15:00Z", "failed", "HTTPError", generation), None, NOW)
    assert [s.kind for s in sends] == ["snapshot", "failure"]
    assert sends[1].body["stage"] == "producer" and sends[1].body["attempt_at"] == "2026-12-03T10:15:00Z"

def test_failed_status_without_error_says_failed():
    sends = decide(SNAP, Status("2026-12-03T10:15:00Z", "failed", None, None), None, NOW)
    assert sends[1].body["reason"] == "failed"

@pytest.mark.parametrize("error", [
    "The wishlist could not be read because the store answered with an error page after three tries",
    "https://feeds.example/wishlist.json?id=123",
    "A" * 65, "1HTTPError", "", "HTTP Error"])
def test_a_producer_error_that_is_not_a_short_class_like_word_is_reported_as_failed(error):
    sends = decide(SNAP, Status("2026-12-03T10:15:00Z", "failed", error, None), None, NOW)
    assert sends[1].body["reason"] == "failed"

@pytest.mark.parametrize("error", ["HTTPError", "DetailsFetchError", "requests.HTTPError", "A" * 64, "Read_Failed"])
def test_a_class_like_producer_error_is_the_reason(error):
    sends = decide(SNAP, Status("2026-12-03T10:15:00Z", "failed", error, None), None, NOW)
    assert sends[1].body["reason"] == error
