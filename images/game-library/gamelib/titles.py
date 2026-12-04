"""Flat title list: what the consumer matches titles against."""
import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

from .normalize import norm
from .readiness import EFFECTIVE_TITLE


@dataclass(frozen=True)
class TitleRow:
    title: str
    source: str
    game_id: int | None
    platforms: tuple[str, ...]

    def as_dict(self) -> dict:
        return {"title": self.title, "source": self.source,
                "game_id": self.game_id, "platforms": list(self.platforms)}


_BASE = f"""
FROM entry e
JOIN source s ON s.id = e.source_id
LEFT JOIN entry_override o ON o.source_id = e.source_id AND o.source_key = e.source_key
"""
_WHERE = f"""
WHERE e.gone_at IS NULL AND COALESCE(o.ignored, 0) = 0 AND e.kind = 'game'
  AND {EFFECTIVE_TITLE} <> ''
"""


def title_rows(conn: sqlite3.Connection, *,
               lists: Collection[str] = ("library", "wishlist"),
               statuses: Collection[str] = ("owned",),
               exclude_formats: Collection[str] = (),
               sources: Collection[str] | None = None) -> list[TitleRow]:
    """`sources` limits the rows to those sources (None means every source)."""
    found: list[tuple[str, str, tuple[str, ...]]] = []  # (title, source, platforms)
    wanted = lambda r: sources is None or r["source_id"] in sources
    if "library" in lists:
        for r in conn.execute(
                f"SELECT e.source_id, {EFFECTIVE_TITLE} AS title, c.status, c.format, c.platforms "
                f"{_BASE} JOIN copy c ON c.source_id = e.source_id AND c.source_key = e.source_key "
                f"{_WHERE} AND s.list = 'library' AND c.gone_at IS NULL"):
            if wanted(r) and r["status"] in statuses and r["format"] not in exclude_formats:
                found.append((r["title"], r["status"], tuple(json.loads(r["platforms"]))))
    if "wishlist" in lists:
        for r in conn.execute(
                f"SELECT e.source_id, {EFFECTIVE_TITLE} AS title {_BASE} {_WHERE} AND s.list = 'wishlist'"):
            if wanted(r):
                found.append((r["title"], "wishlist", ()))
    merged: dict[tuple[str, str], tuple[str, set[str]]] = {}
    for title, source, plats in found:
        key = (norm(title) or title.strip().casefold(), source)  # "!!!" and "???" are not one title
        best, seen = merged.get(key, (title, set()))
        merged[key] = (min(best, title), seen | set(plats))
    return [TitleRow(t, key[1], None, tuple(sorted(p)))
            for key, (t, p) in sorted(merged.items())]
