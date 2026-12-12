import pytest
from gamelib.ingest import apply_snapshot, IngestRefused

def W(n):  # n wishlist entries
    return [{"key": str(i), "title": f"Game {i}", "kind": "game", "fields": {"appid": i}} for i in range(n)]
ids = lambda n: {"proof": "ids", "expected": n}
live = lambda c: c.execute("SELECT count(*) FROM entry WHERE source_id='steam-wishlist' AND gone_at IS NULL").fetchone()[0]

def test_complete_generation_removes_absent_entries(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    r = apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", W(6), completeness=ids(6)), T("2026-12-03T10:15:30Z"))
    assert r.removed == 1 and live(conn) == 6

def test_incomplete_generation_never_removes_and_marks_the_source_partial(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(10), completeness=ids(10)), T("2026-12-03T10:00:30Z"))
    r = apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", W(9), completeness=ids(10)), T("2026-12-03T10:15:30Z"))
    assert (r.complete, r.removed) == (False, 0) and live(conn) == 10
    s = conn.execute("SELECT latest_complete, last_complete_at FROM source WHERE id='steam-wishlist'").fetchone()
    assert tuple(s) == (0, "2026-12-03T10:00:00.000000Z")

def test_emptying_is_held_until_forced(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    empty = snap("2026-12-03T10:15:00Z", [], completeness=ids(0))
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "steam-wishlist", empty, T("2026-12-03T10:15:30Z"))
    assert e.value.code == "held_empty" and live(conn) == 7
    held = conn.execute("SELECT held_generation, held_reason FROM source WHERE id='steam-wishlist'").fetchone()
    assert tuple(held) == ("2026-12-03T10:15:00.000000Z", "held_empty")
    r = apply_snapshot(conn, "steam-wishlist", dict(empty, force=True), T("2026-12-03T10:16:00Z"))
    assert r.removed == 7 and live(conn) == 0
    assert conn.execute("SELECT held_generation FROM source WHERE id='steam-wishlist'").fetchone()[0] is None

def test_first_ever_empty_generation_is_not_held(conn, T, snap):
    r = apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", [], completeness=ids(0)), T("2026-12-03T10:00:30Z"))
    assert r.outcome == "applied" and r.complete

# Emptying is checked before shrinking, so 11 -> 0 is held_empty, not held_shrink.
@pytest.mark.parametrize("before, after, held", [(100, 79, "held_shrink"), (100, 80, None), (40, 29, "held_shrink"),
                                                 (12, 2, None), (11, 0, "held_empty")])
def test_shrink_guard_needs_both_thresholds(conn, T, snap, before, after, held):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(before), completeness=ids(before)), T("2026-12-03T10:00:30Z"))
    nxt = snap("2026-12-03T10:15:00Z", W(after), completeness=ids(after))
    if held:
        with pytest.raises(IngestRefused) as e:
            apply_snapshot(conn, "steam-wishlist", nxt, T("2026-12-03T10:15:30Z"))
        assert e.value.code == held and live(conn) == before
    else:
        assert apply_snapshot(conn, "steam-wishlist", nxt, T("2026-12-03T10:15:30Z")).removed == before - after

def test_a_later_good_generation_clears_a_hold(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    with pytest.raises(IngestRefused):
        apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", [], completeness=ids(0)), T("2026-12-03T10:15:30Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:30:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:30:30Z"))
    assert conn.execute("SELECT held_generation FROM source WHERE id='steam-wishlist'").fetchone()[0] is None

def test_shrink_is_held_then_forced(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(40), completeness=ids(40)), T("2026-12-03T10:00:30Z"))
    nxt = snap("2026-12-03T10:15:00Z", W(20), completeness=ids(20))
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "steam-wishlist", nxt, T("2026-12-03T10:15:30Z"))
    assert e.value.code == "held_shrink"
    assert conn.execute("SELECT held_reason FROM source WHERE id='steam-wishlist'").fetchone()[0] == "held_shrink"
    r = apply_snapshot(conn, "steam-wishlist", dict(nxt, force=True), T("2026-12-03T10:16:00Z"))
    assert r.removed == 20 and live(conn) == 20

def TA(key, media):
    return {"key": key, "title": f"Game {key}", "kind": "game",
            "fields": {"platform": "xbox-one", "ownership": "Owned", "media": media, "released": None}}

def copies(c):
    return dict(c.execute("SELECT copy_id, gone_at FROM copy WHERE source_id='xbox-ta'").fetchall())

def test_removed_entries_take_their_copies_with_them(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [TA("a", "Disc"), TA("b", "Digital")]), T("2026-12-03T10:00:30Z"))
    both = copies(conn)
    assert len(both) == 2 and all(v is None for v in both.values())
    # incomplete: expects 2 but delivers 1 -> nothing is removed
    partial = snap("2026-12-03T10:15:00Z", [TA("a", "Disc")], completeness={"proof": "count", "expected": 2})
    r = apply_snapshot(conn, "xbox-ta", partial, T("2026-12-03T10:15:30Z"))
    assert (r.complete, r.removed) == (False, 0)
    assert all(v is None for v in copies(conn).values())
    # complete: only "a" remains -> "b" and its copy go
    r = apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:30:00Z", [TA("a", "Disc")]), T("2026-12-03T10:30:30Z"))
    assert r.removed == 1
    after = copies(conn)
    assert after["xbox-ta/a#disc"] is None
    assert after["xbox-ta/b#digital"] == "2026-12-03T10:30:30.000000Z"

def held(c):
    return c.execute("SELECT held_generation FROM source WHERE id='steam-wishlist'").fetchone()[0]

def test_a_stale_hold_cannot_outlive_a_newer_accepted_generation(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    g1 = snap("2026-12-03T10:15:00Z", [], completeness=ids(0))
    with pytest.raises(IngestRefused):
        apply_snapshot(conn, "steam-wishlist", g1, T("2026-12-03T10:15:30Z"))
    assert held(conn) == "2026-12-03T10:15:00.000000Z"
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:30:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:30:30Z"))
    assert held(conn) is None
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "steam-wishlist", g1, T("2026-12-03T10:31:00Z"))
    assert e.value.code == "older_generation" and held(conn) is None

def test_an_older_hold_never_replaces_a_newer_one(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    for gen in ("2026-12-03T10:30:00Z", "2026-12-03T10:15:00Z"):
        with pytest.raises(IngestRefused) as e:
            apply_snapshot(conn, "steam-wishlist", snap(gen, [], completeness=ids(0)), T("2026-12-03T10:31:00Z"))
        assert e.value.code == "held_empty"
    assert held(conn) == "2026-12-03T10:30:00.000000Z"

def test_a_held_refusal_changes_nothing_but_the_marker(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    cols = ("accepted_generation, accepted_attempt_at, latest_attempt_at, latest_attempt_outcome, last_complete_at")
    before = tuple(conn.execute(f"SELECT {cols} FROM source WHERE id='steam-wishlist'").fetchone())
    with pytest.raises(IngestRefused):
        apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", [], completeness=ids(0)), T("2026-12-03T10:15:30Z"))
    assert tuple(conn.execute(f"SELECT {cols} FROM source WHERE id='steam-wishlist'").fetchone()) == before
    assert live(conn) == 7


# --- F6: only a generation at or after the held one clears the hold ------------
def test_an_older_generation_does_not_clear_a_newer_hold(conn, T, snap):
    from gamelib.readiness import source_state
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", [], completeness=ids(0)), T("2026-12-03T10:15:30Z"))
    assert e.value.code == "held_empty"
    r = apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:10:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:16:00Z"))
    assert r.outcome == "applied"
    assert held(conn) == "2026-12-03T10:15:00.000000Z"
    assert source_state(conn, "steam-wishlist", T("2026-12-03T10:16:30Z")).state == "held"
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:30:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:30:30Z"))
    assert held(conn) is None
    assert source_state(conn, "steam-wishlist", T("2026-12-03T10:31:00Z")).state == "ok"
