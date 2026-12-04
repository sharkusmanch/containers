"""Flat title list: what the consumer matches titles against."""
import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

from .games import STUB_WHERE
from .normalize import norm
from .readiness import EFFECTIVE_TITLE
from .resolve import EFFECTIVE_KIND


@dataclass(frozen=True)
class TitleRow:
    title: str
    source: str
    game_id: int | None
    platforms: tuple[str, ...]

    def as_dict(self) -> dict:
        return {"title": self.title, "source": self.source,
                "game_id": self.game_id, "platforms": list(self.platforms)}


# Entries with their override, current resolution and that resolution's game; `ACTIVE` keeps the entries
# that are present and not ignored. answers.py reads entries through the same three.
ENTRY_FROM = """
FROM entry e
JOIN source s ON s.id = e.source_id
LEFT JOIN entry_override o ON o.source_id = e.source_id AND o.source_key = e.source_key
LEFT JOIN resolution r ON r.source_id = e.source_id AND r.source_key = e.source_key
LEFT JOIN game g ON g.id = r.game_id
"""
ACTIVE = "e.gone_at IS NULL AND COALESCE(o.ignored, 0) = 0"
COPY_JOIN = "JOIN copy c ON c.source_id = e.source_id AND c.source_key = e.source_key AND c.gone_at IS NULL"
_GAMES = f"{ACTIVE} AND {EFFECTIVE_KIND} = 'game'"
# A row's game: the IGDB game of a resolved entry, the provisional game of a local one; None while unresolved.
_ROW_GAME = "CASE WHEN r.state IN ('resolved', 'local') THEN r.game_id END"
_OWN = f"{{cols}} {ENTRY_FROM} {{join}} WHERE {_GAMES} AND {EFFECTIVE_TITLE} <> '' AND s.list = ?"
# One row per game child of a resolved bundle entry; a stub child waits until the resolver fills it.
_CHILDREN = (f"{{cols}} {ENTRY_FROM} {{join}} JOIN relation b ON b.game_id = r.game_id AND b.kind = 'bundle_contains' "
             f"JOIN game ch ON ch.id = b.other_id WHERE {_GAMES} AND r.state = 'resolved' AND s.list = ? "
             f"AND ch.id NOT IN (SELECT id FROM game WHERE {STUB_WHERE})")


def title_rows(conn: sqlite3.Connection, *,
               lists: Collection[str] = ("library", "wishlist"),
               statuses: Collection[str] = ("owned",),
               exclude_formats: Collection[str] = (),
               sources: Collection[str] | None = None) -> list[TitleRow]:
    """`sources` limits the rows to those sources (None means every source). A bundle entry also lists each
    game it contains under that game's name, with the bundle copy's status (wishlist: as a wishlist row).
    Rows of one game, source and normalised title are merged."""
    found: list[tuple[str, str, int | None, tuple[str, ...]]] = []  # (title, source, game_id, platforms)
    wanted = lambda r: sources is None or r["source_id"] in sources
    if "library" in lists:
        for sql in (_OWN.format(cols=f"SELECT e.source_id, {EFFECTIVE_TITLE} AS title, {_ROW_GAME} AS game_id, "
                                     "c.status, c.format, c.platforms", join=COPY_JOIN),
                    _CHILDREN.format(cols="SELECT e.source_id, ch.name AS title, ch.id AS game_id, "
                                          "c.status, c.format, c.platforms", join=COPY_JOIN)):
            for r in conn.execute(sql, ("library",)):
                if wanted(r) and r["status"] in statuses and r["format"] not in exclude_formats:
                    found.append((r["title"], r["status"], r["game_id"], tuple(json.loads(r["platforms"]))))
    if "wishlist" in lists:
        for sql in (_OWN.format(cols=f"SELECT e.source_id, {EFFECTIVE_TITLE} AS title, {_ROW_GAME} AS game_id",
                                join=""),
                    _CHILDREN.format(cols="SELECT e.source_id, ch.name AS title, ch.id AS game_id", join="")):
            for r in conn.execute(sql, ("wishlist",)):
                if wanted(r):
                    found.append((r["title"], "wishlist", r["game_id"], ()))
    merged: dict[tuple[str, str, int | None], tuple[str, set[str]]] = {}
    for title, source, game_id, plats in found:
        key = (norm(title) or title.strip().casefold(), source, game_id)  # "!!!" and "???" are not one title
        best, seen = merged.get(key, (title, set()))
        merged[key] = (min(best, title), seen | set(plats))
    order = lambda item: (item[0][0], item[0][1], item[0][2] is not None, item[0][2] or 0)
    return [TitleRow(t, key[1], key[2], tuple(sorted(p)))
            for key, (t, p) in sorted(merged.items(), key=order)]
