# Producer fixtures

Real output of the two calendar tools, used byte for byte by `tests/test_collect_seam.py`. Every
input is fictional: the tools were run against their own test fakes, with no network request.
Only the files the collector reads are kept (`status.json`, `wishlist.json` and, for Xbox,
`wishlist.meta.json`); the calendar and text files the runs also wrote are left out.

## Steam (`steam-wishlist-tools`, `swc.py`, commit `c3c7a75` on branch `game-library`)

`swc.main(["-i", "1"], get=..., now=..., sleep=<no-op>, out=<scenario dir>)`, where `get` is
`test_main.make_get` (store items `Example Game <appid>`):

| Scenario | Run(s) |
|---|---|
| `steam-ok` | `make_get([1001, 1002])` at 2026-12-03 09:50 UTC |
| `steam-unfetched` | `make_get([1001, 1002, 1003], missing={1002})` at 09:50 |
| `steam-empty` | `make_get([], wishlist_body={"response": {}})` at 09:55 (a validated empty wishlist) |
| `steam-failed-after-ok` | `make_get([1001, 1002])` at 09:50, then `make_get([1001, 1002], wishlist_status=500)` at 09:55 into the same directory |

## Xbox (`xbox-wishlist-tools`, `xwc.py`, commit `78e3f34` on branch `game-library`)

`xwc.main(["--wishlist", tests.factories.TEST_LIST_ID, "--output-dir", <scenario dir>], client=..., now=...)`,
where `client` is `tests.test_cli.store()` (a `tests.factories.FakeClient` holding four fictional
`9TEST...` products):

| Scenario | Run(s) |
|---|---|
| `xbox-ok` | `store()` at 2026-12-03 09:50 UTC |
| `xbox-failed-after-ok` | `store()` at 09:50, then `store(cls=CatalogDown)` (the catalog answers 503) at 09:55 into the same directory |

The times sit just before the test clock (10:01 UTC on 2026-12-03), so the service neither refuses
them as future nor calls them stale. To regenerate, run the same calls from each tool's workspace
into a scratch directory and copy the three files over.
