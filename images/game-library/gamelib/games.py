"""Games, aliases and relations built from IGDB records (no network; callers pass the records).

A record is one IGDB `games` row (see `gamelib.igdb.GAME_FIELDS`). IGDB ids a record mentions
(`version_parent`, `parent_game`, `remasters`, ...) become local games at once, as stubs with an empty
name and no aliases, which a later `upsert_igdb_game` of that id fills in. That keeps the relations
independent of the order the records arrive in: IGDB lists a remaster on the original, never the other
way round. A stub has no alias, so `candidates()` never offers it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone

from gamelib.match.rules import Candidate
from gamelib.normalize import norm
from gamelib.timeutil import fmt_ts

GAME_TYPES = {0: "main_game", 1: "dlc", 2: "expansion", 3: "bundle", 4: "standalone_expansion",
              5: "mod", 6: "episode", 7: "season", 8: "remake", 9: "remaster", 10: "expanded_game",
              11: "port", 12: "fork", 13: "pack", 14: "update"}
DLC_TYPES = {"dlc", "expansion", "mod", "episode", "season", "pack", "update"}

# IGDB lists a remaster on the original: (listed game, kind, this game)
_LISTED = (("remasters", "remaster_of"), ("remakes", "remake_of"), ("ports", "port_of"),
           ("expanded_games", "expanded_from"))
_IGDB_ALIAS_KINDS = ("name", "alternative", "localization")


def _id(value) -> int | None:
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, int) else None


def _game_type(record: dict) -> str:
    return GAME_TYPES.get(_id(record.get("game_type")), "unknown")


def _release_year(record: dict) -> int | None:
    ts = record.get("first_release_date")
    if not isinstance(ts, (int, float)):
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).year


def _local_id(conn, igdb_id: int, now) -> int:
    """The local game for an IGDB id, created as a stub when it is not known yet."""
    row = conn.execute("SELECT id FROM game WHERE igdb_id = ?", (igdb_id,)).fetchone()
    if row:
        return row["id"]
    return conn.execute("INSERT INTO game (igdb_id, name, updated_at) VALUES (?, '', ?)",
                        (igdb_id, fmt_ts(now))).lastrowid


def _add_alias(conn, game_id: int, text: str | None, kind: str) -> None:
    n = norm(text or "")
    if n and not conn.execute("SELECT 1 FROM alias WHERE game_id = ? AND alias_norm = ?",
                              (game_id, n)).fetchone():
        conn.execute("INSERT INTO alias (game_id, alias_norm, kind) VALUES (?, ?, ?)", (game_id, n, kind))


def _relate(conn, game_id: int, kind: str, other_id: int) -> None:
    if game_id != other_id:
        conn.execute("INSERT OR IGNORE INTO relation (game_id, kind, other_id) VALUES (?, ?, ?)",
                     (game_id, kind, other_id))


def upsert_igdb_game(conn, record: dict, now) -> int:
    gid = _local_id(conn, record["id"], now)
    parent = _id(record.get("version_parent"))
    conn.execute(
        "UPDATE game SET name = ?, slug = ?, game_type = ?, release_year = ?, version_parent = ?, "
        "updated_at = ? WHERE id = ?",
        (record.get("name") or "", record.get("slug"), _game_type(record), _release_year(record),
         _local_id(conn, parent, now) if parent is not None else None, fmt_ts(now), gid))
    conn.execute("DELETE FROM alias WHERE game_id = ? AND kind IN (?, ?, ?)", (gid, *_IGDB_ALIAS_KINDS))
    _add_alias(conn, gid, record.get("name"), "name")
    for alt in record.get("alternative_names") or ():
        _add_alias(conn, gid, alt.get("name"), "alternative")
    for loc in record.get("game_localizations") or ():
        _add_alias(conn, gid, loc.get("name"), "localization")
    link_relations(conn, gid, record, now)
    return gid


def link_relations(conn, game_id: int, record: dict, now=None) -> None:
    """Write the relations a record names. A listed game that is not known yet becomes a stub."""
    now = now or datetime.now(timezone.utc)
    parent = _id(record.get("version_parent"))
    if parent is not None:
        _relate(conn, game_id, "edition_of", _local_id(conn, parent, now))
    parent = _id(record.get("parent_game"))
    if parent is not None:
        _relate(conn, game_id, "parent_game", _local_id(conn, parent, now))
    for field, kind in _LISTED:
        for item in record.get(field) or ():
            other = _id(item)
            if other is not None:
                _relate(conn, _local_id(conn, other, now), kind, game_id)


def add_bundle_contents(conn, bundle_game_id: int, children: list[dict], now) -> None:
    for child in children:
        cid = upsert_igdb_game(conn, child, now)
        if _game_type(child) not in DLC_TYPES | {"bundle"}:
            _relate(conn, bundle_game_id, "bundle_contains", cid)


def provisional_game(conn, source_id: str, source_key: str, title: str, now) -> int:
    row = conn.execute("SELECT id FROM game WHERE provisional_source = ? AND provisional_key = ?",
                       (source_id, source_key)).fetchone()
    if row:
        gid = row["id"]
        conn.execute("UPDATE game SET name = ?, updated_at = ? WHERE id = ?", (title, fmt_ts(now), gid))
    else:
        gid = conn.execute(
            "INSERT INTO game (name, provisional_source, provisional_key, updated_at) VALUES (?, ?, ?, ?)",
            (title, source_id, source_key, fmt_ts(now))).lastrowid
    _add_alias(conn, gid, title, "source")
    return gid


def same_identity(conn, game_id: int) -> frozenset[int]:
    ids = {game_id}
    row = conn.execute("SELECT version_parent FROM game WHERE id = ?", (game_id,)).fetchone()
    parent = row["version_parent"] if row else None
    if parent is not None:
        ids.add(parent)
        ids.update(r[0] for r in conn.execute("SELECT id FROM game WHERE version_parent = ?", (parent,)))
    ids.update(r[0] for r in conn.execute("SELECT id FROM game WHERE version_parent = ?", (game_id,)))
    ids.update(r[0] for r in conn.execute(
        "SELECT other_id FROM relation WHERE game_id = ? AND kind = 'parent_game'", (game_id,)))
    return frozenset(ids)


def candidates(conn, game_ids: Iterable[int] | None = None) -> list[Candidate]:
    rows = conn.execute("SELECT id, name, release_year FROM game "
                        "WHERE id IN (SELECT game_id FROM alias) ORDER BY id").fetchall()
    if game_ids is not None:
        wanted = set(game_ids)
        rows = [r for r in rows if r["id"] in wanted]
    out = []
    for r in rows:
        aliases = tuple((a["alias_norm"], a["kind"]) for a in conn.execute(
            "SELECT alias_norm, kind FROM alias WHERE game_id = ? ORDER BY rowid", (r["id"],)))
        out.append(Candidate(r["id"], r["name"], aliases, r["release_year"], same_identity(conn, r["id"])))
    return out
