# tests/test_titles.py
from gamelib.ingest import apply_snapshot
from gamelib.overrides import set_ignored, set_title
from gamelib.titles import title_rows

def ta(key, title, ownership="Owned", media="Digital", platform="xbox-one", kind="game"):
    return {"key": key, "title": title, "kind": kind,
            "fields": {"platform": platform, "ownership": ownership, "media": media, "released": None}}
def ms(key, title, evidence="paid", gens=("ConsoleGen9",)):
    return {"key": key, "title": title, "kind": "game",
            "fields": {"evidence": evidence, "acquisition": "bought", "platforms": ["Xbox"], "gens": list(gens), "acquired": None, "game_key": title.lower()}}
def wl(key, title):
    return {"key": key, "title": title, "kind": "game", "fields": {}}
PAG = {"proof": "pagination", "chains": [{"name": "licences", "exhausted": True}, {"name": "orders", "exhausted": True}], "inputs": 9, "accounted": 9}
rows = lambda c, **kw: [(r.title, r.source, r.platforms) for r in title_rows(c, **kw)]

def load(conn, T, snap):
    apply_snapshot(conn, "xbox-ta", snap("2026-12-03T13:00:00Z", [
        ta("1", "Assassin’s Creed® IV: Black Flag"), ta("2", "Stardew Valley", ownership="Xbox Game Pass Ultimate"),
        ta("3", "Sold Game", ownership="No longer have", media="Disc"), ta("4", "Some Pack", kind="dlc"),
        ta("5", "Disc Only", media="Disc", platform="xbox-360")]), T("2026-12-03T13:01:00Z"))
    apply_snapshot(conn, "xbox-microsoft", snap("2026-12-03T13:00:00Z", [
        ms("P1", "Assassin's Creed IV Black Flag"), ms("P2", "Free Thing", evidence="free")], completeness=PAG), T("2026-12-03T13:01:00Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T13:00:00Z", [wl("7", "Croakwood"), wl("8", "Stardew Valley")],
                   completeness={"proof": "ids", "expected": 2}), T("2026-12-03T13:01:00Z"))

def test_default_is_owned_library_plus_all_wishlist(conn, T, snap):
    load(conn, T, snap)
    assert rows(conn) == [
        ("Assassin's Creed IV Black Flag", "owned", ("xbox-one", "xbox-series")),
        ("Croakwood", "wishlist", ()),
        ("Disc Only", "owned", ("xbox-360",)),
        ("Stardew Valley", "wishlist", ())]

def test_subscription_is_its_own_label_and_does_not_hide_the_wishlist_row(conn, T, snap):
    load(conn, T, snap)
    got = rows(conn, statuses=("owned", "subscription"))
    assert ("Stardew Valley", "subscription", ("xbox-one",)) in got and ("Stardew Valley", "wishlist", ()) in got

def test_filters(conn, T, snap):
    load(conn, T, snap)
    assert ("Disc Only", "owned", ("xbox-360",)) not in rows(conn, exclude_formats=("disc",))
    assert rows(conn, lists=("wishlist",)) == [("Croakwood", "wishlist", ()), ("Stardew Valley", "wishlist", ())]
    assert all(s != "wishlist" for _, s, _ in rows(conn, lists=("library",)))

def test_manual_title_and_ignore(conn, T, snap):
    load(conn, T, snap)
    set_title(conn, "steam-wishlist", "7", "Croakwood (Early Access)", T("2026-12-03T13:05:00Z"))
    set_ignored(conn, "steam-wishlist", "8", True, T("2026-12-03T13:05:00Z"))
    assert rows(conn, lists=("wishlist",)) == [("Croakwood (Early Access)", "wishlist", ())]

def test_untitled_entries_and_gone_entries_are_never_rows(conn, T, snap):
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T13:00:00Z", [wl("7", "Croakwood"), wl("9", "  ")],
                   completeness={"proof": "ids", "expected": 2}), T("2026-12-03T13:01:00Z"))
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T13:15:00Z", [wl("9", "")],
                   completeness={"proof": "ids", "expected": 1}), T("2026-12-03T13:16:00Z"))
    assert rows(conn) == []

def test_rows_can_be_limited_to_sources(conn, T, snap):
    load(conn, T, snap)
    assert rows(conn, sources={"steam-wishlist"}) == [("Croakwood", "wishlist", ()), ("Stardew Valley", "wishlist", ())]
    assert rows(conn, sources={"xbox-microsoft"}) == [("Assassin's Creed IV Black Flag", "owned", ("xbox-series",))]
    assert rows(conn, sources=()) == []

import pytest  # noqa: E402

@pytest.mark.parametrize("blank", [None, "", "   ", "absent"])
def test_an_entry_redelivered_without_kind_keeps_its_kind(conn, T, snap, blank):
    ids = lambda n: {"proof": "ids", "expected": n}
    first = [dict(wl("1", "Some DLC"), kind="dlc"), wl("2", "A Game")]
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T13:00:00Z", first, completeness=ids(2)), T("2026-12-03T13:01:00Z"))
    again = [dict(wl("1", "Some DLC"), kind=blank), dict(wl("2", "A Game"), kind=blank), dict(wl("3", "New"), kind=blank)]
    for e in again:
        if blank == "absent":
            del e["kind"]
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T13:15:00Z", again, completeness=ids(3)), T("2026-12-03T13:16:00Z"))
    assert rows(conn) == [("A Game", "wishlist", ()), ("New", "wishlist", ())]
    kinds = dict(conn.execute("SELECT source_key, kind FROM entry WHERE source_id='steam-wishlist'").fetchall())
    assert kinds == {"1": "dlc", "2": "game", "3": "game"}

def test_titles_that_normalise_to_nothing_stay_apart(conn, T, snap):
    entries = [wl("1", "!!!"), wl("2", "???"), wl("3", "™"), wl("4", " !!! "), wl("5", "Ω")]
    apply_snapshot(conn, "steam-wishlist", snap("2026-12-03T13:00:00Z", entries, completeness={"proof": "ids", "expected": 5}),
                   T("2026-12-03T13:01:00Z"))
    assert sorted(t for t, _, _ in rows(conn)) == ["!!!", "???", "Ω", "™"]
