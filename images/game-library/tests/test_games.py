from datetime import datetime, timezone

from gamelib.db import connect, migrate
from gamelib.games import (add_bundle_contents, candidates, link_relations, provisional_game,
                           same_identity, upsert_igdb_game)
from gamelib.match.signature import signature
from gamelib.normalize import norm

NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


def rec(igdb_id, name, **kw):
    return {"id": igdb_id, "name": name, "slug": norm(name).replace(" ", "-"), "game_type": 0, **kw}


def rows(conn, sql, *args):
    return [tuple(r) for r in conn.execute(sql, args)]


def test_record_becomes_game_with_deduplicated_aliases(conn):
    r = rec(10, "Assassin's Creed IV: Black Flag", first_release_date=1383523200,  # 2013-11-04
            alternative_names=[{"name": "AC4"}, {"name": "Assassins Creed IV Black Flag"}],
            game_localizations=[{"name": "AC4"}, {"name": "Assassin’s Creed IV: Pavillon noir"}])
    gid = upsert_igdb_game(conn, r, NOW)
    g = conn.execute("SELECT * FROM game WHERE id = ?", (gid,)).fetchone()
    assert (g["igdb_id"], g["game_type"], g["release_year"], g["slug"]) == (
        10, "main_game", 2013, "assassins-creed-iv-black-flag")
    assert rows(conn, "SELECT alias_norm, kind FROM alias WHERE game_id = ? ORDER BY rowid", gid) == [
        ("assassins creed iv black flag", "name"), ("ac4", "alternative"),
        ("assassins creed iv pavillon noir", "localization")]


def test_alias_signature_is_stable_under_norm(conn):
    gid = upsert_igdb_game(conn, rec(
        1, "The Witcher 3: Wild Hunt",
        alternative_names=[{"name": "Witcher III"}, {"name": "Dark Souls Remastered"},
                           {"name": "Sid Meier's Civilization VI"}, {"name": "Halo: The Master Chief Collection"}]),
        NOW)
    for (a,) in rows(conn, "SELECT alias_norm FROM alias WHERE game_id = ?", gid):
        assert signature(norm(a)) == signature(a)


def test_upsert_twice_updates_in_place(conn):
    a = upsert_igdb_game(conn, rec(5, "Old Name", alternative_names=[{"name": "Gone"}]), NOW)
    b = upsert_igdb_game(conn, rec(5, "New Name", game_type=2), NOW)
    assert a == b
    assert rows(conn, "SELECT COUNT(*) FROM game") == [(1,)]
    assert rows(conn, "SELECT name, game_type FROM game") == [("New Name", "expansion")]
    assert rows(conn, "SELECT alias_norm FROM alias") == [("new name",)]


def test_manual_alias_survives_upsert(conn):
    gid = upsert_igdb_game(conn, rec(5, "Name"), NOW)
    conn.execute("INSERT INTO alias VALUES (?, 'mine', 'manual')", (gid,))
    upsert_igdb_game(conn, rec(5, "Name"), NOW)
    assert ("mine", "manual") in rows(conn, "SELECT alias_norm, kind FROM alias WHERE game_id = ?", gid)


def _relations(conn):
    return rows(conn, "SELECT a.igdb_id, r.kind, b.igdb_id FROM relation r JOIN game a ON a.id = r.game_id "
                      "JOIN game b ON b.id = r.other_id ORDER BY 1, 2, 3")


def test_relations_are_order_independent(conn, tmp_path):
    base = rec(1, "Halo", remasters=[{"id": 2}])
    remaster = rec(2, "Halo Anniversary", game_type=9, version_parent=1)
    upsert_igdb_game(conn, base, NOW)
    upsert_igdb_game(conn, remaster, NOW)
    other = connect(str(tmp_path / "o.sqlite"))
    migrate(other)
    upsert_igdb_game(other, remaster, NOW)
    upsert_igdb_game(other, base, NOW)
    expect = [(2, "edition_of", 1), (2, "remaster_of", 1)]
    assert _relations(conn) == expect == _relations(other)
    assert rows(conn, "SELECT COUNT(*) FROM game") == [(2,)]
    assert rows(other, "SELECT name, game_type FROM game ORDER BY igdb_id") == [
        ("Halo", "main_game"), ("Halo Anniversary", "remaster")]
    link_relations(conn, 1, base)  # idempotent
    assert _relations(conn) == expect


def test_other_listed_relations(conn):
    upsert_igdb_game(conn, rec(1, "A", remakes=[3], ports=[{"id": 4}], expanded_games=[5],
                               parent_game=9), NOW)
    assert _relations(conn) == [(1, "parent_game", 9), (3, "remake_of", 1), (4, "port_of", 1),
                                (5, "expanded_from", 1)]


def test_stub_is_not_a_candidate(conn):
    upsert_igdb_game(conn, rec(2, "Halo Anniversary", version_parent=1), NOW)
    assert [c.name for c in candidates(conn)] == ["Halo Anniversary"]


def test_bundle_contains_only_game_children(conn):
    bundle = upsert_igdb_game(conn, rec(100, "Pack", game_type=3), NOW)
    add_bundle_contents(conn, bundle, [rec(1, "Main"), rec(2, "Map Pack", game_type=13),
                                       rec(3, "Season Pass", game_type=7), rec(4, "Inner", game_type=3)], NOW)
    assert rows(conn, "SELECT b.igdb_id FROM relation r JOIN game b ON b.id = r.other_id "
                      "WHERE r.kind = 'bundle_contains' AND r.game_id = ?", bundle) == [(1,)]
    assert rows(conn, "SELECT COUNT(*) FROM game") == [(5,)]  # children are all upserted


def test_provisional_keyed_by_source_and_key(conn):
    a = provisional_game(conn, "xbox", "k1", "Same Title", NOW)
    b = provisional_game(conn, "xbox", "k2", "Same Title", NOW)
    c = provisional_game(conn, "steam", "k1", "Same Title", NOW)
    assert len({a, b, c}) == 3
    assert provisional_game(conn, "xbox", "k1", "Same Title", NOW) == a
    assert [x.game_id for x in candidates(conn, [a, b])] == [a, b]
    assert rows(conn, "SELECT alias_norm FROM alias WHERE game_id = ?", a) == [("same title",)]


def test_same_identity_edition_family(conn):
    base = upsert_igdb_game(conn, rec(1, "Game"), NOW)
    e1 = upsert_igdb_game(conn, rec(2, "Game Deluxe", game_type=10, version_parent=1), NOW)
    e2 = upsert_igdb_game(conn, rec(3, "Game GOTY", game_type=10, version_parent=1), NOW)
    dlc = upsert_igdb_game(conn, rec(4, "Game Expansion", game_type=2, parent_game=1), NOW)
    other = upsert_igdb_game(conn, rec(9, "Unrelated"), NOW)
    assert same_identity(conn, base) >= {base, e1, e2}
    assert same_identity(conn, e1) >= {base, e1, e2}
    assert same_identity(conn, dlc) == {dlc, base}
    assert same_identity(conn, other) == {other}
    cand = {c.game_id: c for c in candidates(conn)}
    assert cand[e1].same_identity >= {base, e1}
    assert cand[base].aliases == (("game", "name"),) and cand[base].name == "Game"
