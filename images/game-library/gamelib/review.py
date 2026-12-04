"""The review list and the decisions that settle it (spec "Resolving entries to games", "Consumer interface").

**The list** (`review_list`, `pending_count`): active entries whose resolution is `needs_review` or `local`
and not pinned, plus manual corrections whose target copy or entry is gone.

**Decisions** pin the entry's resolution (`pinned = 1`, method `review`); the resolver and ingest never
touch a pinned resolution again, so a decision survives every re-import of the entry, retitled or not
(`resolve.mark_changed`). Each runs in one `BEGIN IMMEDIATE` transaction; the caller does any IGDB fetch
before it.

- `pin_game`: the entry is that game, state `resolved`. The game must be a real game (not a stub, not an
  orphaned provisional game: `answers.game_row`). Another entry's provisional game only once that entry is
  pinned `local` on it (folding two entries of a game IGDB lacks), else `OthersLocalGame`; the entry's own
  provisional game is `keep_local`.
- `pin_igdb`: upserts a fetched IGDB record (and a bundle's contents), then `pin_game`s it.
- `keep_local`: the entry stays its own provisional game, state `local`. It needs a title.
- `ignore`: the existing ignore override (`overrides.set_ignored`) and nothing else, so `/v1/titles`,
  readiness and answers honour it exactly as `PUT /v1/entries/{source}/{key}/ignore`, and lifting the override
  finds the entry's resolution as it was.

An entry with an active ignore override cannot be pinned or kept local (`Ignored`): the override would hide
the decision. Lift it first.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection
from contextlib import contextmanager
from datetime import datetime

from .answers import game_row
from .games import STUB_WHERE, add_bundle_contents, provisional_game, upsert_igdb_game
from .overrides import UnknownEntry, set_ignored
from .readiness import EFFECTIVE_TITLE
from .resolve import basis_of
from .timeutil import fmt_ts
from .titles import ACTIVE, ENTRY_FROM

REVIEW_STATES = ("needs_review", "local")
_LISTED = (f"{ACTIVE} AND r.state IN {REVIEW_STATES} AND r.pinned = 0 "
           "AND e.source_id IN (SELECT value FROM json_each(?))")


class UnknownGame(LookupError):
    pass


class Untitled(ValueError):
    pass


class Ignored(ValueError):
    """The entry has an active ignore override."""


class OthersLocalGame(ValueError):
    """The game is another entry's provisional game: that entry's own title, not a game to pin to."""


def _review_rows(corrections: bool) -> str:
    entries = (
        f"SELECT e.source_id, e.source_key, {EFFECTIVE_TITLE} AS title, r.state, r.method, r.confidence, "
        f"r.rule, r.candidates, NULL AS manual_id, NULL AS copy_id {ENTRY_FROM} WHERE {_LISTED}"
    )
    if not corrections:
        return entries
    return entries + f"""
        UNION ALL
        SELECT e.source_id, e.source_key, {EFFECTIVE_TITLE}, 'lapsed_correction', 'manual', NULL,
               NULL, '[]', m.id, c.copy_id
        {ENTRY_FROM}
        JOIN copy c ON c.source_id=e.source_id AND c.source_key=e.source_key
        JOIN copy_correction m ON m.copy_id=c.copy_id
        WHERE (e.gone_at IS NOT NULL OR c.gone_at IS NOT NULL)
          AND e.source_id IN (SELECT value FROM json_each(?))
        """


def _count(conn, rows: str, params: tuple[str, ...]) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM ({rows})", params).fetchone()[0]


def pending_count(conn: sqlite3.Connection, sources: Collection[str]) -> int:
    corrections = "manual" in sources
    src = json.dumps(sorted(sources))
    return _count(conn, _review_rows(corrections), (src, src) if corrections else (src,))


def review_list(conn: sqlite3.Connection, sources: Collection[str], limit: int, offset: int,
                *, corrections: bool = False) -> tuple[int, list[dict]]:
    """(total, one page) of the review list, by source and key."""
    src = json.dumps(sorted(sources))
    params = (src, src) if corrections else (src,)
    union = _review_rows(corrections)
    rows = conn.execute(f"SELECT * FROM ({union}) ORDER BY source_id, source_key, copy_id LIMIT ? OFFSET ?",
                        (*params, limit, offset)).fetchall()
    items = []
    for r in rows:
        item = {"source": r["source_id"], "key": r["source_key"], "title": r["title"], "state": r["state"],
                "method": r["method"], "confidence": r["confidence"], "rule": r["rule"],
                "candidates": _described(conn, json.loads(r["candidates"]))}
        if r["manual_id"] is not None:
            item.update(manual_id=r["manual_id"], copy_id=r["copy_id"])
        items.append(item)
    return _count(conn, union, params), items


def _described(conn, cands: list[dict]) -> list[dict]:
    """The candidates with their game's `igdb_id`, `game_type` and `release_year`, so same-named games can be
    told apart; a candidate whose game is now a stub or gone is left out (it cannot be picked)."""
    ids = json.dumps(sorted({c["game_id"] for c in cands if isinstance(c.get("game_id"), int)}))
    games = {g["id"]: g for g in conn.execute(
        f"SELECT id, igdb_id, game_type, release_year FROM game WHERE id IN (SELECT value FROM json_each(?)) "
        f"AND NOT ({STUB_WHERE})", (ids,))}
    return [{**c, "igdb_id": g["igdb_id"], "game_type": g["game_type"], "release_year": g["release_year"]}
            for c in cands if (g := games.get(c.get("game_id"))) is not None]


@contextmanager
def _transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _entry(conn, source_id: str, key: str) -> sqlite3.Row:
    row = conn.execute(f"SELECT {EFFECTIVE_TITLE} AS title, e.fields, COALESCE(o.ignored, 0) AS ignored "
                       "FROM entry e LEFT JOIN entry_override o "
                       "ON o.source_id = e.source_id AND o.source_key = e.source_key "
                       "WHERE e.source_id = ? AND e.source_key = ?", (source_id, key)).fetchone()
    if row is None:
        raise UnknownEntry(f"{source_id}/{key}")
    return row


def _decidable(conn, source_id: str, key: str) -> sqlite3.Row:
    """The entry, or UnknownEntry / Ignored."""
    row = _entry(conn, source_id, key)
    if row["ignored"]:
        raise Ignored(f"{source_id}/{key}")
    return row


def require_decidable(conn: sqlite3.Connection, source_id: str, key: str) -> None:
    """UnknownEntry when the entry was never delivered, Ignored when it has an active ignore override."""
    _decidable(conn, source_id, key)


def _write(conn, source_id: str, key: str, *, state: str, game_id: int | None, method: str, pinned: bool,
           now: datetime) -> None:
    entry = _entry(conn, source_id, key)
    basis = basis_of(source_id, entry["title"], json.loads(entry["fields"]))
    conn.execute(
        "INSERT INTO resolution (source_id, source_key, game_id, state, method, basis, pinned, resolved_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source_id, source_key) DO UPDATE SET "
        "game_id = excluded.game_id, state = excluded.state, method = excluded.method, confidence = NULL, "
        "rule = NULL, basis = excluded.basis, pinned = excluded.pinned, attempts = 0, next_try_at = NULL, "
        "resolved_at = excluded.resolved_at",
        (source_id, key, game_id, state, method, basis, int(pinned), fmt_ts(now)))


def _decided(conn, source_id: str, key: str) -> dict:
    r = conn.execute("SELECT r.state, r.pinned, g.id, g.igdb_id, g.name FROM resolution r "
                     "LEFT JOIN game g ON g.id = r.game_id WHERE r.source_id = ? AND r.source_key = ?",
                     (source_id, key)).fetchone()
    game = {"id": r["id"], "igdb_id": r["igdb_id"], "name": r["name"]} if r["id"] is not None else None
    return {"source": source_id, "key": key, "state": r["state"], "pinned": bool(r["pinned"]), "game": game}


def _pin_game(conn, source_id: str, key: str, game_id: int, now: datetime) -> None:
    _decidable(conn, source_id, key)
    try:
        game_row(conn, game_id)
    except KeyError as e:
        raise UnknownGame(game_id) from e
    _write(conn, source_id, key, state="resolved", game_id=game_id, method="review", pinned=True, now=now)


def _local_owner(conn, game_id: int) -> tuple[str, str] | None:
    row = conn.execute("SELECT provisional_source, provisional_key FROM game WHERE id = ?", (game_id,)).fetchone()
    return (row[0], row[1]) if row is not None and row[0] is not None else None


def _kept_local(conn, owner: tuple[str, str], game_id: int) -> bool:
    """The owner entry's resolution is pinned `local` on this, its own provisional game (`keep_local`)."""
    return conn.execute("SELECT 1 FROM resolution WHERE source_id = ? AND source_key = ? AND state = 'local' "
                        "AND pinned = 1 AND game_id = ?", (*owner, game_id)).fetchone() is not None


def pin_game(conn: sqlite3.Connection, source_id: str, key: str, game_id: int, now: datetime) -> dict:
    """Pin to a real game. The entry's own provisional game is the `keep_local` decision. Another entry's is
    allowed only once that entry is pinned `local` on it (two entries of a game IGDB lacks fold onto one game);
    otherwise it is refused (`OthersLocalGame`)."""
    owner = _local_owner(conn, game_id)
    if owner == (source_id, key):
        return keep_local(conn, source_id, key, now)
    with _transaction(conn):
        _decidable(conn, source_id, key)
        if owner is not None and not _kept_local(conn, owner, game_id):
            try:
                game_row(conn, game_id)  # an orphan is unknown (404) before it is someone else's (409)
            except KeyError as e:
                raise UnknownGame(game_id) from e
            raise OthersLocalGame(game_id)
        _pin_game(conn, source_id, key, game_id, now)
        return _decided(conn, source_id, key)


def pin_igdb(conn: sqlite3.Connection, source_id: str, key: str, record: dict, children: list[dict] | None,
             now: datetime) -> dict:
    """`record` is a named IGDB game record the caller fetched; `children` its bundle contents, if any."""
    with _transaction(conn):
        _decidable(conn, source_id, key)
        game_id = upsert_igdb_game(conn, record, now)
        if children is not None:
            add_bundle_contents(conn, game_id, children, now)
        _pin_game(conn, source_id, key, game_id, now)
        return _decided(conn, source_id, key)


def keep_local(conn: sqlite3.Connection, source_id: str, key: str, now: datetime) -> dict:
    with _transaction(conn):
        title = _decidable(conn, source_id, key)["title"]
        if not title:
            raise Untitled(f"{source_id}/{key}")
        game_id = provisional_game(conn, source_id, key, title, now)
        _write(conn, source_id, key, state="local", game_id=game_id, method="review", pinned=True, now=now)
        return _decided(conn, source_id, key)


def ignore(conn: sqlite3.Connection, source_id: str, key: str, now: datetime) -> dict:
    """Sets the ignore override; the resolution row is left as it is (a pin stays, for after un-ignoring)."""
    with _transaction(conn):
        set_ignored(conn, source_id, key, True, now)
        held = conn.execute("SELECT pinned FROM resolution WHERE source_id = ? AND source_key = ?",
                            (source_id, key)).fetchone()
        return {"source": source_id, "key": key, "state": "ignored",
                "pinned": bool(held is not None and held["pinned"]), "game": None}
