# tests/test_metrics.py
from gamelib.ingest import apply_snapshot, report_failed_attempt
from gamelib.metrics import render

def val(text, name, **labels):
    want = name + "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}"
    return float([l for l in text.splitlines() if l.startswith(want + " ")][0].split()[-1])

def test_every_source_exports_from_start_up_with_zeroes(conn, T):
    m = render(conn, T("2026-12-03T10:00:00Z"))
    for s in ("steam-wishlist", "xbox-microsoft", "xbox-ta", "xbox-wishlist"):
        assert val(m, "game_library_source_data_timestamp_seconds", source=s) == 0
        assert val(m, "game_library_source_ready", source=s) == 0
        assert val(m, "game_library_source_state", source=s, state="never_imported") == 1
    assert val(m, "game_library_source_expected_interval_seconds", source="xbox-ta") == 86400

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
