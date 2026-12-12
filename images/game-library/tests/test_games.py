from datetime import datetime, timedelta, timezone

from gamelib.db import connect, migrate
from gamelib.games import (STUB_WHERE, add_bundle_contents, candidates, is_stub, link_relations,
                           provisional_game, same_identities, same_identity, stub_igdb_ids, upsert_igdb_game)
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


RAW_TITLES = ["The Witcher 3: Wild Hunt", "Witcher III", "Dark Souls Remastered", "Sid Meier's Civilization VI",
              "Halo: The Master Chief Collection", "Assassin’s Creed IV: Pavillon noir", "Pokémon Gold",
              "Ratchet & Clank", "Final Fantasy X", "Space Hall (2008)"]


def test_alias_signature_is_stable_under_norm(conn):
    gid = upsert_igdb_game(conn, rec(1, RAW_TITLES[0], alternative_names=[{"name": x} for x in RAW_TITLES[1:5]],
                                     game_localizations=[{"name": x} for x in RAW_TITLES[5:]]), NOW)
    assert len(rows(conn, "SELECT 1 FROM alias WHERE game_id = ?", gid)) == len(RAW_TITLES)
    for t in RAW_TITLES:
        assert signature(norm(t)) == signature(t), t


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


def test_relations_are_order_independent(conn, tmp_path, request):
    base = rec(1, "Halo", remasters=[{"id": 2}])
    remaster = rec(2, "Halo Anniversary", game_type=9, version_parent=1)
    base_id = upsert_igdb_game(conn, base, NOW)
    upsert_igdb_game(conn, remaster, NOW)
    other = connect(str(tmp_path / "o.sqlite"))
    request.addfinalizer(other.close)
    migrate(other)
    upsert_igdb_game(other, remaster, NOW)
    upsert_igdb_game(other, base, NOW)
    expect = [(2, "edition_of", 1), (2, "remaster_of", 1)]
    assert _relations(conn) == expect == _relations(other)
    assert rows(conn, "SELECT COUNT(*) FROM game") == [(2,)]
    assert rows(other, "SELECT name, game_type FROM game ORDER BY igdb_id") == [
        ("Halo", "main_game"), ("Halo Anniversary", "remaster")]
    link_relations(conn, base_id, base, NOW)  # idempotent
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


def test_bundle_records_its_dlc_children_apart(conn):
    bundle = upsert_igdb_game(conn, rec(100, "Pack", game_type=3), NOW)
    add_bundle_contents(conn, bundle, [rec(1, "Main"), rec(2, "Map Pack", game_type=13),
                                       rec(3, "Season Pass", game_type=7), rec(4, "Inner", game_type=3)], NOW)
    assert rows(conn, "SELECT r.kind, b.igdb_id FROM relation r JOIN game b ON b.id = r.other_id "
                      "WHERE r.game_id = ? ORDER BY r.kind, b.igdb_id", bundle) == [
        ("bundle_contains", 1), ("bundle_contains_dlc", 2), ("bundle_contains_dlc", 3)]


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


def dump(conn):
    return {tb: rows(conn, f"SELECT * FROM {tb} ORDER BY 1, 2, 3") for tb in ("game", "alias", "relation")}


def test_malformed_record_leaves_rows_identical(conn):
    upsert_igdb_game(conn, rec(1, "Halo", alternative_names=[{"name": "Halo CE"}]), NOW)
    before = dump(conn)
    bad = rec(1, "Halo", version_parent=7, alternative_names=[3])
    try:
        upsert_igdb_game(conn, bad, NOW)
    except AttributeError:
        pass
    else:
        raise AssertionError("expected a failure")
    assert dump(conn) == before
    assert not conn.in_transaction


def test_failure_inside_callers_transaction_rolls_back_only_the_call(conn):
    conn.execute("BEGIN IMMEDIATE")
    upsert_igdb_game(conn, rec(1, "Kept"), NOW)
    try:
        upsert_igdb_game(conn, rec(2, "Lost", alternative_names=[3]), NOW)
    except AttributeError:
        pass
    conn.execute("COMMIT")
    assert rows(conn, "SELECT name FROM game") == [("Kept",)]


def test_bundle_failure_leaves_no_partial_links(conn):
    bundle = upsert_igdb_game(conn, rec(100, "Pack", game_type=3), NOW)
    before = dump(conn)
    try:
        add_bundle_contents(conn, bundle, [rec(1, "Main"), rec(2, "Other"),
                                           rec(3, "Broken", alternative_names=[3])], NOW)
    except AttributeError:
        pass
    assert dump(conn) == before


def test_stubs_are_explicit(conn):
    upsert_igdb_game(conn, rec(2, "Halo Anniversary", version_parent=1), NOW)
    stub = conn.execute("SELECT * FROM game WHERE igdb_id = 1").fetchone()
    assert is_stub(stub) and is_stub(stub["name"]) and not is_stub("Halo")
    assert stub["updated_at"].startswith("1970-01-01")
    assert rows(conn, f"SELECT igdb_id FROM game WHERE {STUB_WHERE}") == [(1,)]
    assert [c.name for c in candidates(conn)] == ["Halo Anniversary"]


def test_nameless_record_stays_a_stub_and_never_blanks_a_real_game(conn):
    upsert_igdb_game(conn, {"id": 5, "game_type": 0}, NOW)
    assert rows(conn, "SELECT name, updated_at FROM game")[0][0] == ""
    assert rows(conn, "SELECT COUNT(*) FROM alias") == [(0,)]
    upsert_igdb_game(conn, rec(6, "Real"), NOW)
    before = dump(conn)
    upsert_igdb_game(conn, {"id": 6}, NOW)
    assert dump(conn) == before


def test_stub_igdb_ids_oldest_first(conn):
    upsert_igdb_game(conn, rec(9, "Real", remasters=[30, 20]), NOW)
    conn.execute("UPDATE game SET updated_at = '2000-01-01T00:00:00.000000Z' WHERE igdb_id = 20")
    conn.execute("UPDATE game SET updated_at = '1999-01-01T00:00:00.000000Z' WHERE igdb_id = 30")
    assert stub_igdb_ids(conn, 10) == [30, 20]
    assert stub_igdb_ids(conn, 1) == [30]


def test_stub_igdb_ids_older_than(conn):
    upsert_igdb_game(conn, rec(9, "Real", remasters=[30, 20]), NOW)
    conn.execute("UPDATE game SET updated_at = '2026-12-04T00:00:00.000000Z' WHERE igdb_id = 20")
    assert stub_igdb_ids(conn, 10, older_than=NOW - timedelta(days=1)) == [30]
    assert stub_igdb_ids(conn, 10, older_than=NOW) == [30, 20]


def test_release_year_utc(conn):
    gid = upsert_igdb_game(conn, rec(1, "G", first_release_date=1356998400), NOW)  # 2013-01-01T00:00Z
    assert rows(conn, "SELECT release_year FROM game WHERE id = ?", gid) == [(2013,)]


def test_identical_upsert_gives_identical_rows(conn):
    r = rec(1, "Halo", version_parent=2, alternative_names=[{"name": "Halo CE"}], remasters=[3],
            first_release_date=1356998400)
    upsert_igdb_game(conn, r, NOW)
    first = dump(conn)
    upsert_igdb_game(conn, r, NOW)
    assert dump(conn) == first


def test_local_ids_are_not_igdb_ids(conn):
    provisional_game(conn, "xbox", "k", "Filler", NOW)
    gid = upsert_igdb_game(conn, rec(500, "Far", version_parent=900), NOW)
    assert gid != 500
    other = conn.execute("SELECT id FROM game WHERE igdb_id = 900").fetchone()["id"]
    assert same_identity(conn, gid) == {gid, other}
    assert [c.game_id for c in candidates(conn, [gid])] == [gid]


def test_version_parent_change_replaces_edition_of(conn):
    upsert_igdb_game(conn, rec(2, "Ed", version_parent=1), NOW)
    upsert_igdb_game(conn, rec(2, "Ed", version_parent=3), NOW)
    assert _relations(conn) == [(2, "edition_of", 3)]


def test_provisional_retitle_replaces_source_alias(conn):
    a = provisional_game(conn, "xbox", "k", "Old Title", NOW)
    provisional_game(conn, "xbox", "k", "New Title", NOW)
    assert rows(conn, "SELECT alias_norm, kind FROM alias WHERE game_id = ?", a) == [("new title", "source")]


def test_igdb_alias_clash_keeps_stronger_igdb_kind(conn):
    gid = upsert_igdb_game(conn, rec(1, "Halo", alternative_names=[{"name": "HALO"}, {"name": "Ce"}],
                                     game_localizations=[{"name": "ce"}]), NOW)
    assert rows(conn, "SELECT alias_norm, kind FROM alias WHERE game_id = ? ORDER BY rowid", gid) == [
        ("halo", "name"), ("ce", "alternative")]


def _aliases(conn, gid):
    return sorted(rows(conn, "SELECT alias_norm, kind FROM alias WHERE game_id = ?", gid))


def test_manual_alias_survives_igdb_adding_and_dropping_the_same_text(conn):
    gid = upsert_igdb_game(conn, rec(1, "Halo"), NOW)
    conn.execute("INSERT INTO alias VALUES (?, 'zed', 'manual')", (gid,))
    upsert_igdb_game(conn, rec(1, "Halo", game_localizations=[{"name": "Zed"}]), NOW)
    assert _aliases(conn, gid) == [("halo", "name"), ("zed", "localization"), ("zed", "manual")]
    upsert_igdb_game(conn, rec(1, "Halo"), NOW)
    assert _aliases(conn, gid) == [("halo", "name"), ("zed", "manual")]


def test_source_alias_survives_igdb_rename(conn):
    gid = upsert_igdb_game(conn, rec(1, "Halo"), NOW)
    conn.execute("INSERT INTO alias VALUES (?, 'halo ce', 'source')", (gid,))
    upsert_igdb_game(conn, rec(1, "Halo CE"), NOW)
    upsert_igdb_game(conn, rec(1, "Halo Combat Evolved"), NOW)
    assert _aliases(conn, gid) == [("halo ce", "source"), ("halo combat evolved", "name")]


def test_candidates_collapse_each_text_to_its_strongest_kind(conn):
    gid = upsert_igdb_game(conn, rec(1, "Halo", game_localizations=[{"name": "Zed"}, {"name": "Ce"}]), NOW)
    conn.execute("INSERT INTO alias VALUES (?, 'zed', 'manual')", (gid,))
    conn.execute("INSERT INTO alias VALUES (?, 'ce', 'source')", (gid,))
    conn.execute("INSERT INTO alias VALUES (?, 'only manual', 'manual')", (gid,))
    (c,) = candidates(conn)
    assert dict(c.aliases) == {"halo": "name", "zed": "localization", "ce": "source", "only manual": "manual"}
    assert len(c.aliases) == 4


def test_nameless_record_does_not_relink(conn):
    gid = upsert_igdb_game(conn, rec(2, "Ed", version_parent=1), NOW)
    before = dump(conn)
    assert upsert_igdb_game(conn, {"id": 2, "version_parent": 7, "remasters": [8]}, NOW) == gid
    assert dump(conn) == before


def test_standalone_failure_leaves_no_open_transaction(conn):
    assert not conn.in_transaction
    try:
        upsert_igdb_game(conn, rec(1, "X", alternative_names=[3]), NOW)
    except AttributeError:
        pass
    assert not conn.in_transaction
    assert rows(conn, "SELECT COUNT(*) FROM game") == [(0,)]
    upsert_igdb_game(conn, rec(1, "X"), NOW)
    assert not conn.in_transaction  # committed


def test_nested_failure_keeps_callers_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    upsert_igdb_game(conn, rec(1, "Kept"), NOW)
    try:
        upsert_igdb_game(conn, rec(2, "Lost", alternative_names=[3]), NOW)
    except AttributeError:
        pass
    assert conn.in_transaction
    conn.execute("ROLLBACK")
    assert rows(conn, "SELECT COUNT(*) FROM game") == [(0,)]


def test_provisional_rejects_blank_title(conn):
    for bad in ("", "   "):
        try:
            provisional_game(conn, "xbox", "k", bad, NOW)
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError")
    assert rows(conn, "SELECT COUNT(*) FROM game") == [(0,)]


def test_provisional_game_is_not_a_stub(conn):
    gid = provisional_game(conn, "xbox", "k", "Title", NOW)
    assert not is_stub(conn.execute("SELECT * FROM game WHERE id = ?", (gid,)).fetchone())


def test_same_identities_is_the_union_of_each_family_from_one_scan(conn):
    """Minor (final review): the resolver's candidate pool reads the identity maps once, not once per result."""
    base = upsert_igdb_game(conn, rec(1, "Base"), NOW)
    e1 = upsert_igdb_game(conn, rec(2, "Base Deluxe", version_parent=1), NOW)
    upsert_igdb_game(conn, rec(3, "Base Gold", version_parent=1), NOW)
    dlc = upsert_igdb_game(conn, rec(4, "Base DLC", parent_game=1), NOW)
    other = upsert_igdb_game(conn, rec(5, "Other"), NOW)
    lone = upsert_igdb_game(conn, rec(6, "Lone", version_parent=99), NOW)
    ids = [e1, dlc, other, lone, base]
    scans = []
    conn.set_trace_callback(lambda sql: scans.append(sql) if "version_parent IS NOT NULL" in sql else None)
    pool = same_identities(conn, ids)
    conn.set_trace_callback(None)
    assert pool == frozenset().union(*(same_identity(conn, g) for g in ids))
    assert len(scans) == 1
    assert same_identities(conn, []) == frozenset()
