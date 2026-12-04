"""Games, aliases and relations built from IGDB records (no network; callers pass the records).

A record is one IGDB `games` row (see `gamelib.igdb.GAME_FIELDS`). IGDB ids a record mentions
(`version_parent`, `parent_game`, `remasters`, ...) become local games at once, as stubs with an empty
name and no aliases, which a later `upsert_igdb_game` of that id fills in. That keeps the relations
independent of the order the records arrive in: IGDB lists a remaster on the original, never the other
way round.

A stub is recognised by its empty name (`STUB_WHERE`, `is_stub`); a stub has no alias, so `candidates()`
never offers it. A new stub's `updated_at` is the epoch so it never looks fresh; once the resolver has asked
IGDB for it and got no record, it holds the time of that request and stays a stub. A record without a name
never turns a game into anything but a stub (or changes a real game). `stub_igdb_ids` lists the stubs a
resolver should back-fill.

Every public writer runs inside a SAVEPOINT, so a failing call leaves nothing behind, standalone or inside
a caller's transaction. Relations other than `edition_of` are add-only: a record never removes one.
"""

from __future__ import annotations

from collections.abc import Iterable
import json
from contextlib import contextmanager
from datetime import datetime, timezone

from gamelib.match.rules import Candidate
from gamelib.normalize import norm
from gamelib.timeutil import fmt_ts

GAME_TYPES = {0: "main_game", 1: "dlc", 2: "expansion", 3: "bundle", 4: "standalone_expansion",
              5: "mod", 6: "episode", 7: "season", 8: "remake", 9: "remaster", 10: "expanded_game",
              11: "port", 12: "fork", 13: "pack", 14: "update"}
DLC_TYPES = {"dlc", "expansion", "mod", "episode", "season", "pack", "update"}
DLC_SQL = ", ".join(f"'{t}'" for t in sorted(DLC_TYPES))  # for `game_type IN (...)`
# Every child a bundle links, whatever its type was when linked; readers decide by its current type.
BUNDLE_LINKS = "('bundle_contains', 'bundle_contains_dlc')"


def game_child_sql(alias: str) -> str:
    """SQL: the linked bundle child `alias` is a game child by its current type (not a DLC type, not a bundle)."""
    return f"{alias}.game_type NOT IN ({DLC_SQL}, 'bundle')"

# IGDB lists a remaster on the original: (listed game, kind, this game)
_LISTED = (("remasters", "remaster_of"), ("remakes", "remake_of"), ("ports", "port_of"),
           ("expanded_games", "expanded_from"))
_IGDB_ALIAS_KINDS = ("name", "alternative", "localization")
_STRENGTH = {"name": 0, "source": 1, "alternative": 2, "localization": 3, "manual": 4}  # lower wins

# SQL for "this game row is a stub": an IGDB id a record mentioned, not yet fetched. (A real game
# always has a name, and a provisional game has no IGDB id.)
STUB_WHERE = "name = '' AND igdb_id IS NOT NULL"
_EPOCH = fmt_ts(datetime(1970, 1, 1, tzinfo=timezone.utc))


def is_stub(row_or_name) -> bool:
    """True for a stub game (see `STUB_WHERE`): a game row/dict, or just a name (then only the name is checked)."""
    if isinstance(row_or_name, str):
        return row_or_name == ""
    return row_or_name["name"] == "" and row_or_name["igdb_id"] is not None


@contextmanager
def _atomic(conn, name: str):
    """All-or-nothing: its own transaction when none is open, else a SAVEPOINT in the caller's."""
    own = not conn.in_transaction
    conn.execute("BEGIN IMMEDIATE" if own else f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        if conn.in_transaction:  # a dead transaction (disk full, I/O error) must not mask the cause
            conn.execute("ROLLBACK" if own else f"ROLLBACK TO {name}")
            if not own:
                conn.execute(f"RELEASE {name}")
        raise
    conn.execute("COMMIT" if own else f"RELEASE {name}")


def _id(value) -> int | None:
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, int) else None


def _game_type(record: dict) -> str:
    return GAME_TYPES.get(_id(record.get("game_type")), "unknown")


def record_type(record: dict) -> str:
    """The game type an IGDB record would be stored with (`GAME_TYPES` names; "unknown" when absent)."""
    return _game_type(record)


def _release_year(record: dict) -> int | None:
    ts = record.get("first_release_date")
    if not isinstance(ts, (int, float)):
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).year


def _local_id(conn, igdb_id: int) -> int:
    """The local game for an IGDB id, created as a stub (epoch `updated_at`) when it is not known yet."""
    row = conn.execute("SELECT id FROM game WHERE igdb_id = ?", (igdb_id,)).fetchone()
    if row:
        return row["id"]
    return conn.execute("INSERT INTO game (igdb_id, name, updated_at) VALUES (?, '', ?)",
                        (igdb_id, _EPOCH)).lastrowid


def _add_alias(conn, game_id: int, text: str | None, kind: str) -> None:
    """Store an alias. Among the IGDB-owned kinds one row per (game, text) stays, the stronger kind; a
    `source` or `manual` row is the user's and is never replaced or deleted for an IGDB kind."""
    n = norm(text or "")
    if not n:
        return
    if kind in _IGDB_ALIAS_KINDS:
        held = conn.execute("SELECT kind FROM alias WHERE game_id = ? AND alias_norm = ? AND kind IN (?, ?, ?)",
                            (game_id, n, *_IGDB_ALIAS_KINDS)).fetchone()
        if held:
            if _STRENGTH[held["kind"]] <= _STRENGTH[kind]:
                return
            conn.execute("DELETE FROM alias WHERE game_id = ? AND alias_norm = ? AND kind = ?",
                         (game_id, n, held["kind"]))
    conn.execute("INSERT OR IGNORE INTO alias (game_id, alias_norm, kind) VALUES (?, ?, ?)", (game_id, n, kind))


def _relate(conn, game_id: int, kind: str, other_id: int) -> None:
    if game_id != other_id:
        conn.execute("INSERT OR IGNORE INTO relation (game_id, kind, other_id) VALUES (?, ?, ?)",
                     (game_id, kind, other_id))


def upsert_igdb_game(conn, record: dict, now) -> int:
    with _atomic(conn, "gl_upsert"):
        gid = _local_id(conn, record["id"])
        if not record.get("name"):  # a nameless record changes nothing: no fields, aliases or relations
            return gid
        parent = _id(record.get("version_parent"))
        conn.execute(
            "UPDATE game SET name = ?, slug = ?, game_type = ?, release_year = ?, version_parent = ?, "
            "updated_at = ? WHERE id = ?",
            (record["name"], record.get("slug"), _game_type(record), _release_year(record),
             _local_id(conn, parent) if parent is not None else None, fmt_ts(now), gid))
        conn.execute("DELETE FROM alias WHERE game_id = ? AND kind IN (?, ?, ?)", (gid, *_IGDB_ALIAS_KINDS))
        _add_alias(conn, gid, record["name"], "name")
        for alt in record.get("alternative_names") or ():
            _add_alias(conn, gid, alt.get("name"), "alternative")
        for loc in record.get("game_localizations") or ():
            _add_alias(conn, gid, loc.get("name"), "localization")
        link_relations(conn, gid, record, now)
        return gid


def link_relations(conn, game_id: int, record: dict, now) -> None:
    """Write the relations a record names; a listed game not known yet becomes a stub.

    `edition_of` follows the record (a changed `version_parent` replaces it); every other kind is add-only.
    """
    with _atomic(conn, "gl_link"):
        conn.execute("DELETE FROM relation WHERE game_id = ? AND kind = 'edition_of'", (game_id,))
        parent = _id(record.get("version_parent"))
        if parent is not None:
            _relate(conn, game_id, "edition_of", _local_id(conn, parent))
        parent = _id(record.get("parent_game"))
        if parent is not None:
            _relate(conn, game_id, "parent_game", _local_id(conn, parent))
        for field, kind in _LISTED:
            for item in record.get(field) or ():
                other = _id(item)
                if other is not None:
                    _relate(conn, _local_id(conn, other), kind, game_id)


def add_bundle_contents(conn, bundle_game_id: int, children: list[dict], now) -> None:
    with _atomic(conn, "gl_bundle"):
        for child in children:
            cid = upsert_igdb_game(conn, child, now)
            kind = _game_type(child)
            if kind in DLC_TYPES:  # recorded so a DLC-only bundle can be told from one not fetched yet
                _relate(conn, bundle_game_id, "bundle_contains_dlc", cid)
            elif kind != "bundle":
                _relate(conn, bundle_game_id, "bundle_contains", cid)


def provisional_game(conn, source_id: str, source_key: str, title: str, now) -> int:
    if not title or not title.strip():
        raise ValueError("a provisional game needs a title")
    with _atomic(conn, "gl_provisional"):
        row = conn.execute("SELECT id FROM game WHERE provisional_source = ? AND provisional_key = ?",
                           (source_id, source_key)).fetchone()
        if row:
            gid = row["id"]
            conn.execute("UPDATE game SET name = ?, updated_at = ? WHERE id = ?", (title, fmt_ts(now), gid))
        else:
            gid = conn.execute(
                "INSERT INTO game (name, provisional_source, provisional_key, updated_at) VALUES (?, ?, ?, ?)",
                (title, source_id, source_key, fmt_ts(now))).lastrowid
        conn.execute("DELETE FROM alias WHERE game_id = ? AND kind = 'source'", (gid,))
        _add_alias(conn, gid, title, "source")
        return gid


def stub_igdb_ids(conn, limit: int, older_than: datetime | None = None) -> list[int]:
    """IGDB ids of stub games, oldest first, for the resolver to fetch; with `older_than`, only stubs whose
    `updated_at` is at or before it (a stub IGDB did not return waits before it is asked for again)."""
    cutoff = fmt_ts(older_than) if older_than is not None else None
    return [r[0] for r in conn.execute(
        f"SELECT igdb_id FROM game WHERE {STUB_WHERE} AND (? IS NULL OR updated_at <= ?) "
        "ORDER BY updated_at, id LIMIT ?", (cutoff, cutoff, limit))]


def _identity_maps(conn):
    parent_of = {r[0]: r[1] for r in conn.execute("SELECT id, version_parent FROM game "
                                                  "WHERE version_parent IS NOT NULL")}
    editions: dict[int, set[int]] = {}
    for gid, parent in parent_of.items():
        editions.setdefault(parent, set()).add(gid)
    parent_game: dict[int, set[int]] = {}
    for gid, other in conn.execute("SELECT game_id, other_id FROM relation WHERE kind = 'parent_game'"):
        parent_game.setdefault(gid, set()).add(other)
    return parent_of, editions, parent_game


def _identity(game_id: int, maps) -> frozenset[int]:
    parent_of, editions, parent_game = maps
    ids = {game_id} | editions.get(game_id, set())
    parent = parent_of.get(game_id)
    if parent is not None:
        ids |= {parent} | editions.get(parent, set())
    # parent_game is one-way on purpose: rules.py folds two candidates only when each is in the other's
    # same_identity, so a DLC or expansion never folds into its base game. Do not "fix" the symmetry.
    ids |= parent_game.get(game_id, set())
    return frozenset(ids)


def same_identity(conn, game_id: int) -> frozenset[int]:
    return _identity(game_id, _identity_maps(conn))


def same_identities(conn, game_ids: Iterable[int]) -> frozenset[int]:
    """The union of each game's `same_identity`, reading the identity maps once for all of them."""
    game_ids = list(game_ids)
    if not game_ids:
        return frozenset()
    maps = _identity_maps(conn)
    return frozenset().union(*(_identity(g, maps) for g in game_ids))


def candidates(conn, game_ids: Iterable[int] | None = None) -> list[Candidate]:
    sql = "SELECT id, name, release_year FROM game WHERE id IN (SELECT game_id FROM alias)"
    args: tuple = ()
    if game_ids is not None:
        sql += " AND id IN (SELECT value FROM json_each(?))"
        args = (json.dumps(sorted(set(game_ids))),)
    rows = conn.execute(sql + " ORDER BY id", args).fetchall()
    wanted = [r["id"] for r in rows]
    aliases: dict[int, dict[str, str]] = {}
    for a in conn.execute("SELECT game_id, alias_norm, kind FROM alias WHERE game_id IN "
                          "(SELECT value FROM json_each(?)) ORDER BY rowid", (json.dumps(wanted),)):
        held = aliases.setdefault(a["game_id"], {})  # one entry per text, its strongest kind
        if a["alias_norm"] not in held or _STRENGTH[a["kind"]] < _STRENGTH[held[a["alias_norm"]]]:
            held[a["alias_norm"]] = a["kind"]
    maps = _identity_maps(conn)
    return [Candidate(r["id"], r["name"], tuple(aliases[r["id"]].items()), r["release_year"], _identity(r["id"], maps))
            for r in rows]
