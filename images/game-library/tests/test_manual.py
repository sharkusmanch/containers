import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from gamelib.api import create_app
from gamelib.config import Settings
from gamelib.db import connect
from gamelib.timeutil import parse_ts


def _ta(client, headers, snap, ts, media):
    entry = {"key": "123", "title": "Halo", "kind": "game",
             "fields": {"platform": "Xbox One", "ownership": "Owned", "media": media}}
    r = client.put("/v1/sources/xbox-ta/snapshot", json=snap(ts, [entry]), headers=headers)
    assert r.status_code == 200, r.json()


def _create(client, headers, **fields):
    r = client.post("/v1/manual", json=fields, headers=headers)
    assert r.status_code == 201, r.json()
    return r.json()["id"]


def _match(client, headers, title="Halo"):
    r = client.get("/v1/match", params={"title": title}, headers=headers)
    assert r.status_code == 200, r.json()
    return r.json()


def test_manual_is_ready_without_a_snapshot(client, READ, set_now):
    for now in ("2026-12-03T10:00:00Z", "2027-01-03T10:00:00Z"):
        set_now(now)
        response = client.get("/v1/titles?require=manual", headers=READ)
        assert response.status_code == 200
        states = {s["id"]: s for s in response.json()["sources"]}
        assert (states["manual"]["state"], states["manual"]["entries"],
                states["manual"]["latest_complete"]) == ("ok", 0, True)
        assert states["xbox-ta"]["state"] == "never_imported"


def test_manual_source_rejects_snapshot_and_attempt_ingest(tmp_path, snap):
    settings = Settings(str(tmp_path / "manual.sqlite"), frozenset(), frozenset(),
                        {"manual": frozenset({"push"})}, ("manual",), 100_000, 8080)
    with TestClient(create_app(settings, clock=lambda: parse_ts("2026-12-03T10:00:00Z"))) as client:
        headers = {"Authorization": "Bearer push"}
        assert client.put("/v1/sources/manual/snapshot", headers=headers,
                          json=snap("2026-12-03T10:00:00Z", [])).status_code == 403
        assert client.post("/v1/sources/manual/attempts", headers=headers,
                           json={"outcome": "failed", "attempt_at": "2026-12-03T10:00:00Z"}).status_code == 403


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/v1/manual", {"title": "Halo", "format": "disc"}),
    ("PATCH", "/v1/manual/1", {"status": "subscription"}),
    ("DELETE", "/v1/manual/1", None),
    ("POST", "/v1/aliases", {"game_id": 1, "alias": "Halo"}),
])
def test_manual_writes_are_admin_only(client, READ, XBOX, method, path, body):
    assert client.request(method, path, json=body).status_code == 401
    for headers in (READ, XBOX):
        assert client.request(method, path, json=body, headers=headers).status_code == 403


@pytest.mark.parametrize("fields", [
    [], {}, {"title": " ", "format": "disc"}, {"title": "Halo", "format": "book"},
    {"title": "Halo", "format": "disc", "status": []},
    {"title": "Halo", "format": "disc", "platforms": ["PS5 "]},
    {"title": "Halo", "format": "disc", "storefront": "shop"},
    {"title": "Halo", "format": "disc", "acquired_at": "2026-02-29"},
    {"title": "Halo", "format": "disc", "status_detail": "\ud800"},
    {"copy_id": "xbox-ta/123#disc"},
    {"copy_id": "xbox-ta/123#disc", "title": "Retarget", "status": "owned"},
])
def test_manual_create_validates_before_writing(client, ADMIN, READ, fields):
    assert client.post("/v1/manual", content=json.dumps(fields), headers=ADMIN).status_code == 422
    assert client.get("/v1/titles", headers=READ).json()["rows"] == []


def test_manual_copy_uses_ordinary_answers_and_can_be_edited_or_deleted(client, ADMIN, READ):
    manual_id = _create(client, ADMIN, title="  Moonlight Knight  ", format="cartridge",
                        platforms=["switch"], storefront="retail", acquired_at="2026-05-10")
    title = "Moonlight Knight"
    answer = _match(client, READ, title)
    assert answer["verdict"] == "owned"
    game_id = answer["game"]["id"]
    copy = client.get(f"/v1/games/{game_id}", headers=READ).json()["owned"][0]
    assert (copy["copy_id"], copy["source"], copy["format"], copy["platforms"], copy["acquired_at"]) == (
        f"manual/{manual_id}#cartridge", "manual", "cartridge", ["switch"], "2026-05-10")
    assert copy["platform_basis"] == "observed"
    assert client.get("/v1/titles?exclude_format=cartridge", headers=READ).json()["rows"] == []

    endpoint = f"/v1/manual/{manual_id}"
    assert client.patch(endpoint, headers=ADMIN, json={"copy_id": copy["copy_id"]}).status_code == 422
    updated = client.patch(endpoint, headers=ADMIN, json={
        "title": "Moonlight Quest", "format": "digital", "status": "subscription", "acquired_at": None})
    assert updated.status_code == 200 and updated.json()["id"] == manual_id
    answer = _match(client, READ, "Moonlight Quest")
    assert answer["game"]["id"] == game_id
    assert answer["verdict"] == "subscription"
    assert answer["owned"][0]["copy_id"] == f"manual/{manual_id}#digital"
    assert answer["owned"][0]["acquired_at"] is None
    assert client.get("/v1/games?format=digital&status=subscription&platform=switch",
                      headers=READ).json()["total"] == 1
    assert client.get("/v1/games?format=cartridge", headers=READ).json()["total"] == 0

    assert client.delete(endpoint, headers=ADMIN).status_code == 204
    assert _match(client, READ, "Moonlight Quest")["verdict"] == "none"
    assert client.delete(endpoint, headers=ADMIN).status_code == 404


def test_corrected_disc_leaves_the_digital_copy_owned(client, ADMIN, READ, XBOX, snap):
    _ta(client, XBOX, snap, "2026-12-03T09:58:00Z", "Disc")
    copy_id = _match(client, READ)["owned"][0]["copy_id"]
    assert copy_id == "xbox-ta/123#disc"
    manual_id = _create(client, ADMIN, copy_id=copy_id, status="no_longer_have", platforms=["xbox-360"])
    duplicate = client.post("/v1/manual", headers=ADMIN, json={"copy_id": copy_id, "status": "subscription"})
    assert duplicate.status_code == 409
    _ta(client, XBOX, snap, "2026-12-03T09:59:00Z", "Disc & Digital")

    answer = _match(client, READ)
    assert answer["verdict"] == "owned" and answer["in_library"]
    detail = client.get(f"/v1/games/{answer['game']['id']}", headers=READ).json()
    assert [(c["copy_id"], c["status"], c["platforms"]) for c in detail["owned"]] == [
        ("xbox-ta/123#digital", "owned", ["xbox-one"]),
        ("xbox-ta/123#disc", "no_longer_have", ["xbox-360"]),
    ]
    titles = client.get("/v1/titles?status=no_longer_have&exclude_format=digital", headers=READ)
    assert [(r["title"], r["platforms"]) for r in titles.json()["rows"]] == [("Halo", ["xbox-360"])]
    assert client.get("/v1/titles?exclude_format=digital", headers=READ).json()["rows"] == []
    assert client.get("/v1/games?status=owned&format=disc", headers=READ).json()["total"] == 0

    assert client.patch(f"/v1/manual/{manual_id}", headers=ADMIN,
                        json={"format": "cartridge", "status_detail": "Sold"}).status_code == 200
    copy = next(c for c in _match(client, READ)["owned"] if c["copy_id"] == copy_id)
    assert (copy["format"], copy["status"], copy["status_detail"]) == ("cartridge", "no_longer_have", "Sold")
    assert client.delete(f"/v1/manual/{manual_id}", headers=ADMIN).status_code == 204
    copy = next(c for c in _match(client, READ)["owned"] if c["copy_id"] == copy_id)
    assert (copy["format"], copy["status"], copy["status_detail"]) == ("disc", "owned", "Owned")


def test_correction_lapses_when_format_changes_and_reactivates_when_it_returns(client, ADMIN, READ, XBOX, snap):
    _ta(client, XBOX, snap, "2026-12-03T09:57:00Z", "Disc")
    copy_id = "xbox-ta/123#disc"
    manual_id = _create(client, ADMIN, copy_id=copy_id, status="no_longer_have")
    _ta(client, XBOX, snap, "2026-12-03T09:58:00Z", "Digital")
    copy, = _match(client, READ)["owned"]
    assert (copy["copy_id"], copy["status"]) == ("xbox-ta/123#digital", "owned")
    review_path = "/v1/review?source=xbox-ta&limit=1"
    review = client.get(review_path, headers=READ).json()
    item, = review["entries"]
    assert (review["total"], item["state"], item["manual_id"], item["copy_id"]) == (
        1, "lapsed_correction", manual_id, copy_id)
    absent = client.post("/v1/manual", headers=ADMIN, json={"copy_id": copy_id, "status": "subscription"})
    assert absent.status_code == 404

    _ta(client, XBOX, snap, "2026-12-03T09:59:00Z", "Disc")
    assert _match(client, READ)["verdict"] == "no_longer_have"
    assert client.get(review_path, headers=READ).json()["total"] == 0


def test_manual_records_survive_restart_and_respect_disabled_sources(tmp_path, ADMIN, READ, XBOX, snap):
    path = str(tmp_path / "manual.sqlite")

    def start(sources):
        settings = Settings(path, frozenset({"read-tok"}), frozenset({"admin-tok"}),
                            {"xbox-ta": frozenset({"xbox-tok"})}, sources, 100_000, 8080)
        return TestClient(create_app(settings, clock=lambda: parse_ts("2026-12-03T10:00:00Z")))

    both = ("manual", "xbox-ta")
    with start(both) as client:
        _ta(client, XBOX, snap, "2026-12-03T09:57:00Z", "Disc")
        manual_id = _create(client, ADMIN, title="Moonlight Knight", format="disc")
        _create(client, ADMIN, copy_id="xbox-ta/123#disc", status="no_longer_have")
    with start(both) as client:
        assert _match(client, READ)["verdict"] == "no_longer_have"
        answer = _match(client, READ, "Moonlight Knight")
        game_id = answer["game"]["id"]
        assert answer["owned"][0]["copy_id"] == f"manual/{manual_id}#disc"
        with closing(connect(path)) as c:
            assert c.execute("SELECT status FROM copy WHERE copy_id='xbox-ta/123#disc'").fetchone()[0] == "owned"
    with start(("manual",)) as client:
        assert _match(client, READ)["verdict"] == "none"
        assert client.get("/v1/review", headers=READ).json()["total"] == 0
        disabled = client.post("/v1/manual", headers=ADMIN,
                               json={"copy_id": "xbox-ta/123#disc", "status": "no_longer_have"})
        assert disabled.status_code == 404
    with start(("xbox-ta",)) as client:
        assert _match(client, READ)["verdict"] == "owned"
        assert _match(client, READ, "Moonlight Knight")["verdict"] == "none"
        assert client.get(f"/v1/games/{game_id}", headers=READ).status_code == 404
        assert client.patch(f"/v1/manual/{manual_id}", headers=ADMIN,
                            json={"status": "subscription"}).status_code == 404


def test_alias_matches_and_idempotently_attaches_to_a_stable_game(client, ADMIN, READ):
    manual_id = _create(client, ADMIN, title="Moonlight Knight", format="cartridge")
    gid = _match(client, READ, "Moonlight Knight")["game"]["id"]
    alias = {"game_id": gid, "alias": "Lunar Champion"}
    assert client.post("/v1/aliases", headers=ADMIN, json=alias).status_code == 409
    pinned = client.post(f"/v1/review/manual/{manual_id}", headers=ADMIN, json={"keep_local": True})
    assert pinned.status_code == 200, pinned.json()
    for spelling in ("Lunar Champion", "  Lúnar Champion™  "):
        assert client.post("/v1/aliases", headers=ADMIN, json={**alias, "alias": spelling}).status_code == 200
    answer = _match(client, READ, "Lunar Champion")
    assert (answer["game"]["id"], answer["rule"], answer["verdict"]) == (gid, "exact-alias", "owned")
    details = client.get(f"/v1/games/{gid}", headers=READ).json()
    assert [a for a in details["aliases"] if a["kind"] == "manual"] == [
        {"kind": "manual", "alias": "lunar champion"}]
    assert client.post("/v1/aliases", headers=ADMIN, json={**alias, "alias": "   "}).status_code == 422
    assert client.post("/v1/aliases", headers=ADMIN, json={**alias, "game_id": 99999}).status_code == 404


def test_replacing_platforms_does_not_claim_store_licence(client, ADMIN, READ, XBOX, snap):
    ts = "2026-12-03T09:58:00Z"
    entry = {"key": "P1", "title": "Halo", "kind": "game",
             "fields": {"platforms": ["Xbox"], "gens": ["ConsoleGen8"], "evidence": "paid"}}
    proof = {"proof": "pagination", "inputs": 1, "accounted": 1,
             "chains": [{"name": name, "exhausted": True} for name in ("licences", "orders")]}
    added = client.put("/v1/sources/xbox-microsoft/snapshot", headers=XBOX,
                       json=snap(ts, [entry], completeness=proof))
    assert added.status_code == 200, added.json()
    correction_id = _create(client, ADMIN, copy_id="xbox-microsoft/P1#digital", status_detail="Gift")
    assert _match(client, READ)["owned"][0]["platform_basis"] == "licensed"

    edit = client.patch(f"/v1/manual/{correction_id}", json={"platforms": ["xbox-360"]}, headers=ADMIN)
    assert edit.status_code == 200, edit.json()
    copy, = _match(client, READ)["owned"]
    assert (copy["platforms"], copy["platform_basis"], copy["status"], copy["evidence"]) == (
        ["xbox-360"], "observed", "owned", "paid")


def test_manual_retitle_updates_same_identity_provisional_display(client, ADMIN, READ):
    manual_id = _create(client, ADMIN, title="Moonlight Knight", format="disc")
    before = _match(client, READ, "Moonlight Knight")["game"]
    changed = client.patch(f"/v1/manual/{manual_id}", headers=ADMIN, json={"title": "Moonlight KNIGHT"})
    assert changed.status_code == 200, changed.json()
    after = _match(client, READ, "Moonlight Knight")["game"]
    assert after == {**before, "name": "Moonlight KNIGHT"}
