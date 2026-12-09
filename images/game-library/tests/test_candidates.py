"""Contract v0.9.0 section 2: each /v1/match candidate carries its game's facts and its own answer."""
from test_api_match import R, game, load, ms, path, provisional, resolve, ta, wl  # noqa: F401 (path: fixture)

DOOM_1993, DOOM_2016, DOOM_2020 = 755222400, 1463097600, 1584662400  # IGDB first_release_date of each
NEW_KEYS = {"igdb_id", "game_type", "release_year", "verdict", "in_library", "in_wishlist", "snapshot_only"}


def three_dooms(path):
    load(path, xbox_microsoft=[ms("d16", "Doom")],
         xbox_ta=[ta("d20", "Doom", ownership="Xbox Game Pass"), ta("d93", "Doom", ownership="No longer have")])
    ids = {"2016": game(path, 7351, "Doom", first_release_date=DOOM_2016),
           "2020": game(path, 9999, "Doom", first_release_date=DOOM_2020, game_type=11),
           "1993": game(path, 673, "Doom", first_release_date=DOOM_1993)}
    resolve(path, "xbox-microsoft", "d16", ids["2016"])
    resolve(path, "xbox-ta", "d20", ids["2020"])
    resolve(path, "xbox-ta", "d93", ids["1993"])
    return ids


def detail(client, gid):
    r = client.get(f"/v1/games/{gid}", headers=R)
    assert r.status_code == 200, gid  # a stub or an orphan never appears as a candidate
    return r.json()


def assert_candidates_agree_with_detail(client, body):
    for cand in body["candidates"]:
        assert NEW_KEYS <= cand.keys()
        d = detail(client, cand["game_id"])
        assert {k: cand[k] for k in ("igdb_id", "game_type", "release_year")} == \
            {k: d["game"][k] for k in ("igdb_id", "game_type", "release_year")}
        assert {k: cand[k] for k in ("verdict", "in_library", "in_wishlist", "snapshot_only")} == \
            {k: d[k] for k in ("verdict", "in_library", "in_wishlist", "snapshot_only")}


def test_uncertain_lists_each_same_named_game_with_its_own_answer(client, path):
    ids = three_dooms(path)
    body = client.get("/v1/match", params={"title": "Doom"}, headers=R).json()
    assert (body["verdict"], body["in_library"], body["in_wishlist"], body["game"]) == \
        ("uncertain", False, False, None)  # the top-level answer is unchanged
    assert (body["snapshot_only"], body["owned"]) == (False, [])
    by_id = {c["game_id"]: c for c in body["candidates"]}
    assert set(ids.values()) <= set(by_id)
    got = {year: {k: by_id[gid][k] for k in ("verdict", "in_library", "snapshot_only", "release_year", "igdb_id")}
           for year, gid in ids.items()}
    assert got == {
        "2016": {"verdict": "owned", "in_library": True, "snapshot_only": False, "release_year": 2016, "igdb_id": 7351},
        "2020": {"verdict": "subscription", "in_library": False, "snapshot_only": True, "release_year": 2020,
                 "igdb_id": 9999},
        "1993": {"verdict": "no_longer_have", "in_library": False, "snapshot_only": True, "release_year": 1993,
                 "igdb_id": 673}}
    assert by_id[ids["2020"]]["game_type"] != by_id[ids["2016"]]["game_type"]
    assert_candidates_agree_with_detail(client, body)
    batch = client.post("/v1/match", json={"titles": ["Doom", "Doom"]}, headers=R).json()
    assert [r["candidates"] for r in batch["results"]] == [body["candidates"]] * 2


def test_a_matched_answer_and_a_review_entry_candidate_carry_answers_too(client, path):
    load(path, xbox_ta=[ta("d", "Doom")], steam_wishlist=[wl("379720", "Doom")])
    doom = game(path, 7351, "Doom")
    resolve(path, "steam-wishlist", "379720", doom)
    resolve(path, "xbox-ta", "d", None, state="needs_review")
    p = provisional(path, "xbox-ta", "d")
    body = client.get("/v1/match", params={"title": "Doom"}, headers=R).json()
    by_id = {c["game_id"]: c for c in body["candidates"]}
    assert (by_id[p]["igdb_id"], by_id[p]["verdict"], by_id[p]["in_library"]) == (None, "owned", True)
    assert (by_id[doom]["verdict"], by_id[doom]["in_wishlist"]) == ("wishlisted", True)
    assert_candidates_agree_with_detail(client, body)
    load(path, steam_wishlist=[wl("1", "Croakwood")])
    hit = client.get("/v1/match", params={"title": "Croakwood"}, headers=R).json()
    assert hit["candidates"] and hit["candidates"][0]["verdict"] == "wishlisted"
    assert_candidates_agree_with_detail(client, hit)


def test_dlc_candidates_answer_with_the_dlc_kind(client, path):
    load(path, xbox_microsoft=[ms("h", "Halo 3: ODST Expansion", kind="dlc")])
    dlc = game(path, 55, "Halo 3: ODST Expansion", game_type=1)
    resolve(path, "xbox-microsoft", "h", dlc)
    body = client.get("/v1/match", params={"title": "Halo 3: ODST Expansion", "kind": "dlc"}, headers=R).json()
    assert body["verdict"] == "owned"
    assert body["candidates"][0]["game_id"] == dlc and body["candidates"][0]["verdict"] == "owned"
    assert_candidates_agree_with_detail(client, body)
