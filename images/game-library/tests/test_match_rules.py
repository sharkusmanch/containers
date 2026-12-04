import pytest

from gamelib.match.rules import ACCEPT, MARGIN, UNCERTAIN, Candidate, MatchResult, match_title
from gamelib.normalize import norm


def C(game_id, name, *aliases, year=None, same=()):
    """A candidate whose name is also its `name` alias; extra aliases are (title, kind) pairs."""
    pairs = ((norm(name), "name"),) + tuple((norm(t), k) for t, k in aliases)
    return Candidate(game_id=game_id, name=name, aliases=pairs, release_year=year,
                     same_identity=frozenset({game_id, *same}))


def ids(result: MatchResult):
    return [c["game_id"] for c in result.candidates]


def test_constants():
    assert (ACCEPT, MARGIN, UNCERTAIN) == (0.90, 0.05, 0.75)


# ---------------------------------------------------------------- the spec's regression fixture

def test_dark_souls_ii_and_iii_never_match():
    r = match_title("Dark Souls II", [C(1, "Dark Souls III")])
    assert r.outcome == "none" and r.game_id is None
    assert 1 not in ids(r)
    assert match_title("Dark Souls III", [C(1, "Dark Souls II")]).outcome == "none"


def test_final_fantasy_vii_and_viii_never_match():
    assert match_title("Final Fantasy VII", [C(1, "Final Fantasy VIII")]).outcome == "none"
    assert match_title("Final Fantasy VIII", [C(1, "Final Fantasy VII")]).outcome == "none"


def test_dark_souls_2_is_dark_souls_ii():
    r = match_title("Dark Souls 2", [C(7, "Dark Souls II")])
    assert (r.outcome, r.game_id, r.rule, r.confidence) == ("match", 7, "exact-alias", 0.95)
    assert r.candidates[0] == {"game_id": 7, "name": "Dark Souls II", "confidence": 0.95,
                               "rule": "exact-alias"}


def test_acronym_prefix():
    r = match_title("AC IV: Black Flag", [C(3, "Assassin's Creed IV Black Flag")])
    assert (r.outcome, r.game_id, r.rule, r.confidence) == ("match", 3, "acronym", 0.88)


def test_an_acronym_alias_is_an_exact_hit():
    cand = C(3, "Assassin's Creed IV Black Flag", ("AC IV Black Flag", "alternative"), ("AC4", "alternative"))
    r = match_title("AC IV: Black Flag", [cand])
    assert (r.outcome, r.game_id, r.rule, r.confidence) == ("match", 3, "exact-alias", 0.90)
    r = match_title("AC4", [cand])
    assert (r.outcome, r.game_id, r.rule, r.confidence) == ("match", 3, "exact-alias", 0.90)


def test_an_acronym_needs_more_than_the_initials():
    # "AC" alone could be Assassin's Creed or Armored Core
    assert match_title("AC", [C(3, "Assassin's Creed")]).outcome != "match"


def test_an_acronym_that_reaches_two_games_is_uncertain():
    r = match_title("AC 2", [C(1, "Assassin's Creed II"), C(2, "Armored Core 2")])
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "acronym")
    assert sorted(ids(r)) == [1, 2]


def _witcher(linked):
    same = {1, 2, 3} if linked else ()
    return [C(1, "The Witcher 3: Wild Hunt", same=same),
            C(2, "The Witcher 3: Wild Hunt – Complete Edition", same=same),
            C(3, "The Witcher 3: Wild Hunt – Game of the Year Edition", same=same)]


def test_a_subtitle_that_names_the_game_is_not_folded():
    # ruling I6, and its cost: "wild hunt" is not edition vocabulary, so even the linked family stays
    # uncertain; an alias "The Witcher 3" on the game would make it an exact hit
    r = match_title("The Witcher 3", _witcher(linked=True))
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "edition-subset")
    cands = [c for c in _witcher(linked=True) if c.game_id != 3]
    assert match_title("The Witcher 3", cands).outcome == "uncertain"


def test_edition_subset_is_uncertain_without_identity():
    r = match_title("The Witcher 3", _witcher(linked=False))
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "edition-subset")


def test_edition_subset_the_other_way():
    cands = [c for c in _witcher(linked=True) if c.game_id != 2]
    r = match_title("The Witcher 3: Wild Hunt – Complete Edition", cands)
    assert (r.outcome, r.game_id, r.rule) == ("match", 1, "edition-subset")
    cands = [c for c in _witcher(linked=False) if c.game_id != 2]
    assert match_title("The Witcher 3: Wild Hunt – Complete Edition", cands).outcome == "uncertain"


def test_edition_subset_against_one_game_alone_is_uncertain():
    # its identity family is not among the candidates, so nothing verifies the query names it
    lone = C(2, "Persona 4 Golden", same={1})
    assert match_title("Persona 4", [lone]).outcome == "uncertain"
    # the case this protects against: the base game of an edition is not the query's game
    deluxe = C(9, "Mass Effect: Andromeda Deluxe Edition", same={8})
    assert match_title("Mass Effect", [deluxe]).outcome == "uncertain"


def _family(first, second):
    return [C(1, first, same={2}), C(2, second, same={1})]


@pytest.mark.parametrize("query, first, second", [
    # ruling I4
    ("Hollow Knight: Silksong", "Hollow Knight", "Hollow Knight Game of the Year Edition"),
    ("Doom", "DOOM Eternal", "DOOM Eternal Deluxe Edition"),
    ("Mass Effect", "Mass Effect: Andromeda", "Mass Effect: Andromeda Deluxe Edition"),
    ("Halo", "Halo Infinite", "Halo Infinite Ultimate Edition"),
    ("Elden Ring", "Elden Ring Nightreign", "Elden Ring Nightreign Deluxe Edition"),
    # ruling I6: a subtitle with a shared sequel number is still another game
    ("Halo 3", "Halo 3: ODST", "Halo 3: ODST - Campaign Edition"),
    ("Borderlands 2", "Borderlands 2: Commander Lilith & the Fight for Sanctuary",
     "Borderlands 2: Commander Lilith & the Fight for Sanctuary - Ultimate Edition"),
    ("Metal Gear Solid V", "Metal Gear Solid V: Ground Zeroes", "Metal Gear Solid V: Ground Zeroes Deluxe Edition"),
    ("Persona 4", "Persona 4: Dancing All Night", "Persona 4: Dancing All Night Deluxe Edition"),
    ("Final Fantasy XV", "Final Fantasy XV: Comrades", "Final Fantasy XV: Comrades Deluxe Edition"),
    ("Kingdom Hearts III", "Kingdom Hearts III: Re Mind", "Kingdom Hearts III: Re Mind Deluxe Edition"),
    # ruling I7: a word the signature left in the base is a name word, even an edition-like one
    ("Thief", "Thief: The Dark Project", "Thief Gold"),
    ("Marvel vs. Capcom 3", "Ultimate Marvel vs. Capcom 3", "Ultimate Marvel vs. Capcom 3 Deluxe Edition"),
    ("Mortal Kombat 3", "Ultimate Mortal Kombat 3", "Ultimate Mortal Kombat 3 Deluxe Edition"),
    ("Pokémon", "Pokémon Gold", "Pokémon Gold Special Edition"),
    ("Axe", "Golden Axe", "Golden Axe Ultimate Edition"),
    ("Forces", "Special Forces", "Special Forces Gold"),
    ("Pikmin 3", "Pikmin 3 Deluxe", "Pikmin 3 Deluxe Premium"),
])
def test_a_linked_family_does_not_prove_the_query_names_it(query, first, second):
    # identity links the candidates to each other, not to the query
    r = match_title(query, _family(first, second))
    assert (r.outcome, r.game_id) == ("uncertain", None)


def test_an_edition_with_its_own_subtitle_is_reached_by_the_exact_game():
    # "the fire fades" is a name word; the exact hit on "Dark Souls III" decides
    r = match_title("Dark Souls 3", _family("Dark Souls III: The Fire Fades Edition", "Dark Souls III"))
    assert (r.outcome, r.game_id, r.rule) == ("match", 2, "exact-alias")
    # without the exact game nothing folds: "deluxe" left in the base is a name word (ruling I7)
    r = match_title("Dark Souls 3", _family("Dark Souls III: The Fire Fades Edition", "Dark Souls III: Deluxe"))
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "edition-subset")


def test_an_ambiguous_word_with_identity_folds():
    r = match_title("Persona 4", _family("Persona 4 Golden", "Persona 4 Golden Deluxe Edition"))
    assert (r.outcome, r.game_id, r.rule, r.confidence) == ("match", 1, "edition-subset", 0.80)
    r = match_title("Persona 4", [C(1, "Persona 4 Golden"), C(2, "Persona 4 Golden Deluxe Edition")])
    assert r.outcome == "uncertain"


def test_an_edition_word_left_in_the_base_does_not_fold():
    # ruling I7: the signature keeps "deluxe" in the base when no "edition" follows it, so it is a
    # name word ("Pikmin 3 Deluxe", "Thief Gold"); only peeled ambiguous words may differ
    r = match_title("Space Hall", _family("Space Hall Deluxe", "Space Hall Golden Deluxe"))
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "edition-subset")
    assert match_title("Space Hall Deluxe", _family("Space Hall", "Space Hall Gold")).outcome == "uncertain"


def test_an_exact_hit_wins_over_an_edition_subset():
    r = match_title("The Witcher 3: Wild Hunt – Complete Edition", _witcher(linked=True))
    assert (r.outcome, r.game_id, r.rule) == ("match", 2, "exact-alias")


def test_a_plain_tier_folds():
    r = match_title("Track Master 7 Deluxe Edition", [C(1, "Track Master 7")])
    assert (r.outcome, r.game_id, r.rule) == ("match", 1, "exact-alias")


def test_an_ambiguous_edition_does_not_fold_on_wording_alone():
    r = match_title("Track Master 7 Ultimate Edition", [C(1, "Track Master 7")])
    assert (r.outcome, r.game_id) == ("uncertain", None)
    r = match_title("Track Master 7", [C(1, "Track Master 7 Ultimate Edition")])
    assert r.outcome == "uncertain"


def test_an_ambiguous_edition_folds_with_identity():
    cands = [C(1, "Track Master 7", same={2}), C(2, "Track Master 7 Deluxe Edition", same={1})]
    r = match_title("Track Master 7 Ultimate Edition", cands)
    assert (r.outcome, r.game_id, r.rule) == ("match", 1, "edition-subset")


def test_a_year_on_one_side_only_is_uncertain():
    r = match_title("Space Hall (2008)", [C(1, "Space Hall")])
    assert (r.outcome, r.game_id) == ("uncertain", None)
    assert ids(r) == [1]


def test_a_year_confirmed_by_the_release_year_matches():
    r = match_title("Space Hall (2008)", [C(1, "Space Hall", year=2008)])
    assert (r.outcome, r.game_id, r.rule) == ("match", 1, "exact-alias")
    assert match_title("Space Hall (2008)", [C(1, "Space Hall", year=2011)]).outcome == "uncertain"


def test_a_year_only_on_the_candidate_is_uncertain():
    assert match_title("Space Hall", [C(1, "Space Hall (2008)", year=2008)]).outcome == "uncertain"


def test_different_years_never_match():
    assert match_title("Space Hall (2008)", [C(1, "Space Hall (2019)")]).outcome == "none"


def test_a_remaster_is_not_its_original_and_is_related():
    r = match_title("Assassin's Creed Rogue", [C(5, "Assassin's Creed Rogue Remastered")])
    assert (r.outcome, r.game_id, r.related) == ("none", None, (5,))
    assert 5 not in ids(r)


def test_the_original_is_not_its_remaster_either():
    r = match_title("Assassin's Creed Rogue Remastered", [C(4, "Assassin's Creed Rogue")])
    assert (r.outcome, r.related) == ("none", (4,))


def test_a_remaster_alias_without_the_marker_does_not_match_the_original_name():
    okami_hd = C(6, "Ōkami HD", ("Okami", "alternative"))
    r = match_title("Okami", [okami_hd])
    assert (r.outcome, r.related) == ("none", (6,))
    assert match_title("Okami HD", [okami_hd]).game_id == 6


def test_an_alias_cannot_add_a_marker_its_name_lacks():
    dark_souls = C(1, "Dark Souls", ("Dark Souls Remastered", "alternative"))
    r = match_title("Dark Souls Remastered", [dark_souls])
    assert (r.outcome, r.game_id, r.related) == ("none", None, (1,))
    assert match_title("Dark Souls", [dark_souls]).game_id == 1


def test_related_lists_only_the_same_base():
    r = match_title("Assassin's Creed Rogue", [C(5, "Assassin's Creed Unity Remastered")])
    assert r.related == ()


def test_two_games_with_the_same_name_stay_two_games():
    r = match_title("Space Hall", [C(1, "Space Hall"), C(2, "Space Hall")])
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "exact-alias")
    assert sorted(ids(r)) == [1, 2]


def test_one_game_twice_is_one_game():
    r = match_title("Space Hall", [C(1, "Space Hall"), C(1, "Space Hall")])
    assert (r.outcome, r.game_id) == ("match", 1)
    assert ids(r) == [1]


def test_linked_games_with_the_same_name_are_one_game():
    r = match_title("Space Hall", [C(1, "Space Hall", same={2}), C(2, "Space Hall", same={1})])
    assert (r.outcome, r.game_id) == ("match", 1)


def test_identity_must_be_mutual():
    r = match_title("Space Hall", [C(1, "Space Hall", same={2}), C(2, "Space Hall")])
    assert r.outcome == "uncertain"


def test_diacritics_fold():
    r = match_title("Pokémon Red", [C(1, "Pokemon Red")])
    assert (r.outcome, r.game_id, r.rule) == ("match", 1, "exact-alias")
    assert match_title("Pokemon Red", [C(1, "Pokémon Red")]).game_id == 1


def test_a_subtitle_sequel_is_not_its_base_game():
    r = match_title("Hollow Knight: Silksong", [C(1, "Hollow Knight")])
    assert (r.outcome, r.game_id) == ("uncertain", None)
    assert match_title("Hollow Knight", [C(2, "Hollow Knight: Silksong")]).outcome == "uncertain"


def test_hollow_knight_with_both_games_present():
    r = match_title("Hollow Knight", [C(1, "Hollow Knight"), C(2, "Hollow Knight: Silksong")])
    assert (r.outcome, r.game_id) == ("match", 1)


# ---------------------------------------------------------------- ruling I3: numeral style

MW2 = C(1, "Call of Duty: Modern Warfare 2", year=2009)
MWII = C(2, "Call of Duty: Modern Warfare II", year=2022)


def test_numeral_style_breaks_a_tie_between_two_games():
    r = match_title("Call of Duty: Modern Warfare 2", [MW2, MWII])
    assert (r.outcome, r.game_id, r.rule) == ("match", 1, "exact-alias")
    r = match_title("Call of Duty: Modern Warfare II", [MW2, MWII])
    assert (r.outcome, r.game_id, r.rule) == ("match", 2, "exact-alias")


def test_numeral_style_does_not_matter_for_one_game():
    # Known limitation: with only the 2022 game present, the 2009 title still matches it.
    r = match_title("Call of Duty: Modern Warfare 2", [MWII])
    assert (r.outcome, r.game_id) == ("match", 2)
    r = match_title("Dark Souls 2", [C(1, "Dark Souls II"), C(2, "Dark Souls")])
    assert (r.outcome, r.game_id) == ("match", 1)


def test_two_games_in_the_same_style_stay_uncertain():
    r = match_title("Call of Duty: Modern Warfare 2", [MW2, C(3, "Call of Duty: Modern Warfare 2")])
    assert (r.outcome, r.game_id) == ("uncertain", None)


def test_numeral_style_without_a_number_is_no_tie_break():
    assert match_title("Doom", [C(1, "Doom"), C(2, "DOOM")]).outcome == "uncertain"


def test_numeral_style_counts_only_confirmed_hits():
    # the same-style game's only hit is held back by a year on one side
    r = match_title("Call of Duty: Modern Warfare 2", [C(1, "Call of Duty: Modern Warfare 2 (2009)"), MWII])
    assert r.outcome == "uncertain"


def test_a_capped_hit_in_the_query_style_is_still_a_rival():
    # ruling I5: "Space Hall 2 (2008)" is another game the query may mean
    r = match_title("Space Hall 2", [C(1, "Space Hall 2"), C(3, "Space Hall 2 (2008)")])
    assert (r.outcome, r.game_id) == ("uncertain", None)


def test_single_letter_romans_are_not_arabic():
    assert match_title("Mega Man 10", [C(1, "Mega Man X")]).outcome == "none"
    assert match_title("Battlefield 5", [C(1, "Battlefield V")]).outcome == "none"


# ---------------------------------------------------------------- strict prefixes never accept on score

def test_a_strict_prefix_is_not_a_scored_match():
    r = match_title("Star Fox 64", [C(1, "Star Fox 64 3D")])
    assert r.outcome == "uncertain" and r.rule == "edition-subset"
    assert match_title("Ninja Gaiden Black", [C(1, "Ninja Gaiden")]).outcome == "uncertain"


# ---------------------------------------------------------------- scored

def test_scored_match():
    r = match_title("Celest", [C(1, "Celeste")])
    assert (r.outcome, r.game_id, r.rule) == ("match", 1, "scored")
    assert ACCEPT <= r.confidence < 1


def test_scored_needs_a_margin_over_the_runner_up():
    r = match_title("Celest", [C(1, "Celeste"), C(2, "Celesta")])
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "scored")
    assert sorted(ids(r)) == [1, 2]


def test_a_runner_up_of_the_same_identity_is_no_rival():
    r = match_title("Celest", [C(1, "Celeste", same={2}), C(2, "Celesta", same={1})])
    assert (r.outcome, r.game_id) == ("match", 1)


def test_scored_between_the_thresholds_is_uncertain():
    r = match_title("Celestial Peak", [C(1, "Celeste Peaks")])
    assert UNCERTAIN <= r.confidence < ACCEPT
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "scored")


def test_scored_below_the_threshold_is_none():
    r = match_title("Hades", [C(1, "Celeste")])
    assert (r.outcome, r.game_id, r.rule, r.confidence) == ("none", None, None, None)


def test_scored_with_an_ambiguous_word_on_one_side_is_at_most_uncertain():
    r = match_title("Celest Ultimate Edition", [C(1, "Celeste")])
    assert r.outcome == "uncertain"


def test_a_changed_word_in_a_long_shared_title_is_not_a_scored_match():
    r = match_title("The Outer Worlds", [C(1, "The Outer Wilds")])
    assert r.confidence >= ACCEPT  # the whole-title score alone would accept it
    assert (r.outcome, r.game_id, r.rule) == ("uncertain", None, "scored")
    assert match_title("The Outer Wilds", [C(1, "The Outer Worlds")]).outcome == "uncertain"


def test_a_typo_or_plural_is_still_a_scored_match():
    for query, name in [("Ori and the Blind Forrest", "Ori and the Blind Forest"),
                        ("Atomic Hearts", "Atomic Heart"), ("Bioshock Infinte", "BioShock Infinite")]:
        r = match_title(query, [C(1, name)])
        assert (r.outcome, r.game_id, r.rule) == ("match", 1, "scored"), query


def test_token_order_does_not_change_the_score():
    r = match_title("Black Flag Assassin's Creed IV", [C(3, "Assassin's Creed IV Black Flag")])
    assert (r.outcome, r.game_id, r.rule, r.confidence) == ("match", 3, "scored", 1.0)


# ---------------------------------------------------------------- answer shape

def test_candidates_list_at_most_five_best_first():
    cands = [C(i, f"Space Hall {name}") for i, name in enumerate(
        ["Arena", "Arenas", "Areno", "Aren", "Arenax", "Arenaz"], start=1)]
    r = match_title("Space Hall Arena", cands)
    assert (r.outcome, r.game_id) == ("match", 1)
    assert len(r.candidates) == 5
    # the rule orders the list, then the confidence: a scored 0.97 stays below an exact alias at 0.95
    assert r.candidates[0] == {"game_id": 1, "name": "Space Hall Arena", "confidence": 0.95,
                               "rule": "exact-alias"}
    rest = r.candidates[1:]
    assert {c["rule"] for c in rest} == {"scored"}
    confs = [c["confidence"] for c in rest]
    assert confs == sorted(confs, reverse=True) and confs[0] > 0.95


def test_the_matched_game_is_listed_first():
    r = match_title("Persona 4", [C(3, "Persona 4 Golden Deluxe Edition", same={1}),
                                  C(1, "Persona 4 Golden", same={3})])
    # equal keys (the same base words once the edition words are peeled): the smaller id wins, here the base
    assert (r.outcome, r.game_id) == ("match", 1)
    assert ids(r) == [1, 3]


def test_no_candidates():
    r = match_title("Anything", [])
    assert r == MatchResult(outcome="none", game_id=None, confidence=None, rule=None,
                            candidates=(), related=())


def test_an_empty_query_matches_nothing():
    assert match_title("", [C(1, "Celeste")]).outcome == "none"
    assert match_title("™", [C(1, "Celeste")]).outcome == "none"


# ---------------------------------------------------------------- the speed-ups change nothing (Task 8 fix round)

def _sorted_ratio_reference(a: str, b: str) -> float:
    """rules._sorted_ratio before the cached matchers."""
    import difflib
    return difflib.SequenceMatcher(None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))).ratio()


def _close_words_reference(a: str, b: str) -> bool:
    """rules._close_words before the early exits."""
    import difflib
    aw, bw = a.split(), b.split()
    only_a = "".join(w for w in aw if w not in bw)
    only_b = "".join(w for w in bw if w not in aw)
    return difflib.SequenceMatcher(None, only_a, only_b).ratio() >= ACCEPT if only_a or only_b else True


_CORPUS = ["Assassin's Creed IV Black Flag", "Assassin's Creed Rogue", "Assassin's Creed Rogue Remastered",
           "Dark Souls", "Dark Souls II", "Dark Souls III", "Dark Souls Remastered", "Final Fantasy VII",
           "Final Fantasy VIII", "Final Fantasy X", "The Witcher 3: Wild Hunt",
           "The Witcher 3: Wild Hunt - Complete Edition", "The Outer Worlds", "The Outer Wilds", "Celeste",
           "Ori and the Blind Forest", "Ori and the Will of the Wisps", "Forza Horizon 4", "Forza Horizon 5",
           "Forza Motorsport 7", "Halo: The Master Chief Collection", "Halo Infinite", "Halo 5: Guardians",
           "Gears of War 4", "Gears 5", "Sea of Thieves", "Persona 5", "Persona 5 Royal", "Persona 4 Golden",
           "Mass Effect Legendary Edition", "Mass Effect: Andromeda", "Doom", "Doom Eternal", "Space Hall",
           "Space Hall (2008)", "Space Hall 2", "Track Master 7", "Track Master 7 Ultimate Edition",
           "Hollow Knight", "Hollow Knight: Silksong", "Tales of Arise", "Tales of Vesperia: Definitive Edition",
           "Yakuza 0", "Yakuza Kiwami 2", "Like a Dragon: Ishin!", "Pokémon Red", "Pokemon Blue", "Fable II",
           "Fable Anniversary", "Metro Exodus", "Metro 2033 Redux", "Hitman 3", "Hitman: World of Assassination",
           "Minecraft Dungeons", "Minecraft Dungeons: Jungle Awakens", "Stardew Valley", "Firewatch"]


def _queries():
    out = []
    for t in _CORPUS:
        out += [t, t[:-1], t + "s", t.replace("o", "0", 1), "The " + t, t.split(":")[0], t.lower().replace(" ", "")]
    return out + ["AC IV: Black Flag", "FF7", "Celest", "Forrest", "Halo MCC", "Witcher 3", "Outer World"]


def test_the_cached_ratio_and_early_exits_give_identical_results(monkeypatch):
    from gamelib.match import rules
    cands = [C(i, t, (t + " GOTY", "alternative"), year=2000 + i % 20, same=(i ^ 1,))
             for i, t in enumerate(_CORPUS)]
    queries = _queries()
    with rules.matcher_scope():  # cached matchers, as /v1/match uses them
        fast = [match_title(q, cands) for q in queries]
    assert [match_title(q, cands) for q in queries] == fast  # no scope: a fresh matcher per pair
    monkeypatch.setattr(rules, "_sorted_ratio", _sorted_ratio_reference)
    monkeypatch.setattr(rules, "_close_words", _close_words_reference)
    slow = [match_title(q, cands) for q in queries]
    assert fast == slow
    assert {r.outcome for r in fast} == {"match", "uncertain", "none"}  # the corpus reaches every outcome
    monkeypatch.undo()
    with rules.matcher_scope():
        for a in [norm(q) for q in queries[:80]]:
            for b in [norm(t) for t in _CORPUS]:
                assert rules._sorted_ratio(a, b) == _sorted_ratio_reference(a, b)
                assert rules._close_words(a, b) == _close_words_reference(a, b)


def test_matchers_are_kept_only_inside_a_scope_and_freed_after_it():
    import threading
    from gamelib.match import rules
    cands = [C(i, t) for i, t in enumerate(_CORPUS)]
    match_title("Forza Horizn 4", cands)
    assert getattr(rules._MATCHERS, "cache", None) is None  # no scope (the resolver): nothing kept
    with rules.matcher_scope():
        match_title("Forza Horizn 4", cands)
        held = len(rules._MATCHERS.cache)
        assert held > 0
        with rules.matcher_scope():  # a nested scope shares the outer one's matchers
            match_title("Halo Infinte", cands)
        assert len(rules._MATCHERS.cache) >= held
        seen = []
        other = threading.Thread(target=lambda: seen.append(getattr(rules._MATCHERS, "cache", None)))
        other.start()
        other.join()
        assert seen == [None]  # another thread never sees this scope
    assert rules._MATCHERS.cache is None


def test_a_scope_stays_bounded(monkeypatch):
    from gamelib.match import rules
    monkeypatch.setattr(rules, "_MAX_MATCHERS", 5)
    with rules.matcher_scope():
        for t in _CORPUS:
            rules._sorted_ratio("query words", norm(t))
            assert len(rules._MATCHERS.cache) <= 5
