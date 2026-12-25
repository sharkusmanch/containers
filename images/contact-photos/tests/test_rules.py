import datetime as dt

import pytest

from contact_photos import rules
from contact_photos.rules import Candidate, Current, Reference

TODAY = dt.date(2026, 6, 1)
REF = Reference(lo=2.0, hi=6.0, grin=0.5)
GOOD = dict(blink=0.1, smile=0.5, yaw=0, pitch=0, roll=0, lap=1000.0, light=1.0, others=0.0, offset=0.0)


def ago(days):
    return TODAY - dt.timedelta(days)


def cand(quality, days=10, name="new"):
    return Candidate(face_id="f-" + name, asset_id=name, taken=ago(days), quality=quality)


def cur(quality=0.8, days=10, changed=60, **kw):
    return Current(asset_id="old", taken=ago(days), quality=quality, changed=ago(changed), **kw)


@pytest.mark.parametrize("birth,limit", [
    (None, 365), (dt.date(2021, 6, 2), 90), (dt.date(2021, 6, 1), 180), (dt.date(2008, 6, 2), 180),
    (dt.date(2008, 6, 1), 365), (dt.date(2024, 2, 29), 90),
])
def test_age_limit(birth, limit):
    assert rules.age_limit(birth, TODAY) == limit


def test_a_good_face_scores_one():
    assert rules.quality(GOOD, REF) == pytest.approx(1.0)
    assert rules.passes(GOOD, REF)


@pytest.mark.parametrize("inside,outside", [
    (dict(blink=0.37), dict(blink=0.38)),            # eyes .5
    (dict(yaw=25), dict(yaw=26)),                    # frontal .5
    (dict(yaw=-25), dict(yaw=-26)),
    (dict(pitch=12), dict(pitch=12.1)),              # camera above
    (dict(pitch=-22), dict(pitch=-23)),              # camera below, through frontal
    (dict(others=0.25), dict(others=0.26)),
    (dict(offset=0.2), dict(offset=0.21)),
    (dict(lap=19.2), dict(lap=18.9)),                # sharp .25: log(lap + 1) = 3
])
def test_hard_limits(inside, outside):
    assert rules.passes({**GOOD, **inside}, REF)
    assert not rules.passes({**GOOD, **outside}, REF)


def test_off_centre_costs_quality():
    assert rules.quality({**GOOD, "offset": 0.18}, REF) == pytest.approx(0.75)


def test_small_groups_borrow_the_reference_of_everyone():
    everyone = [{**GOOD, "lap": float(10 * n)} for n in range(1, 101)]
    assert rules.reference(everyone[:1], everyone) == rules.reference(everyone, [])
    assert rules.reference(everyone[:20], everyone) != rules.reference(everyone, [])


@pytest.mark.parametrize("change,part,left", [
    (dict(blink=0.375), "eyes", 0.5), (dict(yaw=25.5), "frontal", 0.5), (dict(roll=45), "frontal", 0.5), (dict(roll=-15), "frontal", 1.0),
    (dict(smile=0.25), "smile", 0.5), (dict(light=0.5), "light", 0.5), (dict(lap=53.598), "sharp", 0.5)])
def test_what_each_part_costs(change, part, left):
    face = {**GOOD, **change}
    assert rules.parts(face, REF) == pytest.approx({"eyes": 1, "frontal": 1, "sharp": 1, "smile": 1, "light": 1, part: left}, abs=1e-3)
    weight = {"eyes": 0.28, "frontal": 0.22, "sharp": 0.22, "smile": 0.17, "light": 0.11}[part]
    assert rules.quality(face, REF) == pytest.approx(1 - weight * (1 - left), abs=1e-3)


def test_cost_of_age():
    assert rules.value(ago(0), 0.9, TODAY, 90) == pytest.approx(0.9)
    assert rules.value(ago(90), 0.9, TODAY, 90) == pytest.approx(0.75)


def test_unknown_quality_waits_for_the_age_limit():
    assert rules.decide(cur(None, days=90), [cand(1.0)], TODAY, 90) is None
    assert rules.decide(cur(None, days=91), [cand(0.8)], TODAY, 90).asset_id == "new"


def test_no_measurements_at_all():
    assert rules.reference([], []) is None


def test_first_photo_needs_the_minimum():
    assert rules.decide(None, [cand(0.749)], TODAY, 90) is None
    assert rules.decide(None, [cand(0.75)], TODAY, 90).asset_id == "new"
    assert rules.decide(None, [], TODAY, 90) is None


def test_better_by_the_margin():
    assert rules.decide(cur(0.80), [cand(0.87)], TODAY, 90) is None
    assert rules.decide(cur(0.80), [cand(0.88)], TODAY, 90).asset_id == "new"


def test_gap_between_changes():
    assert rules.decide(cur(0.75, changed=29), [cand(0.99)], TODAY, 90) is None
    assert rules.decide(cur(0.75, changed=30), [cand(0.99)], TODAY, 90).asset_id == "new"


def test_past_the_age_limit_changes_without_margin_or_gap():
    assert rules.decide(cur(0.99, days=90, changed=5), [cand(0.76)], TODAY, 90) is None
    assert rules.decide(cur(0.99, days=91, changed=5), [cand(0.76)], TODAY, 90).asset_id == "new"
    assert rules.decide(cur(0.99, days=91), [cand(0.7)], TODAY, 90) is None


def test_photos_past_the_limit_or_from_the_future_are_not_candidates():
    assert rules.decide(None, [cand(0.99, days=91)], TODAY, 90) is None
    assert rules.decide(None, [cand(0.99, days=-2)], TODAY, 90) is None


def test_newer_wins_at_equal_quality():
    assert rules.decide(None, [cand(0.9, 80, "a"), cand(0.9, 5, "b")], TODAY, 90).asset_id == "b"


def test_age_counts_against_the_current_photo():
    assert rules.decide(cur(0.80, days=85), [cand(0.80, days=1)], TODAY, 90).asset_id == "new"


def test_the_current_photo_is_not_a_change():
    assert rules.decide(cur(0.70), [cand(0.99, name="old")], TODAY, 90) is None


def test_manual_photo_is_kept_for_the_whole_limit():
    assert rules.decide(cur(None, manual=True, changed=90), [cand(1.0)], TODAY, 90) is None
    assert rules.decide(cur(None, manual=True, changed=91), [cand(0.8)], TODAY, 90).asset_id == "new"


def test_a_photo_no_longer_of_this_person_is_replaced_at_once():
    assert rules.decide(cur(0.99, changed=1, valid=False), [cand(0.76)], TODAY, 90).asset_id == "new"
