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
         "format": "digital", "ta_id": 123, "released": "2012-04-07", "release_year": None},
        {"game_id": local_id, "title": "Steel Disc", "platforms": ["xbox-series"],
         "format": "disc", "ta_id": None, "released": None, "release_year": None}]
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


def test_backward_compatibility_requires_sku_specific_generation_evidence(client, tmp_path, READ):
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
    assert rows == []
    with closing(connect(str(path))) as db:
        manual.create(db, {"copy_id":"xbox-microsoft/receipt#digital", "platforms":["xbox-360"]},
                      ("xbox-microsoft",), NOW)
    rows = client.get(URL, headers=READ).json()["rows"]
    assert rows == [{"game_id": gid, "title": "Reissue", "platforms": ["xbox-360"],
                     "format": "digital", "ta_id": 123, "released": "2011-04-08",
                     "release_year": None}]


# --- contract v0.9.0 section 4: release_year ----------------------------------------------------------------

Y = lambda year: (year - 1970) * 31557600 + 86400 * 40

def export_fixture(path):
    seeded = ta("123", "Dated Seed Game", media="Disc")
    seeded["fields"]["released"] = "2016-05-13"
    old360 = ta("360", "Old Classic", platform="xbox-360")
    series = ms("new", "New Release")
    series["fields"]["gens"] = ["ConsoleGen9"]
    both = ms("both", "Dated Seed Game")
    both["fields"]["gens"] = ["ConsoleGen8", "ConsoleGen9"]
    legacy = ms("legacy", "Legacy Port")
    legacy["fields"]["gens"] = ["ConsoleGen8"]
    load(path, xbox_ta=[seeded, old360, ta("gp", "Pass Game", ownership="Xbox Game Pass")],
         xbox_microsoft=[series, both, legacy, ms("free", "Free Thing", "free")])
    with closing(connect(str(path))) as db:
        ids = {}
        for igdb, name, year in ((1, "Dated Seed Game", 2016), (2, "New Release", 2025), (3, "Legacy Port", 2009),
                                 (4, "Old Classic", 2007), (5, "Pass Game", 2020), (6, "Free Thing", None)):
            rec = {"id": igdb, "name": name, "game_type": 0}
            if year:
                rec["first_release_date"] = Y(year)
            ids[name] = upsert_igdb_game(db, rec, NOW)
        for sid, key, name in (("xbox-ta", "123", "Dated Seed Game"), ("xbox-microsoft", "both", "Dated Seed Game"),
                               ("xbox-microsoft", "new", "New Release"), ("xbox-microsoft", "legacy", "Legacy Port"),
                               ("xbox-ta", "360", "Old Classic"), ("xbox-ta", "gp", "Pass Game"),
                               ("xbox-microsoft", "free", "Free Thing")):
            review.pin_game(db, sid, key, ids[name], NOW)
        manual.create(db, {"copy_id": "xbox-ta/360#digital", "status": "owned"}, ("xbox-ta",), NOW)
        rec = manual.create(db, {"title": "Shelf Disc", "format": "disc", "platforms": ["xbox-one"]}, (), NOW)
        ids["Shelf Disc"] = review.keep_local(db, "manual", rec, NOW)["game"]["id"]
    return ids


def test_rows_gain_only_the_igdb_release_year(client, tmp_path, READ):
    """The row set and every existing field are exactly what v0.8.0 exported for this fixture (captured from
    it); the only addition is `release_year`, IGDB's first release year on any platform (null when unknown,
    as for a kept-local game)."""
    ids = export_fixture(tmp_path / "api.sqlite")
    response = client.get(URL, headers=READ)
    assert response.status_code == 200
    body = response.json()
    v080 = [
        {"game_id": ids["Dated Seed Game"], "title": "Dated Seed Game", "platforms": ["xbox-one"],
         "format": "digital", "ta_id": 123, "released": "2016-05-13"},
        {"game_id": ids["Dated Seed Game"], "title": "Dated Seed Game", "platforms": ["xbox-series"],
         "format": "digital", "ta_id": None, "released": None},
        {"game_id": ids["New Release"], "title": "New Release", "platforms": ["xbox-series"],
         "format": "digital", "ta_id": None, "released": None},
        {"game_id": ids["Old Classic"], "title": "Old Classic", "platforms": ["xbox-360"],
         "format": "digital", "ta_id": 360, "released": None},
        {"game_id": ids["Shelf Disc"], "title": "Shelf Disc", "platforms": ["xbox-one"],
         "format": "disc", "ta_id": None, "released": None}]
    assert body["count"] == 5
    assert [{k: v for k, v in row.items() if k != "release_year"} for row in body["rows"]] == v080
    assert [list(row) for row in body["rows"]] == [[*old, "release_year"] for old in v080]
    assert [row["release_year"] for row in body["rows"]] == [2016, 2016, 2025, 2007, None]


def test_export_answers_503_while_manual_is_disabled(tmp_path):
    """Documented in the README: the export needs `manual`; without it the gate never opens."""
    from fastapi.testclient import TestClient

    from gamelib.api import create_app
    from test_api_match import settings

    path = str(tmp_path / "x.sqlite")
    without_manual = ("xbox-ta", "xbox-microsoft", "steam", "xbox-wishlist", "steam-wishlist")
    with TestClient(create_app(settings(path, sources=without_manual), clock=lambda: NOW)) as c:
        load(path, xbox_ta=[ta("1", "A")], xbox_microsoft=[ms("1", "A")])
        r = c.get(URL, headers={"Authorization": "Bearer read-tok"})
    assert r.status_code == 503
    assert r.json()["not_ready"] == [{"id": "manual", "state": "never_imported", "reason": ""}]
