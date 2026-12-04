# Deferred findings

Findings from the reviews of the core service (plan 1, merged 2026-12-03) that were judged safe to leave.
Each is small; none changes an answer the service gives. Remove a line when it is dealt with.

## Due with a later plan

- `migrate` returns early on an existing `meta` table without reading `schema_version` (`gamelib/db.py`). **Must be fixed with the first schema change** (plan 2): at minimum fail start-up on a mismatch.
- The JSON depth scan is linear but runs on the event loop: a 15-16 MB bracket-heavy body from an ingest token stalls other requests for about 4-8 s. Lower the default `GAMELIB_MAX_BODY_BYTES` (16 MiB) to about 2 MiB, or move body handling to a thread (plan 4). Stopping the scan at a negative depth removes the worst case.
- The tested interpreter is musl CPython 3.14, which segfaults on deep recursion in worker threads; choose plan 4's base image knowingly.
- Starlette deprecates `httpx` for its test client in favour of `httpx2`; the warning is filtered in `pyproject.toml`.
- A lone surrogate in a failure report's `stage`/`reason`, or in an admin title override, probably still gives a 500.

## Small, any time

- Task 1: parse_ts strips whitespace and accepts lowercase `z`, untested (gamelib/timeutil.py:82-84)
- Task 1: fromisoformat accepts basic-format timestamps like 20261203T173006Z (gamelib/timeutil.py:85)
- Task 2: migrate returns early on an existing meta table without reading schema_version (gamelib/db.py:63-67)
- Task 3: known-source set rebuilt per call and duplicated by the if/elif dispatch (gamelib/mapping.py:101-111)
- Task 4: no test for non-int expected / odd chains shapes
- Task 5: `except (InvalidSnapshot, TypeError)` broader than needed (gamelib/ingest.py:64)
- Task 5: explicit ROLLBACK can mask the original error when SQLite already rolled back; guard with conn.in_transaction (gamelib/ingest.py:73-75)
- Task 5: no test for newer generation with older attempt_at, held_* cleared on apply, last_complete_at unchanged when incomplete (Tasks 6-7 exercise these)
- Task 5: fields re-serialised with sort_keys (gamelib/ingest.py:98)
- Task 6: emptying-before-shrink order not pinned by a test (11+→0 accepts either code; plan-mandated permissive assertion, tests/test_ingest_removals.py:44)
- Task 6: no RED evidence for commit f99c929 (follow-up commit has mutation RED)
- Task 7: tests do not pin last_error after a delayed success, the invalid-timestamp refusal, unknown source, or an equal timestamp; test 5 asserts only the return value (tests/test_attempts.py)
- Task 8: untested — KeyError for unknown source, UnknownEntry from set_ignored, un-ignore, set_ignored as first write, manual mode skipping stale, as_dict() (tests/test_readiness.py)
- Task 9: `_BASE` is an f-string with no placeholders (gamelib/titles.py:23)
- Task 10: GAMELIB_INGEST_TOKENS entry with no source ids before `=` passes validation (gamelib/config.py:30-37)
- Task 10: Starlette routing 404/405 bodies are {"detail"} not {"error"} (gamelib/api.py:64-67)
- Task 10: override handler catches every KeyError as 404 (gamelib/api.py:171-176)
- Task 10: API tests cover only older_generation among 409 codes; no held_* API test; 413 only via Content-Length; 503 body fields not asserted (Task 12's contract cases cover held_empty and stale_success over HTTP)
- Task 10: unclosed-sqlite-connection warning under -W error in the full suite, from earlier tasks' tests
- Task 11: STATES in metrics.py duplicates the state names of readiness.py (gamelib/metrics.py:84)
- Task 11: no test that a disabled source is omitted from /metrics; no RED run captured
- Task 12: test_contract.py imports W and put from test_api (tests/test_contract.py:105); move them to conftest or a helpers module
- Task 12: failure-report calls in cases 8 and 10 do not assert applied: True

## From the producers and collector build (plan 3, 2026-12-03)

Repositories: this one (collector), steam-wishlist-tools, xbox-wishlist-tools, xbox-wishlist-sync.

### Worth deciding

- xbox-wishlist-sync: the licence reader now looks up to 2 pages past an empty page that still carries a token and records whether the read reached a page with no token. Watch the job's log for `the licence list ended on an empty page that still carried a token`: if it appears every day, the Microsoft source stays `partial` and the ending rule needs a decision.
- xbox-wishlist-sync: `xbox-ta` sends `expected = len(rows)`; the reader checks the site's claimed total but does not keep it. Storing the total would make the proof independent.
- xbox-wishlist-sync: `product_entries` repeats `owned_games`' set-up block; a shared helper is a small follow-up.
- xbox-wishlist-tools: an emptied Xbox wishlist is a failed run, so `xbox-wishlist` stays `failed` while the list is empty.
- Both calendar tools: an unhandled exception writes no status, so the previous `ok` stands until the staleness limit.
- steam-wishlist-tools: an app id arriving as a numeric string now fails the read (it used to be coerced).

### Small, any time

- Task 1: strictness additions untested (uppercase sha, Last-Modified without a zone, bool appid)
- Task 1: a Steam game record without a string `type` rejects the whole feed (stricter than the brief)
- Task 2: no test for a failed status whose generation differs from the snapshot's; one combined test asserts two branches
- Task 3: no tests for the urllib clients' redirect refusal, 3xx → exit 1, non-JSON 200, HTTPException → OSError
- Task 3: the feed fetch may follow a same-host https→http redirect (compares netloc only)
- Task 3: a URL without a scheme in GAMELIB_FEEDS_BASE / GAMELIB_API_URL raises ValueError instead of exit 2
- Task 3: loose assertions in test_both_feeds_are_delivered and case 10 (>= 3); the token-leak test looks for the word "token", not the token value
- Task 4: the success-path test does not pin the bytes of successful.txt/concrete.txt/wishlist.ics or wishlist.json's key order
- Task 4: `-f now` branch untested
- Task 5: an exception between the wishlist.json write and the status.json write leaves a newer feed beside an older status (uncaught, exits non-zero)
- Task 5: no test for a previous feed that is valid JSON without a string generated_at
- Task 6: a new description string at xwc.py:95 exceeds 100 characters (the repo has 4 pre-existing ruff errors; check whether this adds a fifth)
- Task 6: render_meta assumes an aware datetime (main passes one)
- Task 7: several new lines exceed 100 columns (ruff not run; the repo has 4 pre-existing ruff errors)
- Task 7: an unhandled exception writes no status, so a previous `ok` for the old generation stays in place; a failed status write after a successful data write leaves the old status beside new data (the collector then fails closed)
- Task 9: the "malformed order" test is written twice (wsync/owned.py:281, 284-285)
- Task 9: no test for several licences of one product (one Active, one Revoked), a refunded line for a licensed product, or a non-dict line inside a list
- Task 10: the EntriesFailed warning says "not recorded for delivery" although an earlier pending generation stays in the slot
- Task 11: a Microsoft slot with a generation but no entries warns every hour, nothing clears it
- Task 11: `--only push` still needs the settings missing() requires; `now` unused in run_push_step
