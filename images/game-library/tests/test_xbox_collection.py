from contextlib import closing

from gamelib import manual, review
from gamelib.db import connect
from gamelib.games import add_bundle_contents, upsert_igdb_game
from test_api_match import NOW, load, ms, ta

URL = "/v1/collection/xbox"


def test_export_requires_ready_subset_and_read_auth(client, READ, XBOX):
    assert client.get(URL).status_code == 401
    assert client.get(URL, headers=XBOX).status_code == 403
    response = client.get(URL, headers=READ)
    assert response.status_code == 503
    assert {item["id"] for item in response.json()["not_ready"]} == {"xbox-microsoft", "xbox-ta"}


def test_export_applies_ownership_corrections_and_matches_seed_metadata(client, tmp_path, READ):
    path = tmp_path / 'api.sqlite'
    original = ta("123", "Co-op Hero")
    original["fields"]["released"] = "2012-04-07"
    load(path, xbox_ta=[original, ta("321", "Sold Disc")],
         xbox_microsoft=[ms("paid", "Co-op Hero"), ms("pending", "Unsettled"), ms("free", "Unconfirmed", "free")])
    with closing(connect(str(path))) as db:
        gid = upsert_igdb_game(db, {"id": 1234, "name": "Co-op Hero", "game_type": 0}, NOW)
        for sid, key in (("xbox-ta", "123"), ("xbox-microsoft", "paid")):
            review.pin_game(db, sid, key, gid, NOW)
        reviewed = review.keep_local(db, "xbox-ta", "321", NOW)["game"]["id"]
        review.keep_local(db, "xbox-microsoft", "free", NOW)
        local = manual.create(db, {"title": "Steel Disc", "format": "disc", "platforms": ["xbox-series"]}, (), NOW)
        local_id = review.keep_local(db, "manual", local, NOW)["game"]["id"]

    def rows():
        response = client.get(URL, headers=READ)
        assert response.status_code == 200
        out = response.json()
        assert out["count"] == len(out["rows"])
        return out["rows"]

    assert rows() == [
        {"game_id": gid, "title": "Co-op Hero", "platforms": ["xbox-one"],
         "format": "digital", "ta_id": 123, "released": "2012-04-07"},
        {"game_id": local_id, "title": "Steel Disc", "platforms": ["xbox-series"],
         "format": "disc", "ta_id": None, "released": None}]
    with closing(connect(str(path))) as db:
        manual.create(db, {"copy_id": "xbox-microsoft/paid#digital", "status": "no_longer_have"},
                      ("xbox-microsoft",), NOW)
        fix = manual.create(db, {"copy_id": "xbox-ta/321#digital", "format": "disc"}, ("xbox-ta",), NOW)
    assert [r["game_id"] for r in rows()] == [local_id]
    with closing(connect(str(path))) as db:
        manual.edit(db, fix, {"status": "owned"}, NOW)
    assert {r["game_id"] for r in rows()} == {reviewed, local_id}


def test_catalog_bundle_relations_alone_do_not_grant_xbox_licenses(client, tmp_path, READ):
    path = tmp_path / "api.sqlite"
    load(path, xbox_microsoft=[ms("bundle", "Xbox Anthology")], xbox_ta=[ta("1", "Unrelated")])
    with closing(connect(str(path))) as db:
        parent = upsert_igdb_game(db, {"id": 1, "name": "Xbox Anthology", "game_type": 3}, NOW)
        children = [{"id": 2, "name": "Verified game", "game_type": 0},
                    {"id": 3, "name": "Skin", "game_type": 1}]
        for record in children:
            upsert_igdb_game(db, record, NOW)
        add_bundle_contents(db, parent, children, NOW)
        review.pin_game(db, "xbox-microsoft", "bundle", parent, NOW)
    rows = client.get(URL, headers=READ).json()["rows"]
    assert {row["title"] for row in rows} == {"Xbox Anthology"}
    assert all(row["ta_id"] is None for row in rows)


def test_overrides_and_ambiguous_seed_ids_do_not_leak_into_writes(client, tmp_path, READ):
    path = tmp_path / "api.sqlite"
    old = ta("124", "Twin Title")
    old["fields"]["released"] = "malformed"
    load(path, xbox_ta=[ta("123", "Twin Title"), old],
         xbox_microsoft=[ms("paid", "Twin Title"), ms("ignored", "Hidden Game"),
                         ms("wrongformat", "Manual Cartridge"), ms("windows", "Windows Only")])
    with closing(connect(str(path))) as db:
        gid = upsert_igdb_game(db, {"id": 1234, "name": "Twin Title", "game_type": 0}, NOW)
        for sid, key in (("xbox-ta", "123"), ("xbox-ta", "124"), ("xbox-microsoft", "paid")):
            review.pin_game(db, sid, key, gid, NOW)
        for key in ("wrongformat", "windows", "ignored"):
            review.keep_local(db, "xbox-microsoft", key, NOW)
        review.ignore(db, "xbox-microsoft", "ignored", NOW)
        for key, changes in (("wrongformat", {"format": "cartridge"}), ("windows", {"platforms": ["windows"]})):
            manual.create(db, {"copy_id": f"xbox-microsoft/{key}#digital", **changes}, ("xbox-microsoft",), NOW)
    rows = client.get(URL, headers=READ).json()["rows"]
    assert rows == []


def test_backward_compatibility_requires_same_generation_release_evidence(client, tmp_path, READ):
    path = tmp_path / "api.sqlite"
    old = ta("123", "Reissue", platform="xbox-360")
    old["fields"]["released"] = "2011-04-08"
    other = ta("456", "Reissue", platform="xbox-series")
    other["fields"]["released"] = "2024-06-12"
    receipt = ms("receipt", "Reissue")
    receipt["fields"]["gens"] = ["ConsoleGen8", "ConsoleGen9"]
    load(path, xbox_ta=[old, other], xbox_microsoft=[receipt])
    with closing(connect(str(path))) as db:
        gid = upsert_igdb_game(db, {"id": 1234, "name": "Reissue", "game_type": 0}, NOW)
        for sid, key in (("xbox-ta", "123"), ("xbox-ta", "456"), ("xbox-microsoft", "receipt")):
            review.pin_game(db, sid, key, gid, NOW)
    rows = client.get(URL, headers=READ).json()["rows"]
    assert rows == [{"game_id": gid, "title": "Reissue", "platforms": ["xbox-series"],
                     "format": "digital", "ta_id": 456, "released": "2024-06-12"}]
    with closing(connect(str(path))) as db:
        manual.create(db, {"copy_id":"xbox-microsoft/receipt#digital", "platforms":["xbox-360"]},
                      ("xbox-microsoft",), NOW)
    rows = client.get(URL, headers=READ).json()["rows"]
    assert rows == [{"game_id": gid, "title": "Reissue", "platforms": ["xbox-360"],
                     "format": "digital", "ta_id": 123, "released": "2011-04-08"}]
