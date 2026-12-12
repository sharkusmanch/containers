import hashlib, json, pytest
from gamelib.collect.feeds import FeedProblem, parse_status, steam_snapshot, xbox_snapshot

def steam(games=(), unfetched=None, wishlisted=None, generated="2026-12-03T17:30:06.333253+00:00"):
    feed = {"generated_at": generated, "steam_id": "1", "games": [
        {"appid": a, "name": n, "type": t, "kind": "released", "date": None, "display": "x"} for a, n, t in games],
        "counts": {"wishlisted": len(games) if wishlisted is None else wishlisted, "fetched": len(games), "dated": 0, "concrete": 0}}
    if unfetched is not None:
        feed["unfetched"] = unfetched
    return json.dumps(feed).encode()

XBOX = [{"productId": "9AAA", "title": "Alpha", "productKind": "game", "kind": "released", "platforms": ["XboxSeriesX"],
         "added": "2026-10-21T05:52:28Z", "gamePass": [], "gamePassAtLaunch": False},
        {"productId": "9BBB", "title": "Alpha Pack", "productKind": "addon", "kind": "concrete", "platforms": ["PC"],
         "added": "2026-10-22T05:52:28Z", "gamePass": [{"name": "PC Game Pass", "entry": None, "exit": None}], "gamePassAtLaunch": True}]
def xbox_bytes(records=XBOX):
    return (json.dumps(records, indent=2) + "\n").encode()
def meta(raw, count=None, generated="2026-12-03T17:30:06Z", sha=None):
    return json.dumps({"generated_at": generated, "count": len(json.loads(raw)) if count is None else count,
                       "sha256": sha or hashlib.sha256(raw).hexdigest()}).encode()

def test_steam_entries_use_type_not_the_release_class():
    s = steam_snapshot(steam([(1, "One", "game"), (2, "Two", "dlc")], unfetched=[]))
    assert s.generation == "2026-12-03T17:30:06.333253+00:00"
    assert s.entries == [{"key": "1", "title": "One", "kind": "game", "fields": {"appid": 1}},
                         {"key": "2", "title": "Two", "kind": "dlc", "fields": {"appid": 2}}]
    assert s.completeness == {"proof": "ids", "expected": 2}

def test_steam_unfetched_ids_become_id_only_entries_and_complete_the_inventory():
    s = steam_snapshot(steam([(1, "One", "game")], unfetched=[7], wishlisted=2))
    assert s.entries[1] == {"key": "7", "title": "", "fields": {"appid": 7}}
    assert s.completeness == {"proof": "ids", "expected": 2} and len(s.entries) == 2

@pytest.mark.parametrize("name", ["missing", None, "", "   "])
def test_steam_game_without_a_name_is_an_id_only_entry_like_an_unfetched_id(name):
    feed = json.loads(steam([(1, "One", "game"), (2, name, "other")], unfetched=[]))
    if name == "missing":
        del feed["games"][1]["name"]
    s = steam_snapshot(json.dumps(feed).encode())
    assert s.entries == [{"key": "1", "title": "One", "kind": "game", "fields": {"appid": 1}},
                         {"key": "2", "title": "", "fields": {"appid": 2}}]
    assert s.completeness == {"proof": "ids", "expected": 2}

def test_steam_feed_from_an_old_producer_is_incomplete_when_details_are_missing():
    s = steam_snapshot(steam([(1, "One", "game")], wishlisted=2))          # no "unfetched" key at all
    assert len(s.entries) == 1 and s.completeness == {"proof": "ids", "expected": 2}

def test_steam_empty_wishlist_is_a_complete_zero_entry_generation():
    s = steam_snapshot(steam([], unfetched=[]))
    assert s.entries == [] and s.completeness == {"proof": "ids", "expected": 0}

def test_xbox_entries_use_product_kind_and_the_metadata_proves_the_file():
    raw = xbox_bytes()
    s = xbox_snapshot(raw, meta(raw), None)
    assert s.generation == "2026-12-03T17:30:06Z" and s.completeness == {"proof": "count", "expected": 2}
    assert s.entries[1] == {"key": "9BBB", "title": "Alpha Pack", "kind": "addon", "fields": {
        "platforms": ["PC"], "added": "2026-10-22T05:52:28Z",
        "game_pass": [{"name": "PC Game Pass", "entry": None, "exit": None}], "game_pass_at_launch": True}}

def test_xbox_list_and_metadata_from_different_runs_are_refused():
    raw = xbox_bytes()
    with pytest.raises(FeedProblem) as e:
        xbox_snapshot(raw, meta(raw, sha="0" * 64), None)
    assert e.value.reason == "feed and metadata disagree"

def test_xbox_feed_from_an_old_producer_is_delivered_as_unproven():
    s = xbox_snapshot(xbox_bytes(), None, "Thu, 03 Dec 2026 17:30:06 GMT")
    assert s.generation == "2026-12-03T17:30:06+00:00" and s.completeness == {"proof": "none"} and len(s.entries) == 2
    with pytest.raises(FeedProblem):
        xbox_snapshot(xbox_bytes(), None, None)

@pytest.mark.parametrize("raw", [b"<html>502</html>", b'{"generated_at": "x"', b"[]", b'{"games": []}', b"\xff\xfe"])
def test_steam_rejects_anything_that_is_not_the_feed(raw):
    with pytest.raises(FeedProblem):
        steam_snapshot(raw)

@pytest.mark.parametrize("raw", [b"<html>502</html>", b'{"a": 1}', b'[{"title": "no id"}]', b"[1, 2]"])
def test_xbox_rejects_anything_that_is_not_the_feed(raw):
    with pytest.raises(FeedProblem):
        xbox_snapshot(raw, None, "Thu, 03 Dec 2026 17:30:06 GMT")

def test_status():
    s = parse_status(b'{"attempt_at": "2026-12-03T17:45:00Z", "outcome": "failed", "error": "HTTPError", "generation": "2026-12-03T17:30:06Z"}')
    assert (s.attempt_at, s.outcome, s.error, s.generation) == ("2026-12-03T17:45:00Z", "failed", "HTTPError", "2026-12-03T17:30:06Z")
    assert parse_status(None) is None
    for bad in (b"nope", b"[]", b'{"outcome": "maybe", "attempt_at": "x"}', b'{"outcome": "ok"}'):
        with pytest.raises(FeedProblem):
            parse_status(bad)

def test_xbox_count_that_differs_from_the_list_is_passed_on_as_the_proof():
    raw = xbox_bytes()
    s = xbox_snapshot(raw, meta(raw, count=3), None)
    assert len(s.entries) == 2 and s.completeness == {"proof": "count", "expected": 3}


# --- Strictness that is pinned as it stands -------------------------------------------------
def test_xbox_sha_in_the_metadata_may_be_uppercase():
    raw = xbox_bytes()
    s = xbox_snapshot(raw, meta(raw, sha=hashlib.sha256(raw).hexdigest().upper()), None)
    assert len(s.entries) == 2


def test_xbox_sha_with_the_wrong_digits_or_a_non_string_is_refused():
    raw = xbox_bytes()
    with pytest.raises(FeedProblem) as e:
        xbox_snapshot(raw, meta(raw, sha="F" * 64), None)
    assert e.value.reason == "feed and metadata disagree"
    bad = json.dumps({"generated_at": "2026-12-03T17:30:06Z", "count": 2, "sha": 1, "sha256": 7}).encode()
    with pytest.raises(FeedProblem) as e:
        xbox_snapshot(raw, bad, None)
    assert e.value.reason == "unexpected shape"


def test_xbox_last_modified_without_a_zone_is_read_as_utc():
    s = xbox_snapshot(xbox_bytes(), None, "Thu, 03 Dec 2026 17:30:06")
    assert s.generation == "2026-12-03T17:30:06+00:00" and s.completeness == {"proof": "none"}


def test_xbox_last_modified_with_an_offset_keeps_it():
    s = xbox_snapshot(xbox_bytes(), None, "Thu, 03 Dec 2026 09:30:06 -0800")
    assert s.generation == "2026-12-03T09:30:06-08:00"


@pytest.mark.parametrize("modified", ["yesterday", "Thu, 99 Dec 2026 17:30:06 GMT", ""])
def test_xbox_last_modified_that_is_not_a_date_is_refused(modified):
    with pytest.raises(FeedProblem) as e:
        xbox_snapshot(xbox_bytes(), None, modified)
    assert e.value.reason == "unexpected shape"


@pytest.mark.parametrize("appid", [True, False, "1", 1.0, None])
def test_steam_appid_that_is_not_an_int_refuses_the_feed(appid):
    feed = json.loads(steam([(1, "One", "game")], unfetched=[]))
    feed["games"][0]["appid"] = appid
    with pytest.raises(FeedProblem) as e:
        steam_snapshot(json.dumps(feed).encode())
    assert e.value.reason == "unexpected shape"


def test_steam_unfetched_bool_or_count_bool_refuses_the_feed():
    for mutate in (lambda f: f.update(unfetched=[True]), lambda f: f["counts"].update(wishlisted=True)):
        feed = json.loads(steam([(1, "One", "game")], unfetched=[]))
        mutate(feed)
        with pytest.raises(FeedProblem):
            steam_snapshot(json.dumps(feed).encode())


@pytest.mark.parametrize("typ", ["missing", None, 3, ["game"]])
def test_steam_record_without_a_string_type_refuses_the_whole_feed(typ):
    # decided 2026-12-11: fail closed, even though the other record is fine
    feed = json.loads(steam([(1, "One", "game"), (2, "Two", "game")], unfetched=[]))
    if typ == "missing":
        del feed["games"][1]["type"]
    else:
        feed["games"][1]["type"] = typ
    with pytest.raises(FeedProblem) as e:
        steam_snapshot(json.dumps(feed).encode())
    assert e.value.reason == "unexpected shape"
