"""Per-game answers: the copies, wishlist entries and related games behind a verdict (spec "Consumer
interface", "Xbox status mapping and precedence").

Entries are read exactly as `/v1/titles` reads them (`titles.ENTRY_FROM`, `titles.ACTIVE`): active entries,
after the ignore and title overrides. An entry belongs to the game its current resolution points at: its IGDB
game when resolved, otherwise its own provisional game (pending, in review or local); a row that breaks this
(an unresolved one pointing at an IGDB game or at another entry's provisional game) attaches nothing
(`titles.ATTACHED`). An ignored entry, or an
untitled one no id lookup resolved, has no game. (Title rows differ on purpose: `titles.title_rows` gives a
pending or in-review entry no game id, so unrelated entries that share a title still merge into one row.)

- **Copies** (`owned`): the active copies of the game's library entries, each with its own status, plus a
  *derived* copy for every active copy of a bundle that contains the game (`bundle_contains`): the bundle
  copy's fields and status, `via_bundle` = the bundle's game id. Only entries of effective kind `game`
  derive anything, so a DLC-only bundle (effective kind `dlc`, ruling I12) grants nothing. A child is judged
  by its current IGDB type, whichever link recorded it: one now a DLC type gets nothing, one retyped as a game
  gets its copy.
- **Kind**: an entry whose effective kind is not `game` (`resolve.EFFECTIVE_KIND`) counts only towards a game
  that is itself DLC: a DLC type, or a bundle of DLC only (`resolve.DLC_ONLY_BUNDLE`), which is owned as itself
  and derives nothing. DLC therefore never makes a base game owned, and apps or demos stay out.
- **Wishlisted**: the game's active wishlist entries, plus those of a wishlisted bundle that contains it
  (`via_bundle`); a wishlist entry never makes anything owned.
- `in_library`: any copy is `owned`. `in_wishlist`: anything is wishlisted. `verdict`: the strongest of
  `VERDICTS` present (copy statuses, and `wishlisted`), else `none`.
- **Related**: games linked by `remaster_of`, `remake_of` or `port_of` in either direction, with their own
  `in_library` / `in_wishlist`, never as owned. `relation` reads from the related game's side: `remaster_of`
  (it is a remaster of this game) or `has_remaster` (this game is a remaster of it).

`answer_for` raises `KeyError` for an unknown id, a stub (`games.STUB_WHERE`) and an orphaned provisional
game (no current resolution of an active entry in an enabled source points at it); none of them is ever
listed as related. Run it inside the caller's read transaction for one consistent snapshot.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterator
from dataclasses import dataclass

from .games import BUNDLE_LINKS, DLC_SQL, STUB_WHERE, game_child_sql
from .readiness import EFFECTIVE_TITLE, copy_dating, evidence_dates, snapshot_only
from .resolve import DLC_ONLY_BUNDLE, EFFECTIVE_KIND
from .titles import ACTIVE, ATTACHED, ENTRY_FROM, copy_join, owner_status_sql

VERDICTS = ("owned", "subscription", "wishlisted", "unconfirmed", "no_longer_have")  # strongest first
_RELATED_KINDS = {"remaster_of": "has_remaster", "remake_of": "has_remake", "port_of": "has_port"}
# The entry counts towards its resolution's game `g`: attached to it (`ATTACHED`), and a game-kind entry or any
# entry of a game that is itself DLC (a DLC type, or a bundle of DLC only).
_COUNTS = f"{ATTACHED} AND ({EFFECTIVE_KIND} = 'game' OR g.game_type IN ({DLC_SQL}) OR ({DLC_ONLY_BUNDLE}))"
_IN_SOURCES = "e.source_id IN (SELECT value FROM json_each(?))"
# A game-kind entry resolved to a bundle that links the game, which is a game child by its current type.
_IN_BUNDLE = ("r.state = 'resolved' AND " + EFFECTIVE_KIND + " = 'game' AND r.game_id IN "
              "(SELECT b.game_id FROM relation b JOIN game ch ON ch.id = b.other_id "
              f"WHERE b.kind IN {BUNDLE_LINKS} AND b.other_id = ? AND {game_child_sql('ch')})")
_COPY_COLS = ("e.source_id, e.source_key, c.platforms, c.platform_basis, c.storefront, c.format, c.status, "
              "c.status_detail, c.evidence, c.acquired_at, c.copy_id, "
              f"{EFFECTIVE_TITLE} AS source_title")


@dataclass(frozen=True)
class CopyView:
    platforms: tuple[str, ...]
    platform_basis: str
    storefront: str
    format: str
    status: str
    status_detail: str | None
    evidence: str | None
    source: str
    acquired_at: str | None
    via_bundle: int | None
    copy_id: str
    manual_id: str | None
    source_title: str
    snapshot: bool  # from a snapshot source (contract v0.9.0 section 1)
    as_of: str | None  # that source's data_at


@dataclass(frozen=True)
class GameAnswer:
    game: dict
    owned: tuple[CopyView, ...]
    wishlisted: tuple[dict, ...]
    related: tuple[dict, ...]
    in_library: bool
    in_wishlist: bool
    verdict: str
    snapshot_only: bool = False
    snapshot_as_of: str | None = None


def _game(conn: sqlite3.Connection, game_id: int, sources: str | None = None) -> sqlite3.Row:
    """The game row, or KeyError for an unknown id, a stub or an orphaned provisional game."""
    row = conn.execute(f"SELECT id, igdb_id, name, provisional_source, ({STUB_WHERE}) AS stub FROM game WHERE id = ?",
                       (game_id,)).fetchone()
    if row is None or row["stub"]:
        raise KeyError(game_id)
    if row["provisional_source"] is not None:
        sql = f"SELECT 1 {ENTRY_FROM} WHERE {ACTIVE} AND r.game_id = ? AND {ATTACHED}"
        args = (game_id,)
        if sources is not None:
            sql += f" AND {_IN_SOURCES}"
            args += (sources,)
        if conn.execute(sql + " LIMIT 1", args).fetchone() is None:
            raise KeyError(game_id)
    return row


def game_row(conn: sqlite3.Connection, game_id: int) -> sqlite3.Row:
    """The game's `id, igdb_id, name` row, or KeyError for an unknown id, a stub or an orphaned provisional
    game (the games `answer_for` refuses)."""
    return _game(conn, game_id)


def _in_a_bundle(conn: sqlite3.Connection, game_id: int) -> bool:
    """Whether any bundle links the game. `_IN_BUNDLE` finds nothing otherwise, and is slow to say so (it
    reads every entry of the list), so it is only asked when this index probe says yes."""
    return conn.execute(f"SELECT 1 FROM relation WHERE other_id = ? AND kind IN {BUNDLE_LINKS} LIMIT 1",
                        (game_id,)).fetchone() is not None


def listing_evidence(conn: sqlite3.Connection, sources: Collection[str]
                     ) -> Iterator[tuple[int, str, str, str | None, str | None, tuple[str, ...], bool]]:
    """Yield (game id, source id, status, format, platform basis, platforms, owner status) for all counted copies
    and wishlist entries; `owner status` says a manual correction sets the copy's status (`owner_status_sql`).

    Read each source row once. A resolved game-kind bundle contributes the same evidence to
    each game child as it does in the individual copy and wishlist queries.
    """
    children: dict[int, set[int]] = {}
    for parent, child in conn.execute(
            "SELECT b.game_id, ch.id FROM relation b JOIN game ch ON ch.id = b.other_id "
            f"WHERE b.kind IN {BUNDLE_LINKS} AND {game_child_sql('ch')}"):
        children.setdefault(parent, set()).add(child)

    src = json.dumps(sorted(sources))
    corrections = "manual" in sources
    for kind, columns, join in (
            ("library", f"c.status, c.format, c.platform_basis, c.platforms, {owner_status_sql(corrections)}",
             copy_join(corrections)),
            ("wishlist", "'wishlisted', NULL, NULL, NULL, 0", "")):
        rows = conn.execute(
            f"SELECT r.game_id, e.source_id, {columns}, (r.state = 'resolved' AND {EFFECTIVE_KIND} = 'game') AS derives "
            f"{ENTRY_FROM} {join} WHERE {ACTIVE} AND {_COUNTS} AND s.list = ? AND {_IN_SOURCES}", (kind, src))
        for gid, source_id, status, fmt, basis, raw_platforms, owner, derives in rows:
            platforms = tuple(json.loads(raw_platforms)) if raw_platforms else ()
            yield gid, source_id, status, fmt, basis, platforms, bool(owner)
            if derives:
                for child in children.get(gid, ()):
                    yield child, source_id, status, fmt, basis, platforms, bool(owner)


Dates = dict[str, tuple[bool, str | None]]  # source id -> (snapshot, data_at), from `readiness.evidence_dates`


def _copies(conn: sqlite3.Connection, game_id: int, sources: str, corrections: bool,
            dates: Dates) -> tuple[CopyView, ...]:
    base = f"{ENTRY_FROM} {copy_join(corrections)} WHERE {ACTIVE} AND s.list = 'library' AND {_IN_SOURCES}"
    cols = _COPY_COLS + (", c.manual_id" if corrections else ", NULL AS manual_id") + \
        f", {owner_status_sql(corrections)} AS owner_status"
    rows = conn.execute(f"SELECT {cols}, NULL AS via {base} AND r.game_id = ? AND {_COUNTS}",
                        (sources, game_id)).fetchall()
    if _in_a_bundle(conn, game_id):
        rows += conn.execute(f"SELECT {cols}, r.game_id AS via {base} AND {_IN_BUNDLE}",
                             (sources, game_id)).fetchall()
    rows.sort(key=lambda r: (r["via"] is not None, r["via"] or 0, r["source_id"], r["source_key"], r["format"]))
    return tuple(CopyView(tuple(json.loads(r["platforms"])), r["platform_basis"], r["storefront"], r["format"],
                          r["status"], r["status_detail"] or None, r["evidence"], r["source_id"], r["acquired_at"],
                          r["via"], r["copy_id"], r["manual_id"], r["source_title"],
                          *copy_dating(r["source_id"], r["owner_status"], dates)) for r in rows)


def _wishes(conn: sqlite3.Connection, game_id: int, sources: str, dates: Dates) -> tuple[dict, ...]:
    base = (f"SELECT e.source_id, e.source_key, {EFFECTIVE_TITLE} AS title, {{via}} AS via {ENTRY_FROM} "
            f"WHERE {ACTIVE} AND s.list = 'wishlist' AND {_IN_SOURCES}")
    rows = conn.execute(base.format(via="NULL") + f" AND r.game_id = ? AND {_COUNTS}", (sources, game_id)).fetchall()
    if _in_a_bundle(conn, game_id):
        rows += conn.execute(base.format(via="r.game_id") + f" AND {_IN_BUNDLE}", (sources, game_id)).fetchall()
    rows.sort(key=lambda r: (r["via"] is not None, r["via"] or 0, r["source_id"], r["source_key"]))
    return tuple({"source": r["source_id"], "title": r["title"], "via_bundle": r["via"],
                  "snapshot": dates.get(r["source_id"], (False, None))[0],
                  "as_of": dates.get(r["source_id"], (False, None))[1]} for r in rows)


def _related(conn: sqlite3.Connection, game_id: int, sources: str, corrections: bool,
             dates: Dates) -> tuple[dict, ...]:
    kinds = json.dumps(sorted(_RELATED_KINDS))
    links = [(r[0], r[1]) for r in conn.execute(
        "SELECT game_id, kind FROM relation WHERE other_id = ? AND kind IN (SELECT value FROM json_each(?))",
        (game_id, kinds))]
    links += [(r[0], _RELATED_KINDS[r[1]]) for r in conn.execute(
        "SELECT other_id, kind FROM relation WHERE game_id = ? AND kind IN (SELECT value FROM json_each(?))",
        (game_id, kinds))]
    found = []
    for other, relation in sorted(links):
        try:
            g = _game(conn, other, sources)
        except KeyError:  # a stub, not fetched yet
            continue
        owned, wishes = _copies(conn, other, sources, corrections, dates), _wishes(conn, other, sources, dates)
        found.append({"id": g["id"], "igdb_id": g["igdb_id"], "name": g["name"], "relation": relation,
                      "in_library": any(c.status == "owned" for c in owned), "in_wishlist": bool(wishes)})
    return tuple(found)


def answer_for(conn: sqlite3.Connection, game_id: int, sources: Collection[str]) -> GameAnswer:
    """The answer for one game from the entries of `sources` (see the module docstring)."""
    src = json.dumps(sorted(sources))
    g = _game(conn, game_id, src)
    corrections = "manual" in sources
    dates = evidence_dates(conn)
    owned, wishes = _copies(conn, game_id, src, corrections, dates), _wishes(conn, game_id, src, dates)
    present = {c.status for c in owned} | ({"wishlisted"} if wishes else set())
    verdict = next((v for v in VERDICTS if v in present), "none")
    dated, as_of = snapshot_only(verdict, [(c.snapshot, c.as_of) for c in owned if c.status == verdict])
    return GameAnswer(
        game={"id": g["id"], "igdb_id": g["igdb_id"], "name": g["name"]},
        owned=owned, wishlisted=wishes, related=_related(conn, game_id, src, corrections, dates),
        in_library=any(c.status == "owned" for c in owned), in_wishlist=bool(wishes),
        verdict=verdict, snapshot_only=dated, snapshot_as_of=as_of)
