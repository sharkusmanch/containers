# tests/test_metrics.py
from gamelib.ingest import apply_snapshot, report_failed_attempt
from gamelib.metrics import render

def val(text, name, **labels):
    want = name + "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}"
    return float([l for l in text.splitlines() if l.startswith(want + " ")][0].split()[-1])

def test_every_source_exports_from_start_up_with_zeroes(conn, T):
    m = render(conn, T("2026-12-03T10:00:00Z"))
    for s in ("steam", "steam-wishlist", "xbox-microsoft", "xbox-ta", "xbox-wishlist"):
        assert val(m, "game_library_source_data_timestamp_seconds", source=s) == 0
        assert val(m, "game_library_source_ready", source=s) == 0
        assert val(m, "game_library_source_state", source=s, state="never_imported") == 1
    assert val(m, "game_library_source_expected_interval_seconds", source="xbox-ta") == 0
    assert val(m, "game_library_source_expected_interval_seconds", source="steam") == 86400
    assert val(m, "game_library_source_expected_interval_seconds", source="manual") == 0
    assert val(m, "game_library_source_entries", source="manual", list="library") == 0
    assert val(m, "game_library_source_ready", source="manual") == 1

def test_values_after_an_import_and_a_failure(conn, T, snap):
    e = [{"key": "1", "title": "", "kind": "game", "fields": {"appid": 1}}, {"key": "2", "title": "B", "kind": "game", "fields": {"appid": 2}}]
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T10:00:00Z", e, completeness={"proof": "ids", "expected": 2}), T("2026-12-03T10:00:30Z"))
    m = render(conn, T("2026-12-03T10:01:00Z"))
    assert val(m, "game_library_source_data_timestamp_seconds", source="steam-wishlist") == 1796292000
    assert val(m, "game_library_source_untitled_entries", source="steam-wishlist") == 1
    assert val(m, "game_library_source_entries", source="steam-wishlist", list="wishlist") == 2
    assert val(m, "game_library_source_latest_complete", source="steam-wishlist") == 1
    report_failed_attempt(conn, "steam-wishlist", "2026-12-03T10:15:00Z", "fetch", "x", T("2026-12-03T10:15:05Z"))
    m = render(conn, T("2026-12-03T10:16:00Z"))
    assert val(m, "game_library_source_last_attempt_failed", source="steam-wishlist") == 1
    assert val(m, "game_library_source_last_success_timestamp_seconds", source="steam-wishlist") == 1796292000

def test_unmapped_labels_are_counted(conn, T, snap):
    row = {"key": "1", "title": "T", "kind": "game", "fields": {"platform": "xbox-one", "ownership": "Borrowed", "media": "Disc", "released": None}}
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T13:00:00Z", [row]), T("2026-12-03T13:01:00Z"))
    assert val(render(conn, T("2026-12-03T13:02:00Z")), "game_library_unmapped_status_total", source="xbox-ta") == 1

def test_metrics_endpoint_needs_no_token(client):
    r = client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "game_library_source_ready" in r.text


def test_resolution_overdue_counts_only_work_the_resolver_has_let_slip(conn, T, snap):
    """I2: present, not-ignored entries with no resolution, or pending with no wait set or a wait that ended more
    than an hour ago. An untitled entry waiting out its daily retry is not overdue; ignored entries never are."""
    now = T("2026-12-04T12:00:00Z")
    keys = ("fresh", "late", "grace", "waiting", "missing", "ignored", "gone", "done")
    rows = [{"key": k, "title": "" if k == "waiting" else k.title(), "kind": "game",
             "fields": {"platform": "xbox-one", "ownership": "Owned", "media": "Disc", "released": None}} for k in keys]
    apply_snapshot(conn, "xbox-ta", snap("2026-12-04T10:00:00Z", rows), T("2026-12-04T10:00:30Z"))
    assert val(render(conn, now), "game_library_resolution_overdue", source="xbox-ta") == 8  # all pending, no wait set

    def wait_until(key, ts):
        conn.execute("UPDATE resolution SET next_try_at = ? WHERE source_key = ?", (ts, key))
    wait_until("late", "2026-12-04T10:00:00.000000Z")  # two hours ago
    wait_until("grace", "2026-12-04T11:30:00.000000Z")  # half an hour ago: the resolver may be on its way
    wait_until("waiting", "2026-12-05T10:00:00.000000Z")  # the untitled entry's daily retry
    conn.execute("DELETE FROM resolution WHERE source_key = 'missing'")
    conn.execute("INSERT INTO entry_override (source_id, source_key, ignored, updated_at) "
                 "VALUES ('xbox-ta', 'ignored', 1, '2026-12-04T10:00:00.000000Z')")
    conn.execute("UPDATE entry SET gone_at = '2026-12-04T11:00:00.000000Z' WHERE source_key = 'gone'")
    conn.execute("UPDATE resolution SET state = 'local', next_try_at = '2026-11-01T00:00:00.000000Z' "
                 "WHERE source_key = 'done'")  # only pending entries count, not a local one due its retry
    m = render(conn, now)
    assert val(m, "game_library_resolution_overdue", source="xbox-ta") == 3  # fresh, late, missing
    assert val(m, "game_library_resolution_overdue", source="steam-wishlist") == 0
    assert "# TYPE game_library_resolution_overdue gauge" in m


def test_a_source_left_out_of_sources_is_omitted_from_every_series(conn, T):
    m = render(conn, T("2026-12-03T10:00:00Z"), frozenset({"steam-wishlist"}))
    assert 'source="steam-wishlist"' in m
    for other in ("steam", "xbox-ta", "xbox-microsoft", "xbox-wishlist", "manual"):
        assert f'source="{other}"' not in m
    assert val(m, "game_library_source_ready", source="steam-wishlist") == 0
    assert "# TYPE game_library_source_ready gauge" in m  # the series headers stay


def test_a_disabled_source_is_omitted_from_the_metrics_endpoint(tmp_path, clock_state):
    """The source row stays in the database after the source is switched off; /metrics must not export it."""
    from fastapi.testclient import TestClient
    from gamelib.api import create_app
    from gamelib.config import Settings
    path = str(tmp_path / "m.sqlite")
    settings = lambda sources: Settings(path, frozenset({"r"}), frozenset(), {"steam-wishlist": frozenset({"f"})},
                                        sources, 100_000, 8080)
    with TestClient(create_app(settings(("steam-wishlist", "xbox-wishlist")), clock=lambda: clock_state["now"])) as c:
        assert val(c.get("/metrics").text, "game_library_source_ready", source="xbox-wishlist") == 0
    with TestClient(create_app(settings(("steam-wishlist",)), clock=lambda: clock_state["now"])) as c:
        text = c.get("/metrics").text
    assert val(text, "game_library_source_ready", source="steam-wishlist") == 0
    assert 'source="xbox-wishlist"' not in text


def test_state_series_lists_every_state_in_the_published_order(conn, T):
    from gamelib.readiness import STATES
    assert STATES == ("never_imported", "failed", "held", "partial", "titles_pending", "stale", "ok")
    lines = [l for l in render(conn, T("2026-12-03T10:00:00Z")).splitlines()
             if l.startswith('game_library_source_state{source="steam"')]
    assert [l.split('state="')[1].split('"')[0] for l in lines] == list(STATES)
