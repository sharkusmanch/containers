"""The spec's regression fixture run end to end over recorded IGDB responses (Task 9).

`tests/fixtures/igdb/*.json` hold real IGDB answers recorded once through `Igdb` with `RecordingTransport`
(see the README there). Here `ReplayingTransport` answers the same requests from them, the resolver
(`resolve_pending`) resolves entries carrying the regression titles and store ids, and `/v1/match` is asked
the regression queries. No network: an unrecorded request is refused and fails the test.
"""
import json
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gamelib.api import create_app
from gamelib.config import Settings
from gamelib.db import connect, migrate
from gamelib.games import GAME_TYPES
from gamelib.igdb import API_URL, GAME_FIELDS, SEARCH_TYPES, TOKEN_URL, Igdb
from gamelib.ingest import apply_snapshot
from gamelib.resolve import effective_kind, resolve_pending
from gamelib.sources import REGISTRY, ensure_sources
from gamelib.timeutil import fmt_ts, parse_ts

FIXTURES = Path(__file__).parent / "fixtures" / "igdb"


class RecordingTransport:
    """Wraps a real transport and keeps, per IGDB API request, only `{endpoint, body, status, response}`:
    the Apicalypse text sent and the JSON body received. Request headers (`Client-ID`, `Authorization`),
    response headers and the Twitch token exchange are never kept."""

    def __init__(self, inner):
        self.inner = inner
        self.exchanges: list[dict] = []

    def __call__(self, method, url, body, headers):
        status, data, hdrs = self.inner(method, url, body, headers)
        if url.startswith(API_URL):
            self.exchanges.append({"endpoint": url[len(API_URL):], "body": body.decode("utf-8"),
                                   "status": status, "response": json.loads(data.decode("utf-8"))})
        return status, data, hdrs


class ReplayingTransport:
    """Answers IGDB requests from recorded exchanges by (endpoint, body), and the token request with a
    placeholder. An unrecorded request is kept in `misses` and raised: the resolver turns most exceptions
    into a deferred entry, so a test must also assert that `misses` is empty."""

    def __init__(self, exchanges):
        self.answers: dict[tuple[str, str], dict] = {}
        for x in exchanges:
            key = (x["endpoint"], x["body"])
            if key in self.answers and self.answers[key] != x:
                raise ValueError(f"two different recordings of {key}")
            self.answers[key] = x
        self.misses: list[tuple[str, str]] = []
        self.sent: list[tuple[str, str]] = []

    def __call__(self, method, url, body, headers):
        if url == TOKEN_URL:
            return 200, json.dumps({"access_token": "replay", "expires_in": 3600}).encode(), {}
        key = (url[len(API_URL):], body.decode("utf-8"))
        x = self.answers.get(key)
        if x is None:
            self.misses.append(key)
            raise AssertionError(f"unrecorded IGDB request: {key}")
        self.sent.append(key)
        return x["status"], json.dumps(x["response"]).encode("utf-8"), {}


def recorded() -> list[dict]:
    """Every recorded exchange in the fixtures directory."""
    out: list[dict] = []
    for path in sorted(FIXTURES.glob("*.json")):
        out += json.loads(path.read_text(encoding="utf-8"))
    return out


# --- the libraries -----------------------------------------------------------------------------------------
# Entries as the producers send them. Microsoft product ids and the Steam appid are real (IGDB maps them);
# TA rows carry titles only, as TA does. Recording ran exactly these libraries through `build`.

NOW = parse_ts("2026-12-04T10:00:00Z")
PAG = {"proof": "pagination", "chains": [{"name": "licences", "exhausted": True},
                                         {"name": "orders", "exhausted": True}], "inputs": 1, "accounted": 1}


def ta(key, title):
    return {"key": key, "title": title, "kind": "game",
            "fields": {"platform": "xbox-one", "ownership": "Owned", "media": "Digital", "released": None}}


def ms(key, title):
    return {"key": key, "title": title, "kind": "game",
            "fields": {"evidence": "paid", "acquisition": "bought", "platforms": ["Xbox"], "gens": ["ConsoleGen8"],
                       "acquired": "2020-05-26", "game_key": title.lower()}}


def wl(appid, title):
    return {"key": str(appid), "title": title, "kind": "game", "fields": {"appid": appid}}


LIBRARIES = {
    "a": {
        "xbox-microsoft": [ms("BRKMHZX1RCF2", "Assassin's Creed IV Black Flag"),
                           ms("C0W6P6N2Q4QF", "ŌKAMI HD"),
                           ms("9N5JX0CG1SVC", "The Yakuza Remastered Collection"),
                           ms("9N5KX36SQJ9Q", "Minecraft Dungeons Ultimate DLC Bundle"),
                           ms("9PMWVQCJV04Q", "Minecraft Dungeons: Jungle Awakens")],
        "steam-wishlist": [wl(242050, "Assassin's Creed IV Black Flag")],
        "xbox-ta": [ta("ta-acb", "Assassin’s Creed® IV: Black Flag"),
                    ta("ta-ds3", "Dark Souls III"),
                    ta("ta-ff8", "Final Fantasy VIII"),
                    ta("ta-pkr", "Pokémon Red"),
                    ta("ta-w3c", "The Witcher 3: Wild Hunt – Complete Edition"),
                    ta("ta-acrr", "Assassin's Creed Rogue Remastered"),
                    ta("ta-hk", "Hollow Knight")],
    },
    "b": {
        "xbox-ta": [ta("ta-ds2", "Dark Souls II"),
                    ta("ta-ff7", "Final Fantasy VII"),
                    ta("ta-w3", "The Witcher 3: Wild Hunt"),
                    ta("ta-acr", "Assassin's Creed Rogue"),
                    ta("ta-md", "Minecraft Dungeons"),
                    ta("ta-pkr", "Pokemon Red")],
    },
    # never resolved (IGDB is not asked): the "not resolved to an IGDB edition" side of the Witcher case, and
    # two entries of one title that nothing says are one game
    "c": {
        "xbox-ta": [ta("ta-w3c", "The Witcher 3: Wild Hunt – Complete Edition"),
                    ta("ta-ff7-one", "Final Fantasy VII"),
                    ta("ta-ff7-two", "Final Fantasy VII")],
    },
}


RESOLVED = ("a", "b")  # the libraries the resolver runs over (and `record.py` records); "c" is never resolved


def build(conn, library: str, igdb, resolve: bool = True) -> dict | None:
    """Ingest one library (one generation per source) and run one resolver pass over it."""
    for i, (source_id, entries) in enumerate(LIBRARIES[library].items()):
        at = fmt_ts(NOW - timedelta(minutes=10) + timedelta(seconds=i))
        completeness = PAG if source_id == "xbox-microsoft" else {"proof": REGISTRY[source_id].proof,
                                                                  "expected": len(entries)}
        apply_snapshot(conn, source_id, {"generation": at, "attempt_at": at, "completeness": completeness,
                                         "entries": entries}, NOW - timedelta(minutes=5))
    return resolve_pending(conn, igdb, NOW, budget=100) if resolve else None


# --- replaying the recordings --------------------------------------------------------------------------------

R = {"Authorization": "Bearer read-tok"}


@pytest.fixture(scope="module")
def exchanges():
    return recorded()


def replay_igdb(path: str, transport) -> Igdb:
    return Igdb(lambda: connect(path), "replay-id", "replay-secret", transport, lambda: NOW, lambda _s: None,
                monotonic=lambda: 0.0)


def _built(tmp_path_factory, exchanges, name, resolve=True):
    path = str(tmp_path_factory.mktemp(f"library-{name}") / "lib.sqlite")
    conn = connect(path)
    migrate(conn)
    ensure_sources(conn, REGISTRY)
    tr = ReplayingTransport(exchanges)
    counts = build(conn, name, replay_igdb(path, tr), resolve)
    conn.close()
    assert tr.misses == []
    return path, counts, tr


@pytest.fixture(scope="module")
def lib_a(tmp_path_factory, exchanges):
    return _built(tmp_path_factory, exchanges, "a")


@pytest.fixture(scope="module")
def lib_b(tmp_path_factory, exchanges):
    return _built(tmp_path_factory, exchanges, "b")


@pytest.fixture(scope="module")
def lib_c(tmp_path_factory, exchanges):
    return _built(tmp_path_factory, exchanges, "c", resolve=False)


@contextmanager
def api(path):
    settings = Settings(db_path=path, read_tokens=frozenset({"read-tok"}), admin_tokens=frozenset({"admin-tok"}),
                        ingest_tokens={}, sources=tuple(REGISTRY), max_body_bytes=100_000, port=8080)
    with TestClient(create_app(settings, clock=lambda: NOW)) as client:
        yield lambda title, **params: client.get("/v1/match", params={"title": title, **params}, headers=R).json()


@pytest.fixture(scope="module")
def match_a(lib_a):
    with api(lib_a[0]) as m:
        yield m


@pytest.fixture(scope="module")
def match_b(lib_b):
    with api(lib_b[0]) as m:
        yield m


@pytest.fixture(scope="module")
def match_c(lib_c):
    with api(lib_c[0]) as m:
        yield m


def resolution(path, source_id, key):
    conn = connect(path)
    try:
        row = conn.execute("SELECT r.state, r.method, r.rule, r.confidence, r.candidates, g.igdb_id, g.game_type "
                           "FROM resolution r LEFT JOIN game g ON g.id = r.game_id "
                           "WHERE r.source_id = ? AND r.source_key = ?", (source_id, key)).fetchone()
        return dict(row)
    finally:
        conn.close()


def local_id(path, igdb_id):
    conn = connect(path)
    try:
        return conn.execute("SELECT id FROM game WHERE igdb_id = ?", (igdb_id,)).fetchone()[0]
    finally:
        conn.close()


def provisional_of(path, source_key):
    conn = connect(path)
    try:
        return conn.execute("SELECT id FROM game WHERE provisional_source = 'xbox-ta' AND provisional_key = ?",
                            (source_key,)).fetchone()[0]
    finally:
        conn.close()


def igdb_of(path, game_id):
    conn = connect(path)
    try:
        return conn.execute("SELECT igdb_id FROM game WHERE id = ?", (game_id,)).fetchone()[0]
    finally:
        conn.close()


# The requests the client tests make besides the libraries'. `record.py` sends exactly these and the libraries.
GAME_TYPES_BODY = "fields id,type; sort id asc; limit 500;"
STORE_IDS = (((11, 54), "BRKMHZX1RCF2"), ((11, 54), "C0W6P6N2Q4QF"), ((11, 54), "9N5JX0CG1SVC"), ((1,), "242050"))
TA_SPELLING = "Assassin’s Creed® IV: Black Flag"
# what `search` sent for TA's spelling before the client folded it (kept as evidence: IGDB found nothing)
RAW_TA_SEARCH = (f'search "{TA_SPELLING}"; fields {GAME_FIELDS}; '
                 f'where game_type = ({",".join(str(t) for t in SEARCH_TYPES)}); limit 10;')


def direct_requests(igdb) -> dict:
    return {
        "game_types": igdb.query("game_types", GAME_TYPES_BODY),
        "store_ids": {uid: igdb.by_external(sources, [uid]).get(uid) for sources, uid in STORE_IDS},
        "records": {i: igdb.games([i]) for i in (1970, 20744, 121828)},
        "yakuza": igdb.bundle_contents(121828),
        "pokemon_accent": igdb.search("Pokémon Red"),
        "pokemon_plain": igdb.search("Pokemon Red"),
        "double_quotes": igdb.search('The "Dark Souls" Trilogy'),
        "ta_raw": igdb.query("games", RAW_TA_SEARCH),
        "ta_folded": igdb.search(TA_SPELLING),
    }


@pytest.fixture(scope="module")
def direct(tmp_path_factory, exchanges):
    """(the transport, `direct_requests`' answers) replayed over a fresh cache."""
    path = str(tmp_path_factory.mktemp("direct") / "igdb.sqlite")
    conn = connect(path)
    migrate(conn)
    conn.close()
    tr = ReplayingTransport(exchanges)
    got = direct_requests(replay_igdb(path, tr))
    assert tr.misses == []
    return tr, got


# --- what the recordings confirm about the client's assumptions ----------------------------------------------

def test_the_recordings_hold_bodies_only(exchanges):
    assert exchanges
    for x in exchanges:
        assert set(x) == {"endpoint", "body", "status", "response"}
        assert x["status"] == 200 and isinstance(x["response"], list)
    text = "\n".join(p.read_text(encoding="utf-8") for p in FIXTURES.glob("*.json")).lower()
    assert "access_token" not in text and "bearer" not in text and "client-id" not in text


def test_game_type_ids_agree_with_igdb(direct):
    igdb = {t["id"]: t["type"] for t in direct[1]["game_types"]}
    named = {"Main Game": "main_game", "DLC": "dlc", "Expansion": "expansion", "Bundle": "bundle",
             "Standalone Expansion": "standalone_expansion", "Mod": "mod", "Episode": "episode", "Season": "season",
             "Remake": "remake", "Remaster": "remaster", "Expanded Game": "expanded_game", "Port": "port",
             "Fork": "fork", "Pack / Addon": "pack", "Update": "update"}
    assert {i: named[t] for i, t in igdb.items()} == GAME_TYPES
    searched = {"main_game", "bundle", "standalone_expansion", "remake", "remaster", "expanded_game", "port"}
    assert SEARCH_TYPES == tuple(sorted(i for i, t in GAME_TYPES.items() if t in searched))


def test_store_ids_map_to_igdb_games(direct):
    got = direct[1]
    # BRKMHZX1RCF2 is listed under both 11 and 54
    assert got["store_ids"] == {"BRKMHZX1RCF2": 1970, "C0W6P6N2Q4QF": 20744, "9N5JX0CG1SVC": 121828, "242050": 1970}
    names = {g["id"]: (g["name"], GAME_TYPES[g["game_type"]]) for rows in got["records"].values() for g in rows}
    assert names == {1970: ("Assassin's Creed IV Black Flag", "main_game"), 20744: ("Ōkami HD", "remaster"),
                     121828: ("The Yakuza Remastered Collection", "bundle")}


def test_bundle_contents_list_the_yakuza_remasters(direct):
    assert sorted((g["name"], GAME_TYPES[g["game_type"]]) for g in direct[1]["yakuza"]) == [
        ("Yakuza 3 Remastered", "remaster"), ("Yakuza 4 Remastered", "remaster"), ("Yakuza 5 Remastered", "remaster")]


def test_the_diacritic_fallback_and_plain_search_both_find_pokemon_red(direct, exchanges):
    assert 1561 in [g["id"] for g in direct[1]["pokemon_accent"]]
    fallback = [x for x in exchanges if 'where name ~ *"Pok"* & name ~ *"mon Red"*' in x["body"]]
    assert [g["id"] for g in fallback[0]["response"]] == [165582, 1561]
    assert [g["id"] for g in direct[1]["pokemon_plain"]][0] == 1561


def test_a_search_with_double_quotes_is_accepted(direct):
    assert [g["name"] for g in direct[1]["double_quotes"]][0] == "Dark Souls Trilogy"


def test_the_ta_spelling_is_searched_with_ascii_quotes_and_no_trademark_sign(direct):
    assert direct[1]["ta_raw"] == []  # what IGDB answered for the raw TA spelling: nothing
    assert 1970 in [g["id"] for g in direct[1]["ta_folded"]]


def test_every_recording_is_replayed(exchanges, direct, lib_a, lib_b):
    """The union of the requests the replay tests sent covers every recorded exchange: none is orphaned."""
    sent = set(direct[0].sent) | set(lib_a[2].sent) | set(lib_b[2].sent)
    assert {(x["endpoint"], x["body"]) for x in exchanges} - sent == set()


# --- the resolver over real data -------------------------------------------------------------------------------

def test_library_a_resolves(lib_a):
    path, counts, _ = lib_a
    assert counts == {"resolved": 12, "needs_review": 1, "local": 0, "deferred": 0, "waiting": 0, "failed": 0,
                      "skipped": 0, "stubs_filled": 12}

    def got(source_id, key):
        r = resolution(path, source_id, key)
        return r["state"], r["method"], r["rule"], r["confidence"], r["igdb_id"], r["game_type"]

    assert got("steam-wishlist", "242050") == ("resolved", "id:steam", None, 1.0, 1970, "main_game")
    assert got("xbox-microsoft", "BRKMHZX1RCF2") == ("resolved", "id:microsoft", None, 1.0, 1970, "main_game")
    assert got("xbox-microsoft", "C0W6P6N2Q4QF") == ("resolved", "id:microsoft", None, 1.0, 20744, "remaster")
    assert got("xbox-microsoft", "9N5JX0CG1SVC") == ("resolved", "id:microsoft", None, 1.0, 121828, "bundle")
    assert got("xbox-microsoft", "9N5KX36SQJ9Q") == ("resolved", "id:microsoft", None, 1.0, 164846, "bundle")
    assert got("xbox-microsoft", "9PMWVQCJV04Q") == ("resolved", "id:microsoft", None, 1.0, 135565, "dlc")
    assert got("xbox-ta", "ta-acb") == ("resolved", "title", "exact-alias", 0.95, 1970, "main_game")
    assert got("xbox-ta", "ta-ds3") == ("resolved", "title", "exact-alias", 0.95, 11133, "main_game")
    assert got("xbox-ta", "ta-pkr") == ("resolved", "title", "exact-alias", 0.90, 1561, "main_game")  # alt. name
    assert got("xbox-ta", "ta-w3c") == ("resolved", "title", "exact-alias", 0.95, 119402, "bundle")
    assert got("xbox-ta", "ta-acrr") == ("resolved", "title", "exact-alias", 0.95, 81205, "remaster")
    assert got("xbox-ta", "ta-hk") == ("resolved", "title", "exact-alias", 0.95, 14593, "main_game")
    # the Ultimate DLC Bundle holds only DLC, so it counts as DLC: it grants no base-game licence
    conn = connect(path)
    try:
        assert effective_kind(conn, "xbox-microsoft", "9N5KX36SQJ9Q") == "dlc"
        assert effective_kind(conn, "xbox-microsoft", "9PMWVQCJV04Q") == "dlc"
        assert effective_kind(conn, "xbox-microsoft", "9N5JX0CG1SVC") == "game"
    finally:
        conn.close()


def _same_name_review(path, key, name, ids):
    r = resolution(path, "xbox-ta", key)
    assert (r["state"], r["rule"], r["igdb_id"]) == ("needs_review", "exact-alias", None)
    listed = json.loads(r["candidates"])
    assert {c["name"] for c in listed} == {name}
    assert {igdb_of(path, c["game_id"]) for c in listed} == ids


def test_final_fantasy_viii_goes_to_review_between_its_ports(lib_a):
    # IGDB holds the 1999 game and two ports, all named "Final Fantasy VIII"; a port is not the same identity
    _same_name_review(lib_a[0], "ta-ff8", "Final Fantasy VIII", {425, 203538, 203524})


def test_library_b_resolves(lib_b):
    path, counts, _ = lib_b
    assert counts == {"resolved": 5, "needs_review": 1, "local": 0, "deferred": 0, "waiting": 0, "failed": 0,
                      "skipped": 0, "stubs_filled": 7}
    for key, igdb_id in (("ta-ds2", 2368), ("ta-w3", 1942), ("ta-acr", 7570), ("ta-md", 110474), ("ta-pkr", 1561)):
        r = resolution(path, "xbox-ta", key)
        assert (r["state"], r["rule"], r["igdb_id"]) == ("resolved", "exact-alias", igdb_id), key


def test_same_titled_games_stay_apart_final_fantasy_vii(lib_b):
    # nine IGDB games are named "Final Fantasy VII" (the 1997 game, ports, unrelated fan games); five are listed
    path = lib_b[0]
    r = resolution(path, "xbox-ta", "ta-ff7")
    assert (r["state"], r["rule"]) == ("needs_review", "exact-alias")
    listed = json.loads(r["candidates"])
    assert len(listed) == 5 and {c["name"] for c in listed} == {"Final Fantasy VII"}
    assert len({c["game_id"] for c in listed}) == 5


# --- the spec's regression fixture through /v1/match -----------------------------------------------------------

def owned_from(body):
    return sorted((c["source"], c["via_bundle"] is not None, c["via_edition"] is not None) for c in body["owned"])


def test_dark_souls_ii_and_iii_never_match(lib_a, lib_b, match_a, match_b):
    body = match_a("Dark Souls II")
    assert (body["verdict"], body["game"], body["in_library"]) == ("none", None, False)
    assert local_id(lib_a[0], 11133) not in [c["game_id"] for c in body["candidates"]]
    body = match_b("Dark Souls III")
    assert (body["verdict"], body["game"], body["in_library"]) == ("none", None, False)
    assert local_id(lib_b[0], 2368) not in [c["game_id"] for c in body["candidates"]]


def test_dark_souls_2_is_dark_souls_ii(match_a, match_b):
    body = match_b("Dark Souls 2")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"], body["confidence"]) == (
        "owned", 2368, "exact-alias", 0.95)
    body = match_a("Dark Souls 3")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"]) == ("owned", 11133, "exact-alias")


def test_final_fantasy_vii_and_viii_never_match(lib_a, lib_b, match_a, match_b):
    for m, lib, asked, held in ((match_a, lib_a, "Final Fantasy VII", "ta-ff8"),
                                (match_b, lib_b, "Final Fantasy VIII", "ta-ff7")):
        body = m(asked)
        assert (body["verdict"], body["game"], body["rule"], body["in_library"]) == ("none", None, None, False)
        assert provisional_of(lib[0], held) not in [c["game_id"] for c in body["candidates"]]
    # each library's own entry is in review, and still answers under its own title
    for body in (match_a("Final Fantasy VIII"), match_b("Final Fantasy VII")):
        assert (body["verdict"], body["game"]["igdb_id"], body["rule"]) == ("owned", None, "exact-alias")


def test_ac_iv_black_flag_by_acronym_and_by_igdb_aliases(match_a):
    body = match_a("AC IV: Black Flag")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"], body["confidence"]) == (
        "owned", 1970, "acronym", 0.88)
    assert (body["in_library"], body["in_wishlist"]) == (True, True)  # Steam wishlist, resolved by appid
    assert owned_from(body) == [("xbox-microsoft", False, False), ("xbox-ta", False, False)]
    assert [w["source"] for w in body["wishlisted"]] == ["steam-wishlist"]
    # IGDB's own aliases (alternative names: 0.90); "4" and "IV" are one sequel number, so the last is the name
    for alias, confidence in (("AC4", 0.90), ("ACIV", 0.90), ("Assassin's Creed 4: Black Flag", 0.95)):
        body = match_a(alias)
        assert (body["verdict"], body["game"]["igdb_id"], body["rule"], body["confidence"]) == (
            "owned", 1970, "exact-alias", confidence), alias


def test_pokemon_with_and_without_the_accent(match_a, match_b):
    for m in (match_a, match_b):
        for asked in ("Pokémon Red", "Pokemon Red"):
            body = m(asked)
            assert (body["verdict"], body["game"]["igdb_id"], body["rule"]) == ("owned", 1561, "exact-alias"), asked


def test_the_witcher_3_complete_edition_resolved_to_an_edition_of_the_base(lib_a, match_a):
    """Library A holds the Complete Edition, which IGDB records as a bundle and as an edition of the base game
    (`version_parent`), containing the base game and its DLC."""
    ce = local_id(lib_a[0], 119402)
    body = match_a("The Witcher 3: Wild Hunt")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"], body["in_library"]) == (
        "owned", 1942, "exact-alias", True)
    # counted twice over: the bundle's copy of its game child, and the edition's own copy folding upwards
    assert [(c["source"], c["via_bundle"], c["via_edition"]) for c in body["owned"]] == [
        ("xbox-ta", ce, None), ("xbox-ta", None, ce)]
    body = match_a("The Witcher 3: Wild Hunt – Complete Edition")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"]) == ("owned", 119402, "exact-alias")
    # ruling I7: a subtitle that is part of the game's own name is never folded; IGDB's "Witcher 3" alias
    # lacks the article, so it is no exact hit either
    body = match_a("The Witcher 3")
    assert (body["verdict"], body["game"], body["rule"], body["in_library"]) == (
        "uncertain", None, "edition-subset", False)


def test_the_witcher_3_complete_edition_against_the_base_alone(lib_b, match_b):
    # ruling I13/I13b: editions fold upwards only; owning the base does not own the Complete Edition
    body = match_b("The Witcher 3: Wild Hunt – Complete Edition")
    assert (body["verdict"], body["game"]["igdb_id"], body["in_library"], body["edition_owned"]) == (
        "none", 119402, False, True)
    assert [(c["source"], c["via_edition"] is not None) for c in body["owned"]] == [("xbox-ta", True)]
    body = match_b("The Witcher 3: Wild Hunt")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"]) == ("owned", 1942, "exact-alias")
    assert [igdb_of(lib_b[0], c["game_id"]) for c in body["candidates"]] == [1942, 22439, 119402, 44549]


def test_the_witcher_3_complete_edition_unresolved_is_uncertain(match_c):
    body = match_c("The Witcher 3: Wild Hunt")
    assert (body["verdict"], body["game"], body["rule"], body["in_library"]) == (
        "uncertain", None, "edition-subset", False)


def test_two_unresolved_entries_of_one_title_stay_two_games(lib_c, match_c):
    body = match_c("Final Fantasy VII")
    assert (body["verdict"], body["game"], body["rule"], body["in_library"]) == (
        "uncertain", None, "exact-alias", False)
    assert len({c["game_id"] for c in body["candidates"]}) == 2


def test_a_remaster_only_library_is_related_not_owned(lib_a, lib_b, match_a, match_b):
    remaster = local_id(lib_a[0], 81205)
    body = match_a("Assassin's Creed Rogue")
    assert (body["verdict"], body["in_library"], body["owned"]) == ("none", False, [])
    assert body["game"]["igdb_id"] == 7570  # the original, known as the remaster's parent_game, owns nothing
    assert [(r["id"], r["in_library"]) for r in body["related"]] == [(remaster, True)]
    # and the other way round: the original owned, the remaster asked
    body = match_b("Assassin's Creed Rogue Remastered")
    assert (body["verdict"], body["game"], body["in_library"]) == ("none", None, False)
    # the original's two Deluxe editions (IGDB editions of it, folding only upwards) are related too, unowned
    assert [(igdb_of(lib_b[0], r["id"]), r["in_library"]) for r in body["related"]] == [
        (7570, True), (218995, False), (25379, False)]


def test_an_owned_bundle_owns_its_game_children(lib_a, match_a):
    collection = local_id(lib_a[0], 121828)
    for n, igdb_id in ((3, 103015), (4, 103016), (5, 103017)):
        body = match_a(f"Yakuza {n} Remastered")
        assert (body["verdict"], body["game"]["igdb_id"]) == ("owned", igdb_id)
        assert [(c["source"], c["via_bundle"]) for c in body["owned"]] == [("xbox-microsoft", collection)]
    # the original is a separate game: not owned, its remaster listed under related
    body = match_a("Yakuza 4")
    assert (body["verdict"], body["game"]["igdb_id"], body["in_library"]) == ("none", 2062, False)
    assert [(r["id"], r["in_library"]) for r in body["related"]] == [(local_id(lib_a[0], 103016), True)]


def test_dlc_never_implies_the_base_game(lib_a, match_a, match_b):
    body = match_a("Minecraft Dungeons")
    assert (body["verdict"], body["in_library"], body["owned"]) == ("none", False, [])
    body = match_a("Minecraft Dungeons", kind="dlc")  # the base is known (the DLC's parent_game) but not owned
    assert (body["verdict"], body["game"]["igdb_id"], body["in_library"]) == ("none", 110474, False)
    for title, igdb_id in (("Minecraft Dungeons: Ultimate DLC Bundle", 164846),
                           ("Minecraft Dungeons: Jungle Awakens", 135565)):
        body = match_a(title)  # DLC stays out of default answers
        assert (body["verdict"], body["game"], body["in_library"]) == ("none", None, False), title
        body = match_a(title, kind="dlc")
        assert (body["verdict"], body["game"]["igdb_id"]) == ("owned", igdb_id), title
    assert (match_b("Minecraft Dungeons")["verdict"], match_b("Minecraft Dungeons")["game"]["igdb_id"]) == (
        "owned", 110474)


def test_a_subtitle_sequel_is_not_its_base_game(lib_a, match_a):
    body = match_a("Hollow Knight: Silksong")
    assert (body["verdict"], body["game"], body["rule"], body["in_library"]) == (
        "uncertain", None, "edition-subset", False)
    listed = [igdb_of(lib_a[0], c["game_id"]) for c in body["candidates"]]
    assert listed[0] == 14593 and not {115289, 372563} & set(listed)  # Silksong itself is in no library
    body = match_a("Hollow Knight")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"]) == ("owned", 14593, "exact-alias")


def test_a_remaster_bought_by_id_does_not_own_the_original(lib_a, match_a):
    body = match_a("Okami")  # Ōkami HD bought (Microsoft product id); the 2006 original is its parent_game
    assert (body["verdict"], body["game"]["igdb_id"], body["in_library"]) == ("none", 1271, False)
    assert [(r["id"], r["in_library"]) for r in body["related"]] == [(local_id(lib_a[0], 20744), True)]
    body = match_a("Okami HD")
    assert (body["verdict"], body["game"]["igdb_id"], body["rule"]) == ("owned", 20744, "exact-alias")
