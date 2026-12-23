import json
import threading

import pytest
from fastapi.testclient import TestClient
from helpers import STEAM, k, ts

from mirror.api import create_app
from mirror.config import Config
from mirror.records import Store

TOKENS = "apollo:publish+state+read=aaa,ally-x20:state+read=bbb,agent:read=ccc"
PROFILES = json.dumps({"ally-x20": {"cover": {"max_width": 300}}})
APOLLO = {"Authorization": "Bearer aaa"}
ALLY = {"Authorization": "Bearer bbb"}
AGENT = {"Authorization": "Bearer ccc"}


@pytest.fixture
def client(tmp_path):
    config = Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_PROFILES": PROFILES,
                              "MIRROR_DB": str(tmp_path / "m.sqlite")})
    store = Store(config.db_path)
    yield TestClient(create_app(config, store))
    store.close()


def game(key=f"{STEAM}:1", name="Zelda"):
    return {"game_key": key, "ops": [{"op_id": f"{key}/{name}"[-64:], "field": "name",
                                      "value": name, "changed_at": ts(0), "base_rev": None}]}


def push(client, games, host="apollo", headers=APOLLO):
    return client.post(f"/v1/hosts/{host}/push", headers=headers, json={
        "mirror_id": client.app.state.store.mirror_id(), "sent_at": ts(0), "cursor": 0,
        "bulk": False, "games": games})


def test_healthz_no_auth(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/v1/status").status_code == 401
    assert client.get("/openapi.json").status_code == 404


def test_push_host_mismatch_403(client):
    assert push(client, [game()], host="ally-x20").status_code == 403


def test_push_requires_writer_scope(client):
    assert push(client, [game()], host="agent", headers=AGENT).status_code == 403
    assert push(client, [game()], headers={}).status_code == 401


def test_push_roundtrip_then_changes(client):
    r = push(client, [game()])
    assert r.status_code == 200 and r.json()["results"][0]["ops"][0]["result"] == "accepted"
    c = client.get("/v1/changes?since=0", headers=ALLY).json()
    assert c["records"][0]["game_key"] == k(1)
    assert c["records"][0]["fields"]["name"]["value"] == "Zelda"
    assert c["head"] == c["next"] == 1


def test_changes_params(client):
    assert client.get("/v1/changes?since=-1", headers=ALLY).status_code == 422
    assert client.get("/v1/changes?limit=0", headers=ALLY).status_code == 422
    assert client.get("/v1/changes?limit=501", headers=ALLY).status_code == 422
    assert client.get("/v1/changes?limit=500", headers=ALLY).status_code == 200


def test_changes_records_pull(client):
    push(client, [game()])
    client.get("/v1/changes?since=1", headers=ALLY)
    host = client.get("/v1/status", headers=ALLY).json()["hosts"]["ally-x20"]
    assert host["last_pull_seq"] == 1


def test_dry_run_pull_not_recorded(client):
    assert client.get("/v1/changes?since=0&dry_run=1", headers=ALLY).status_code == 200
    assert "ally-x20" not in client.get("/v1/status", headers=ALLY).json()["hosts"]


def test_agent_read_token_not_recorded_as_host(client):
    client.get("/v1/changes", headers=AGENT)
    assert "agent" not in client.get("/v1/status", headers=AGENT).json()["hosts"]


def test_get_game_404(client):
    assert client.get("/v1/games?key=nope", headers=AGENT).status_code == 404


def test_get_game_odd_key(client):
    key = f"{STEAM}:a/b c%20d:e"
    push(client, [game(key)])
    r = client.get("/v1/games", params={"key": key}, headers=AGENT)
    assert r.status_code == 200 and r.json()["game_key"] == key


def test_config_per_host(client):
    r = client.get("/v1/config", headers=ALLY).json()
    assert r["host"] == "ally-x20" and r["role"] == "subscriber"
    assert r["profile"] == {"cover": {"max_width": 300}}
    assert r["local_tags"] and "name" in r["metadata_fields"]
    assert r["state_fields"] == ["completion_status", "favorite", "user_score", "notes"]
    assert r["local_features"] == [] and r["local_categories"] == []
    assert STEAM in r["keyed_plugins"]
    assert r["brake"] == {"games_per_hour": 50, "games_per_push": 200}
    assert set(r["profile_hashes"]) == {"cover", "background", "icon"}
    assert client.get("/v1/config", headers=APOLLO).json()["role"] == "publisher"
    assert client.get("/v1/config", headers=AGENT).json()["profile"] == {}


def test_report_roundtrip_and_errors(client):
    url = "/v1/hosts/apollo/report"
    assert client.post(url, json={"ok": 1}, headers=APOLLO).status_code == 200
    assert client.get("/v1/status", headers=AGENT).json()["hosts"]["apollo"]["report"] == {"ok": 1}
    assert client.post(url, content=b"\xff\xfe", headers=APOLLO).status_code == 400
    assert client.post(url, content=b"[1]", headers=APOLLO).status_code == 400


def test_report_with_lone_surrogate_400(client):
    r = client.post("/v1/hosts/apollo/report", content=b'{"a": "\\ud800"}', headers=APOLLO)
    assert r.status_code in (200, 400)  # stored escaped or rejected, never a 500
    assert client.get("/v1/status", headers=AGENT).status_code == 200


def test_report_size_limit_413(client):
    big = json.dumps({"x": "a" * 70000})
    r = client.post("/v1/hosts/apollo/report", content=big, headers=APOLLO)
    assert r.status_code == 413


def test_report_limit_not_trusting_content_length(client):
    def chunks():
        for _ in range(70):
            yield b" " * 1024
    r = client.post("/v1/hosts/apollo/report", content=chunks(), headers=APOLLO)
    assert r.status_code == 413


def test_push_over_8mib_413(client):
    blob = b'{"games": [], "pad": "' + b"a" * (8 * 1024 * 1024) + b'"}'
    assert client.post("/v1/hosts/apollo/push", content=blob, headers=APOLLO).status_code == 413


def test_push_bad_bodies_400(client):
    url = "/v1/hosts/apollo/push"
    assert client.post(url, content=b"nope", headers=APOLLO).status_code == 400
    assert client.post(url, json={"games": "x"}, headers=APOLLO).status_code == 400
    assert client.post(url, json=[], headers=APOLLO).status_code == 400


def test_push_surrogate_key_echoed_escaped(client):
    body = json.dumps({"mirror_id": client.app.state.store.mirror_id(), "sent_at": ts(0),
                       "cursor": 0, "games": [{"game_key": "p:\ud800x", "ops": []}]})
    r = client.post("/v1/hosts/apollo/push", content=body, headers=APOLLO)
    assert r.status_code == 200
    assert r.content.isascii() and b"\\ud800" in r.content


@pytest.fixture
def roomy_threads():
    """uv's static musl CPython gives new threads a stack too small for its own recursion check,
    so a deep body segfaults it instead of raising. The image's CPython needs no such help."""
    previous = threading.stack_size(8 * 1024 * 1024)
    yield
    threading.stack_size(previous)


# A report is capped at 64 KiB, so a deeper one is refused before it is parsed.
@pytest.mark.parametrize("route,depth", [("push", 200_000), ("report", 60_000)])
def test_deeply_nested_body_400(roomy_threads, client, route, depth):
    r = client.post(f"/v1/hosts/apollo/{route}", content=b"[" * depth, headers=APOLLO)
    assert r.status_code == 400 and r.json() == {"detail": "body is not valid JSON"}
    assert client.get("/healthz").status_code == 200
