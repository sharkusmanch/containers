import json
import re
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from helpers import KEY, SHA_A, cat, game, k, op

from mirror import __main__ as main_mod
from mirror import cli, metrics, snapshot
from mirror.api import create_app
from mirror.config import Config
from mirror.records import Store

TOKENS = ("apollo:publish+state+read=secret-apollo,ally-x20:state+read=secret-ally,"
          "agent:read=secret-agent")
APOLLO = {"Authorization": "Bearer secret-apollo"}
ALLY = {"Authorization": "Bearer secret-ally"}


def make_config(tmp_path, **env):
    return Config.from_env({"MIRROR_TOKENS": TOKENS, "MIRROR_DB": str(tmp_path / "m.sqlite"),
                            "MIRROR_BLOBS": str(tmp_path / "blobs"),
                            "MIRROR_CACHE": str(tmp_path / "cache"), **env})


@pytest.fixture
def config(tmp_path):
    return make_config(tmp_path)


@pytest.fixture
def store(config):
    store = Store(config.db_path, config.keyed_plugins)
    yield store
    store.close()


@pytest.fixture
def client(config, store):
    return TestClient(create_app(config, store))


def scrape(client) -> dict[str, float]:
    r = client.get("/metrics")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/plain; version=0.0.4")
    samples = {}
    for line in r.text.splitlines():
        if not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            assert name not in samples
            samples[name] = float(value)
    return samples


def push(client, *games, host="apollo", headers=APOLLO, bulk=False):
    body = {"mirror_id": client.app.state.store.mirror_id(), "cursor": 0, "bulk": bulk,
            "sent_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "games": list(games)}
    return client.post(f"/v1/hosts/{host}/push", json=body, headers=headers)


def report(client, body, host="ally-x20", headers=ALLY):
    r = client.post(f"/v1/hosts/{host}/report", content=json.dumps(body), headers=headers)
    assert r.status_code == 200, r.text


def host_series(samples, name, host):
    return samples.get(f'playnite_mirror_{name}{{host="{host}"}}')


def test_metrics_after_push_and_pull(client, store, config):
    before = datetime.now(UTC).timestamp() - 1
    assert push(client, game(op("favorite", True), op("notes", "secret note"),
                             cat("Secret Category"))).status_code == 200
    stale = op("favorite", False, at=-10**7)  # base null on a written field, and earlier
    assert push(client, game(stale)).json()["results"][0]["ops"][0]["result"] == "older"
    store.add_blob_row(SHA_A, 1234, "image/png")
    assert client.get("/v1/changes", headers=ALLY).status_code == 200
    report(client, {"outbox": 3, "conflicts": 1, "held": 2, "braked": True,
                    "stalled_reason": "secret reason", "last_error": "secret error"})
    taken = snapshot.take_snapshot(config.db_path)

    samples = scrape(client)
    assert samples["playnite_mirror_records"] == 1
    assert samples["playnite_mirror_blob_bytes"] == 1234
    after = datetime.now(UTC).timestamp() + 1
    assert before <= host_series(samples, "host_last_push_timestamp_seconds", "apollo") <= after
    assert before <= host_series(samples, "host_last_pull_timestamp_seconds", "ally-x20") <= after
    assert host_series(samples, "host_last_pull_timestamp_seconds", "apollo") is None
    assert host_series(samples, "host_outbox", "ally-x20") == 3
    assert host_series(samples, "host_conflicts", "ally-x20") == 1
    assert host_series(samples, "host_held", "ally-x20") == 2
    assert host_series(samples, "host_braked", "ally-x20") == 1
    assert host_series(samples, "host_stalled", "ally-x20") == 1
    assert host_series(samples, "host_outbox", "apollo") is None
    assert samples['playnite_mirror_ops_total{host="apollo",result="accepted"}'] == 3
    assert samples['playnite_mirror_ops_total{host="apollo",result="older"}'] == 1
    # every writing host, seen or not, so that a first trip is an increase from 0
    assert host_series(samples, "brake_trips_total", "apollo") == 0
    assert host_series(samples, "brake_trips_total", "ally-x20") == 0
    assert host_series(samples, "brake_trips_total", "agent") is None
    assert samples["playnite_mirror_flapping_fields"] == 0
    assert samples["playnite_mirror_snapshot_timestamp_seconds"] == pytest.approx(
        snapshot.latest_snapshot_time(config.db_path).timestamp(), abs=0.001)
    assert taken.exists()

    text = client.get("/metrics").text
    for leak in ("secret", "Secret", KEY, "1145360"):
        assert leak not in text
    families = set(re.findall(r"^# TYPE (\S+) (?:gauge|counter)$", text, re.MULTILINE))
    assert families == {line.split("{")[0].split(" ")[0] for line in text.splitlines()
                        if not line.startswith("#")}


def test_report_fields_absent_or_unusable_are_omitted(client):
    report(client, {"version": "0.1.0"})
    report(client, {"outbox": "3", "conflicts": -1, "held": True, "braked": "yes",
                    "stalled_reason": 5}, host="apollo", headers=APOLLO)
    samples = scrape(client)
    for name in ("host_outbox", "host_conflicts", "host_held", "host_braked", "host_stalled"):
        for host in ("apollo", "ally-x20"):
            assert host_series(samples, name, host) is None
    # 0, not absent: an age alert then fires for a mirror whose snapshots never succeed
    assert samples["playnite_mirror_snapshot_timestamp_seconds"] == 0


def test_only_the_latest_report_counts(client):
    report(client, {"braked": True, "stalled_reason": "recovery", "held": 4})
    report(client, {"braked": False, "stalled_reason": None, "held": 0})
    samples = scrape(client)
    assert host_series(samples, "host_braked", "ally-x20") == 0
    assert host_series(samples, "host_stalled", "ally-x20") == 0
    assert host_series(samples, "host_held", "ally-x20") == 0


def test_unreadable_stored_report_does_not_break_the_scrape(client, store):
    store.save_report("ally-x20", "not json")
    store.save_report("apollo", "[1]")
    assert host_series(scrape(client), "brake_trips_total", "apollo") == 0
    # Not through the route: the request thread is not where to probe the parser's depth limit.
    assert metrics._report("[" * 100_000) == {}


def test_brake_trip_counted_and_brake_rows_are_not_ops(client):
    edits = [game(op("favorite", True), key=k(n)) for n in range(201)]
    assert push(client, *edits).status_code == 409
    samples = scrape(client)
    assert host_series(samples, "brake_trips_total", "apollo") == 1
    assert not [s for s in samples if s.startswith("playnite_mirror_ops_total")]


def test_ops_total_does_not_fall_when_history_is_pruned(client, store):
    """A counter that shrinks reads as a reset, and its whole value as new ops."""
    push(client, game(op("favorite", True)))
    store.prune_history(datetime.now(UTC) + timedelta(days=200))
    assert scrape(client)['playnite_mirror_ops_total{host="apollo",result="accepted"}'] == 1


def test_label_values_are_escaped(tmp_path):
    config = make_config(tmp_path, MIRROR_TOKENS='a"b\\c:state+read=t')
    store = Store(config.db_path)
    text = TestClient(create_app(config, store)).get("/metrics").text
    store.close()
    assert 'playnite_mirror_brake_trips_total{host="a\\"b\\\\c"} 0' in text


def alternate(client, field_op, times, key=KEY):
    """`times` accepted changes of one field, by the two hosts in turn."""
    rev = None
    for i in range(times):
        host, headers = (("apollo", APOLLO), ("ally-x20", ALLY))[i % 2]
        r = push(client, game(field_op(i, rev), key=key), host=host, headers=headers)
        result = r.json()["results"][0]["ops"][0]
        assert result["result"] == "accepted"
        rev = result["rev"]
    return rev


def favourite(i, rev):
    return op("favorite", i % 2 == 0, base=rev)


def test_flapping_counts_fields_and_category_names(client):
    alternate(client, favourite, 5)
    assert scrape(client)["playnite_mirror_flapping_fields"] == 0
    alternate(client, favourite, 6, key=k(2))
    # one name, whatever its spelling
    alternate(client, lambda i, rev: cat("Fun" if i % 2 else "fun", i % 2 == 0, base=rev), 6)
    assert scrape(client)["playnite_mirror_flapping_fields"] == 2


def test_flapping_needs_the_hosts_to_alternate(client):
    rev = None
    for i in range(8):  # apollo alone, then the Ally once
        r = push(client, game(op("favorite", i % 2 == 0, base=rev)))
        rev = r.json()["results"][0]["ops"][0]["rev"]
    push(client, game(op("favorite", True, base=rev)), host="ally-x20", headers=ALLY)
    assert scrape(client)["playnite_mirror_flapping_fields"] == 0


def test_flapping_ignores_changes_older_than_a_day(client, store):
    alternate(client, favourite, 6)
    old = (datetime.now(UTC) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    store._db.execute("UPDATE history SET received_at = ? WHERE id = 1", (old,))
    assert scrape(client)["playnite_mirror_flapping_fields"] == 0


def test_flapping_ignores_accepted_ops_that_changed_nothing(client, store):
    """An equal-value metadata op is accepted without a new rev."""
    alternate(client, favourite, 5)
    store._db.execute(
        "INSERT INTO history (key, field, host, received_at, result, rev, fill, bulk)"
        " SELECT key, field, 'ally-x20', received_at, result, rev, 0, 0 FROM history"
        " ORDER BY id DESC LIMIT 1")
    assert scrape(client)["playnite_mirror_flapping_fields"] == 0


def test_metrics_survive_restart(config):
    store = Store(config.db_path)
    client = TestClient(create_app(config, store))
    push(client, game(op("favorite", True)))
    report(client, {"outbox": 4, "braked": False})
    client.get("/v1/changes", headers=ALLY)
    before = scrape(client)
    store.close()
    reopened = Store(config.db_path)
    try:
        assert scrape(TestClient(create_app(config, reopened))) == before
    finally:
        reopened.close()
    assert before["playnite_mirror_records"] == 1


def test_metrics_no_auth(client):
    assert client.get("/metrics").status_code == 200
    assert client.get("/metrics", headers={"Authorization": "Bearer nonsense"}).status_code == 200


def test_server_keeps_connections_longer_than_the_gateway_pool(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(main_mod.uvicorn, "run", lambda app, **kw: seen.update(kw))
    monkeypatch.setattr(main_mod, "create_app", lambda config: None)
    monkeypatch.setattr(cli, "server_lock", lambda config: nullcontext())
    monkeypatch.setenv("MIRROR_TOKENS", TOKENS)
    main_mod.main([])
    assert seen["timeout_keep_alive"] == 310
