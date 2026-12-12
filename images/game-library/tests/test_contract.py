"""The service contract cases, over HTTP only: what a consumer and a producer would observe."""
from test_api import W, put

SW = "steam-wishlist"


def ts(hhmm: str) -> str:
    return f"2026-12-03T{hhmm}:00Z"


def gate(client, READ, source=SW):
    return client.get(f"/v1/titles?require={source}", headers=READ)


def titles(client, READ, query=""):
    r = client.get(f"/v1/titles{query}", headers=READ)
    assert r.status_code == 200
    return [x["title"] for x in r.json()["rows"]]


def not_ready(resp):
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "sources_not_ready"
    return body["not_ready"]


def fail(client, FEEDS, attempt_at, reason="HTTP 503", source=SW):
    return client.post(f"/v1/sources/{source}/attempts", headers=FEEDS,
                       json={"attempt_at": attempt_at, "outcome": "failed", "stage": "fetch", "reason": reason})


def send(client, set_now, hdr, clock, generation, entries, source=SW, **kw):
    set_now(ts(clock))
    return put(client, source, hdr, ts(generation), entries, **kw)


def test_case_2_partial_inventory(client, set_now, READ, FEEDS):
    assert send(client, set_now, FEEDS, "10:00", "10:00", W(10)).status_code == 200
    r = send(client, set_now, FEEDS, "10:15", "10:15", W(9), completeness={"proof": "ids", "expected": 10})
    assert r.status_code == 200 and r.json()["complete"] is False
    set_now(ts("10:16"))
    nr = not_ready(gate(client, READ))
    assert [(x["id"], x["state"]) for x in nr] == [(SW, "partial")]
    assert len(titles(client, READ)) == 10


def test_case_3_complete_inventory_title_known(client, set_now, READ, FEEDS):
    send(client, set_now, FEEDS, "10:00", "10:00", W(10))
    assert send(client, set_now, FEEDS, "10:15", "10:15", W(10, untitled={9})).status_code == 200
    set_now(ts("10:16"))
    r = gate(client, READ)
    assert r.status_code == 200
    assert "Game 9" in [x["title"] for x in r.json()["rows"]]


def test_case_4_complete_inventory_title_unknown(client, set_now, READ, FEEDS):
    assert send(client, set_now, FEEDS, "10:00", "10:00", W(10, untitled={9})).status_code == 200
    set_now(ts("10:01"))
    nr = not_ready(gate(client, READ))
    assert [(x["id"], x["state"]) for x in nr] == [(SW, "titles_pending")]
    assert send(client, set_now, FEEDS, "10:15", "10:15", W(10)).status_code == 200
    set_now(ts("10:16"))
    r = gate(client, READ)
    assert r.status_code == 200 and "Game 9" in [x["title"] for x in r.json()["rows"]]


def test_case_5_failed_attempt(client, set_now, READ, FEEDS):
    send(client, set_now, FEEDS, "10:00", "10:00", W(10))
    set_now(ts("10:16"))
    assert fail(client, FEEDS, ts("10:15")).json() == {"applied": True}
    nr = not_ready(gate(client, READ))
    assert [(x["id"], x["state"]) for x in nr] == [(SW, "failed")]
    assert len(titles(client, READ)) == 10
    assert fail(client, FEEDS, ts("09:00")).json() == {"applied": False}
    assert [x["state"] for x in not_ready(gate(client, READ))] == ["failed"]
    assert send(client, set_now, FEEDS, "10:31", "10:30", W(10)).status_code == 200
    set_now(ts("10:31"))
    assert gate(client, READ).status_code == 200


def test_case_6_restored_feed(client, set_now, READ, FEEDS):
    assert send(client, set_now, FEEDS, "10:15", "10:15", W(12)).status_code == 200
    r = send(client, set_now, FEEDS, "10:16", "10:00", W(11))
    assert (r.status_code, r.json()["error"]) == (409, "older_generation")
    set_now(ts("10:17"))
    ok = gate(client, READ)
    assert ok.status_code == 200 and len(ok.json()["rows"]) == 12


def test_case_8_delayed_success_after_newer_failure(client, set_now, READ, FEEDS):
    send(client, set_now, FEEDS, "10:00", "10:00", W(10))
    set_now(ts("10:30"))
    assert fail(client, FEEDS, ts("10:30")).json() == {"applied": True}
    assert send(client, set_now, FEEDS, "10:31", "10:15", W(11)).status_code == 200
    set_now(ts("10:32"))
    assert [x["state"] for x in not_ready(gate(client, READ))] == ["failed"]
    assert "Game 10" in titles(client, READ)
    assert send(client, set_now, FEEDS, "10:46", "10:45", W(11)).status_code == 200
    set_now(ts("10:46"))
    assert gate(client, READ).status_code == 200


def test_case_9_producer_failure_behind_a_fresh_file(client, set_now, READ, FEEDS):
    send(client, set_now, FEEDS, "10:00", "10:00", W(10))
    set_now(ts("10:16"))
    assert fail(client, FEEDS, ts("10:15"), reason="login expired").json() == {"applied": True}
    nr = not_ready(gate(client, READ))
    assert [(x["state"], x["reason"]) for x in nr] == [("failed", "fetch: login expired")]
    assert len(titles(client, READ)) == 10
    assert send(client, set_now, FEEDS, "10:31", "10:30", W(10)).status_code == 200
    set_now(ts("10:31"))
    assert gate(client, READ).status_code == 200


def test_case_10_old_body_new_success_marker(client, set_now, READ, FEEDS):
    send(client, set_now, FEEDS, "10:00", "10:00", W(10))
    set_now(ts("10:10"))
    assert fail(client, FEEDS, ts("10:10")).json() == {"applied": True}
    r = send(client, set_now, FEEDS, "10:16", "10:00", W(10), attempt_at=ts("10:15"))
    assert (r.status_code, r.json()["error"]) == (409, "stale_success")
    set_now(ts("10:17"))
    assert [x["state"] for x in not_ready(gate(client, READ))] == ["failed"]
    assert send(client, set_now, FEEDS, "10:17", "10:15", W(10)).status_code == 200
    set_now(ts("10:18"))
    assert gate(client, READ).status_code == 200


def test_case_11_title_or_ignore_survives_reimport(client, set_now, READ, ADMIN, FEEDS):
    send(client, set_now, FEEDS, "10:00", "10:00", W(3, untitled={1}))
    set_now(ts("10:01"))
    assert [x["state"] for x in not_ready(gate(client, READ))] == ["titles_pending"]
    put_title = lambda t: client.put(f"/v1/entries/{SW}/1/title", json={"title": t}, headers=ADMIN)
    assert put_title("Named").json() == {"ok": True}
    r = gate(client, READ)
    assert r.status_code == 200 and "Named" in [x["title"] for x in r.json()["rows"]]

    send(client, set_now, FEEDS, "10:16", "10:15", W(3, untitled={1}))
    set_now(ts("10:17"))
    r = gate(client, READ)
    assert r.status_code == 200 and "Named" in [x["title"] for x in r.json()["rows"]]

    assert put_title("").json() == {"ok": True}
    assert client.put(f"/v1/entries/{SW}/1/ignore", json={"ignored": True}, headers=ADMIN).json() == {"ok": True}
    r = gate(client, READ)
    assert r.status_code == 200
    assert [x["title"] for x in r.json()["rows"]] == ["Game 0", "Game 2"]

    send(client, set_now, FEEDS, "10:31", "10:30", W(3, untitled={1}))
    set_now(ts("10:32"))
    r = gate(client, READ)
    assert r.status_code == 200
    assert [x["title"] for x in r.json()["rows"]] == ["Game 0", "Game 2"]


def test_case_12_emptied_wishlist(client, set_now, READ, FEEDS):
    send(client, set_now, FEEDS, "10:00", "10:00", W(7))
    r = send(client, set_now, FEEDS, "10:16", "10:15", [])
    assert (r.status_code, r.json()["error"]) == (409, "held_empty")
    set_now(ts("10:17"))
    assert [x["state"] for x in not_ready(gate(client, READ))] == ["held"]
    assert len(titles(client, READ)) == 7
    r = send(client, set_now, FEEDS, "10:32", "10:30", [], force=True)
    assert r.status_code == 200 and r.json()["removed"] == 7
    set_now(ts("10:33"))
    ok = gate(client, READ)
    assert ok.status_code == 200 and ok.json()["rows"] == []


def ta(key, title, ownership="Owned", media="Disc"):
    return {"key": key, "title": title, "kind": "game",
            "fields": {"platform": "Xbox Series X|S", "ownership": ownership, "media": media, "released": "2021-11-15"}}


def put_ta(client, XBOX, generation, entries):
    return put(client, "xbox-ta", XBOX, ts(generation), entries,
               completeness={"proof": "count", "expected": len(entries)})


def test_case_13_disc_then_disc_and_digital(client, set_now, READ, XBOX):
    set_now(ts("10:00"))
    assert put_ta(client, XBOX, "10:00", [ta("1", "Halo Infinite", media="Disc")]).status_code == 200
    assert titles(client, READ) == ["Halo Infinite"]
    assert titles(client, READ, "?exclude_format=disc") == []

    set_now(ts("11:00"))
    assert put_ta(client, XBOX, "11:00", [ta("1", "Halo Infinite", media="Disc & Digital")]).status_code == 200
    assert titles(client, READ) == ["Halo Infinite"]
    assert titles(client, READ, "?exclude_format=disc") == ["Halo Infinite"]


def test_subscription_rows_are_labelled(client, set_now, READ, XBOX):
    set_now(ts("10:00"))
    assert put_ta(client, XBOX, "10:00", [ta("2", "Hades", ownership="Xbox Game Pass Ultimate",
                                             media="Digital")]).status_code == 200
    assert titles(client, READ) == []
    rows = client.get("/v1/titles?status=owned,subscription", headers=READ).json()["rows"]
    assert [(r["title"], r["source"]) for r in rows] == [("Hades", "subscription")]


def test_ta_display_names_map_over_http(client, set_now, READ, XBOX):
    set_now(ts("10:00"))
    gold = ta("3", "Fable II", ownership="Games with Gold", media="Digital")
    gold["fields"]["platform"] = "Xbox 360"
    assert put_ta(client, XBOX, "10:00", [ta("1", "Halo Infinite"), gold]).status_code == 200
    rows = client.get("/v1/titles?list=library", headers=READ).json()["rows"]
    assert [(r["title"], r["source"], r["platforms"]) for r in rows] == [
        ("Fable II", "owned", ["xbox-360"]), ("Halo Infinite", "owned", ["xbox-series"])]


def test_trueachievements_seed_stays_ready(client, set_now, READ, XBOX):
    set_now("2026-12-06T10:00:00Z")
    response = put(
        client, "xbox-ta", XBOX, ts("10:00"),
        [{"key": "123", "title": "Example Disc Game", "kind": "game",
          "fields": {"ownership": "Owned", "media": "Disc", "platform": "Xbox 360"}}],
        completeness={"proof": "count", "expected": 1},
    )
    assert response.status_code == 200
    assert gate(client, READ, "xbox-ta").status_code == 200
