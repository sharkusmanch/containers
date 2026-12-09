"""Per-game answers (spec "Consumer interface", "Xbox status mapping") and the game ids on title rows."""
import pytest

from gamelib.answers import CopyView, answer_for
from gamelib.games import add_bundle_contents, upsert_igdb_game
from gamelib.ingest import apply_snapshot
from gamelib.overrides import set_ignored, set_title
from gamelib.resolve import effective_kind
from gamelib.sources import REGISTRY
from gamelib.timeutil import parse_ts
from gamelib.titles import title_rows

NOW = parse_ts("2026-12-04T10:00:00Z")
ALL = tuple(REGISTRY)
PAG = {"proof": "pagination", "chains": [{"name": "licences", "exhausted": True},
                                         {"name": "orders", "exhausted": True}], "inputs": 1, "accounted": 1}


def ta(key, title, ownership="Owned", media="Digital", platform="xbox-one", kind="game"):
    return {"key": key, "title": title, "kind": kind,
            "fields": {"platform": platform, "ownership": ownership, "media": media, "released": None}}


def ms(key, title, evidence="paid", gens=("ConsoleGen9",), kind="game"):
    return {"key": key, "title": title, "kind": kind,
            "fields": {"evidence": evidence, "acquisition": "bought", "platforms": ["Xbox"], "gens": list(gens),
                       "acquired": "2017-03-02", "game_key": title.lower()}}


def wl(key, title):
    return {"key": key, "title": title, "kind": "game", "fields": {}}


@pytest.fixture
def load(conn, snap):
    """Ingest one generation per source (entries get a pending resolution on a provisional game)."""
    def load_(**by_source):
        for sid, entries in by_source.items():
            sid = sid.replace("_", "-")
            completeness = PAG if sid == "xbox-microsoft" else {"proof": REGISTRY[sid].proof, "expected": len(entries)}
            apply_snapshot(conn, sid, snap("2026-12-04T09:00:00Z", entries, completeness=completeness),
                           parse_ts("2026-12-04T09:01:00Z"))
    return load_


def game(conn, igdb_id, name, game_type=0, **kw):
    return upsert_igdb_game(conn, {"id": igdb_id, "name": name, "game_type": game_type, **kw}, NOW)


def resolve(conn, source_id, key, game_id, state="resolved"):
    """What the resolver writes when it resolves an entry (its provisional game is left behind)."""
    conn.execute("UPDATE resolution SET state = ?, game_id = ?, method = 'id:test', confidence = 1.0 "
                 "WHERE source_id = ? AND source_key = ?", (state, game_id, source_id, key))


def provisional(conn, source_id, key):
    return conn.execute("SELECT id FROM game WHERE provisional_source = ? AND provisional_key = ?",
                        (source_id, key)).fetchone()[0]


def views(answer):
    return [(c.source, c.format, c.status, c.via_bundle) for c in answer.owned]


# --- the brief's cases -------------------------------------------------------------------------------------

def test_ta_owned_and_microsoft_paid_are_one_game_with_two_copies(conn, load):
    load(xbox_ta=[ta("1", "Assassin’s Creed® IV: Black Flag")], xbox_microsoft=[ms("P1", "Assassin's Creed IV Black Flag")])
    acb = game(conn, 1970, "Assassin's Creed IV Black Flag")
    resolve(conn, "xbox-ta", "1", acb)
    resolve(conn, "xbox-microsoft", "P1", acb)
    a = answer_for(conn, acb, ALL)
    assert a.game == {"id": acb, "igdb_id": 1970, "name": "Assassin's Creed IV Black Flag"}
    assert (a.verdict, a.in_library, a.in_wishlist, a.wishlisted, a.related) == ("owned", True, False, (), ())
    assert a.owned == (  # ordered by source
        CopyView(("xbox-series",), "licensed", "microsoft-store", "digital", "owned", None, "paid", "xbox-microsoft",
                 "2017-03-02", None, "xbox-microsoft/P1#digital", None, "Assassin's Creed IV Black Flag",
                 False, "2026-12-04T09:00:00.000000Z"),
        CopyView(("xbox-one",), "observed", "microsoft-store", "digital", "owned", "Owned", None, "xbox-ta",
                 None, None, "xbox-ta/1#digital", None, "Assassin’s Creed® IV: Black Flag",
                 True, "2026-12-04T09:00:00.000000Z"))


def test_game_pass_only_is_subscription_and_not_in_library(conn, load):
    load(xbox_ta=[ta("2", "Stardew Valley", ownership="Xbox Game Pass Ultimate")])
    sv = game(conn, 17000, "Stardew Valley")
    resolve(conn, "xbox-ta", "2", sv)
    a = answer_for(conn, sv, ALL)
    assert (a.verdict, a.in_library, a.in_wishlist) == ("subscription", False, False)
    assert views(a) == [("xbox-ta", "digital", "subscription", None)]


def test_steam_wishlist_and_game_pass_is_subscription_and_in_wishlist(conn, load):
    load(xbox_ta=[ta("2", "Stardew Valley", ownership="Xbox Game Pass Ultimate")],
         steam_wishlist=[wl("413150", "Stardew Valley")])
    sv = game(conn, 17000, "Stardew Valley")
    resolve(conn, "xbox-ta", "2", sv)
    resolve(conn, "steam-wishlist", "413150", sv)
    a = answer_for(conn, sv, ALL)
    assert (a.verdict, a.in_library, a.in_wishlist) == ("subscription", False, True)
    assert a.wishlisted == ({"source": "steam-wishlist", "title": "Stardew Valley", "via_bundle": None,
                             "snapshot": False, "as_of": "2026-12-04T09:00:00.000000Z"},)


def yakuza(conn):
    bundle = game(conn, 500, "The Yakuza Remastered Collection", game_type=3)
    add_bundle_contents(conn, bundle, [{"id": 3, "name": "Yakuza 3 Remastered", "game_type": 9},
                                       {"id": 4, "name": "Yakuza 4 Remastered", "game_type": 9},
                                       {"id": 5, "name": "Yakuza 5 Remastered", "game_type": 9},
                                       {"id": 6, "name": "Yakuza Soundtrack Pack", "game_type": 13}], NOW)
    ids = {n: conn.execute("SELECT id FROM game WHERE igdb_id = ?", (n,)).fetchone()[0] for n in (3, 4, 5, 6)}
    return bundle, ids


def test_owned_bundle_gives_each_game_child_an_owned_copy_via_the_bundle(conn, load):
    load(xbox_microsoft=[ms("YRC", "The Yakuza Remastered Collection")])
    bundle, ids = yakuza(conn)
    resolve(conn, "xbox-microsoft", "YRC", bundle)
    for n in (3, 4, 5):
        a = answer_for(conn, ids[n], ALL)
        assert (a.verdict, a.in_library) == ("owned", True)
        assert views(a) == [("xbox-microsoft", "digital", "owned", bundle)]
        assert a.owned[0].evidence == "paid" and a.owned[0].platforms == ("xbox-series",)
    assert answer_for(conn, ids[6], ALL).verdict == "none"  # the pack is not a game child
    assert views(answer_for(conn, bundle, ALL)) == [("xbox-microsoft", "digital", "owned", None)]


def test_a_bundle_child_takes_the_status_of_the_bundle_copy(conn, load):
    load(xbox_ta=[ta("Y", "The Yakuza Remastered Collection", ownership="Xbox Game Pass Ultimate")])
    bundle, ids = yakuza(conn)
    resolve(conn, "xbox-ta", "Y", bundle)
    a = answer_for(conn, ids[3], ALL)
    assert (a.verdict, a.in_library) == ("subscription", False)
    assert views(a) == [("xbox-ta", "digital", "subscription", bundle)]


def test_wishlisted_bundle_children_are_wishlisted_never_owned(conn, load):
    load(xbox_wishlist=[wl("YRC", "The Yakuza Remastered Collection")])
    bundle, ids = yakuza(conn)
    resolve(conn, "xbox-wishlist", "YRC", bundle)
    a = answer_for(conn, ids[4], ALL)
    assert (a.verdict, a.in_library, a.in_wishlist, a.owned) == ("wishlisted", False, True, ())
    assert a.wishlisted == ({"source": "xbox-wishlist", "title": "The Yakuza Remastered Collection",
                             "via_bundle": bundle, "snapshot": False, "as_of": "2026-12-04T09:00:00.000000Z"},)


def test_dlc_never_makes_the_base_game_owned(conn, load):
    load(xbox_microsoft=[ms("DLCB", "Minecraft Dungeons Ultimate DLC Bundle"), ms("HOWL", "Minecraft Dungeons: Howling Peaks"),
                         ms("SEAS", "Minecraft Dungeons Season Pass", kind="dlc")])
    base = game(conn, 9000, "Minecraft Dungeons")
    # IGDB types the bundle a bundle whose contents are all DLC: no `bundle_contains` link, so it is DLC itself
    dlc_bundle = game(conn, 9001, "Minecraft Dungeons Ultimate DLC Bundle", game_type=3)
    add_bundle_contents(conn, dlc_bundle, [{"id": 9002, "name": "Howling Peaks", "game_type": 1, "parent_game": 9000},
                                           {"id": 9003, "name": "Hidden Depths", "game_type": 1, "parent_game": 9000}], NOW)
    howl = conn.execute("SELECT id FROM game WHERE igdb_id = 9002").fetchone()[0]
    resolve(conn, "xbox-microsoft", "DLCB", dlc_bundle)
    resolve(conn, "xbox-microsoft", "HOWL", howl)  # by id to a DLC: effective kind dlc
    resolve(conn, "xbox-microsoft", "SEAS", base)  # the producer says dlc, whatever it resolved to
    a = answer_for(conn, base, ALL)
    assert (a.verdict, a.in_library, a.owned) == ("none", False, ())
    assert answer_for(conn, dlc_bundle, ALL).verdict == "owned"  # a DLC-only bundle is DLC, owned as itself
    assert answer_for(conn, conn.execute("SELECT id FROM game WHERE igdb_id = 9003").fetchone()[0], ALL).verdict == "none"
    assert answer_for(conn, howl, ALL).verdict == "owned"  # the DLC resolved by id is owned, as itself


def test_a_sold_disc_beside_an_owned_digital_copy_is_still_owned(conn, load):
    load(xbox_ta=[ta("1", "Halo 3", ownership="No longer have", media="Disc", platform="xbox-360")],
         xbox_microsoft=[ms("H3", "Halo 3", gens=("ConsoleGen8",))])
    h3 = game(conn, 300, "Halo 3")
    resolve(conn, "xbox-ta", "1", h3)
    resolve(conn, "xbox-microsoft", "H3", h3)
    a = answer_for(conn, h3, ALL)
    assert (a.verdict, a.in_library) == ("owned", True)
    assert sorted(views(a)) == [("xbox-microsoft", "digital", "owned", None), ("xbox-ta", "disc", "no_longer_have", None)]


def test_a_ta_disc_and_digital_row_whose_disc_is_sold_keeps_the_digital_copy(conn, load):
    load(xbox_ta=[ta("1", "Forza Horizon 4", media="Disc & Digital")])
    fh4 = game(conn, 400, "Forza Horizon 4")
    resolve(conn, "xbox-ta", "1", fh4)
    conn.execute("UPDATE copy SET status = 'no_longer_have' WHERE copy_id = 'xbox-ta/1#disc'")
    a = answer_for(conn, fh4, ALL)
    assert (a.verdict, sorted(views(a))) == ("owned", [("xbox-ta", "digital", "owned", None),
                                                       ("xbox-ta", "disc", "no_longer_have", None)])


def test_related_games_are_listed_with_their_own_flags_never_as_owned(conn, load):
    load(xbox_ta=[ta("1", "Halo: Combat Evolved", platform="xbox-360")], steam_wishlist=[wl("9", "Halo CE Anniversary")])
    original = game(conn, 1, "Halo: Combat Evolved", remasters=[2, 77])  # 77 is not fetched yet: a stub
    remaster = game(conn, 2, "Halo CE Anniversary", game_type=9)
    port = game(conn, 3, "Halo CE (PC)", game_type=11)
    game(conn, 1, "Halo: Combat Evolved", remasters=[2, 77], ports=[3])
    resolve(conn, "xbox-ta", "1", original)
    resolve(conn, "steam-wishlist", "9", remaster)
    a = answer_for(conn, remaster, ALL)
    assert (a.verdict, a.in_library, a.in_wishlist, a.owned) == ("wishlisted", False, True, ())
    assert a.related == ({"id": original, "igdb_id": 1, "name": "Halo: Combat Evolved", "relation": "has_remaster",
                          "in_library": True, "in_wishlist": False},)
    b = answer_for(conn, original, ALL)
    assert b.related == (
        {"id": remaster, "igdb_id": 2, "name": "Halo CE Anniversary", "relation": "remaster_of",
         "in_library": False, "in_wishlist": True},
        {"id": port, "igdb_id": 3, "name": "Halo CE (PC)", "relation": "port_of", "in_library": False, "in_wishlist": False})


# --- verdict order: owned > subscription > wishlisted > unconfirmed > no_longer_have > none ------------------

PAIRS = [("owned", "subscription"), ("subscription", "wishlisted"), ("wishlisted", "unconfirmed"),
         ("unconfirmed", "no_longer_have"), ("no_longer_have", "none")]
_LABEL = {"owned": "Owned", "subscription": "EA Play", "unconfirmed": "Trial", "no_longer_have": "No longer have"}


@pytest.mark.parametrize("stronger, weaker", PAIRS, ids=[f"{a}>{b}" for a, b in PAIRS])
def test_verdict_is_the_stronger_of_each_adjacent_pair(conn, load, stronger, weaker):
    ta_rows, wishes = [], []
    for i, v in enumerate((stronger, weaker)):
        if v == "wishlisted":
            wishes.append(wl(str(i), "Game"))
        elif v != "none":
            ta_rows.append(ta(str(i), "Game", ownership=_LABEL[v]))
    load(**{k: v for k, v in (("xbox_ta", ta_rows), ("steam_wishlist", wishes)) if v})
    g = game(conn, 42, "Game")
    for e in ta_rows:
        resolve(conn, "xbox-ta", e["key"], g)
    for e in wishes:
        resolve(conn, "steam-wishlist", e["key"], g)
    assert answer_for(conn, g, ALL).verdict == stronger


# --- what an answer may contain ----------------------------------------------------------------------------

def test_unknown_stub_and_orphaned_provisional_games_have_no_answer(conn, load):
    load(xbox_ta=[ta("1", "Halo 3")])
    orphan = provisional(conn, "xbox-ta", "1")
    h3 = game(conn, 300, "Halo 3", remasters=[301])
    stub = conn.execute("SELECT id FROM game WHERE igdb_id = 301").fetchone()[0]
    resolve(conn, "xbox-ta", "1", h3)
    for gid in (orphan, stub, 99999):
        with pytest.raises(KeyError):
            answer_for(conn, gid, ALL)


@pytest.mark.parametrize("state", ["pending", "needs_review", "local"])
def test_an_unresolved_entry_answers_on_its_own_provisional_game(conn, load, state):
    load(xbox_ta=[ta("1", "Obscure Indie")])
    own = provisional(conn, "xbox-ta", "1")
    resolve(conn, "xbox-ta", "1", own, state=state)
    a = answer_for(conn, own, ALL)
    assert a.game == {"id": own, "igdb_id": None, "name": "Obscure Indie"}
    assert (a.verdict, views(a)) == ("owned", [("xbox-ta", "digital", "owned", None)])


def test_ignored_gone_and_other_source_copies_do_not_count(conn, load, snap):
    load(xbox_ta=[ta("1", "Halo 3"), ta("2", "Halo 3", ownership="EA Play")],
         xbox_microsoft=[ms("H3", "Halo 3")], steam_wishlist=[wl("7", "Halo 3")])
    h3 = game(conn, 300, "Halo 3")
    for sid, key in (("xbox-ta", "1"), ("xbox-ta", "2"), ("xbox-microsoft", "H3"), ("steam-wishlist", "7")):
        resolve(conn, sid, key, h3)
    set_ignored(conn, "xbox-ta", "1", True, NOW)
    apply_snapshot(conn, "xbox-microsoft", snap("2026-12-04T09:30:00Z", [], completeness=PAG, force=True),
                   parse_ts("2026-12-04T09:31:00Z"))  # H3 is gone
    a = answer_for(conn, h3, ALL)
    assert (a.verdict, views(a)) == ("subscription", [("xbox-ta", "digital", "subscription", None)])
    assert a.in_wishlist
    narrow = answer_for(conn, h3, ("xbox-ta",))
    assert (narrow.verdict, narrow.in_wishlist, narrow.wishlisted) == ("subscription", False, ())


def test_a_title_override_names_the_wishlist_entry(conn, load):
    load(steam_wishlist=[wl("7", "Croakwood")])
    g = game(conn, 70, "Croakwood")
    resolve(conn, "steam-wishlist", "7", g)
    set_title(conn, "steam-wishlist", "7", "Croakwood (Early Access)", NOW)
    assert answer_for(conn, g, ALL).wishlisted[0]["title"] == "Croakwood (Early Access)"


def test_a_stub_bundle_child_gives_no_copy_until_it_is_filled(conn, load):
    load(xbox_microsoft=[ms("YRC", "The Yakuza Remastered Collection")])
    bundle, ids = yakuza(conn)
    conn.execute("UPDATE game SET name = '' WHERE id = ?", (ids[5],))  # still a stub
    resolve(conn, "xbox-microsoft", "YRC", bundle)
    with pytest.raises(KeyError):
        answer_for(conn, ids[5], ALL)
    assert "Yakuza 5 Remastered" not in [r.title for r in title_rows(conn)]
    assert "" not in [r.title for r in title_rows(conn)]


# --- title rows ---------------------------------------------------------------------------------------------

def test_title_rows_carry_the_resolved_game_and_none_while_unresolved(conn, load):
    load(xbox_ta=[ta("1", "Halo 3"), ta("2", "Obscure Indie"), ta("3", "Unsure Thing")],
         steam_wishlist=[wl("7", "Croakwood")])
    h3 = game(conn, 300, "Halo 3")
    resolve(conn, "xbox-ta", "1", h3)
    indie = provisional(conn, "xbox-ta", "2")
    resolve(conn, "xbox-ta", "2", indie, state="local")
    resolve(conn, "xbox-ta", "3", provisional(conn, "xbox-ta", "3"), state="needs_review")
    got = {(r.title, r.source): r.game_id for r in title_rows(conn)}
    assert got == {("Halo 3", "owned"): h3, ("Obscure Indie", "owned"): indie, ("Unsure Thing", "owned"): None,
                   ("Croakwood", "wishlist"): None}
    assert title_rows(conn, sources={"steam-wishlist"})[0].as_dict() == {
        "title": "Croakwood", "source": "wishlist", "game_id": None, "platforms": [], "snapshot_only": False}


def test_two_games_with_one_title_stay_two_rows(conn, load):
    load(xbox_ta=[ta("1", "Doom", platform="xbox-360"), ta("2", "Doom")])
    old, new = game(conn, 1001, "Doom", first_release_date=746668800), game(conn, 1002, "Doom")
    resolve(conn, "xbox-ta", "1", old)
    resolve(conn, "xbox-ta", "2", new)
    assert sorted((r.title, r.game_id, r.platforms) for r in title_rows(conn)) == sorted(
        [("Doom", old, ("xbox-360",)), ("Doom", new, ("xbox-one",))])


def test_an_entry_resolved_to_a_dlc_is_not_a_title_row(conn, load):
    load(xbox_microsoft=[ms("HOWL", "Minecraft Dungeons: Howling Peaks")])
    resolve(conn, "xbox-microsoft", "HOWL", game(conn, 9002, "Howling Peaks", game_type=1))
    assert title_rows(conn) == []


def test_bundle_children_are_title_rows_with_the_bundle_copy_status(conn, load):
    load(xbox_microsoft=[ms("YRC", "The Yakuza Remastered Collection")],
         xbox_ta=[ta("Y3", "Yakuza 3 Remastered", platform="xbox-one")],
         xbox_wishlist=[wl("K", "Kiwami Pack")])
    bundle, ids = yakuza(conn)
    resolve(conn, "xbox-microsoft", "YRC", bundle)
    resolve(conn, "xbox-ta", "Y3", ids[3])
    kiwami = game(conn, 600, "Kiwami Pack", game_type=3)
    add_bundle_contents(conn, kiwami, [{"id": 601, "name": "Yakuza Kiwami", "game_type": 0}], NOW)
    resolve(conn, "xbox-wishlist", "K", kiwami)
    rows = [(r.title, r.source, r.game_id, r.platforms) for r in title_rows(conn)]
    assert rows == [
        ("Kiwami Pack", "wishlist", kiwami, ()),
        ("The Yakuza Remastered Collection", "owned", bundle, ("xbox-series",)),
        ("Yakuza 3 Remastered", "owned", ids[3], ("xbox-one", "xbox-series")),  # its own copy and the bundle's
        ("Yakuza 4 Remastered", "owned", ids[4], ("xbox-series",)),
        ("Yakuza 5 Remastered", "owned", ids[5], ("xbox-series",)),
        ("Yakuza Kiwami", "wishlist", conn.execute("SELECT id FROM game WHERE igdb_id = 601").fetchone()[0], ())]
    assert [r.title for r in title_rows(conn, lists=("library",), exclude_formats=("digital",))] == []


def test_a_subscription_bundle_gives_subscription_rows_only_when_asked(conn, load):
    load(xbox_ta=[ta("Y", "The Yakuza Remastered Collection", ownership="Xbox Game Pass Ultimate")])
    bundle, ids = yakuza(conn)
    resolve(conn, "xbox-ta", "Y", bundle)
    assert title_rows(conn) == []
    got = [(r.title, r.source) for r in title_rows(conn, statuses=("owned", "subscription"))]
    assert got == [("The Yakuza Remastered Collection", "subscription"), ("Yakuza 3 Remastered", "subscription"),
                   ("Yakuza 4 Remastered", "subscription"), ("Yakuza 5 Remastered", "subscription")]


# --- follow-ups: DLC-only bundles (ruling I12), the attachment guard, children that became DLC ----------------

def test_a_dlc_only_bundle_is_dlc_with_no_title_row_but_owned_as_itself(conn, load):
    load(xbox_microsoft=[ms("DLCB", "Minecraft Dungeons Ultimate DLC Bundle")],
         xbox_wishlist=[wl("DLCB", "Minecraft Dungeons Ultimate DLC Bundle")])
    base = game(conn, 9000, "Minecraft Dungeons")
    bundle = game(conn, 9001, "Minecraft Dungeons Ultimate DLC Bundle", game_type=3)
    add_bundle_contents(conn, bundle, [{"id": 9002, "name": "Howling Peaks", "game_type": 1, "parent_game": 9000}], NOW)
    howl = conn.execute("SELECT id FROM game WHERE igdb_id = 9002").fetchone()[0]
    resolve(conn, "xbox-microsoft", "DLCB", bundle)
    resolve(conn, "xbox-wishlist", "DLCB", bundle)
    assert effective_kind(conn, "xbox-microsoft", "DLCB") == "dlc"
    assert title_rows(conn, statuses=("owned", "subscription", "unconfirmed", "no_longer_have")) == []
    a = answer_for(conn, bundle, ALL)  # the purchase is still a purchase
    assert (a.verdict, a.in_library, a.in_wishlist) == ("owned", True, True)
    assert views(a) == [("xbox-microsoft", "digital", "owned", None)]
    assert a.wishlisted == ({"source": "xbox-wishlist", "title": "Minecraft Dungeons Ultimate DLC Bundle", "via_bundle": None,
                            "snapshot": False, "as_of": "2026-12-04T09:00:00.000000Z"},)
    for gid in (howl, base):  # it derives nothing, and the base game is not owned
        b = answer_for(conn, gid, ALL)
        assert (b.verdict, b.owned, b.wishlisted) == ("none", (), ())


def test_a_mixed_bundle_stays_a_game_and_grants_only_its_game(conn, load):
    load(xbox_microsoft=[ms("MIX", "Game Plus DLC Bundle")])
    bundle = game(conn, 800, "Game Plus DLC Bundle", game_type=3)
    add_bundle_contents(conn, bundle, [{"id": 801, "name": "The Game"},
                                       {"id": 802, "name": "The Game: Expansion", "game_type": 2}], NOW)
    child, dlc = (conn.execute("SELECT id FROM game WHERE igdb_id = ?", (n,)).fetchone()[0] for n in (801, 802))
    resolve(conn, "xbox-microsoft", "MIX", bundle)
    assert effective_kind(conn, "xbox-microsoft", "MIX") == "game"
    assert [(r.title, r.game_id) for r in title_rows(conn)] == [("Game Plus DLC Bundle", bundle), ("The Game", child)]
    assert (answer_for(conn, bundle, ALL).verdict, answer_for(conn, child, ALL).verdict) == ("owned", "owned")
    assert answer_for(conn, dlc, ALL).verdict == "none"


def test_a_bundle_whose_contents_are_not_fetched_stays_a_game(conn, load):
    load(xbox_microsoft=[ms("B", "Some Bundle")])
    bundle = game(conn, 850, "Some Bundle", game_type=3)
    resolve(conn, "xbox-microsoft", "B", bundle)
    assert effective_kind(conn, "xbox-microsoft", "B") == "game"
    assert [(r.title, r.source, r.game_id) for r in title_rows(conn)] == [("Some Bundle", "owned", bundle)]
    assert answer_for(conn, bundle, ALL).verdict == "owned"


@pytest.mark.parametrize("state", ["pending", "needs_review", "local"])
def test_an_unresolved_row_never_attaches_an_entry_to_an_igdb_game(conn, load, state):
    load(xbox_ta=[ta("1", "Halo 3")], steam_wishlist=[wl("7", "Halo 3")])
    h3 = game(conn, 300, "Halo 3")
    resolve(conn, "xbox-ta", "1", h3, state=state)  # breaks the invariant: only `resolved` may point at IGDB
    resolve(conn, "steam-wishlist", "7", h3, state=state)
    a = answer_for(conn, h3, ALL)
    assert (a.verdict, a.owned, a.wishlisted) == ("none", (), ())
    assert [r.game_id for r in title_rows(conn)] == [None, None]


def test_a_bundle_child_that_became_dlc_derives_nothing(conn, load):
    load(xbox_microsoft=[ms("YRC", "The Yakuza Remastered Collection")],
         xbox_wishlist=[wl("YRC", "The Yakuza Remastered Collection")])
    bundle, ids = yakuza(conn)
    resolve(conn, "xbox-microsoft", "YRC", bundle)
    resolve(conn, "xbox-wishlist", "YRC", bundle)
    game(conn, 4, "Yakuza 4 Remastered", game_type=1)  # IGDB now types it a DLC; the link stays
    a = answer_for(conn, ids[4], ALL)
    assert (a.verdict, a.owned, a.wishlisted) == ("none", (), ())
    assert answer_for(conn, ids[3], ALL).verdict == "owned"
    titles = [(r.title, r.source) for r in title_rows(conn)]
    assert ("Yakuza 4 Remastered", "owned") not in titles and ("Yakuza 4 Remastered", "wishlist") not in titles
    assert ("Yakuza 3 Remastered", "owned") in titles and ("Yakuza 3 Remastered", "wishlist") in titles


def test_once_every_game_child_became_dlc_the_bundle_is_dlc(conn, load):
    load(xbox_microsoft=[ms("MIX", "Game Plus DLC Bundle")])
    bundle = game(conn, 800, "Game Plus DLC Bundle", game_type=3)
    add_bundle_contents(conn, bundle, [{"id": 801, "name": "The Game"}], NOW)
    resolve(conn, "xbox-microsoft", "MIX", bundle)
    game(conn, 801, "The Game", game_type=1)
    assert effective_kind(conn, "xbox-microsoft", "MIX") == "dlc"
    assert title_rows(conn) == []


# --- follow-ups 2: the entry's own provisional game, children retyped either way ------------------------------

def test_an_entry_never_attaches_to_another_entrys_provisional_game(conn, load):
    load(xbox_ta=[ta("1", "Obscure Indie"), ta("2", "Other Thing", ownership="EA Play")])
    first = provisional(conn, "xbox-ta", "1")
    resolve(conn, "xbox-ta", "2", first, state="pending")  # breaks the invariant: entry 2 on entry 1's game
    assert views(answer_for(conn, first, ALL)) == [("xbox-ta", "digital", "owned", None)]
    resolve(conn, "xbox-ta", "1", first, state="local")
    resolve(conn, "xbox-ta", "2", first, state="local")
    got = {r.title: r.game_id for r in title_rows(conn, statuses=("owned", "subscription"))}
    assert got == {"Obscure Indie": first, "Other Thing": None}


def test_a_dlc_child_retyped_as_a_game_is_derived(conn, load):
    load(xbox_microsoft=[ms("B", "Season Bundle")], xbox_wishlist=[wl("B", "Season Bundle")])
    bundle = game(conn, 700, "Season Bundle", game_type=3)
    add_bundle_contents(conn, bundle, [{"id": 701, "name": "Episode One", "game_type": 6}], NOW)
    child = conn.execute("SELECT id FROM game WHERE igdb_id = 701").fetchone()[0]
    resolve(conn, "xbox-microsoft", "B", bundle)
    resolve(conn, "xbox-wishlist", "B", bundle)
    assert effective_kind(conn, "xbox-microsoft", "B") == "dlc"
    assert answer_for(conn, child, ALL).verdict == "none"
    game(conn, 701, "Episode One", game_type=4)  # IGDB now types it a standalone expansion: a game
    assert effective_kind(conn, "xbox-microsoft", "B") == "game"
    a = answer_for(conn, child, ALL)
    assert (views(a), [w["via_bundle"] for w in a.wishlisted]) == ([("xbox-microsoft", "digital", "owned", bundle)], [bundle])
    assert [(r.title, r.source) for r in title_rows(conn)] == [
        ("Episode One", "owned"), ("Episode One", "wishlist"), ("Season Bundle", "owned"), ("Season Bundle", "wishlist")]
