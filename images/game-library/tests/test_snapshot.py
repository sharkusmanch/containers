"""Contract v0.9.0 section 1: snapshot sources and dated evidence. Additive only: no verdict changes."""
from contextlib import closing

from gamelib import manual, review
from gamelib.db import connect
from gamelib.ingest import apply_snapshot
from gamelib.sources import REGISTRY
from gamelib.timeutil import parse_ts
from test_api_match import NOW, PAG, game, ms, resolve, ta, wl

SEED_AT = "2026-12-01T01:07:32.000000Z"
MS_AT = "2026-12-03T09:00:00.000000Z"
WL_AT = "2026-12-03T09:55:00.000000Z"
MATCH_STATUSES = ("owned", "subscription", "unconfirmed", "no_longer_have")


def deliver(path, source_id, entries, generation):
    completeness = PAG if source_id == "xbox-microsoft" else {"proof": REGISTRY[source_id].proof,
                                                              "expected": len(entries)}
    with closing(connect(str(path))) as c:
        apply_snapshot(c, source_id, {"generation": generation, "attempt_at": generation,
                                      "completeness": completeness, "entries": entries}, NOW)


def mixed(tmp_path):
    """A library covering every snapshot_only case. Returns {name: game id}."""
    path = tmp_path / "api.sqlite"
    deliver(path, "xbox-ta", [
        ta("1", "Halo Infinite", ownership="Xbox Game Pass"),
        ta("2", "Gears Tactics", ownership="Xbox Game Pass"),
        ta("3", "Old Disc Game", media="Disc"),
        ta("4", "Sold Thing", ownership="No longer have"),
        ta("5", "Mystery Thing", ownership="Something odd"),
        ta("6", "Both Owned"),
        ta("8", "Corrected Pass", ownership="Xbox Game Pass"),
        ta("9", "Reformatted Seed"),
    ], SEED_AT)
    deliver(path, "xbox-microsoft", [ms("m2", "Gears Tactics"), ms("m6", "Both Owned"),
                                     ms("m7", "Store Only")], MS_AT)
    deliver(path, "steam-wishlist", [wl("70", "Wanted Game")], WL_AT)
    deliver(path, "xbox-wishlist", [wl("x1", "Wanted Game"), wl("x2", "Halo Infinite")], WL_AT)
    deliver(path, "steam", [], MS_AT)
    ids = {}
    pairs = {"Halo Infinite": [("xbox-ta", "1"), ("xbox-wishlist", "x2")],
             "Gears Tactics": [("xbox-ta", "2"), ("xbox-microsoft", "m2")],
             "Old Disc Game": [("xbox-ta", "3")], "Sold Thing": [("xbox-ta", "4")],
             "Mystery Thing": [("xbox-ta", "5")],
             "Both Owned": [("xbox-ta", "6"), ("xbox-microsoft", "m6")],
             "Store Only": [("xbox-microsoft", "m7")],
             "Corrected Pass": [("xbox-ta", "8")], "Reformatted Seed": [("xbox-ta", "9")],
             "Wanted Game": [("steam-wishlist", "70"), ("xbox-wishlist", "x1")]}
    for n, (name, entries) in enumerate(pairs.items(), start=100):
        ids[name] = game(str(path), n, name)
        for sid, key in entries:
            resolve(str(path), sid, key, ids[name])
    with closing(connect(str(path))) as c:
        # the owner's word on the status is not dated evidence; a format-only fix leaves the seed's status
        manual.create(c, {"copy_id": "xbox-ta/8#digital", "status": "owned"}, ("xbox-ta",), NOW)
        manual.create(c, {"copy_id": "xbox-ta/9#digital", "format": "disc"}, ("xbox-ta",), NOW)
        rec = manual.create(c, {"title": "Shelf Copy", "format": "disc", "platforms": ["ps5"]}, (), NOW)
        ids["Shelf Copy"] = review.keep_local(c, "manual", rec, NOW)["game"]["id"]
    return ids


def detail(client, READ, gid):
    r = client.get(f"/v1/games/{gid}", headers=READ)
    assert r.status_code == 200
    return r.json()


def match(client, READ, title):
    r = client.get("/v1/match", params={"title": title}, headers=READ)
    assert r.status_code == 200
    return r.json()


def test_subscription_only_from_the_seed_is_snapshot_only(client, tmp_path, READ):
    ids = mixed(tmp_path)
    m = match(client, READ, "Halo Infinite")
    assert m["verdict"] == "subscription"  # never downgraded
    assert m["snapshot_only"] is True and m["snapshot_as_of"] == SEED_AT
    d = detail(client, READ, ids["Halo Infinite"])
    assert (d["verdict"], d["snapshot_only"], d["snapshot_as_of"]) == ("subscription", True, SEED_AT)
    [copy] = d["owned"]
    assert copy["snapshot"] is True and copy["as_of"] == SEED_AT
    [wish] = d["wishlisted"]
    assert wish["snapshot"] is False and wish["as_of"] == WL_AT


def test_a_paid_store_copy_makes_the_answer_current(client, tmp_path, READ):
    ids = mixed(tmp_path)
    m = match(client, READ, "Gears Tactics")
    assert (m["verdict"], m["in_library"], m["snapshot_only"], m["snapshot_as_of"]) == ("owned", True, False, None)
    by_source = {c["source"]: c for c in m["owned"]}
    assert by_source["xbox-ta"]["snapshot"] is True and by_source["xbox-ta"]["as_of"] == SEED_AT
    assert by_source["xbox-microsoft"]["snapshot"] is False and by_source["xbox-microsoft"]["as_of"] == MS_AT
    both = match(client, READ, "Both Owned")
    assert (both["verdict"], both["snapshot_only"]) == ("owned", False)
    d = detail(client, READ, ids["Gears Tactics"])
    assert (d["verdict"], d["snapshot_only"], d["snapshot_as_of"]) == ("owned", False, None)


def test_owned_only_by_a_seed_disc_is_snapshot_only(client, tmp_path, READ):
    mixed(tmp_path)
    m = match(client, READ, "Old Disc Game")
    assert (m["verdict"], m["in_library"], m["snapshot_only"], m["snapshot_as_of"]) == ("owned", True, True, SEED_AT)
    assert match(client, READ, "Sold Thing")["snapshot_only"] is True
    assert match(client, READ, "Mystery Thing")["verdict"] == "unconfirmed"
    assert match(client, READ, "Mystery Thing")["snapshot_only"] is True


def test_manual_copies_are_not_snapshots(client, tmp_path, READ):
    ids = mixed(tmp_path)
    d = detail(client, READ, ids["Shelf Copy"])
    [copy] = d["owned"]
    assert copy["source"] == "manual" and copy["snapshot"] is False and copy["as_of"] is None
    assert (d["verdict"], d["snapshot_only"], d["snapshot_as_of"]) == ("owned", False, None)


def test_wishlisted_none_and_uncertain_are_never_snapshot_only(client, tmp_path, READ):
    mixed(tmp_path)
    wanted = match(client, READ, "Wanted Game")
    assert (wanted["verdict"], wanted["snapshot_only"], wanted["snapshot_as_of"]) == ("wishlisted", False, None)
    assert all(w["snapshot"] is False and w["as_of"] == WL_AT for w in wanted["wishlisted"])
    nothing = match(client, READ, "Completely Unknown Title Zzyzx")
    assert (nothing["verdict"], nothing["snapshot_only"], nothing["snapshot_as_of"]) == ("none", False, None)
    deliver(tmp_path / "api.sqlite", "steam", [{"key": "9", "title": "Twin Name", "kind": "game", "fields": {}}],
            "2026-12-03T09:30:00Z")
    deliver(tmp_path / "api.sqlite", "steam-wishlist", [wl("70", "Wanted Game"), wl("71", "Twin Name")],
            "2026-12-03T09:56:00Z")
    unsure = match(client, READ, "Twin Name")
    assert unsure["verdict"] == "uncertain"
    assert (unsure["snapshot_only"], unsure["snapshot_as_of"]) == (False, None)


def test_every_source_object_carries_mode_and_snapshot(client, tmp_path, READ):
    mixed(tmp_path)
    expected = {sid: (d.mode, d.snapshot) for sid, d in REGISTRY.items()}
    assert expected["xbox-ta"][1] is True and not any(s for k, (_, s) in expected.items() if k != "xbox-ta")
    for body in (client.get("/v1/sources", headers=READ).json(),
                 client.get("/v1/titles", headers=READ).json(),
                 match(client, READ, "Halo Infinite")):
        got = {s["id"]: (s["mode"], s["snapshot"]) for s in body["sources"]}
        assert got == expected
        assert all("data_at" in s for s in body["sources"])
    batch = client.post("/v1/match", json={"titles": ["Halo Infinite"]}, headers=READ).json()
    assert {s["id"]: s["snapshot"] for s in batch["results"][0]["sources"]}["xbox-ta"] is True


def test_title_rows_say_whether_only_snapshot_copies_produced_them(client, tmp_path, READ):
    mixed(tmp_path)
    body = client.get("/v1/titles", params={"status": "owned,subscription,unconfirmed,no_longer_have"},
                      headers=READ).json()
    rows = {(r["title"], r["source"]): r["snapshot_only"] for r in body["rows"]}
    assert rows[("Halo Infinite", "subscription")] is True
    assert rows[("Halo Infinite", "wishlist")] is False
    assert rows[("Old Disc Game", "owned")] is True
    assert rows[("Gears Tactics", "owned")] is False  # the paid store copy shares the row
    assert rows[("Gears Tactics", "subscription")] is True
    assert rows[("Store Only", "owned")] is False
    assert rows[("Shelf Copy", "owned")] is False
    assert rows[("Wanted Game", "wishlist")] is False


def test_the_batched_list_and_the_detail_agree_on_snapshot_only(client, tmp_path, READ):
    """`/v1/games` answers two ways: unfiltered from `answer_for`, filtered from `listing_evidence`. Both must
    agree with the detail for every game."""
    ids = mixed(tmp_path)
    details = {gid: detail(client, READ, gid) for gid in ids.values()}
    seen = 0
    for params in ({}, {"list": "library,wishlist"}, {"list": "library"}, {"status": ",".join(MATCH_STATUSES)},
                   {"owned": "true"}, {"owned": "false"}, {"format": "disc,digital"}):
        body = client.get("/v1/games", params={**params, "limit": 500}, headers=READ).json()
        for g in body["games"]:
            d = details[g["id"]]
            assert (g["verdict"], g["snapshot_only"], g["snapshot_as_of"]) == \
                (d["verdict"], d["snapshot_only"], d["snapshot_as_of"]), (params, g["name"])
            seen += 1
    assert seen > 30
    flags = {d["game"]["name"]: d["snapshot_only"] for d in details.values()}
    assert flags == {"Halo Infinite": True, "Gears Tactics": False, "Old Disc Game": True, "Sold Thing": True,
                     "Mystery Thing": True, "Both Owned": False, "Store Only": False, "Wanted Game": False,
                     "Shelf Copy": False, "Corrected Pass": False, "Reformatted Seed": True}


def test_bundle_derived_seed_copies_count_as_snapshot(client, tmp_path, READ):
    """A copy derived from a seed bundle is seed evidence too, on both list paths and the detail."""
    from gamelib.games import add_bundle_contents
    path = tmp_path / "api.sqlite"
    deliver(path, "xbox-ta", [ta("1", "Twin Pack", ownership="Xbox Game Pass")], SEED_AT)
    for sid in ("xbox-microsoft", "steam", "steam-wishlist", "xbox-wishlist"):
        deliver(path, sid, [], MS_AT)
    with closing(connect(str(path))) as c:
        parent = game(str(path), 1, "Twin Pack", 3)
        children = [{"id": 2, "name": "Twin One", "game_type": 0}, {"id": 3, "name": "Twin Two", "game_type": 0}]
        add_bundle_contents(c, parent, children, parse_ts("2026-12-03T09:00:00Z"))
        c.commit()
    resolve(str(path), "xbox-ta", "1", parent)
    listed = {g["name"]: g for g in client.get("/v1/games", params={"limit": 500}, headers=READ).json()["games"]}
    filtered = {g["name"]: g for g in client.get("/v1/games", params={"list": "library", "limit": 500},
                                                headers=READ).json()["games"]}
    for name in ("Twin One", "Twin Two"):
        d = detail(client, READ, listed[name]["id"])
        assert d["verdict"] == "subscription" and d["snapshot_only"] is True
        assert d["owned"][0]["via_bundle"] == parent and d["owned"][0]["snapshot"] is True
        for row in (listed[name], filtered[name]):
            assert (row["snapshot_only"], row["snapshot_as_of"]) == (True, SEED_AT)


def test_a_status_correction_is_the_owners_word_on_every_path(client, tmp_path, READ):
    ids = mixed(tmp_path)
    m = match(client, READ, "Corrected Pass")
    assert (m["verdict"], m["in_library"], m["snapshot_only"], m["snapshot_as_of"]) == ("owned", True, False, None)
    [copy] = m["owned"]
    assert (copy["source"], copy["snapshot"], copy["as_of"]) == ("xbox-ta", False, None)
    d = detail(client, READ, ids["Corrected Pass"])
    assert (d["verdict"], d["snapshot_only"], d["owned"][0]["snapshot"]) == ("owned", False, False)
    for params in ({}, {"list": "library"}):
        games = client.get("/v1/games", params={**params, "limit": 500}, headers=READ).json()["games"]
        row = next(g for g in games if g["id"] == ids["Corrected Pass"])
        assert (row["verdict"], row["snapshot_only"], row["snapshot_as_of"]) == ("owned", False, None), params
    rows = client.get("/v1/titles", headers=READ).json()["rows"]
    assert [r["snapshot_only"] for r in rows if r["title"] == "Corrected Pass"] == [False]


def test_a_correction_that_leaves_the_status_keeps_the_seed_date(client, tmp_path, READ):
    ids = mixed(tmp_path)
    m = match(client, READ, "Reformatted Seed")
    assert (m["verdict"], m["snapshot_only"], m["snapshot_as_of"]) == ("owned", True, SEED_AT)
    [copy] = m["owned"]
    assert (copy["format"], copy["snapshot"], copy["as_of"]) == ("disc", True, SEED_AT)
    assert detail(client, READ, ids["Reformatted Seed"])["snapshot_only"] is True
    games = client.get("/v1/games", params={"list": "library", "limit": 500}, headers=READ).json()["games"]
    assert next(g for g in games if g["id"] == ids["Reformatted Seed"])["snapshot_only"] is True
    rows = client.get("/v1/titles", headers=READ).json()["rows"]
    assert [r["snapshot_only"] for r in rows if r["title"] == "Reformatted Seed"] == [True]
