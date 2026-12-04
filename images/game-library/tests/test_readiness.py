# tests/test_readiness.py
import pytest
from gamelib.ingest import apply_snapshot, report_failed_attempt, IngestRefused
from gamelib.readiness import source_state, all_states
from gamelib.overrides import set_title, set_ignored, UnknownEntry

def W(n, untitled=()):
    return [{"key": str(i), "title": "" if i in untitled else f"Game {i}", "kind": "game", "fields": {"appid": i}} for i in range(n)]
ids = lambda n: {"proof": "ids", "expected": n}
st = lambda c, T, at: source_state(c, "steam-wishlist", T(at)).state

def test_never_imported_then_ok(conn, T, snap):
    assert st(conn, T, "2026-12-03T10:00:00Z") == "never_imported"
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    s = source_state(conn, "steam-wishlist", T("2026-12-03T10:05:00Z"))
    assert (s.state, s.entries, s.latest_complete, s.data_at) == ("ok", 7, True, "2026-12-03T10:00:00.000000Z")

def test_partial_immediately_after_a_good_import(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(10), completeness=ids(10)), T("2026-12-03T10:00:30Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", W(9), completeness=ids(10)), T("2026-12-03T10:15:30Z"))
    assert st(conn, T, "2026-12-03T10:15:31Z") == "partial"

def test_titles_pending_then_title_or_ignore_clears_it_and_survives_reimport(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(10, untitled={9}), completeness=ids(10)), T("2026-12-03T10:00:30Z"))
    s = source_state(conn, "steam-wishlist", T("2026-12-03T10:01:00Z"))
    assert (s.state, s.untitled_count, s.reason) == ("titles_pending", 1, "1 untitled")
    set_title(conn, "steam-wishlist", "9", "Hidden Gem", T("2026-12-03T10:02:00Z"))
    assert st(conn, T, "2026-12-03T10:02:01Z") == "ok"
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", W(10, untitled={9}), completeness=ids(10)), T("2026-12-03T10:15:30Z"))
    assert st(conn, T, "2026-12-03T10:15:31Z") == "ok"
    set_title(conn, "steam-wishlist", "9", "", T("2026-12-03T10:16:00Z"))
    assert st(conn, T, "2026-12-03T10:16:01Z") == "titles_pending"
    set_ignored(conn, "steam-wishlist", "9", True, T("2026-12-03T10:17:00Z"))
    s = source_state(conn, "steam-wishlist", T("2026-12-03T10:17:01Z"))
    assert (s.state, s.entries) == ("ok", 9)

def test_whitespace_title_is_untitled(conn, T, snap):
    e = W(2); e[1]["title"] = "   "
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", e, completeness=ids(2)), T("2026-12-03T10:00:30Z"))
    assert st(conn, T, "2026-12-03T10:01:00Z") == "titles_pending"

def test_an_entry_that_had_a_title_stays_titled(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(10), completeness=ids(10)), T("2026-12-03T10:00:30Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", W(10, untitled={9}), completeness=ids(10)), T("2026-12-03T10:15:30Z"))
    assert st(conn, T, "2026-12-03T10:15:31Z") == "ok"

def test_failed_beats_everything_but_never_imported(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "HTTP 503", T("2026-12-03T10:15:05Z"))
    s = source_state(conn, "steam-wishlist", T("2026-12-03T10:15:06Z"))
    assert (s.state, s.reason, s.entries) == ("failed", "fetch: HTTP 503", 7)

def test_held(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    with pytest.raises(IngestRefused):
        apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", [], completeness=ids(0)), T("2026-12-03T10:15:30Z"))
    s = source_state(conn, "steam-wishlist", T("2026-12-03T10:15:31Z"))
    assert (s.state, s.reason) == ("held", "held_empty")

@pytest.mark.parametrize("at, state", [("2026-12-03T10:30:00Z", "ok"), ("2026-12-03T10:30:01Z", "stale")])
def test_stale_is_judged_on_the_data_time(conn, T, snap, at, state):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:29:00Z"))
    assert st(conn, T, at) == state

def test_state_survives_reopening_the_database(tmp_path, T, snap):
    from gamelib.db import connect, migrate
    from gamelib.sources import REGISTRY, ensure_sources
    p = str(tmp_path / "r.sqlite"); c = connect(p); migrate(c); ensure_sources(c, REGISTRY)
    apply_snapshot(c, "steam-wishlist", snap("2026-12-03T10:00:00Z", W(7), completeness=ids(7)), T("2026-12-03T10:00:30Z"))
    report_failed_attempt(c, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "x", T("2026-12-03T10:15:05Z")); c.close()
    assert source_state(connect(p), "steam-wishlist", T("2026-12-03T10:16:00Z")).state == "failed"

def test_overrides_need_an_existing_entry_and_all_states_lists_every_source(conn, T):
    with pytest.raises(UnknownEntry):
        set_title(conn, "steam-wishlist", "404", "X", T("2026-12-03T10:00:00Z"))
    assert [s.id for s in all_states(conn, T("2026-12-03T10:00:00Z"))] == [
        "manual", "steam", "steam-wishlist", "xbox-microsoft", "xbox-ta", "xbox-wishlist"]
