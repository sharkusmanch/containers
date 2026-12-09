"""Confirmed Xbox copies suitable for the downstream collection writer."""
from collections import defaultdict
from datetime import date
import json
import sqlite3

from .normalize import norm
from .readiness import EFFECTIVE_TITLE
from .resolve import EFFECTIVE_KIND
from .titles import ACTIVE, ATTACHED, ENTRY_FROM, copy_join

XBOX_PLATFORMS = {"xbox-one", "xbox-series", "xbox-360"}
# The seed may identify the title and its release. Its old possession status cannot authorize a write.
_CONFIRMED = f"""{ENTRY_FROM}
    {copy_join(True)}
    JOIN copy original ON original.copy_id = c.copy_id
    LEFT JOIN copy_correction m ON m.copy_id = c.copy_id
    WHERE {ACTIVE} AND {ATTACHED} AND {EFFECTIVE_KIND} = 'game'
    AND (r.state = 'resolved' OR (r.state = 'local' AND r.pinned = 1))
    AND g.name <> '' AND {EFFECTIVE_TITLE} <> ''"""


def _date(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def xbox_rows(conn: sqlite3.Connection, include_seed: bool) -> list[dict]:
    rows = conn.execute(f"""
        SELECT g.id AS game_id, g.release_year, {EFFECTIVE_TITLE} AS title, e.source_id, e.source_key,
               e.fields, e.title AS seed_title, original.platforms AS original_platforms,
               c.platforms, c.status, c.format,
               json_extract(m.fields, '$.status') AS manual_status,
               json_type(m.fields, '$.platforms') IS NOT NULL AS manual_platforms
        {_CONFIRMED} AND e.source_id IN ('manual', 'xbox-microsoft', 'xbox-ta')
    """)
    seed = defaultdict(set)
    legacy_games = set()
    release_dates = defaultdict(set)
    copies = set()
    years: dict[int, int | None] = {}  # IGDB's first release year on any platform, per game
    for row in rows:
        platforms = tuple(sorted(set(json.loads(row["platforms"])) & XBOX_PLATFORMS))
        if not platforms:
            continue
        gid, title = row["game_id"], row["title"]
        years[gid] = row["release_year"]
        if row["source_id"] == "xbox-ta":
            if not include_seed:
                continue
            original_plats = set(json.loads(row["original_platforms"]))
            if "xbox-360" in original_plats:
                legacy_games.add(gid)
            key = row["source_key"]
            if key.isascii() and key.isdecimal() and len(key) <= 16 and int(key) > 0:
                evidence = (int(key), _date(json.loads(row["fields"]).get("released")))
                if evidence[1]:
                    release_dates[gid, norm(row["seed_title"])].add(evidence[1])
                for platform in platforms:
                    if platform in original_plats:
                        seed[gid, norm(row["seed_title"]), platform].add(evidence)
            if row["manual_status"] != "owned":
                continue
        if row["status"] == "owned" and row["format"] in ("digital", "disc", "disc-to-digital", "unknown"):
            for platform in platforms:
                ms_compatibility = row["source_id"] == "xbox-microsoft" and not row["manual_platforms"]
                copies.add((gid, title, platform, row["format"], ms_compatibility, row["release_year"]))

    # IGDB bundle links are platform-neutral. Export the directly licensed item only.
    exported = set()
    for gid, title, platform, fmt, ms_compatibility, year in copies:
        facts = seed.get((gid, norm(title), platform), set())
        if len(facts) > 1:
            continue  # the writer could apply the wrong legacy override
        ta_id, released = next(iter(facts), (None, None))
        # ConsoleGen8/9 are compatible consoles, not evidence of a native release.
        # A matching TA title/date on one generation cannot identify the purchased SKU.
        if ms_compatibility and platform != "xbox-360":
            if gid in legacy_games or (year is not None and year <= 2013):
                continue
            if len(release_dates[gid, norm(title)]) > 1:
                continue
        exported.add((gid, title, platform, fmt, ta_id, released))
    return [{"game_id": gid, "title": title, "platforms": [platform], "format": fmt,
             "ta_id": ta_id, "released": released, "release_year": years[gid]}
            for gid, title, platform, fmt, ta_id, released in sorted(exported)]
