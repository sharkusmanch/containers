import pytest
from datetime import datetime, timezone
from gamelib.timeutil import parse_ts, fmt_ts

def test_same_instant_in_three_notations_is_equal():
    a = parse_ts("2026-12-03T17:30:06Z")
    assert parse_ts("2026-12-03T17:30:06+00:00") == a
    assert parse_ts("2026-12-03T09:30:06-08:00") == a
    assert a.tzinfo == timezone.utc

def test_fractional_seconds_survive_and_order():
    early, late = parse_ts("2026-12-03T17:30:06.333253+00:00"), parse_ts("2026-12-03T17:30:06.4Z")
    assert early < late
    assert fmt_ts(early) == "2026-12-03T17:30:06.333253Z"

def test_formatted_text_sorts_like_time():
    xs = [parse_ts(t) for t in ("2026-12-03T17:30:06Z", "2026-12-03T17:30:06.5Z", "2026-12-03T17:30:07Z")]
    assert sorted(fmt_ts(x) for x in xs) == [fmt_ts(x) for x in xs]

@pytest.mark.parametrize("bad", ["2026-12-03T17:30:06", "2026-12-03", "", "yesterday", None, 17])
def test_zoneless_or_garbage_is_refused(bad):
    with pytest.raises(ValueError):
        parse_ts(bad)


@pytest.mark.parametrize("bad", ["9999-12-31T23:59:59-23:59", "0001-01-01T00:00:00+23:59"])
def test_out_of_range_is_a_value_error(bad):
    with pytest.raises(ValueError):
        parse_ts(bad)
