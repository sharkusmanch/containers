# Deferred findings

What the reviews of the original builds (2026-12-03) judged safe to leave and the work since has not closed.
The git history keeps the lines that were dealt with. Every line below is true as of the `gl-loose-ends` branch
(2026-12-11). Remove a line when it is dealt with.

## Left as is (decided 2026-12-11)

- Starlette's routing 404/405 bodies are `{"detail"}`, not `{"error"}`: cosmetic; no client parses it.
- `except (InvalidSnapshot, TypeError)` in `gamelib/ingest.py` is wider than needed: narrowing risks turning a refusal into a 500.
- The override handler turns every `KeyError` into a 404: same reason.
- Entry fields are re-serialised with `sort_keys`: the stored form is canonical on purpose.
- The test client uses `httpx`, not `httpx2`: until Starlette requires `httpx2` (the warning is filtered in `pyproject.toml`).
- The tested interpreter is musl CPython, which segfaults on deep recursion in worker threads: a constraint of the Alpine base image; the JSON depth scan exists so that recursion depth is never reached.
- A Steam record without a string `type` rejects the whole feed: fail closed.
- `migrate` (`gamelib/db.py`) reads `schema_version` before anything else: a database at the current version returns early, an older one (1 or 2) is upgraded under the write lock, a newer one raises `SchemaTooNew`; a stored value that is not an integer raises `ValueError`, and an integer below 1 or text that is not exactly the current version (for example `0` or ` 3`) is left untouched without an error. No release has written such a value.
- The health-only listener (port 8082) applies its 5 second timeout per read and starts one thread per connection: standard-library behaviour; only the uptime prober may reach the port.

## Still open

- The collector's urllib clients return from an `HTTPError` without closing it (`gamelib/collect/run.py`, `_urllib_fetch` and `_urllib_api`), so the full suite under `-W error` reports `ResourceWarning: Implicitly cleaning up <HTTPError ...>` for the tests that reach an error status, and two `unclosed file` warnings whose source was not traced. The process exits straight after, so nothing leaks in service.

## Other repositories (the producers; plan 3, 2026-12-03)

- xbox-wishlist-sync: the missing purchase-reader and push tests exist; the `EntriesFailed` wording is corrected; `run_push_step`'s unused `now` is gone. Left: the licence reader's two-pages-past-an-empty-page rule (the warning has not appeared in 14 days of logs); `expected` for `xbox-ta` (that push is switched off); `product_entries` repeating `owned_games`' set-up; a generation without entries warns each run until the next successful read (not seen in production).
- xbox-wishlist-tools and steam-wishlist-tools: output bytes, `-f now`, the gaps between the data and status writes, and a previous feed without `generated_at` are pinned by tests. Left by decision: an emptied Xbox wishlist is a failed run; a numeric-string Steam app id fails the read; an unhandled exception writes no status (the job's non-zero exit raises the failed-job alert and the collector fails closed once the status is stale). Neither repo configures a line length.
