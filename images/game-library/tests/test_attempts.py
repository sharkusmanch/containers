import pytest

from gamelib import ingest
from gamelib.ingest import IngestRefused, apply_snapshot, report_failed_attempt

G = [{"key": "1", "title": "Game 1", "kind": "game", "fields": {"appid": 1}}]
G2 = G + [{"key": "2", "title": "Game 2", "kind": "game", "fields": {"appid": 2}}]
ids = lambda n: {"proof": "ids", "expected": n}
def state(c):
    return tuple(c.execute("SELECT accepted_generation, latest_attempt_at, latest_attempt_outcome, last_error "
                           "FROM source WHERE id='steam-wishlist'").fetchone())

def test_failure_after_a_good_import_keeps_the_rows(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))
    assert report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "HTTP 503", T("2026-12-03T10:15:05Z"))
    assert state(conn) == ("2026-12-03T10:00:00.000000Z", "2026-12-03T10:15:00.000000Z", "failed", "fetch: HTTP 503")
    assert conn.execute("SELECT count(*) FROM entry WHERE gone_at IS NULL").fetchone()[0] == 1

def test_delayed_success_brings_rows_but_cannot_clear_a_newer_failure(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))
    report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:30:00Z", "fetch", "timeout", T("2026-12-03T10:30:05Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", G2, completeness=ids(2)), T("2026-12-03T10:31:00Z"))
    assert state(conn)[:3] == ("2026-12-03T10:15:00.000000Z", "2026-12-03T10:30:00.000000Z", "failed")
    assert conn.execute("SELECT count(*) FROM entry WHERE gone_at IS NULL").fetchone()[0] == 2

def test_delayed_failure_cannot_undo_a_later_success(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", G, completeness=ids(1)), T("2026-12-03T10:15:30Z"))
    assert not report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:00:00Z", "fetch", "late", T("2026-12-03T10:20:00Z"))
    assert state(conn)[2:] == ("success", None)

def test_a_later_success_recovers(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))
    report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:30:00Z", "fetch", "timeout", T("2026-12-03T10:30:05Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:45:00Z", G, completeness=ids(1)), T("2026-12-03T10:45:30Z"))
    assert state(conn)[1:] == ("2026-12-03T10:45:00.000000Z", "success", None)

def test_failure_before_any_import_is_recorded(conn, T):
    assert report_failed_attempt(conn, "xbox-ta", "2026-12-03T13:07:00Z", "login", "session expired", T("2026-12-03T13:07:30Z"))
    row = conn.execute("SELECT accepted_generation, latest_attempt_at, latest_attempt_outcome, last_error "
                       "FROM source WHERE id='xbox-ta'").fetchone()
    assert tuple(row) == (None, "2026-12-03T13:07:00.000000Z", "failed", "login: session expired")
    assert conn.execute("SELECT count(*) FROM entry").fetchone()[0] == 0

# --- F12: on an attempt_at tie, whichever arrived first stands ("later than" replaces) ---
def test_tie_success_then_failure_keeps_the_success(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", G, completeness=ids(1)), T("2026-12-03T10:15:30Z"))
    assert not report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "x", T("2026-12-03T10:15:40Z"))
    assert state(conn) == ("2026-12-03T10:15:00.000000Z", "2026-12-03T10:15:00.000000Z", "success", None)

def test_tie_failure_then_success_keeps_the_failure(conn, T, snap):
    assert report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "x", T("2026-12-03T10:15:30Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", G, completeness=ids(1)), T("2026-12-03T10:15:40Z"))
    assert state(conn) == ("2026-12-03T10:15:00.000000Z", "2026-12-03T10:15:00.000000Z", "failed", "fetch: x")


# --- An error raised after SQLite has already rolled back surfaces as itself ------------
class _AfterRollback(Exception):
    pass


def test_apply_error_after_sqlite_rolled_back_surfaces_as_itself(conn, T, snap, monkeypatch):
    def apply_then_fail(c, *args, **kwargs):
        c.execute("ROLLBACK")  # as SQLite does itself on, e.g., SQLITE_FULL
        raise _AfterRollback("disk full")
    monkeypatch.setattr(ingest, "_apply", apply_then_fail)
    with pytest.raises(_AfterRollback):
        apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))
    assert not conn.in_transaction


def test_refusal_after_sqlite_rolled_back_surfaces_as_itself(conn, T, snap, monkeypatch):
    def apply_then_refuse(c, *args, **kwargs):
        c.execute("ROLLBACK")
        raise ingest.IngestRefused("stale", "older than the accepted generation")
    monkeypatch.setattr(ingest, "_apply", apply_then_refuse)
    with pytest.raises(ingest.IngestRefused):
        apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))


def test_failure_report_error_after_sqlite_rolled_back_surfaces_as_itself(conn, T, monkeypatch):
    def fmt_then_fail(ts):
        conn.execute("ROLLBACK")
        raise _AfterRollback("disk full")
    monkeypatch.setattr(ingest, "fmt_ts", fmt_then_fail)
    with pytest.raises(_AfterRollback):
        report_failed_attempt(conn, "xbox-ta", "2026-12-03T13:07:00Z", "login", "x", T("2026-12-03T13:07:30Z"))


# --- last_error, refusals, unknown source, equal timestamps -------------------------------
def test_a_delayed_success_leaves_the_newer_failures_last_error(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))
    report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:30:00Z", "fetch", "timeout", T("2026-12-03T10:30:05Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:15:00Z", G2, completeness=ids(2)), T("2026-12-03T10:31:00Z"))
    assert state(conn)[3] == "fetch: timeout"


def test_a_later_success_clears_last_error(conn, T, snap):
    report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:30:00Z", "fetch", "timeout", T("2026-12-03T10:30:05Z"))
    assert state(conn)[3] == "fetch: timeout"
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:45:00Z", G, completeness=ids(1)), T("2026-12-03T10:45:30Z"))
    assert state(conn)[3] is None


@pytest.mark.parametrize("bad", ["", "yesterday", "2026-12-03T10:15:00", "2026-12-03", None, 17])
def test_a_failure_report_with_an_invalid_timestamp_is_refused_and_changes_nothing(conn, T, snap, bad):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))
    before = state(conn)
    with pytest.raises(IngestRefused) as e:
        report_failed_attempt(conn, "steam-wishlist", bad, "fetch", "x", T("2026-12-03T10:15:05Z"))
    assert e.value.code == "invalid"
    assert state(conn) == before
    assert not conn.in_transaction


def test_a_failure_report_for_an_unknown_source_raises_key_error_and_leaves_no_transaction(conn, T):
    with pytest.raises(KeyError):
        report_failed_attempt(conn, "no-such-source", "2026-12-03T10:15:00Z", "fetch", "x", T("2026-12-03T10:15:05Z"))
    assert not conn.in_transaction


def test_two_failures_with_the_same_attempt_time_keep_the_first(conn, T):
    assert report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "first", T("2026-12-03T10:15:30Z"))
    assert not report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "second", T("2026-12-03T10:15:40Z"))
    assert state(conn) == (None, "2026-12-03T10:15:00.000000Z", "failed", "fetch: first")


def test_the_same_instant_in_another_notation_is_equal(conn, T):
    assert report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "first", T("2026-12-03T10:15:30Z"))
    assert not report_failed_attempt(conn, "steam-wishlist", "2026-12-03T02:15:00-08:00", "fetch", "second", T("2026-12-03T10:15:40Z"))
    assert state(conn)[3] == "fetch: first"


def test_a_snapshot_for_an_unknown_source_raises_key_error_before_touching_the_database(conn, T, snap):
    with pytest.raises(KeyError):
        apply_snapshot(conn, "no-such-source", snap("2026-12-03T10:00:00Z", G, completeness=ids(1)), T("2026-12-03T10:00:30Z"))
    assert not conn.in_transaction
