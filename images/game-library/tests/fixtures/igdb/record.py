"""Re-record the IGDB fixtures (not a test: pytest does not collect it). See README.md for the steps.

    uv run --extra test python tests/fixtures/igdb/record.py             # live: needs IGDB_ID / IGDB_SECRET
    uv run --extra test python tests/fixtures/igdb/record.py --replay    # offline check of this script

Live, every request goes through `Igdb` (0.5 s between requests, one SQLite cache so a repeat is never sent)
over `urllib_transport()` wrapped in `RecordingTransport`: `direct_requests` and `build()` for each library
in `RESOLVED`. The exchanges are written sorted, one file per kind, in the committed format. Nothing is
written when IGDB failed or the request budget ran out.

`--replay` answers from the committed fixtures (`ReplayingTransport`) instead of the network, writes to a
temporary directory and compares each file byte for byte with the committed one.

Both end with a leak scan of the files written: the credentials from the environment and the words
`access_token`, `bearer`, `client-id`; it prints only clean or LEAK. The credentials are read from the
environment only and never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path

# test_real_matches imports Starlette's TestClient; pyproject silences the same warning for pytest
warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[2]), str(HERE.parents[1])]  # images/game-library, and tests/

from gamelib.db import connect, migrate  # noqa: E402
from gamelib.igdb import API_URL, Igdb, IgdbError, urllib_transport  # noqa: E402
from gamelib.sources import REGISTRY, ensure_sources  # noqa: E402
from test_real_matches import (RESOLVED, RecordingTransport, ReplayingTransport, build,  # noqa: E402
                               direct_requests, recorded)

FILES = ("game_types", "external_games", "search", "games")
WORDS = ("access_token", "bearer", "client-id")


class Budget:
    """Counts IGDB API requests and refuses those past `limit` (the run is then not written)."""

    def __init__(self, inner, limit: int):
        self.inner, self.limit, self.sent, self.exceeded = inner, limit, 0, False

    def __call__(self, method, url, body, headers):
        if url.startswith(API_URL):
            if self.sent >= self.limit:
                self.exceeded = True
                raise OSError("request budget spent")
            self.sent += 1
        return self.inner(method, url, body, headers)


def file_of(x: dict) -> str:
    if x["endpoint"] == "games":
        return "search" if x["body"].startswith("search ") else "games"
    return x["endpoint"]


def write(exchanges: list[dict], out: Path) -> list[Path]:
    groups: dict[str, dict[tuple[str, str], dict]] = {name: {} for name in FILES}
    for x in exchanges:
        held = groups[file_of(x)].setdefault((x["endpoint"], x["body"]), x)
        if held != x:
            raise SystemExit(f"two different answers to one request: {x['endpoint']}")
    written = []
    for name, xs in groups.items():
        path = out / f"{name}.json"
        rows = [xs[k] for k in sorted(xs)]
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        written.append(path)
    return written


def leak_scan(paths: list[Path]) -> bool:
    text = "\n".join(p.read_text(encoding="utf-8") for p in paths)
    secrets = [v for v in (os.environ.get("IGDB_ID"), os.environ.get("IGDB_SECRET")) if v]
    creds = any(v in text for v in secrets)
    words = any(w in text.lower() for w in WORDS)
    print("leak scan, credentials:", ("LEAK" if creds else "clean") if secrets else "clean (none in the environment)")
    print("leak scan, access_token/bearer/client-id:", "LEAK" if words else "clean")
    return not (creds or words)


def run(transport, client_id: str, secret: str, sleep) -> tuple[list[dict], bool]:
    """(the exchanges recorded, whether every request succeeded) for the direct requests and each library."""
    rec = RecordingTransport(transport)
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        cache = f"{tmp}/cache.sqlite"
        conn = connect(cache)
        migrate(conn)
        conn.close()
        igdb = Igdb(lambda: connect(cache), client_id, secret, rec, lambda: datetime.now(timezone.utc), sleep,
                    min_interval=0.5)
        try:
            direct_requests(igdb)
        except IgdbError as e:
            print("IGDB failed:", e)
            return rec.exchanges, False
        for name in RESOLVED:
            conn = connect(f"{tmp}/library-{name}.sqlite")
            migrate(conn)
            ensure_sources(conn, REGISTRY)
            counts = build(conn, name, igdb)
            conn.close()
            print(f"library {name}:", counts)
            ok &= counts["deferred"] == 0 and counts["failed"] == 0
    return rec.exchanges, ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--replay", action="store_true", help="answer from the committed fixtures, no network")
    ap.add_argument("--out", type=Path, help="where to write (default: this directory; --replay: a temp dir)")
    ap.add_argument("--budget", type=int, default=100, help="most IGDB requests to send (default 100)")
    args = ap.parse_args()

    if args.replay:
        source = ReplayingTransport(recorded())
        budget = Budget(source, args.budget)
        exchanges, ok = run(budget, "replay-id", "replay-secret", lambda _s: None)
        ok &= not source.misses
    else:
        client_id, secret = os.environ.get("IGDB_ID"), os.environ.get("IGDB_SECRET")
        if not client_id or not secret:
            print("set IGDB_ID and IGDB_SECRET in the environment")
            return 2
        budget = Budget(urllib_transport(), args.budget)
        exchanges, ok = run(budget, client_id, secret, time.sleep)
    print(f"IGDB requests sent: {budget.sent} (budget {args.budget}); exchanges recorded: {len(exchanges)}")
    if budget.exceeded or not ok:
        print("not written: the request budget ran out or a request failed")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        out = args.out or (Path(tmp) if args.replay else HERE)
        out.mkdir(parents=True, exist_ok=True)
        written = write(exchanges, out)
        print("written:", ", ".join(p.name for p in written), "to", "a temporary directory" if out == Path(tmp) else out)
        same = True
        if args.replay:
            for p in written:
                equal = p.read_bytes() == (HERE / p.name).read_bytes()
                same &= equal
                print(f"  {p.name}: {'identical' if equal else 'DIFFERENT'} to the committed file")
        clean = leak_scan(written)
    return 0 if same and clean else 1


if __name__ == "__main__":
    sys.exit(main())
