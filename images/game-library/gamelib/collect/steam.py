"""Read Steam's owned list over its Web API and deliver a Game Library snapshot."""
import json
import os
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from urllib.parse import urlencode

from gamelib.collect.decide import Send
from gamelib.collect.feeds import FeedProblem, _is_int, _load, _opt_str
from gamelib.collect.run import Api, _deliver, _urllib_api, _urllib_fetch, url_setting_problem
from gamelib.timeutil import fmt_ts

STEAM_URL = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
SETTINGS = ("GAMELIB_STEAM_API_KEY", "GAMELIB_STEAM_ID", "GAMELIB_API_URL", "GAMELIB_COLLECT_TOKEN")


def _inventory(raw: bytes) -> tuple[int, list[dict]]:
    doc = _load(raw)
    response = doc.get("response") if isinstance(doc, dict) else None
    if response == {}:
        raise FeedProblem("Steam inventory is private or unavailable")
    count = response.get("game_count") if isinstance(response, dict) else None
    if not _is_int(count) or count < 0:
        raise FeedProblem("invalid Steam game count")
    # Steam may omit the repeated games field for a proven empty inventory.
    games = response.get("games", [] if count == 0 else None)
    if not isinstance(games, list):
        raise FeedProblem("invalid Steam games list")

    entries: list[dict] = []
    seen: set[int] = set()
    for game in games:
        appid = game.get("appid") if isinstance(game, dict) else None
        if not _is_int(appid) or appid <= 0:
            raise FeedProblem("invalid Steam app ID")
        if appid in seen:
            raise FeedProblem("duplicate Steam app ID")
        seen.add(appid)
        name = _opt_str(game, "name") or ""
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            raise FeedProblem("invalid Steam game name") from None
        entries.append({"key": str(appid), "title": name, "fields": {}})
    return count, entries


def _read_steam(key: str, steam_id: str) -> tuple[int, list[dict]]:
    params = urlencode({"key": key, "input_json": json.dumps({
        "steamid": steam_id,
        "include_appinfo": True,
        "include_played_free_games": True,
        "skip_unvetted_apps": False,
    })})
    try:
        response = _urllib_fetch(f"{STEAM_URL}?{params}", follow_same_host_redirects=False)
    except OSError:
        raise FeedProblem("Steam request failed") from None
    if response.status != 200:
        raise FeedProblem(f"Steam returned HTTP {response.status}")
    return _inventory(response.body)


def collect(key: str, steam_id: str, api: Api, now: Callable[[], datetime]) -> int:
    attempt_at = fmt_ts(now())
    try:
        expected, entries = _read_steam(key, steam_id)
    except FeedProblem as problem:
        send = Send("failure", {"attempt_at": attempt_at, "outcome": "failed",
                                "stage": "collector", "reason": problem.reason})
        summary = problem.reason
    else:
        send = Send("snapshot", {"generation": fmt_ts(now()), "attempt_at": attempt_at,
                                 "completeness": {"proof": "count", "expected": expected}, "entries": entries})
        summary = f"snapshot ({len(entries)} of {expected} games)"
    answer, delivered = _deliver(api, "steam", send, safe_logs=True)
    print(f"steam: {summary} -> {answer}", flush=True)
    return 0 if delivered else 1


def main(env: Mapping[str, str], *, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
    for name in SETTINGS:
        if not env.get(name):
            print(f"{name} is not set", file=sys.stderr)
            return 2
    if problem := url_setting_problem("GAMELIB_API_URL", env["GAMELIB_API_URL"]):
        print(problem, file=sys.stderr)
        return 2
    api = _urllib_api(env["GAMELIB_API_URL"].rstrip("/"), env["GAMELIB_COLLECT_TOKEN"])
    return collect(env["GAMELIB_STEAM_API_KEY"], env["GAMELIB_STEAM_ID"], api, now)


if __name__ == "__main__":
    raise SystemExit(main(os.environ))
