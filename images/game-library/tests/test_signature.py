import pytest

from gamelib.match.signature import Signature, initials, same_number, signature

E = frozenset()


def S(base, number=None, year=None, markers=(), ambiguous=(), numeral=None):
    if numeral is None and number is not None:
        numeral = str(number)
    return Signature(base=base, number=number, year=year, markers=frozenset(markers),
                     ambiguous=frozenset(ambiguous), numeral=numeral)


@pytest.mark.parametrize("title, want", [
    # the brief's table
    ("Dark Souls III", S("dark souls", 3)),
    ("Dark Souls 3", S("dark souls", 3)),
    ("Final Fantasy VII", S("final fantasy", 7)),
    ("Final Fantasy VIII", S("final fantasy", 8)),
    ("Assassin's Creed IV: Black Flag", S("assassins creed black flag", 4)),
    ("AC IV: Black Flag", S("ac black flag", 4)),
    ("The Witcher 3: Wild Hunt – Complete Edition", S("the witcher wild hunt", 3, ambiguous={"complete"})),
    ("Assassin's Creed Rogue Remastered", S("assassins creed rogue", markers={"remaster"})),
    ("Space Hall (2008)", S("space hall", year=2008)),
    ("NBA 2K21 Mamba Forever Edition", S("nba 2k21 mamba forever edition")),
    ("Pokémon Red", S("pokemon red")),
    ("Pokemon Red", S("pokemon red")),
    ("Track Master 7 Deluxe Edition", S("track master", 7)),
    ("Track Master 7", S("track master", 7)),
    ("Track Master 7 Ultimate Edition", S("track master", 7, ambiguous={"ultimate"})),
    ("Ōkami HD", S("okami", markers={"hd"})),
    ("Halo: The Master Chief Collection", S("halo the master chief collection")),
    ("Resident Evil 4 (2023)", S("resident evil", 4, 2023)),
    # numbers inside names (dispatch notes)
    ("Persona 4 Golden", S("persona", 4, ambiguous={"golden"})),
    ("Halo 5: Guardians", S("halo guardians", 5)),
    ("Fallout 76", S("fallout", 76)),
    ("Left 4 Dead 2", S("left 4 dead", 2)),
    ("Forza Horizon 5", S("forza horizon", 5)),
    ("Sea of Thieves", S("sea of thieves")),
    ("7 Days to Die", S("7 days to die")),
    ("Monster Hunter World", S("monster hunter world")),
    ("Ys VIII: Lacrimosa of Dana", S("ys lacrimosa of dana", 8)),
    ("NieR:Automata", S("nier automata")),
    ("Final Fantasy VII Remake", S("final fantasy", 7, markers={"remake"})),
    ("Kingdom Hearts III", S("kingdom hearts", 3)),
    ("Kingdom Hearts 0.2", S("kingdom hearts 0 2")),
    # single-letter romans count only at the end of the base or before a separator
    ("I Am Setsuna", S("i am setsuna")),
    ("Batman v Superman", S("batman v superman")),
    ("Grand Theft Auto V", S("grand theft auto", 5, numeral="v")),
    ("Grand Theft Auto V: Premium Edition", S("grand theft auto", 5, numeral="v")),
    ("Star Wars Episode I: The Phantom Menace", S("star wars episode the phantom menace", 1, numeral="i")),
    ("Mega Man X Legacy Collection", S("mega man x legacy collection")),
    # multi-letter romans and arabic numbers count mid-title too (Store titles drop the colon)
    ("Assassin's Creed IV Black Flag", S("assassins creed black flag", 4)),
    ("Dying Light 2 Stay Human", S("dying light stay human", 2)),
    # numbers that are not sequel numbers
    ("GoldenEye 007", S("goldeneye 007")),
    ("Battlefield 2042", S("battlefield 2042")),
    ("Cyberpunk 2077", S("cyberpunk 2077")),
    ("Warhammer 40,000: Space Marine 2", S("warhammer 40 000 space marine", 2)),
    ("Tony Hawk's Pro Skater 1 + 2", S("tony hawks pro skater 1 2")),
    ("Shenmue I & II", S("shenmue i and ii")),
    ("Final Fantasy X/X-2 HD Remaster", S("final fantasy x x 2", markers={"hd", "remaster"})),
    ("Kingdom Hearts 358/2 Days", S("kingdom hearts 358 2 days")),
    ("1979 Revolution: Black Friday", S("1979 revolution black friday")),
    # years
    ("Metro 2033 Redux", S("metro", year=2033, markers={"redux"})),
    ("Doom (1993)", S("doom", year=1993)),
    # markers, ambiguous words and their canonical forms
    ("Death Stranding Director's Cut", S("death stranding", markers={"directors cut"})),
    ("Death Stranding Directors Cut", S("death stranding", markers={"directors cut"})),
    ("Dark Souls: Remastered", S("dark souls", markers={"remaster"})),
    ("Example Saga Deluxe Remaster", S("example saga", markers={"remaster"})),
    ("Age of Empires II: Definitive Edition", S("age of empires", 2, markers={"definitive"})),
    ("Halo: Combat Evolved Anniversary", S("halo combat evolved", markers={"anniversary"})),
    ("Example Quest Enhanced Edition", S("example quest", markers={"enhanced"})),
    ("Moon Tower 2: Stay Brave - Reloaded Edition", S("moon tower stay brave", 2, markers={"reloaded"})),
    ("Example Saga Game of the Year Edition", S("example saga", ambiguous={"goty"})),
    ("Example Saga GOTY Edition", S("example saga", ambiguous={"goty"})),
    ("Mass Effect Legendary Edition", S("mass effect", ambiguous={"legendary"})),
    ("The Elder Scrolls V: Skyrim Special Edition", S("the elder scrolls skyrim", 5, ambiguous={"special"}, numeral="v")),
    ("Persona 5 Royal", S("persona", 5, ambiguous={"royal"})),
    ("Grand Theft Auto IV: The Complete Edition", S("grand theft auto", 4, ambiguous={"complete"})),
    # plain tiers are dropped only before "edition"/"bundle"; a bare tier word is part of the name
    ("Pokémon Gold", S("pokemon gold")),
    ("Track Master 7 - Gold Edition", S("track master", 7)),
    ("Example Quest Digital Deluxe Edition", S("example quest")),
    ("Example Quest Super Deluxe Edition", S("example quest")),
    ("Example Quest Standard Edition", S("example quest")),
    ("Example Quest Day One Edition", S("example quest")),
    ("Example Strike: Cold Front - Cross-Gen Bundle", S("example strike cold front")),
    ("Example Strike®: Modern Clash® II - Vault Edition", S("example strike modern clash", 2)),
    ("Silent Cottage: Console Edition", S("silent cottage")),
    ("Example Quest Remastered Deluxe Edition", S("example quest", markers={"remaster"})),
    # a word that starts the title is the name, never an edition word
    ("Ultimate Chicken Horse", S("ultimate chicken horse")),
    ("Golden Axe", S("golden axe")),
    ("Remastered", S("remastered")),
    # platform phrases
    ("Example Ball® 21 Xbox Series X | S", S("example ball", 21)),
    ("Example Ball 22 Xbox One & Xbox Series X|S", S("example ball", 22)),
    ("Example for Windows 10", S("example")),
    ("Example Quest Premium Edition - Xbox One", S("example quest")),
    ("Example Quest (Xbox One)", S("example quest")),
    ("Example Quest (PC)", S("example quest")),
    ("Example Quest Xbox One X Enhanced", S("example quest")),
    ("Example Quest Xbox Series X|S Optimized", S("example quest")),
    ("Xbox One Racer 2", S("xbox one racer", 2)),
    ("Xbox One", S("xbox one")),
    # empty and degenerate input
    ("", S("")),
    ("™", S("")),
])
def test_signature(title, want):
    assert signature(title) == want


@pytest.mark.parametrize("a, b", [
    ("Dark Souls III", "Dark Souls 3"),
    ("Pokémon Red", "Pokemon Red"),
    ("Track Master 7 Deluxe Edition", "Track Master 7"),
    ("Assassin’s Creed® IV: Black Flag™", "Assassin's Creed IV Black Flag"),
    ("Example Saga Remastered", "Example Saga Remaster"),
])
def test_same_signature(a, b):
    assert signature(a) == signature(b)


@pytest.mark.parametrize("a, b", [
    ("Dark Souls II", "Dark Souls III"),
    ("Final Fantasy X", "Final Fantasy 10"),
    ("Mega Man X", "Mega Man 10"),
    ("Final Fantasy VII", "Final Fantasy VIII"),
    ("Track Master 7 Ultimate Edition", "Track Master 7"),
    ("Space Hall (2008)", "Space Hall"),
    ("Assassin's Creed Rogue Remastered", "Assassin's Creed Rogue"),
    ("Harbor Boss II: Definitive Edition", "Harbor Boss II"),
    ("Quartz Vale 5: Wardens", "Quartz Vale"),
])
def test_different_signature(a, b):
    assert signature(a) != signature(b)


@pytest.mark.parametrize("a, b, want", [
    ("Mega Man X", "Mega Man 10", False),
    ("Final Fantasy X", "Final Fantasy X", True),
    ("Final Fantasy X", "Final Fantasy 10", False),
    ("Dark Souls 2", "Dark Souls II", True),
    ("Kingdom Hearts III", "Kingdom Hearts 3", True),
    ("Rocky V", "Rocky 5", False),
    ("Final Fantasy VII", "Final Fantasy VIII", False),
    ("Sea of Thieves", "Sea of Thieves", True),
    ("Dark Souls", "Dark Souls III", False),
])
def test_same_number(a, b, want):
    assert same_number(signature(a), signature(b)) is want
    assert same_number(signature(b), signature(a)) is want


def test_a_single_letter_roman_keeps_its_written_form():
    assert signature("Mega Man X").numeral == "x"
    assert signature("Mega Man 10").numeral == "10"
    assert signature("Dark Souls III").numeral == signature("Dark Souls 3").numeral == "3"
    assert signature("Sea of Thieves").numeral is None
    assert signature("Mega Man X") != signature("Mega Man 10")


def test_signature_is_frozen_and_hashable():
    s = signature("Dark Souls III")
    with pytest.raises(AttributeError):
        s.number = 2
    assert {s: 1}[signature("Dark Souls 3")] == 1


@pytest.mark.parametrize("base, n, want", [
    ("assassins creed black flag", 2, "ac"),
    ("assassins creed black flag", 4, "acbf"),
    ("grand theft auto", 3, "gta"),
    ("halo", 2, ""),
    ("halo", 0, ""),
    ("", 1, ""),
])
def test_initials(base, n, want):
    assert initials(base, n) == want
