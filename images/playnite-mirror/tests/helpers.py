"""Builders for pushes and ops, shared by the store and API tests."""
import itertools
from datetime import UTC, datetime, timedelta

PUB = frozenset({"publish", "state", "read"})
SUB = frozenset({"state", "read"})
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
STEAM = "cb91dfc9-b977-43bf-8e70-55f46e410fab"
ROMM = "9700aa21-447d-41b4-a989-acd38f407d9f"
KEY = f"{STEAM}:1145360"
SHA_A = "a" * 64
SHA_B = "b" * 64

_ids = itertools.count(1)


def k(n) -> str:
    return f"{STEAM}:{n}"


def ts(minutes: float = 0) -> str:
    t = NOW + timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def op(field, value, at=None, base=None, **extra) -> dict:
    """A field op with a fresh op_id; `at` is minutes from NOW on the host clock."""
    return {"op_id": f"op-{next(_ids)}", "field": field, "value": value,
            "changed_at": ts(at or 0), "base_rev": base, **extra}


def cat(name, present=True, at=None, base=None, **extra) -> dict:
    return {"op_id": f"op-{next(_ids)}", "field": "category", "name": name, "present": present,
            "changed_at": ts(at or 0), "base_rev": base, **extra}


def game(*ops, key=KEY, **extra) -> dict:
    return {"game_key": key, "ops": list(ops), **extra}


def body(store, games, **extra) -> dict:
    return {"mirror_id": store.mirror_id(), "sent_at": ts(0), "cursor": 0, "bulk": False,
            "games": games, **extra}


def push(store, *games, host="apollo", scopes=None, now=NOW, **extra) -> dict:
    if scopes is None:
        scopes = PUB if host == "apollo" else SUB
    status, response = store.apply_push(host, scopes, body(store, list(games), **extra), now)
    assert status == 200, response
    return response


def results(response) -> list[tuple]:
    return [o["result"] for g in response["results"] for o in g["ops"]]


def first(response) -> dict:
    return response["results"][0]["ops"][0]
