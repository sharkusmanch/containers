"""Title matching rules (pure, no I/O): is a query title one of the candidate games?

`match_title(query, candidates)` compares the query's `Signature` with the signature of every title of
every candidate (its name and each of its aliases) and answers `match` (one game), `uncertain` (a human
decides) or `none`. A confident wrong match is the outcome to avoid: whenever a rule cannot tell, the
answer is `uncertain`.

Gates, for each (query, title) pair:

- Sequel numbers must agree (`same_number`) when either side has one; otherwise the pair is out.
- Years: both present and different, the pair is out. One side only: the pair can at most be
  uncertain, unless the query has the year and the candidate's `release_year` equals it.
- Distinct-release markers must be equal sets; otherwise the pair is out, and the candidate is listed
  under `related` when the bases are equal ("Assassin's Creed Rogue" against its remaster). A
  candidate whose *name* carries a marker the query lacks is out whatever its aliases say, so an
  alternative name of a remaster never makes it its original. Likewise an alias carrying a marker
  its game's name lacks is ignored ("Dark Souls Remastered" on "Dark Souls").
- Ambiguous edition words that differ: only the edition-subset rule can make such a pair a match.

Rules, in order; the first rule that any candidate reaches decides, and lower rules are not consulted:

1. `exact-alias`: equal signatures (base, number, year, markers, ambiguous words). Confidence 0.95
   for a title of kind `name` or `source`, 0.90 for the other kinds.
2. `acronym`: the query base's first word is the initials of the title base's first n >= 2 words and
   the remaining words are equal ("ac black flag" → "assassins creed black flag"), and something
   besides the initials is left to compare: a remaining word or a sequel number ("AC" alone could be
   Assassin's Creed or Armored Core). Confidence 0.88.
3. `edition-subset`: one base's words are a strict subset of the other's, or the bases have the same
   words and only the ambiguous edition words differ. Confidence 0.80. A match only when it reaches
   two or more candidate games and all of them are verified to be one identity (each in the other's
   `same_identity`): the query title then names that identity, whichever of its editions it spells.
   A single game reached this way is uncertain, whatever its `same_identity` holds: "Mass Effect"
   reaching only "Mass Effect: Andromeda Deluxe Edition" (an edition of Andromeda) proves nothing.
   Identity says the candidates are one game, not that the query names it, so a match also needs the
   two bases to have the same words, differing only in the ambiguous words the signature peeled
   (ruling I7): "Persona 4" against "Persona 4 Golden" and its edition. Every word left in a base is
   a name word, so a strict subset, either way, is at most uncertain: "Doom" never reaches "DOOM
   Eternal", "Halo 3" never "Halo 3: ODST", "Thief" never "Thief Gold", "Mortal Kombat 3" never
   "Ultimate Mortal Kombat 3", "Pikmin 3" never "Pikmin 3 Deluxe".
   Costs of I7: a subtitle that is part of the game's own name is never folded ("The Witcher 3"
   against the "The Witcher 3: Wild Hunt" family is uncertain; an alias "The Witcher 3" on the game
   makes it exact); nor is an edition word the signature leaves in the base because no "edition"
   follows it ("Space Hall" against "Space Hall Deluxe", "Dark Souls 3" against "Dark Souls III:
   Deluxe"); nor an edition with its own subtitle ("Dark Souls III: The Fire Fades Edition"). These
   go to review, or match through an alias.
4. `scored`: `difflib` ratio of the token-sorted bases; a match at >= ACCEPT with a MARGIN over the
   best other game, uncertain at >= UNCERTAIN, none below. Pairs related by rule 3 never get here.
   A match also needs the words only one side has to be near-identical (ratio >= ACCEPT between
   them): "The Outer Worlds" and "The Outer Wilds" score 0.90 as whole titles and stay uncertain.

A rule that reaches two games which are not one identity is uncertain (rule 6 of the brief). For
`exact-alias` only, the numeral style breaks that tie (ruling I3): "Modern Warfare 2" (2009) and
"Modern Warfare II" (2022) have equal signatures, so when exactly one of the games is reached by a
title that writes its sequel number in the query's style (both arabic or both roman), that game is
the match. Every exact hit in the query's style counts as a rival, even one held back by a year
(ruling I5), and the game that wins must be reached by a confirmed hit.
"""

from __future__ import annotations

import difflib
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Sequence

from gamelib.match.signature import ROMAN_VALUES, Signature, initials, same_number, signature
from gamelib.normalize import norm

ACCEPT = 0.90
MARGIN = 0.05
UNCERTAIN = 0.75

_EXACT, _ACRONYM, _SUBSET, _SCORED = range(4)
_RULE = ("exact-alias", "acronym", "edition-subset", "scored")
_EXACT_CONFIDENCE = {"name": 0.95, "source": 0.95}  # other kinds: 0.90
_ACRONYM_CONFIDENCE = 0.88
_SUBSET_CONFIDENCE = 0.80
_MAX_LISTED = 5

_ROMAN_OF = {value: roman for roman, value in ROMAN_VALUES.items()}


@dataclass(frozen=True)
class Candidate:
    game_id: int
    name: str
    aliases: tuple[tuple[str, str], ...]  # (alias_norm, kind)
    release_year: int | None
    same_identity: frozenset[int]  # itself, its version_parent family and its parent_game


@dataclass(frozen=True)
class MatchResult:
    outcome: str  # match, uncertain, none
    game_id: int | None
    confidence: float | None
    rule: str | None
    candidates: tuple[dict, ...]
    related: tuple[int, ...]


@dataclass(frozen=True)
class _Hit:
    """The best thing one (query, title) pair reached."""
    level: int
    confidence: float
    capped: bool  # at most uncertain
    same_style: bool = False  # exact-alias: the title writes its sequel number as the query does
    distance: tuple[int, int] = (0, 0)  # edition-subset: words that differ, ambiguous words that differ
    words: int = 0  # words in the title's base

    def key(self):
        return (self.level, self.capped, -self.confidence, self.distance, self.words)


def _style(text: str, sig: Signature) -> str | None:
    """How `text` writes its sequel number: "arabic", "roman", or None (no number, or unclear)."""
    if sig.number is None:
        return None
    if not sig.numeral.isdigit():
        return "roman"  # a single-letter roman keeps its letter
    words = set(norm(text).split())
    arabic, roman = sig.numeral in words, _ROMAN_OF.get(sig.number) in words
    if arabic != roman:
        return "arabic" if arabic else "roman"
    return None


def _acronym(q: Signature, t: Signature) -> bool:
    qw, tw = q.base.split(), t.base.split()
    rest = qw[1:]
    if not rest and q.number is None:
        return False
    return any(initials(t.base, n) == qw[0] and tw[n:] == rest for n in range(2, len(tw) + 1))


_MATCHERS = threading.local()  # per thread: set_seq1 mutates a matcher
_MAX_MATCHERS = 16384  # per scope; a matcher is about 2.6 KB


@contextmanager
def matcher_scope():
    """Within this block (on this thread), each title's SequenceMatcher is built once and reused for every
    query; it is freed when the outermost block ends. Outside any block nothing is cached, so a long-lived
    thread such as the resolver holds no matchers. Wrap one `/v1/match` request or batch in it."""
    outer = getattr(_MATCHERS, "cache", None) is not None
    if not outer:
        _MATCHERS.cache = {}
    try:
        yield
    finally:
        if not outer:
            _MATCHERS.cache = None


def _matcher(seq2: str) -> difflib.SequenceMatcher:
    """A SequenceMatcher with `seq2` fixed: analysing seq2 is the costly part, and inside a `matcher_scope` a
    title is compared with every query of the batch. `set_seq1` then gives exactly
    `SequenceMatcher(None, seq1, seq2)`."""
    cache = getattr(_MATCHERS, "cache", None)
    if cache is None:
        return difflib.SequenceMatcher(None, "", seq2)
    if len(cache) >= _MAX_MATCHERS:
        cache.clear()
    m = cache.get(seq2)
    if m is None:
        m = cache[seq2] = difflib.SequenceMatcher(None, "", seq2)
    return m


def _sorted_ratio(a: str, b: str) -> float:
    m = _matcher(" ".join(sorted(b.split())))
    m.set_seq1(" ".join(sorted(a.split())))
    return m.ratio()


def _close_words(a: str, b: str) -> bool:
    """Whether the words only one side has are themselves near-identical (a typo or a plural).

    The whole-title ratio hides a changed word in a long shared title: "the outer worlds" against
    "the outer wilds" scores 0.90, but "worlds" against "wilds" is 0.73. "celest" against "celeste"
    (0.92) and "forrest" against "forest" (0.92) pass.
    """
    aw, bw = a.split(), b.split()
    only_a = "".join(w for w in aw if w not in bw)
    only_b = "".join(w for w in bw if w not in aw)
    if not (only_a or only_b):
        return True
    # ratio() <= quick_ratio() <= real_quick_ratio(): the cheap upper bounds decide every pair they rule out.
    # real_quick_ratio() is 2 * min(len) / (sum of lens), computed here before building a matcher.
    la, lb = len(only_a), len(only_b)
    if 2.0 * min(la, lb) / (la + lb) < ACCEPT:
        return False
    m = difflib.SequenceMatcher(None, only_a, only_b)
    return m.quick_ratio() >= ACCEPT and m.ratio() >= ACCEPT


def _compare(q: Signature, q_style: str | None, t: Signature, text: str, kind: str,
             cand: Candidate) -> tuple[_Hit | None, bool]:
    """(the hit, or None when a gate keeps the pair out; whether the pair makes the candidate related)."""
    if not same_number(q, t):
        return None, False
    if q.year is not None and t.year is not None and q.year != t.year:
        return None, False
    if q.markers != t.markers:
        return None, bool(q.base) and q.base == t.base
    capped = q.year != t.year and not (t.year is None and cand.release_year == q.year)
    qw, tw = set(q.base.split()), set(t.base.split())
    if not qw or not tw:
        return None, False
    same_ambiguous = q.ambiguous == t.ambiguous
    if q.base == t.base and same_ambiguous:
        return _Hit(_EXACT, _EXACT_CONFIDENCE.get(kind, 0.90), capped,
                    same_style=q_style is not None and q_style == _style(text, t), words=len(tw)), False
    if _acronym(q, t):
        return _Hit(_ACRONYM, _ACRONYM_CONFIDENCE, capped or not same_ambiguous, words=len(tw)), False
    if qw < tw or tw < qw or (qw == tw and not same_ambiguous):
        # ruling I7: only the peeled ambiguous words may differ; a word left in a base is a name word
        return _Hit(_SUBSET, _SUBSET_CONFIDENCE, capped or qw != tw,
                    distance=(len(qw ^ tw), len(q.ambiguous ^ t.ambiguous)), words=len(tw)), False
    return _Hit(_SCORED, round(_sorted_ratio(q.base, t.base), 3),
                capped or not same_ambiguous or not _close_words(q.base, t.base), words=len(tw)), False


def _linked(a: Candidate, b: Candidate) -> bool:
    return a.game_id == b.game_id or (a.game_id in b.same_identity and b.game_id in a.same_identity)


def _one_game(cands: Sequence[Candidate]) -> bool:
    return all(_linked(a, b) for i, a in enumerate(cands) for b in cands[i + 1:])


def match_title(query: str, candidates: Sequence[Candidate]) -> MatchResult:
    q = signature(query)
    q_style = _style(query, q)
    # (candidate, its best hit, its best exact hit in the query's numeral style, capped or not)
    best: list[tuple[Candidate, _Hit, _Hit | None]] = []
    related: list[int] = []
    for cand in candidates:
        name_sig = signature(cand.name)
        titles = [(cand.name, "name", name_sig)]
        if not name_sig.markers - q.markers:  # a marker on the name keeps the candidate out (only "related")
            for text, kind in cand.aliases:
                t = signature(text)
                # an alias may not add a marker its game's name lacks: "Dark Souls Remastered" on "Dark Souls"
                if not t.markers - name_sig.markers:
                    titles.append((text, kind, t))
        hits, is_related = [], False
        for text, kind, t in titles:
            hit, rel = _compare(q, q_style, t, text, kind, cand)
            is_related |= rel
            if hit is not None:
                hits.append(hit)
        if hits:
            styled = [h for h in hits if h.level == _EXACT and h.same_style]
            best.append((cand, min(hits, key=_Hit.key), min(styled, key=_Hit.key) if styled else None))
        elif is_related and cand.game_id not in related:
            related.append(cand.game_id)

    listed = _listing(best)
    level = min((h.level for _, h, _ in best), default=None)
    if level is None:
        return MatchResult("none", None, None, None, listed, tuple(related))
    reached = [(c, h, s) for c, h, s in best if h.level == level]
    if level == _SCORED:
        return _scored(reached, listed, tuple(related))

    def decide(pool):
        open_ = [(c, h) for c, h, _ in pool if not h.capped]
        if not _one_game([c for c, _, _ in pool]) or not open_:
            return None
        if level == _SUBSET and len({c.game_id for c, _, _ in pool}) < 2:
            return None
        return min(open_, key=lambda ch: (ch[1].key(), ch[0].game_id))

    chosen = decide(reached)
    if chosen is None and level == _EXACT and not _one_game([c for c, _, _ in reached]):
        # Rulings I3 and I5: the games reached in the query's numeral style, by any exact hit, capped
        # or not ("Space Hall 2 (2008)" is a rival of "Space Hall 2"); a match only when they are one
        # game and its hit is confirmed. Known limitation: when only one of two such games is a
        # candidate ("Modern Warfare 2" asked with only "Modern Warfare II" present), that one matches
        # whatever the style.
        chosen = decide([(c, s, None) for c, _, s in reached if s is not None])
    if chosen is None:
        return MatchResult("uncertain", None, max(h.confidence for _, h, _ in reached), _RULE[level],
                           listed, tuple(related))
    cand, hit = chosen
    return MatchResult("match", cand.game_id, hit.confidence, _RULE[level],
                       _listing(best, first=cand.game_id), tuple(related))


def _scored(reached, listed, related) -> MatchResult:
    cand, hit, _ = min(reached, key=lambda r: (-r[1].confidence, r[1].capped, r[1].words, r[0].game_id))
    rival = max((h.confidence for c, h, _ in reached if not _linked(c, cand)), default=0.0)
    if hit.confidence >= ACCEPT and not hit.capped and hit.confidence - rival >= MARGIN - 1e-9:
        return MatchResult("match", cand.game_id, hit.confidence, "scored", listed, related)
    if hit.confidence >= UNCERTAIN:
        return MatchResult("uncertain", None, hit.confidence, "scored", listed, related)
    return MatchResult("none", None, None, None, listed, related)


def _listing(best, first: int | None = None) -> tuple[dict, ...]:
    """Up to five candidates, one per game: the matched game first, then in rule order, best first.

    Confidences of different rules are labels, not one scale (a scored 0.97 is weaker evidence than
    an exact alias at 0.95), so the rule orders the list before the confidence does.
    """
    seen: dict[int, tuple[Candidate, _Hit]] = {}
    for cand, hit, _ in sorted(best, key=lambda r: (r[1].key(), r[0].game_id)):
        seen.setdefault(cand.game_id, (cand, hit))
    rows = sorted(seen.values(), key=lambda ch: (ch[0].game_id != first, ch[1].key(), ch[0].game_id))
    return tuple({"game_id": c.game_id, "name": c.name, "confidence": h.confidence, "rule": _RULE[h.level]}
                 for c, h in rows[:_MAX_LISTED])
