"""Steam collector round trips through real HTTP handlers and the Game Library API."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from gamelib.sources import REGISTRY

STEAM_KEY = "fake+key&value"
STEAM_ID = "76561190000000000"
COLLECT_TOKEN = "steam-tok"
STEAM_PATH = "/IPlayerService/GetOwnedGames/v1/"
FIRST = "2026-12-03T10:00:00Z"
SECOND = "2026-12-03T11:00:00Z"
SNAPSHOT = "/v1/sources/steam/snapshot"
ATTEMPTS = "/v1/sources/steam/attempts"
GAMES = [
    {"appid": 101, "name": "Candle Quest", "playtime_forever": 22, "img_icon_url": "example"},
    {"appid": 202, "name": "Clock Tower Trek", "playtime_forever": 0},
]


def inventory(count, games):
    return {"response": {"game_count": count, "games": games}}


@pytest.fixture
def wire(client):
    upstream = {"reply": (200, inventory(2, GAMES), {}), "api_reply": None}
    requests = []
    deliveries = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            reply = upstream["reply"]
            if reply is None:
                return  # close the socket without an HTTP response
            self.respond(*reply)

        def do_PUT(self):
            self.deliver()

        def do_POST(self):
            self.deliver()

        def deliver(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            response = client.request(self.command, self.path, json=body,
                                      headers={"Authorization": self.headers.get("Authorization", "")})
            status, doc, headers = upstream["api_reply"] or (response.status_code, response.json(), {})
            deliveries.append((self.command, self.path, body, status, doc))
            self.respond(status, doc, headers)

        def respond(self, status, doc, headers):
            raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", upstream, requests, deliveries
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def run(wire, set_now, T, monkeypatch):
    def collect(at=FIRST, reply=None, expected_exit=0):
        from gamelib.collect import steam

        base, upstream, _, deliveries = wire
        if reply is not None:
            upstream["reply"] = reply
        monkeypatch.setattr(steam, "STEAM_URL", base + STEAM_PATH)
        set_now(at)
        env = {"GAMELIB_STEAM_API_KEY": STEAM_KEY, "GAMELIB_STEAM_ID": STEAM_ID,
               "GAMELIB_API_URL": base + "/", "GAMELIB_COLLECT_TOKEN": COLLECT_TOKEN}
        assert steam.main(env, now=lambda: T(at)) == expected_exit
        return deliveries[-1]
    return collect


def state(client, READ):
    return next(s for s in client.get("/v1/sources", headers=READ).json()["sources"] if s["id"] == "steam")


def titles(client, READ, filters=""):
    response = client.get("/v1/titles?list=library&status=owned" + filters, headers=READ)
    assert response.status_code == 200
    return [row["title"] for row in response.json()["rows"]]


def test_steam_source_runs_daily_and_uses_count_proof():
    source = REGISTRY.get("steam")
    assert source is not None
    assert (source.list, source.mode, source.expected_interval_s, source.proof) == ("library", "pull", 86400, "count")


def test_collect_queries_steam_and_publishes_owned_licensed_digital_copies(wire, run, client, READ):
    from gamelib.collect import steam

    assert steam.STEAM_URL == "https://api.steampowered.com" + STEAM_PATH
    method, path, body, status, result = run()
    (_, _, requests, _) = wire
    assert len(requests) == 1
    target = urlsplit(requests[0])
    assert target.path == STEAM_PATH
    query = parse_qs(target.query)
    assert set(query) == {"key", "input_json"}
    assert query["key"] == [STEAM_KEY]
    assert json.loads(query["input_json"][0]) == {
        "steamid": STEAM_ID, "include_appinfo": True, "include_played_free_games": True, "skip_unvetted_apps": False}
    assert (method, path, status, result["complete"]) == ("PUT", SNAPSHOT, 200, True)
    assert body["completeness"] == {"proof": "count", "expected": 2}
    assert [(entry["key"], entry["title"]) for entry in body["entries"]] == [
        ("101", "Candle Quest"), ("202", "Clock Tower Trek")]
    response = client.post("/v1/match", json={"titles": ["Candle Quest"], "require": ["steam"]}, headers=READ)
    item = response.json()["results"][0]
    assert item["verdict"] == "owned"
    copy, = item["owned"]
    assert [copy[k] for k in ("source", "format", "storefront", "platforms", "platform_basis")] == [
        "steam", "digital", "steam", ["windows"], "licensed"]
    assert titles(client, READ, "&exclude_format=disc") == ["Candle Quest", "Clock Tower Trek"]
    assert titles(client, READ, "&exclude_format=digital") == []


def test_count_mismatch_marks_partial_and_preserves_absent_games(run, client, READ):
    run()
    data = inventory(2, [{"appid": 303, "name": "Harbor Jump"}])
    method, path, body, status, result = run(SECOND, (200, data, {}))
    assert (method, path, status, result["complete"], result["removed"]) == ("PUT", SNAPSHOT, 200, False, 0)
    assert body["completeness"] == {"proof": "count", "expected": 2}
    assert state(client, READ)["state"] == "partial"
    assert titles(client, READ) == ["Candle Quest", "Clock Tower Trek", "Harbor Jump"]


def test_proven_empty_inventory_is_held(run, client, READ):
    run()
    method, path, body, status, result = run(SECOND, (200, {"response": {"game_count": 0}}, {}))
    assert (method, path, status, result["error"]) == ("PUT", SNAPSHOT, 409, "held_empty")
    assert body["completeness"] == {"proof": "count", "expected": 0}
    assert state(client, READ)["state"] == "held"
    assert titles(client, READ) == ["Candle Quest", "Clock Tower Trek"]


def test_proven_large_shrink_is_held(run, client, READ):
    games = [{"appid": appid, "name": f"Game {appid}"} for appid in range(101, 113)]
    run(reply=(200, inventory(12, games), {}))
    _, _, _, status, result = run(SECOND, (200, inventory(1, games[:1]), {}))
    assert (status, result["error"]) == (409, "held_shrink")
    assert state(client, READ)["state"] == "held"
    assert len(titles(client, READ)) == 12


def test_complete_inventory_can_remove_an_absent_game(run, client, READ):
    run()
    _, _, _, status, result = run(SECOND, (200, inventory(1, GAMES[:1]), {}))
    assert (status, result["complete"], result["removed"]) == (200, True, 1)
    assert titles(client, READ) == ["Candle Quest"]


@pytest.mark.parametrize("data", [
    {"response": {}},
    inventory(True, GAMES),
    inventory(-1, GAMES),
    {"response": {"game_count": 1}},
    inventory(2, {"appid": 101}),
    inventory(2, [GAMES[0], GAMES[0]]),
    inventory(1, [{"appid": True, "name": "Wrong ID"}]),
    inventory(1, [{"appid": 101, "name": 42}]),
    inventory(1, [{"appid": 101, "name": "\ud800"}]),
    b"{broken",
], ids=["private", "bool-count", "negative-count", "missing-games", "not-a-list", "duplicate-appid", "bool-appid",
        "bad-name", "invalid-unicode", "invalid-json"])
def test_bad_upstream_response_reports_failure_without_changing_games(data, run, client, READ):
    run()
    method, path, body, status, result = run(SECOND, (200, data, {}))
    assert (method, path, status, result["applied"]) == ("POST", ATTEMPTS, 200, True)
    assert body["outcome"] == "failed"
    assert state(client, READ)["state"] == "failed"
    assert titles(client, READ) == ["Candle Quest", "Clock Tower Trek"]


def test_missing_names_are_kept_as_untitled_app_ids(run, client, READ):
    _, _, body, status, result = run(reply=(200, inventory(1, [{"appid": 101}]), {}))
    assert (status, result["complete"], result["added"]) == (200, True, 1)
    assert [(entry["key"], entry["title"]) for entry in body["entries"]] == [("101", "")]
    assert state(client, READ)["state"] == "titles_pending"
    assert state(client, READ)["untitled_count"] == 1


def test_transport_failure_reports_failure_without_credentials(run, wire, capsys):
    wire[1]["reply"] = None
    method, path, body, status, result = run()
    assert (method, path, status, result["applied"]) == ("POST", ATTEMPTS, 200, True)
    captured = capsys.readouterr()
    for value in (STEAM_KEY, STEAM_ID, COLLECT_TOKEN, "input_json"):
        assert value not in captured.out + captured.err + json.dumps(body)


@pytest.mark.parametrize("code, target", [
    (301, f"/capture?key={STEAM_KEY}"),
    (302, f"https://[malformed?key={STEAM_KEY}"),
    (303, f"/capture?key={STEAM_KEY}"),
    (307, f"/capture?key={STEAM_KEY}"),
    (308, f"/capture?key={STEAM_KEY}"),
])
def test_steam_redirect_is_refused_without_parsing_its_location(code, target, run, wire, capsys):
    method, path, body, status, result = run(reply=(code, {}, {"Location": target}))
    assert len(wire[2]) == 1
    assert (method, path, status, result["applied"]) == ("POST", ATTEMPTS, 200, True)
    captured = capsys.readouterr()
    assert STEAM_KEY not in captured.out + captured.err + json.dumps(body)


@pytest.mark.parametrize("status, field", [(403, "error"), (200, "outcome")])
def test_unexpected_api_responses_cannot_echo_credentials(run, wire, capsys, status, field):
    wire[1]["api_reply"] = (status, {field: COLLECT_TOKEN}, {})
    run(expected_exit=1)
    captured = capsys.readouterr()
    assert COLLECT_TOKEN not in captured.out + captured.err


@pytest.mark.parametrize("target", ["/capture", "https://[malformed"])
def test_api_refuses_redirect_of_failed_attempt_posts(run, wire, target):
    wire[1]["api_reply"] = (302, {}, {"Location": target})
    method, path, _, status, _ = run(reply=(200, {"response": {}}, {}), expected_exit=1)
    assert (method, path, status) == ("POST", ATTEMPTS, 302)
    _, _, requests, deliveries = wire
    assert len(requests) == len(deliveries) == 1


@pytest.mark.parametrize("key", ["bad", "0101", "0", "١٠١"])
def test_ingest_rejects_invalid_steam_keys(client, key):
    payload = {"generation": FIRST, "attempt_at": FIRST, "completeness": {"proof": "count", "expected": 1},
               "entries": [{"key": key, "title": "Candle Quest", "fields": {}}]}
    response = client.put(SNAPSHOT, json=payload, headers={"Authorization": f"Bearer {COLLECT_TOKEN}"})
    assert response.status_code == 422


@pytest.mark.parametrize("missing", ["GAMELIB_STEAM_API_KEY", "GAMELIB_STEAM_ID",
                                     "GAMELIB_API_URL", "GAMELIB_COLLECT_TOKEN"])
def test_main_reports_missing_settings_without_values(missing, capsys):
    from gamelib.collect.steam import main

    env = {"GAMELIB_STEAM_API_KEY": STEAM_KEY, "GAMELIB_STEAM_ID": STEAM_ID,
           "GAMELIB_API_URL": "http://127.0.0.1:9", "GAMELIB_COLLECT_TOKEN": COLLECT_TOKEN}
    del env[missing]
    assert main(env) == 2
    captured = capsys.readouterr()
    assert missing in captured.err
    for value in env.values():
        assert value not in captured.out + captured.err


@pytest.mark.parametrize("value", ["game-library:8080", "game-library", "ftp://game-library",
                                   "http://[bad", "http://h:bad/x"])
def test_main_refuses_an_api_url_without_a_scheme(value, capsys, monkeypatch):
    from gamelib.collect import steam

    env = {"GAMELIB_STEAM_API_KEY": STEAM_KEY, "GAMELIB_STEAM_ID": STEAM_ID,
           "GAMELIB_API_URL": value, "GAMELIB_COLLECT_TOKEN": COLLECT_TOKEN}
    monkeypatch.setattr(steam, "collect", lambda *a, **k: pytest.fail("collect was called"))
    assert steam.main(env) == 2
    captured = capsys.readouterr()
    assert "GAMELIB_API_URL" in captured.err
    for secret in (STEAM_KEY, COLLECT_TOKEN):
        assert secret not in captured.out + captured.err
