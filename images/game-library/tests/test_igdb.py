import json
import logging
from datetime import timedelta

import pytest

import threading
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

from gamelib.db import connect, migrate
from gamelib.igdb import Igdb, IgdbError, SEARCH_TYPES, GAME_FIELDS, urllib_transport

SECRET = "s3cret-value-xyz"
TOKEN = "tok-abc-123"


class Clock:
    def __init__(self, now):
        self.now = now
        self.sleeps = []
        self.mono = 1000.0

    def __call__(self):
        return self.now

    def monotonic(self):
        return self.mono

    def sleep(self, s):
        self.sleeps.append(s)
        self.advance(seconds=s)

    def advance(self, **kw):
        d = timedelta(**kw)
        self.now += d
        self.mono += d.total_seconds()


class Transport:
    def __init__(self):
        self.calls = []
        self.api = []      # queued (status, body) answers for api calls; default 200 []
        self.token = []    # queued answers for token calls

    def __call__(self, method, url, body, headers):
        self.calls.append((method, url, body, headers))
        queue = self.token if "twitch" in url else self.api
        if queue:
            r = queue.pop(0)
            if isinstance(r, Exception):
                raise r
            return (*r, {})[:3] if len(r) == 2 else r
        if "twitch" in url:
            return 200, json.dumps({"access_token": TOKEN, "expires_in": 3600}).encode(), {}
        return 200, b"[]", {}

    def api_calls(self):
        return [c for c in self.calls if "igdb.com" in c[1]]

    def token_calls(self):
        return [c for c in self.calls if "twitch" in c[1]]


@pytest.fixture
def rig(tmp_path, T):
    path = str(tmp_path / "igdb.sqlite")

    def factory():
        return connect(path)

    c0 = factory()
    migrate(c0)
    c0.close()

    clock = Clock(T("2026-12-04T00:00:00Z"))
    tr = Transport()
    client = Igdb(factory, "cid", SECRET, tr, clock, clock.sleep, monotonic=clock.monotonic)
    return client, tr, clock


def test_token_requested_once_for_two_queries(rig):
    c, tr, _ = rig
    c.query("games", "fields name; limit 1;")
    c.query("games", "fields name; limit 2;")
    assert len(tr.token_calls()) == 1
    m, url, body, _h = tr.token_calls()[0]
    assert (m, url) == ("POST", "https://id.twitch.tv/oauth2/token")
    assert body == f"client_id=cid&client_secret={SECRET}&grant_type=client_credentials".encode()
    m, url, body, h = tr.api_calls()[0]
    assert url == "https://api.igdb.com/v4/games" and body == b"fields name; limit 1;"
    assert h["Client-ID"] == "cid" and h["Authorization"] == f"Bearer {TOKEN}"


def test_token_refreshed_60s_before_expiry(rig):
    c, tr, clock = rig
    c.query("games", "a;")
    clock.advance(seconds=3539)
    c.query("games", "b;")
    assert len(tr.token_calls()) == 1
    clock.advance(seconds=2)
    c.query("games", "c;")
    assert len(tr.token_calls()) == 2


def test_401_refreshes_once_and_retries(rig):
    c, tr, _ = rig
    tr.api = [(401, b"{}"), (200, b'[{"id": 1}]')]
    assert c.query("games", "x;") == [{"id": 1}]
    assert len(tr.token_calls()) == 2 and len(tr.api_calls()) == 2


def test_second_401_is_an_error(rig):
    c, tr, _ = rig
    tr.api = [(401, b"{}"), (401, b"{}")]
    with pytest.raises(IgdbError) as e:
        c.query("games", "x;")
    assert e.value.retry_after == 3600
    assert len(tr.token_calls()) == 2


def test_requests_spaced_by_min_interval(rig):
    c, tr, clock = rig
    for i in range(3):
        c.query("games", f"q{i};")
    assert clock.sleeps == [0.5, 0.5]


def test_no_sleep_when_enough_time_passed(rig):
    c, tr, clock = rig
    c.query("games", "a;")
    clock.advance(seconds=2)
    c.query("games", "b;")
    assert clock.sleeps == []


def test_cache_hit_makes_no_request_until_30_days(rig):
    c, tr, clock = rig
    tr.api = [(200, b'[{"id": 1}]'), (200, b'[{"id": 2}]')]
    assert c.query("games", "same;") == [{"id": 1}]
    clock.advance(days=30, hours=-1)
    assert c.query("games", "same;") == [{"id": 1}]
    assert len(tr.api_calls()) == 1
    clock.advance(days=1)
    assert c.query("games", "same;") == [{"id": 2}]
    assert len(tr.api_calls()) == 2
    assert c.query("games", "same;") == [{"id": 2}]
    assert len(tr.api_calls()) == 2


def test_cache_key_covers_endpoint_and_body(rig):
    c, tr, _ = rig
    c.query("games", "q;")
    c.query("external_games", "q;")
    assert len(tr.api_calls()) == 2


def test_errors_are_not_cached(rig):
    c, tr, _ = rig
    tr.api = [(503, b"")]
    with pytest.raises(IgdbError):
        c.query("games", "q;")
    assert c.query("games", "q;") == []


def _retry(rig, value):
    c, tr, clock = rig
    tr.api = [(429, b"", {} if value is None else {"retry-after": value})]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    return e.value.retry_after


def test_429_retry_after_seconds(rig):
    assert _retry(rig, "7") == 7


def test_429_retry_after_http_date(rig):
    now = rig[2].now
    assert _retry(rig, format_datetime(now + timedelta(seconds=42), usegmt=True)) == 42


@pytest.mark.parametrize("value", ["inf", "nan", "abc", None, "0", "-5", ""])
def test_429_retry_after_unusable_is_10(rig, value):
    assert _retry(rig, value) == 10


def test_429_retry_after_capped(rig):
    assert _retry(rig, "999999") == 3600


@pytest.mark.parametrize("answer", [(503, b""), (500, b"x"), OSError("boom")])
def test_server_errors_and_unreachable_wait_60(rig, answer):
    c, tr, _ = rig
    tr.api = [answer]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.retry_after == 60


def test_unreachable_token_endpoint_waits_60(rig):
    c, tr, _ = rig
    tr.token = [OSError("nope")]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.retry_after == 60
    assert e.value.__context__ is None and e.value.__cause__ is None


def test_unreadable_token_response_has_no_context(rig):
    c, tr, _ = rig
    tr.token = [(200, TOKEN.encode())]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.retry_after == 60
    assert e.value.__context__ is None and e.value.__cause__ is None
    assert TOKEN not in str(e.value)


def test_transport_error_has_no_context(rig):
    c, tr, _ = rig
    tr.api = [OSError(SECRET)]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.__context__ is None and e.value.__cause__ is None


def test_other_4xx_waits_an_hour_and_logs_endpoint_only(rig, caplog):
    c, tr, _ = rig
    tr.api = [(400, f"bad {SECRET} {TOKEN}".encode())]
    with caplog.at_level(logging.DEBUG, logger="gamelib.igdb"):
        with pytest.raises(IgdbError) as e:
            c.query("games", "q;")
    assert e.value.retry_after == 3600
    assert "/games" in caplog.text
    for secret in (SECRET, TOKEN):
        assert secret not in caplog.text


def test_credentials_never_in_errors_or_repr(rig, caplog):
    c, tr, _ = rig
    for answer in [(400, SECRET.encode()), (503, TOKEN.encode()), (429, b""), OSError(f"{SECRET} {TOKEN}")]:
        tr.api = [answer]
        with caplog.at_level(logging.DEBUG, logger="gamelib.igdb"):
            with pytest.raises(IgdbError) as e:
                c.query("games", f"q{id(answer)};")
        for secret in (SECRET, TOKEN):
            assert secret not in str(e.value) and secret not in repr(e.value)
    tr.token = [(401, SECRET.encode())]
    with pytest.raises(IgdbError) as e:
        Igdb(c._conn_factory, "cid", SECRET, tr, c._clock, c._sleep).query("games", "fresh;")
    assert SECRET not in str(e.value) + repr(e.value) + repr(c) + caplog.text
    assert TOKEN not in caplog.text and TOKEN not in repr(c)


def test_by_external_exact_body_and_mapping(rig):
    c, tr, _ = rig
    tr.api = [(200, json.dumps([{"game": 5, "uid": "abc", "external_game_source": 11},
                                {"game": 6, "uid": "def", "external_game_source": 54}]).encode())]
    assert c.by_external((11, 54), ["abc", "def", "ghi"]) == {"abc": 5, "def": 6}
    assert tr.api_calls()[0][1] == "https://api.igdb.com/v4/external_games"
    assert tr.api_calls()[0][2].decode() == (
        'fields game,uid,external_game_source; where uid = ("abc","def","ghi") & '
        'external_game_source = (11,54); sort id asc; limit 500;')


def test_by_external_batches_of_100_and_merges(rig):
    c, tr, _ = rig
    uids = [str(i) for i in range(250)]
    tr.api = [(200, json.dumps([{"game": 1000 + i, "uid": str(i)} for i in rng]).encode())
              for rng in (range(0, 100), range(100, 200), range(200, 250))]
    out = c.by_external((1,), uids)
    bodies = [x[2].decode() for x in tr.api_calls()]
    assert [b.count('"') // 2 for b in bodies] == [100, 100, 50]
    assert '"99"' in bodies[0] and '"100"' in bodies[1] and '"249"' in bodies[2]
    assert out == {str(i): 1000 + i for i in range(250)}


def test_by_external_a_uid_naming_two_games_is_a_miss(rig):
    """I5: one store id, two IGDB games: which one is a guess, so neither is an id hit (the title path decides).
    The same game under both Microsoft sources is still a hit."""
    c, tr, _ = rig
    tr.api = [(200, json.dumps([{"game": 1, "uid": "a", "external_game_source": 11},
                                {"game": 2, "uid": "a", "external_game_source": 54},
                                {"game": 3, "uid": "b", "external_game_source": 11},
                                {"game": 3, "uid": "b", "external_game_source": 54}]).encode())]
    assert c.by_external((11, 54), ["a", "b"]) == {"b": 3}


def test_by_external_empty_makes_no_request(rig):
    c, tr, _ = rig
    assert c.by_external((1,), []) == {}
    assert c.by_external((), ["a"]) == {}
    assert tr.calls == []


def test_games_and_bundle_contents_bodies(rig):
    c, tr, _ = rig
    c.games([1, 2])
    c.bundle_contents(9)
    bodies = [call[2].decode() for call in tr.api_calls()]
    assert bodies[0] == f"fields {GAME_FIELDS}; where id = (1,2); limit 500;"
    assert bodies[1] == f"fields {GAME_FIELDS}; where bundles = (9); limit 500;"


def test_search_ascii_is_one_query(rig):
    c, tr, _ = rig
    c.search("Halo 2")
    assert [x[2].decode() for x in tr.api_calls()] == [
        f'search "Halo 2"; fields {GAME_FIELDS}; where game_type = (0,3,4,8,9,10,11); limit 10;']
    assert SEARCH_TYPES == (0, 3, 4, 8, 9, 10, 11)


def test_search_diacritics_adds_tilde_query_and_merges(rig):
    c, tr, _ = rig
    tr.api = [(200, b'[{"id": 1, "name": "A"}]'), (200, b'[{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]')]
    out = c.search("Pokémon Red")
    bodies = [x[2].decode() for x in tr.api_calls()]
    assert len(bodies) == 2
    assert bodies[0].startswith('search "Pokémon Red";')
    assert 'where name ~ *"Pok"* & name ~ *"mon Red"* &' in bodies[1]
    c.search("Sniper Élite 4")
    assert 'where name ~ *"Sniper"* & name ~ *"lite 4"* & game_type' in tr.api_calls()[3][2].decode()
    assert [g["id"] for g in out] == [1, 2]


def test_search_escapes_quotes(rig):
    c, tr, _ = rig
    c.search('The "Best" \\ game')
    assert tr.api_calls()[0][2].decode().startswith('search "The \\"Best\\" \\\\ game";')


def test_search_sends_typographic_quotes_as_ascii_and_drops_trademark_signs(rig):
    """Task 9, real data: IGDB's search finds nothing for TA's "Assassin’s Creed® IV: Black Flag"."""
    c, tr, _ = rig
    c.search("Assassin’s Creed® IV: Black Flag")
    c.search("“Fuzzy” Game™ ©")
    bodies = [x[2].decode() for x in tr.api_calls()]
    assert len(bodies) == 2  # nothing non-ASCII is left, so no fallback query
    assert bodies[0].startswith('search "Assassin\'s Creed IV: Black Flag"; fields ')
    assert bodies[1].startswith('search "\\"Fuzzy\\" Game"; fields ')


@pytest.mark.parametrize("text", ["", "   ", "™", " ® © "])
def test_search_with_nothing_left_after_folding_sends_nothing(rig, text):
    c, tr, _ = rig
    assert c.search(text) == []
    assert tr.calls == []  # neither a token nor an API request


def test_search_non_ascii_without_usable_run_skips_fallback(rig):
    c, tr, _ = rig
    c.search("Éé")
    assert len(tr.api_calls()) == 1


# -- urllib_transport against a local server ---------------------------------------------------
class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/limited":
            self.send_response(429)
            self.send_header("Retry-After", "7")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/truncated":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"abc")
            self.wfile.flush()
            self.close_connection = True
        else:
            self.send_response(200)
            self.send_header("X-Thing", "yes")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def test_transport_success_lowercases_headers(server):
    status, body, hdrs = urllib_transport(5)("POST", server + "/ok", b"x", {})
    assert (status, body, hdrs["x-thing"]) == (200, b"[]", "yes")


def test_transport_does_not_follow_redirects(server):
    status, _body, hdrs = urllib_transport(5)("POST", server + "/redirect", b"x", {})
    assert status == 302 and hdrs["location"] == "/ok"


def test_transport_429_carries_retry_after_header(server):
    status, _body, hdrs = urllib_transport(5)("POST", server + "/limited", b"x", {})
    assert status == 429 and hdrs["retry-after"] == "7"


def test_transport_truncated_body_raises_oserror(server):
    with pytest.raises(OSError):
        urllib_transport(5)("POST", server + "/truncated", b"x", {})


def test_transport_connection_refused_raises_oserror():
    with pytest.raises(OSError):
        urllib_transport(2)("POST", "http://127.0.0.1:1/", b"x", {})


def test_invalid_utf8_is_an_error_and_not_cached(rig):
    c, tr, _ = rig
    tr.api = [(200, b'[{"name": "\xff\xfe"}]')]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.retry_after == 60
    assert e.value.__context__ is None and e.value.__cause__ is None
    conn = c._conn_factory()
    assert conn.execute("SELECT COUNT(*) FROM igdb_cache").fetchone()[0] == 0
    conn.close()


def test_unreadable_json_has_no_context(rig):
    c, tr, _ = rig
    tr.api = [(200, b"not json")]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.retry_after == 60
    assert e.value.__context__ is None and e.value.__cause__ is None


@pytest.mark.parametrize("ttl", ["Infinity", "NaN", "-5", "0"])
def test_bad_expires_in_is_a_bad_token_response(rig, ttl):
    c, tr, _ = rig
    tr.token = [(200, f'{{"access_token": "{TOKEN}", "expires_in": {ttl}}}'.encode())]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.retry_after == 60
    assert e.value.__context__ is None and e.value.__cause__ is None
    assert TOKEN not in str(e.value)


@pytest.mark.parametrize("ttl", ["5515921", "1e12"])
def test_a_long_expires_in_is_capped_not_refused(rig, ttl):
    """Twitch answers about 55 to 65 days (Task 9 saw 4780651 to 5593727 s); anything longer than 60 days is
    used for 60 days, minus the usual minute, then refreshed."""
    c, tr, clock = rig
    tr.token = [(200, f'{{"access_token": "{TOKEN}", "expires_in": {ttl}}}'.encode())]
    c.query("games", "a;")
    clock.advance(seconds=86400 * 60 - 61)
    c.query("games", "b;")
    assert len(tr.token_calls()) == 1
    clock.advance(seconds=2)
    c.query("games", "c;")
    assert len(tr.token_calls()) == 2


# -- ruling I11: an error is transient (stop and wait) unless IGDB rejected the query itself -------

def _error(rig, answer, token=False):
    c, tr, _ = rig
    (tr.token if token else tr.api).append(answer)
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    return e.value


@pytest.mark.parametrize("status", [400, 403, 404, 422])
def test_a_rejected_query_is_not_transient(rig, status):
    e = _error(rig, (status, b"bad"))
    assert (e.transient, e.retry_after) == (False, 3600)


@pytest.mark.parametrize("answer", [(429, b""), (500, b""), (503, b""), (302, b""), OSError("x")])
def test_rate_limits_outages_and_odd_answers_are_transient(rig, answer):
    assert _error(rig, answer).transient is True


def test_a_second_401_is_transient(rig):
    c, tr, _ = rig
    tr.api = [(401, b""), (401, b"")]
    with pytest.raises(IgdbError) as e:
        c.query("games", "q;")
    assert e.value.transient is True


@pytest.mark.parametrize("status", [400, 403])
def test_a_rejected_token_request_is_transient(rig, status):
    """Credentials are global: every query would fail alike, so the resolver must stop, not move on."""
    assert _error(rig, (status, b"bad"), token=True).transient is True


def test_igdb_error_is_transient_by_default():
    assert IgdbError("x", 5).transient is True
    assert IgdbError("x", 5, transient=False).transient is False


def test_observer_hears_ok_cached_and_error(tmp_path, T):
    path = str(tmp_path / "obs.sqlite")
    c0 = connect(path)
    migrate(c0)
    c0.close()
    clock = Clock(T("2026-12-04T00:00:00Z"))
    tr = Transport()
    heard = []
    client = Igdb(lambda: connect(path), "cid", SECRET, tr, clock, clock.sleep, monotonic=clock.monotonic,
                  observer=heard.append)
    client.query("games", "a;")
    client.query("games", "a;")
    tr.api = [(500, b"")]
    with pytest.raises(IgdbError):
        client.query("games", "b;")
    tr.token = [(400, b"{}")]
    client._token = None
    with pytest.raises(IgdbError):
        client.query("games", "c;")
    assert heard == ["ok", "cached", "error", "error"]


from gamelib.igdb import Throttle  # noqa: E402
from gamelib.timeutil import parse_ts  # noqa: E402

T_NOW = parse_ts("2026-12-04T00:00:00Z")


def _shared_rig(tmp_path, throttles, monotonic, sleep, interval):
    """Two clients over one database; `sent` collects the clock value at each API request."""
    path = str(tmp_path / "shared.sqlite")
    c0 = connect(path)
    migrate(c0)
    c0.close()
    sent, lock = [], threading.Lock()

    def transport(method, url, body, headers):
        if "twitch" in url:
            return 200, json.dumps({"access_token": TOKEN, "expires_in": 3600}).encode(), {}
        with lock:
            sent.append(monotonic())
        return 200, b"[]", {}

    clients = [Igdb(lambda: connect(path), "cid", SECRET, transport, lambda: T_NOW, sleep,
                    min_interval=interval, monotonic=monotonic, throttle=throttles[i]) for i in range(2)]
    return clients, sent


@pytest.mark.parametrize("shared", [True, False])
def test_a_shared_throttle_spaces_two_clients(tmp_path, shared):
    """Deterministic: one injected clock that only `sleep` advances; the two clients take turns."""
    clock = Clock(T_NOW)
    one = Throttle()
    clients, sent = _shared_rig(tmp_path, [one, one] if shared else [None, None], clock.monotonic,
                                clock.sleep, 0.5)
    for n in range(3):
        for i in (0, 1):
            clients[i].query("games", f"client {i} query {n};")
    gaps = [b - a for a, b in zip(sent, sent[1:])]
    if shared:
        assert gaps == [0.5] * 5 and clock.sleeps == [0.5] * 5
    else:  # each client spaces only itself: the second one's request follows the first's at once
        assert gaps == [0.0, 0.5, 0.0, 0.5, 0.0]


def test_a_shared_throttle_holds_across_threads(tmp_path):
    """Real threads and the real clock, to exercise the lock; the tolerance is a quarter of the interval."""
    import time
    one = Throttle()
    clients, sent = _shared_rig(tmp_path, [one, one], time.monotonic, time.sleep, 0.2)
    start = threading.Barrier(2)

    def run(i):
        start.wait()
        for n in range(3):
            clients[i].query("games", f"client {i} query {n};")

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    sent.sort()
    gaps = [b - a for a, b in zip(sent, sent[1:])]
    assert len(gaps) == 5 and min(gaps) >= 0.15, gaps
