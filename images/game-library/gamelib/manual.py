"""Write individual manual copies, corrections and aliases."""
import json
import re
import sqlite3
from collections.abc import Collection
from datetime import date, datetime
from uuid import uuid4

from .answers import game_row
from .copies import FORMATS, STATUSES, store_copy
from .games import add_alias
from .mapping import Copy
from .normalize import norm
from .resolve import mark_changed
from .timeutil import fmt_ts
from .titles import ACTIVE, ENTRY_FROM

SOURCE = "manual"
_STOREFRONTS = ("microsoft-store", "steam", "playstation-store", "nintendo-eshop", "retail", "romm", "other")
_PLATFORMS = {
    "xbox": "xbox", "xbox-360": "xbox", "xbox-one": "xbox", "xbox-series": "xbox",
    "windows": "pc",
    "ps5": "playstation", "ps4": "playstation", "ps3": "playstation",
    "switch": "nintendo", "switch-2": "nintendo",
}
_COPY_FIELDS = {"format", "status", "platforms", "storefront", "status_detail", "acquired_at"}
_OPTION_FIELDS = {"format": FORMATS, "status": STATUSES, "storefront": _STOREFRONTS}


class Invalid(ValueError):
    pass


class Missing(LookupError):
    def __init__(self, code: str):
        self.code = code


class Conflict(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _text(value, name: str, *, blank: bool = False) -> str:
    if not isinstance(value, str) or "\0" in value or (not blank and not value.strip()):
        raise Invalid(f"{name} must be {'a string' if blank else 'a nonblank string'}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as e:
        raise Invalid(f"{name} must be valid Unicode") from e
    return value.strip()


def _fields(payload, *, standalone: bool) -> dict:
    allowed = _COPY_FIELDS | ({"title"} if standalone else set())
    if not isinstance(payload, dict) or not payload or set(payload) - allowed:
        raise Invalid("give one or more supported manual copy fields")
    result = {}
    for key, value in payload.items():
        if key in _OPTION_FIELDS:
            if value not in _OPTION_FIELDS[key]:
                raise Invalid(f"{key} must be one of {', '.join(_OPTION_FIELDS[key])}")
        elif key == "platforms":
            if not isinstance(value, list) or any(
                not isinstance(platform, str) or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", platform) is None
                for platform in value
            ):
                raise Invalid("platforms must be a list of lowercase platform slugs")
            value = list(dict.fromkeys(value))
        elif key == "acquired_at":
            if value is not None:
                try:
                    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                        raise ValueError()
                    date.fromisoformat(value)
                except ValueError as e:
                    raise Invalid("acquired_at must be a YYYY-MM-DD date or null") from e
        elif key == "title" or value is not None:  # only status_detail can also be null
            value = _text(value, key, blank=(key == "status_detail"))
        result[key] = value
    return result


def _families(platforms) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_PLATFORMS[p] for p in platforms if p in _PLATFORMS))


def _save(conn: sqlite3.Connection, record_id: str, values: dict, now: datetime) -> None:
    platforms = tuple(values.get("platforms", ()))
    copy = Copy(values["format"], values.get("status", "owned"), values.get("status_detail"),
                values.get("storefront", "other"), platforms, _families(platforms), "observed",
                "manual", values.get("acquired_at"))
    ts = fmt_ts(now)
    conn.execute(
        "INSERT INTO entry (source_id, source_key, title, first_seen, last_seen) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id, source_key) DO UPDATE SET title=excluded.title, last_seen=excluded.last_seen",
        (SOURCE, record_id, values["title"], ts, ts))
    cid = store_copy(conn, SOURCE, record_id, copy)
    conn.execute("UPDATE copy SET gone_at=? WHERE source_id=? AND source_key=? AND copy_id<>? AND gone_at IS NULL",
                 (ts, SOURCE, record_id, cid))
    mark_changed(conn, SOURCE, record_id, now)


def _new_correction(conn: sqlite3.Connection, record_id: str, target: str, fields: dict,
                    sources: Collection[str]) -> None:
    row = conn.execute(
        f"SELECT e.source_id {ENTRY_FROM} JOIN copy c ON c.source_id=e.source_id AND c.source_key=e.source_key "
        f"WHERE c.copy_id=? AND c.gone_at IS NULL AND {ACTIVE} AND s.list='library'",
        (target,)).fetchone()
    if row is None or row["source_id"] == SOURCE or row["source_id"] not in sources:
        raise Missing("unknown_copy")
    saved = conn.execute("INSERT INTO copy_correction (id, copy_id, fields) VALUES (?, ?, ?) "
                         "ON CONFLICT(copy_id) DO NOTHING",
                         (record_id, target, _correction_fields(fields))).rowcount
    if not saved:
        raise Conflict("copy_already_corrected", "edit the existing correction for this copy")


def _correction_fields(fields: dict) -> str:
    if "platforms" in fields:
        fields = {**fields, "platform_families": _families(fields["platforms"])}
    return json.dumps(fields)


def create(conn: sqlite3.Connection, payload, sources: Collection[str], now: datetime) -> str:
    if not isinstance(payload, dict):
        raise Invalid("body must be a JSON object")
    is_correction = "copy_id" in payload
    values = payload.copy()
    target = _text(values.pop("copy_id"), "copy_id") if is_correction else None
    fields = _fields(values, standalone=not is_correction)
    if not is_correction and not {"title", "format"} <= fields.keys():
        raise Invalid("a new copy requires title and format")

    record_id = uuid4().hex
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if is_correction:
            _new_correction(conn, record_id, target, fields, sources)
        else:
            _save(conn, record_id, fields, now)
    return record_id


def edit(conn: sqlite3.Connection, record_id: str, payload, now: datetime) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        correction = conn.execute("SELECT fields FROM copy_correction WHERE id=?", (record_id,)).fetchone()
        if correction is not None:
            fields = json.loads(correction["fields"])
            fields.update(_fields(payload, standalone=False))
            conn.execute("UPDATE copy_correction SET fields=? WHERE id=?", (_correction_fields(fields), record_id))
            return
        copy = conn.execute(
            "SELECT e.title, c.format, c.status, c.platforms, c.storefront, c.status_detail, c.acquired_at "
            "FROM entry e JOIN copy c ON c.source_id=e.source_id AND c.source_key=e.source_key "
            "WHERE e.source_id=? AND e.source_key=? AND e.gone_at IS NULL AND c.gone_at IS NULL",
            (SOURCE, record_id)).fetchone()
        if copy is None:
            raise Missing("unknown_manual_record")
        values = dict(copy)
        values["platforms"] = json.loads(values["platforms"])
        values.update(_fields(payload, standalone=True))
        _save(conn, record_id, values, now)


def delete(conn: sqlite3.Connection, record_id: str, now: datetime) -> None:
    ts = fmt_ts(now)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("DELETE FROM copy_correction WHERE id=?", (record_id,)).rowcount:
            return
        removed = conn.execute("UPDATE entry SET gone_at=? WHERE source_id=? AND source_key=? AND gone_at IS NULL",
                               (ts, SOURCE, record_id)).rowcount
        if not removed:
            raise Missing("unknown_manual_record")
        conn.execute("UPDATE copy SET gone_at=? WHERE source_id=? AND source_key=? AND gone_at IS NULL",
                     (ts, SOURCE, record_id))


def alias(conn: sqlite3.Connection, payload) -> dict:
    if not isinstance(payload, dict) or set(payload) != {"game_id", "alias"}:
        raise Invalid("give game_id and alias")
    game_id = payload["game_id"]
    if type(game_id) is not int or not 0 < game_id < 2**63:
        raise Invalid("game_id must be a positive integer")
    text = _text(payload["alias"], "alias")
    normalized = norm(text)
    if not normalized:
        raise Invalid("alias must contain a letter or number")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            game = game_row(conn, game_id)
        except KeyError as e:
            raise Missing("unknown_game") from e
        if game["provisional_source"] is not None and not conn.execute(
            "SELECT 1 FROM game g JOIN resolution r ON r.source_id=g.provisional_source "
            "AND r.source_key=g.provisional_key AND r.game_id=g.id "
            "WHERE g.id=? AND r.state='local' AND r.pinned=1", (game_id,),
        ).fetchone():
            raise Conflict("unstable_game", "resolve this game or keep it local before adding an alias")
        add_alias(conn, game_id, text, "manual")
    return {"game_id": game_id, "alias": normalized}
