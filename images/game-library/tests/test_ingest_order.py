import pytest, threading
from gamelib.ingest import apply_snapshot, IngestRefused
from gamelib.db import connect

A = {"key": "a", "title": "Alpha", "kind": "game", "fields": {"platform": "xbox-one", "ownership": "Owned", "media": "Disc", "released": None}}
B = {"key": "b", "title": "Beta", "kind": "game", "fields": {"platform": "xbox-one", "ownership": "Owned", "media": "Digital", "released": None}}

def src(conn, sid="xbox-ta"):
    return dict(conn.execute("SELECT * FROM source WHERE id=?", (sid,)).fetchone())

def test_first_snapshot_applies_and_records_everything(conn, T, snap):
    r = apply_snapshot(conn, "xbox-ta", snap("2026-12-03T13:09:41Z", [A, B]), T("2026-12-03T13:10:00Z"))
    assert (r.outcome, r.complete, r.added, r.updated, r.removed) == ("applied", True, 2, 0, 0)
    s = src(conn)
    assert s["accepted_generation"] == "2026-12-03T13:09:41.000000Z" and s["latest_complete"] == 1
    assert s["latest_attempt_outcome"] == "success"
    ids = [r[0] for r in conn.execute("SELECT copy_id FROM copy ORDER BY copy_id")]
    assert ids == ["xbox-ta/a#disc", "xbox-ta/b#digital"]

def test_older_generation_is_refused_and_rows_stand(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T13:00:00Z", [A, B]), T("2026-12-03T13:01:00Z"))
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", snap("2026-12-03T12:00:00Z", [A]), T("2026-12-03T14:00:00Z"))
    assert e.value.code == "older_generation"
    assert conn.execute("SELECT count(*) FROM entry WHERE gone_at IS NULL").fetchone()[0] == 2

def test_same_generation_same_payload_is_a_noop_in_any_notation(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T13:00:00Z", [A]), T("2026-12-03T13:01:00Z"))
    r = apply_snapshot(conn, "xbox-ta", snap("2026-12-03T05:00:00-08:00", [A]), T("2026-12-03T13:02:00Z"))
    assert r.outcome == "noop"

def test_same_generation_different_content_is_a_conflict(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T13:00:00Z", [A]), T("2026-12-03T13:01:00Z"))
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", snap("2026-12-03T13:00:00Z", [A, B]), T("2026-12-03T13:02:00Z"))
    assert e.value.code == "generation_conflict"

def test_old_rows_with_a_newer_attempt_time_cannot_record_a_success(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A]), T("2026-12-03T10:01:00Z"))
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A], attempt_at="2026-12-03T10:15:00Z"),
                       T("2026-12-03T10:16:00Z"))
    assert e.value.code == "stale_success"
    assert src(conn)["latest_attempt_at"] == "2026-12-03T10:00:00.000000Z"

def test_empty_title_keeps_the_title_the_entry_had(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A]), T("2026-12-03T10:01:00Z"))
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T11:00:00Z", [dict(A, title="")]), T("2026-12-03T11:01:00Z"))
    assert conn.execute("SELECT title FROM entry WHERE source_key='a'").fetchone()[0] == "Alpha"

def test_disc_copy_keeps_its_identifier_when_the_row_gains_a_digital_copy(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A]), T("2026-12-03T10:01:00Z"))
    both = dict(A, fields=dict(A["fields"], media="Disc & Digital"))
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T11:00:00Z", [both]), T("2026-12-03T11:01:00Z"))
    live = [r[0] for r in conn.execute("SELECT copy_id FROM copy WHERE gone_at IS NULL ORDER BY copy_id")]
    assert live == ["xbox-ta/a#digital", "xbox-ta/a#disc"]

@pytest.mark.parametrize("mutate", [
    lambda p: p.update(generation="2026-12-03T13:00:00"), lambda p: p.update(attempt_at="soon"),
    lambda p: p.update(entries="nope"), lambda p: p["entries"].append(dict(A)),
    lambda p: p.update(completeness=[1, 2])])
def test_invalid_payloads_apply_nothing(conn, T, snap, mutate):
    p = snap("2026-12-03T13:00:00Z", [dict(A)]); mutate(p)
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", p, T("2026-12-03T13:01:00Z"))
    assert e.value.code == "invalid" and conn.execute("SELECT count(*) FROM entry").fetchone()[0] == 0

def test_a_dropped_copy_is_marked_gone_and_unmapped_status_is_counted(conn, T, snap):
    both = dict(A, fields=dict(A["fields"], media="Disc & Digital", ownership="Mystery"))
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [both]), T("2026-12-03T10:01:00Z"))
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T11:00:00Z", [A]), T("2026-12-03T11:01:00Z"))
    gone = [r[0] for r in conn.execute("SELECT copy_id FROM copy WHERE gone_at IS NOT NULL")]
    assert gone == ["xbox-ta/a#digital"]
    assert conn.execute("SELECT value FROM counter WHERE name='unmapped_status' AND source_id='xbox-ta'").fetchone()[0] == 1

def test_two_snapshots_at_once_apply_in_turn(tmp_path, T, snap):
    from gamelib.db import migrate
    from gamelib.sources import REGISTRY, ensure_sources
    path = str(tmp_path / "c.sqlite"); c0 = connect(path); migrate(c0); ensure_sources(c0, REGISTRY)
    errors = []
    def push(gen):
        c = connect(path)
        try: apply_snapshot(c, "xbox-ta", snap(gen, [A]), T("2026-12-03T14:00:00Z"))
        except IngestRefused as e: errors.append(e.code)
        finally: c.close()
    ts = [threading.Thread(target=push, args=(g,)) for g in ("2026-12-03T13:00:00Z", "2026-12-03T13:05:00Z")]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert src(c0)["accepted_generation"] == "2026-12-03T13:05:00.000000Z"
    assert errors in ([], ["older_generation"])
    c0.close()


# --- F1: timestamps from the future are refused -----------------------------
from gamelib.ingest import report_failed_attempt  # noqa: E402

C = {"key": "c", "title": "Gamma", "kind": "game", "fields": {"platform": "xbox-one", "ownership": "Owned", "media": "Digital", "released": None}}

def test_a_future_generation_is_refused_and_real_data_still_applies(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A]), T("2026-12-03T10:00:30Z"))
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", snap("2026-12-04T02:00:00Z", [A, B]), T("2026-12-03T10:05:00Z"))
    assert e.value.code == "invalid"
    assert src(conn)["accepted_generation"] == "2026-12-03T10:00:00.000000Z"
    r = apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:30:00Z", [A, C]), T("2026-12-03T10:30:30Z"))
    assert (r.outcome, r.added) == ("applied", 1)

@pytest.mark.parametrize("field", ["generation", "attempt_at"])
def test_future_tolerance_boundary(conn, T, snap, field):
    now = T("2026-12-03T10:00:00Z")
    late = snap("2026-12-03T09:00:00Z", [A]); late[field] = "2026-12-03T10:05:01Z"
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", late, now)
    assert e.value.code == "invalid" and src(conn)["accepted_generation"] is None
    edge = snap("2026-12-03T09:00:00Z", [A]); edge[field] = "2026-12-03T10:05:00Z"
    assert apply_snapshot(conn, "xbox-ta", edge, now).outcome == "applied"

def test_a_future_attempt_at_on_a_snapshot_is_refused(conn, T, snap):
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A], attempt_at="2026-12-04T02:00:00Z"),
                       T("2026-12-03T10:00:30Z"))
    assert e.value.code == "invalid" and src(conn)["latest_attempt_at"] is None

def test_a_future_failure_report_is_refused(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A]), T("2026-12-03T10:00:30Z"))
    with pytest.raises(IngestRefused) as e:
        report_failed_attempt(conn, "xbox-ta", "2026-12-04T02:00:00Z", "fetch", "x", T("2026-12-03T10:05:00Z"))
    assert e.value.code == "invalid"
    assert (src(conn)["latest_attempt_outcome"], src(conn)["latest_attempt_at"]) == ("success", "2026-12-03T10:00:00.000000Z")
    assert report_failed_attempt(conn, "xbox-ta", "2026-12-03T10:10:00Z", "fetch", "x", T("2026-12-03T10:05:00Z"))


# --- F5: wrong-typed fields are invalid, never a 500 or a silent mis-mapping ---
MS = {"key": "P1", "title": "Hitman", "kind": "game",
      "fields": {"evidence": "paid", "platforms": ["Xbox"], "gens": ["ConsoleGen8"], "acquired": None, "game_key": "hitman"}}
PAG = {"proof": "pagination", "chains": [{"name": "licences", "exhausted": True}, {"name": "orders", "exhausted": True}],
       "inputs": 1, "accounted": 1}

@pytest.mark.parametrize("source, base, field, value", [
    ("xbox-ta", A, "platform", ["xbox-one"]), ("xbox-ta", A, "ownership", 1), ("xbox-ta", A, "ownership", ["Owned"]),
    ("xbox-ta", A, "media", 1),
    ("xbox-microsoft", MS, "platforms", 1), ("xbox-microsoft", MS, "platforms", "PC"),
    ("xbox-microsoft", MS, "platforms", [1]), ("xbox-microsoft", MS, "gens", "ConsoleGen8"),
    ("xbox-microsoft", MS, "evidence", {"paid": True}), ("xbox-microsoft", MS, "acquired", {"at": 1}),
    ("xbox-microsoft", MS, "game_key", 5)])
def test_wrong_typed_fields_are_invalid_and_apply_nothing(conn, T, snap, source, base, field, value):
    entry = dict(base, fields=dict(base["fields"], **{field: value}))
    p = snap("2026-12-03T13:00:00Z", [entry], completeness=PAG if source == "xbox-microsoft" else None)
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, source, p, T("2026-12-03T13:01:00Z"))
    assert e.value.code == "invalid"
    assert conn.execute("SELECT count(*) FROM entry").fetchone()[0] == 0
    assert src(conn, source)["accepted_generation"] is None

@pytest.mark.parametrize("mutate", [
    lambda p: p.update(generation="9999-12-31T23:59:59-23:59"),
    lambda p: p.update(attempt_at="0001-01-01T00:00:00+23:59"),
    lambda p: p["entries"][0].update(title="Bad \ud800 title"),
    lambda p: p["entries"][0].update(key="k\udfff")])
def test_out_of_range_timestamps_and_lone_surrogates_are_invalid(conn, T, snap, mutate):
    p = snap("2026-12-03T13:00:00Z", [dict(A)]); mutate(p)
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", p, T("2026-12-03T13:01:00Z"))
    assert e.value.code == "invalid" and conn.execute("SELECT count(*) FROM entry").fetchone()[0] == 0


# --- A snapshot's completeness block: odd shapes ------------------------------------------
@pytest.mark.parametrize("completeness", ["count", ["count"], 3, True, [], "", 0])
def test_a_completeness_that_is_not_an_object_or_null_is_invalid(conn, T, snap, completeness):
    with pytest.raises(IngestRefused) as e:
        apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A], completeness=completeness),
                       T("2026-12-03T10:01:00Z"))
    assert e.value.code == "invalid"
    assert src(conn)["accepted_generation"] is None


def test_a_non_int_expected_is_applied_as_incomplete(conn, T, snap):
    r = apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A], completeness={"proof": "count", "expected": "1"}),
                       T("2026-12-03T10:01:00Z"))
    assert (r.outcome, r.complete) == ("applied", False)
    assert (src(conn)["latest_complete"], src(conn)["last_complete_at"]) == (0, None)


def test_a_snapshot_with_null_completeness_is_applied_as_incomplete(conn, T, snap):
    r = apply_snapshot(conn, "xbox-ta", dict(snap("2026-12-03T10:00:00Z", [A]), completeness=None),
                       T("2026-12-03T10:01:00Z"))
    assert (r.outcome, r.complete) == ("applied", False)


# --- Ordering: a newer generation under an older attempt time ----------------------------
def test_a_newer_generation_with_an_older_attempt_at_applies_but_keeps_the_newer_attempt(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:00:00Z", [A], attempt_at="2026-12-03T10:30:00Z"),
                   T("2026-12-03T10:31:00Z"))
    r = apply_snapshot(conn, "xbox-ta", snap("2026-12-03T10:20:00Z", [A, B], attempt_at="2026-12-03T10:25:00Z"),
                       T("2026-12-03T10:32:00Z"))
    assert (r.outcome, r.added) == ("applied", 1)
    s = src(conn)
    assert s["accepted_generation"] == "2026-12-03T10:20:00.000000Z"
    assert s["accepted_attempt_at"] == "2026-12-03T10:25:00.000000Z"
    assert (s["latest_attempt_at"], s["latest_attempt_outcome"]) == ("2026-12-03T10:30:00.000000Z", "success")
