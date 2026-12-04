import pytest
from gamelib.mapping import map_entry

def ta(ownership="Owned", media="Digital", platform="xbox-one", title="T"):
    return {"key": "1", "title": title, "kind": "game",
            "fields": {"platform": platform, "ownership": ownership, "media": media, "released": None}}

def ms(evidence="paid", platforms=("Xbox",), gens=("ConsoleGen8",), acquired="2019-05-03T00:00:00Z"):
    return {"key": "BTVZ6X9X9QN3", "title": "Hitman HD Enhanced Collection", "kind": "Game",
            "fields": {"evidence": evidence, "acquisition": "bought", "platforms": list(platforms),
                       "gens": list(gens), "acquired": acquired, "game_key": "hitman hd enhanced collection"}}

@pytest.mark.parametrize("label, platform, status", [
    ("Owned", "xbox-one", "owned"), ("Loaned out", "xbox-one", "owned"),
    ("Looking to trade/sell", "xbox-one", "owned"),
    ("Games with Gold", "xbox-360", "owned"), ("Games with Gold", "xbox-one", "subscription"),
    ("Games with Gold", "xbox-series-x-s", "subscription"),
    ("Xbox Game Pass Ultimate", "xbox-series-x-s", "subscription"),
    ("Xbox Game Pass (deprecated)", "xbox-one", "subscription"), ("PC Game Pass", "windows", "subscription"),
    ("EA Play", "xbox-one", "subscription"), ("Ubisoft+", "xbox-one", "subscription"),
    ("Renting", "xbox-one", "subscription"), ("No longer have", "xbox-one", "no_longer_have"),
    ("Ordered", "xbox-one", "unconfirmed"), ("Trial", "xbox-one", "unconfirmed"), ("", "xbox-one", "unconfirmed"),
])
def test_ta_labels(label, platform, status):
    m = map_entry("xbox-ta", ta(ownership=label, platform=platform))
    assert [c.status for c in m.copies] == [status]
    assert m.copies[0].status_detail == label and m.unmapped_label is None

def test_ta_unknown_label_is_unconfirmed_and_reported():
    m = map_entry("xbox-ta", ta(ownership="Borrowed from a cousin"))
    assert m.copies[0].status == "unconfirmed" and m.unmapped_label == "Borrowed from a cousin"

@pytest.mark.parametrize("media, formats, stores", [
    ("Disc", ["disc"], ["retail"]), ("Digital", ["digital"], ["microsoft-store"]),
    ("Disc-to-Digital", ["disc-to-digital"], ["microsoft-store"]),
    ("Disc & Digital", ["disc", "digital"], ["retail", "microsoft-store"]), ("", ["unknown"], ["microsoft-store"]),
])
def test_ta_media(media, formats, stores):
    m = map_entry("xbox-ta", ta(media=media))
    assert [c.format for c in m.copies] == formats and [c.storefront for c in m.copies] == stores

def test_ta_platforms_are_observed():
    c = map_entry("xbox-ta", ta(platform="xbox-series-x-s, windows")).copies[0]
    assert c.platforms == ("xbox-series", "windows") and c.platform_families == ("xbox", "pc")
    assert c.platform_basis == "observed"

@pytest.mark.parametrize("evidence, status", [
    ("paid", "owned"), ("claim", "owned"), ("unknown-order", "unconfirmed"),
    ("legacy", "unconfirmed"), ("free", "unconfirmed")])
def test_microsoft_evidence(evidence, status):
    c = map_entry("xbox-microsoft", ms(evidence=evidence)).copies[0]
    assert (c.status, c.evidence, c.format, c.platform_basis) == (status, evidence, "digital", "licensed")

def test_microsoft_generations_are_per_product():
    one = map_entry("xbox-microsoft", ms(gens=("ConsoleGen8",))).copies[0]
    both = map_entry("xbox-microsoft", ms(platforms=("Xbox", "PC"), gens=("ConsoleGen8", "ConsoleGen9"))).copies[0]
    assert one.platforms == ("xbox-one",)
    assert both.platforms == ("xbox-one", "xbox-series", "windows") and both.platform_families == ("xbox", "pc")

def test_paid_bundle_with_no_platform_information_stays_owned_and_claims_nothing():
    m = map_entry("xbox-microsoft", ms(platforms=(), gens=()))
    c = m.copies[0]
    assert m.kind == "game" and c.status == "owned" and c.platforms == () and c.platform_families == ()

def test_wishlist_entries_have_no_copies_and_whitespace_title_is_empty():
    assert map_entry("xbox-wishlist", {"key": "9N", "title": "X", "kind": "game", "fields": {}}).copies == ()
    m = map_entry("steam-wishlist", {"key": "42", "title": "   ", "kind": "game", "fields": {"appid": 42}})
    assert m.title == "" and m.copies == ()

def test_unknown_source_raises_keyerror():
    with pytest.raises(KeyError):
        map_entry("nope", {"key": "1", "title": "T", "kind": "game", "fields": {}})


# --- F3: TA display names map like slugs -------------------------------------
@pytest.mark.parametrize("platform, platforms, families", [
    ("Xbox Series X|S", ("xbox-series",), ("xbox",)),
    ("Xbox Series X|S, Windows", ("xbox-series", "windows"), ("xbox", "pc")),
    ("Xbox One", ("xbox-one",), ("xbox",)),
    ("Xbox 360", ("xbox-360",), ("xbox",)),
    ("xbox-series-x-s, windows", ("xbox-series", "windows"), ("xbox", "pc")),
    (" , Xbox One,, | ", ("xbox-one",), ("xbox",)),
])
def test_ta_display_names_map_like_slugs(platform, platforms, families):
    c = map_entry("xbox-ta", ta(platform=platform)).copies[0]
    assert (c.platforms, c.platform_families) == (platforms, families)

def test_games_with_gold_on_the_xbox_360_display_name_is_owned():
    assert map_entry("xbox-ta", ta(ownership="Games with Gold", platform="Xbox 360")).copies[0].status == "owned"
    assert map_entry("xbox-ta", ta(ownership="Games with Gold", platform="Xbox One")).copies[0].status == "subscription"


# --- F10: the ownership label is trimmed ---------------------------------------
@pytest.mark.parametrize("label, status, detail, unmapped", [
    ("Owned ", "owned", "Owned", None), ("  No longer have", "no_longer_have", "No longer have", None),
    (" Games with Gold ", "subscription", "Games with Gold", None),
    (" Borrowed ", "unconfirmed", "Borrowed", "Borrowed"), ("   ", "unconfirmed", "", None)])
def test_ta_ownership_label_is_trimmed(label, status, detail, unmapped):
    m = map_entry("xbox-ta", ta(ownership=label))
    assert (m.copies[0].status, m.copies[0].status_detail, m.unmapped_label) == (status, detail, unmapped)
