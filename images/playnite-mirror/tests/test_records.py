import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest

from mirror.records import Store

PUB = frozenset({"publish", "state", "read"})
SUB = frozenset({"state", "read"})
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
KEY = "cb91dfc9-b977-43bf-8e70-55f46e410fab:1145360"
SHA_A = "a" * 64
SHA_B = "b" * 64


def ts(minutes: float = 0) -> str:
    t = NOW + timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def f(value, at, fill=False):
    return {"value": value, "changed_at": at, "fill": fill}


def game(key=KEY, categories=None, **fields):
    entry = {"game_key": key, "fields": fields}
    if categories is not None:
        entry["categories"] = categories
    return entry


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "mirror.sqlite")
    yield s
    s.close()


def only(resp):
    assert len(resp["results"]) == 1
    return resp["results"][0]


def test_publisher_metadata_replaces_even_if_older(store):
    r1 = store.apply_push("apollo", PUB, [game(name=f("Hades", ts(-1)))], NOW)
    assert only(r1) == {"game_key": KEY, "accepted": ["name"], "ignored": {}}
    r2 = store.apply_push("apollo", PUB, [game(name=f("Hades II", ts(-60)))], NOW)
    assert only(r2) == {"game_key": KEY, "accepted": ["name"], "ignored": {}}
    rec = store.get(KEY)
    assert rec["fields"]["name"] == {"value": "Hades II", "changed_at": ts(-60), "explicit": True}
    assert rec["seq"] == r2["seq"] == 2


def test_subscriber_metadata_ignored_scope(store):
    r = store.apply_push("ally-x20", SUB, [game(name=f("Hades", ts()), favorite=f(True, ts()))],
                         NOW)
    assert only(r) == {"game_key": KEY, "accepted": ["favorite"], "ignored": {"name": "scope"}}
    rec = store.get(KEY)
    assert "name" not in rec["fields"]
    assert rec["fields"]["favorite"]["value"] is True
    # A token without `state` cannot write state either.
    r = store.apply_push("agent", frozenset({"read"}), [game(favorite=f(False, ts(1)))], NOW)
    assert only(r)["ignored"] == {"favorite": "scope"}
    assert store.get(KEY)["fields"]["favorite"]["value"] is True


def test_lww_by_changed_at(store):
    # Apollo sets the newer value first; the Ally's offline edit from days ago arrives later.
    store.apply_push("apollo", PUB, [game(completion_status=f("Beaten", ts(-10)))], NOW)
    r = store.apply_push("ally-x20", SUB,
                         [game(completion_status=f("Playing", ts(-3 * 24 * 60)))], NOW)
    assert only(r) == {"game_key": KEY, "accepted": [],
                       "ignored": {"completion_status": "older"}}
    assert store.get(KEY)["fields"]["completion_status"]["value"] == "Beaten"
    # A newer Ally edit wins over Apollo's.
    r = store.apply_push("ally-x20", SUB, [game(completion_status=f("Completed", ts(-5)))], NOW)
    assert only(r)["accepted"] == ["completion_status"]
    rec = store.get(KEY)["fields"]["completion_status"]
    assert rec == {"value": "Completed", "changed_at": ts(-5), "explicit": True}
    # Equal changed_at: the later received write wins.
    r = store.apply_push("apollo", PUB, [game(completion_status=f("Abandoned", ts(-5)))], NOW)
    assert only(r)["accepted"] == ["completion_status"]
    assert store.get(KEY)["fields"]["completion_status"]["value"] == "Abandoned"


def test_future_changed_at_clamped(store):
    # The Ally once booted 15 h fast: its timestamp must not beat every later real edit.
    r = store.apply_push("ally-x20", SUB, [game(favorite=f(True, ts(15 * 60)))], NOW)
    assert only(r)["accepted"] == ["favorite"]
    assert store.get(KEY)["fields"]["favorite"]["changed_at"] == ts(0)
    later = NOW + timedelta(minutes=1)
    r = store.apply_push("apollo", PUB, [game(favorite=f(False, ts(1)))], later)
    assert only(r)["accepted"] == ["favorite"]
    assert store.get(KEY)["fields"]["favorite"]["value"] is False
    # Within the 5-minute allowance the host's timestamp is kept.
    store.apply_push("apollo", PUB, [game(notes=f("n", ts(4)))], NOW)
    assert store.get(KEY)["fields"]["notes"]["changed_at"] == ts(4)


def test_fill_only_when_not_explicit(store):
    # Seed fill on an empty field is accepted and makes the field explicit.
    r = store.apply_push("apollo", PUB, [game(user_score=f(80, ts(-100), fill=True))], NOW)
    assert only(r)["accepted"] == ["user_score"]
    assert store.get(KEY)["fields"]["user_score"]["explicit"] is True
    # A seed re-run never beats state that is explicit, however new its timestamp.
    store.apply_push("ally-x20", SUB, [game(user_score=f(90, ts(-50)))], NOW)
    r = store.apply_push("apollo", PUB, [game(user_score=f(70, ts(0), fill=True))], NOW)
    assert only(r) == {"game_key": KEY, "accepted": [], "ignored": {"user_score": "fill_explicit"}}
    assert store.get(KEY)["fields"]["user_score"]["value"] == 90
    # Metadata fill (decision: same rule) is accepted only when the field was never set.
    r = store.apply_push("apollo", PUB, [game(name=f("A", ts(), fill=True))], NOW)
    assert only(r)["accepted"] == ["name"]
    r = store.apply_push("apollo", PUB, [game(name=f("B", ts(1), fill=True))], NOW)
    assert only(r)["ignored"] == {"name": "fill_explicit"}
    assert store.get(KEY)["fields"]["name"]["value"] == "A"


def test_categories_concurrent_adds_both_kept(store):
    r = store.apply_push("apollo", PUB,
                         [game(categories={"added": ["Souls"], "removed": [],
                                           "changed_at": ts(-1)})], NOW)
    assert only(r) == {"game_key": KEY, "accepted": ["categories"], "ignored": {}}
    # The Ally was offline and added another category earlier; both are kept.
    r = store.apply_push("ally-x20", SUB,
                         [game(categories={"added": ["Couch"], "removed": [],
                                           "changed_at": ts(-60)})], NOW)
    assert only(r)["accepted"] == ["categories"]
    cats = store.get(KEY)["categories"]
    assert cats == [
        {"name": "Couch", "present": True, "changed_at": ts(-60)},
        {"name": "Souls", "present": True, "changed_at": ts(-1)},
    ]


def test_category_remove_newer_wins(store):
    store.apply_push("apollo", PUB,
                     [game(categories={"added": ["Souls"], "removed": [], "changed_at": ts(-10)})],
                     NOW)
    # An older removal loses (case-insensitive name match).
    r = store.apply_push("ally-x20", SUB,
                         [game(categories={"added": [], "removed": ["souls"],
                                           "changed_at": ts(-20)})], NOW)
    assert only(r)["ignored"] == {"categories": "older"}
    assert store.get(KEY)["categories"][0]["present"] is True
    # A newer removal wins and keeps the latest spelling.
    r = store.apply_push("ally-x20", SUB,
                         [game(categories={"added": [], "removed": ["SOULS"],
                                           "changed_at": ts(-5)})], NOW)
    assert only(r)["accepted"] == ["categories"]
    assert store.get(KEY)["categories"] == [
        {"name": "SOULS", "present": False, "changed_at": ts(-5)}]


def test_publisher_null_image_stored_as_none(store):
    store.add_blob_row(SHA_A, 10, "image/png")
    r = store.apply_push("apollo", PUB, [game(cover=f({"sha256": SHA_A}, ts(-1)))], NOW)
    assert only(r)["accepted"] == ["cover"]
    r = store.apply_push("apollo", PUB, [game(cover=f(None, ts()))], NOW)
    assert only(r)["accepted"] == ["cover"]
    assert store.get(KEY)["fields"]["cover"]["value"] is None
    feed = store.changes(0, 10)
    assert feed["records"][0]["fields"]["cover"]["value"] is None


def test_missing_blob_ignored(store):
    r = store.apply_push("apollo", PUB, [game(background=f({"sha256": SHA_B}, ts()),
                                              name=f("X", ts()))], NOW)
    assert only(r) == {"game_key": KEY, "accepted": ["name"],
                       "ignored": {"background": "missing_blob"}}
    assert "background" not in store.get(KEY)["fields"]
    store.add_blob_row(SHA_B, 20, "image/jpeg")
    r = store.apply_push("apollo", PUB, [game(background=f({"sha256": SHA_B.upper()}, ts()))],
                         NOW)
    assert only(r)["accepted"] == ["background"]
    assert store.get(KEY)["fields"]["background"]["value"] == {"sha256": SHA_B}


def test_seq_bumps_once_per_game(store):
    k2 = "other:2"
    r = store.apply_push("apollo", PUB, [
        game(name=f("A", ts()), favorite=f(True, ts()),
             categories={"added": ["X"], "removed": [], "changed_at": ts()}),
        game(key=k2, name=f("B", ts())),
    ], NOW)
    assert r["seq"] == 2
    assert {x["game_key"]: x["accepted"] for x in r["results"]} == {
        KEY: ["name", "favorite", "categories"], k2: ["name"]}
    assert store.get(KEY)["seq"] == 1 and store.get(k2)["seq"] == 2
    # The same key twice in one push still moves its record once.
    r = store.apply_push("apollo", PUB, [game(name=f("A2", ts())), game(notes=f("n", ts()))], NOW)
    assert r["seq"] == 3
    assert store.get(KEY)["seq"] == 3
    assert [x["accepted"] for x in r["results"]] == [["name"], ["notes"]]


def test_no_change_no_seq(store):
    push = [game(name=f("A", ts()), favorite=f(True, ts()),
                 categories={"added": ["X"], "removed": [], "changed_at": ts()})]
    assert store.apply_push("apollo", PUB, push, NOW)["seq"] == 1
    # An identical re-push is acknowledged but is not a change.
    r = store.apply_push("apollo", PUB, push, NOW)
    assert r["seq"] == 1
    assert only(r)["accepted"] == ["name", "favorite", "categories"]
    # Nothing accepted: no bump, and no record for an unknown key.
    r = store.apply_push("ally-x20", SUB, [game(key="new:1", name=f("Z", ts()))], NOW)
    assert r["seq"] == 1
    assert store.get("new:1") is None
    assert store.changes(0, 10)["head"] == 1


def test_changes_paging(store):
    for i in range(5):
        store.apply_push("apollo", PUB, [game(key=f"k:{i}", name=f(f"G{i}", ts()))], NOW)
    page = store.changes(0, 2)
    assert [r["game_key"] for r in page["records"]] == ["k:0", "k:1"]
    assert page["next"] == 2 and page["head"] == 5
    page = store.changes(page["next"], 2)
    assert [r["seq"] for r in page["records"]] == [3, 4] and page["next"] == 4
    page = store.changes(4, 2)
    assert [r["game_key"] for r in page["records"]] == ["k:4"] and page["next"] == 5
    page = store.changes(5, 2)
    assert page == {"records": [], "next": 5, "head": 5}
    # A changed record moves to the end of the feed, once.
    store.apply_push("apollo", PUB, [game(key="k:1", name=f("G1b", ts()))], NOW)
    page = store.changes(0, 500)
    assert [r["game_key"] for r in page["records"]] == ["k:0", "k:2", "k:3", "k:4", "k:1"]
    assert page["records"][-1]["fields"]["name"]["value"] == "G1b"


def test_list_normalisation(store):
    r = store.apply_push("apollo", PUB, [game(genres=f([" RPG", "rpg", "Action", ""], ts()))],
                         NOW)
    assert only(r)["accepted"] == ["genres"]
    assert store.get(KEY)["fields"]["genres"]["value"] == ["Action", "RPG"]
    # The same set in another order, with duplicates and padding, is not a change.
    r = store.apply_push("apollo", PUB, [game(genres=f(["RPG", "Action ", "rpg"], ts(1)))], NOW)
    assert r["seq"] == 1


def test_invalid_values(store):
    r = store.apply_push("apollo", PUB, [game(
        critic_score=f(101, ts()), release_date=f("2003-13", ts()),
        cover=f({"size": 3}, ts()), name=f("ok", ts()))], NOW)
    assert only(r) == {"game_key": KEY, "accepted": ["name"], "ignored": {
        "critic_score": "invalid_value", "release_date": "invalid_value",
        "cover": "invalid_value"}}
    rec = store.get(KEY)["fields"]
    assert set(rec) == {"name"}


def test_invalid_field_specs_and_keys(store):
    r = store.apply_push("apollo", PUB, [
        game(hidden=f(True, ts()), favorite={"value": True}, notes=f("x", "yesterday"),
             user_score=f(5, "2026-12-20T10:00:00")),
        game(key="", name=f("A", ts())),
        game(key="x" * 513, name=f("A", ts())),
        {"fields": {}},
        "not an object",
        game(categories={"added": ["A"], "removed": ["a"], "changed_at": ts()}),
    ], NOW)
    res = r["results"]
    assert res[0]["ignored"] == {"hidden": "unknown_field", "favorite": "invalid_value",
                                 "notes": "invalid_value", "user_score": "invalid_value"}
    for x in res[1:5]:
        assert x["accepted"] == [] and x["ignored"] == {"game_key": "invalid_value"}
    assert res[1]["game_key"] == ""
    assert res[4]["game_key"] is None
    assert res[5]["ignored"] == {"categories": "invalid_value"}
    assert r["seq"] == 0 and store.get(KEY) is None


def test_category_fill_only_for_unknown_names(store):
    store.apply_push("ally-x20", SUB,
                     [game(categories={"added": [], "removed": ["Souls"], "changed_at": ts(-5)})],
                     NOW)
    r = store.apply_push("apollo", PUB, [game(categories={
        "added": ["Souls", "Couch"], "removed": [], "changed_at": ts(), "fill": True})], NOW)
    assert only(r)["accepted"] == ["categories"]
    cats = {c["name"]: c["present"] for c in store.get(KEY)["categories"]}
    assert cats == {"Souls": False, "Couch": True}
    r = store.apply_push("apollo", PUB, [game(categories={
        "added": ["Souls"], "removed": [], "changed_at": ts(), "fill": True})], NOW)
    assert only(r)["ignored"] == {"categories": "fill_explicit"}


def test_status_hosts_and_reports(store):
    store.apply_push("apollo", PUB, [game(name=f("A", ts()))], NOW)
    store.record_pull("ally-x20", 1, now=NOW + timedelta(seconds=1))
    store.save_report("ally-x20", {"version": "0.1.0", "pending": 0},
                      now=NOW + timedelta(seconds=2))
    s = store.status()
    assert s["records"] == 1
    assert s["hosts"]["apollo"] == {"last_push": ts(0), "last_pull": None,
                                    "last_pull_seq": None, "report": None, "report_at": None}
    ally = s["hosts"]["ally-x20"]
    assert ally["last_pull"] == "2026-12-20T12:00:01.000Z" and ally["last_pull_seq"] == 1
    assert ally["report"] == {"version": "0.1.0", "pending": 0}
    assert ally["report_at"] == "2026-12-20T12:00:02.000Z" and ally["last_push"] is None


def test_persists_across_reopen(tmp_path):
    s = Store(tmp_path / "m.sqlite")
    s.add_blob_row(SHA_A, 1, "image/png")
    s.apply_push("apollo", PUB, [game(icon=f({"sha256": SHA_A}, ts()),
                                      tags=f(["b", "A"], ts()))], NOW)
    s.close()
    s = Store(tmp_path / "m.sqlite")
    assert s.get(KEY)["fields"]["tags"]["value"] == ["A", "b"]
    assert s.changes(0, 10)["head"] == 1
    assert s.blob_row(SHA_A) == {"sha256": SHA_A, "size": 1, "content_type": "image/png"}
    s.close()


def test_concurrent_pushes_keep_seq_consistent(store):
    def worker(n):
        for i in range(20):
            store.apply_push("apollo", PUB, [game(key=f"t{n}:{i}", name=f("x", ts()))], NOW)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    feed = store.changes(0, 500)
    assert feed["head"] == 80
    assert [r["seq"] for r in feed["records"]] == list(range(1, 81))


def test_lone_surrogate_is_invalid_not_a_poison_pill(store):
    # Json.NET emits a .NET string with a lone surrogate as "\ud800"; SQLite cannot encode it.
    r = store.apply_push("ally-x20", SUB, [
        game(notes=f("bad \ud800", ts()), favorite=f(True, ts())),
        game(key="other:2", notes=f("fine", ts())),
        game(key="bad\udc00:3", notes=f("x", ts())),
        game(key="cats:4", categories={"added": ["ok", "x\ud800"], "removed": [],
                                       "changed_at": ts()}),
    ], NOW)
    res = r["results"]
    assert res[0]["accepted"] == ["favorite"] and res[0]["ignored"] == {"notes": "invalid_value"}
    assert res[1]["accepted"] == ["notes"]
    assert res[2]["ignored"] == {"game_key": "invalid_value"}
    assert res[3]["ignored"] == {"categories": "invalid_value"}
    assert r["seq"] == 2
    assert "notes" not in store.get(KEY)["fields"]
    assert store.get("other:2")["fields"]["notes"]["value"] == "fine"
    assert store.get("cats:4") is None
    r = store.apply_push("apollo", PUB, [game(tags=f(["a", "\udfff"], ts())),
                                         game(links=f([{"name": "\ud800", "url": "u"}], ts()))],
                         NOW)
    assert [x["ignored"] for x in r["results"]] == [{"tags": "invalid_value"},
                                                    {"links": "invalid_value"}]


@pytest.mark.parametrize("entry", [
    {"game_key": KEY, "fields": []},
    {"game_key": KEY, "fields": ""},
    {"game_key": KEY, "fields": 0},
])
def test_wrong_typed_empty_fields_invalid(store, entry):
    r = store.apply_push("apollo", PUB, [entry], NOW)
    assert only(r)["ignored"] == {"fields": "invalid_value"}


@pytest.mark.parametrize("cats", [
    {"added": "", "removed": [], "changed_at": ts()},
    {"added": ["A"], "removed": 0, "changed_at": ts()},
    {"added": ["A"], "removed": False, "changed_at": ts()},
    [],
])
def test_wrong_typed_empty_categories_invalid(store, cats):
    r = store.apply_push("apollo", PUB, [game(categories=cats)], NOW)
    assert only(r)["ignored"] == {"categories": "invalid_value"}


def test_failed_commit_leaves_store_usable(store):
    # A deferred foreign key fails at COMMIT, which leaves SQLite's transaction open.
    with pytest.raises(sqlite3.IntegrityError), store._write():
        store._db.execute("PRAGMA defer_foreign_keys = ON")
        store._db.execute(
            "INSERT INTO fields VALUES ('nogame', 'name', '\"x\"', 'a', 'b', 'c', 1)")
    assert not store._db.in_transaction
    r = store.apply_push("apollo", PUB, [game(name=f("A", ts()))], NOW)
    assert r["seq"] == 1 and store.get("nogame") is None


def test_report_with_lone_surrogate(store):
    # A parsed body is stored with the surrogate escaped; raw text that SQLite cannot store is
    # a ValueError (the API answers 400), never an error inside the transaction.
    store.save_report("ally-x20", {"last_error": "x\ud800"}, now=NOW)
    assert store.status()["hosts"]["ally-x20"]["report"] == {"last_error": "x\ud800"}
    with pytest.raises(ValueError):
        store.save_report("ally-x20", '{"last_error": "x\ud800"}', now=NOW)
    with pytest.raises(ValueError):
        store.save_report("ally-x20", b'{"x": "\xff"}', now=NOW)
