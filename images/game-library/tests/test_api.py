# tests/test_api.py
import json

import pytest
from gamelib.api import create_app
W = lambda n, untitled=(): [{"key": str(i), "title": "" if i in untitled else f"Game {i}", "kind": "game", "fields": {"appid": i}} for i in range(n)]
def put(client, sid, hdr, generation, entries, **kw):
    body = {"generation": generation, "attempt_at": kw.pop("attempt_at", generation),
            "completeness": kw.pop("completeness", {"proof": "ids", "expected": len(entries)}), "entries": entries, **kw}
    return client.put(f"/v1/sources/{sid}/snapshot", json=body, headers=hdr)

def test_health_needs_no_token(client):
    assert client.get("/healthz").json() == {"status": "ok"}

def test_scopes(client, READ, ADMIN, XBOX, FEEDS):
    assert client.get("/v1/titles").status_code == 401
    assert client.get("/v1/titles", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/v1/titles", headers=FEEDS).status_code == 403          # ingest token cannot read
    assert put(client, "steam-wishlist", READ, "2026-12-03T10:00:00Z", W(1)).status_code == 403
    assert put(client, "steam-wishlist", XBOX, "2026-12-03T10:00:00Z", W(1)).status_code == 403   # other source's token
    assert put(client, "steam-wishlist", ADMIN, "2026-12-03T10:00:00Z", W(1)).status_code == 403  # admin does not ingest
    assert client.get("/v1/sources", headers=ADMIN).status_code == 200
    assert client.put("/v1/entries/steam-wishlist/0/title", json={"title": "x"}, headers=READ).status_code == 403
    assert client.get("/v1/entries/steam-wishlist/0/title", headers=ADMIN).status_code == 405
    assert put(client, "no-such-source", FEEDS, "2026-12-03T10:00:00Z", W(1)).status_code == 404
    sources = client.get("/v1/sources", headers=READ).json()["sources"]
    assert next(source for source in sources if source["id"] == "steam-wishlist")["state"] == "never_imported"

def test_snapshot_roundtrip_and_error_codes(client, set_now, READ, FEEDS):
    set_now("2026-12-03T10:00:30Z")
    r = put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(7))
    assert r.status_code == 200 and r.json() == {"outcome": "applied", "complete": True, "added": 7, "updated": 0, "removed": 0}
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(7)).json()["outcome"] == "noop"
    older = put(client, "steam-wishlist", FEEDS, "2026-12-03T09:00:00Z", W(7))
    assert (older.status_code, older.json()["error"]) == (409, "older_generation")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:15:00", W(7)).status_code == 422
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:15:00Z", W(2) + W(1)).status_code == 422

def test_titles_require_gate(client, set_now, READ, FEEDS):
    set_now("2026-12-03T10:00:30Z")
    r = client.get("/v1/titles?require=steam-wishlist", headers=READ)
    assert r.status_code == 503 and r.json()["not_ready"] == [{"id": "steam-wishlist", "state": "never_imported", "reason": ""}]
    put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(2))
    ok = client.get("/v1/titles?require=steam-wishlist&list=wishlist", headers=READ)
    assert ok.status_code == 200
    body = ok.json()
    assert [x["title"] for x in body["rows"]] == ["Game 0", "Game 1"]
    assert body["rows"][0] == {"title": "Game 0", "source": "wishlist", "game_id": None, "platforms": [],
                                "snapshot_only": False}
    mine = [s for s in body["sources"] if s["id"] == "steam-wishlist"][0]
    assert (mine["state"], mine["latest_complete"], mine["entries"]) == ("ok", True, 2)
    assert client.get("/v1/titles", headers=READ).status_code == 200            # nothing required: never 503
    assert client.get("/v1/titles?require=nope", headers=READ).status_code == 400
    assert client.get("/v1/titles?list=everything", headers=READ).status_code == 400

def test_attempts_and_overrides(client, set_now, READ, ADMIN, FEEDS):
    set_now("2026-12-03T10:00:30Z")
    put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(2, untitled={1}))
    assert client.get("/v1/titles?require=steam-wishlist", headers=READ).json()["not_ready"][0]["state"] == "titles_pending"
    assert client.put("/v1/entries/steam-wishlist/1/title", json={"title": "Named"}, headers=ADMIN).json() == {"ok": True}
    assert client.get("/v1/titles?require=steam-wishlist", headers=READ).status_code == 200
    assert client.put("/v1/entries/steam-wishlist/99/ignore", json={"ignored": True}, headers=ADMIN).status_code == 404
    set_now("2026-12-03T10:15:05Z")  # a failure report may not be dated ahead of the clock
    f = client.post("/v1/sources/steam-wishlist/attempts", headers=FEEDS,
                    json={"attempt_at": "2026-12-03T10:15:00Z", "outcome": "failed", "stage": "fetch", "reason": "HTTP 503"})
    assert f.json() == {"applied": True}
    assert client.get("/v1/titles?require=steam-wishlist", headers=READ).json()["not_ready"][0] == \
        {"id": "steam-wishlist", "state": "failed", "reason": "fetch: HTTP 503"}
    bad = client.post("/v1/sources/steam-wishlist/attempts", headers=FEEDS,
                      json={"attempt_at": "2026-12-03T10:15:00Z", "outcome": "success", "stage": "x", "reason": "y"})
    assert bad.status_code == 422

def test_oversized_body_is_refused(client, FEEDS):
    big = W(1); big[0]["title"] = "x" * 200_000
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", big).status_code == 413


def test_wrong_json_types_are_422_not_500(client, FEEDS, ADMIN):
    bad = W(1); bad[0]["title"] = 5
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", bad).status_code == 422
    badk = W(1); badk[0]["kind"] = ["game"]
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", badk).status_code == 422
    assert client.put("/v1/sources/steam-wishlist/snapshot", json=[1, 2], headers=FEEDS).status_code == 422
    assert client.put("/v1/sources/steam-wishlist/snapshot", content=b"{nope", headers=FEEDS).status_code == 422
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", ["x"]).status_code == 422
    assert client.post("/v1/sources/steam-wishlist/attempts", json=[], headers=FEEDS).status_code == 422
    assert client.put("/v1/entries/steam-wishlist/0/title", json={"title": 5}, headers=ADMIN).status_code == 422


def test_wrong_scope_beats_bad_body(client, READ):
    assert client.put("/v1/sources/steam-wishlist/snapshot", content=b"{nope", headers=READ).status_code == 403


def test_source_not_enabled_is_404(tmp_path, FEEDS):
    from fastapi.testclient import TestClient
    from gamelib.api import create_app
    from gamelib.config import Settings
    s = Settings(str(tmp_path / "x.sqlite"), frozenset({"r"}), frozenset(), {"xbox-ta": frozenset({"t"})},
                 ("steam-wishlist",), 100_000, 8080)
    with TestClient(create_app(s)) as c:
        r = c.put("/v1/sources/xbox-ta/snapshot", json={}, headers={"Authorization": "Bearer t"})
        assert r.status_code == 404
        ids = [x["id"] for x in c.get("/v1/sources", headers={"Authorization": "Bearer r"}).json()["sources"]]
        assert ids == ["steam-wishlist"]


def test_future_timestamps_are_422(client, set_now, FEEDS):
    set_now("2026-12-03T10:00:00Z")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-04T02:00:00Z", W(1)).status_code == 422
    f = client.post("/v1/sources/steam-wishlist/attempts", headers=FEEDS,
                    json={"attempt_at": "2026-12-04T02:00:00Z", "outcome": "failed", "stage": "fetch", "reason": "x"})
    assert (f.status_code, f.json()["error"]) == (422, "invalid")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(1)).status_code == 200


# --- F2: the require gate and the title filters do not fail open -------------
def _ta(key, title, ownership, media):
    return {"key": key, "title": title, "kind": "game",
            "fields": {"platform": "xbox-one", "ownership": ownership, "media": media, "released": None}}


def test_titles_query_variations_fail_closed(client, set_now, READ, FEEDS, XBOX):
    set_now("2026-12-03T10:00:30Z")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(1)).status_code == 200
    assert put(client, "xbox-ta", XBOX, "2026-12-03T10:00:00Z",
               [_ta("1", "Halo", "Owned", "Disc"), _ta("2", "Hades", "Xbox Game Pass Ultimate", "Digital")],
               completeness={"proof": "count", "expected": 2}).status_code == 200
    get = lambda q: client.get(f"/v1/titles?{q}", headers=READ)
    # xbox-wishlist was never imported: every way of requiring it gates
    for q in ("require=xbox-wishlist&require=steam-wishlist", "require=steam-wishlist&require=xbox-wishlist",
              "require=steam-wishlist,xbox-wishlist", "require=xbox-wishlist&require=steam-wishlist,"):
        r = get(q)
        assert r.status_code == 503, q
        assert [x["id"] for x in r.json()["not_ready"]] == ["xbox-wishlist"], q
    # misspelt or unknown keys are refused rather than ignored
    for q in ("requires=xbox-wishlist", "require[]=xbox-wishlist", "statuses=owned", "foo=bar"):
        assert get(q).status_code == 400, q
    # unknown values are refused; values are case-sensitive
    for q in ("status=ownd", "status=Owned", "status=owned,ownd", "exclude_format=dics", "exclude_format=Disc",
              "list=library&list=everything", "require=Steam-wishlist", "status=", "list=,"):
        assert get(q).status_code == 400, q
    # repeated and comma-separated values both count
    rows = lambda q: sorted((x["title"], x["source"]) for x in get(q).json()["rows"])
    both = [("Game 0", "wishlist"), ("Hades", "subscription"), ("Halo", "owned")]
    assert rows("status=owned&status=subscription") == both
    assert rows("status=owned,subscription") == both
    assert rows("status=owned&status=subscription&exclude_format=disc&exclude_format=digital") == [("Game 0", "wishlist")]
    assert rows("status=owned,subscription&exclude_format=disc,digital") == [("Game 0", "wishlist")]
    assert rows("list=library&list=wishlist") == [("Game 0", "wishlist"), ("Halo", "owned")]
    assert rows("list=wishlist") == [("Game 0", "wishlist")]
    assert get("require=steam-wishlist&require=xbox-ta").status_code == 200


# --- F4: deeply nested bodies are refused before anything recurses into them --
def _nested_snapshot(depth: int) -> bytes:
    """A valid steam-wishlist snapshot whose JSON nests `depth` containers deep."""
    inner = "[" * (depth - 4) + "]" * (depth - 4)  # body {} > entries [] > entry {} > fields {} > lists
    return ('{"generation": "2026-12-03T10:00:00Z", "attempt_at": "2026-12-03T10:00:00Z", '
            '"completeness": {"proof": "ids", "expected": 1}, '
            '"entries": [{"key": "1", "title": "Deep", "kind": "game", "fields": {"x": ' + inner + '}}]}').encode()


def test_json_nesting_limit(client, set_now, FEEDS):
    from gamelib.api import MAX_JSON_DEPTH
    assert MAX_JSON_DEPTH == 32
    set_now("2026-12-03T10:00:30Z")
    send = lambda body: client.put("/v1/sources/steam-wishlist/snapshot", content=body, headers=FEEDS)
    r = send(_nested_snapshot(33))
    assert (r.status_code, r.json()["error"]) == (422, "invalid")
    r = send(_nested_snapshot(32))
    assert r.status_code == 200 and r.json()["added"] == 1


def test_json_nested_2000_deep_is_422_and_the_process_survives(client, FEEDS):
    for body in (_nested_snapshot(2000), b"[" * 2000 + b"]" * 2000, b'{"a":' * 2000 + b"1" + b"}" * 2000):
        r = client.put("/v1/sources/steam-wishlist/snapshot", content=body, headers=FEEDS)
        assert (r.status_code, r.json()["error"]) == (422, "invalid")
    # brackets inside strings are text, not nesting
    ok = client.put("/v1/sources/steam-wishlist/snapshot", headers=FEEDS, content=(
        '{"generation": "2026-12-03T10:00:00Z", "attempt_at": "2026-12-03T10:00:00Z", '
        '"completeness": {"proof": "ids", "expected": 1}, '
        '"entries": [{"key": "1", "title": "' + "[{\\\"" * 500 + '", "kind": "game", "fields": {}}]}').encode())
    assert ok.status_code == 200


# --- F5 over HTTP ----------------------------------------------------------------
def test_wrong_typed_fields_are_422_and_apply_nothing(client, set_now, READ, XBOX):
    set_now("2026-12-03T10:00:30Z")
    ta = lambda **f: [{"key": "1", "title": "Halo", "kind": "game",
                       "fields": {"platform": "xbox-one", "ownership": "Owned", "media": "Disc", **f}}]
    ms = lambda **f: [{"key": "P1", "title": "Hitman", "kind": "game",
                       "fields": {"evidence": "paid", "platforms": ["Xbox"], "gens": ["ConsoleGen8"], **f}}]
    pag = {"proof": "pagination", "chains": [{"name": "licences", "exhausted": True},
                                             {"name": "orders", "exhausted": True}], "inputs": 1, "accounted": 1}
    cases = [("xbox-ta", ta(platform=["xbox-one"])), ("xbox-ta", ta(ownership=1)), ("xbox-ta", ta(ownership=["Owned"])),
             ("xbox-ta", ta(media=1)), ("xbox-microsoft", ms(platforms=1)), ("xbox-microsoft", ms(platforms="PC")),
             ("xbox-microsoft", ms(gens="ConsoleGen8")), ("xbox-microsoft", ms(evidence={})),
             ("xbox-microsoft", ms(acquired={}))]
    for sid, entries in cases:
        r = put(client, sid, XBOX, "2026-12-03T10:00:00Z", entries,
                completeness=pag if sid == "xbox-microsoft" else {"proof": "count", "expected": 1})
        assert (r.status_code, r.json()["error"]) == (422, "invalid"), (sid, entries)
    r = put(client, "xbox-ta", XBOX, "9999-12-31T23:59:59-23:59", ta())
    assert (r.status_code, r.json()["error"]) == (422, "invalid")
    body = ('{"generation": "2026-12-03T10:00:00Z", "attempt_at": "2026-12-03T10:00:00Z", '
            '"completeness": {"proof": "count", "expected": 1}, '
            '"entries": [{"key": "1", "title": "Bad \\ud800", "kind": "game", "fields": {}}]}')
    r = client.put("/v1/sources/xbox-ta/snapshot", content=body.encode(), headers=XBOX)
    assert (r.status_code, r.json()["error"]) == (422, "invalid")
    states = {s["id"]: s["state"] for s in client.get("/v1/sources", headers=READ).json()["sources"]}
    assert states["xbox-ta"] == states["xbox-microsoft"] == "never_imported"


# --- F7: a disabled source's rows are not served -------------------------------
def _settings(path, sources):
    from gamelib.config import Settings
    return Settings(path, frozenset({"r"}), frozenset(), {"steam-wishlist": frozenset({"f"})}, sources, 100_000, 8080)


def test_rows_of_a_disabled_source_are_not_served(tmp_path, clock_state):
    from fastapi.testclient import TestClient
    path, R = str(tmp_path / "one.sqlite"), {"Authorization": "Bearer r"}
    with TestClient(create_app(_settings(path, ("steam-wishlist", "xbox-wishlist")), clock=lambda: clock_state["now"])) as c:
        assert put(c, "steam-wishlist", {"Authorization": "Bearer f"}, "2026-12-03T09:59:00Z", W(2)).status_code == 200
        assert [x["title"] for x in c.get("/v1/titles", headers=R).json()["rows"]] == ["Game 0", "Game 1"]
    with TestClient(create_app(_settings(path, ("xbox-wishlist",)), clock=lambda: clock_state["now"])) as c:
        assert c.get("/v1/titles", headers=R).json()["rows"] == []
        assert c.get("/v1/titles?list=wishlist", headers=R).json()["rows"] == []


# --- F14: a restart leaves source state alone -------------------------------------
def test_a_restart_leaves_source_state_alone(tmp_path, clock_state, set_now):
    from fastapi.testclient import TestClient
    from gamelib.config import Settings
    from gamelib.db import connect
    path = str(tmp_path / "restart.sqlite")
    s = Settings(path, frozenset({"r"}), frozenset({"a"}), {"steam-wishlist": frozenset({"f"})},
                 ("steam-wishlist", "xbox-ta"), 100_000, 8080)
    R, A, F = ({"Authorization": f"Bearer {t}"} for t in "raf")

    def snapshot(c):
        raw = connect(path)
        try:
            src = dict(raw.execute("SELECT * FROM source WHERE id='steam-wishlist'").fetchone())
            overrides = [tuple(r) for r in raw.execute("SELECT * FROM entry_override ORDER BY source_key")]
        finally:
            raw.close()
        return (src, overrides, c.get("/v1/sources", headers=R).json(),
                c.get("/v1/titles?list=wishlist", headers=R).json())

    set_now("2026-12-03T10:00:30Z")
    with TestClient(create_app(s, clock=lambda: clock_state["now"])) as c:
        assert put(c, "steam-wishlist", F, "2026-12-03T10:00:00Z", W(4)).status_code == 200
        assert c.put("/v1/entries/steam-wishlist/1/title", json={"title": "Named"}, headers=A).status_code == 200
        assert c.put("/v1/entries/steam-wishlist/2/ignore", json={"ignored": True}, headers=A).status_code == 200
        set_now("2026-12-03T10:10:30Z")
        assert put(c, "steam-wishlist", F, "2026-12-03T10:10:00Z", []).status_code == 409   # held_empty
        assert c.post("/v1/sources/steam-wishlist/attempts", headers=F, json={
            "attempt_at": "2026-12-03T10:10:20Z", "outcome": "failed", "stage": "fetch", "reason": "x"}).json() == {"applied": True}
        before = snapshot(c)
    with TestClient(create_app(s, clock=lambda: clock_state["now"])) as c:
        after = snapshot(c)
    assert after == before
    src, overrides, _, titles = before
    assert (src["accepted_generation"], src["latest_attempt_at"], src["latest_attempt_outcome"], src["held_generation"]) == \
        ("2026-12-03T10:00:00.000000Z", "2026-12-03T10:10:20.000000Z", "failed", "2026-12-03T10:10:00.000000Z")
    assert len(overrides) == 2
    assert [x["title"] for x in titles["rows"]] == ["Game 0", "Game 3", "Named"]


# --- F4 regression: the depth scan is linear, even on an unterminated string ------
_ESCAPED_QUOTES = lambda n: '"' + '\\"' * n  # an unterminated string full of escaped quotes


def test_json_depth_is_linear_and_correct():
    import time
    from gamelib.api import MAX_JSON_DEPTH, _json_depth
    start = time.perf_counter()
    _json_depth(_ESCAPED_QUOTES(200_000))
    assert time.perf_counter() - start < 1.0
    assert _json_depth('{"a":"\\\\"}') == 1
    assert _json_depth('["\\\\\\"[[["]') == 1
    assert _json_depth('{"k":"x\\"]}"}') == 1
    assert _json_depth("[" * 32 + "]" * 32) == 32
    assert _json_depth("[" * 33 + "]" * 33) > MAX_JSON_DEPTH


def test_unterminated_escaped_quote_body_is_a_quick_422(client, FEEDS):
    import time
    body = ('{"entries": ' + _ESCAPED_QUOTES(45_000)).encode()  # ~90 KB, under the fixture's 100 kB limit
    start = time.perf_counter()
    r = client.put("/v1/sources/steam-wishlist/snapshot", content=body, headers=FEEDS)
    assert time.perf_counter() - start < 1.0
    assert (r.status_code, r.json()["error"]) == (422, "invalid")


def test_browser_home_uses_fixed_same_origin_redirect(client):
    response = client.get("/?q=private", follow_redirects=False, headers={"Host": "alternate.example"})
    assert response.status_code == 307
    assert response.headers["location"] == "/ui/"
    assert client.get("/v1/games").status_code == 401


@pytest.mark.parametrize("path", ["/metrics/", "/healthz/", "/v1/sources/", "/v1/games/", "/v1/titles/"])
def test_a_trailing_slash_is_not_redirected(client, READ, path):
    """No slash redirects: they named a plain-http URL behind the TLS proxy (`/metrics/` answered 307)."""
    response = client.get(path, follow_redirects=False, headers=READ)
    assert response.status_code == 404 and "location" not in response.headers


def test_routes_without_a_trailing_slash_still_answer(client, READ):
    for path in ("/metrics", "/healthz", "/v1/sources", "/v1/titles", "/v1/games"):
        assert client.get(path, follow_redirects=False, headers=READ).status_code == 200, path
    assert client.get("/", follow_redirects=False).headers["location"] == "/ui/"


# --- More closing than opening brackets: not JSON, so the scan stops there ----------
def test_unbalanced_close_body_keeps_its_422(client, FEEDS):
    for body in (b"]" + b"[" * 40 + b"]" * 40, b"{}]", b'{"a": 1}}' + b"{" * 40):
        r = client.put("/v1/sources/steam-wishlist/snapshot", content=body, headers=FEEDS)
        assert (r.status_code, r.json()["error"]) == (422, "invalid")


def test_json_depth_stops_once_depth_goes_negative():
    from gamelib.api import _json_depth
    assert _json_depth("]" + "[" * 40) == 0
    assert _json_depth("{}]" + "[" * 40) == 1
    assert _json_depth('["]"]') == 1  # a bracket inside a string does not count


# --- A lone surrogate in a stored text field is a 422, not a 500 ----------------------
@pytest.mark.parametrize("field", ["stage", "reason"])
def test_lone_surrogate_in_failure_report_is_422(client, set_now, FEEDS, field):
    set_now("2026-12-03T10:00:30Z")
    put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(1))
    set_now("2026-12-03T10:15:05Z")
    body = {"attempt_at": "2026-12-03T10:15:00Z", "outcome": "failed", "stage": "fetch", "reason": "HTTP 503"}
    raw = json.dumps(body).replace('"HTTP 503"' if field == "reason" else '"fetch"', '"x\\ud800"').encode()
    r = client.post("/v1/sources/steam-wishlist/attempts", content=raw, headers=FEEDS)
    assert (r.status_code, r.json()["error"]) == (422, "invalid")


def test_lone_surrogate_in_title_override_is_422(client, set_now, FEEDS, ADMIN):
    set_now("2026-12-03T10:00:30Z")
    put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(1))
    r = client.put("/v1/entries/steam-wishlist/0/title", content=b'{"title": "Named \\udc00"}', headers=ADMIN)
    assert (r.status_code, r.json()["error"]) == (422, "invalid")


# --- Every 409 refusal code over HTTP, and the held marker it leaves ------------------------
def _409(r, code):
    assert (r.status_code, r.json()["error"]) == (409, code)
    assert r.json()["message"]


def test_generation_conflict_over_http(client, set_now, FEEDS):
    set_now("2026-12-03T10:00:30Z")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(3)).status_code == 200
    _409(put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(4)), "generation_conflict")


def test_stale_success_over_http(client, set_now, FEEDS):
    set_now("2026-12-03T10:20:00Z")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(3)).status_code == 200
    _409(put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(3), attempt_at="2026-12-03T10:15:00Z"),
         "stale_success")


def test_held_empty_over_http_marks_the_source_held(client, set_now, READ, FEEDS):
    set_now("2026-12-03T10:00:30Z")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(7)).status_code == 200
    set_now("2026-12-03T10:15:30Z")
    _409(put(client, "steam-wishlist", FEEDS, "2026-12-03T10:15:00Z", []), "held_empty")
    mine = next(s for s in client.get("/v1/sources", headers=READ).json()["sources"] if s["id"] == "steam-wishlist")
    assert (mine["state"], mine["reason"], mine["entries"]) == ("held", "held_empty", 7)


def test_held_shrink_over_http_marks_the_source_held_until_forced(client, set_now, READ, FEEDS):
    set_now("2026-12-03T10:00:30Z")
    assert put(client, "steam-wishlist", FEEDS, "2026-12-03T10:00:00Z", W(40)).status_code == 200
    set_now("2026-12-03T10:15:30Z")
    _409(put(client, "steam-wishlist", FEEDS, "2026-12-03T10:15:00Z", W(20)), "held_shrink")
    mine = lambda: next(s for s in client.get("/v1/sources", headers=READ).json()["sources"] if s["id"] == "steam-wishlist")
    assert (mine()["state"], mine()["reason"], mine()["entries"]) == ("held", "held_shrink", 40)
    r = put(client, "steam-wishlist", FEEDS, "2026-12-03T10:15:00Z", W(20), force=True)
    assert (r.status_code, r.json()["removed"]) == (200, 20)
    assert (mine()["state"], mine()["entries"]) == ("ok", 20)


# --- A body over the limit with no Content-Length is refused while it streams ---------------
def test_oversized_chunked_body_is_refused_with_413(client, FEEDS):
    def body():
        for _ in range(30):  # 30 x 10 000 bytes against the fixture's 100 000 byte limit
            yield b" " * 10_000

    r = client.put("/v1/sources/steam-wishlist/snapshot", content=body(), headers=FEEDS)
    assert (r.status_code, r.json()) == (413, {"error": "too_large"})
    assert r.request.headers.get("content-length") is None
    assert r.request.headers["transfer-encoding"] == "chunked"


def test_a_chunked_body_under_the_limit_is_accepted(client, set_now, FEEDS):
    set_now("2026-12-03T10:00:30Z")
    raw = json.dumps({"generation": "2026-12-03T10:00:00Z", "attempt_at": "2026-12-03T10:00:00Z",
                      "completeness": {"proof": "ids", "expected": 1}, "entries": W(1)}).encode()
    r = client.put("/v1/sources/steam-wishlist/snapshot", content=iter([raw[:20], raw[20:]]), headers=FEEDS)
    assert (r.status_code, r.json()["added"]) == (200, 1)
    assert r.request.headers.get("content-length") is None


# --- The 503 body ---------------------------------------------------------------------
def test_the_503_body_has_exactly_error_generated_at_and_not_ready(client, set_now, READ):
    set_now("2026-12-03T10:00:30Z")
    r = client.get("/v1/titles?require=steam-wishlist&require=xbox-wishlist", headers=READ)
    assert r.status_code == 503
    assert r.json() == {"error": "sources_not_ready", "generated_at": "2026-12-03T10:00:30.000000Z",
                        "not_ready": [{"id": "steam-wishlist", "state": "never_imported", "reason": ""},
                                      {"id": "xbox-wishlist", "state": "never_imported", "reason": ""}]}
