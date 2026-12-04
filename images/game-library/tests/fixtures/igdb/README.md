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

With `record.py` (in this directory; pytest does not collect it), through the real client: `Igdb` (0.5 s
between requests, one SQLite cache so no request is sent twice) over `urllib_transport()` wrapped in
`RecordingTransport` (in `test_real_matches.py`). It sends `direct_requests` (the client checks) and runs
`build(conn, name, igdb)` for each library in `RESOLVED`, so the resolver itself issues the library requests.
A full recording sends 33 IGDB requests. The first recording sent 35: these 33, plus two exploratory ones
that found the Minecraft Dungeons DLC product ids, which no test replays.

## Re-recording

From `images/game-library`, in **one** shell invocation, so the credentials live only in that process's
environment. Never echo them, and never put them on a command line.

```bash
bao login -method=kubernetes role=toolbox jwt=$(cat /var/run/secrets/kubernetes.io/serviceaccount/token) >/dev/null
export IGDB_ID=$(bao kv get -field=IGDB_CLIENT_ID secret/apps/tools/romm) \
       IGDB_SECRET=$(bao kv get -field=IGDB_CLIENT_SECRET secret/apps/tools/romm)
uv run --extra test python tests/fixtures/igdb/record.py
```

- **Budget:** `--budget` (default 100) caps the IGDB requests. The run is refused, and nothing is written,
  when it is spent or any request fails. IGDB allows 4 requests a second and the credentials are shared with
  another service, so keep a recording near the 33 it needs. Each run also mints one Twitch token.
- **Output:** the four JSON files here are overwritten, sorted, in the format above. The script prints the
  number of requests sent.
- **Leak check:** the script ends by scanning the files it wrote for both credential values (taken from the
  environment) and for `access_token`, `bearer` and `client-id`. It prints only `clean` or `LEAK` and exits
  non-zero on a leak. Before committing, also run `uv run --extra test pytest -q tests/test_real_matches.py`.
  `test_the_recordings_hold_bodies_only` repeats the word check, and `test_every_recording_is_replayed`
  fails on an orphaned recording.
- **Offline check of the script:** `uv run --extra test python tests/fixtures/igdb/record.py --replay`
  answers from the committed files instead of the network. It writes to a temporary directory and reports
  each file as `identical` or `DIFFERENT` to the committed one.

## Rules

- Never edit a recorded body. If real data disagrees with the code, fix the code and re-record.
- Re-record when a request body changes (`GAME_FIELDS`, `SEARCH_TYPES`, the search text, the `by_external` or
  `bundle_contents` query) or when `LIBRARIES`, `RESOLVED` or `direct_requests` change. Replay matches on the
  exact body, and an unrecorded request fails the test (`ReplayingTransport.misses`).
