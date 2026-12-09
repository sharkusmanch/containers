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
matches it once the provisional game is left out, and the review entry's own hit is not capped (a one-sided
year, as "DOOM (2016)" against a provisional "Doom"). Any other tie stays uncertain. Ruling I14b: the review
entry's copies are then merged into the answer (`via_review`) only when they change neither the verdict nor
`in_library`/`in_wishlist` (the IGDB game alone already justifies the answer); otherwise the answer is the
uncertain result, both games listed. `match_spellings`
adds a caller's own spellings of one title (POST `/v1/match` aliases); spellings that agree give the strongest
rule, then the highest confidence.

**Answers** (`answer`), for a match (ruling I13, editions fold upwards only):

- the matched game's own copies and wishlist entries, and those of its editions (games whose `version_parent`
  is the matched game) count: an edition owned answers for its base;
- every other game that is one identity with it (each in the other's `same_identity`: its base, sibling
  editions; never a DLC and its base) is listed with `via_edition` = that game's id but counts for nothing;
  `edition_owned` says whether any `via_edition` copy is owned ("you own another edition");
- the provisional game of a review entry the tie-break passed over is listed with `via_review` (see I14b);
- ruling I13b: an `edition-subset` match whose spelling carries ambiguous edition words the matched game's
  own title lacks ("The Witcher 3: Wild Hunt - Complete Edition" reaching the base) asks for an edition the
  index does not hold, so no copy counts: every copy is listed with `via_edition` and `edition_owned` set.

Without a match the verdict is `uncertain` or `none`, nothing is owned, and `related` lists the games the
query reached only through a distinct-release marker ("Assassin's Creed Rogue" against its remaster).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterable, Sequence
from dataclasses import asdict, dataclass, replace

from .answers import VERDICTS, GameAnswer, answer_for, listing_evidence
from .games import BUNDLE_LINKS, DLC_SQL, candidates, game_child_sql
from .match.rules import Candidate, MatchResult, match_title
from .match.signature import signature
from .normalize import norm
from .readiness import copy_dating, evidence_dates, snapshot_only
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
    """A match result and the spelling that produced it. After the review tie-break, `via_review` is the
    review entry's provisional game it passed over and `fallback` the uncertain result it replaced
    (ruling I14b: `answer` falls back to it when the review entry's copies would change the answer)."""
    result: MatchResult
    spelling: str
    via_review: int | None = None
    fallback: MatchResult | None = None


def _prefer_resolved(index: Index, title: str, result: MatchResult) -> Found:
    unchanged = Found(result, title)
    tied = [row["game_id"] for row in result.candidates if row["rule"] == result.rule]
    if len(tied) != 2:
        return unchanged
    review = [g for g in tied if g in index.in_review]
    igdb = [g for g in tied if index.igdb_ids.get(g) is not None and g in index.held]
    if len(review) != 1 or len(igdb) != 1:
        return unchanged
    p, h = review[0], igdb[0]
    same = match_title(index.by_id[p].name, [index.by_id[h]])
    if same.outcome != "match" or same.rule != "exact-alias":
        return unchanged
    # the review entry's own hit must be a confirmed one: a capped hit ("DOOM (2016)" against a provisional
    # "Doom", whose year nothing confirms) says nothing about which game the entry is
    if match_title(title, [index.by_id[p]]).outcome != "match":
        return unchanged
    rest = match_title(title, [c for c in index.candidates if c.game_id != p])
    if rest.outcome != "match" or rest.game_id != h:
        return unchanged
    return Found(replace(rest, candidates=_merged(rest.candidates, result.candidates, first=h)), title,
                 via_review=p, fallback=result)


def match(index: Index, title: str) -> Found:
    result = match_title(title, index.candidates)
    if result.outcome == "uncertain":
        return _prefer_resolved(index, title, result)
    return Found(result, title)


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
                                 _merged(*(f.result.candidates for f in found)), related), title)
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


_MEMBERSHIP = ("verdict", "in_library", "in_wishlist")


def answer(conn: sqlite3.Connection, index: Index, query: str, found: Found, sources: Collection[str],
           cache: dict[int, dict | None] | None = None) -> dict:
    """The `/v1/match` body for one query, without the source fields the API adds. After the review
    tie-break (ruling I14b) the review entry's copies are merged only when they change neither the verdict
    nor the membership flags; otherwise the answer is the uncertain result the tie-break replaced.
    `cache` (game id -> candidate facts) may be shared by the queries of one batch and one transaction."""
    if found.via_review is None:
        out = _build(conn, index, query, found, None, sources)
    else:
        merged = _build(conn, index, query, found, found.via_review, sources)
        plain = _build(conn, index, query, found, None, sources)
        if all(merged[k] == plain[k] for k in _MEMBERSHIP):
            out = merged
        else:
            out = _build(conn, index, query, Found(found.fallback, found.spelling), None, sources)
    out["candidates"] = _with_answers(conn, out["candidates"], sources, {} if cache is None else cache)
    return out


_CANDIDATE_ANSWER = ("verdict", "in_library", "in_wishlist", "snapshot_only")


def _candidate_facts(conn, game_id: int, sources) -> dict | None:
    """The candidate game's `igdb_id`, `game_type`, `release_year` and its own answer, exactly as
    `GET /v1/games/{id}` reports them; None for a game `answer_for` refuses (a stub or an orphan)."""
    a = _answer(conn, game_id, sources)
    if a is None:
        return None
    row = conn.execute("SELECT igdb_id, game_type, release_year FROM game WHERE id = ?", (game_id,)).fetchone()
    return {"igdb_id": row["igdb_id"], "game_type": row["game_type"], "release_year": row["release_year"],
            "verdict": a.verdict, "in_library": a.in_library, "in_wishlist": a.in_wishlist,
            "snapshot_only": a.snapshot_only}


def _with_answers(conn, rows: list[dict], sources, cache: dict[int, dict | None]) -> list[dict]:
    """Contract v0.9.0 section 2: each listed candidate (at most five) with its facts. A candidate the index
    held but `answer_for` refuses keeps its place with null facts; none is added or dropped."""
    out = []
    for row in rows:
        gid = row["game_id"]
        if gid not in cache:
            cache[gid] = _candidate_facts(conn, gid, sources)
        facts = cache[gid] or dict.fromkeys(("igdb_id", "game_type", "release_year", *_CANDIDATE_ANSWER))
        out.append({**row, **facts})
    return out


def _downward(index: Index, found: Found) -> bool:
    """Ruling I13b: an edition-subset match whose spelling names ambiguous edition words the matched game's
    own title lacks asks for an edition that is not in the index; no copy of the family is that edition."""
    result = found.result
    if result.rule != "edition-subset":
        return False
    return bool(signature(found.spelling).ambiguous - signature(index.by_id[result.game_id].name).ambiguous)


def _build(conn, index: Index, query: str, found: Found, review: int | None, sources) -> dict:
    result = found.result
    out = {"query": query, "verdict": result.outcome if result.outcome != "match" else "none",
           "in_library": False, "in_wishlist": False, "in_library_or_wishlist": False, "edition_owned": False,
           "via_review": False, "snapshot_only": False, "snapshot_as_of": None,
           "confidence": result.confidence, "rule": result.rule, "game": None,
           "owned": [], "wishlisted": [], "related": [], "candidates": [dict(c) for c in result.candidates]}
    related: dict[int, dict] = {}
    members: list[int] = []
    if result.outcome == "match":
        asked = result.game_id
        members = one_identity(index, asked)
        downward = _downward(index, found)
        counting = set() if downward else {asked} | (_editions_of(conn, asked) & set(members))
        # (game, its answer, via_edition, via_review): the identity first, then the passed-over review entry
        parts = [(g, a, g if downward or g != asked else None, None)
                 for g in members if (a := _answer(conn, g, sources))]
        if review is not None and (a := _answer(conn, review, sources)) is not None:
            parts.append((review, a, None, review))
            counting.add(review)
        main = next((a for g, a, _, rv in parts if g == asked and rv is None), None)
        if main is not None:
            out["game"] = _game_ref(main)
            present: set[str] = set()
            counted: list[tuple[str, tuple[bool, str | None]]] = []  # (status, (snapshot, as_of)) per counting copy
            in_library = in_wishlist = edition_owned = False
            for g, a, via, rv in parts:
                out["owned"] += [{**asdict(c), "platforms": list(c.platforms), "via_edition": via,
                                  "via_review": rv} for c in a.owned]
                out["wishlisted"] += [{**w, "via_edition": via, "via_review": rv} for w in a.wishlisted]
                edition_owned |= via is not None and any(c.status == "owned" for c in a.owned)
                if g in counting:
                    present |= {c.status for c in a.owned} | ({"wishlisted"} if a.wishlisted else set())
                    counted += [(c.status, (c.snapshot, c.as_of)) for c in a.owned]
                    in_library |= any(c.status == "owned" for c in a.owned)
                    in_wishlist |= bool(a.wishlisted)
                for rel in a.related:
                    if rel["id"] not in members and rel["id"] != review:
                        related.setdefault(rel["id"], dict(rel))
            verdict = next((v for v in VERDICTS if v in present), "none")
            dated, as_of = snapshot_only(verdict, [d for st, d in counted if st == verdict])
            out.update(verdict=verdict, in_library=in_library, snapshot_only=dated, snapshot_as_of=as_of,
                       in_wishlist=in_wishlist, in_library_or_wishlist=in_library or in_wishlist,
                       edition_owned=edition_owned,
                       via_review=any(row["via_review"] is not None for row in out["owned"] + out["wishlisted"]))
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

UNCONFIRMED_STATES = ("local", "needs_review", "pending")


def match_states(conn: sqlite3.Connection, game_ids: Collection[int]) -> dict[int, str]:
    """Contract v0.9.0 section 3. `resolved` for an IGDB game; for a provisional game `local_pinned` when its
    own entry was settled `keep_local` or another entry is pinned onto it, else its own entry's resolution
    state (`local`, `needs_review`, `pending`). A provisional game in none of these (not expected: only a
    pinned entry attaches to another entry's provisional game) reads `needs_review`, never confirmed."""
    ids = json.dumps(sorted(set(game_ids)))
    pinned_onto = {r[0] for r in conn.execute(
        "SELECT DISTINCT game_id FROM resolution WHERE pinned = 1 AND game_id IN (SELECT value FROM json_each(?))",
        (ids,))}
    out = {}
    for row in conn.execute(
            "SELECT g.id, g.igdb_id, r.state, r.pinned, r.game_id FROM game g LEFT JOIN resolution r "
            "ON r.source_id = g.provisional_source AND r.source_key = g.provisional_key "
            "WHERE g.id IN (SELECT value FROM json_each(?))", (ids,)):
        own = row["game_id"] == row["id"]
        if row["igdb_id"] is not None:
            out[row["id"]] = "resolved"
        elif row["id"] in pinned_onto:
            out[row["id"]] = "local_pinned"
        elif own and row["state"] in UNCONFIRMED_STATES:
            out[row["id"]] = row["state"]
        else:
            out[row["id"]] = "needs_review"
    return out


def _platform_fields(copies: Iterable[tuple[str, tuple[str, ...]]]) -> dict:
    licensed, observed = set(), set()
    for basis, platforms in copies:
        if basis == "licensed":
            licensed.update(platforms)
        elif basis == "observed":
            observed.update(platforms)
    return {"platforms": sorted(licensed), "observed_platforms": sorted(observed - licensed)}


def _summary(a: GameAnswer) -> dict:
    platforms = _platform_fields((c.platform_basis, c.platforms) for c in a.owned if c.status == a.verdict)
    return {**_game_ref(a), "verdict": a.verdict, "in_library": a.in_library, "in_wishlist": a.in_wishlist,
            "snapshot_only": a.snapshot_only, "snapshot_as_of": a.snapshot_as_of,
            "wishlist_sources": sorted({w["source"] for w in a.wishlisted}), **platforms}


def list_games(conn: sqlite3.Connection, sources: Collection[str], *, q: str | None = None,
               lists: Collection[str] = (), statuses: Collection[str] = (), platforms: Collection[str] = (),
               formats: Collection[str] = (), kinds: Collection[str] = ("game",),
               wishlist_source: str | None = None, owned: bool | None = None,
               limit: int = 50, offset: int = 0) -> tuple[int, list[dict]]:
    """(total, one page) of indexed games, by name. `q` matches a substring of the normalised name or of any
    alias; `lists` keeps games with a copy (`library`) or a wishlist entry (`wishlist`). `statuses`,
    `platforms` and `formats` keep games with one copy that meets all of them (a status, a platform and a
    format among those given). Stubs, orphans and games no entry attaches to are never listed."""
    ids = json.dumps(sorted(indexed_game_ids(conn, sources, kinds)))
    sql = "SELECT id, igdb_id, name FROM game WHERE id IN (SELECT value FROM json_each(?))"
    args: list = [ids]
    if q is not None:
        needle = norm(q) or q.strip().casefold()
        sql += " AND (instr(lower(name), ?) > 0 OR id IN (SELECT game_id FROM alias WHERE instr(alias_norm, ?) > 0))"
        args += [needle, needle]
    filtered = bool(lists or statuses or platforms or formats or wishlist_source or owned is not None)
    if filtered:
        # A bundle link could still reference an orphaned provisional game. answer_for rejects it.
        sql += (f" AND (provisional_source IS NULL OR id IN (SELECT r.game_id {ENTRY_FROM} WHERE {ACTIVE} "
                f"AND {ATTACHED} AND {_IN_SOURCES} AND g.provisional_source IS NOT NULL))")
        args.append(json.dumps(sorted(sources)))
    rows = sorted(conn.execute(sql, args), key=lambda r: (r["name"].casefold(), r["id"]))
    if not filtered:
        page = [a for r in rows[offset:offset + limit] if (a := _answer(conn, r["id"], sources)) is not None]
        state = match_states(conn, [a.game["id"] for a in page])
        return len(rows), [{**_summary(a), "match_state": state[a.game["id"]]} for a in page]

    present: dict[int, dict[str, list[tuple[str, tuple[str, ...]]]]] = {}
    evidence_dating: dict[int, dict[str, set[tuple[bool, str | None]]]] = {}  # game -> status -> copy dating
    wishlist_sources: dict[int, set[str]] = {}
    matching_copies = set()
    wanted_platforms = set(platforms)
    dates = evidence_dates(conn)
    for gid, source_id, status, fmt, basis, copy_platforms, owner in listing_evidence(conn, sources):
        evidence = present.setdefault(gid, {}).setdefault(status, [])
        evidence_dating.setdefault(gid, {}).setdefault(status, set()).add(copy_dating(source_id, owner, dates))
        if basis is not None and copy_platforms:
            evidence.append((basis, copy_platforms))
        if status == "wishlisted":
            wishlist_sources.setdefault(gid, set()).add(source_id)
            continue
        if ((not statuses or status in statuses) and (not formats or fmt in formats)
                and (not wanted_platforms or not wanted_platforms.isdisjoint(copy_platforms))):
            matching_copies.add(gid)

    kept = []
    for row in rows:
        gid = row["id"]
        seen = present.get(gid, {}).keys()
        if wishlist_source and wishlist_source not in wishlist_sources.get(gid, ()):
            continue
        if owned is not None and ("owned" in seen) != owned:
            continue
        if lists and not (("wishlist" in lists and "wishlisted" in seen)
                          or ("library" in lists and seen - {"wishlisted"})):
            continue
        if (statuses or formats or platforms) and gid not in matching_copies:
            continue
        kept.append(row)
    page = []
    state = match_states(conn, [row["id"] for row in kept[offset:offset + limit]])
    for row in kept[offset:offset + limit]:
        seen = present.get(row["id"], {})
        verdict = next((v for v in VERDICTS if v in seen), "none")
        dated, as_of = snapshot_only(verdict, evidence_dating.get(row["id"], {}).get(verdict, ()))
        page.append({**dict(row), "verdict": verdict, "in_library": "owned" in seen,
                     "in_wishlist": "wishlisted" in seen, "snapshot_only": dated, "snapshot_as_of": as_of,
                     "match_state": state[row["id"]],
                     "wishlist_sources": sorted(wishlist_sources.get(row["id"], ())),
                     **_platform_fields(seen.get(verdict, ()))})
    return len(kept), page


def game_detail(conn: sqlite3.Connection, game_id: int, sources: Collection[str]) -> dict:
    """`answer_for` plus the game's type and release year, its aliases and its relations to non-stub games;
    KeyError as `answer_for`."""
    a = answer_for(conn, game_id, sources)
    kind = conn.execute("SELECT game_type, release_year FROM game WHERE id = ?", (game_id,)).fetchone()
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
    return {"game": {**a.game, "game_type": kind["game_type"], "release_year": kind["release_year"],
                     "match_state": match_states(conn, [game_id])[game_id]},
            "verdict": a.verdict, "in_library": a.in_library, "in_wishlist": a.in_wishlist,
            "in_library_or_wishlist": in_lib_or_wish,
            "snapshot_only": a.snapshot_only, "snapshot_as_of": a.snapshot_as_of,
            "owned": [{**asdict(c), "platforms": list(c.platforms)} for c in a.owned],
            "wishlisted": list(a.wishlisted), "related": list(a.related), "aliases": aliases, "relations": relations}
