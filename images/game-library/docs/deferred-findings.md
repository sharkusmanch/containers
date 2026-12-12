# Deferred findings

What the reviews of the original builds (2026-12-03) judged safe to leave and the work since has not closed.
The git history keeps the lines that were dealt with. Every line below is true as of v0.9.2
(2026-12-11). Remove a line when it is dealt with.

## Left as is (decided 2026-12-11)

- Starlette's routing 404/405 bodies are `{"detail"}`, not `{"error"}`: cosmetic; no client parses it.
- The `except (InvalidSnapshot, InvalidEntry, AttributeError, TypeError, OverflowError, ValueError)` in `apply_snapshot` (`gamelib/ingest.py`) is wide: narrowing risks turning a refusal into a 500.
- The override handler turns every `KeyError` into a 404: same reason.
- Entry fields are re-serialised with `sort_keys`: the stored form is canonical on purpose.
- The test client uses `httpx`, not `httpx2`: until Starlette requires `httpx2` (the warning is filtered in `pyproject.toml`).
- The tested interpreter is musl CPython, which segfaults on deep recursion in worker threads: a constraint of the Alpine base image; the JSON depth scan exists so that recursion depth is never reached.
- A Steam record without a string `type` rejects the whole feed: fail closed.
- `migrate` (`gamelib/db.py`) reads `schema_version` first: the current version returns early; version 1 or 2 is upgraded under the write lock; an integer above the current one (also with surrounding spaces) raises `SchemaTooNew`; a non-integer raises `ValueError`; an integer below the oldest known version (`0`, `-1`), or a known version written with spaces (` 3`), is left untouched without an error; a `meta` table with no `schema_version` row raises `OperationalError`. No release has written such a value.
- The health-only listener (port 8082) applies its 5 second timeout per read and starts one thread per connection: standard-library behaviour; only the uptime prober may reach the port.

## Still open

- The collector's urllib clients return from an `HTTPError` without closing it (`gamelib/collect/run.py`, `_urllib_fetch` and `_urllib_api`), so the full suite under `-W error` reports `ResourceWarning: Implicitly cleaning up <HTTPError ...>` for the tests that reach an error status, and nothing else. The process exits straight after, so nothing leaks in service.
- The health listener (`gamelib/ui.py`, `HealthHandler.parse_request`) closes a three-word line that names `HTTP/0.9` (`GET /healthz HTTP/0.9`) without an answer, like the two-word form; and it relays `GET /healthz` for any parseable version below 2.0, not only 1.0 and 1.1 (`HTTP/0.10`, `HTTP/1.99`). Neither relays anything but the fixed `GET /healthz` to loopback. Tightening both to "1.0 or 1.1, else 505" is optional.
- A client that resets the connection to the health listener mid-request makes `socketserver` print a traceback to stderr (no effect on other connections).

## Other repositories (the producers; plan 3, 2026-12-03)

- xbox-wishlist-sync: the missing purchase-reader and push tests exist; the `EntriesFailed` wording is corrected; `run_push_step`'s unused `now` is gone. Left: the licence reader's two-pages-past-an-empty-page rule (the warning has not appeared in 14 days of logs); `expected` for `xbox-ta` (that push is switched off); `product_entries` repeating `owned_games`' set-up; a generation without entries warns each run until the next successful read (not seen in production).
- xbox-wishlist-tools and steam-wishlist-tools: output bytes, `-f now`, the gaps between the data and status writes, and a previous feed without `generated_at` are pinned by tests. Left by decision: an emptied Xbox wishlist is a failed run; a numeric-string Steam app id fails the read; an unhandled exception writes no status (the job's non-zero exit raises the failed-job alert and the collector fails closed once the status is stale). Neither repo configures a line length.
