"""The seam between the producers and the service: real files written by the two calendar tools' own code
(tests/fixtures/producers/, see its README) fed byte for byte through `collect` into the real app."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gamelib.collect.run import Fetched, collect

FIXTURES = Path(__file__).parent / "fixtures" / "producers"
BASE = "https://feeds.example"
FOLDERS = {"steam": "steam-wishlist-calendar", "xbox": "xbox-wishlist-calendar"}
SOURCES = {"steam": "steam-wishlist", "xbox": "xbox-wishlist"}
NOW = "2026-12-03T10:01:00Z"


def files_of(scenario: str) -> dict[str, bytes]:
    """The scenario's files at the URLs the collector reads them from; the other source's are absent (404)."""
    folder = FOLDERS[scenario.split("-")[0]]
    return {f"{BASE}/{folder}/{p.name}": p.read_bytes() for p in (FIXTURES / scenario).iterdir()}


def fetch_from(files: dict[str, bytes]):
    def fetch(url):
        raw = files.get(url)
        return Fetched(404, b"", None) if raw is None else Fetched(200, raw, None)
    return fetch


@pytest.fixture
def deliver(client, FEEDS, set_now):
    set_now(NOW)

    def api(method, path, body):
        r = client.request(method, path, json=body, headers=FEEDS)
        return r.status_code, r.json()

    def run(scenario):
        now = datetime(2026, 12, 3, 10, 1, tzinfo=timezone.utc)
        return collect(fetch_from(files_of(scenario)), api, BASE, lambda: now, lambda s: None)
    return run


def state_of(client, READ, source):
    [s] = [s for s in client.get("/v1/sources", headers=READ).json()["sources"] if s["id"] == source]
    return s


def gate(client, READ, source):
    return client.get(f"/v1/titles?require={source}", headers=READ)


@pytest.mark.parametrize("scenario,titles", [
    ("steam-ok", ["Example Game 1001", "Example Game 1002"]),
    ("xbox-ok", ["Example Quest Premium Edition", "Example Racer", "Example Sequel"])])
def test_an_ok_feed_is_ready(client, READ, deliver, scenario, titles):
    source = SOURCES[scenario.split("-")[0]]
    assert deliver(scenario) == 0
    r = gate(client, READ, source)
    assert r.status_code == 200
    assert sorted(x["title"] for x in r.json()["rows"]) == titles       # only this source holds data
    assert state_of(client, READ, source)["state"] == "ok"


def test_an_unfetched_steam_id_is_titles_pending(client, READ, deliver):
    assert deliver("steam-unfetched") == 0
    r = gate(client, READ, "steam-wishlist")
    assert r.status_code == 503
    assert r.json()["not_ready"] == [{"id": "steam-wishlist", "state": "titles_pending", "reason": "1 untitled"}]


def test_an_empty_steam_wishlist_after_a_non_empty_one_is_held(client, READ, deliver):
    assert deliver("steam-ok") == 0
    assert deliver("steam-empty") == 0       # held_empty is an answer the service chose
    r = gate(client, READ, "steam-wishlist")
    assert r.status_code == 503 and r.json()["not_ready"][0]["state"] == "held"
    assert state_of(client, READ, "steam-wishlist")["entries"] == 2      # the earlier data stays


@pytest.mark.parametrize("scenario,error", [("steam-failed-after-ok", "HTTPError"),
                                            ("xbox-failed-after-ok", "FetchError")])
def test_a_producer_failure_after_a_good_run_is_failed(client, READ, deliver, scenario, error):
    source = SOURCES[scenario.split("-")[0]]
    assert deliver(scenario) == 0
    r = gate(client, READ, source)
    assert r.status_code == 503
    assert r.json()["not_ready"] == [{"id": source, "state": "failed", "reason": f"producer: {error}"}]
    assert state_of(client, READ, source)["entries"] > 0       # the good run's data was delivered first
