"""The collector: read the published wishlist files over HTTP, deliver them to the service."""
import http.client
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from gamelib.collect.decide import Retry, Send, decide
from gamelib.collect.feeds import FeedProblem, parse_status, steam_snapshot, xbox_snapshot
from gamelib.sources import REGISTRY

TIMEOUT_S = 30
ATTEMPTS = 3
RETRY_PAUSE_S = 2
CHOSEN_REFUSALS = frozenset({"older_generation", "stale_success", "generation_conflict", "held_empty", "held_shrink"})
UNAVAILABLE = "feed unavailable"
KEPT_CHANGING = "feed kept changing"


@dataclass(frozen=True)
class Fetched:
    status: int
    body: bytes
    modified: str | None


Fetch = Callable[[str], Fetched]
Api = Callable[[str, str, dict], tuple[int, dict]]

# (source id, folder, has a metadata file)
SOURCES = (("steam-wishlist", "steam-wishlist-calendar", False),
           ("xbox-wishlist", "xbox-wishlist-calendar", True))


def _read(fetch: Fetch, url: str) -> Fetched | None:
    """The file, or None when it is absent (404). Anything else that is not a 200 is a problem."""
    try:
        got = fetch(url)
    except OSError:
        raise FeedProblem(UNAVAILABLE) from None
    if got.status == 404:
        return None
    if got.status != 200:
        raise FeedProblem(UNAVAILABLE)
    return got


def _read_source(fetch: Fetch, base: str, folder: str, with_meta: bool):
    """Status, then metadata, then the list. Returns (snapshot, status, problem)."""
    root = f"{base}/{folder}"
    try:
        raw_status = _read(fetch, f"{root}/status.json")
        status = parse_status(raw_status.body if raw_status else None)
        raw_meta = _read(fetch, f"{root}/wishlist.meta.json") if with_meta else None
        raw_list = _read(fetch, f"{root}/wishlist.json")
        if raw_list is None:
            return None, status, None
        if with_meta:
            snapshot = xbox_snapshot(raw_list.body, raw_meta.body if raw_meta else None, raw_list.modified)
        else:
            snapshot = steam_snapshot(raw_list.body)
        return snapshot, status, None
    except FeedProblem as problem:
        return None, None, problem


def _sends_for(fetch: Fetch, base: str, folder: str, with_meta: bool, now, sleep) -> list[Send]:
    for attempt in range(ATTEMPTS):
        snapshot, status, problem = _read_source(fetch, base, folder, with_meta)
        try:
            return decide(snapshot, status, problem, now())
        except Retry:
            if attempt < ATTEMPTS - 1:
                sleep(RETRY_PAUSE_S)
    return decide(None, None, FeedProblem(KEPT_CHANGING), now())


def _deliver(api: Api, source: str, send: Send, *, safe_logs: bool = False) -> tuple[str, bool]:
    """Returns (what the service answered, whether it was an answer it chose)."""
    if send.kind == "snapshot":
        method, path = "PUT", f"/v1/sources/{source}/snapshot"
    else:
        method, path = "POST", f"/v1/sources/{source}/attempts"
    try:
        status, body = api(method, path, send.body)
    except OSError:
        return "api unreachable", False
    if not isinstance(body, dict):
        body = {}
    if status == 200 and body:
        outcome = body.get("outcome", body.get("applied"))
        if safe_logs and not (isinstance(outcome, bool) or outcome in ("applied", "noop")):
            return "200 unexpected answer", False
        return f"{status} {outcome}", True
    error = body.get("error", "unexpected answer")
    if status == 409 and isinstance(error, str) and error in CHOSEN_REFUSALS:
        return f"409 {error}", True
    if safe_logs:
        return f"{status} unexpected answer", False
    return f"{status} {error}", False


def collect(fetch: Fetch, api: Api, feeds_base: str, now: Callable[[], datetime],
            sleep: Callable[[float], None] = time.sleep, *,
            sources: frozenset[str] | None = None) -> int:
    """Read and deliver each wishlist feed; ``sources`` limits them (None means every feed)."""
    base = feeds_base.rstrip("/")
    exit_code = 0
    for source, folder, with_meta in SOURCES:
        if sources is not None and source not in sources:
            continue
        sends = _sends_for(fetch, base, folder, with_meta, now, sleep)
        parts = []
        for send in sends:
            answer, chosen = _deliver(api, source, send)
            parts.append(f"{send.kind} -> {answer}")
            if not chosen:
                exit_code = 1
        print(f"{source}: " + "; ".join(parts), flush=True)
    return exit_code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Let urllib raise an ordinary HTTPError without parsing Location.
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str | None, int | None] | None:
    """(scheme, host, effective port) of a URL, or None when its port is malformed."""
    parts = urllib.parse.urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    return scheme, parts.hostname, port if port is not None else _DEFAULT_PORTS.get(scheme)


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _origin(newurl)
        if target is None or target != _origin(req.full_url):  # scheme, host and port all unchanged
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def url_setting_problem(name: str, value: str) -> str | None:
    """Why an http(s) URL setting is unusable, or None. The value is never echoed."""
    problem = f"{name} must be an http:// or https:// URL with a host"
    try:
        parts = urllib.parse.urlsplit(value)
        parts.port  # raises ValueError on a malformed port
    except ValueError:
        return problem
    if parts.scheme.lower() not in _DEFAULT_PORTS or not parts.hostname:
        return problem
    return None


def _urllib_fetch(url: str, *, follow_same_host_redirects: bool = True) -> Fetched:
    handler = _SameHostRedirect if follow_same_host_redirects else _NoRedirect
    opener = urllib.request.build_opener(handler)
    try:
        with opener.open(urllib.request.Request(url), timeout=TIMEOUT_S) as resp:
            return Fetched(resp.status, resp.read(), resp.headers.get("Last-Modified"))
    except urllib.error.HTTPError as e:
        return Fetched(e.code, b"", None)
    except http.client.HTTPException as e:
        raise OSError(type(e).__name__) from None


def _urllib_api(base_url: str, token: str) -> Api:
    opener = urllib.request.build_opener(_NoRedirect)

    def api(method: str, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            base_url + path, data=json.dumps(body).encode("utf-8"), method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            try:
                with opener.open(req, timeout=TIMEOUT_S) as resp:
                    status, raw = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, raw = e.code, e.read()
        except http.client.HTTPException as e:
            raise OSError(type(e).__name__) from None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return status, {}
        return status, parsed if isinstance(parsed, dict) else {}
    return api


def main(env: Mapping[str, str]) -> int:
    settings = {}
    for name in ("GAMELIB_FEEDS_BASE", "GAMELIB_API_URL", "GAMELIB_COLLECT_TOKEN"):
        if not env.get(name):
            print(f"{name} is not set", file=sys.stderr)
            return 2
        settings[name] = env[name]
    for name in ("GAMELIB_FEEDS_BASE", "GAMELIB_API_URL"):
        if problem := url_setting_problem(name, settings[name]):
            print(problem, file=sys.stderr)
            return 2
    # GAMELIB_SOURCES, the service's own setting: a feed whose source is not listed is skipped,
    # since the service would answer 404 for it. Unset or blank: every feed.
    sources = None
    if (env.get("GAMELIB_SOURCES") or "").strip():
        listed = {s.strip() for s in env["GAMELIB_SOURCES"].split(",") if s.strip()}
        unknown = sorted(listed - set(REGISTRY))
        if unknown:
            print(f"GAMELIB_SOURCES: unknown source {unknown}", file=sys.stderr)
            return 2
        sources = frozenset(listed & {source for source, _, _ in SOURCES})
    api = _urllib_api(settings["GAMELIB_API_URL"].rstrip("/"), settings["GAMELIB_COLLECT_TOKEN"])
    return collect(_urllib_fetch, api, settings["GAMELIB_FEEDS_BASE"],
                   lambda: datetime.now().astimezone(), sources=sources)
