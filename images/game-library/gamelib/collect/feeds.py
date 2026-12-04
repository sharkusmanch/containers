"""Turn the bytes of the published wishlist files into a Snapshot, or refuse them.

Pure: no network, no database. Every parser raises FeedProblem, never another
exception, for bytes that are not UTF-8 JSON of the expected shape.
"""
import hashlib
import json
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime


class FeedProblem(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Status:
    attempt_at: str
    outcome: str
    error: str | None
    generation: str | None


@dataclass(frozen=True)
class Snapshot:
    generation: str
    entries: list[dict]
    completeness: dict


def _load(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise FeedProblem("not JSON") from None


def _shape():
    return FeedProblem("unexpected shape")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _opt_str(d: dict, key: str) -> str | None:
    v = d.get(key)
    if v is not None and not isinstance(v, str):
        raise _shape()
    return v


def parse_status(raw: bytes | None) -> Status | None:
    if raw is None:
        return None
    doc = _load(raw)
    if not isinstance(doc, dict):
        raise _shape()
    attempt_at = doc.get("attempt_at")
    if not isinstance(attempt_at, str) or doc.get("outcome") not in ("ok", "failed"):
        raise _shape()
    return Status(attempt_at, doc["outcome"], _opt_str(doc, "error"), _opt_str(doc, "generation"))


def steam_snapshot(raw: bytes) -> Snapshot:
    doc = _load(raw)
    if not isinstance(doc, dict):
        raise _shape()
    generation, games, counts = doc.get("generated_at"), doc.get("games"), doc.get("counts")
    unfetched = doc.get("unfetched", [])
    if (not isinstance(generation, str) or not isinstance(games, list) or not isinstance(counts, dict)
            or not _is_int(counts.get("wishlisted")) or not isinstance(unfetched, list)
            or not all(_is_int(a) for a in unfetched)):
        raise _shape()
    entries = []
    for g in games:
        if not isinstance(g, dict) or not _is_int(g.get("appid")) or not isinstance(g.get("type"), str):
            raise _shape()
        name = g.get("name")
        if name is not None and not isinstance(name, str):
            raise _shape()
        if not name or not name.strip():  # no name: an id-only entry with no kind, like an unfetched id
            entries.append({"key": str(g["appid"]), "title": "", "fields": {"appid": g["appid"]}})
            continue
        entries.append({"key": str(g["appid"]), "title": name, "kind": g["type"],
                        "fields": {"appid": g["appid"]}})
    entries += [{"key": str(a), "title": "", "fields": {"appid": a}} for a in unfetched]
    return Snapshot(generation, entries, {"proof": "ids", "expected": counts["wishlisted"]})


def _xbox_entries(raw_list: bytes) -> list[dict]:
    records = _load(raw_list)
    if not isinstance(records, list):
        raise _shape()
    entries = []
    for r in records:
        if not isinstance(r, dict) or not isinstance(r.get("productId"), str) or not isinstance(r.get("title"), str):
            raise _shape()
        entries.append({"key": r["productId"], "title": r["title"], "kind": r.get("productKind"), "fields": {
            "platforms": r.get("platforms"), "added": r.get("added"),
            "game_pass": r.get("gamePass"), "game_pass_at_launch": r.get("gamePassAtLaunch")}})
    return entries


def xbox_snapshot(raw_list: bytes, raw_meta: bytes | None, modified: str | None) -> Snapshot:
    entries = _xbox_entries(raw_list)
    if raw_meta is not None:
        meta = _load(raw_meta)
        if (not isinstance(meta, dict) or not isinstance(meta.get("generated_at"), str)
                or not _is_int(meta.get("count")) or not isinstance(meta.get("sha256"), str)):
            raise _shape()
        if hashlib.sha256(raw_list).hexdigest() != meta["sha256"].lower():
            raise FeedProblem("feed and metadata disagree")
        return Snapshot(meta["generated_at"], entries, {"proof": "count", "expected": meta["count"]})
    if not modified:
        raise _shape()
    try:
        when = parsedate_to_datetime(modified)
    except (TypeError, ValueError):
        raise _shape() from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return Snapshot(when.isoformat(), entries, {"proof": "none"})
