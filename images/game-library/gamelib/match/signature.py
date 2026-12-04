"""Title signatures (pure, no I/O): a title reduced to what the matching rules compare.

A `Signature` splits a title into a `base` string and the parts that decide whether two titles can be
the same game at all: the sequel number, a release year, distinct-release markers and ambiguous
edition words. The platform phrases and purchase tiers are ported from the producer's title rules
(`wsync.owned`, `wsync.match`).

How a title is read:

- Lower-cased, then platform phrases are dropped: a parenthesised platform tag ("(Xbox One)",
  "(PC)") anywhere, and a trailing "for Windows 10", "Xbox One & Xbox Series X|S",
  "Xbox One X Enhanced", "Xbox Series X|S Optimized"; a platform name alone or mid-title stays.
- Split into segments at subtitle separators (":", " - ", an en or em dash, brackets), each
  normalised with `gamelib.normalize.norm`. Every word of `base` is a word of `norm(title)`, in
  order. Digits joined by "." or "," ("0.2", "40,000") are one value and are never a sequel number
  or a year; they stay in `base` in their normalised form ("0 2").
- The first word of the title is part of the name and is never extracted ("Ultimate Chicken Horse",
  "Golden Axe", "7 Days to Die").
- Year: the last four-digit word from 1970 to 2039, anywhere ("Space Hall (2008)", "Metro 2033").
- Edition words are peeled from the end of each segment, repeatedly:
  - a distinct-release marker or an ambiguous edition word, optionally followed by "edition" or
    "bundle", is recorded under its canonical form;
  - one or more plain tiers followed by "edition" or "bundle" are dropped. A plain tier word
    without "edition"/"bundle" after it is part of the name ("Pokémon Gold").
  - A segment left as just "the" by the peeling is dropped ("GTA IV: The Complete Edition").
- Sequel number: an arabic 1-99 (no leading zero) or a roman i-xx. First choice is the last word
  of a segment (the end of the base or before a separator), the first segment that has one; then
  the first arabic or multi-letter roman word inside a segment ("Assassin's Creed IV Black Flag").
  A single-letter roman (i, v, x) only counts as the last word of a segment ("I Am Setsuna",
  "Batman v Superman"). A number next to another number ("1 + 2", "I & II", "358/2", "X/X-2") is
  part of a name and stays in the base.
- `numeral` is the sequel number's canonical written form: the value in arabic digits ("3" for
  "3" and "III"), except a single-letter roman, which keeps its letter ("i", "v", "x"); None when
  there is no number. A single letter is often a name rather than a count ("Mega Man X" is not
  "Mega Man 10"), so it equals only the same letter.

`same_number(a, b)`: whether two signatures' sequel numbers agree. True when neither has one, or
both have the same value and neither or both are a single-letter roman of it: "Dark Souls 2" ==
"Dark Souls II", "Kingdom Hearts III" == "Kingdom Hearts 3", "Final Fantasy X" == "Final Fantasy X";
but "Final Fantasy X" != "Final Fantasy 10" and "Rocky V" != "Rocky 5". Signature equality agrees.

Canonical forms in `markers`:
    remaster       remaster, remastered, deluxe remaster(ed)
    remake         remake
    definitive     definitive
    hd             hd
    anniversary    anniversary
    directors cut  director's cut, directors cut
    enhanced       enhanced
    reloaded       reloaded
    redux          redux

Canonical forms in `ambiguous`:
    complete, ultimate, legendary, special, royal, golden   (as written)
    goty           goty, game of the year

Plain tiers (dropped before "edition"/"bundle"): standard, launch, digital, digital deluxe, deluxe,
super deluxe, gold, premium, premium plus, day one, vault, cross-gen, console, windows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from gamelib.normalize import norm


@dataclass(frozen=True)
class Signature:
    base: str
    number: int | None
    year: int | None
    markers: frozenset[str]
    ambiguous: frozenset[str]
    numeral: str | None  # the number's written form: arabic digits, or a single-letter roman's letter


# ---------------------------------------------------------------- vocabulary

_MARKER_PHRASES = {
    "remaster": "remaster", "remastered": "remaster",
    "deluxe remaster": "remaster", "deluxe remastered": "remaster",
    "remake": "remake", "definitive": "definitive", "hd": "hd", "anniversary": "anniversary",
    "directors cut": "directors cut", "enhanced": "enhanced", "reloaded": "reloaded", "redux": "redux",
}
_AMBIGUOUS_PHRASES = {
    "complete": "complete", "ultimate": "ultimate", "legendary": "legendary", "special": "special",
    "royal": "royal", "golden": "golden", "goty": "goty", "game of the year": "goty",
}
# phrase (as a tuple of normalised words) -> (field, canonical form)
_EDITION_WORDS = {tuple(p.split()): ("markers", c) for p, c in _MARKER_PHRASES.items()} | {
    tuple(p.split()): ("ambiguous", c) for p, c in _AMBIGUOUS_PHRASES.items()}
_TIERS = {tuple(p.split()) for p in (
    "standard", "launch", "digital", "digital deluxe", "deluxe", "super deluxe", "gold", "premium",
    "premium plus", "day one", "vault", "cross gen", "console", "windows")}
_TIER_END = {"edition", "bundle"}
_LONGEST = max(len(p) for p in _EDITION_WORDS.keys() | _TIERS)
# Single words that only ever name an edition: the one-word ambiguous words and plain tiers, and
# "edition"/"bundle". Words of longer phrases ("game of the year", "day one") are ordinary words alone.
EDITION_VOCABULARY = frozenset(
    p[0] for p in {tuple(a.split()) for a in _AMBIGUOUS_PHRASES} | _TIERS if len(p) == 1) | _TIER_END

ROMAN_VALUES = {r: i for i, r in enumerate(
    "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx".split(), start=1)}
_SINGLE_ROMAN = {"i", "v", "x"}
_ARABIC = re.compile(r"[1-9]\d?")
_YEAR = re.compile(r"\d{4}")
_YEARS = range(1970, 2040)

# ---------------------------------------------------------------- platform phrases (wsync.owned)

_PLATFORM_TAG = re.compile(
    r"\((?:xbox one|xbox 360|xbox series x\s*\|?\s*s|xbox series x|windows|pc|xbox|ios|android)\)")
_PLATFORM_SUFFIX = re.compile(r"(?:\s+(?:for|on)\s+(?:windows(?:\s*10)?|xbox one|xbox series x\s*\|?\s*s)"
                              r"|\s+xbox series x\s*\|\s*s)\s*$")
_PLAT = r"(?:xbox series x\s*\|\s*s|xbox series x|xbox one)"
# needs a title before it: a title that is only a platform name keeps it
_BARE_PLATFORM = re.compile(rf"(?<=\S)\s+(?:(?:for|on)\s+)?{_PLAT}(?:\s+and\s+{_PLAT})*\s*$")
# store badges (wsync.match noise phrases); "enhanced" here is not the Enhanced Edition marker
_BADGE = re.compile(r"(?<=\S)(?:\s+[-–—]\s+|\s*:\s*|\s+)"
                    r"(?:xbox one x enhanced|xbox series x\s*\|\s*s optimized)\s*$")
_TRAILING_SEP = " -–—:："

_SEPARATOR = re.compile(r"\s+-\s+|\s*[:：–—]\s*|[()\[\]{}]")
_JOINED_DIGITS = re.compile(r"\d+(?:[.,]\d+)+")


@dataclass
class _Word:
    text: str
    fixed: bool = False  # part of the name: never extracted


def _strip_platform(t: str) -> str:
    t = _BADGE.sub("", t)
    t = _PLATFORM_TAG.sub(" ", t).strip()
    t = _PLATFORM_SUFFIX.sub("", _BARE_PLATFORM.sub("", t))
    return t.rstrip(_TRAILING_SEP)


def _words(segment: str) -> list[_Word]:
    out: list[_Word] = []
    pos = 0
    for m in _JOINED_DIGITS.finditer(segment):
        out += [_Word(w) for w in norm(segment[pos:m.start()]).split()]
        out += [_Word(w, fixed=True) for w in norm(m.group()).split()]
        pos = m.end()
    out += [_Word(w) for w in norm(segment[pos:]).split()]
    return out


def _segments(title: str) -> list[list[_Word]]:
    t = re.sub(r"[™®©]", "", title).lower().replace("&", " and ")
    segs = [s for s in (_words(p) for p in _SEPARATOR.split(_strip_platform(t))) if s]
    if segs:
        segs[0][0].fixed = True
    return segs


def _tail(seg: list[_Word], end: int, vocab) -> int:
    """Length of the longest phrase from `vocab` that ends at `end` and has no fixed word; 0 if none."""
    for n in range(min(_LONGEST, end), 0, -1):
        words = seg[end - n:end]
        if not any(w.fixed for w in words) and tuple(w.text for w in words) in vocab:
            return n
    return 0


def _peel(seg: list[_Word], found: dict[str, set[str]]) -> list[_Word]:
    end = len(seg)
    while end:
        last = seg[end - 1]
        if last.text in _TIER_END and not last.fixed:
            k = end - 1
            while n := _tail(seg, k, _TIERS):
                k -= n
            if k < end - 1:
                end = k
                continue
            if n := _tail(seg, end - 1, _EDITION_WORDS):
                field, canon = _EDITION_WORDS[tuple(w.text for w in seg[end - 1 - n:end - 1])]
                found[field].add(canon)
                end -= 1 + n
                continue
            break
        if n := _tail(seg, end, _EDITION_WORDS):
            field, canon = _EDITION_WORDS[tuple(w.text for w in seg[end - n:end])]
            found[field].add(canon)
            end -= n
            continue
        break
    rest = seg[:end]
    if end < len(seg) and len(rest) == 1 and rest[0].text == "the" and not rest[0].fixed:
        return []
    return rest


def _take_year(segs: list[list[_Word]]) -> int | None:
    for seg in reversed(segs):
        for i in range(len(seg) - 1, -1, -1):
            w = seg[i]
            if not w.fixed and _YEAR.fullmatch(w.text) and int(w.text) in _YEARS:
                del seg[i]
                return int(w.text)
    return None


def _numeric(seg: list[_Word], i: int) -> bool:
    return 0 <= i < len(seg) and (seg[i].text.isdigit() or seg[i].text in ROMAN_VALUES)


def _next_to_a_number(seg: list[_Word], i: int) -> bool:
    def word(j):
        return seg[j].text if 0 <= j < len(seg) else None
    return (_numeric(seg, i - 1) or _numeric(seg, i + 1)
            or (word(i - 1) == "and" and _numeric(seg, i - 2))
            or (word(i + 1) == "and" and _numeric(seg, i + 2)))


def _value(seg: list[_Word], i: int, single_roman: bool) -> tuple[int, str] | None:
    """(value, numeral) of the word at `i` when it can be the sequel number."""
    w = seg[i]
    if w.fixed or _next_to_a_number(seg, i):
        return None
    if _ARABIC.fullmatch(w.text):
        return int(w.text), w.text
    if w.text in _SINGLE_ROMAN:
        return (ROMAN_VALUES[w.text], w.text) if single_roman else None
    if w.text in ROMAN_VALUES:
        return ROMAN_VALUES[w.text], str(ROMAN_VALUES[w.text])
    return None


def _take_number(segs: list[list[_Word]]) -> tuple[int, str] | tuple[None, None]:
    for seg in segs:  # the end of a segment
        if (v := _value(seg, len(seg) - 1, single_roman=True)) is not None:
            del seg[-1]
            return v
    for seg in segs:  # inside a segment
        for i in range(len(seg) - 1):
            if (v := _value(seg, i, single_roman=False)) is not None:
                del seg[i]
                return v
    return None, None


def signature(title: str) -> Signature:
    segs = _segments(title)
    year = _take_year(segs)
    found: dict[str, set[str]] = {"markers": set(), "ambiguous": set()}
    segs = [s for s in (_peel(seg, found) for seg in segs) if s]
    number, numeral = _take_number(segs)
    base = " ".join(w.text for seg in segs for w in seg)
    return Signature(base=base, number=number, year=year, markers=frozenset(found["markers"]),
                     ambiguous=frozenset(found["ambiguous"]), numeral=numeral)


def same_number(a: Signature, b: Signature) -> bool:
    """Whether the sequel numbers agree: the same value, and a single-letter roman only with itself."""
    return a.number == b.number and a.numeral == b.numeral


def initials(base: str, n: int) -> str:
    """The first letters of the first `n` words of `base`; "" when it has fewer than `n` words."""
    words = base.split()
    if n < 1 or len(words) < n:
        return ""
    return "".join(w[0] for w in words[:n])
