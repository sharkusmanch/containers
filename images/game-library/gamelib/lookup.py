"""The local game index behind `/v1/match` and `/v1/games` (spec "Consumer interface", "Title matching rules").
Reads the database only: nothing here calls IGDB.

**The index** (`build_index`) holds the games that active entries of the given sources attach to
(`titles.ATTACHED`), never a stub or an orphaned provisional game:

- kind `game` (the default): games of entries whose effective kind is `game` (`resolve.EFFECTIVE_KIND`), and
  the game children of such entries' resolved bundles, as `/v1/titles` lists them;
- kind `dlc` (only when asked for): DLC-type games and DLC-only bundles an attached entry counts towards, as
  `answers` counts it. Apps, demos and a producer-labelled `dlc` entry on its provisional game are never indexed.

Each indexed game's `same_identity` family members known locally are candidates as well. They carry no entry
of their own, but they let the edition rules see a linked family (`rules.match_title` folds an edition only
with two linked candidates).

**Matching** (`match`) runs `rules.match_title` over those candidates and adds one tie-break: a provisional
game whose entry is in `needs_review` ranks below a resolved IGDB game of the same title. When the rule's
uncertain result is a tie of exactly that pair (the provisional title is an exact alias of the IGDB game, and an
entry attaches to the IGDB game: a bare family member does not count), the IGDB game wins if `match_title`
matches it once the provisional game is left out, and the review entry's provisional game is carried along
(`Found.via_review`, ruling I14) so its copies are not lost. Any other tie stays uncertain. `match_spellings`
adds a caller's own spellings of one title (POST `/v1/match` aliases); spellings that agree give the strongest
rule, then the highest confidence.

**Answers** (`answer`), for a match (ruling I13, editions fold upwards only):

- the matched game's own copies and wishlist entries, and those of its editions (games whose `version_parent`
  is the matched game) count: an edition owned answers for its base;
- every other game that is one identity with it (each in the other's `same_identity`: its base, sibling
  editions; never a DLC and its base) is listed with `via_edition` = that game's id but counts for nothing;
  `edition_owned` says whether any `via_edition` copy is owned ("you own another edition");
- the provisional game of a review entry the tie-break passed over is listed with `via_review` and counts.

Without a match the verdict is `uncertain` or `none`, nothing is owned, and `related` lists the games the
query reached only through a distinct-release marker ("Assassin's Creed Rogue" against its remaster).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass, replace

from .answers import VERDICTS, GameAnswer, answer_for
from .games import BUNDLE_LINKS, DLC_SQL, candidates, game_child_sql
from .match.rules import Candidate, MatchResult, match_title
from .normalize import norm
from .resolve import DLC_ONLY_BUNDLE, EFFECTIVE_KIND
from .titles import ACTIVE, ATTACHED, ENTRY_FROM

KINDS = ("game", "dlc")
_RULE_ORDER = {"exact-alias": 0, "acronym": 1, "edition-subset": 2, "scored": 3}
DISAGREE = "aliases-disagree"  # the rule reported when a caller's spellings match different games

_IN_SOURCES = "e.source_id IN (SELECT value FROM json_each(?))"


def _not_stub(alias: str) -> str:
    return f"NOT ({alias}.name = '' AND {alias}.igdb_id IS NOT NULL)"


def _kind_sql(kinds: Collection[str]) -> str:
    parts = []
    if "game" in kinds:
        parts.append(f"{EFFECTIVE_KIND} = 'game'")
    if "dlc" in kinds:
        parts.append(f"g.game_type IN ({DLC_SQL}) OR ({DLC_ONLY_BUNDLE})")
    return "(" + " OR ".join(f"({p})" for p in parts) + ")"


def indexed_game_ids(conn: sqlite3.Connection, sources: Collection[str],
                     kinds: Collection[str] = ("game",)) -> set[int]:
    """The games active entries of `sources` attach to (see the module docstring)."""
    src = json.dumps(sorted(sources))
    ids = {r[0] for r in conn.execute(
        f"SELECT DISTINCT g.id {ENTRY_FROM} WHERE {ACTIVE} AND {_IN_SOURCES} AND {ATTACHED} AND g.id IS NOT NULL "
        f"AND {_not_stub('g')} AND {_kind_sql(kinds)}", (src,))}
    if "game" in kinds:
        ids |= {r[0] for r in conn.execute(
            f"SELECT DISTINCT ch.id {ENTRY_FROM} JOIN relation b ON b.game_id = r.game_id AND b.kind IN {BUNDLE_LINKS} "
            f"JOIN game ch ON ch.id = b.other_id WHERE {ACTIVE} AND {_IN_SOURCES} AND r.state = 'resolved' "
            f"AND {EFFECTIVE_KIND} = 'game' AND {game_child_sql('ch')} AND {_not_stub('ch')}", (src,))}
    return ids


@dataclass(frozen=True)
class Index:
    candidates: tuple[Candidate, ...]
    by_id: dict[int, Candidate]
    held: frozenset[int]  # games an entry attaches to (the rest are family members)
    igdb_ids: dict[int, int | None]  # candidate game id -> its IGDB id (None for a provisional game)
    in_review: frozenset[int]  # provisional games of entries in needs_review


def build_index(conn: sqlite3.Connection, sources: Collection[str], kinds: Collection[str] = ("game",)) -> Index:
    held = indexed_game_ids(conn, sources, kinds)
    first = candidates(conn, game_ids=held)
    family = set().union(*(c.same_identity for c in first)) - held
    cands = candidates(conn, game_ids=held | family) if family else first
    ids = json.dumps(sorted(c.game_id for c in cands))
    igdb_ids = {r[0]: r[1] for r in conn.execute(
        "SELECT id, igdb_id FROM game WHERE id IN (SELECT value FROM json_each(?))", (ids,))}
    in_review = frozenset(r[0] for r in conn.execute(
        f"SELECT g.id {ENTRY_FROM} WHERE {ACTIVE} AND {_IN_SOURCES} AND r.state = 'needs_review' "
        "AND g.provisional_source = e.source_id AND g.provisional_key = e.source_key",
        (json.dumps(sorted(sources)),)))
    return Index(tuple(cands), {c.game_id: c for c in cands}, frozenset(held), igdb_ids, in_review)


def _linked(index: Index, a: int, b: int) -> bool:
    ca, cb = index.by_id.get(a), index.by_id.get(b)
    if a == b:
        return True
    return ca is not None and cb is not None and a in cb.same_identity and b in ca.same_identity


def _merged(*listings: Sequence[dict], first: int | None = None) -> tuple[dict, ...]:
    """Candidate listings joined, one row per game, in order (`first` moved to the front)."""
    seen: dict[int, dict] = {}
    for listing in listings:
        for row in listing:
            seen.setdefault(row["game_id"], row)
    rows = sorted(seen.values(), key=lambda row: row["game_id"] != first)  # stable: keeps the order otherwise
    return tuple(rows)


@dataclass(frozen=True)
class Found:
    """A match result, and the provisional game of a review entry the tie-break passed over (ruling I14)."""
    result: MatchResult
    via_review: int | None = None


def _prefer_resolved(index: Index, title: str, result: MatchResult) -> Found:
    tied = [row["game_id"] for row in result.candidates if row["rule"] == result.rule]
    if len(tied) != 2:
        return Found(result)
    review = [g for g in tied if g in index.in_review]
    igdb = [g for g in tied if index.igdb_ids.get(g) is not None and g in index.held]
    if len(review) != 1 or len(igdb) != 1:
        return Found(result)
    p, h = review[0], igdb[0]
    same = match_title(index.by_id[p].name, [index.by_id[h]])
    if same.outcome != "match" or same.rule != "exact-alias":
        return Found(result)
    rest = match_title(title, [c for c in index.candidates if c.game_id != p])
    if rest.outcome != "match" or rest.game_id != h:
        return Found(result)
    return Found(replace(rest, candidates=_merged(rest.candidates, result.candidates, first=h)), via_review=p)


def match(index: Index, title: str) -> Found:
    result = match_title(title, index.candidates)
    if result.outcome == "uncertain":
        return _prefer_resolved(index, title, result)
    return Found(result)


def match_spellings(index: Index, title: str, aliases: Sequence[str] = ()) -> Found:
    """The title and the caller's own spellings of it. Matches that agree (one game, or one identity) give
    the one reached by the strongest rule (exact-alias, acronym, edition-subset, scored), then the most
    confident, then the first spelling; matches that disagree are uncertain, listing every candidate; with no
    match the most confident uncertain result wins over none."""
    found = [match(index, s) for s in (title, *aliases)]
    if len(found) == 1:
        return found[0]
    hits = [f for f in found if f.result.outcome == "match"]
    if hits:
        ids = sorted({f.result.game_id for f in hits})
        if all(_linked(index, a, b) for i, a in enumerate(ids) for b in ids[i + 1:]):
            return min(hits, key=lambda f: (_RULE_ORDER[f.result.rule], -f.result.confidence))
        related = tuple(dict.fromkeys(g for f in found for g in f.result.related))
        return Found(MatchResult("uncertain", None, None, DISAGREE,
                                 _merged(*(f.result.candidates for f in found)), related))
    unsure = [f for f in found if f.result.outcome == "uncertain"]
    if unsure:
        return max(unsure, key=lambda f: f.result.confidence or 0.0)
    return found[0]


def one_identity(index: Index, game_id: int) -> list[int]:
    """The game and every candidate that is one identity with it (each in the other's same_identity)."""
    me = index.by_id.get(game_id)
    if me is None:
        return [game_id]
    return [game_id] + sorted(g for g in me.same_identity if g != game_id and _linked(index, game_id, g))


def _answer(conn, game_id: int, sources) -> GameAnswer | None:
    try:
        return answer_for(conn, game_id, sources)
    except KeyError:  # a stub or an orphaned provisional game: never answered
        return None


def _game_ref(a: GameAnswer) -> dict:
    return dict(a.game)


def _editions_of(conn, game_id: int) -> set[int]:
    return {r[0] for r in conn.execute("SELECT id FROM game WHERE version_parent = ?", (game_id,))}


def answer(conn: sqlite3.Connection, index: Index, query: str, found: Found, sources: Collection[str]) -> dict:
    """The `/v1/match` body for one query, without the source fields the API adds."""
    result = found.result
    out = {"query": query, "verdict": result.outcome if result.outcome != "match" else "none",
           "in_library": False, "in_wishlist": False, "in_library_or_wishlist": False, "edition_owned": False,
           "confidence": result.confidence, "rule": result.rule, "game": None,
           "owned": [], "wishlisted": [], "related": [], "candidates": [dict(c) for c in result.candidates]}
    related: dict[int, dict] = {}
    members: list[int] = []
    if result.outcome == "match":
        asked = result.game_id
        members = one_identity(index, asked)
        counting = {asked} | (_editions_of(conn, asked) & set(members))
        # (game, its answer, via_edition, via_review): the identity first, then the passed-over review entry
        parts = [(g, a, None if g == asked else g, None) for g in members if (a := _answer(conn, g, sources))]
        if found.via_review is not None and (a := _answer(conn, found.via_review, sources)) is not None:
            parts.append((found.via_review, a, None, found.via_review))
            counting.add(found.via_review)
        main = next((a for g, a, _, review in parts if g == asked and review is None), None)
        if main is not None:
            out["game"] = _game_ref(main)
            present: set[str] = set()
            in_library = in_wishlist = edition_owned = False
            for g, a, via, review in parts:
                out["owned"] += [{**asdict(c), "platforms": list(c.platforms), "via_edition": via,
                                  "via_review": review} for c in a.owned]
                out["wishlisted"] += [{**w, "via_edition": via, "via_review": review} for w in a.wishlisted]
                edition_owned |= via is not None and any(c.status == "owned" for c in a.owned)
                if g in counting:
                    present |= {c.status for c in a.owned} | ({"wishlisted"} if a.wishlisted else set())
                    in_library |= any(c.status == "owned" for c in a.owned)
                    in_wishlist |= bool(a.wishlisted)
                for rel in a.related:
                    if rel["id"] not in members and rel["id"] != found.via_review:
                        related.setdefault(rel["id"], dict(rel))
            out.update(verdict=next((v for v in VERDICTS if v in present), "none"), in_library=in_library,
                       in_wishlist=in_wishlist, in_library_or_wishlist=in_library or in_wishlist,
                       edition_owned=edition_owned)
        else:  # cannot happen for an indexed candidate; never report a match without its answer
            out.update(verdict="uncertain", confidence=None)
    for gid in result.related:
        if gid in related or gid in members:
            continue
        a = _answer(conn, gid, sources)
        if a is not None:
            related[gid] = {**_game_ref(a), "relation": "distinct_release",
                            "in_library": a.in_library, "in_wishlist": a.in_wishlist}
    out["related"] = list(related.values())
    return out


# --- /v1/games ----------------------------------------------------------------------------------------------

def _summary(a: GameAnswer) -> dict:
    return {**_game_ref(a), "verdict": a.verdict, "in_library": a.in_library, "in_wishlist": a.in_wishlist}


def list_games(conn: sqlite3.Connection, sources: Collection[str], *, q: str | None = None,
               lists: Collection[str] = (), statuses: Collection[str] = (), platforms: Collection[str] = (),
               formats: Collection[str] = (), kinds: Collection[str] = ("game",),
               limit: int = 50, offset: int = 0) -> tuple[int, list[dict]]:
    """(total, one page) of indexed games, by name. `q` matches a substring of the normalised name or of any
    alias; `lists` keeps games with a copy (`library`) or a wishlist entry (`wishlist`). `statuses`,
    `platforms` and `formats` keep games with one copy that meets all of them (a status, a platform and a
    format among those given). Stubs, orphans and games no entry attaches to are never listed."""
    ids = json.dumps(sorted(indexed_game_ids(conn, sources, kinds)))
    sql = "SELECT id, name FROM game WHERE id IN (SELECT value FROM json_each(?))"
    args: list = [ids]
    if q is not None:
        needle = norm(q) or q.strip().casefold()
        sql += " AND (instr(lower(name), ?) > 0 OR id IN (SELECT game_id FROM alias WHERE instr(alias_norm, ?) > 0))"
        args += [needle, needle]
    rows = sorted(conn.execute(sql, args).fetchall(), key=lambda r: (r["name"].casefold(), r["id"]))

    wanted_platforms = set(platforms)

    def fits(c) -> bool:
        return ((not statuses or c.status in statuses) and (not formats or c.format in formats)
                and (not wanted_platforms or bool(wanted_platforms & set(c.platforms))))

    def keep(a: GameAnswer) -> bool:
        if lists and not (("library" in lists and a.owned) or ("wishlist" in lists and a.wishlisted)):
            return False
        return not (statuses or formats or platforms) or any(fits(c) for c in a.owned)

    if not (lists or statuses or platforms or formats):
        page = [a for r in rows[offset:offset + limit] if (a := _answer(conn, r["id"], sources)) is not None]
        return len(rows), [_summary(a) for a in page]
    kept = [a for r in rows if (a := _answer(conn, r["id"], sources)) is not None and keep(a)]
    return len(kept), [_summary(a) for a in kept[offset:offset + limit]]


def game_detail(conn: sqlite3.Connection, game_id: int, sources: Collection[str]) -> dict:
    """`answer_for` plus the game's aliases and its relations to non-stub games; KeyError as `answer_for`."""
    a = answer_for(conn, game_id, sources)
    aliases = [{"alias": r["alias_norm"], "kind": r["kind"]} for r in conn.execute(
        "SELECT alias_norm, kind FROM alias WHERE game_id = ? ORDER BY alias_norm, kind", (game_id,))]
    relations = []
    for direction, mine, other in (("out", "game_id", "other_id"), ("in", "other_id", "game_id")):
        for r in conn.execute(
                f"SELECT x.kind, o.id, o.igdb_id, o.name FROM relation x JOIN game o ON o.id = x.{other} "
                f"WHERE x.{mine} = ? AND {_not_stub('o')} ORDER BY x.kind, o.id", (game_id,)):
            relations.append({"kind": r["kind"], "direction": direction,
                              "game": {"id": r["id"], "igdb_id": r["igdb_id"], "name": r["name"]}})
    in_lib_or_wish = a.in_library or a.in_wishlist
    return {"game": dict(a.game), "verdict": a.verdict, "in_library": a.in_library, "in_wishlist": a.in_wishlist,
            "in_library_or_wishlist": in_lib_or_wish,
            "owned": [{**asdict(c), "platforms": list(c.platforms)} for c in a.owned],
            "wishlisted": list(a.wishlisted), "related": list(a.related), "aliases": aliases, "relations": relations}
