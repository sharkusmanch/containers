"""The HTTP surface of plan 2: /v1/match, /v1/games, the review list, the IGDB settings, the resolver worker's
lifecycle and the resolver metrics (Task 8)."""
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from gamelib import db as dbmod
from gamelib.api import create_app
from gamelib.config import Settings
from gamelib.db import connect, migrate
from gamelib.games import add_bundle_contents, upsert_igdb_game
from gamelib.ingest import apply_snapshot
from gamelib.sources import REGISTRY, ensure_sources
from gamelib.timeutil import fmt_ts, parse_ts

NOW = parse_ts("2026-12-03T10:00:00Z")
SECRET = "igdb-s3cret-value"
CLIENT_ID = "igdb-client-id-value"
WORKER = "game-library-resolver"
PAG = {"proof": "pagination", "chains": [{"name": "licences", "exhausted": True},
                                         {"name": "orders", "exhausted": True}], "inputs": 1, "accounted": 1}
R = {"Authorization": "Bearer read-tok"}
A = {"Authorization": "Bearer admin-tok"}
F = {"Authorization": "Bearer feeds-tok"}


# --- helpers -----------------------------------------------------------------------------------------------

def ta(key, title, ownership="Owned", media="Digital", platform="xbox-one", kind="game"):
    return {"key": key, "title": title, "kind": kind,
            "fields": {"platform": platform, "ownership": ownership, "media": media, "released": None}}


def ms(key, title, evidence="paid", kind="game"):
    return {"key": key, "title": title, "kind": kind,
            "fields": {"evidence": evidence, "acquisition": "bought", "platforms": ["Xbox"], "gens": ["ConsoleGen8"],
                       "acquired": "2017-03-02", "game_key": title.lower()}}


def wl(key, title):
    return {"key": key, "title": title, "kind": "game", "fields": {"appid": int(key)} if key.isdigit() else {}}


_gen = [0]


def load(path, **by_source):
    """One generation per source, applied straight to the database (a fresh generation each call)."""
    with closing_db(path) as c:
        for sid, entries in by_source.items():
            sid = sid.replace("_", "-")
            _gen[0] += 1
            at = fmt_ts(NOW - timedelta(minutes=1) + timedelta(microseconds=_gen[0]))
            completeness = PAG if sid == "xbox-microsoft" else {"proof": REGISTRY[sid].proof, "expected": len(entries)}
            apply_snapshot(c, sid, {"generation": at, "attempt_at": at, "completeness": completeness,
                                    "entries": entries}, NOW)


@contextmanager
def closing_db(path):
    c = connect(path)
    try:
        yield c
    finally:
        c.close()


def game(path, igdb_id, name, game_type=0, **kw):
    with closing_db(path) as c:
        return upsert_igdb_game(c, {"id": igdb_id, "name": name, "game_type": game_type, **kw}, NOW)


def resolve(path, source_id, key, game_id, state="resolved", candidates=()):
    """What the resolver writes (the entry's provisional game is left behind)."""
    with closing_db(path) as c:
        c.execute("UPDATE resolution SET state = ?, game_id = COALESCE(?, game_id), method = 'id:test', "
                  "confidence = 1.0, candidates = ? WHERE source_id = ? AND source_key = ?",
                  (state, game_id, json.dumps(list(candidates)), source_id, key))


def provisional(path, source_id, key):
    with closing_db(path) as c:
        return c.execute("SELECT id FROM game WHERE provisional_source = ? AND provisional_key = ?",
                         (source_id, key)).fetchone()[0]


def resolution(path, source_id, key):
    with closing_db(path) as c:
        row = c.execute("SELECT * FROM resolution WHERE source_id = ? AND source_key = ?", (source_id, key)).fetchone()
        return dict(row) if row else None


def worker_threads():
    return [t for t in threading.enumerate() if t.name == WORKER and t.is_alive()]


class FakeTransport:
    """IGDB and Twitch answered from dicts; records every call."""

    def __init__(self, external=None, records=(), searches=None, bundles=None):
        self.external = dict(external or {})  # uid -> IGDB id
        self.records = {r["id"]: r for r in records}
        self.searches = dict(searches or {})  # search text -> [IGDB ids]
        self.bundles = dict(bundles or {})  # bundle id -> [records]
        self.calls = []
        self.lock = threading.Lock()
        self.down = False  # True: every call fails as urllib_transport fails

    def __call__(self, method, url, body, headers):
        with self.lock:
            self.calls.append((method, url, body))
        if self.down:
            raise OSError("URLError")
        if "twitch" in url:
            return 200, json.dumps({"access_token": "tok", "expires_in": 3600}).encode(), {}
        text = body.decode()
        if url.endswith("/external_games"):
            uids = [u for u in self.external if f'"{u}"' in text]
            return 200, json.dumps([{"game": self.external[u], "uid": u, "external_game_source": 11}
                                    for u in uids]).encode(), {}
        if text.startswith("search "):
            q = json.loads(text[len("search "):text.index(";")])
            return 200, json.dumps([self.records[i] for i in self.searches.get(q, ())]).encode(), {}
        if "where bundles = (" in text:
            bid = int(text.split("where bundles = (")[1].split(")")[0])
            return 200, json.dumps(self.bundles.get(bid, [])).encode(), {}
        if "where id = (" in text:
            ids = [int(x) for x in text.split("where id = (")[1].split(")")[0].split(",")]
            return 200, json.dumps([self.records[i] for i in ids if i in self.records]).encode(), {}
        return 200, b"[]", {}


def settings(path, creds=False, resolver=None, sources=tuple(REGISTRY)):
    kw = {}
    if creds:
        kw = {"igdb_client_id": CLIENT_ID, "igdb_client_secret": SECRET}
    if resolver is not None:
        kw["resolver"] = resolver
    elif creds:
        kw["resolver"] = True
    return Settings(
        db_path=path, read_tokens=frozenset({"read-tok"}), admin_tokens=frozenset({"admin-tok"}),
        ingest_tokens={"xbox-ta": frozenset({"xbox-tok"}), "xbox-microsoft": frozenset({"xbox-tok"}),
                       "xbox-wishlist": frozenset({"feeds-tok"}), "steam-wishlist": frozenset({"feeds-tok"})},
        sources=sources, max_body_bytes=100_000, port=8080, **kw)


@pytest.fixture
def path(tmp_path):
    p = str(tmp_path / "api.sqlite")  # the conftest `client` fixture's database
    c = connect(p)
    migrate(c)
    ensure_sources(c, REGISTRY)
    c.close()
    return p


@pytest.fixture
def app(path, clock_state):
    """An app factory: `with app(creds=..., resolver=..., transport=...) as client:`."""
    @contextmanager
    def make(transport=None, **kw):
        a = create_app(settings(path, **kw), clock=lambda: clock_state["now"],
                       igdb_transport=transport or FakeTransport())
        with TestClient(a) as c:
            yield c
    return make


def match(client, title, **params):
    return client.get("/v1/match", params={"title": title, **params}, headers=R)


def acb_library(path):
    """The spec's example: Black Flag owned through TA and the Microsoft Store, resolved to IGDB 1970."""
    load(path, xbox_ta=[ta("1", "Assassin’s Creed® IV: Black Flag")],
         xbox_microsoft=[ms("BRKMHZX1RCF2", "Assassin's Creed IV Black Flag")])
    acb = game(path, 1970, "Assassin's Creed IV Black Flag")
    resolve(path, "xbox-ta", "1", acb)
    resolve(path, "xbox-microsoft", "BRKMHZX1RCF2", acb)
    return acb


# --- /v1/match ----------------------------------------------------------------------------------------------

def test_spec_example_black_flag_is_owned_by_the_acronym_rule(client, path):
    acb = acb_library(path)
    r = match(client, "AC IV: Black Flag")
    assert r.status_code == 200
    body = r.json()
    assert (body["query"], body["verdict"], body["rule"], body["confidence"]) == (
        "AC IV: Black Flag", "owned", "acronym", 0.88)
    assert (body["in_library"], body["in_wishlist"], body["in_library_or_wishlist"]) == (True, False, True)
    assert body["game"] == {"id": acb, "igdb_id": 1970, "name": "Assassin's Creed IV Black Flag"}
    assert [(c["source"], c["status"], c["format"], c["platform_basis"]) for c in body["owned"]] == [
        ("xbox-microsoft", "owned", "digital", "licensed"), ("xbox-ta", "owned", "digital", "observed")]
    assert body["owned"][0]["evidence"] == "paid" and body["owned"][0]["acquired_at"] == "2017-03-02"
    assert body["owned"][0]["via_bundle"] is None and body["owned"][0]["via_edition"] is None
    assert body["wishlisted"] == [] and body["related"] == []
    assert body["candidates"][0]["game_id"] == acb
    ids = {s["id"]: s["state"] for s in body["sources"]}
    assert ids == {"xbox-ta": "ok", "xbox-microsoft": "ok", "xbox-wishlist": "never_imported",
                   "steam-wishlist": "never_imported", "steam": "never_imported", "manual": "ok"}
    assert sorted(body["not_ready_sources"]) == ["steam", "steam-wishlist", "xbox-wishlist"]


def test_the_worker_resolves_the_example_through_the_fake_transport(path, app, caplog):
    caplog.set_level(logging.DEBUG)
    load(path, xbox_ta=[ta("1", "Assassin’s Creed® IV: Black Flag")],
         xbox_microsoft=[ms("BRKMHZX1RCF2", "Assassin's Creed IV Black Flag")])
    record = {"id": 1970, "name": "Assassin's Creed IV Black Flag", "game_type": 0,
              "alternative_names": [{"name": "AC4"}]}
    tr = FakeTransport(external={"BRKMHZX1RCF2": 1970}, records=[record],
                       searches={"Assassin's Creed IV: Black Flag": [1970]})  # the TA title as searched
    with app(creds=True, transport=tr) as client:
        deadline = time.monotonic() + 15
        body = None
        while time.monotonic() < deadline:
            body = match(client, "AC IV: Black Flag").json()
            if body["verdict"] == "owned" and len(body["owned"]) == 2:
                break
            time.sleep(0.05)
        assert body["verdict"] == "owned" and body["game"]["igdb_id"] == 1970
        assert {c["source"] for c in body["owned"]} == {"xbox-ta", "xbox-microsoft"}
        assert resolution(path, "xbox-microsoft", "BRKMHZX1RCF2")["method"] == "id:microsoft"
        m = client.get("/metrics").text
        assert metric(m, "game_library_igdb_requests_total", outcome="ok") >= 3
        assert metric(m, "game_library_igdb_last_success_timestamp_seconds") == NOW.timestamp()
        assert metric(m, "game_library_resolution_entries", source="xbox-ta", state="resolved") == 1
        assert worker_threads()
    assert not worker_threads()
    assert SECRET not in caplog.text and CLIENT_ID not in caplog.text


def test_dark_souls_ii_against_only_iii_is_none(client, path):
    load(path, xbox_ta=[ta("3", "Dark Souls III")])
    ds3 = game(path, 11133, "Dark Souls III")
    resolve(path, "xbox-ta", "3", ds3)
    body = match(client, "Dark Souls II").json()
    assert (body["verdict"], body["game"], body["rule"], body["in_library"]) == ("none", None, None, False)
    assert ds3 not in [c["game_id"] for c in body["candidates"]]
    assert body["owned"] == []
    assert match(client, "Dark Souls 3").json()["verdict"] == "owned"


def test_a_remaster_only_library_is_related_not_owned(client, path):
    load(path, xbox_ta=[ta("9", "Assassin's Creed Rogue Remastered")])
    rr = game(path, 77, "Assassin's Creed Rogue Remastered", game_type=9)
    resolve(path, "xbox-ta", "9", rr)
    body = match(client, "Assassin's Creed Rogue").json()
    assert body["verdict"] != "owned" and body["in_library"] is False and body["game"] is None
    assert [(x["id"], x["in_library"]) for x in body["related"]] == [(rr, True)]


def test_an_unresolved_entry_is_queryable_under_its_own_title(client, path):
    load(path, xbox_ta=[ta("5", "Obscure Indie Thing", ownership="Xbox Game Pass Ultimate")])
    body = match(client, "Obscure Indie Thing").json()
    assert (body["verdict"], body["in_library"], body["rule"]) == ("subscription", False, "exact-alias")
    assert body["game"]["igdb_id"] is None


def as_v1(path):
    """The database as v0.1 leaves it: schema 1, entries and copies, no game or resolution."""
    with closing_db(path) as c:
        c.execute("DROP VIEW effective_copy")
        for table in ("copy_correction", "resolution", "relation", "alias", "game", "igdb_cache"):
            c.execute(f"DROP TABLE {table}")
        c.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")


def test_entries_from_before_the_upgrade_are_matched_at_once(path, app):
    """C1: entries delivered before the upgrade (or under v0.1 after a rollback) get their resolution row and
    provisional game at start-up, so `/v1/match` finds them with the resolver off."""
    load(path, xbox_ta=[ta("own", "Obscure Indie Thing"), ta("ign", "Hidden Thing"), ta("none", ""),
                        ta("gone", "Gone Thing")])
    with closing_db(path) as c:
        c.execute("INSERT INTO entry_override (source_id, source_key, ignored, updated_at) "
                  "VALUES ('xbox-ta', 'ign', 1, '2026-12-03T09:00:00.000000Z')")
        c.execute("UPDATE entry SET gone_at = '2026-12-03T09:00:00.000000Z' WHERE source_key = 'gone'")
    with app() as client:
        titles = client.get("/v1/titles", headers=R).json()["rows"]
    as_v1(path)
    with app() as client:
        body = match(client, "Obscure Indie Thing").json()
        assert (body["verdict"], body["in_library"], body["game"]["igdb_id"]) == ("owned", True, None)
        assert match(client, "Hidden Thing").json()["verdict"] == "none"
        assert match(client, "Gone Thing").json()["verdict"] == "none"
        assert client.get("/v1/titles", headers=R).json()["rows"] == titles
    p = provisional(path, "xbox-ta", "own")
    rows = {k: resolution(path, "xbox-ta", k) for k in ("own", "ign", "none", "gone")}
    assert {k: r and (r["state"], r["game_id"]) for k, r in rows.items()} == {
        "own": ("pending", p), "ign": ("pending", None), "none": ("pending", None), "gone": None}
    with closing_db(path) as c:
        before = [tuple(r) for r in c.execute("SELECT * FROM resolution ORDER BY 1, 2")], \
            [tuple(r) for r in c.execute("SELECT * FROM game ORDER BY id")]
    with app() as client:  # a second start changes nothing
        pass
    with closing_db(path) as c:
        assert before == ([tuple(r) for r in c.execute("SELECT * FROM resolution ORDER BY 1, 2")],
                          [tuple(r) for r in c.execute("SELECT * FROM game ORDER BY id")])


def test_a_review_entry_ranks_below_a_resolved_game_of_the_same_title(client, path):
    load(path, xbox_ta=[ta("h", "Halo")], xbox_microsoft=[ms("HALO1", "Halo")])
    h = game(path, 900, "Halo")
    resolve(path, "xbox-microsoft", "HALO1", h)
    resolve(path, "xbox-ta", "h", None, state="needs_review")
    body = match(client, "Halo").json()
    p = provisional(path, "xbox-ta", "h")
    assert (body["verdict"], body["game"]["id"]) == ("owned", h)
    assert [(c["source"], c["via_review"]) for c in body["owned"]] == [("xbox-microsoft", None), ("xbox-ta", p)]
    assert body["via_review"] is True  # merged: TA's copy changes nothing the Microsoft copy did not decide
    assert p in [c["game_id"] for c in body["candidates"]]


def test_a_review_entry_that_would_change_the_answer_makes_it_uncertain(client, path):
    """Ruling I14b: TA owns "Doom" (in review), the Steam wishlist holds IGDB "Doom". The review entry's owned
    copy would turn a wishlist answer into owned, so the answer is uncertain with both games listed."""
    load(path, xbox_ta=[ta("d", "Doom")], steam_wishlist=[wl("379720", "Doom")])
    doom = game(path, 7351, "Doom")
    resolve(path, "steam-wishlist", "379720", doom)
    resolve(path, "xbox-ta", "d", None, state="needs_review")
    p = provisional(path, "xbox-ta", "d")
    body = match(client, "Doom").json()
    assert (body["verdict"], body["game"], body["in_library"], body["in_wishlist"]) == ("uncertain", None, False, False)
    assert (body["owned"], body["wishlisted"], body["via_review"]) == ([], [], False)
    assert {p, doom} <= {c["game_id"] for c in body["candidates"]}


DOOM_1993, DOOM_2016 = 755222400, 1463097600  # IGDB first_release_date of each


def test_the_review_entry_may_be_the_other_doom(client, path):
    """Ruling I14b probe: TA's "Doom" in review is really the 1993 game (candidates 1993 and 2016); the Steam
    wishlist entry is resolved to the 2016 game. Neither "Doom" nor "DOOM (2016)" is owned."""
    load(path, xbox_ta=[ta("d", "Doom")], steam_wishlist=[wl("379720", "DOOM")])
    d93 = game(path, 673, "Doom", first_release_date=DOOM_1993)
    d16 = game(path, 7351, "Doom", first_release_date=DOOM_2016)
    resolve(path, "steam-wishlist", "379720", d16)
    resolve(path, "xbox-ta", "d", None, state="needs_review",
            candidates=[{"game_id": d93, "name": "Doom", "confidence": 0.95, "rule": "exact-alias"},
                        {"game_id": d16, "name": "Doom", "confidence": 0.95, "rule": "exact-alias"}])
    p = provisional(path, "xbox-ta", "d")
    for asked in ("Doom", "DOOM (2016)"):
        body = match(client, asked).json()
        assert (body["verdict"], body["game"], body["in_library"], body["owned"]) == ("uncertain", None, False, []), asked
        assert {p, d16} <= {c["game_id"] for c in body["candidates"]}, asked


def test_the_review_tie_break_needs_exactly_that_pair(client, path):
    # still pending (not in review): two games of one title stay uncertain
    load(path, xbox_ta=[ta("h", "Halo")], xbox_microsoft=[ms("HALO1", "Halo")])
    h = game(path, 900, "Halo")
    resolve(path, "xbox-microsoft", "HALO1", h)
    assert match(client, "Halo").json()["verdict"] == "uncertain"
    # in review, but a second, unrelated IGDB "Halo" also ties: uncertain
    resolve(path, "xbox-ta", "h", None, state="needs_review")
    load(path, steam_wishlist=[wl("42", "Halo")])
    h2 = game(path, 901, "Halo")
    resolve(path, "steam-wishlist", "42", h2)
    body = match(client, "Halo").json()
    assert body["verdict"] == "uncertain" and body["game"] is None
    assert {h, h2} <= {c["game_id"] for c in body["candidates"]}


def test_the_review_tie_break_ignores_a_bare_family_member(client, path):
    load(path, xbox_ta=[ta("h", "Halo")], xbox_microsoft=[ms("HD", "Halo Deluxe")])
    base = game(path, 900, "Halo")  # no entry: only a family member of the edition below
    deluxe = game(path, 902, "Halo Deluxe", version_parent=900)
    resolve(path, "xbox-microsoft", "HD", deluxe)
    resolve(path, "xbox-ta", "h", None, state="needs_review")
    body = match(client, "Halo").json()
    assert body["verdict"] == "uncertain" and body["in_library"] is False
    assert {base, provisional(path, "xbox-ta", "h")} <= {c["game_id"] for c in body["candidates"]}


def test_two_unresolved_entries_of_one_title_stay_two_games(client, path):
    load(path, xbox_ta=[ta("a", "Space Hall"), ta("b", "Space Hall", media="Disc")])
    body = match(client, "Space Hall").json()
    assert body["verdict"] == "uncertain"
    assert len({c["game_id"] for c in body["candidates"]}) == 2


def test_an_edition_owned_answers_for_its_base_game(client, path):
    load(path, xbox_ta=[ta("w", "The Witcher 3: Wild Hunt - Game of the Year Edition")])
    base = game(path, 1942, "The Witcher 3: Wild Hunt")
    goty = game(path, 22439, "The Witcher 3: Wild Hunt - Game of the Year Edition", version_parent=1942)
    resolve(path, "xbox-ta", "w", goty)
    body = match(client, "The Witcher 3: Wild Hunt").json()
    assert (body["verdict"], body["game"]["id"], body["rule"]) == ("owned", base, "exact-alias")
    assert (body["in_library"], body["edition_owned"]) == (True, True)
    assert [(c["source"], c["via_edition"]) for c in body["owned"]] == [("xbox-ta", goty)]
    # the same edition, not linked to its base by IGDB: one candidate reached by an edition word is uncertain
    load(path, xbox_microsoft=[ms("CE1", "The Witcher 3: Wild Hunt - Complete Edition")])
    ce = game(path, 55000, "The Witcher 3: Wild Hunt - Complete Edition")
    resolve(path, "xbox-microsoft", "CE1", ce)
    assert match(client, "The Witcher 3: Wild Hunt Complete Edition").json()["verdict"] == "owned"
    with closing_db(path) as c:
        c.execute("DELETE FROM resolution WHERE source_id = 'xbox-ta'")
    assert match(client, "The Witcher 3: Wild Hunt").json()["verdict"] == "uncertain"


def test_a_base_game_owned_does_not_own_its_edition(client, path):
    """Ruling I13: folding goes upwards only."""
    load(path, xbox_ta=[ta("w", "The Witcher 3: Wild Hunt")])
    base = game(path, 1942, "The Witcher 3: Wild Hunt")
    ce = game(path, 55000, "The Witcher 3: Wild Hunt - Complete Edition", version_parent=1942)
    resolve(path, "xbox-ta", "w", base)
    body = match(client, "The Witcher 3: Wild Hunt - Complete Edition").json()
    assert body["game"]["id"] == ce
    assert (body["verdict"], body["in_library"], body["in_library_or_wishlist"], body["edition_owned"]) == (
        "none", False, False, True)
    assert [(c["source"], c["status"], c["via_edition"]) for c in body["owned"]] == [("xbox-ta", "owned", base)]


def test_a_sibling_edition_owned_does_not_own_another(client, path):
    load(path, xbox_ta=[ta("g", "The Witcher 3: Wild Hunt - Game of the Year Edition")])
    game(path, 1942, "The Witcher 3: Wild Hunt")
    goty = game(path, 22439, "The Witcher 3: Wild Hunt - Game of the Year Edition", version_parent=1942)
    ce = game(path, 55000, "The Witcher 3: Wild Hunt - Complete Edition", version_parent=1942)
    resolve(path, "xbox-ta", "g", goty)
    body = match(client, "The Witcher 3: Wild Hunt - Complete Edition").json()
    assert body["game"]["id"] == ce
    assert (body["verdict"], body["in_library"], body["edition_owned"]) == ("none", False, True)
    assert [(c["source"], c["via_edition"]) for c in body["owned"]] == [("xbox-ta", goty)]


@pytest.mark.parametrize("owned, asked, verdict, edition_owned", [
    ("Persona 5", "Persona 5 Royal", "none", True),   # the base owned: Royal is not
    ("Persona 5 Royal", "Persona 5", "owned", True),   # Royal owned: it counts for its base
])
def test_persona_5_and_royal_fold_upwards_only(client, path, owned, asked, verdict, edition_owned):
    load(path, xbox_ta=[ta("p", owned)])
    p5 = game(path, 5000, "Persona 5")
    royal = game(path, 5001, "Persona 5 Royal", version_parent=5000)
    resolve(path, "xbox-ta", "p", p5 if owned == "Persona 5" else royal)
    body = match(client, asked).json()
    assert body["game"]["id"] == (royal if asked == "Persona 5 Royal" else p5)
    assert (body["verdict"], body["in_library"], body["edition_owned"]) == (verdict, verdict == "owned", edition_owned)


def test_an_edition_asked_by_edition_subset_is_not_owned_through_its_family(client, path):
    """Ruling I13b probe: the base owned, GOTY a local family member; the Complete Edition is in no index."""
    load(path, xbox_ta=[ta("w", "The Witcher 3: Wild Hunt")])
    base = game(path, 1942, "The Witcher 3: Wild Hunt")
    game(path, 22439, "The Witcher 3: Wild Hunt - Game of the Year Edition", version_parent=1942)
    resolve(path, "xbox-ta", "w", base)
    body = match(client, "The Witcher 3: Wild Hunt - Complete Edition").json()
    assert (body["rule"], body["game"]["id"]) == ("edition-subset", base)
    assert (body["verdict"], body["in_library"], body["edition_owned"]) == ("none", False, True)
    assert [(c["source"], c["status"], c["via_edition"]) for c in body["owned"]] == [("xbox-ta", "owned", base)]


@pytest.mark.parametrize("asked", ["Persona 5 Golden", "Persona 5 Ultimate Edition",
                                   "Persona 5 Game of the Year Edition"])
def test_persona_5_editions_not_in_the_index_are_not_owned(client, path, asked):
    load(path, xbox_ta=[ta("p", "Persona 5")])
    p5 = game(path, 5000, "Persona 5")
    game(path, 5001, "Persona 5 Royal", version_parent=5000)
    resolve(path, "xbox-ta", "p", p5)
    body = match(client, asked).json()
    assert body["rule"] == "edition-subset" and body["game"] is not None
    assert (body["verdict"], body["in_library"], body["edition_owned"]) == ("none", False, True)


def test_an_edition_two_levels_down_is_not_owned_either(client, path):
    """Depth 2: the owned game is an edition of an edition (Ultimate -> GOTY -> base)."""
    load(path, xbox_ta=[ta("u", "The Witcher 3: Wild Hunt - Ultimate Edition")])
    game(path, 1942, "The Witcher 3: Wild Hunt")
    game(path, 22439, "The Witcher 3: Wild Hunt - Game of the Year Edition", version_parent=1942)
    ult = game(path, 22440, "The Witcher 3: Wild Hunt - Ultimate Edition", version_parent=22439)
    resolve(path, "xbox-ta", "u", ult)
    body = match(client, "The Witcher 3: Wild Hunt - Complete Edition").json()
    assert body["rule"] == "edition-subset"
    assert (body["verdict"], body["in_library"], body["edition_owned"]) == ("none", False, True)
    assert match(client, "The Witcher 3: Wild Hunt - Ultimate Edition").json()["verdict"] == "owned"


def test_an_owned_edition_still_answers_for_its_base(client, path):
    load(path, xbox_ta=[ta("g", "Persona 4 Golden")])
    p4 = game(path, 4000, "Persona 4")
    p4g = game(path, 4001, "Persona 4 Golden", version_parent=4000)
    resolve(path, "xbox-ta", "g", p4g)
    body = match(client, "Persona 4").json()
    assert (body["verdict"], body["in_library"], body["game"]["id"]) == ("owned", True, p4)
    assert [(c["source"], c["via_edition"]) for c in body["owned"]] == [("xbox-ta", p4g)]


def test_a_game_owned_through_a_bundle_is_owned_via_the_bundle(client, path):
    load(path, xbox_microsoft=[ms("YRC", "The Yakuza Remastered Collection")])
    bundle = game(path, 500, "The Yakuza Remastered Collection", game_type=3)
    with closing_db(path) as c:
        add_bundle_contents(c, bundle, [{"id": 4, "name": "Yakuza 4 Remastered", "game_type": 9},
                                        {"id": 6, "name": "Yakuza Soundtrack Pack", "game_type": 13}], NOW)
    resolve(path, "xbox-microsoft", "YRC", bundle)
    body = match(client, "Yakuza 4 Remastered").json()
    assert body["verdict"] == "owned"
    assert [(c["source"], c["via_bundle"]) for c in body["owned"]] == [("xbox-microsoft", bundle)]
    assert match(client, "Yakuza Soundtrack Pack").json()["verdict"] == "none"


def test_dlc_is_matched_only_when_asked_for(client, path):
    load(path, xbox_microsoft=[ms("DLC1", "Minecraft Dungeons: Jungle Awakens")])
    base = game(path, 100, "Minecraft Dungeons")
    dlc = game(path, 101, "Minecraft Dungeons: Jungle Awakens", game_type=1, parent_game=100)
    resolve(path, "xbox-microsoft", "DLC1", dlc)
    assert match(client, "Minecraft Dungeons: Jungle Awakens").json()["verdict"] == "none"
    assert match(client, "Minecraft Dungeons").json()["verdict"] == "none"
    asked = match(client, "Minecraft Dungeons: Jungle Awakens", kind="dlc").json()
    assert (asked["verdict"], asked["game"]["id"]) == ("owned", dlc)
    base_asked = match(client, "Minecraft Dungeons", kind="game,dlc").json()
    assert base_asked["verdict"] in ("none", "uncertain") and base_asked["in_library"] is False
    assert base_asked["game"] in (None, {"id": base, "igdb_id": 100, "name": "Minecraft Dungeons"})
    assert match(client, "x", kind="app").status_code == 400


def test_match_require_and_query_checks(client, path):
    acb_library(path)
    r = match(client, "AC IV: Black Flag", require="steam-wishlist")
    assert r.status_code == 503
    assert r.json()["not_ready"] == [{"id": "steam-wishlist", "state": "never_imported", "reason": ""}]
    assert match(client, "AC IV: Black Flag", require="xbox-ta,xbox-microsoft").status_code == 200
    assert match(client, "AC IV: Black Flag", require="nope").status_code == 400
    assert client.get("/v1/match", params={"title": "x", "foo": "1"}, headers=R).status_code == 400
    assert client.get("/v1/match", headers=R).status_code == 400
    assert client.get("/v1/match", params={"title": "  "}, headers=R).status_code == 400
    post = client.post("/v1/match", json={"titles": ["AC IV: Black Flag"], "require": ["steam-wishlist"]}, headers=R)
    assert post.status_code == 503


def test_batch_with_query_side_aliases(client, path):
    acb = acb_library(path)
    load(path, xbox_wishlist=[wl("MCC", "Halo: The Master Chief Collection")])
    mcc = game(path, 4000, "Halo: The Master Chief Collection")
    resolve(path, "xbox-wishlist", "MCC", mcc)
    body = {"titles": ["MCC Halo", "Nothing Like It", "AC IV: Black Flag", "MCC Halo"],
            "aliases": {"MCC Halo": ["Halo: The Master Chief Collection"]}}
    r = client.post("/v1/match", json=body, headers=R)
    assert r.status_code == 200
    results = r.json()["results"]
    assert [x["query"] for x in results] == body["titles"]
    assert [x["verdict"] for x in results] == ["wishlisted", "none", "owned", "wishlisted"]
    assert results[0]["game"]["id"] == mcc and results[2]["game"]["id"] == acb
    assert results[0]["in_wishlist"] is True and results[0]["in_library_or_wishlist"] is True
    # the alias is tried for its own title only
    alone = client.post("/v1/match", json={"titles": ["MCC Halo"]}, headers=R).json()["results"][0]
    assert alone["verdict"] in ("none", "uncertain")


def test_batch_aliases_that_disagree_are_uncertain(client, path):
    load(path, xbox_ta=[ta("1", "Forza Horizon 4"), ta("2", "Forza Motorsport 7")])
    fh4, fm7 = game(path, 10, "Forza Horizon 4"), game(path, 11, "Forza Motorsport 7")
    resolve(path, "xbox-ta", "1", fh4)
    resolve(path, "xbox-ta", "2", fm7)
    r = client.post("/v1/match", json={"titles": ["Forza"], "aliases": {"Forza": ["Forza Horizon 4",
                                                                                   "Forza Motorsport 7"]}}, headers=R)
    res = r.json()["results"][0]
    assert (res["verdict"], res["game"], res["in_library"]) == ("uncertain", None, False)
    assert {fh4, fm7} <= {c["game_id"] for c in res["candidates"]}
    # aliases of one game agree: the strongest match wins
    r = client.post("/v1/match", json={"titles": ["FH4"], "aliases": {"FH4": ["Forza Horizon 4", "Forza Horizon IV"]}},
                    headers=R)
    res = r.json()["results"][0]
    assert (res["verdict"], res["game"]["id"], res["confidence"]) == ("owned", fh4, 0.95)
    # a scored hit more confident than an exact alias still loses to it: rule order first
    typo = match(client, "Forza Horizn 4").json()
    assert (typo["verdict"], typo["rule"]) == ("owned", "scored") and typo["confidence"] > 0.95
    r = client.post("/v1/match", json={"titles": ["Forza Horizn 4"], "aliases": {"Forza Horizn 4": ["Forza Horizon 4"]}},
                    headers=R)
    res = r.json()["results"][0]
    assert (res["game"]["id"], res["rule"], res["confidence"]) == (fh4, "exact-alias", 0.95)


@pytest.mark.parametrize("body", [
    [], {"titles": []}, {"titles": "Halo"}, {"titles": [5]}, {"titles": [""]}, {"titles": ["x"] * 51},
    {"titles": ["x"], "aliases": {"x": ["y"] * 51}},
    {"titles": ["x"], "aliases": {"y": ["z"]}}, {"titles": ["x"], "aliases": {"x": "z"}},
    {"titles": ["x"], "aliases": {"x": [1]}}, {"titles": ["x"], "require": "xbox-ta"},
    {"titles": ["x"], "extra": 1}, {"titles": ["x"], "kind": ["app"]}, {"titles": ["x"], "kind": []}])
def test_batch_bodies_that_are_refused(client, body):
    assert client.post("/v1/match", json=body, headers=R).status_code == 422


def test_a_batch_takes_up_to_50_titles_and_50_spellings(client):
    """I4: at ~0.1-0.2 s a spelling against a ~2k-game library, 50 keeps a batch well inside the ingress timeout."""
    titles = [f"Title {i}" for i in range(50)]
    r = client.post("/v1/match", json={"titles": titles, "aliases": {"Title 0": [f"Spelling {i}" for i in range(50)]}},
                    headers=R)
    assert r.status_code == 200 and len(r.json()["results"]) == 50


def test_match_never_calls_igdb(path, app):
    acb_library(path)
    tr = FakeTransport()
    with app(creds=True, resolver=False, transport=tr) as client:
        assert match(client, "AC IV: Black Flag").json()["verdict"] == "owned"
        client.post("/v1/match", json={"titles": ["Halo", "Dark Souls"]}, headers=R)
        client.get("/v1/games", headers=R)
        assert not worker_threads()
    assert tr.calls == []


# --- /v1/games ----------------------------------------------------------------------------------------------

def library_of_five(path):
    load(path, xbox_ta=[ta("1", "Alpha"), ta("2", "Bravo", ownership="Xbox Game Pass Ultimate"),
                        ta("3", "Charlie", media="Disc", platform="xbox-360"),
                        ta("4", "Delta Force", ownership="No longer have", media="Disc")],
         steam_wishlist=[wl("5", "Echo")])
    ids = {}
    for n, (src, key, name) in enumerate([("xbox-ta", "1", "Alpha"), ("xbox-ta", "2", "Bravo"),
                                          ("xbox-ta", "3", "Charlie"), ("xbox-ta", "4", "Delta Force"),
                                          ("steam-wishlist", "5", "Echo")]):
        ids[name] = game(path, 200 + n, name)
        resolve(path, src, key, ids[name])
    return ids


def test_filtered_page_reads_do_not_grow_per_game(path):
    from gamelib.lookup import list_games

    def read_page(count):
        load(path, xbox_ta=[ta(str(i), f"Game {i}") for i in range(count)])
        with closing_db(path) as conn:
            reads = []
            conn.set_trace_callback(reads.append)
            total, page = list_games(conn, ["xbox-ta"], statuses=["owned"], limit=1)
        assert total == count and len(page) == 1
        return len(reads)

    small = read_page(1)
    assert read_page(30) == small


def test_filtered_list_counts_bundle_copies_and_wishes_for_game_children(client, path):
    load(path, xbox_microsoft=[ms("B", "Two Games")], steam_wishlist=[wl("101", "Two Games")])
    bundle = game(path, 550, "Two Games", game_type=3)
    with closing_db(path) as conn:
        add_bundle_contents(conn, bundle, [{"id": 551, "name": "A Game", "game_type": 0},
                                           {"id": 552, "name": "A Soundtrack", "game_type": 13}], NOW)
    resolve(path, "xbox-microsoft", "B", bundle)
    resolve(path, "steam-wishlist", "101", bundle)
    result = client.get("/v1/games", params={"list": "wishlist", "platform": "xbox-one",
                        "format": "digital", "status": "owned"}, headers=R).json()
    assert [(g["name"], g["verdict"], g["in_library"], g["in_wishlist"]) for g in result["games"]] == [
        ("A Game", "owned", True, True), ("Two Games", "owned", True, True)]
    assert all(g["platforms"] == ["xbox-one"] and not g["observed_platforms"] for g in result["games"])
    assert all(g["wishlist_sources"] == ["steam-wishlist"] for g in result["games"])
    child = result["games"][0]
    detail = client.get(f"/v1/games/{child['id']}", headers=R).json()
    assert [(c["source_title"], c["via_bundle"]) for c in detail["owned"]] == [("Two Games", bundle)]


def test_wishlist_stores_and_copy_titles_follow_the_entries(client, path):
    from gamelib.lookup import list_games

    load(path, xbox_ta=[ta("1", "Shared", ownership="EA Play")],
         xbox_microsoft=[ms("2", "Shared: Deluxe Edition")],
         steam_wishlist=[wl("3", "Shared"), wl("4", "Shared: Gold Edition")],
         xbox_wishlist=[wl("P5", "Shared")])
    shared = game(path, 554, "Shared")
    for source, key in (("xbox-ta", "1"), ("xbox-microsoft", "2"), ("steam-wishlist", "3"),
                        ("steam-wishlist", "4"), ("xbox-wishlist", "P5")):
        resolve(path, source, key, shared)
    for params in ({}, {"list": "wishlist"}, {"list": "library"}):
        row, = client.get("/v1/games", params=params, headers=R).json()["games"]
        assert row["verdict"] == "owned"
        assert row["wishlist_sources"] == ["steam-wishlist", "xbox-wishlist"]
    with closing_db(path) as conn:
        for lists in ((), ("wishlist",)):
            _, (row,) = list_games(conn, ["xbox-wishlist"], lists=lists)
            assert row["wishlist_sources"] == ["xbox-wishlist"]
        conn.execute("INSERT INTO entry_override (source_id, source_key, title, updated_at) "
                     "VALUES ('xbox-ta', '1', 'Shared: EA Play Edition', ?)", (fmt_ts(NOW),))
    owned = client.get(f"/v1/games/{shared}", headers=R).json()["owned"]
    assert [(c["source_title"], c["status"]) for c in owned] == [
        ("Shared: Deluxe Edition", "owned"), ("Shared: EA Play Edition", "subscription")]


def test_wishlist_store_and_recorded_ownership_before_pagination(client, path):
    load(path, steam_wishlist=[wl("1", "Alpha"), wl("2", "Bravo")],
         xbox_wishlist=[wl("3", "Bravo"), wl("4", "Charlie")],
         xbox_microsoft=[ms("5", "Bravo")], xbox_ta=[ta("6", "Charlie", ownership="EA Play")])
    for i, (name, entries) in enumerate([
        ("Alpha", [("steam-wishlist", "1")]),
        ("Bravo", [("steam-wishlist", "2"), ("xbox-wishlist", "3"), ("xbox-microsoft", "5")]),
        ("Charlie", [("xbox-wishlist", "4"), ("xbox-ta", "6")]),
    ]):
        gid = game(path, 560 + i, name)
        for source, key in entries:
            resolve(path, source, key, gid)

    def page(**filters):
        resp = client.get("/v1/games", params={"list": "wishlist", "limit": 1, **filters}, headers=R)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        return body["total"], [r["name"] for r in body["games"]]

    assert page(wishlist_store="steam", offset=1) == (2, ["Bravo"])
    assert page(wishlist_store="xbox", owned="false") == (1, ["Charlie"])
    assert page(wishlist_store="steam", owned="false") == (1, ["Alpha"])
    assert page(wishlist_store="steam", owned="true") == (1, ["Bravo"])
    assert page(wishlist_store="xbox", owned="true", q="brav") == (1, ["Bravo"])
    assert page(owned="false", offset=1) == (2, ["Charlie"])
    assert page(wishlist_store="steam", owned="true", offset=1) == (1, [])
    for invalid in ({"wishlist_store": ""}, {"wishlist_store": "ps5"}, {"owned": "maybe"}, {"owned": ""}):
        assert client.get("/v1/games", params=invalid, headers=R).status_code == 400


def test_list_platforms_follow_the_verdict_and_preserve_evidence(client, path):
    load(path, xbox_ta=[ta("1", "Mixed", media="Disc & Digital", platform="xbox-one,xbox-360"),
                        ta("2", "Mixed", ownership="EA Play", platform="xbox-series")],
         xbox_microsoft=[ms("3", "Mixed")], steam_wishlist=[wl("4", "Wishlist only")])
    mixed = game(path, 553, "Mixed")
    for source, key in (("xbox-ta", "1"), ("xbox-ta", "2"), ("xbox-microsoft", "3")):
        resolve(path, source, key, mixed)

    # A copy filter can match a weaker subscription. The row still describes the strongest verdict.
    for params in ({}, {"list": "library"}, {"platform": "xbox-series"}):
        row = client.get("/v1/games", params={**params, "q": "Mixed"}, headers=R).json()["games"][0]
        assert (row["verdict"], row["platforms"], row["observed_platforms"]) == (
            "owned", ["xbox-one"], ["xbox-360"])
    for params in ({}, {"list": "wishlist"}):
        row = client.get("/v1/games", params={**params, "q": "Wishlist only"}, headers=R).json()["games"][0]
        assert row["platforms"] == row["observed_platforms"] == []


def test_list_platforms_use_corrections_only_when_manual_is_enabled(path):
    from gamelib.lookup import list_games
    from gamelib.manual import create

    load(path, xbox_microsoft=[ms("3", "Corrected")])
    with closing_db(path) as conn:
        sources = ["xbox-microsoft", "manual"]
        copy_id = conn.execute("SELECT copy_id FROM copy WHERE source_id='xbox-microsoft'").fetchone()[0]
        create(conn, {"copy_id": copy_id, "platforms": ["ps5"]}, sources, NOW)
        for lists in ([], ["library"]):
            _, (corrected,) = list_games(conn, sources, lists=lists)
            assert (corrected["platforms"], corrected["observed_platforms"]) == ([], ["ps5"])
            _, (original,) = list_games(conn, ["xbox-microsoft"], lists=lists)
            assert (original["platforms"], original["observed_platforms"]) == (["xbox-one"], [])


def test_games_paging_and_filters(client, path):
    ids = library_of_five(path)
    game(path, 300, "Foxtrot")  # an IGDB game no entry points at
    with closing_db(path) as c:  # a stub
        c.execute("INSERT INTO game (igdb_id, name, updated_at) VALUES (301, '', '1970-01-01T00:00:00.000000Z')")
    get = lambda **p: client.get("/v1/games", params=p, headers=R)
    page = get(limit=2, offset=1).json()
    assert page["total"] == 5 and (page["limit"], page["offset"]) == (2, 1)
    assert [g["name"] for g in page["games"]] == ["Bravo", "Charlie"]
    assert page["games"][0] == {"id": ids["Bravo"], "igdb_id": 201, "name": "Bravo", "verdict": "subscription",
                                "in_library": False, "in_wishlist": False, "platforms": [],
                                "observed_platforms": ["xbox-one"], "wishlist_sources": [],
                                "snapshot_only": True, "snapshot_as_of": page["games"][0]["snapshot_as_of"],
                                "match_state": "resolved"}
    assert page["games"][0]["snapshot_as_of"].startswith("2026-12-03T09:59:00")
    assert [g["name"] for g in get().json()["games"]] == ["Alpha", "Bravo", "Charlie", "Delta Force", "Echo"]
    assert [g["name"] for g in get(q="delta").json()["games"]] == ["Delta Force"]
    assert [g["name"] for g in get(list="wishlist").json()["games"]] == ["Echo"]
    assert [g["name"] for g in get(list="library", status="owned").json()["games"]] == ["Alpha", "Charlie"]
    assert [g["name"] for g in get(status="subscription,no_longer_have").json()["games"]] == ["Bravo", "Delta Force"]
    assert get(limit=2, offset=4, status="owned").json()["games"] == []
    names = lambda **p: [g["name"] for g in get(**p).json()["games"]]
    assert names(platform="xbox-one") == ["Alpha", "Bravo", "Delta Force"]
    assert names(platform="xbox-360,switch") == ["Charlie"]
    assert names(format="disc") == ["Charlie", "Delta Force"]
    assert names(format="disc", status="owned") == ["Charlie"]  # one copy must meet every copy filter
    assert names(format="disc", platform="xbox-one", status="owned") == []
    assert get(format="disc").json()["total"] == 2
    for bad in ({"limit": 0}, {"limit": 501}, {"offset": -1}, {"list": "nope"}, {"status": "Owned"}, {"foo": 1},
                {"limit": "x"}, {"format": "dics"}, {"format": "Disc"}, {"platform": ""}, {"format": ""}):
        assert get(**bad).status_code == 400, bad


def test_one_game_with_aliases_and_relations(client, path):
    load(path, xbox_ta=[ta("9", "Assassin's Creed Rogue Remastered")])
    orig = game(path, 76, "Assassin's Creed Rogue", alternative_names=[{"name": "AC Rogue"}])
    rr = game(path, 77, "Assassin's Creed Rogue Remastered", game_type=9, remasters=None)
    with closing_db(path) as c:
        c.execute("INSERT INTO relation (game_id, kind, other_id) VALUES (?, 'remaster_of', ?)", (rr, orig))
        c.execute("INSERT INTO game (igdb_id, name, updated_at) VALUES (999, '', '1970-01-01T00:00:00.000000Z')")
        stub = c.execute("SELECT id FROM game WHERE igdb_id = 999").fetchone()[0]
        c.execute("INSERT INTO relation (game_id, kind, other_id) VALUES (?, 'port_of', ?)", (rr, stub))
    resolve(path, "xbox-ta", "9", rr)
    body = client.get(f"/v1/games/{orig}", headers=R).json()
    assert (body["verdict"], body["game"]["name"]) == ("none", "Assassin's Creed Rogue")
    assert body["game"] == {"id": orig, "igdb_id": 76, "name": "Assassin's Creed Rogue", "game_type": "main_game",
                            "release_year": None, "match_state": "resolved"}
    assert {"alias": "ac rogue", "kind": "alternative"} in body["aliases"]
    assert [(x["id"], x["relation"], x["in_library"]) for x in body["related"]] == [(rr, "remaster_of", True)]
    assert body["relations"] == [{"kind": "remaster_of", "direction": "in", "game": {
        "id": rr, "igdb_id": 77, "name": "Assassin's Creed Rogue Remastered"}}]
    remaster = client.get(f"/v1/games/{rr}", headers=R).json()
    assert remaster["verdict"] == "owned" and remaster["in_library_or_wishlist"] is True
    assert [x["kind"] for x in remaster["relations"]] == ["remaster_of"]  # the stub is not shown
    assert client.get(f"/v1/games/{stub}", headers=R).status_code == 404
    assert client.get("/v1/games/987654", headers=R).status_code == 404
    assert client.get(f"/v1/games/{provisional(path, 'xbox-ta', '9')}", headers=R).status_code == 404  # orphaned


# --- /v1/review ---------------------------------------------------------------------------------------------

def review_library(path):
    load(path, xbox_ta=[ta("r1", "Halo"), ta("r2", "Mystery Game"), ta("r3", "Ignored Thing"), ta("ok", "Fine")])
    cands = [{"game_id": 1, "name": "Halo", "confidence": 0.95, "rule": "exact-alias"}]
    resolve(path, "xbox-ta", "r1", None, state="needs_review", candidates=cands)
    resolve(path, "xbox-ta", "r2", None, state="local")
    resolve(path, "xbox-ta", "r3", None, state="needs_review")
    with closing_db(path) as c:
        c.execute("INSERT INTO entry_override (source_id, source_key, ignored, updated_at) "
                  "VALUES ('xbox-ta', 'r3', 1, '2026-12-03T09:00:00.000000Z')")
    load(path, steam_wishlist=[wl("7", "Wanted Game")])
    resolve(path, "steam-wishlist", "7", None, state="needs_review")


def test_review_list(client, path):
    review_library(path)
    body = client.get("/v1/review", headers=R).json()
    assert body["total"] == 3
    assert [(e["source"], e["key"], e["title"], e["state"]) for e in body["entries"]] == [
        ("steam-wishlist", "7", "Wanted Game", "needs_review"), ("xbox-ta", "r1", "Halo", "needs_review"),
        ("xbox-ta", "r2", "Mystery Game", "local")]
    assert body["entries"][1]["candidates"] == [{"game_id": 1, "name": "Halo", "confidence": 0.95,
                                                 "rule": "exact-alias", "igdb_id": None, "game_type": "unknown",
                                                 "release_year": None}]  # game 1: r1's own provisional game
    only = client.get("/v1/review", params={"source": "xbox-ta", "limit": 1, "offset": 1}, headers=R).json()
    assert only["total"] == 2 and [e["key"] for e in only["entries"]] == ["r2"]
    assert client.get("/v1/review", params={"source": "nope"}, headers=R).status_code == 400
    assert client.get("/v1/review", params={"limit": 0}, headers=R).status_code == 400
    assert metric(client.get("/metrics").text, "game_library_review_pending") == 3


FF8_1999, FF8_PC_2000 = 918691200, 948758400  # IGDB first_release_date of each


def test_review_candidates_tell_same_named_games_apart(client, path):
    """I6: two IGDB games named "Final Fantasy VIII" (the original and a port) are told apart by IGDB id, type
    and year; a candidate that is now a stub is not offered (it cannot be picked)."""
    load(path, xbox_ta=[ta("ff8", "Final Fantasy VIII")])
    orig = game(path, 11, "Final Fantasy VIII", first_release_date=FF8_1999)
    port = game(path, 12, "Final Fantasy VIII", game_type=11, first_release_date=FF8_PC_2000, version_parent=13)
    with closing_db(path) as c:
        stub = c.execute("SELECT id FROM game WHERE igdb_id = 13").fetchone()[0]
    cands = [{"game_id": g, "name": "Final Fantasy VIII", "confidence": 0.95, "rule": "exact-alias"}
             for g in (orig, port, stub)]
    resolve(path, "xbox-ta", "ff8", None, state="needs_review", candidates=cands)
    entry, = client.get("/v1/review", headers=R).json()["entries"]
    assert entry["candidates"] == [
        {**cands[0], "igdb_id": 11, "game_type": "main_game", "release_year": 1999},
        {**cands[1], "igdb_id": 12, "game_type": "port", "release_year": 2000}]
    assert post_review(client, "xbox-ta", "ff8", {"game_id": port}).status_code == 200
    assert client.get(f"/v1/games/{port}", headers=R).json()["game"] == {
        "id": port, "igdb_id": 12, "name": "Final Fantasy VIII", "game_type": "port", "release_year": 2000,
        "match_state": "resolved"}


def post_review(client, source, key, body, headers=A):
    return client.post(f"/v1/review/{source}/{key}", json=body, headers=headers)


def test_review_pick_a_game_is_pinned_and_survives_a_reimport(client, path):
    review_library(path)
    h = game(path, 900, "Halo")
    r = post_review(client, "xbox-ta", "r1", {"game_id": h})
    assert r.status_code == 200
    assert r.json() == {"source": "xbox-ta", "key": "r1", "state": "resolved", "pinned": True,
                        "game": {"id": h, "igdb_id": 900, "name": "Halo"}}
    row = resolution(path, "xbox-ta", "r1")
    assert (row["state"], row["game_id"], row["pinned"], row["method"]) == ("resolved", h, 1, "review")
    assert "r1" not in [e["key"] for e in client.get("/v1/review", headers=R).json()["entries"]]
    assert match(client, "Halo").json()["verdict"] == "owned"
    # the same entry arrives again, retitled, with another entry beside it
    load(path, xbox_ta=[ta("r1", "Halo: Combat Evolved"), ta("r2", "Mystery Game"), ta("r3", "Ignored Thing"),
                        ta("ok", "Fine"), ta("new", "New Game")])
    row = resolution(path, "xbox-ta", "r1")
    assert (row["state"], row["game_id"], row["pinned"]) == ("resolved", h, 1)


def test_review_import_by_igdb_id(path, app, caplog):
    caplog.set_level(logging.DEBUG)
    review_library(path)
    tr = FakeTransport(records=[{"id": 4242, "name": "Mystery Game", "game_type": 0}])
    with app(creds=True, resolver=False, transport=tr) as client:
        r = post_review(client, "xbox-ta", "r2", {"igdb_id": 4242})
        assert r.status_code == 200 and r.json()["state"] == "resolved" and r.json()["game"]["igdb_id"] == 4242
        row = resolution(path, "xbox-ta", "r2")
        assert (row["state"], row["pinned"]) == ("resolved", 1)
        assert match(client, "Mystery Game").json()["game"]["igdb_id"] == 4242
        before = resolution(path, "xbox-ta", "r1")
        refused = post_review(client, "xbox-ta", "r1", {"igdb_id": 777})  # IGDB has no record
        assert refused.status_code == 502 and SECRET not in refused.text
        assert resolution(path, "xbox-ta", "r1") == before
        tr.down = True
        failed = post_review(client, "xbox-ta", "r1", {"igdb_id": 4243})
        assert failed.status_code == 502 and SECRET not in failed.text and CLIENT_ID not in failed.text
        assert resolution(path, "xbox-ta", "r1") == before
        m = client.get("/metrics").text
        assert metric(m, "game_library_igdb_requests_total", outcome="ok") == 2
        assert metric(m, "game_library_igdb_requests_total", outcome="error") == 1
    assert SECRET not in caplog.text
    with app() as client:  # no credentials: nothing to import with
        assert post_review(client, "xbox-ta", "r1", {"igdb_id": 4242}).status_code == 503


def test_review_import_of_a_bundle_fetches_its_contents(path, app):
    review_library(path)
    tr = FakeTransport(records=[{"id": 500, "name": "The Yakuza Remastered Collection", "game_type": 3}],
                       bundles={500: [{"id": 4, "name": "Yakuza 4 Remastered", "game_type": 9}]})
    with app(creds=True, resolver=False, transport=tr) as client:
        assert post_review(client, "xbox-ta", "r2", {"igdb_id": 500}).status_code == 200
        assert match(client, "Yakuza 4 Remastered").json()["verdict"] == "owned"


def test_review_keep_local_and_ignore(client, path):
    review_library(path)
    own = provisional(path, "xbox-ta", "r2")
    r = post_review(client, "xbox-ta", "r2", {"keep_local": True})
    assert r.json() == {"source": "xbox-ta", "key": "r2", "state": "local", "pinned": True,
                        "game": {"id": own, "igdb_id": None, "name": "Mystery Game"}}
    assert resolution(path, "xbox-ta", "r2")["pinned"] == 1
    r = post_review(client, "steam-wishlist", "7", {"ignore": True})
    assert r.json() == {"source": "steam-wishlist", "key": "7", "state": "ignored", "pinned": False, "game": None}
    assert [e["key"] for e in client.get("/v1/review", headers=R).json()["entries"]] == ["r1"]
    rows = client.get("/v1/titles", params={"list": "wishlist"}, headers=R).json()["rows"]
    assert rows == []  # the ignore override: /v1/titles honours it
    assert match(client, "Wanted Game").json()["verdict"] == "none"
    assert resolution(path, "steam-wishlist", "7")["state"] == "needs_review"  # the override only
    load(path, steam_wishlist=[wl("7", "Wanted Game"), wl("8", "Other")])
    assert client.get("/v1/review", headers=R).json()["total"] == 1  # still ignored after a re-import
    assert resolution(path, "xbox-ta", "r2")["pinned"] == 1
    assert client.put("/v1/entries/steam-wishlist/7/ignore", json={"ignored": False}, headers=A).status_code == 200
    row = resolution(path, "steam-wishlist", "7")
    assert (row["state"], row["pinned"], row["game_id"]) == ("needs_review", 0, provisional(path, "steam-wishlist", "7"))
    assert "7" in [e["key"] for e in client.get("/v1/review", headers=R).json()["entries"]]
    assert match(client, "Wanted Game").json()["verdict"] == "wishlisted"


def test_decisions_on_an_ignored_entry_are_refused(path, app):
    review_library(path)  # r3 carries an ignore override
    h = game(path, 900, "Halo")
    before = resolution(path, "xbox-ta", "r3")
    tr = FakeTransport(records=[{"id": 4242, "name": "Ignored Thing", "game_type": 0}])
    with app(creds=True, resolver=False, transport=tr) as client:
        for body in ({"game_id": h}, {"keep_local": True}, {"igdb_id": 4242}):
            r = post_review(client, "xbox-ta", "r3", body)
            assert (r.status_code, r.json()["error"]) == (409, "entry_ignored"), body
    assert resolution(path, "xbox-ta", "r3") == before
    assert tr.calls == []  # refused before asking IGDB


def test_a_pinned_local_entry_follows_its_new_title(client, path):
    review_library(path)
    own = provisional(path, "xbox-ta", "r2")
    assert post_review(client, "xbox-ta", "r2", {"keep_local": True}).status_code == 200
    load(path, xbox_ta=[ta("r1", "Halo"), ta("r2", "Brand New Name"), ta("r3", "Ignored Thing"), ta("ok", "Fine")])
    body = match(client, "Brand New Name").json()
    assert (body["verdict"], body["game"]["id"], body["game"]["name"]) == ("owned", own, "Brand New Name")
    assert match(client, "Mystery Game").json()["verdict"] == "none"
    row = resolution(path, "xbox-ta", "r2")
    assert (row["state"], row["pinned"], row["game_id"]) == ("local", 1, own)


def test_review_refusals(client, path):
    review_library(path)
    with closing_db(path) as c:
        c.execute("INSERT INTO game (igdb_id, name, updated_at) VALUES (999, '', '1970-01-01T00:00:00.000000Z')")
        stub = c.execute("SELECT id FROM game WHERE igdb_id = 999").fetchone()[0]
    h = game(path, 900, "Halo")
    resolve(path, "xbox-ta", "ok", h)
    orphan = provisional(path, "xbox-ta", "ok")
    assert post_review(client, "xbox-ta", "nope", {"keep_local": True}).status_code == 404
    assert post_review(client, "nope", "r1", {"keep_local": True}).status_code == 404
    for target in (987654, stub, orphan):
        assert post_review(client, "xbox-ta", "r1", {"game_id": target}).status_code == 404, target
    for bad in ({}, {"game_id": h, "ignore": True}, {"game_id": True}, {"game_id": "1"}, {"keep_local": False},
                {"ignore": 1}, {"igdb_id": 0}, {"other": 1}, []):
        assert post_review(client, "xbox-ta", "r1", bad).status_code == 422, bad
    assert resolution(path, "xbox-ta", "r1")["pinned"] == 0


def test_a_pin_to_another_entrys_local_game_is_refused(client, path):
    """Minor (final review): another entry's provisional game is that entry's own title, not a game this entry
    can be; pinning to it is 409. The entry's own provisional game is the keep_local decision."""
    review_library(path)
    theirs, own = provisional(path, "xbox-ta", "r2"), provisional(path, "xbox-ta", "r1")
    r = post_review(client, "xbox-ta", "r1", {"game_id": theirs})
    assert (r.status_code, r.json()["error"]) == (409, "not_this_entrys_local_game")
    assert resolution(path, "xbox-ta", "r1")["pinned"] == 0
    r = post_review(client, "xbox-ta", "r1", {"game_id": own})
    assert r.json() == {"source": "xbox-ta", "key": "r1", "state": "local", "pinned": True,
                        "game": {"id": own, "igdb_id": None, "name": "Halo"}}
    load(path, xbox_ta=[ta("r1", "Halo Reach"), ta("r2", "Mystery Game"), ta("r3", "Ignored Thing"), ta("ok", "Fine")])
    assert match(client, "Halo Reach").json()["game"]["id"] == own  # a pinned local entry follows its title


def test_two_local_entries_fold_onto_one_pinned_local_game(client, path):
    """Follow-up: TA and Microsoft both hold a game IGDB lacks. Once A is pinned keep_local, B may be pinned to A's
    provisional game, so the title answers one game with both copies. Before A is pinned that is still 409."""
    load(path, xbox_ta=[ta("a", "Homebrew Quest")], xbox_microsoft=[ms("9HBQ", "Homebrew Quest")])
    resolve(path, "xbox-ta", "a", None, state="local")
    resolve(path, "xbox-microsoft", "9HBQ", None, state="local")
    theirs = provisional(path, "xbox-ta", "a")
    r = post_review(client, "xbox-microsoft", "9HBQ", {"game_id": theirs})
    assert (r.status_code, r.json()["error"]) == (409, "not_this_entrys_local_game")  # A not pinned yet
    assert match(client, "Homebrew Quest").json()["verdict"] == "uncertain"  # two provisional games of one title
    assert post_review(client, "xbox-ta", "a", {"keep_local": True}).status_code == 200
    r = post_review(client, "xbox-microsoft", "9HBQ", {"game_id": theirs})
    assert r.status_code == 200
    assert r.json() == {"source": "xbox-microsoft", "key": "9HBQ", "state": "resolved", "pinned": True,
                        "game": {"id": theirs, "igdb_id": None, "name": "Homebrew Quest"}}
    body = match(client, "Homebrew Quest").json()
    assert (body["verdict"], body["in_library"], body["game"]["id"]) == ("owned", True, theirs)
    assert sorted(c["source"] for c in body["owned"]) == ["xbox-microsoft", "xbox-ta"]


def test_scopes_for_the_new_endpoints(client, path):
    review_library(path)
    for url in ("/v1/match?title=Halo", "/v1/games", "/v1/games/1", "/v1/review"):
        assert client.get(url).status_code == 401, url
        assert client.get(url, headers={"Authorization": "Bearer nope"}).status_code == 401, url
        assert client.get(url, headers=F).status_code == 403, url
        assert client.get(url, headers=A).status_code in (200, 404), url
    assert client.post("/v1/match", json={"titles": ["x"]}, headers=F).status_code == 403
    assert client.post("/v1/match", json={"titles": ["x"]}).status_code == 401
    assert post_review(client, "xbox-ta", "r2", {"keep_local": True}, headers=R).status_code == 403
    assert post_review(client, "xbox-ta", "r2", {"keep_local": True}, headers=F).status_code == 403
    assert post_review(client, "xbox-ta", "r2", {"keep_local": True}, headers={}).status_code == 401
    assert resolution(path, "xbox-ta", "r2")["pinned"] == 0


# --- settings and the worker ----------------------------------------------------------------------------------

def test_igdb_settings_from_the_environment():
    base = {"GAMELIB_READ_TOKENS": "read-token-value", "GAMELIB_ADMIN_TOKENS": "admin-token-value"}
    s = Settings.from_env(base)
    assert (s.igdb_client_id, s.igdb_client_secret, s.resolver) == (None, None, False)
    s = Settings.from_env({**base, "GAMELIB_IGDB_CLIENT_ID": CLIENT_ID, "GAMELIB_IGDB_CLIENT_SECRET": SECRET})
    assert (s.igdb_client_id, s.igdb_client_secret, s.resolver) == (CLIENT_ID, SECRET, True)
    assert SECRET not in repr(s) and CLIENT_ID not in repr(s) and "token-value" not in repr(s)
    for raw, want in (("0", False), ("off", False), ("NO", False), ("False", False), ("1", True), ("Yes", True),
                      ("on", True), ("TRUE", True)):
        s = Settings.from_env({**base, "GAMELIB_IGDB_CLIENT_ID": CLIENT_ID, "GAMELIB_IGDB_CLIENT_SECRET": SECRET,
                               "GAMELIB_RESOLVER": raw})
        assert s.resolver is want, raw


@pytest.mark.parametrize("env, missing", [
    ({"GAMELIB_IGDB_CLIENT_ID": CLIENT_ID}, "GAMELIB_IGDB_CLIENT_SECRET"),
    ({"GAMELIB_IGDB_CLIENT_SECRET": SECRET}, "GAMELIB_IGDB_CLIENT_ID"),
    ({"GAMELIB_IGDB_CLIENT_SECRET": SECRET, "GAMELIB_IGDB_CLIENT_ID": "  "}, "GAMELIB_IGDB_CLIENT_ID"),
])
def test_half_set_credentials_are_a_startup_error(env, missing):
    with pytest.raises(ValueError) as e:
        Settings.from_env(env)
    assert missing in str(e.value)
    assert SECRET not in str(e.value) and CLIENT_ID not in str(e.value)


@pytest.mark.parametrize("env", [
    {"GAMELIB_RESOLVER": "1"},
    {"GAMELIB_IGDB_CLIENT_ID": CLIENT_ID, "GAMELIB_IGDB_CLIENT_SECRET": SECRET, "GAMELIB_RESOLVER": "maybe"},
])
def test_resolver_setting_errors(env):
    with pytest.raises(ValueError) as e:
        Settings.from_env(env)
    assert SECRET not in str(e.value) and CLIENT_ID not in str(e.value)


def test_settings_built_directly_are_checked_too(tmp_path):
    with pytest.raises(ValueError):
        settings(str(tmp_path / "x.sqlite"), resolver=True)
    with pytest.raises(ValueError):
        Settings(str(tmp_path / "x.sqlite"), frozenset(), frozenset(), {}, ("xbox-ta",), 1, 1,
                 igdb_client_id=CLIENT_ID)


def test_worker_runs_only_with_credentials_and_stops_on_shutdown(path, app):
    assert not worker_threads()
    with app():
        assert not worker_threads()
    with app(creds=True, resolver=False):
        assert not worker_threads()
    with app(creds=True):
        assert len(worker_threads()) == 1
    assert not worker_threads()


# --- metrics and schema -------------------------------------------------------------------------------------

def metric(text, name, **labels):
    want = name + ("{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}" if labels else "")
    found = [line for line in text.splitlines() if line.startswith(want + " ")]
    assert found, want
    return float(found[0].split()[-1])


def test_resolver_metrics_are_present_from_start_up(client, path):
    m = client.get("/metrics").text
    for s in REGISTRY:
        for state in ("pending", "resolved", "needs_review", "local", "ignored"):
            assert metric(m, "game_library_resolution_entries", source=s, state=state) == 0
        assert metric(m, "game_library_resolution_overdue", source=s) == 0
    assert metric(m, "game_library_review_pending") == 0
    for outcome in ("ok", "cached", "error"):
        assert metric(m, "game_library_igdb_requests_total", outcome=outcome) == 0
    assert metric(m, "game_library_igdb_last_success_timestamp_seconds") == 0
    assert "# TYPE game_library_igdb_requests_total counter" in m
    review_library(path)
    m = client.get("/metrics").text
    assert metric(m, "game_library_resolution_entries", source="xbox-ta", state="needs_review") == 1
    assert metric(m, "game_library_resolution_entries", source="xbox-ta", state="ignored") == 1  # r3, overridden
    assert metric(m, "game_library_resolution_entries", source="xbox-ta", state="pending") == 1
    assert metric(m, "game_library_resolution_entries", source="xbox-ta", state="local") == 1


def test_resolution_by_game_index_on_fresh_and_upgraded_databases(tmp_path):
    fresh = connect(str(tmp_path / "fresh.sqlite"))
    migrate(fresh)
    old = connect(str(tmp_path / "v1.sqlite"))
    dbmod._run(old, dbmod._SCHEMA_V1)
    old.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
    migrate(old)
    for c in (fresh, old):
        assert [r["name"] for r in c.execute("PRAGMA index_info('resolution_by_game')")] == ["game_id"]
        c.close()


# --- A lone surrogate in caller text is a 4xx, never a 500 -----------------------------------------------------

@pytest.mark.parametrize("body", [
    b'{"titles": ["\\ud800"]}',
    b'{"titles": ["Candle Quest", "Quest \\udfff"]}',
])
def test_match_post_refuses_a_lone_surrogate_like_a_non_string_title(client, body):
    r = client.post("/v1/match", content=body, headers=R)
    non_string = client.post("/v1/match", json={"titles": [5]}, headers=R)
    assert (r.status_code, r.json()["error"]) == (non_string.status_code, non_string.json()["error"]) == (422, "invalid")


def test_match_post_lone_surrogate_in_an_alias_is_not_echoed_and_answers_200(client):
    # Recorded, not changed: aliases are never echoed, so this was never a 500.
    body = b'{"titles": ["Candle Quest"], "aliases": {"Candle Quest": ["\\ud800"]}}'
    r = client.post("/v1/match", content=body, headers=R)
    assert r.status_code == 200 and r.json()["results"][0]["query"] == "Candle Quest"


def test_match_post_still_accepts_an_emoji_title(client):
    r = client.post("/v1/match", json={"titles": ["Candle Quest \U0001F56F️"]}, headers=R)
    assert r.status_code == 200
    assert r.json()["results"][0]["query"] == "Candle Quest \U0001F56F️"


def test_match_get_with_surrogate_bytes_in_the_title_is_not_a_500(client):
    # A query string cannot carry a lone surrogate: its UTF-8-style bytes decode to U+FFFD.
    r = client.get("/v1/match?title=x%ED%A0%80", headers=R)
    assert r.status_code == 200 and r.json()["query"] == "x" + "\ufffd" * 3


def test_games_q_with_surrogate_bytes_is_not_a_500(client):
    r = client.get("/v1/games?q=x%ED%A0%80", headers=R)  # recorded, not changed: decodes to U+FFFD
    assert r.status_code == 200 and r.json()["total"] == 0
