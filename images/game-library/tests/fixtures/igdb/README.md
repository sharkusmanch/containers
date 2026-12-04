# Recorded IGDB responses

Real IGDB answers, recorded once on 2026-12-03 and replayed by `tests/test_real_matches.py`. They are public
game metadata; nothing about any library is in them.

## Format

Each file is a JSON list of exchanges, sorted by endpoint and body:

```json
{"endpoint": "games", "body": "search \"Dark Souls III\"; fields ...; limit 10;", "status": 200, "response": [...]}
```

- `endpoint`: the path after `https://api.igdb.com/v4/`.
- `body`: the Apicalypse text the client sent, exactly.
- `response`: the JSON body IGDB returned, parsed (re-serialised when replayed; the data is unchanged).

Nothing else is kept: no request headers (`Client-ID`, `Authorization`), no response headers, and no Twitch
token exchange. `test_the_recordings_hold_bodies_only` checks it.

| File | What |
|---|---|
| `game_types.json` | All of IGDB's game types (checks `GAME_TYPES` and `SEARCH_TYPES`). |
| `external_games.json` | Microsoft product ids (sources 11, 54) and a Steam appid (source 1), one id per request as the resolver asks. |
| `search.json` | Title searches for the regression titles, including the raw TA spelling `Assassin’s Creed® IV: Black Flag` (IGDB found nothing; the client now folds it) and one title containing double quotes. |
| `games.json` | Game records by id, bundle contents (`where bundles = (id)`), the diacritic fallback for `Pokémon Red`, and the stub back-fill of each library. |

## How they were recorded

Through the real client: `Igdb` (0.5 s between requests) over `urllib_transport()` wrapped in
`RecordingTransport` (in `test_real_matches.py`), with the credentials read from the environment. The
libraries were recorded by running `build(conn, name, igdb)` for each name in `LIBRARIES`, so the resolver
itself issued the requests; the remaining requests are the direct calls in the "recordings" tests. 35 IGDB
requests were sent in total; the 33 stored here, and two exploratory ones (finding the Minecraft Dungeons DLC
product ids) that no test replays.

## Rules

- Never edit a recorded body. If real data disagrees with the code, fix the code and re-record.
- Re-record when a request body changes (`GAME_FIELDS`, `SEARCH_TYPES`, the search text, the `by_external` or
  `bundle_contents` query) or when `LIBRARIES` changes: replay matches on the exact body, and an unrecorded
  request fails the test (`ReplayingTransport.misses`).
- Keep a re-recording small (IGDB allows 4 requests a second and the credentials are shared): route it
  through `Igdb`, whose throttle and SQLite cache keep repeats off the network.
