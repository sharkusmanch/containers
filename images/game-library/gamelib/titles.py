"""Flat title list: what the consumer matches titles against."""
import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

from .games import BUNDLE_LINKS, STUB_WHERE, game_child_sql
from .normalize import norm
from .readiness import EFFECTIVE_TITLE, copy_dating, evidence_dates
from .resolve import EFFECTIVE_KIND


@dataclass(frozen=True)
class TitleRow:
    title: str
    source: str
    game_id: int | None
    platforms: tuple[str, ...]
    snapshot_only: bool = False  # every copy behind the row comes from a snapshot source (never a wishlist row)

    def as_dict(self) -> dict:
        return {"title": self.title, "source": self.source,
                "game_id": self.game_id, "platforms": list(self.platforms), "snapshot_only": self.snapshot_only}


# Entries with their override, current resolution and that resolution's game; `ACTIVE` keeps the entries
# that are present and not ignored. answers.py reads entries through the same SQL.
ENTRY_FROM = """
FROM entry e
JOIN source s ON s.id = e.source_id
LEFT JOIN entry_override o ON o.source_id = e.source_id AND o.source_key = e.source_key
LEFT JOIN resolution r ON r.source_id = e.source_id AND r.source_key = e.source_key
LEFT JOIN game g ON g.id = r.game_id
"""
ACTIVE = "e.gone_at IS NULL AND COALESCE(o.ignored, 0) = 0"
# The resolution may attach the entry to `g`: only a resolved one reaches an IGDB game; any other points at
# the entry's own provisional game.
ATTACHED = "(r.state = 'resolved' OR (g.provisional_source = e.source_id AND g.provisional_key = e.source_key))"
_LIBRARY_COLS = ", c.status, c.format, c.platforms, c.copy_id"
_GAMES = f"{ACTIVE} AND {EFFECTIVE_KIND} = 'game'"
# A row's game: the IGDB game of a resolved entry, the provisional game of a local one; None while unresolved.
_ROW_GAME = f"CASE WHEN r.state IN ('resolved', 'local') AND {ATTACHED} THEN r.game_id END"


def owner_status_sql(corrections: bool) -> str:
    """1 when an applied manual correction sets the copy's status (`c` is the joined copy), else 0."""
    if not corrections:
        return "0"
    return ("EXISTS (SELECT 1 FROM copy_correction m WHERE m.copy_id = c.copy_id "
            "AND json_type(m.fields, '$.status') IS NOT NULL)")


def copy_join(corrections: bool) -> str:
    """Join live copies, applying a correction only when the manual source is enabled."""
    table = "effective_copy" if corrections else "copy"
    return f"JOIN {table} c ON c.source_id = e.source_id AND c.source_key = e.source_key AND c.gone_at IS NULL"


def _own_rows_sql(extra_cols: str, join: str) -> str:
    """The entries' own rows, under their effective title."""
    return (f"SELECT e.source_id, {EFFECTIVE_TITLE} AS title, {_ROW_GAME} AS game_id{extra_cols} {ENTRY_FROM} {join} "
            f"WHERE {_GAMES} AND {EFFECTIVE_TITLE} <> '' AND s.list = ?")


def _child_rows_sql(extra_cols: str, join: str) -> str:
    """One row per game child of a resolved bundle entry, under the child's name. A child is judged by its
    current IGDB type, whichever link recorded it; a stub child waits until the resolver fills it."""
    return (f"SELECT e.source_id, ch.name AS title, ch.id AS game_id{extra_cols} {ENTRY_FROM} {join} "
            f"JOIN relation b ON b.game_id = r.game_id AND b.kind IN {BUNDLE_LINKS} JOIN game ch ON ch.id = b.other_id "
            f"WHERE {_GAMES} AND r.state = 'resolved' AND s.list = ? AND {game_child_sql('ch')} "
            f"AND ch.id NOT IN (SELECT id FROM game WHERE {STUB_WHERE})")


def title_rows(conn: sqlite3.Connection, *,
               lists: Collection[str] = ("library", "wishlist"),
               statuses: Collection[str] = ("owned",),
               exclude_formats: Collection[str] = (),
               sources: Collection[str] | None = None) -> list[TitleRow]:
    """`sources` limits the rows to those sources (None means every source). A bundle entry also lists each
    game it contains under that game's name, with the bundle copy's status (wishlist: as a wishlist row).
    Rows of one game, source and normalised title are merged. `snapshot_only` says every copy merged into a
    library row comes from a snapshot source."""
    # (title, source, game_id, platforms, from a snapshot source)
    found: list[tuple[str, str, int | None, tuple[str, ...], bool]] = []
    dates = evidence_dates(conn)
    wanted = lambda r: sources is None or r["source_id"] in sources
    if "library" in lists:
        corrections = sources is None or "manual" in sources
        join = copy_join(corrections)
        cols = _LIBRARY_COLS + f", {owner_status_sql(corrections)} AS owner_status"
        for sql in (_own_rows_sql(cols, join), _child_rows_sql(cols, join)):
            for r in conn.execute(sql, ("library",)):
                if wanted(r) and r["status"] in statuses and r["format"] not in exclude_formats:
                    found.append((r["title"], r["status"], r["game_id"], tuple(json.loads(r["platforms"])),
                                  copy_dating(r["source_id"], r["owner_status"], dates)[0]))
    if "wishlist" in lists:
        for sql in (_own_rows_sql("", ""), _child_rows_sql("", "")):
            for r in conn.execute(sql, ("wishlist",)):
                if wanted(r):
                    found.append((r["title"], "wishlist", r["game_id"], (), False))
    merged: dict[tuple[str, str, int | None], tuple[str, set[str], bool]] = {}
    for title, source, game_id, plats, snapshot in found:
        key = (norm(title) or title.strip().casefold(), source, game_id)  # "!!!" and "???" are not one title
        best, seen, dated = merged.get(key, (title, set(), True))
        merged[key] = (min(best, title), seen | set(plats), dated and snapshot)
    order = lambda item: (item[0][0], item[0][1], item[0][2] is not None, item[0][2] or 0)
    return [TitleRow(t, key[1], key[2], tuple(sorted(p)), dated)
            for key, (t, p, dated) in sorted(merged.items(), key=order)]
