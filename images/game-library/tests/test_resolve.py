"""The resolver: entries to games by id, then by title, with review, retry and stub back-fill."""
import json
import logging
import sqlite3
import threading
import time
from datetime import timedelta

import pytest

from gamelib.db import connect, migrate
from gamelib.games import is_stub, upsert_igdb_game
from gamelib.igdb import IgdbError
from gamelib.ingest import apply_snapshot
from gamelib.overrides import set_ignored, set_title
from gamelib.resolve import (BUSY_DELAY, IDLE_DELAY, Worker, basis_of, effective_kind, ids_for, mark_missing,
                             resolve_one, resolve_pending)
from gamelib.sources import REGISTRY, ensure_sources
from gamelib.timeutil import fmt_ts, parse_ts

NOW = parse_ts("2026-12-04T10:00:00Z")
COUNT_KEYS = {"resolved", "needs_review", "local", "deferred", "waiting", "failed", "skipped", "stubs_filled"}


def rec(igdb_id, name, game_type=0, **kw):
    return {"id": igdb_id, "name": name, "game_type": game_type, **kw}


class FakeIgdb:
    """The four methods the resolver uses, answering from dicts; `fail` makes a method raise."""

    def __init__(self, external=None, records=(), searches=None, bundles=None):
        self.external = dict(external or {})  # uid -> IGDB id
        self.records = {r["id"]: r for r in records}  # IGDB id -> record
        self.searches = dict(searches or {})  # exact text -> [records]
        self.bundles = dict(bundles or {})  # bundle IGDB id -> [records]
        self.calls: list[tuple] = []
        self.fail: dict[str, Exception] = {}

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def by_external(self, source_ids, uids):
        self._call("by_external", tuple(source_ids), tuple(uids))
        return {u: self.external[u] for u in uids if u in self.external}

    def games(self, ids):
        self._call("games", tuple(ids))
        return [self.records[i] for i in ids if i in self.records]

    def bundle_contents(self, bundle_id):
        self._call("bundle_contents", bundle_id)
        return list(self.bundles.get(bundle_id, ()))

    def search(self, text, limit=10):
        self._call("search", text)
        return list(self.searches.get(text, ()))

    def names(self):
        return [c[0] for c in self.calls]


_gen = [0]


def ingest(conn, source_id, entries, now=NOW):
    _gen[0] += 1
    at = fmt_ts(now + timedelta(microseconds=_gen[0]))
    apply_snapshot(conn, source_id, {"generation": at, "attempt_at": at, "completeness": {"proof": "none"},
                                     "entries": entries}, now + timedelta(seconds=1))


def steam(appid, title, kind="game"):
    return {"key": str(appid), "title": title, "kind": kind, "fields": {"appid": appid}}


def ms(key, title):
    return {"key": key, "title": title, "kind": "Game", "fields": {"platforms": ["Xbox"], "evidence": "paid"}}


def ta(key, title):
    return {"key": key, "title": title, "fields": {"platform": "Xbox One", "ownership": "Owned", "media": "Digital"}}


def res(conn, source_id, key):
    row = conn.execute("SELECT * FROM resolution WHERE source_id = ? AND source_key = ?", (source_id, key)).fetchone()
    return dict(row) if row else None


def game(conn, game_id):
    return dict(conn.execute("SELECT * FROM game WHERE id = ?", (game_id,)).fetchone())


def igdb_game(conn, igdb_id):
    return dict(conn.execute("SELECT * FROM game WHERE igdb_id = ?", (igdb_id,)).fetchone())


def prov(conn, source_id, key):
    """The entry's own provisional game."""
    return conn.execute("SELECT id FROM game WHERE provisional_source = ? AND provisional_key = ?",
                        (source_id, key)).fetchone()[0]


def states(conn):
    return {r[0] for r in conn.execute("SELECT state FROM resolution")}


# -- ids and basis ------------------------------------------------------------------------------

def test_ids_for_each_source():
    assert ids_for("steam-wishlist", "242050", {"appid": 242050}) == ((1,), "242050")
    assert ids_for("xbox-microsoft", "9ABC", {}) == ((11, 54), "9ABC")
    assert ids_for("xbox-wishlist", "9XYZ", {"platforms": None}) == ((11, 54), "9XYZ")
    assert ids_for("xbox-ta", "ta-1", {"platform": "Xbox One"}) is None
    assert ids_for("steam-wishlist", "5", {}) is None
    assert ids_for("steam-wishlist", "5", {"appid": True}) is None


def test_basis_uses_normalised_title_and_lookup_ids():
    assert basis_of("xbox-microsoft", "Halo™", {}) == basis_of("xbox-microsoft", "  HALO ", {})
    assert basis_of("xbox-microsoft", "Halo", {}) != basis_of("xbox-microsoft", "Halo 2", {})
    assert basis_of("steam-wishlist", "Halo", {"appid": 1}) != basis_of("steam-wishlist", "Halo", {"appid": 2})
    assert basis_of("xbox-ta", "!!!", {}) != basis_of("xbox-ta", "???", {})
    assert len(basis_of("xbox-ta", "Halo", {})) == 64


# -- the outcomes -------------------------------------------------------------------------------

def test_steam_appid_hit_resolves_by_id(conn):
    ingest(conn, "steam-wishlist", [steam(242050, "Hollow Knight")])
    igdb = FakeIgdb(external={"242050": 7}, records=[rec(7, "Hollow Knight")])
    counts = resolve_pending(conn, igdb, NOW)
    assert counts == {**dict.fromkeys(COUNT_KEYS, 0), "resolved": 1}
    r = res(conn, "steam-wishlist", "242050")
    assert (r["state"], r["method"], r["confidence"], r["attempts"], r["next_try_at"]) == (
        "resolved", "id:steam", 1.0, 0, None)
    assert game(conn, r["game_id"])["igdb_id"] == 7
    assert igdb.calls[0] == ("by_external", (1,), ("242050",))
    assert "search" not in igdb.names()


def test_untitled_owned_steam_game_resolves_by_entry_key(conn):
    ingest(conn, "steam", [{"key": "321", "title": "", "fields": {"appid": 654}}])
    igdb = FakeIgdb(external={"321": 7}, records=[rec(7, "Candle Quest")])
    counts = resolve_pending(conn, igdb, NOW)
    resolution = res(conn, "steam", "321")
    assert counts["resolved"] == 1
    assert resolution["method"] == "id:steam"
    assert game(conn, resolution["game_id"])["igdb_id"] == 7
    assert igdb.calls == [("by_external", (1,), ("321",)), ("games", (7,))]


def test_microsoft_id_miss_then_title_hit(conn):
    ingest(conn, "xbox-microsoft", [ms("9ABC", "Hollow Knight")])
    igdb = FakeIgdb(searches={"Hollow Knight": [rec(7, "Hollow Knight")]})
    assert resolve_pending(conn, igdb, NOW)["resolved"] == 1
    r = res(conn, "xbox-microsoft", "9ABC")
    assert (r["state"], r["method"], r["rule"], r["confidence"]) == ("resolved", "title", "exact-alias", 0.95)
    assert game(conn, r["game_id"])["igdb_id"] == 7
    assert igdb.calls[0] == ("by_external", (11, 54), ("9ABC",))
    assert igdb.calls[-1] == ("search", "Hollow Knight")


def test_ta_title_uncertain_goes_to_review_with_candidates(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Space Hall")])
    igdb = FakeIgdb(searches={"Space Hall": [rec(8, "Space Hall (2008)")]})
    assert resolve_pending(conn, igdb, NOW)["needs_review"] == 1
    r = res(conn, "xbox-ta", "ta-1")
    assert (r["state"], r["method"], r["rule"]) == ("needs_review", "title", "exact-alias")
    cands = json.loads(r["candidates"])
    assert [c["game_id"] for c in cands] == [igdb_game(conn, 8)["id"]]
    assert "by_external" not in igdb.names()  # TA rows carry no store id
    # still queryable by its own title: a provisional game of its own, never the candidate
    g = game(conn, r["game_id"])
    assert (g["provisional_source"], g["provisional_key"], g["name"], g["igdb_id"]) == (
        "xbox-ta", "ta-1", "Space Hall", None)


def test_no_candidate_goes_local_with_provisional_game(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Homebrew Thing")])
    assert resolve_pending(conn, FakeIgdb(), NOW)["local"] == 1
    r = res(conn, "xbox-ta", "ta-1")
    assert r["state"] == "local"
    g = game(conn, r["game_id"])
    assert (g["provisional_source"], g["provisional_key"], g["name"]) == ("xbox-ta", "ta-1", "Homebrew Thing")


def test_dlc_product_by_id_makes_effective_kind_dlc(conn):
    ingest(conn, "xbox-microsoft", [ms("9DLC", "Some Game: Season Pass")])
    igdb = FakeIgdb(external={"9DLC": 70}, records=[rec(70, "Some Game: Season Pass", game_type=7)])
    resolve_pending(conn, igdb, NOW)
    r = res(conn, "xbox-microsoft", "9DLC")
    assert (r["state"], r["method"]) == ("resolved", "id:microsoft")
    assert conn.execute("SELECT kind FROM entry WHERE source_key = '9DLC'").fetchone()[0] == "game"
    assert effective_kind(conn, "xbox-microsoft", "9DLC") == "dlc"


def test_game_by_id_keeps_entry_kind(conn):
    ingest(conn, "steam-wishlist", [steam(242050, "Hollow Knight")])
    resolve_pending(conn, FakeIgdb(external={"242050": 7}, records=[rec(7, "Hollow Knight")]), NOW)
    assert effective_kind(conn, "steam-wishlist", "242050") == "game"


def test_dlc_by_title_goes_to_review(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Some Game Season Pass")])
    igdb = FakeIgdb(searches={"Some Game Season Pass": [rec(70, "Some Game Season Pass", game_type=7)]})
    assert resolve_pending(conn, igdb, NOW)["needs_review"] == 1
    r = res(conn, "xbox-ta", "ta-1")
    assert r["state"] == "needs_review"
    assert [c["game_id"] for c in json.loads(r["candidates"])] == [igdb_game(conn, 70)["id"]]
    assert effective_kind(conn, "xbox-ta", "ta-1") == "game"


def test_bundle_by_id_links_children(conn):
    ingest(conn, "xbox-microsoft", [ms("9YAK", "The Yakuza Remastered Collection")])
    igdb = FakeIgdb(external={"9YAK": 50}, records=[rec(50, "The Yakuza Remastered Collection", game_type=3)],
                    bundles={50: [rec(51, "Yakuza 3 Remastered", game_type=9), rec(52, "Yakuza 4 Remastered", game_type=9),
                                  rec(53, "Yakuza Bonus Pack", game_type=13)]})
    resolve_pending(conn, igdb, NOW)
    r = res(conn, "xbox-microsoft", "9YAK")
    assert r["state"] == "resolved"
    children = {row[0] for row in conn.execute(
        "SELECT g.igdb_id FROM relation rel JOIN game g ON g.id = rel.other_id "
        "WHERE rel.game_id = ? AND rel.kind = 'bundle_contains'", (r["game_id"],))}
    assert children == {51, 52}
    assert ("bundle_contents", 50) in igdb.calls


STAR_VOYAGE_DLC = [rec(9002, "Star Voyage: Lost Moons", game_type=1),
                   rec(9003, "Star Voyage: Season Pass", game_type=7)]


def test_a_title_match_to_a_bundle_of_dlc_only_goes_to_review(conn):
    """I1: an owned "Complete Edition" whose IGDB namesake is a bundle of DLC only would become kind dlc and
    vanish from /v1/titles and /v1/match. By title that is a guess, so it goes to review, children unlinked."""
    ingest(conn, "xbox-ta", [ta("ta-1", "Star Voyage: Complete Edition")])
    igdb = FakeIgdb(searches={"Star Voyage: Complete Edition": [rec(9001, "Star Voyage: Complete Edition", 3)]},
                    bundles={9001: STAR_VOYAGE_DLC})
    assert resolve_pending(conn, igdb, NOW)["needs_review"] == 1
    r = res(conn, "xbox-ta", "ta-1")
    assert (r["state"], r["method"], r["rule"], r["game_id"]) == (
        "needs_review", "title", "exact-alias", prov(conn, "xbox-ta", "ta-1"))
    assert [c["game_id"] for c in json.loads(r["candidates"])] == [igdb_game(conn, 9001)["id"]]
    assert effective_kind(conn, "xbox-ta", "ta-1") == "game"
    assert conn.execute("SELECT COUNT(*) FROM relation WHERE kind LIKE 'bundle%'").fetchone()[0] == 0


def test_a_title_match_to_a_mixed_or_unfilled_bundle_still_resolves(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Star Voyage: Complete Edition"), ta("ta-2", "Empty Box Bundle")])
    igdb = FakeIgdb(searches={"Star Voyage: Complete Edition": [rec(9001, "Star Voyage: Complete Edition", 3)],
                              "Empty Box Bundle": [rec(9100, "Empty Box Bundle", 3)]},
                    bundles={9001: STAR_VOYAGE_DLC + [rec(9004, "Star Voyage", game_type=0)]})
    assert resolve_pending(conn, igdb, NOW)["resolved"] == 2
    assert effective_kind(conn, "xbox-ta", "ta-1") == "game"
    assert effective_kind(conn, "xbox-ta", "ta-2") == "game"


def test_a_bundle_of_dlc_only_by_id_is_still_dlc(conn):
    ingest(conn, "xbox-microsoft", [ms("9SV", "Star Voyage: Complete Edition")])
    igdb = FakeIgdb(external={"9SV": 9001}, records=[rec(9001, "Star Voyage: Complete Edition", 3)],
                    bundles={9001: STAR_VOYAGE_DLC})
    assert resolve_pending(conn, igdb, NOW)["resolved"] == 1
    assert (res(conn, "xbox-microsoft", "9SV")["method"], effective_kind(conn, "xbox-microsoft", "9SV")) == (
        "id:microsoft", "dlc")


def test_title_match_sees_the_family_of_a_search_result(conn):
    """An edition from search plus its base already known locally: both reach match_title, which folds."""
    upsert_igdb_game(conn, rec(300, "Persona 4 Golden"), NOW)
    ingest(conn, "xbox-ta", [ta("ta-1", "Persona 4")])
    igdb = FakeIgdb(searches={"Persona 4": [rec(301, "Persona 4 Golden Complete Edition", version_parent=300)]})
    resolve_pending(conn, igdb, NOW)
    r = res(conn, "xbox-ta", "ta-1")
    assert (r["state"], r["rule"]) == ("resolved", "edition-subset")
    assert game(conn, r["game_id"])["igdb_id"] == 300


def test_a_stub_family_member_is_never_a_candidate(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Persona 4")])
    igdb = FakeIgdb(searches={"Persona 4": [rec(301, "Persona 4 Golden Complete Edition", version_parent=300)]})
    resolve_pending(conn, igdb, NOW, budget=1)  # no budget left for back-fill: 300 stays a stub
    stub = igdb_game(conn, 300)
    assert is_stub(stub)
    r = res(conn, "xbox-ta", "ta-1")
    assert r["state"] == "needs_review"
    assert stub["id"] not in {c["game_id"] for c in json.loads(r["candidates"])}
    assert r["game_id"] != stub["id"]


# -- stubs: unknown, never resolved to ----------------------------------------------------------

def test_id_hit_on_a_stub_fetches_the_record(conn):
    upsert_igdb_game(conn, rec(1, "Halo 3: ODST", version_parent=7), NOW)  # 7 becomes a stub
    assert is_stub(igdb_game(conn, 7))
    ingest(conn, "steam-wishlist", [steam(400, "Halo 3")])
    igdb = FakeIgdb(external={"400": 7}, records=[rec(7, "Halo 3")])
    resolve_pending(conn, igdb, NOW)
    r = res(conn, "steam-wishlist", "400")
    assert r["state"] == "resolved"
    g = game(conn, r["game_id"])
    assert (g["igdb_id"], g["name"]) == (7, "Halo 3")
    assert ("games", (7,)) in igdb.calls


def test_never_resolved_to_a_stub_igdb_does_not_return(conn):
    upsert_igdb_game(conn, rec(1, "Halo 3: ODST", version_parent=7), NOW)
    stub_id = igdb_game(conn, 7)["id"]
    ingest(conn, "steam-wishlist", [steam(400, "Halo 3")])
    igdb = FakeIgdb(external={"400": 7})  # IGDB maps the appid, then has no record for the game
    resolve_pending(conn, igdb, NOW)
    r = res(conn, "steam-wishlist", "400")
    assert r["state"] == "local" and r["game_id"] != stub_id
    assert is_stub(igdb_game(conn, 7))


def test_nameless_record_is_not_resolved_to(conn):
    ingest(conn, "steam-wishlist", [steam(400, "Halo 3")])
    igdb = FakeIgdb(external={"400": 7}, records=[{"id": 7, "name": ""}],
                    searches={"Halo 3": [{"id": 7, "name": ""}]})
    resolve_pending(conn, igdb, NOW)
    r = res(conn, "steam-wishlist", "400")
    assert r["state"] == "local"
    assert conn.execute("SELECT COUNT(*) FROM game WHERE igdb_id = 7").fetchone()[0] == 0


def test_stubs_are_back_filled_with_leftover_budget(conn):
    upsert_igdb_game(conn, rec(1, "Halo 3: ODST", version_parent=7, remasters=[8]), NOW)
    igdb = FakeIgdb(records=[rec(7, "Halo 3"), rec(8, "Halo 3: ODST Remastered", game_type=9)])
    counts = resolve_pending(conn, igdb, NOW)
    assert counts == {**dict.fromkeys(COUNT_KEYS, 0), "stubs_filled": 2}
    assert igdb_game(conn, 7)["name"] == "Halo 3" and igdb_game(conn, 8)["name"] == "Halo 3: ODST Remastered"


def test_stub_back_fill_counts_against_the_budget(conn):
    upsert_igdb_game(conn, rec(1, "Hub", remasters=[11, 12, 13]), NOW)
    ingest(conn, "xbox-ta", [ta("ta-1", "Homebrew Thing")])
    igdb = FakeIgdb(records=[rec(11, "A"), rec(12, "B"), rec(13, "C")])
    counts = resolve_pending(conn, igdb, NOW, budget=3)
    assert counts["local"] == 1 and counts["stubs_filled"] == 2
    assert [c for c in igdb.calls if c[0] == "games"] == [("games", (11, 12))]


def test_a_missing_stub_does_not_spin(conn):
    upsert_igdb_game(conn, rec(1, "Halo 3: ODST", version_parent=7), NOW)
    igdb = FakeIgdb()  # IGDB never returns 7
    assert resolve_pending(conn, igdb, NOW)["stubs_filled"] == 0
    assert resolve_pending(conn, igdb, NOW + timedelta(minutes=5))["stubs_filled"] == 0
    assert igdb.names() == ["games"]  # asked once, not again on the next pass
    assert is_stub(igdb_game(conn, 7))
    resolve_pending(conn, igdb, NOW + timedelta(days=2))
    assert igdb.names() == ["games", "games"]  # retried a day later


def test_igdb_error_during_back_fill_stops_without_damage(conn):
    upsert_igdb_game(conn, rec(1, "Halo 3: ODST", version_parent=7), NOW)
    igdb = FakeIgdb(records=[rec(7, "Halo 3")])
    igdb.fail["games"] = IgdbError("IGDB unavailable", 60)
    assert resolve_pending(conn, igdb, NOW)["stubs_filled"] == 0
    assert is_stub(igdb_game(conn, 7))
    del igdb.fail["games"]
    assert resolve_pending(conn, igdb, NOW)["stubs_filled"] == 1


# -- outages ------------------------------------------------------------------------------------

def test_igdb_error_mid_batch_defers_and_stops(conn):
    ingest(conn, "xbox-ta", [ta("a", "Alpha"), ta("b", "Bravo"), ta("c", "Charlie")])
    igdb = FakeIgdb(searches={"Alpha": [rec(1, "Alpha")], "Bravo": [rec(2, "Bravo")], "Charlie": [rec(3, "Charlie")]})
    real_search = igdb.search

    def search(text, limit=10):
        if text == "Bravo":
            igdb.calls.append(("search", text))
            raise IgdbError("IGDB unavailable (/games, status 503)", 60)
        return real_search(text, limit)

    igdb.search = search
    counts = resolve_pending(conn, igdb, NOW)
    assert counts == {**dict.fromkeys(COUNT_KEYS, 0), "resolved": 1, "deferred": 1}
    assert res(conn, "xbox-ta", "a")["state"] == "resolved"
    b, c = res(conn, "xbox-ta", "b"), res(conn, "xbox-ta", "c")
    assert (b["state"], b["attempts"], b["next_try_at"], b["game_id"]) == (
        "pending", 1, fmt_ts(NOW + timedelta(seconds=60)), prov(conn, "xbox-ta", "b"))
    assert (c["state"], c["attempts"], c["next_try_at"], c["game_id"]) == (
        "pending", 0, None, prov(conn, "xbox-ta", "c"))
    assert ("search", "Charlie") not in igdb.calls  # the batch stopped
    assert states(conn) == {"resolved", "pending"}  # nothing went to review or local
    igdb.search = real_search
    later = resolve_pending(conn, igdb, NOW + timedelta(seconds=61))
    assert later["resolved"] == 2
    assert res(conn, "xbox-ta", "b")["attempts"] == 0


@pytest.mark.parametrize("stage", ["by_external", "games", "bundle_contents", "search"])
def test_an_outage_at_any_stage_leaves_the_entry_pending(conn, stage):
    ingest(conn, "xbox-microsoft", [ms("9YAK", "The Yakuza Remastered Collection")])
    hit = stage != "search"
    igdb = FakeIgdb(external={"9YAK": 50} if hit else {},
                    records=[rec(50, "The Yakuza Remastered Collection", game_type=3)],
                    bundles={50: [rec(51, "Yakuza 3 Remastered", game_type=9)]},
                    searches={"The Yakuza Remastered Collection": []})
    igdb.fail[stage] = IgdbError("IGDB rate limited", 60)
    counts = resolve_pending(conn, igdb, NOW)
    assert counts["deferred"] == 1 and counts["local"] == counts["needs_review"] == counts["resolved"] == 0
    r = res(conn, "xbox-microsoft", "9YAK")
    assert (r["state"], r["game_id"], r["attempts"], r["next_try_at"]) == (
        "pending", prov(conn, "xbox-microsoft", "9YAK"), 1, fmt_ts(NOW + timedelta(seconds=60)))
    assert igdb.calls[-1][0] == stage
    assert resolve_pending(conn, igdb, NOW + timedelta(seconds=30))["deferred"] == 0  # waits it out


def test_an_outage_on_a_resolved_entry_never_moves_it_to_review(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Alpha")])
    igdb = FakeIgdb(searches={"Alpha": [rec(1, "Alpha")]})
    resolve_pending(conn, igdb, NOW)
    set_title(conn, "xbox-ta", "ta-1", "Alpha Remake", NOW)
    igdb.fail["search"] = IgdbError("IGDB unavailable", 60)
    resolve_pending(conn, igdb, NOW)
    r = res(conn, "xbox-ta", "ta-1")
    assert (r["state"], r["attempts"], r["game_id"]) == ("pending", 1, prov(conn, "xbox-ta", "ta-1"))
    assert game(conn, r["game_id"])["name"] == "Alpha Remake"


def test_untitled_entry_with_no_id_hit_waits(conn):
    ingest(conn, "steam-wishlist", [steam(999, "")])
    igdb = FakeIgdb()
    counts = resolve_pending(conn, igdb, NOW)
    assert counts == {**dict.fromkeys(COUNT_KEYS, 0), "waiting": 1}
    r = res(conn, "steam-wishlist", "999")
    assert (r["state"], r["attempts"], r["game_id"]) == ("pending", 0, None)  # untitled: no provisional game
    assert "search" not in igdb.names()
    assert resolve_pending(conn, igdb, NOW + timedelta(minutes=5))["waiting"] == 0
    ingest(conn, "steam-wishlist", [steam(999, "Hollow Knight")], now=NOW + timedelta(minutes=10))
    igdb.searches["Hollow Knight"] = [rec(7, "Hollow Knight")]
    assert resolve_pending(conn, igdb, NOW + timedelta(minutes=10))["resolved"] == 1


# -- titles that change -------------------------------------------------------------------------

def test_title_gaining_trademark_is_not_re_resolved(conn):
    ingest(conn, "xbox-microsoft", [ms("9H", "Halo Infinite")])
    igdb = FakeIgdb(searches={"Halo Infinite": [rec(5, "Halo Infinite")]})
    resolve_pending(conn, igdb, NOW)
    before, calls = res(conn, "xbox-microsoft", "9H"), len(igdb.calls)
    ingest(conn, "xbox-microsoft", [ms("9H", "Halo Infinite™")], now=NOW + timedelta(hours=1))
    assert res(conn, "xbox-microsoft", "9H") == before
    assert resolve_pending(conn, igdb, NOW + timedelta(hours=1)) == dict.fromkeys(COUNT_KEYS, 0)
    assert len(igdb.calls) == calls


def test_renamed_entry_is_re_resolved_once(conn):
    ingest(conn, "xbox-wishlist", [ms("9W", "Project Codename")])
    igdb = FakeIgdb(searches={"Project Codename": [], "Real Name": [rec(9, "Real Name")]})
    resolve_pending(conn, igdb, NOW)
    assert res(conn, "xbox-wishlist", "9W")["state"] == "local"
    later = NOW + timedelta(hours=1)
    ingest(conn, "xbox-wishlist", [ms("9W", "Real Name")], now=later)
    assert res(conn, "xbox-wishlist", "9W")["state"] == "pending"
    assert resolve_pending(conn, igdb, later)["resolved"] == 1
    assert game(conn, res(conn, "xbox-wishlist", "9W")["game_id"])["igdb_id"] == 9
    calls = len(igdb.calls)
    ingest(conn, "xbox-wishlist", [ms("9W", "Real Name")], now=later + timedelta(hours=1))
    assert resolve_pending(conn, igdb, later + timedelta(hours=1)) == dict.fromkeys(COUNT_KEYS, 0)
    assert len(igdb.calls) == calls


def test_override_title_change_is_re_resolved_with_the_override(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Wrong Name")])
    igdb = FakeIgdb(searches={"Right Name": [rec(9, "Right Name")]})
    resolve_pending(conn, igdb, NOW)
    set_title(conn, "xbox-ta", "ta-1", "Right Name", NOW)
    assert resolve_pending(conn, igdb, NOW)["resolved"] == 1
    assert igdb.calls[-1] == ("search", "Right Name")


def test_pinned_resolution_survives_a_rename(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Alpha")])
    igdb = FakeIgdb(searches={"Alpha": [rec(1, "Alpha")], "Bravo": [rec(2, "Bravo")]})
    resolve_pending(conn, igdb, NOW)
    conn.execute("UPDATE resolution SET pinned = 1, method = 'override'")
    pinned, calls = res(conn, "xbox-ta", "ta-1"), len(igdb.calls)
    later = NOW + timedelta(hours=1)
    ingest(conn, "xbox-ta", [ta("ta-1", "Bravo")], now=later)
    assert res(conn, "xbox-ta", "ta-1") == pinned
    assert resolve_pending(conn, igdb, later) == dict.fromkeys(COUNT_KEYS, 0)
    assert resolve_one(conn, igdb, "xbox-ta", "ta-1", later) == "resolved"
    assert res(conn, "xbox-ta", "ta-1") == pinned and len(igdb.calls) == calls


def test_ignored_entry_is_skipped(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Alpha"), ta("ta-2", "Bravo")])
    set_ignored(conn, "xbox-ta", "ta-1", True, NOW)
    igdb = FakeIgdb(searches={"Alpha": [rec(1, "Alpha")], "Bravo": [rec(2, "Bravo")]})
    counts = resolve_pending(conn, igdb, NOW)
    assert counts["skipped"] == 1 and counts["resolved"] == 1
    assert ("search", "Alpha") not in igdb.calls
    r = res(conn, "xbox-ta", "ta-1")
    assert (r["state"], r["game_id"]) == ("ignored", None)
    assert resolve_pending(conn, igdb, NOW)["skipped"] == 0  # not revisited
    set_ignored(conn, "xbox-ta", "ta-1", False, NOW)
    assert resolve_pending(conn, igdb, NOW)["resolved"] == 1
    assert res(conn, "xbox-ta", "ta-1")["state"] == "resolved"


def test_resolve_one_returns_the_new_state(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Alpha")])
    assert resolve_one(conn, FakeIgdb(), "xbox-ta", "ta-1", NOW) == "local"
    igdb = FakeIgdb(searches={"Alpha": [rec(1, "Alpha")]})
    assert resolve_one(conn, igdb, "xbox-ta", "ta-1", NOW) == "resolved"
    igdb.fail["search"] = IgdbError("IGDB unavailable", 60)
    with pytest.raises(IgdbError):
        resolve_one(conn, igdb, "xbox-ta", "ta-1", NOW)
    assert res(conn, "xbox-ta", "ta-1")["state"] == "pending"


def test_gone_entries_are_not_resolved(conn):
    ingest(conn, "xbox-ta", [ta("ta-1", "Alpha")])
    conn.execute("UPDATE entry SET gone_at = ?", (fmt_ts(NOW),))
    igdb = FakeIgdb()
    assert resolve_pending(conn, igdb, NOW) == dict.fromkeys(COUNT_KEYS, 0)
    assert igdb.calls == []


# -- ingest -------------------------------------------------------------------------------------

def test_ingest_marks_new_entries_pending_in_its_transaction(tmp_path):
    path = str(tmp_path / "db.sqlite")
    c = connect(path)
    migrate(c)
    ensure_sources(c, REGISTRY)
    ingest(c, "steam-wishlist", [steam(1, "One"), steam(2, "")])
    c.close()  # a crash after the commit: the rows are there
    c = connect(path)
    rows = {r["source_key"]: dict(r) for r in c.execute("SELECT * FROM resolution")}
    assert set(rows) == {"1", "2"}
    assert rows["1"]["state"] == rows["2"]["state"] == "pending"
    assert rows["1"]["basis"] == basis_of("steam-wishlist", "One", {"appid": 1})
    c.close()


def test_a_failed_ingest_leaves_no_pending_rows(conn):
    conn.execute("CREATE TRIGGER boom BEFORE UPDATE OF accepted_generation ON source "
                 "BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(sqlite3.IntegrityError):
        ingest(conn, "xbox-ta", [ta("ta-1", "Alpha")])
    assert conn.execute("SELECT COUNT(*) FROM resolution").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM entry").fetchone()[0] == 0


def test_ingest_basis_uses_the_kept_title_and_the_override(conn):
    ingest(conn, "steam-wishlist", [steam(1, "One")])
    resolve_pending(conn, FakeIgdb(external={"1": 3}, records=[rec(3, "One")]), NOW)
    ingest(conn, "steam-wishlist", [steam(1, "")])  # an untitled delivery keeps the stored title
    assert res(conn, "steam-wishlist", "1")["state"] == "resolved"
    ingest(conn, "xbox-ta", [ta("ta-1", "Alpha")])
    resolve_pending(conn, FakeIgdb(searches={"Better": [rec(4, "Better")]}), NOW)
    set_title(conn, "xbox-ta", "ta-1", "Better", NOW)
    resolve_pending(conn, FakeIgdb(searches={"Better": [rec(4, "Better")]}), NOW)
    assert res(conn, "xbox-ta", "ta-1")["state"] == "resolved"
    ingest(conn, "xbox-ta", [ta("ta-1", "Alpha")])  # same source title, override unchanged
    assert res(conn, "xbox-ta", "ta-1")["state"] == "resolved"


# -- the worker ---------------------------------------------------------------------------------

@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "w.sqlite")
    c = connect(path)
    migrate(c)
    ensure_sources(c, REGISTRY)
    c.close()
    return path


def _ingest_at(path, source_id, entries):
    c = connect(path)
    ingest(c, source_id, entries)
    c.close()


def make_worker(path, igdb, **kw):
    made = []

    def factory():
        made.append(igdb)
        return igdb

    w = Worker(lambda: connect(path), factory, clock=lambda: NOW, **kw)
    return w, made


def test_worker_idle_busy_and_outage_delays(db_path):
    igdb = FakeIgdb(searches={"Alpha": [rec(1, "Alpha")], "Bravo": [rec(2, "Bravo")]})
    w, made = make_worker(db_path, igdb, budget=1)
    assert w.run_once() == IDLE_DELAY == 300
    _ingest_at(db_path, "xbox-ta", [ta("a", "Alpha"), ta("b", "Bravo")])
    assert w.run_once() == BUSY_DELAY == 30  # one done, one left
    assert w.run_once() == IDLE_DELAY
    _ingest_at(db_path, "xbox-ta", [ta("c", "Charlie")])
    igdb.fail["search"] = IgdbError("IGDB rate limited", 42)
    assert w.run_once() == 42
    _ingest_at(db_path, "xbox-ta", [ta("d", "Delta")])
    igdb.fail["search"] = IgdbError("IGDB rejected /games with status 400", 3600, transient=False)
    assert w.run_once() == IDLE_DELAY  # a rejected query is that entry's problem, not a reason to wait
    assert len(made) == 1  # one Igdb for the worker's life


def test_worker_crash_is_logged_without_titles_and_the_loop_goes_on(db_path, caplog):
    _ingest_at(db_path, "xbox-ta", [ta("a", "Alpha")])
    igdb = FakeIgdb(searches={"Alpha": [rec(1, "Alpha")]})
    delays, opened = [], []
    w = None

    def factory():
        opened.append(1)
        if len(opened) == 1:
            raise sqlite3.OperationalError("disk I/O error near Secret Title")
        return connect(db_path)

    def sleep(s):
        delays.append(s)
        if len(delays) == 2:
            w.stop(timeout=0)

    w = Worker(factory, lambda: igdb, clock=lambda: NOW, sleep=sleep)
    with caplog.at_level(logging.INFO, logger="gamelib.resolve"):
        w.start()
        w._thread.join(5)
    assert not w._thread.is_alive()
    assert delays == [IDLE_DELAY, IDLE_DELAY]  # the crashed pass, then a normal one
    c = connect(db_path)
    assert res(c, "xbox-ta", "a")["state"] == "resolved"
    c.close()
    warned = [r.getMessage() for r in caplog.records if r.levelno > logging.DEBUG]
    assert warned and all("Secret Title" not in m for m in warned)


def test_an_entry_that_raises_does_not_block_the_rest(conn, caplog):
    ingest(conn, "xbox-ta", [ta("a", "Secret Title"), ta("b", "Bravo")])
    igdb = FakeIgdb(searches={"Bravo": [rec(2, "Bravo")]})
    real_search = igdb.search

    def search(text, limit=10):
        if text == "Secret Title":
            raise RuntimeError("bad record shape near Secret Title")
        return real_search(text, limit)

    igdb.search = search
    with caplog.at_level(logging.INFO, logger="gamelib.resolve"):
        counts = resolve_pending(conn, igdb, NOW)
    assert counts["resolved"] == 1 and counts["failed"] == 1 and counts["deferred"] == 0
    a = res(conn, "xbox-ta", "a")
    assert (a["state"], a["attempts"], a["game_id"], a["next_try_at"]) == (
        "pending", 1, prov(conn, "xbox-ta", "a"), fmt_ts(NOW + timedelta(hours=1)))
    assert res(conn, "xbox-ta", "b")["state"] == "resolved"
    warned = [r.getMessage() for r in caplog.records if r.levelno > logging.DEBUG]
    assert warned and all("Secret Title" not in m for m in warned)
    assert resolve_pending(conn, igdb, NOW + timedelta(minutes=5))["failed"] == 0  # waits, no spin


def test_a_blank_title_is_treated_as_untitled(conn):
    """Ingest strips such titles already; SQL TRIM (the effective title) only strips spaces."""
    ingest(conn, "xbox-ta", [ta("a", "Alpha")])
    conn.execute("UPDATE entry SET title = '\t'")
    igdb = FakeIgdb()
    assert resolve_pending(conn, igdb, NOW)["waiting"] == 1
    assert igdb.calls == []
    assert (res(conn, "xbox-ta", "a")["state"], res(conn, "xbox-ta", "a")["game_id"]) == ("pending", None)


def test_worker_stop_returns_promptly(db_path):
    w, _ = make_worker(db_path, FakeIgdb())
    w.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    w.stop()
    assert time.monotonic() - t0 < 1.0
    assert not any(t.name == "game-library-resolver" for t in threading.enumerate())


def test_worker_uses_a_fresh_connection_per_pass(db_path):
    opened = []

    def factory():
        c = connect(db_path)
        opened.append(c)
        return c

    w = Worker(factory, lambda: FakeIgdb(), clock=lambda: NOW)
    w.run_once()
    w.run_once()
    assert len(opened) == 2
    for c in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")


# -- fix round: ruling I11, provisional games while pending, retries, stop ----------------------

def test_a_new_titled_entry_points_at_its_provisional_game_from_ingest(conn):
    ingest(conn, "steam-wishlist", [steam(1, "One"), steam(2, "")])
    one, two = res(conn, "steam-wishlist", "1"), res(conn, "steam-wishlist", "2")
    assert one["state"] == "pending" and game(conn, one["game_id"])["name"] == "One"
    assert one["game_id"] == prov(conn, "steam-wishlist", "1")
    assert two["state"] == "pending" and two["game_id"] is None


def test_retitled_appid_entry_keeps_a_game_through_an_outage(conn):
    ingest(conn, "steam-wishlist", [steam(400, "Halo 3")])
    igdb = FakeIgdb(external={"400": 7}, records=[rec(7, "Halo 3")])
    resolve_pending(conn, igdb, NOW)
    igdb_gid = igdb_game(conn, 7)["id"]
    assert res(conn, "steam-wishlist", "400")["game_id"] == igdb_gid
    ingest(conn, "steam-wishlist", [steam(400, "Halo 3: Remastered")], now=NOW + timedelta(hours=1))
    r = res(conn, "steam-wishlist", "400")
    assert (r["state"], r["game_id"]) == ("pending", prov(conn, "steam-wishlist", "400"))
    assert game(conn, r["game_id"])["name"] == "Halo 3: Remastered"
    igdb.fail["by_external"] = IgdbError("IGDB unavailable", 60)
    assert resolve_pending(conn, igdb, NOW + timedelta(hours=1))["deferred"] == 1
    r = res(conn, "steam-wishlist", "400")
    assert (r["state"], r["game_id"]) == ("pending", prov(conn, "steam-wishlist", "400"))
    del igdb.fail["by_external"]
    assert resolve_pending(conn, igdb, NOW + timedelta(hours=2))["resolved"] == 1
    r = res(conn, "steam-wishlist", "400")
    assert (r["state"], r["game_id"], r["method"]) == ("resolved", igdb_gid, "id:steam")


def _rejecting(igdb, text):
    real = igdb.search

    def search(t, limit=10):
        if t == text:
            igdb.calls.append(("search", t))
            raise IgdbError("IGDB rejected /games with status 400", 3600, transient=False)
        return real(t, limit)

    igdb.search = search


def test_a_rejected_query_defers_only_its_entry(conn):
    """The reviewer's probe: A is always rejected (non-transient), B resolves on the first pass."""
    ingest(conn, "xbox-ta", [ta("a", "Alpha"), ta("b", "Bravo")])
    igdb = FakeIgdb(searches={"Bravo": [rec(2, "Bravo")]})
    _rejecting(igdb, "Alpha")
    counts = resolve_pending(conn, igdb, NOW)
    assert counts == {**dict.fromkeys(COUNT_KEYS, 0), "deferred": 1, "resolved": 1}
    assert res(conn, "xbox-ta", "b")["state"] == "resolved"
    for hour in range(1, 7):
        resolve_pending(conn, igdb, NOW + timedelta(hours=hour, seconds=1))
    a = res(conn, "xbox-ta", "a")  # asked at +1h and +3h (waits 1h, 2h, then 4h: backing off)
    assert (a["state"], a["attempts"], a["game_id"]) == ("pending", 3, prov(conn, "xbox-ta", "a"))
    assert res(conn, "xbox-ta", "b")["state"] == "resolved"


def test_failed_entries_queue_behind_fresh_ones(conn):
    ingest(conn, "xbox-ta", [ta("a", "Alpha")])
    igdb = FakeIgdb(searches={"Bravo": [rec(2, "Bravo")]})
    _rejecting(igdb, "Alpha")
    resolve_pending(conn, igdb, NOW, budget=1)
    ingest(conn, "xbox-ta", [ta("b", "Bravo")], now=NOW + timedelta(minutes=1))
    later = NOW + timedelta(hours=2)  # A is due again, and older; B has fewer attempts
    assert resolve_pending(conn, igdb, later, budget=1)["resolved"] == 1
    assert res(conn, "xbox-ta", "b")["state"] == "resolved"
    assert res(conn, "xbox-ta", "a")["attempts"] == 1


def test_local_is_retried_after_31_days_review_never(conn):
    """A day past the IGDB cache's 30 days, so the retry asks IGDB afresh rather than reading the cached miss."""
    ingest(conn, "xbox-ta", [ta("l", "Unreleased Thing"), ta("r", "Space Hall")])
    igdb = FakeIgdb(searches={"Space Hall": [rec(8, "Space Hall (2008)")]})
    resolve_pending(conn, igdb, NOW)
    local, review = res(conn, "xbox-ta", "l"), res(conn, "xbox-ta", "r")
    assert (local["state"], local["next_try_at"]) == ("local", fmt_ts(NOW + timedelta(days=31)))
    assert (review["state"], review["next_try_at"]) == ("needs_review", None)
    assert resolve_pending(conn, igdb, NOW + timedelta(days=30, hours=12)) == dict.fromkeys(COUNT_KEYS, 0)
    igdb.searches["Unreleased Thing"] = [rec(9, "Unreleased Thing")]
    calls = len(igdb.calls)
    counts = resolve_pending(conn, igdb, NOW + timedelta(days=31))
    assert counts == {**dict.fromkeys(COUNT_KEYS, 0), "resolved": 1}
    assert igdb.calls[calls:] == [("search", "Unreleased Thing")]
    assert res(conn, "xbox-ta", "l")["state"] == "resolved"
    assert res(conn, "xbox-ta", "r") == review


def test_a_database_error_is_not_blamed_on_the_entry(conn):
    ingest(conn, "xbox-ta", [ta("a", "Alpha")])
    before = res(conn, "xbox-ta", "a")
    igdb = FakeIgdb()
    igdb.fail["search"] = sqlite3.OperationalError("database is locked")
    with pytest.raises(sqlite3.OperationalError):
        resolve_pending(conn, igdb, NOW)
    assert res(conn, "xbox-ta", "a") == before


def test_a_rejected_back_fill_does_not_stop_the_pass_or_spin(conn):
    upsert_igdb_game(conn, rec(1, "Halo 3: ODST", version_parent=7), NOW)
    igdb = FakeIgdb(records=[rec(7, "Halo 3")])
    igdb.fail["games"] = IgdbError("IGDB rejected /games with status 400", 3600, transient=False)
    assert resolve_pending(conn, igdb, NOW)["stubs_filled"] == 0
    resolve_pending(conn, igdb, NOW + timedelta(minutes=5))
    assert igdb.names() == ["games"]  # the stub waits like a missing one
    assert is_stub(igdb_game(conn, 7))


def test_stop_during_a_slow_pass_leaves_no_later_write(db_path):
    _ingest_at(db_path, "xbox-ta", [ta("a", "Alpha"), ta("b", "Bravo"), ta("c", "Charlie")])
    started, release = threading.Event(), threading.Event()
    igdb = FakeIgdb(searches={t: [rec(i, t)] for i, t in enumerate(("Alpha", "Bravo", "Charlie"), 1)})
    real = igdb.search

    def search(text, limit=10):
        started.set()
        release.wait(5)
        return real(text, limit)

    igdb.search = search
    w, _ = make_worker(db_path, igdb)
    w.start()
    assert started.wait(5)
    threading.Timer(0.1, release.set).start()  # the entry in flight finishes after stop() is called
    w.stop()
    assert not w._thread.is_alive()
    c = connect(db_path)
    snapshot = [tuple(r) for r in c.execute("SELECT * FROM resolution ORDER BY source_key")]
    assert [r[3] for r in snapshot] == ["resolved", "pending", "pending"]  # one entry, then it stopped
    time.sleep(0.2)
    assert [tuple(r) for r in c.execute("SELECT * FROM resolution ORDER BY source_key")] == snapshot
    c.close()


# -- follow-ups: ignored entries get no provisional game; rejected queries back off --------------

def test_an_ignored_entry_gets_no_provisional_game_when_it_changes(conn):
    ingest(conn, "xbox-ta", [ta("a", "Alpha")])
    set_ignored(conn, "xbox-ta", "a", True, NOW)
    resolve_pending(conn, FakeIgdb(), NOW)
    assert (res(conn, "xbox-ta", "a")["state"], res(conn, "xbox-ta", "a")["game_id"]) == ("ignored", None)
    ingest(conn, "xbox-ta", [ta("a", "Alpha Renamed")], now=NOW + timedelta(hours=1))
    r = res(conn, "xbox-ta", "a")
    assert (r["state"], r["game_id"]) == ("pending", None)
    assert game(conn, prov(conn, "xbox-ta", "a"))["name"] == "Alpha"  # not created, not re-titled
    assert conn.execute("SELECT COUNT(*) FROM alias WHERE alias_norm = 'alpha renamed'").fetchone()[0] == 0


def test_rejected_queries_back_off_up_to_7_days(conn):
    ingest(conn, "xbox-ta", [ta("a", "Alpha")])
    igdb = FakeIgdb()
    _rejecting(igdb, "Alpha")
    at, waits = NOW, []
    for _ in range(10):
        resolve_pending(conn, igdb, at)
        nxt = parse_ts(res(conn, "xbox-ta", "a")["next_try_at"])
        waits.append((nxt - at) / timedelta(hours=1))
        at = nxt
    assert waits == [1, 2, 4, 8, 16, 32, 64, 128, 168, 168]
    assert res(conn, "xbox-ta", "a")["attempts"] == 10


def test_transient_waits_do_not_grow(conn):
    ingest(conn, "xbox-ta", [ta("a", "Alpha")])
    igdb = FakeIgdb()
    igdb.fail["search"] = IgdbError("IGDB unavailable", 60)
    at = NOW
    for _ in range(3):
        resolve_pending(conn, igdb, at)
        nxt = parse_ts(res(conn, "xbox-ta", "a")["next_try_at"])
        assert nxt - at == timedelta(seconds=60)
        at = nxt
    assert res(conn, "xbox-ta", "a")["attempts"] == 3


# -- fix wave after the final review ------------------------------------------------------------

def test_mark_missing_is_quick_for_a_library_and_then_a_no_op(conn):
    """C1: 2,000 entries from before the upgrade get their rows at start-up well within a second."""
    ingest(conn, "xbox-ta", [ta(f"ta-{i}", f"Game Number {i}") for i in range(2000)])
    conn.execute("DELETE FROM resolution")
    conn.execute("DELETE FROM game")
    started = time.perf_counter()
    assert mark_missing(conn, NOW) == 2000
    took = time.perf_counter() - started
    assert took < 1.0, took
    assert conn.execute("SELECT COUNT(*) FROM resolution WHERE state = 'pending' AND game_id IS NOT NULL"
                        ).fetchone()[0] == 2000
    assert mark_missing(conn, NOW) == 0


def test_each_worker_pass_logs_one_info_line_with_its_counts(db_path, caplog):
    """I3: the resolver's activity shows in the pod log; counts only, no titles."""
    _ingest_at(db_path, "xbox-ta", [ta("a", "Secret Title"), ta("b", "Other Secret")])
    igdb = FakeIgdb(searches={"Secret Title": [rec(1, "Secret Title")]})
    w, _ = make_worker(db_path, igdb)
    with caplog.at_level(logging.INFO, logger="gamelib.resolve"):
        w.run_once()
        w.run_once()
    lines = [r.getMessage() for r in caplog.records if r.name == "gamelib.resolve" and r.levelno == logging.INFO]
    assert lines == [
        "resolver pass: resolved=1 needs_review=0 local=1 deferred=0 waiting=0 failed=0 skipped=0 stubs_filled=0; "
        "next pass in 300 s",
        "resolver pass: resolved=0 needs_review=0 local=0 deferred=0 waiting=0 failed=0 skipped=0 stubs_filled=0; "
        "next pass in 300 s"]
    assert not any("Secret" in r.getMessage() for r in caplog.records)


def test_due_stubs_left_over_keep_the_worker_busy(db_path):
    """Back-fill that leaves due stubs behind (budget spent) is more work: the next pass comes after BUSY_DELAY."""
    c = connect(db_path)
    upsert_igdb_game(c, rec(1, "Hub", remasters=[11, 12, 13]), NOW)
    c.close()
    igdb = FakeIgdb(records=[rec(11, "A"), rec(12, "B"), rec(13, "C")])
    w, _ = make_worker(db_path, igdb, budget=2)
    assert w.run_once() == BUSY_DELAY  # 11 and 12 filled, 13 still due
    assert w.run_once() == IDLE_DELAY  # 13 filled, nothing due
    _ingest_at(db_path, "xbox-ta", [ta("a", "Alpha"), ta("b", "Bravo")])
    c = connect(db_path)
    upsert_igdb_game(c, rec(2, "Hub Two", remasters=[21]), NOW)
    c.close()
    assert w.run_once() == BUSY_DELAY  # the whole budget went on entries; stub 21 is still due
    assert w.run_once() == IDLE_DELAY


def test_a_local_manual_alias_for_a_canonical_game_resolves_before_igdb_search(conn):
    from gamelib.manual import alias

    gid = upsert_igdb_game(conn, rec(71, "Moonlight Knight"), NOW)
    alias(conn, {"game_id": gid, "alias": "Lúnar Champion™"})
    ingest(conn, "xbox-ta", [ta("ta-1", "Lunar Champion")])
    igdb = FakeIgdb()
    assert resolve_one(conn, igdb, "xbox-ta", "ta-1", NOW) == "resolved"
    r = res(conn, "xbox-ta", "ta-1")
    assert (r["game_id"], r["method"], r["rule"]) == (gid, "alias", "exact-alias")
    assert igdb.calls == []


def test_ambiguous_manual_aliases_go_to_review(conn):
    from gamelib.manual import alias

    first = upsert_igdb_game(conn, rec(71, "Moonlight Knight"), NOW)
    second = upsert_igdb_game(conn, rec(72, "Lunar Champion"), NOW)
    alias(conn, {"game_id": first, "alias": "Lunar Champion"})
    ingest(conn, "xbox-ta", [ta("ta-1", "Lunar Champion")])
    assert resolve_one(conn, FakeIgdb(), "xbox-ta", "ta-1", NOW) == "needs_review"
    r = res(conn, "xbox-ta", "ta-1")
    assert {item["game_id"] for item in json.loads(r["candidates"])} == {first, second}


def test_manual_alias_to_dlc_keeps_the_source_entry_queryable_as_a_game(conn):
    from gamelib.manual import alias

    gid = upsert_igdb_game(conn, rec(71, "Moonlight Knight Season Pass", game_type=7), NOW)
    alias(conn, {"game_id": gid, "alias": "Lunar Champion"})
    ingest(conn, "xbox-ta", [ta("ta-1", "Lunar Champion")])
    assert resolve_one(conn, FakeIgdb(), "xbox-ta", "ta-1", NOW) == "needs_review"
    assert effective_kind(conn, "xbox-ta", "ta-1") == "game"


def test_a_trusted_store_id_wins_over_a_manual_title_alias(conn):
    from gamelib.manual import alias

    gid = upsert_igdb_game(conn, rec(71, "Moonlight Knight"), NOW)
    alias(conn, {"game_id": gid, "alias": "Lunar Champion"})
    ingest(conn, "xbox-microsoft", [ms("9ABC", "Lunar Champion")])
    igdb = FakeIgdb(external={"9ABC": 72}, records=[rec(72, "Lunar Champion")])
    assert resolve_one(conn, igdb, "xbox-microsoft", "9ABC", NOW) == "resolved"
    r = res(conn, "xbox-microsoft", "9ABC")
    assert r["method"] == "id:microsoft"
    assert game(conn, r["game_id"])["igdb_id"] == 72


@pytest.mark.parametrize("rejected", [False, True])
def test_a_lookup_cannot_publish_after_a_concurrent_manual_retitle(conn, rejected):
    from contextlib import closing

    from gamelib import manual

    record_id = manual.create(conn, {"title": "Old Title", "format": "disc"}, {"manual"}, NOW)
    db_path = conn.execute("PRAGMA database_list").fetchone()["file"]

    class EditWhileSearching(FakeIgdb):
        def search(self, text, limit=10):
            with closing(connect(db_path)) as writer:
                manual.edit(writer, record_id, {"title": "Other Name"}, NOW)
            if rejected:
                raise IgdbError("lookup failed", retry_after=60)
            return super().search(text, limit)

    igdb = EditWhileSearching(searches={"Old Title": [rec(71, "Old Title")]})
    if rejected:
        with pytest.raises(IgdbError):
            resolve_one(conn, igdb, "manual", record_id, NOW)
    else:
        resolve_one(conn, igdb, "manual", record_id, NOW)
    r = res(conn, "manual", record_id)
    assert (r["state"], r["attempts"], r["next_try_at"]) == ("pending", 0, None)
    assert game(conn, r["game_id"])["name"] == "Other Name"


@pytest.mark.parametrize("known_competitor", [False, True])
def test_blocked_manual_alias_cannot_fall_through_to_a_different_canonical_game(conn, known_competitor):
    from gamelib.manual import alias

    first = upsert_igdb_game(conn, rec(71, "Dark Souls"), NOW)
    other = rec(72, "Dark Souls Remastered", game_type=9)
    expected = {first}
    if known_competitor:
        expected.add(upsert_igdb_game(conn, other, NOW))
    alias(conn, {"game_id": first, "alias": "Dark Souls Remastered"})
    ingest(conn, "xbox-ta", [ta("ta-1", "Dark Souls Remastered")])
    igdb = FakeIgdb(searches={"Dark Souls Remastered": [other]})
    assert resolve_one(conn, igdb, "xbox-ta", "ta-1", NOW) == "needs_review"
    r = res(conn, "xbox-ta", "ta-1")
    assert {item["game_id"] for item in json.loads(r["candidates"])} == expected
    assert igdb.calls == []


def test_an_inflight_local_resolution_keeps_the_latest_spelling(conn):
    from contextlib import closing

    from gamelib import manual

    record_id = manual.create(conn, {"title": "Moonlight Knight", "format": "disc"}, {"manual"}, NOW)
    db_path = conn.execute("PRAGMA database_list").fetchone()["file"]

    class EditWhileSearching(FakeIgdb):
        def search(self, text, limit=10):
            with closing(connect(db_path)) as writer:
                manual.edit(writer, record_id, {"title": "Moonlight KNIGHT"}, NOW)
            return []

    assert resolve_one(conn, EditWhileSearching(), "manual", record_id, NOW) == "local"
    r = res(conn, "manual", record_id)
    assert game(conn, r["game_id"])["name"] == "Moonlight KNIGHT"


@pytest.mark.parametrize(("target", "rival", "spelling"), [
    ("Space Hall II (2022)", "Space Hall 2 (2008)", "Space Hall 2"),
    ("Moonlight Knight", "Lunar Champion Digital Deluxe Edition", "Lunar Champion"),
])
def test_manual_alias_respects_rivals_with_the_same_signature(conn, target, rival, spelling):
    from gamelib.manual import alias

    first = upsert_igdb_game(conn, rec(71, target), NOW)
    second = upsert_igdb_game(conn, rec(72, rival), NOW)
    alias(conn, {"game_id": first, "alias": spelling})
    ingest(conn, "xbox-ta", [ta("ta-1", spelling)])
    assert resolve_one(conn, FakeIgdb(), "xbox-ta", "ta-1", NOW) == "needs_review"
    r = res(conn, "xbox-ta", "ta-1")
    assert {item["game_id"] for item in json.loads(r["candidates"])} == {first, second}
