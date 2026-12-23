"""The operations model: per-field revisions, idempotency and the merge rules."""
import asyncio
import hashlib
import io
import json
import threading
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import (
    KEY,
    NOW,
    PUB,
    ROMM,
    SHA_A,
    SHA_B,
    STEAM,
    body,
    cat,
    first,
    game,
    k,
    op,
    push,
    results,
    ts,
)
from PIL import Image

from mirror import api as api_mod
from mirror import blobs as blobs_mod
from mirror.api import create_app
from mirror.config import Config
from mirror.records import Store

TOKENS = "apollo:publish+state+read=aaa,ally-x20:state+read=bbb,agent:read=ccc"
APOLLO = {"Authorization": "Bearer aaa"}
ALLY = {"Authorization": "Bearer bbb"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "mirror.sqlite")
    yield s
    s.close()


def make_client(tmp_path, **env):
    config = Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_DB": str(tmp_path / "api.sqlite"),
                              "MIRROR_BLOBS": str(tmp_path / "blobs"),
                              "MIRROR_CACHE": str(tmp_path / "cache"), **env})
    return TestClient(create_app(config))


@pytest.fixture
def client(tmp_path):
    c = make_client(tmp_path)
    yield c
    c.app.state.store.close()


def field(store, name, key=KEY):
    return store.get(key)["fields"][name]


def category(store, name, key=KEY):
    return next(c for c in store.get(key)["categories"] if c["name"] == name)


# ---- idempotency -----------------------------------------------------------------------------

def test_op_idempotent_replay(store):
    edit = op("favorite", True)
    one = push(store, game(edit))
    two = push(store, game(edit), now=NOW + timedelta(minutes=5))
    assert first(two) == first(one) == {
        "op_id": edit["op_id"], "result": "accepted", "rev": 1, "changed_at": ts(0)}
    assert two["seq"] == one["seq"] == 1
    assert field(store, "favorite")["rev"] == 1
    assert [e["op_id"] for e in store.history(KEY, 10)] == [edit["op_id"]]


def test_replayed_refusal_stays_final(store):
    push(store, game(op("favorite", True)))
    stale = op("favorite", False, at=-10)
    assert first(push(store, game(stale)))["result"] == "older"
    push(store, game(op("favorite", True, base=1)))
    # Re-sent with a base that would now fast-forward: the stored result still stands.
    again = first(push(store, game({**stale, "base_rev": 2})))
    assert again["result"] == "older" and again["rev"] == 1 and again["value"] is True


def test_same_op_twice_in_one_push_applies_once(store):
    edit = op("notes", "x")
    r = push(store, game(edit, edit))
    assert results(r) == ["accepted", "accepted"]
    assert field(store, "notes")["rev"] == 1


def test_op_results_kept_30_days(store):
    edit = op("favorite", True)
    push(store, game(edit))
    push(store, game(op("favorite", False, base=1)))
    kept = push(store, game(edit), now=NOW + timedelta(days=29), sent_at=ts(0))
    assert first(kept)["rev"] == 1
    pruned = push(store, game(edit), now=NOW + timedelta(days=31), sent_at=ts(31 * 24 * 60))
    assert first(pruned)["result"] == "older"


def test_missing_blob_retry_reevaluated(store):
    edit = op("cover", {"sha256": SHA_A})
    assert first(push(store, game(edit)))["result"] == "missing_blob"
    store.add_blob_row(SHA_A, 1, "image/png")
    assert first(push(store, game(edit)))["result"] == "accepted"
    assert field(store, "cover")["value"] == {"sha256": SHA_A}


@pytest.mark.parametrize("op_id", [None, "", 7, "x" * 65, "bad\ud800"])
def test_bad_op_id_invalid_and_nothing_stored(store, op_id):
    r = first(push(store, game({**op("favorite", True), "op_id": op_id})))
    assert r["result"] == "invalid_value" and r["rev"] is None
    assert store.get(KEY) is None


# ---- state merge ------------------------------------------------------------------------------

def test_fast_forward_ignores_timestamps(store):
    push(store, game(op("completion_status", "Playing", at=-5)))
    r = first(push(store, game(op("completion_status", "Beaten", at=-600, base=1)),
                   host="ally-x20"))
    assert r["result"] == "accepted" and r["rev"] == 2
    assert field(store, "completion_status")["value"] == "Beaten"


def test_fast_forward_changed_at_never_backwards(store):
    push(store, game(op("notes", "a", at=-5)))
    r = first(push(store, game(op("notes", "b", at=-600, base=1)), host="ally-x20"))
    assert r["changed_at"] == ts(-5)
    assert field(store, "notes")["changed_at"] == ts(-5)


def test_concurrent_lww_clock_corrected(store):
    push(store, game(op("notes", "apollo", at=-10)))
    # The Ally's clock is 2 h fast: its edit was really made 20 minutes ago, so it loses.
    stale = op("notes", "ally", at=120 - 20)
    r = first(push(store, game(stale), host="ally-x20", sent_at=ts(120)))
    assert r["result"] == "older" and r["changed_at"] == ts(-10)
    # Made 5 minutes ago on the same fast clock: it wins and is stored in server time.
    r = first(push(store, game(op("notes", "ally 2", at=120 - 5)), host="ally-x20",
                   sent_at=ts(120)))
    assert r["result"] == "accepted" and r["changed_at"] == ts(-5)


def test_corrected_future_clamped(store):
    r = first(push(store, game(op("favorite", True, at=15 * 60))))
    assert r["changed_at"] == ts(0)


def test_at_server_not_corrected(store):
    edit = op("favorite", True)
    del edit["changed_at"]
    edit["at_server"] = ts(-30)
    r = first(push(store, game(edit), sent_at=ts(120)))
    assert r["changed_at"] == ts(-30)
    later = op("notes", "n")
    del later["changed_at"]
    later["at_server"] = ts(30)
    assert first(push(store, game(later), sent_at=ts(120)))["changed_at"] == ts(0)


@pytest.mark.parametrize("times", [
    {}, {"changed_at": "yesterday"}, {"changed_at": "0001-01-01T00:00:00.000Z"},
    {"changed_at": ts(0), "at_server": ts(0)}, {"at_server": None},
])
def test_bad_op_times_invalid(store, times):
    edit = op("favorite", True)
    del edit["changed_at"]
    r = first(push(store, game({**edit, **times}), sent_at=ts(120)))
    assert r["result"] == "invalid_value"


@pytest.mark.parametrize("extra", [
    {"base_rev": "1"}, {"base_rev": True}, {"fill": "yes"}, {"require_base": 1},
])
def test_bad_op_flags_invalid(store, extra):
    assert first(push(store, game({**op("favorite", True), **extra})))["result"] \
        == "invalid_value"


def test_base_rev_newer_or_spurious_is_concurrent(store):
    push(store, game(op("notes", "a", at=-10)))
    assert results(push(store, game(op("notes", "b", at=-20, base=7)))) == ["older"]
    assert results(push(store, game(op("notes", "b", at=-20)))) == ["older"]
    assert results(push(store, game(op("notes", "c", at=-1, base=7)))) == ["accepted"]
    # A base on an absent field is concurrent too, with nothing to lose against.
    r = first(push(store, game(op("user_score", 5, at=-100, base=3))))
    assert r["result"] == "accepted" and r["rev"] == 1


def test_tie_keeps_stored(store):
    push(store, game(op("completion_status", "Playing", at=-5)))
    r = first(push(store, game(op("completion_status", "Beaten", at=-5)), host="ally-x20"))
    assert r["result"] == "older" and r["value"] == "Playing"


def test_older_returns_stored_value(store):
    push(store, game(op("notes", "kept", at=-1), cat("Couch", at=-1)))
    r = push(store, game(op("notes", "lost", at=-9), cat("couch", present=False, at=-9)),
             host="ally-x20")
    notes, couch = r["results"][0]["ops"]
    assert notes == {"op_id": notes["op_id"], "result": "older", "rev": 1, "changed_at": ts(-1),
                     "value": "kept"}
    assert couch["result"] == "older" and couch["value"] is True and couch["rev"] == 1
    assert "value" not in first(push(store, game(op("notes", "new", base=1))))


def test_equal_value_state_bumps_rev(store):
    push(store, game(op("favorite", True, at=-60)))
    push(store, game(op("favorite", False, at=-30, base=1)), host="ally-x20")
    # Apollo had toggled it off and on again against rev 2.
    r = push(store, game(op("favorite", False, at=-20, base=2)))
    assert first(r)["rev"] == 3 and r["seq"] == 3
    # The Ally's edit on top of rev 1 is concurrent, and older than the toggle-back.
    stale = first(push(store, game(op("favorite", True, at=-25, base=1)), host="ally-x20"))
    assert stale["result"] == "older" and stale["value"] is False


def test_result_returns_stored_changed_at(store):
    assert first(push(store, game(op("notes", "a", at=-3))))["changed_at"] == ts(-3)
    assert first(push(store, game(op("notes", "b", at=-9))))["changed_at"] == ts(-3)
    refused = first(push(store, game(op("hidden", True))))
    assert refused["changed_at"] is None and refused["rev"] is None


def test_require_base_refused_when_moved(store):
    push(store, game(op("notes", "v1", at=-40)))
    for rev in (1, 2, 3):
        push(store, game(op("notes", f"v{rev + 1}", at=-40 + rev, base=rev)))
    keep = op("notes", "kept", at=-1, base=3, require_base=True)
    r = push(store, game(keep), host="ally-x20")
    assert first(r)["result"] == "older" and first(r)["value"] == "v4" and first(r)["rev"] == 4
    assert field(store, "notes")["value"] == "v4" and r["seq"] == 4


def test_require_base_category_refused_when_moved(store):
    push(store, game(cat("Couch", True, at=-40)))
    push(store, game(cat("Couch", False, at=-30, base=1)))
    keep = cat("Couch", True, at=-1, base=1, require_base=True)
    r = push(store, game(keep), host="ally-x20")
    assert first(r)["result"] == "older" and first(r)["value"] is False and first(r)["rev"] == 2
    assert category(store, "Couch")["present"] is False and r["seq"] == 2


def test_require_base_accepted_when_unchanged(store):
    push(store, game(op("notes", "v1", at=-1)))
    r = first(push(store, game(op("notes", "kept", at=-60, base=1, require_base=True)),
                   host="ally-x20"))
    assert r["result"] == "accepted" and r["rev"] == 2
    absent = first(push(store, game(op("user_score", 1, require_base=True))))
    assert absent["result"] == "accepted"
    gone = first(push(store, game(op("favorite", True, base=2, require_base=True))))
    assert gone == {"op_id": gone["op_id"], "result": "older", "rev": None, "changed_at": None,
                    "value": None}


# ---- fill --------------------------------------------------------------------------------------

def test_fill_present_rejected(store):
    push(store, game(op("user_score", 90, at=-60), cat("Souls", present=False)))
    r = push(store, game(op("user_score", 70, fill=True), cat("souls", fill=True, base=1),
                         op("name", "A"), op("name", "B", fill=True)))
    assert results(r) == ["fill_present", "fill_present", "accepted", "fill_present"]
    assert field(store, "user_score")["value"] == 90


def test_fill_absent_accepted(store):
    r = push(store, game(op("user_score", 80, fill=True), op("name", "Hades", fill=True),
                         cat("Couch", fill=True)))
    assert results(r) == ["accepted"] * 3
    assert field(store, "user_score")["rev"] == 1


# ---- categories -------------------------------------------------------------------------------

def test_category_ops_per_name_concurrent_adds_kept(store):
    push(store, game(cat("Souls", at=-1)))
    r = push(store, game(cat("Couch", at=-60)), host="ally-x20")
    assert results(r) == ["accepted"]
    assert store.get(KEY)["categories"] == [
        {"name": "Couch", "present": True, "rev": 1, "changed_at": ts(-60),
         "source_host": "ally-x20", "bulk": False},
        {"name": "Souls", "present": True, "rev": 1, "changed_at": ts(-1),
         "source_host": "apollo", "bulk": False},
    ]


def test_category_remove_fast_forward(store):
    push(store, game(cat("Souls", at=-10)))
    r = first(push(store, game(cat(" SOULS ", present=False, at=-600, base=1)), host="ally-x20"))
    assert r["result"] == "accepted" and r["rev"] == 2 and r["changed_at"] == ts(-10)
    assert store.get(KEY)["categories"] == [
        {"name": "SOULS", "present": False, "rev": 2, "changed_at": ts(-10),
         "source_host": "ally-x20", "bulk": False}]


@pytest.mark.parametrize("extra", [
    {"name": "  "}, {"name": None}, {"name": "x\ud800"}, {"present": "yes"}, {"present": None},
])
def test_bad_category_op_invalid(store, extra):
    r = first(push(store, game({**cat("A"), **extra})))
    assert r["result"] == "invalid_value" and store.get(KEY) is None


# ---- metadata ---------------------------------------------------------------------------------

def test_publisher_metadata_replaces(store):
    push(store, game(op("name", "Hades", at=-1)), host="other-pc", scopes=PUB)
    # An older edit from a different publisher host still replaces.
    r = first(push(store, game(op("name", "Hades II", at=-60))))
    assert r["result"] == "accepted" and r["rev"] == 2 and r["changed_at"] == ts(-60)
    assert field(store, "name") == {"value": "Hades II", "rev": 2, "changed_at": ts(-60),
                                    "source_host": "apollo", "bulk": False}


def test_delayed_older_metadata_same_host_older(store):
    push(store, game(op("name", "new", at=-1)))
    r = first(push(store, game(op("name", "old", at=-30, base=None))))  # a real delayed retry
    assert r["result"] == "older" and r["value"] == "new" and r["rev"] == 1


def test_same_host_fast_forward_metadata_replaces_despite_earlier_time(store):
    push(store, game(op("name", "first", at=-1)))
    r = first(push(store, game(op("name", "second", at=-30, base=1))))
    assert r["result"] == "accepted" and r["rev"] == 2 and r["changed_at"] == ts(-1)
    assert field(store, "name")["value"] == "second"


def test_equal_value_metadata_keeps_provenance(store):
    push(store, game(op("name", "Hades", at=-60)), bulk=True)
    before = field(store, "name")
    r = push(store, game(op("name", "Hades", at=-10, base=1)), host="other-pc", scopes=PUB)
    assert first(r)["result"] == "accepted" and first(r)["rev"] == 1 and r["seq"] == 1
    assert first(r)["changed_at"] == ts(-60)
    assert field(store, "name") == before
    assert before == {"value": "Hades", "rev": 1, "changed_at": ts(-60),
                      "source_host": "apollo", "bulk": True}


def test_equal_value_metadata_no_rev_bump(store):
    push(store, game(op("name", "Hades", at=-60), op("genres", ["RPG", "Action"], at=-60)))
    r = push(store, game(op("name", "Hades", at=-10), op("genres", ["action", "rpg"], at=-10)))
    assert results(r) == ["accepted", "accepted"] and r["seq"] == 1
    assert [o["rev"] for o in r["results"][0]["ops"]] == [1, 1]
    assert field(store, "genres")["value"] == ["Action", "RPG"]


def test_delayed_equal_metadata_accepted(store):
    push(store, game(op("name", "Hades", at=-1)))
    r = first(push(store, game(op("name", "Hades", at=-30))))
    assert r["result"] == "accepted" and r["rev"] == 1 and r["changed_at"] == ts(-1)


def test_subscriber_metadata_scope(store):
    r = push(store, game(op("name", "Hades"), op("favorite", True)), host="ally-x20")
    assert results(r) == ["scope", "accepted"]
    assert "name" not in store.get(KEY)["fields"]
    assert results(push(store, game(op("favorite", False), cat("A")), host="agent",
                        scopes=frozenset({"read"}))) == ["scope", "scope"]


def test_no_erase_normalises_empty(store):
    store.add_blob_row(SHA_A, 1, "image/png")
    push(store, game(op("description", "text"), op("cover", {"sha256": SHA_A})))
    r = push(store, game(op("description", "  ", base=1), op("cover", "", base=1),
                         op("background", "  "), op("icon", None), op("notes", ""),
                         op("sorting_name", " "), op("completion_status", "")))
    assert results(r) == ["accepted"] * 7
    fields = store.get(KEY)["fields"]
    for name in ("description", "cover", "background", "icon", "notes", "sorting_name",
                 "completion_status"):
        assert fields[name]["value"] is None, name


def test_empty_name_invalid(store):
    r = push(store, game(op("name", ""), op("name", "  "), op("name", None)))
    assert results(r) == ["invalid_value"] * 3 and store.get(KEY) is None


def test_missing_blob(store):
    r = push(store, game(op("background", {"sha256": SHA_B}), op("name", "X")))
    assert results(r) == ["missing_blob", "accepted"]
    assert "background" not in store.get(KEY)["fields"]
    store.add_blob_row(SHA_B, 2, "image/jpeg")
    r = push(store, game(op("background", {"sha256": SHA_B.upper()})))
    assert results(r) == ["accepted"]
    assert field(store, "background")["value"] == {"sha256": SHA_B}


def test_unknown_field(store):
    r = push(store, game(op("hidden", True), {**op("name", "x"), "field": ["name"]},
                         op("name", "y")))
    assert results(r) == ["unknown_field", "unknown_field", "accepted"]


# ---- keys --------------------------------------------------------------------------------------

@pytest.mark.parametrize("key", [
    "00000000-0000-0000-0000-000000000000:1", "playnite:1", f"{STEAM}:", ":1", STEAM,
    f"{STEAM.upper()}:1",
])
def test_unkeyed_plugin_scope(store, key):
    r = push(store, game(op("name", "x"), op("favorite", True), cat("A"), key=key))
    assert results(r) == ["scope"] * 3
    assert store.get(key) is None and r["seq"] == 0


def test_romm_full_gameid_keys_distinct(store):
    one, two = f"{ROMM}:42:{'a' * 40}", f"{ROMM}:42:{'b' * 40}"
    r = push(store, game(op("favorite", True), key=one),
             game(op("favorite", False), key=two))
    assert results(r) == ["accepted", "accepted"]
    assert field(store, "favorite", one)["value"] is True
    assert field(store, "favorite", two)["value"] is False


@pytest.mark.parametrize("game_id", [
    "42", f"!0{'a' * 40}", f"42:{'a' * 39}", f"42:{'A' * 40}", f"42:{'a' * 40}:x",
    f"\u0664:{'a' * 40}", f"42:{'a' * 40}\n",
])
def test_romm_malformed_key_scope(store, game_id):
    assert results(push(store, game(op("favorite", True), key=f"{ROMM}:{game_id}"))) == ["scope"]


@pytest.mark.parametrize("key", ["", None, 7, k("x" * 513), k("bad\udc00")])
def test_unstorable_key_invalid(store, key):
    r = push(store, game(op("favorite", True), key=key))
    assert results(r) == ["invalid_value"] and r["seq"] == 0
    assert r["results"][0]["game_key"] == (key if isinstance(key, str) else None)


def test_key_allowlist_scope_and_feed(tmp_path):
    path = tmp_path / "m.sqlite"
    store = Store(path)
    push(store, game(op("favorite", True), key=k(1)), game(op("favorite", True), key=k(2)),
         game(op("favorite", True), key=k(3)))
    store.close()
    store = Store(path, key_allowlist=[k(2)])
    r = push(store, game(op("favorite", False, base=1), key=k(1)),
             game(op("favorite", False, base=1), key=k(2)))
    assert results(r) == ["scope", "accepted"]
    assert r["results"][0]["ops"][0]["rev"] is None
    feed = store.changes(0, 1)
    assert [x["game_key"] for x in feed["records"]] == [k(2)]
    assert store.changes(feed["next"], 500)["records"] == []
    assert feed["head"] == feed["next"] == 4
    assert store.get(k(1)) is None and store.get(k(2)) is not None
    store.close()


def test_key_allowlist_applies_over_http(tmp_path):
    client = make_client(tmp_path, MIRROR_KEY_ALLOWLIST=json.dumps([k(2)]))
    store = client.app.state.store
    r = client.post("/v1/hosts/apollo/push", headers=APOLLO, json=body(
        store, [game(op("favorite", True), key=k(1))]))
    assert results(r.json()) == ["scope"]
    assert client.get("/v1/games", params={"key": k(1)}, headers=APOLLO).status_code == 404
    store.close()


# ---- categories_complete, seq and the feed -----------------------------------------------------

def test_categories_complete_set_by_publisher_only(store):
    push(store, game(op("favorite", True)))
    r = push(store, game(key=KEY, categories_complete=True), host="ally-x20")
    assert r["seq"] == 1 and store.get(KEY)["categories_complete"] is False
    r = push(store, game(categories_complete=True))
    assert r["seq"] == 2 and store.get(KEY)["categories_complete"] is True
    assert push(store, game(categories_complete=True))["seq"] == 2


def test_categories_complete_change_bumps_seq(store):
    # No op at all, and only refused ops: the marker alone creates and moves the record.
    r = push(store, game(categories_complete=True, key=k(1)),
             game(op("name", ""), categories_complete=True, key=k(2)),
             game(categories_complete=True, key="playnite:1"))
    assert r["seq"] == 2
    assert [x["game_key"] for x in store.changes(0, 10)["records"]] == [k(1), k(2)]


def test_seq_bump_once_per_game(store):
    r = push(store, game(op("name", "A"), op("favorite", True), cat("X"),
                         categories_complete=True),
             game(op("name", "B"), key=k(2)), game(op("notes", "n")))
    assert r["seq"] == 2
    assert store.get(KEY)["seq"] == 1 and store.get(k(2))["seq"] == 2
    assert push(store, game(op("notes", "m", base=1)))["seq"] == 3
    # Nothing accepted: nothing moves and no record appears.
    assert push(store, game(op("name", "Z"), key=k(9)), host="ally-x20")["seq"] == 3
    assert store.get(k(9)) is None


def test_feed_bulk_flag(store):
    push(store, game(op("favorite", True), cat("A")), bulk=True)
    rec = store.changes(0, 10)["records"][0]
    assert rec["fields"]["favorite"]["bulk"] is True and rec["categories"][0]["bulk"] is True
    push(store, game(op("favorite", False, base=1)))
    assert field(store, "favorite")["bulk"] is False


def test_changes_shape(store):
    push(store, game(op("name", "Hades", at=-2)))
    feed = store.changes(0, 10)
    assert feed == {"mirror_id": store.mirror_id(), "next": 1, "head": 1, "records": [{
        "game_key": KEY, "seq": 1, "categories_complete": False,
        "fields": {"name": {"value": "Hades", "rev": 1, "changed_at": ts(-2),
                            "source_host": "apollo", "bulk": False}},
        "categories": []}]}


def test_mirror_id_in_responses(client):
    store = client.app.state.store
    mirror_id = store.mirror_id()
    pushed = client.post("/v1/hosts/apollo/push", headers=APOLLO, json=body(store, []))
    assert pushed.json() == {"mirror_id": mirror_id, "seq": 0, "results": []}
    assert client.get("/v1/changes", headers=ALLY).json()["mirror_id"] == mirror_id
    assert client.get("/v1/config", headers=ALLY).json()["mirror_id"] == mirror_id


def test_mirror_id_is_per_database_and_persists(tmp_path):
    a, b = Store(tmp_path / "a.sqlite"), Store(tmp_path / "b.sqlite")
    first_id = a.mirror_id()
    assert first_id != b.mirror_id()
    a.close()
    b.close()
    a = Store(tmp_path / "a.sqlite")
    assert a.mirror_id() == first_id
    a.close()


# ---- whole-push refusals and limits ------------------------------------------------------------

def refused(client, **change):
    store = client.app.state.store
    payload = body(store, [game(op("favorite", True), categories_complete=True)], **change)
    r = client.post("/v1/hosts/apollo/push", headers=APOLLO, json=payload)
    assert r.status_code == 409
    assert r.json() == {"error": "mirror_mismatch", "mirror_id": store.mirror_id()}
    assert store.get(KEY) is None
    assert store.status()["hosts"] == {}
    return payload


def test_mirror_mismatch_409_applies_nothing(client):
    payload = refused(client, mirror_id="11111111-1111-1111-1111-111111111111")
    # No op result was stored either: the same op is evaluated once the id is right.
    store = client.app.state.store
    payload["mirror_id"] = store.mirror_id()
    r = client.post("/v1/hosts/apollo/push", headers=APOLLO, json=payload)
    assert results(r.json()) == ["accepted"]


def test_cursor_above_head_409(client):
    refused(client, cursor=1)


@pytest.mark.parametrize("change", [
    {"mirror_id": None}, {"sent_at": None}, {"sent_at": "now"}, {"cursor": None},
    {"cursor": -1}, {"cursor": True}, {"bulk": "no"}, {"games": "x"}, {"games": ["x"]},
    {"games": [{"game_key": KEY, "ops": "x"}]},
    {"games": [{"game_key": KEY, "ops": [], "categories_complete": "yes"}]},
    {"games": [{"game_key": KEY, "ops": ["x"]}]},
])
def test_malformed_push_400(client, change):
    payload = {**body(client.app.state.store, []), **change}
    r = client.post("/v1/hosts/apollo/push", headers=APOLLO, json=payload)
    assert r.status_code == 400


def test_push_limits(client):
    store = client.app.state.store

    def send(games):
        return client.post("/v1/hosts/apollo/push", headers=APOLLO,
                           json=body(store, games)).status_code

    assert send([game(key=k(i)) for i in range(501)]) == 400
    assert send([game(key=k(i)) for i in range(500)]) == 200
    ops = [op("favorite", True) for _ in range(5001)]
    assert send([game(*ops[:2500], key=k(1)), game(*ops[2500:], key=k(2))]) == 400
    assert store.get(k(1)) is None
    assert send([game(*ops[:5000])]) == 200


# ---- blobs, config, status ---------------------------------------------------------------------

def jpeg(size):
    buf = io.BytesIO()
    Image.new("RGB", size, "red").save(buf, "JPEG")
    return buf.getvalue()


def test_head_slot_returns_rendition_etag(tmp_path):
    client = make_client(tmp_path, MIRROR_PROFILES=json.dumps(
        {"ally-x20": {"background": {"fit": "64x36", "mode": "cover"}}}))
    data = jpeg((128, 72))
    url = f"/v1/blobs/{hashlib.sha256(data).hexdigest()}"
    assert client.head(url, params={"slot": "background"}, headers=ALLY).status_code == 404
    assert client.put(url, content=data, headers=APOLLO).status_code == 200
    head = client.head(url, params={"slot": "background"}, headers=ALLY)
    got = client.get(url, params={"slot": "background"}, headers=ALLY)
    assert head.status_code == 200 and head.content == b""
    assert head.headers["etag"] == got.headers["etag"]
    assert head.headers["etag"] == f'"{hashlib.sha256(got.content).hexdigest()}"'
    assert got.content != data
    assert client.head(url, params={"slot": "nope"}, headers=ALLY).status_code == 400
    client.app.state.store.close()


def config_hashes(tmp_path, profile):
    client = make_client(tmp_path, MIRROR_PROFILES=json.dumps({"ally-x20": profile}))
    got = client.get("/v1/config", headers=ALLY).json()["profile_hashes"]
    client.app.state.store.close()
    return got


def test_config_profile_hash_changes_only_for_changed_slot(tmp_path, monkeypatch):
    cover = {"fit": "300x450", "mode": "cover"}
    before = config_hashes(tmp_path, {"cover": cover, "background": {"fit": "1920x1080",
                                                                      "mode": "cover"}})
    after = config_hashes(tmp_path, {"cover": {"mode": "cover", "fit": "300x450"},
                                     "background": {"fit": "1280x720", "mode": "cover"}})
    assert set(before) == {"cover", "background", "icon"}
    assert before["cover"] == after["cover"] and before["icon"] == after["icon"]
    assert before["background"] != after["background"]
    spec = '{"fit":"300x450","mode":"cover"}'
    version = str(blobs_mod.RENDER_VERSION)
    assert before["cover"] == hashlib.sha256((spec + version).encode()).hexdigest()
    assert before["icon"] == hashlib.sha256(f"none:{version}".encode()).hexdigest()
    monkeypatch.setattr(blobs_mod, "RENDER_VERSION", blobs_mod.RENDER_VERSION + 1)
    bumped = config_hashes(tmp_path, {"cover": cover})
    assert bumped["cover"] != before["cover"] and bumped["icon"] != before["icon"]


def test_status_counts_categories_complete(client):
    store = client.app.state.store
    push(store, game(categories_complete=True, key=k(1)),
         game(categories_complete=True, key=k(2)), game(op("favorite", True), key=k(3)))
    status = client.get("/v1/status", headers=ALLY).json()
    assert status["records"] == 3 and status["categories_complete_records"] == 2


# ---- event loop -------------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [("apply_push", "push"), ("save_report", "report")])
def test_push_does_not_block_healthz(client, monkeypatch, method, path):
    store = client.app.state.store
    entered, release = threading.Event(), threading.Event()
    real = getattr(store, method)

    def slow(*args, **kwargs):
        entered.set()
        release.wait(5)  # a handler that blocks the event loop sits here for all of it
        return real(*args, **kwargs)

    monkeypatch.setattr(store, method, slow)
    payload = {"version": "0.1.0"} if path == "report" else body(
        store, [game(op("favorite", True), key=k(i)) for i in range(500)], bulk=True)

    async def run():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            pending = asyncio.create_task(c.post(f"/v1/hosts/apollo/{path}", json=payload,
                                                 headers=APOLLO))
            try:
                async with asyncio.timeout(3):
                    while not entered.is_set():
                        await asyncio.sleep(0.01)
                health = await asyncio.wait_for(c.get("/healthz"), 1)
                assert health.status_code == 200
                assert not pending.done()
            finally:
                release.set()
            assert (await pending).status_code == 200

    asyncio.run(run())


@pytest.mark.parametrize("path", ["push", "report"])
def test_body_is_parsed_off_the_event_loop(client, monkeypatch, path):
    on_loop = []
    real = api_mod._json_object

    def spy(raw):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real(raw)

    monkeypatch.setattr(api_mod, "_json_object", spy)
    payload = {"version": "0.1.0"} if path == "report" else body(
        client.app.state.store, [game(op("favorite", True))])
    assert client.post(f"/v1/hosts/apollo/{path}", json=payload, headers=APOLLO).status_code == 200
    assert on_loop == [False]
