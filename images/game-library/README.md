# game-library

A small HTTP service that keeps a game library. Producers push per-source snapshots; the service
stores them in SQLite, tracks each source's readiness and serves a flat title list, answering 503
when a source the caller requires is not ready. The same image also carries the feed collector
(`python -m gamelib.collect`) for the two wishlist feeds and a daily Steam library collector
(`python -m gamelib.collect.steam`).

## Upstream

- **Repository**: none. This directory is the source.
- **Version**: v0.9.3

## Usage

```bash
# Service on :8080, database on a volume
docker run --rm -p 8080:8080 -v ./data:/data \
  -e GAMELIB_READ_TOKENS=... -e GAMELIB_ADMIN_TOKENS=... \
  -e GAMELIB_INGEST_TOKENS='xbox-microsoft=...,steam-wishlist+xbox-wishlist=...,steam=...' \
  ghcr.io/sharkusmanch/containers/game-library:v0.9.3

# Feed collector, once
docker run --rm --entrypoint python \
  -e GAMELIB_FEEDS_BASE=https://feeds.example.com \
  -e GAMELIB_API_URL=http://game-library:8080 \
  -e GAMELIB_COLLECT_TOKEN=... \
  ghcr.io/sharkusmanch/containers/game-library:v0.9.3 -m gamelib.collect
```

The entrypoint is `python -m gamelib`. The image runs as UID/GID 10000 and works with a read-only
root filesystem (`HOME=/tmp`, no bytecode writes): mount a writable volume at `/data` and an
emptyDir at `/tmp`. The default umask is kept, so the database files are created world-readable.
`/healthz`, `/metrics`, `/openapi.json` and `/docs` answer without a token.

## Read-only browser

The same image runs a separate browser process with `python -m gamelib.ui` on port 8081.
Port 8081 is for the authenticating gateway and the kubelet only. The same process also listens on port 8082,
which answers nothing but `GET /healthz` (any other path is 404, any other method 405), in HTTP/1.1
with one request per connection: point uptime probes at 8082, never at 8081.
Set `GAMELIB_UI_API_URL` to the internal HTTP(S) origin of the library API and
`GAMELIB_UI_READ_TOKEN` to a dedicated read-scoped credential. The browser controller owns no
database volume. Its ingress enforces admin sign-in on `/ui` and `/ui/`. The public favicon
is a static asset. Keep the existing machine API on its bearer-authenticated service.

Opening the library hostname takes browsers to `/ui/`. The page reads game search results, individual game details and source states through
three same-origin GET routes. The process adds the library credential when it calls the internal
API. `GET /healthz` on port 8082 asks the browser process for its own `/healthz` and answers `200` `{"status":"ok"}` or `503` `{"status":"unavailable"}`; the kubelet probes keep using `/healthz` on 8081. Platform badges use bundled [Simple Icons 11.15.0](https://github.com/simple-icons/simple-icons/tree/11.15.0) artwork.

## Environment Variables

Service (`python -m gamelib`):

| Variable | Required | Description |
|----------|----------|-------------|
| `GAMELIB_DB` | No | SQLite file (default `/data/library.sqlite`) |
| `GAMELIB_PORT` | No | Listen port (default `8080`) |
| `GAMELIB_SOURCES` | No | Comma-separated enabled sources (default all known sources); others answer 404 and their stored rows are not served |
| `GAMELIB_READ_TOKENS` | No | Comma-separated bearer tokens that may read |
| `GAMELIB_ADMIN_TOKENS` | No | Tokens that may list sources and set overrides (admin does not ingest) |
| `GAMELIB_INGEST_TOKENS` | No | `source+source=token,...`: which token may ingest which source |
| `GAMELIB_MAX_BODY_BYTES` | No | Larger request bodies are refused with 413 (default `2097152`, 2 MiB) |
| `GAMELIB_IGDB_CLIENT_ID` | No | Twitch client id for IGDB. Set both IGDB variables or neither; one alone stops start-up |
| `GAMELIB_IGDB_CLIENT_SECRET` | No | Twitch client secret for IGDB |
| `GAMELIB_RESOLVER` | No | Run the background resolver: `1`/`0`, `true`/`false`, `yes`/`no`, `on`/`off` (any case). Default on when the IGDB credentials are set; on without them, or any other value, stops start-up |
| `GAMELIB_LOG_LEVEL` | No | Level of the service's own log lines on stderr (default `INFO`: start-up, and one line per resolver pass with its counts; never titles or credentials). uvicorn's lines keep their own level. An unknown level stops start-up |

A scope with no tokens is unusable. The `/v1/` endpoints need `Authorization: Bearer <token>`. Tokens and the
IGDB credentials never appear in the settings' `repr`, in logs or in error text.

With the resolver on, a background thread resolves new and changed entries to IGDB games (at most 2 requests
a second, shared with review imports; responses cached in SQLite for 30 days) from start-up until shutdown. Without credentials the
service works as before: every entry stays on its own provisional game, still matched by its own title.

Feed collector (`python -m gamelib.collect`):

| Variable | Required | Description |
|----------|----------|-------------|
| `GAMELIB_FEEDS_BASE` | Yes | `http://` or `https://` URL the two feed folders are served under; a feed redirect is followed only to the same scheme, host and port |
| `GAMELIB_API_URL` | Yes | `http://` or `https://` base URL of the service |
| `GAMELIB_COLLECT_TOKEN` | Yes | Ingest token for `steam-wishlist` and `xbox-wishlist` |
| `GAMELIB_SOURCES` | No | The service's setting of the same name: a wishlist feed whose source is not listed is neither read nor delivered (default: both feeds). An unknown source name is a settings error |

Steam library collector (`python -m gamelib.collect.steam`):

| Variable | Description |
|----------|-------------|
| `GAMELIB_STEAM_API_KEY` | Steam Web API key |
| `GAMELIB_STEAM_ID` | Steam account ID |
| `GAMELIB_API_URL` | `http://` or `https://` base URL of Game Library |
| `GAMELIB_COLLECT_TOKEN` | Ingest token for `steam` only |

The collector reads the Steam Web API once per run and uses its `game_count` as completeness proof.
It includes owned and played free games as returned by Steam. Family-shared games are outside its coverage.
If Steam omits the inventory, the collector reports failure and retains the previous entries. An empty
complete snapshot cannot remove a previously nonempty library without confirmation.

Exit status 0 means the service acknowledged the delivery or returned a recognized conflict, including
a held shrink. Exit 1 means delivery failed or the service's response was unexpected. Exit 2 means
a required setting was missing. A reported upstream failure still makes the source unready.

## Volumes

| Path | Description |
|------|-------------|
| `/data` | SQLite database (`library.sqlite` and its WAL files) |

## Endpoints

| Method and path | Scope | Purpose |
|---|---|---|
| `GET /healthz` | none | Liveness |
| `GET /metrics` | none | Prometheus metrics |
| `PUT /v1/sources/{id}/snapshot` | ingest (that source) | Deliver a snapshot |
| `POST /v1/sources/{id}/attempts` | ingest (that source) | Report a failed attempt: `{"attempt_at", "outcome": "failed", "stage", "reason"}`; returns `{"applied": bool}` |
| `GET /v1/collection/xbox` | read | One consistent snapshot of confirmed Xbox console copies for the Deku collection writer. See **Changes in 0.4.0** and **Changes in 0.9.0**. |
| `GET /v1/sources` | read or admin | Source states; each carries `mode` and `snapshot` (see **Dated and unconfirmed evidence**) |
| `GET /v1/titles` | read | Title rows (`title`, `source`, `game_id`, `platforms`, `snapshot_only`). Query: `list` (`library`, `wishlist`; default both), `status` (default `owned`; also `subscription`, `no_longer_have`, `unconfirmed`), `exclude_format` (any format), `require` (sources) |
| `PUT /v1/entries/{id}/{key}/title` | admin | `{"title": "..."}`; an empty string clears the override |
| `PUT /v1/entries/{id}/{key}/ignore` | admin | `{"ignored": true}` |
| `POST /v1/manual` | admin | Record one new copy or one correction. Returns the manual record ID |
| `PATCH /v1/manual/{id}` | admin | Edit a manual record using its ID |
| `DELETE /v1/manual/{id}` | admin | Remove a manual record |
| `POST /v1/aliases` | admin | Attach a title spelling to a resolved game or pinned local identity |
| `GET /v1/match?title=&require=&kind=` | read | Is this title mine? See **Matching** |
| `POST /v1/match` | read | `{"titles": [...], "aliases": {"<title>": [...]}, "require": [...], "kind": [...]}`: up to 50 titles and 50 extra spellings; `{"generated_at", "results": [...]}` in the order given. Measured on the real library (~3,200 held games): ~0.7 s per title on a full core (35.5 s for 50 titles), ~1.5 s per title at a 500m CPU limit, so a full batch can exceed the gateway timeout. 98% of that is `difflib` scoring in `rules.match_title` against every indexed title. Send at most ~10 titles per request until that is optimised |
| `GET /v1/games?q=&list=&wishlist_store=&owned=&status=&platform=&format=&kind=&limit=&offset=` | read | Games an active entry attaches to, by name: `{"total", "limit", "offset", "games": [{"id", "igdb_id", "name", "verdict", "in_library", "in_wishlist", "snapshot_only", "snapshot_as_of", "match_state", "platforms", "observed_platforms", "wishlist_sources"}]}` |
| `GET /v1/games/{id}` | read | One game: `game` (`id`, `igdb_id`, `name`, `game_type`, `release_year`, `match_state`), `verdict`, `in_library`, `in_wishlist`, `in_library_or_wishlist`, `snapshot_only`, `snapshot_as_of`, `owned`, `wishlisted`, `related`, `aliases`, `relations`; 404 for an unknown id, a stub or a provisional game no entry holds |
| `GET /v1/review?source=&limit=&offset=` | read | The review list: `{"total", "limit", "offset", "entries": [{"source", "key", "title", "state", "method", "confidence", "rule", "candidates"}]}`; each candidate is `{"game_id", "name", "confidence", "rule", "igdb_id", "game_type", "release_year"}` (a candidate that became a stub is left out) |
| `POST /v1/review/{id}/{key}` | admin | Settle one entry; see **Review** |

Each `/v1/titles` parameter may be repeated and may hold a comma-separated list (`require=a&require=b` is `require=a,b`); values are case-sensitive. An unknown value, a `list` or `status` with no value, a `require` naming an unknown or disabled source, or any other query parameter answers 400 `{"error", "message"}`, so a misspelt gate never passes silently.

`GET /v1/titles?require=a,b` returns 503 `{"error": "sources_not_ready", "not_ready": [{"id", "state", "reason"}], "generated_at"}` if any required source is not `ok`. Without `require` it never answers 503. Source states, in precedence: `never_imported`, `failed`, `held`, `partial`, `titles_pending`, `stale`, `ok`. A scheduled source is `stale` when its accepted generation is more than twice its expected interval older than the clock.

## Matching

`/v1/match` answers from the local index only and never calls IGDB. The index holds the games active
entries of the enabled sources attach to (an entry resolved to an IGDB game, or an unresolved one on its own
provisional game), the game children of owned or wishlisted bundles, and each such game's IGDB edition family
(so an edition can be told from its base game). `kind=dlc` adds DLC-type games and DLC-only bundles; the
default `kind=game` leaves them out, as it leaves apps and demos. The title rules are the spec's (exact alias,
acronym, edition subset, scored, with the sequel-number, year and distinct-release gates); a rule that reaches
two different games is `uncertain`, with one exception: when the tie is exactly an entry still in review and an
IGDB game another entry is resolved to, and the review entry's title is an exact alias of that game, the
resolved game wins, provided the review entry's own hit is not capped (a year only the query gives, as
"DOOM (2016)" against an unresolved "Doom"). The review entry's copies and wishlist entries are then listed
with it, marked `via_review` (its provisional game's id), and the top-level `via_review` is true, but only
when they change neither the verdict nor `in_library`/`in_wishlist`. If they would (the review entry may be
another game of that title), the answer is `uncertain` with both games among the candidates.

```json
{"query": "AC IV: Black Flag", "verdict": "owned", "in_library": true, "in_wishlist": false,
 "in_library_or_wishlist": true, "edition_owned": false, "via_review": false,
 "snapshot_only": true, "snapshot_as_of": "2026-12-01T01:07:32.000000Z", "confidence": 0.88, "rule": "acronym",
 "game": {"id": 412, "igdb_id": 1970, "name": "Assassin's Creed IV Black Flag"},
 "owned": [{"platforms": ["xbox-one"], "platform_basis": "observed", "storefront": "microsoft-store",
            "format": "digital", "status": "owned", "status_detail": "Owned", "evidence": null,
            "source": "xbox-ta", "acquired_at": null, "via_bundle": null, "via_edition": null,
            "via_review": null, "snapshot": true, "as_of": "2026-12-01T01:07:32.000000Z"}],
 "wishlisted": [], "related": [],
 "candidates": [{"game_id": 412, "name": "...", "confidence": 0.88, "rule": "acronym", "igdb_id": 1970,
                 "game_type": "main_game", "release_year": 2013, "verdict": "owned", "in_library": true,
                 "in_wishlist": false, "snapshot_only": true}],
 "sources": [{"id": "xbox-ta", "list": "library", "state": "ok", "data_at": "...", "mode": "manual",
              "snapshot": true}],
 "not_ready_sources": [], "generated_at": "..."}
```

- `verdict`: `uncertain` or `none` without a match (then nothing is owned and the membership flags are
  false); with a match the strongest of `owned`, `subscription`, `wishlisted`, `unconfirmed`,
  `no_longer_have`, else `none`. `in_library` (an `owned` copy) and `in_wishlist` are computed from the copies,
  not from the verdict.
- Editions fold upwards only. A match counts the matched game's own copies and wishlist entries and those of
  its editions (games IGDB records with it as `version_parent`): owning the Game of the Year edition answers
  `owned` for the base game. The base and sibling editions of the matched game are listed too, with
  `via_edition` (that game's id), but count for nothing: owning the base game answers `none` for its Complete
  Edition, with `edition_owned: true` ("you own another edition"). `edition_owned` is true whenever a listed
  `via_edition` copy is owned. A DLC and its base never fold. When the match comes from the edition-subset
  rule and the query names an edition word the matched game's own title lacks ("The Witcher 3: Wild Hunt -
  Complete Edition" reaching the base game, because no Complete Edition is held), no copy counts: every copy
  is listed with `via_edition` and the answer is `none` with `edition_owned`. A copy derived from a bundle carries `via_bundle`.
- `related`: games linked as remaster, remake or port, and games the query reached only through a
  distinct-release word (`"relation": "distinct_release"`: "Assassin's Creed Rogue" against a library holding
  only the remaster). Never owned.
- `candidates`: up to five games per spelling, best first, each with the rule that reached it, the game's
  `igdb_id`, `game_type` and `release_year`, and its own `verdict`, `in_library`, `in_wishlist` and
  `snapshot_only`, exactly as `GET /v1/games/{id}` reports them. On `uncertain` they tell same-named games
  apart; the top-level verdict and flags stay `uncertain`, `in_library: false`.
- `not_ready_sources` names every enabled source that is not `ok`: a `none` from an incomplete library is
  "don't know yet". `require` works as for `/v1/titles` (400 for an unknown source, 503 when one is not ready).
- POST `aliases` are extra spellings tried for that title only. Matches that agree (one game, or one IGDB
  identity) give the one reached by the strongest rule (exact-alias, acronym, edition-subset, scored), then
  the most confident; matches of different games give `uncertain` with rule
  `aliases-disagree` and every candidate; with no match, `uncertain` wins over `none`.

`GET /v1/games`: `q` matches a substring of the normalised name or of any alias; `list` keeps games with a copy
(`library`) or a wishlist entry (`wishlist`); `status`, `platform` (any platform slug, e.g. `xbox-one`) and
`format` (as in `/v1/titles`) keep games with one copy that meets all three (any of the values given for
each); `limit` 1-500 (default 50), `offset` from 0. Every parameter is checked as for `/v1/titles` (400 on anything unknown).

Use `wishlist_store=xbox` or `wishlist_store=steam` to select games on that store’s wishlist.
A game on both lists matches either store. `owned=true` selects games with at least one
recorded owned copy on any platform. `owned=false` includes games with subscription-only
access or no recorded ownership. Both filters apply before the count and pagination.

Each game lists platforms for copies with its displayed verdict. `platforms` contains licensed
platforms. `observed_platforms` contains platforms seen in play records without a corresponding
platform license in those copies. Wishlist-only games return two empty platform arrays.
`wishlist_sources` lists the distinct enabled wishlist feeds for that game, including membership
through a wishlisted bundle, regardless of the displayed verdict.

Each copy in the game detail includes its effective `source_title`, preserving any edition wording
recorded by that source or its title override. A copy inherited from a bundle keeps the bundle's
product title and `via_bundle` ID. An untitled source entry leaves `source_title` empty.

## Review

The review list holds active entries the resolver left `needs_review` (candidates kept) or `local` (IGDB
had no fitting game) that nobody has decided yet. `POST /v1/review/{source}/{key}` takes exactly one of:

| Body | Effect |
|---|---|
| `{"game_id": n}` | The entry is local game `n` (a real game: not a stub, not a provisional game no entry holds). Another entry's provisional game is allowed once that entry is pinned `keep_local` (two entries of a game IGDB lacks become one game), else 409 `not_this_entrys_local_game`; the entry's own is the same as `keep_local` |
| `{"igdb_id": n}` | Fetches IGDB game `n` (and a bundle's contents), stores it, then as `game_id`. 502 when IGDB fails or has no named record (nothing is pinned); 503 without IGDB credentials |
| `{"keep_local": true}` | The entry stays its own provisional game, state `local` (needs a title) |
| `{"ignore": true}` | Sets the entry's ignore override, exactly as `PUT /v1/entries/{id}/{key}/ignore`, and nothing else; `/v1/titles`, readiness and answers leave it out |

The first three pin the resolution: the resolver and later imports never change it. A pinned `local` entry that
the source retitles keeps its pin, and its provisional game takes the new title, so `/v1/match` finds it under
it. An ignore leaves the resolution as it was, so lifting the override (`PUT .../ignore` with `false`) brings
the entry back as it stood. The answer is `{"source", "key", "state", "pinned", "game"}`. 404 for an unknown
source, entry or game; 409 `entry_ignored` for a pin or `keep_local` on an entry with an active ignore override
(lift it first; nothing is written and IGDB is not asked); 422 for any other body.

## Manual copies and aliases

Submit one record at a time using the admin token. Example bodies for `POST /v1/manual`:

```json
{"title":"Example Game","format":"disc","platforms":["ps5"],"storefront":"retail","status":"owned"}
```

```json
{"copy_id":"xbox-ta/123#disc","status":"no_longer_have"}
```

A new copy requires `title` and `format`. The defaults are `status=owned`, `storefront=other`, and an empty
platform list. Manual platform values are recorded as observed. `status_detail` and `acquired_at`
(YYYY-MM-DD) accept null to clear the value. Get an imported
copy's exact `copy_id` from the game's answer. A correction applies to that copy alone. The
source may refresh its fields without clearing the correction. Answers expose the stable `copy_id`
and the `manual_id` when a manual record applies. If the source stops reporting
that copy, the correction appears in the review list as `lapsed_correction` and applies again
if the same copy ID returns.

Use the returned manual record `id` for PATCH or DELETE. PATCH edits only the given fields.
Deleting a correction restores the original copy's values. The manual source is ready when
empty and has no refresh deadline.

`POST /v1/aliases` accepts `{"game_id":123,"alias":"Alternate Name"}`. Adding the same
normalized alias to the same game again is harmless. An unresolved provisional game must be
resolved or pinned as local before it can receive an alias.

## Metrics

Besides the per-source readiness series: `game_library_resolution_entries{source,state}` (present entries by
resolution state: `pending`, `resolved`, `needs_review`, `local`, `ignored`; an entry with an active ignore
override counts as `ignored`), `game_library_resolution_overdue{source}` (present, not ignored entries the
resolver has let slip: no resolution row, or `pending` with no wait set or a wait that ended more than an hour
ago; an untitled entry waiting out its daily retry is not overdue. With the resolver off every new entry
counts, so alert on it only where the resolver runs), `game_library_review_pending`
(the review list's length), `game_library_igdb_requests_total{outcome}` (`ok`, `cached`, `error`; counted
since start-up) and `game_library_igdb_last_success_timestamp_seconds` (0 until IGDB first answers). Every
series is exported from start-up.

## Dated and unconfirmed evidence

`xbox-ta` is a one-time TrueAchievements import that is never refreshed: its subscription access, discs and
"no longer have" records describe its `data_at`, not today. It is the only snapshot source. `manual` is not
a snapshot: its records are the owner's word. Verdicts are never downgraded for age; these fields say how
dated they are.

- Source objects (`/v1/sources`, and `sources` in `/v1/titles` and `/v1/match`): `mode` (`push`, `pull` or
  `manual`) and `snapshot` (bool). `data_at` is unchanged.
- Copies (`owned[]`) and wishlist entries (`wishlisted[]`) in `/v1/match` and `/v1/games/{id}`: `snapshot`
  (from their source) and `as_of` (that source's `data_at`, or null when it has none). A copy whose manual
  correction sets its `status` has `snapshot: false` and `as_of: null` (the status is the owner's word, and
  corrections record no time); a correction of other fields only leaves the source's values.
- Answers (each `/v1/match` result, `/v1/games/{id}`, each `/v1/games` summary): `snapshot_only` is true when
  the verdict is `owned`, `subscription`, `unconfirmed` or `no_longer_have` and every counting copy with that
  status comes from a snapshot source; `snapshot_as_of` is then that source's `data_at`, else null. Never
  true for `wishlisted`, `none` or `uncertain`. A copy derived from a seed bundle is seed evidence.
- `/v1/titles` rows: `snapshot_only`, the same rule over the copies merged into the row (always false for a
  wishlist row).
- `match_state` on `/v1/games` summaries and the detail's `game`: `resolved` (an IGDB game), `local_pinned`
  (a provisional game settled `keep_local`, or one another entry is pinned onto), or the unsettled
  provisional game's own resolution state: `local`, `needs_review` or `pending`. The browser marks these
  last three "Match unconfirmed": the title may be a different game.

## Changes in 0.9.3

- The feed collector reads `GAMELIB_SOURCES` and skips a wishlist feed whose source is disabled, so turning a
  source off (as `xbox-wishlist` was when the Xbox wishlist was retired) no longer makes it exit 1 on the
  service's 404.

## Changes in 0.9.2

- The health listener on port 8082 answers in HTTP/1.1 and closes the connection after every reply,
  because uptime probers reject HTTP/1.0 status lines. 0.9.2 supersedes 0.9.1.

## Changes in 0.9.1

- The browser process also listens on port 8082, which answers only `GET /healthz` (relayed to the
  browser's own `/healthz`): point uptime probes there. Port 8081 is for the authenticating gateway and the kubelet only.
- `GAMELIB_MAX_BODY_BYTES` defaults to 2 MiB (`2097152`) instead of 16 MiB.
- Error paths: a lone surrogate in a failure report or title override answers 422 instead of 500; a
  `GAMELIB_INGEST_TOKENS` entry naming no source stops start-up; the collectors exit 2 on a feeds or API
  URL without an `http(s)` scheme, and follow a feed redirect only to the same scheme, host and port.
  No answer for valid input changes.

## Changes in 0.9.0

- Snapshot sources and dated evidence, candidate answers on `/v1/match`, and `match_state` on `/v1/games`;
  see **Dated and unconfirmed evidence**. All additive: no verdict, match or row changes.
- `/v1/collection/xbox` rows gain `release_year`: IGDB's first release year of the game on any platform
  (not its Xbox release year), or null when IGDB has none or the game is a kept-local game. Row count and
  every other field are unchanged.
- The browser shows "Match unconfirmed", an "as of" date on snapshot-only answers, the owned count beside
  the Library total, and "Session expired — reload to sign in" when the sign-in proxy redirects a request.
- The API no longer redirects a trailing slash (`/metrics/` answered 307 to a plain-http URL); such paths
  answer 404.
- `/v1/collection/xbox` requires the `manual` source: with `manual` disabled through `GAMELIB_SOURCES` it
  answers 503 (`manual` `never_imported`) permanently. Keep `manual` enabled wherever the export is read.

## Changes in 0.4.0

`GET /v1/collection/xbox` returns `{count, rows}`. Each distinct row contains
`game_id`, `title`, Xbox console `platforms`, `format`, and optional `ta_id` and
`released` (YYYY-MM-DD) from an unambiguous matching seed identity. The endpoint returns
503 when Microsoft ownership, manual corrections, or the enabled Xbox seed is unready.
An active owned Microsoft or manual copy, or a copy explicitly corrected to owned, must
support each row. It includes resolved games, deliberately kept local games, and the directly held bundle product. Each row identifies one console generation.
Product titles retain edition qualifiers. Platform-neutral bundle links grant no export rows.
Microsoft compatibility listings for legacy or conflicting releases require an explicit
manual platform correction before export.
Read access requires the standard Game Library read credential.

## Changes in 0.3.0

- Collect Steam ownership daily and resolve entries by Steam app ID.
- Record manual copies, apply per-copy corrections, and add manual title aliases with the admin token.
- Schema v3 adds manual corrections. To return to 0.2.x, use a schema-v2 backup.

## Changes in 0.2.0

- Entries are resolved to IGDB games; `/v1/match`, `/v1/games` and the review list are new.
- At start-up every present entry without a resolution (stored by 0.1.x, before the upgrade or after a
  rollback) is marked pending on its own provisional game, so `/v1/match` finds it at once, resolver or not.
- `/v1/titles` rows carry the entry's `game_id`. The same title may now appear twice: an entry resolved to an
  IGDB game and another not resolved yet are different identities, with the platforms split between the
  rows. An entry resolved by id to DLC (or to a bundle of DLC only) drops out of the default rows.
- A bundle entry resolved to an IGDB bundle adds a row for each game it contains, under that game's own name
  and id, in the bundle entry's list (a wishlisted collection lists its games as wishlisted); DLC in the
  bundle adds none.

## Known matching limitations

- "Call of Duty: Modern Warfare 2" (2009) and "Call of Duty: Modern Warfare II" (2022) are one title to the
  rules (roman and arabic numerals are equal). With both games among the candidates the numeral style picks
  the right one; with only one of them, either spelling matches it.
- A tier word followed by "Edition" or "Bundle" folds into the plain title: "Pokémon Gold Edition" reads as
  "Pokémon" and "Mario Kart 8 Deluxe Bundle" as "Mario Kart 8".
- Classic titles that IGDB also lists as same-named ports or fan games ("Final Fantasy VII", "Final Fantasy
  VIII") go to review rather than resolving by title; the review candidates' `igdb_id`, `game_type` and
  `release_year` tell them apart.
- A title held by two sources answers `uncertain` until the resolver reaches both entries (each sits on its
  own provisional game until then).
- Edition words the rules peel ("Ultimate", "Royal", ...) fold within a linked edition family: "Super Smash
  Bros." matches a held "Super Smash Bros. Ultimate" family when no plain "Super Smash Bros." is held.
- While an edition family's base game is still a stub, the base title matches one of the editions by IGDB
  id order: owning the Complete Edition and wishlisting the Game of the Year Edition answers `owned` or
  `wishlisted` depending on which IGDB numbered first (`edition_owned` flags the other).

## Sources and entry contract

Each entry is `{"key", "title", "kind", "fields"}`; `key` is a unique non-empty string, `fields` an object. Whitespace-only titles are stored as empty (an untitled entry holds the source in `titles_pending` until a title arrives or the entry is ignored). `kind` is lower-cased; an entry delivered without one (absent, null or blank) is `game` on first sight and otherwise keeps its stored kind; only `game` entries are listed. Fields the mapping reads must have the documented JSON type (strings, or lists of strings for `platforms` and `gens`; null is allowed): anything else, a bare string included, makes the snapshot invalid.

| Source | List | Interval | Proof | Copies derived from `fields` |
|---|---|---|---|---|
| `xbox-ta` | library | Manual seed | `{"proof": "count", "expected": N}` | `platform` (comma list of TA slugs or TA display names, both accepted: `xbox-series-x-s` and `Xbox Series X\|S` become `xbox-series`, `Xbox 360` becomes `xbox-360`), `ownership`, `media` (`Disc`, `Digital`, `Disc-to-Digital`, `Disc & Digital` gives two copies), `released` |
| `xbox-microsoft` | library | 24 h | `{"proof": "pagination", "chains": [{"name", "exhausted"}], "inputs": N, "accounted": N}`; chains `licences` and `orders` must be exhausted | `platforms`, `gens`, `evidence` (`paid` or `claim` is owned), `acquired`; always a digital copy |
| `xbox-wishlist` | wishlist | 15 min | `count` | none (title only) |
| `steam` | library | 24 h | `{"proof": "count", "expected": N}` from Steam's `game_count` | An owned digital Windows copy keyed by Steam app ID |
| `manual` | library | On demand | Admin records | A copy entered by hand or a correction to one existing copy |
| `steam-wishlist` | wishlist | 15 min | `{"proof": "ids", "expected": N}` | none (title only) |

The TrueAchievements seed preserves the collection as of its original `data_at`. Disc and subscription records describe that date. Microsoft Store and Steam ownership refresh on a schedule. A complete manual source remains ready as it ages.

TrueAchievements ownership mapping (the label is trimmed first): `Owned`, `Loaned out`, `Looking to trade/sell` are `owned`; `Games with Gold` is `owned` on Xbox 360 and `subscription` otherwise; anything with "Game Pass", plus `EA Play`, `Ubisoft+`, `Renting`, is `subscription`; `No longer have` is `no_longer_have`; everything else is `unconfirmed`. A copy is identified as `<source>/<key>#<format>`; formats are `digital`, `disc`, `disc-to-digital`, `cartridge`, `rom`, `unknown`.

## Snapshot payload and refusals

```json
{"generation": "2026-12-03T10:00:00Z", "attempt_at": "2026-12-03T10:00:00Z",
 "completeness": {"proof": "count", "expected": 1}, "force": false,
 "entries": [{"key": "1", "title": "Halo Infinite", "kind": "game", "fields": {}}]}
```

Timestamps are UTC with a trailing `Z`. `generation` is the upstream data's time; `attempt_at` is when the producer ran. A `generation` or `attempt_at` more than 300 s ahead of the server clock is refused as invalid (422) and changes nothing; the same applies to a failure report's `attempt_at`. A snapshot whose proof does not match is accepted as incomplete (`partial`); an incomplete snapshot never removes entries. Success is `200 {"outcome": "applied" | "noop", "complete", "added", "updated", "removed"}`.

Refusals are HTTP 409 `{"error": <code>, "message"}`:

| Code | Meaning |
|---|---|
| `older_generation` | A newer generation is already accepted |
| `generation_conflict` | Same generation as the accepted one, different content |
| `stale_success` | Same data re-delivered under a new `attempt_at` |
| `held_shrink` | Complete generation would remove more than 20% of active entries and more than 10; source goes `held` |
| `held_empty` | Complete zero-entry generation for a source with active entries; source goes `held` |

A held generation is applied by re-sending it with `"force": true`; an applied generation at or after the held one clears the hold, an older one does not. Malformed bodies are 422 `{"error": "invalid"}`, including any body nested more than 32 levels deep; wrong scope 403; unknown or disabled source 404; oversized body 413.

## Feed collector

`python -m gamelib.collect` reads the two wishlist feeds the calendar tools publish (`steam-wishlist-calendar/` and `xbox-wishlist-calendar/` under one base URL) and delivers them to the service: a snapshot to `PUT /v1/sources/{id}/snapshot`, or a failure report to `POST /v1/sources/{id}/attempts` when the files cannot be used. Each source is handled independently. Per source it reads status, then metadata, then the list; if the files do not belong together it waits 2 s and reads again, three reads in all, then reports `feed kept changing`. It uses only the standard library, sends no credentials to the feed server, and prints one line per source (never the token or a response body). Its settings are in **Environment Variables** above.

Exit codes: `0` when every request got an answer the service chose (200, or a 409 `older_generation`, `stale_success`, `generation_conflict`, `held_empty`, `held_shrink`); `1` when the service could not be reached or answered anything else for any source; `2` when a variable is missing.

## Development

```
uv run --extra test pytest -q          # tests
GAMELIB_DB=./library.sqlite GAMELIB_READ_TOKENS=r GAMELIB_ADMIN_TOKENS=a \
  GAMELIB_INGEST_TOKENS='xbox-ta+xbox-microsoft=x,steam-wishlist+xbox-wishlist=f' \
  uv run python -m gamelib             # server on :8080
```

The acceptance cases are exercised end to end in `tests/test_contract.py`; findings left for later
are in `docs/deferred-findings.md`. `.ci-test` runs the suite on the Dockerfile's own Python image
in CI, then builds the image and smoke-starts it, before anything is pushed. Runtime dependencies
are installed from the committed `uv.lock`, so refresh it (`uv lock`) when `pyproject.toml`
changes. Bump `GAME_LIBRARY_VERSION` in the `Dockerfile` (and `version` in `pyproject.toml`) for
every change that should ship.

## Modifications from Upstream

- None. Original code.
