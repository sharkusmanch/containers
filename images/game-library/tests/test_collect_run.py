"""The collector command: fake feeds and a fake or real API, observed from outside."""
import hashlib
import http.client
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

from gamelib.collect.run import Fetched, _urllib_api, _urllib_fetch, collect, main

BASE = "https://feeds.example"
STEAM = f"{BASE}/steam-wishlist-calendar"
XBOX = f"{BASE}/xbox-wishlist-calendar"
SW, XW = "steam-wishlist", "xbox-wishlist"


def ts(hhmm: str) -> str:
    return f"2026-12-03T{hhmm}:00Z"


def at(hhmm: str) -> datetime:
    return datetime(2026, 12, 3, int(hhmm[:2]), int(hhmm[3:]), tzinfo=timezone.utc)


def j(doc) -> bytes:
    return json.dumps(doc).encode()


def steam_doc(gen, games, unfetched=(), wishlisted=None, with_unfetched=True):
    doc = {"generated_at": gen, "steam_id": "x",
           "counts": {"wishlisted": len(games) + len(unfetched) if wishlisted is None else wishlisted},
           "unfetched": list(unfetched),
           "games": [{"appid": a, "name": n, "type": t, "kind": "released"} for a, n, t in games]}
    if not with_unfetched:
        del doc["unfetched"]
    return j(doc)


def good_steam(gen="10:00", n=2, **kw):
    return steam_doc(ts(gen), [(i, f"Steam {i}", "game") for i in range(1, n + 1)], **kw)


def xbox_list(n=2, kinds=None):
    return j([{"productId": f"P{i}", "title": f"Xbox {i}", "productKind": (kinds or {}).get(i, "game"),
               "platforms": ["xbox"], "added": "2026-01-01"} for i in range(1, n + 1)])


def xbox_meta(raw_list, gen="10:00", count=None):
    return j({"generated_at": ts(gen), "count": len(json.loads(raw_list)) if count is None else count,
              "sha256": hashlib.sha256(raw_list).hexdigest()})


def status(gen, outcome="ok", attempt_at=None, error=None):
    return j({"attempt_at": ts(attempt_at or gen), "outcome": outcome, "error": error,
              "generation": ts(gen) if gen else None})


class Feeds:
    """URL -> Fetched | bytes | list of those (served in order, the last repeated) | exception."""

    def __init__(self, files=None, events=None):
        self.files = dict(files or {})
        self.events = [] if events is None else events
        self.reads = {}

    def set(self, url, value):
        self.files[url] = value

    def __call__(self, url):
        self.events.append(("read", url))
        self.reads[url] = self.reads.get(url, 0) + 1
        value = self.files.get(url)
        if isinstance(value, list):
            value = value[min(self.reads[url], len(value)) - 1]
        if isinstance(value, Exception):
            raise value
        if value is None:
            return Fetched(404, b"", None)
        if isinstance(value, bytes):
            return Fetched(200, value, None)
        return value


def serve(steam=None, xbox=None, xmeta=None, sstatus=None, xstatus=None, modified=None, **kw):
    files = {}
    if steam is not None:
        files[f"{STEAM}/wishlist.json"] = steam
    if sstatus is not None:
        files[f"{STEAM}/status.json"] = sstatus
    if xbox is not None:
        files[f"{XBOX}/wishlist.json"] = Fetched(200, xbox, modified) if modified else xbox
    if xmeta is not None:
        files[f"{XBOX}/wishlist.meta.json"] = xmeta
    if xstatus is not None:
        files[f"{XBOX}/status.json"] = xstatus
    return Feeds(files, **kw)


def full_feeds(gen="10:00", steam_n=2, xbox_n=2):
    xl = xbox_list(xbox_n)
    return serve(steam=good_steam(gen, steam_n), sstatus=status(gen), xbox=xl, xmeta=xbox_meta(xl, gen),
                 xstatus=status(gen))


class RecordingApi:
    def __init__(self, reply=None, events=None):
        self.calls, self.reply, self.events = [], reply, events

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if self.events is not None:
            self.events.append(("api", method, path))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply or (200, {"outcome": "applied"})

    def to(self, source, kind=None):
        return [c for c in self.calls if f"/{source}/" in c[1] and (kind is None or c[1].endswith(kind))]


@pytest.fixture
def end_to_end(client, FEEDS):
    calls, results = [], []

    def api(method, path, body):
        r = client.request(method, path, json=body, headers=FEEDS)
        try:
            doc = r.json()
        except ValueError:
            doc = {}
        calls.append((method, path, body))
        results.append((r.status_code, doc))
        return r.status_code, doc
    api.calls, api.results = calls, results
    return api


def run(feeds, api, clock="10:00", sleep=None):
    return collect(feeds, api, BASE, lambda: at(clock), sleep or (lambda s: None))


def rows(client, READ, query="?list=wishlist"):
    r = client.get(f"/v1/titles{query}", headers=READ)
    assert r.status_code == 200, r.json()
    return sorted(x["title"] for x in r.json()["rows"])


def gate(client, READ, source="steam-wishlist,xbox-wishlist"):
    return client.get(f"/v1/titles?require={source}", headers=READ)


def test_both_feeds_are_delivered(client, end_to_end, READ, set_now):
    set_now(ts("10:01"))
    assert run(full_feeds(), end_to_end) == 0
    assert [(m, p) for m, p, _ in end_to_end.calls] == [
        ("PUT", f"/v1/sources/{SW}/snapshot"), ("PUT", f"/v1/sources/{XW}/snapshot")]
    r = gate(client, READ)
    assert r.status_code == 200
    assert sorted(x["title"] for x in r.json()["rows"]) == ["Steam 1", "Steam 2", "Xbox 1", "Xbox 2"]
    assert rows(client, READ, "?list=library") == []


def test_an_addon_and_a_dlc_are_stored_but_not_listed(client, end_to_end, READ, set_now):
    set_now(ts("10:01"))
    xl = xbox_list(2, kinds={2: "addon"})
    feeds = serve(steam=steam_doc(ts("10:00"), [(1, "Steam Game", "game"), (2, "Steam DLC", "dlc")]),
                  xbox=xl, xmeta=xbox_meta(xl))
    assert run(feeds, end_to_end) == 0
    assert gate(client, READ).status_code == 200
    assert rows(client, READ) == ["Steam Game", "Xbox 1"]


def test_contract_case_7_mixed_feed_pair(client, end_to_end, READ, set_now):
    set_now(ts("10:01"))
    events = []
    xl = xbox_list(2)
    old_meta = xbox_meta(xbox_list(3), "09:45")
    feeds = serve(steam=good_steam(), xbox=xl, xmeta=[old_meta, old_meta, xbox_meta(xl)], events=events)
    sleeps = []
    api = RecordingApi(events=events)
    assert run(feeds, api, sleep=sleeps.append) == 0
    assert sleeps == [2, 2]
    xbox_events = [i for i, e in enumerate(events) if e == ("api", "PUT", f"/v1/sources/{XW}/snapshot")]
    assert len(xbox_events) == 1 and len(api.to(XW)) == 1
    third_read = [i for i, e in enumerate(events) if e == ("read", f"{XBOX}/wishlist.json")][2]
    assert xbox_events[0] > third_read
    assert feeds.reads[f"{XBOX}/wishlist.json"] == 3
    assert api.to(XW)[0][2]["generation"] == ts("10:00")


def test_feed_that_keeps_changing_is_reported(set_now):
    xl = xbox_list(2)
    feeds = serve(steam=good_steam(), xbox=xl, xmeta=xbox_meta(xbox_list(3)))
    api, sleeps = RecordingApi(), []
    assert run(feeds, api, sleep=sleeps.append) == 0
    assert feeds.reads[f"{XBOX}/wishlist.json"] == 3 and sleeps == [2, 2]
    assert len(api.to(XW)) == 1
    method, path, body = api.to(XW)[0]
    assert (method, path) == ("POST", f"/v1/sources/{XW}/attempts")
    assert body["reason"] == "feed kept changing" and body["stage"] == "collector"
    assert body["attempt_at"] == "2026-12-03T10:00:00.000000Z"


def test_contract_case_9_producer_failure_behind_a_fresh_file(client, end_to_end, READ, set_now):
    steam = good_steam("10:00")
    set_now(ts("10:00"))
    assert run(serve(steam=steam, sstatus=status("10:00")), end_to_end) == 0
    before = rows(client, READ)
    set_now(ts("10:16"))
    feeds = serve(steam=steam, sstatus=status("10:00", "failed", "10:15", "HTTPError"))
    assert run(feeds, end_to_end, clock="10:16") == 0
    r = client.get(f"/v1/titles?require={SW}", headers=READ)
    assert r.status_code == 503
    nr = r.json()["not_ready"]
    assert [(x["id"], x["state"], x["reason"]) for x in nr] == [(SW, "failed", "producer: HTTPError")]
    assert rows(client, READ) == before


def test_contract_case_10_old_body_new_success_marker(client, end_to_end, READ, set_now):
    old = good_steam("10:00")
    set_now(ts("10:00"))
    run(serve(steam=old, sstatus=status("10:00")), end_to_end)
    set_now(ts("10:15"))
    run(serve(steam=old, sstatus=status("10:00", "failed", "10:15", "HTTPError")), end_to_end, clock="10:15")
    assert client.get(f"/v1/titles?require={SW}", headers=READ).status_code == 503

    set_now(ts("10:16"))
    n = len(end_to_end.calls)
    feeds = serve(steam=old, sstatus=status("10:15"))
    assert run(feeds, end_to_end, clock="10:16") == 0
    mine = [c for c in end_to_end.calls[n:] if f"/{SW}/" in c[1]]
    assert [(m, p.rsplit("/", 1)[1]) for m, p, _ in mine] == [("POST", "attempts")]
    assert mine[0][2]["reason"] == "feed kept changing" and mine[0][2]["attempt_at"].startswith("2026-12-03T10:16:00")
    assert client.get(f"/v1/titles?require={SW}", headers=READ).status_code == 503

    feeds = serve(steam=good_steam("10:15", 3), sstatus=status("10:15"))
    assert run(feeds, end_to_end, clock="10:16") == 0
    assert rows(client, READ) == ["Steam 1", "Steam 2", "Steam 3"]
    r = client.get(f"/v1/titles?require={SW}", headers=READ)
    assert r.status_code == 503 and r.json()["not_ready"][0]["state"] == "failed"

    set_now(ts("10:31"))
    assert run(serve(steam=good_steam("10:30", 3), sstatus=status("10:30")), end_to_end, clock="10:31") == 0
    assert client.get(f"/v1/titles?require={SW}", headers=READ).status_code == 200


def test_unfetched_steam_id_makes_the_source_titles_pending(client, end_to_end, READ, ADMIN, set_now):
    set_now(ts("10:01"))
    doc = steam_doc(ts("10:00"), [(1, "One", "game"), (2, "Two", "game")], unfetched=[7], wishlisted=3)
    assert run(serve(steam=doc, sstatus=status("10:00")), end_to_end) == 0
    r = client.get(f"/v1/titles?require={SW}", headers=READ)
    assert r.status_code == 503
    assert [(x["id"], x["state"]) for x in r.json()["not_ready"]] == [(SW, "titles_pending")]
    put = client.put(f"/v1/entries/{SW}/7/title", json={"title": "Seven"}, headers=ADMIN)
    assert put.status_code == 200
    r = client.get(f"/v1/titles?require={SW}", headers=READ)
    assert r.status_code == 200 and "Seven" in [x["title"] for x in r.json()["rows"]]


def test_feeds_from_old_producers(client, end_to_end, READ, set_now):
    set_now(ts("10:01"))
    full = xbox_list(3)
    run(serve(steam=good_steam(with_unfetched=False), xbox=full, xmeta=xbox_meta(full)), end_to_end)
    assert len(rows(client, READ)) == 5
    set_now(ts("10:16"))
    feeds = serve(steam=good_steam("10:15", with_unfetched=False), xbox=xbox_list(2), modified="Thu, 03 Dec 2026 10:15:00 GMT")
    assert run(feeds, end_to_end, clock="10:16") == 0
    r = gate(client, READ, SW)
    assert r.status_code == 200
    r = gate(client, READ, XW)
    assert r.status_code == 503 and r.json()["not_ready"][0]["state"] == "partial"
    assert len(rows(client, READ)) == 5


def test_html_error_page_with_status_200(client, end_to_end, READ, set_now):
    set_now(ts("10:01"))
    xl = xbox_list(2)
    feeds = serve(steam=b"<html><body>oops</body></html>", xbox=xl, xmeta=xbox_meta(xl))
    assert run(feeds, end_to_end) == 0
    steam = [c for c in end_to_end.calls if f"/{SW}/" in c[1]]
    assert [(m, p.rsplit("/", 1)[1], b["reason"]) for m, p, b in steam] == [("POST", "attempts", "not JSON")]
    assert gate(client, READ, XW).status_code == 200


def test_feed_server_unreachable():
    api = RecordingApi()
    assert run(Feeds({u: OSError("down") for u in (
        f"{STEAM}/status.json", f"{STEAM}/wishlist.json", f"{XBOX}/status.json",
        f"{XBOX}/wishlist.meta.json", f"{XBOX}/wishlist.json")}), api) == 0
    assert [(m, p.rsplit("/", 1)[1], b["reason"]) for m, p, b in api.calls] == [
        ("POST", "attempts", "feed unavailable")] * 2
    assert [p for _, p, _ in api.calls] == [f"/v1/sources/{SW}/attempts", f"/v1/sources/{XW}/attempts"]


def test_a_non_200_other_than_404_is_unavailable():
    api = RecordingApi()
    feeds = full_feeds()
    feeds.set(f"{STEAM}/wishlist.json", Fetched(503, b"", None))
    assert run(feeds, api) == 0
    assert api.to(SW)[0][2]["reason"] == "feed unavailable" and api.to(XW)[0][2].get("generation")


@pytest.mark.parametrize("reply", [OSError("refused"), (401, {"error": "unauthorized"}), (404, {"error": "x"}),
                                   (500, {}), (422, {"error": "invalid"}), (200, {})],
                         ids=["oserror", "401", "404", "500", "422", "non-json-200"])
def test_api_unreachable_or_rejecting(reply, capsys):
    api = RecordingApi(reply=reply)
    assert run(full_feeds(), api) == 1
    assert len(api.to(SW)) == 1 and len(api.to(XW)) == 1
    assert len(capsys.readouterr().out.strip().splitlines()) == 2


@pytest.mark.parametrize("code", ["older_generation", "stale_success", "generation_conflict",
                                  "held_empty", "held_shrink"])
def test_refusals_the_service_chose_are_exit_0(code):
    assert run(full_feeds(), RecordingApi(reply=(409, {"error": code, "message": "m"}))) == 0


def test_an_unknown_409_is_exit_1():
    assert run(full_feeds(), RecordingApi(reply=(409, {"error": "surprise"}))) == 1


def test_same_feed_twice_is_a_noop(client, end_to_end, READ, set_now, capsys):
    set_now(ts("10:01"))
    feeds = full_feeds()
    assert run(feeds, end_to_end) == 0
    assert run(feeds, end_to_end) == 0
    assert [r[1].get("outcome") for r in end_to_end.results] == ["applied", "applied", "noop", "noop"]
    assert gate(client, READ).status_code == 200
    cap = capsys.readouterr()
    assert "noop" in cap.out
    assert "feeds-tok" not in cap.out + cap.err  # the bearer token's value, wherever it might print


@pytest.mark.parametrize("missing", ["GAMELIB_FEEDS_BASE", "GAMELIB_API_URL", "GAMELIB_COLLECT_TOKEN"])
def test_main_needs_its_three_settings(missing, capsys, monkeypatch):
    env = {"GAMELIB_FEEDS_BASE": BASE, "GAMELIB_API_URL": "http://api.example", "GAMELIB_COLLECT_TOKEN": "s3cret"}
    del env[missing]
    import gamelib.collect.run as mod
    monkeypatch.setattr(mod, "collect", lambda *a, **k: pytest.fail("collect was called"))
    assert main(env) == 2
    captured = capsys.readouterr()
    assert missing in captured.err and "s3cret" not in captured.err + captured.out


class _BrokenBody:
    def read(self, *a):
        raise http.client.IncompleteRead(b"par")

    def close(self):
        pass


class _StubOpener:
    def __init__(self, error):
        self.error = error

    def open(self, req, timeout=None):
        raise self.error


@pytest.fixture
def broken_error_body(monkeypatch):
    err = urllib.error.HTTPError("http://x/y", 500, "boom", {}, _BrokenBody())
    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _StubOpener(err))


def test_api_client_turns_a_cut_off_error_body_into_oserror(broken_error_body):
    api = _urllib_api("http://x", "tok")
    with pytest.raises(OSError):
        api("PUT", "/v1/sources/s/snapshot", {})


def test_fetch_client_answers_the_status_of_an_error_response(broken_error_body):
    # the fetch client never reads an error body, so it answers with the status
    assert _urllib_fetch("http://x/y").status == 500


def test_api_client_turns_http_exceptions_while_opening_into_oserror(monkeypatch):
    monkeypatch.setattr(urllib.request, "build_opener",
                        lambda *h: _StubOpener(http.client.RemoteDisconnected("closed")))
    with pytest.raises(OSError):
        _urllib_api("http://x", "tok")("POST", "/p", {})
    with pytest.raises(OSError):
        _urllib_fetch("http://x/y")


# --- Redirects: followed only to the same scheme, host and port --------------------------
@pytest.mark.parametrize("start, target, followed", [
    ("https://feeds.example/a", "https://feeds.example/b", True),
    ("https://feeds.example/a", "https://feeds.example:443/b", True),
    ("http://feeds.example/a", "http://FEEDS.example:80/b", True),
    ("https://feeds.example/a", "http://feeds.example/b", False),
    ("http://feeds.example/a", "https://feeds.example/b", False),
    ("https://feeds.example/a", "https://feeds.example:8443/b", False),
    ("http://feeds.example:8080/a", "http://feeds.example/b", False),
    ("https://feeds.example/a", "https://other.example/b", False),
    ("https://feeds.example/a", "https://feeds.example:bad/b", False),
])
def test_fetch_follows_only_same_origin_redirects(start, target, followed):
    from gamelib.collect.run import _SameHostRedirect
    req = urllib.request.Request(start)
    result = _SameHostRedirect().redirect_request(req, None, 302, "Found", {}, target)
    assert (result is not None) == followed


# --- A feeds or API URL without an http(s) scheme is a settings error -------------------
@pytest.mark.parametrize("name, value", [
    ("GAMELIB_FEEDS_BASE", "file-server:8080/feeds"), ("GAMELIB_FEEDS_BASE", "file-server/feeds"),
    ("GAMELIB_FEEDS_BASE", "ftp://file-server/feeds"), ("GAMELIB_FEEDS_BASE", "http:///feeds"),
    ("GAMELIB_API_URL", "game-library:8080"), ("GAMELIB_API_URL", "game-library"),
    ("GAMELIB_FEEDS_BASE", "http://[bad"), ("GAMELIB_FEEDS_BASE", "http://h:bad/x"),
    ("GAMELIB_API_URL", "http://[bad"), ("GAMELIB_API_URL", "http://h:bad/x"),
])
def test_main_refuses_a_url_without_a_scheme(name, value, capsys, monkeypatch):
    env = {"GAMELIB_FEEDS_BASE": BASE, "GAMELIB_API_URL": "http://api.example", "GAMELIB_COLLECT_TOKEN": "s3cret"}
    env[name] = value
    import gamelib.collect.run as mod
    monkeypatch.setattr(mod, "collect", lambda *a, **k: pytest.fail("collect was called"))
    assert main(env) == 2
    captured = capsys.readouterr()
    assert name in captured.err and "s3cret" not in captured.err + captured.out


# --- GAMELIB_SOURCES: the collector delivers only the wishlist feeds the service has enabled ---
def test_a_disabled_feed_is_neither_read_nor_delivered():
    api = RecordingApi()
    feeds = full_feeds()
    feeds.set(f"{XBOX}/status.json", OSError("must not be read"))
    feeds.set(f"{XBOX}/wishlist.json", OSError("must not be read"))
    assert collect(feeds, api, BASE, lambda: at("10:00"), lambda s: None, sources={SW}) == 0
    assert [p for _, p, _ in api.calls] == [f"/v1/sources/{SW}/snapshot"]


def _main_sources(env_value, monkeypatch):
    env = {"GAMELIB_FEEDS_BASE": BASE, "GAMELIB_API_URL": "http://api.example", "GAMELIB_COLLECT_TOKEN": "s3cret"}
    if env_value is not None:
        env["GAMELIB_SOURCES"] = env_value
    seen = {}
    import gamelib.collect.run as mod

    def fake_collect(*args, sources=None, **kwargs):
        seen["sources"] = sources
        return 0
    monkeypatch.setattr(mod, "collect", fake_collect)
    return main(env), seen.get("sources", "not called")


def test_main_reads_gamelib_sources(monkeypatch):
    assert _main_sources(None, monkeypatch) == (0, None)  # unset: every feed
    assert _main_sources("", monkeypatch) == (0, None)
    assert _main_sources("manual, steam, steam-wishlist", monkeypatch) == (0, frozenset({"steam-wishlist"}))
    assert _main_sources("steam-wishlist,xbox-wishlist", monkeypatch) == (0, frozenset({SW, XW}))


def test_main_refuses_an_unknown_source(monkeypatch, capsys):
    assert _main_sources("steam-wishlist,bogus", monkeypatch) == (2, "not called")
    assert "GAMELIB_SOURCES" in capsys.readouterr().err
