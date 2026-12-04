# game-library

A small HTTP service that keeps a game library. Producers push per-source snapshots; the service
stores them in SQLite, tracks each source's readiness and serves a flat title list, answering 503
when a source the caller requires is not ready. The same image also carries the feed collector
(`python -m gamelib.collect`), run on a schedule to deliver the two wishlist feeds.

## Upstream

- **Repository**: none. This directory is the source.
- **Version**: v0.1.0

## Usage

```bash
# Service on :8080, database on a volume
docker run --rm -p 8080:8080 -v ./data:/data \
  -e GAMELIB_READ_TOKENS=... -e GAMELIB_ADMIN_TOKENS=... \
  -e GAMELIB_INGEST_TOKENS='xbox-ta+xbox-microsoft=...,steam-wishlist+xbox-wishlist=...' \
  ghcr.io/sharkusmanch/containers/game-library:v0.1.0

# Feed collector, once
docker run --rm --entrypoint python \
  -e GAMELIB_FEEDS_BASE=https://feeds.example.com \
  -e GAMELIB_API_URL=http://game-library:8080 \
  -e GAMELIB_COLLECT_TOKEN=... \
  ghcr.io/sharkusmanch/containers/game-library:v0.1.0 -m gamelib.collect
```

The entrypoint is `python -m gamelib`. The image runs as UID/GID 10000 and works with a read-only
root filesystem (`HOME=/tmp`, no bytecode writes): mount a writable volume at `/data` and an
emptyDir at `/tmp`. The default umask is kept, so the database files are created world-readable.
`/healthz`, `/metrics`, `/openapi.json` and `/docs` answer without a token.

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
| `GAMELIB_MAX_BODY_BYTES` | No | Larger request bodies are refused with 413 (default `16777216`) |

A scope with no tokens is unusable. The `/v1/` endpoints need `Authorization: Bearer <token>`.

Feed collector (`python -m gamelib.collect`):

| Variable | Required | Description |
|----------|----------|-------------|
| `GAMELIB_FEEDS_BASE` | Yes | URL the two feed folders are served under |
| `GAMELIB_API_URL` | Yes | Base URL of the service |
| `GAMELIB_COLLECT_TOKEN` | Yes | Ingest token for `steam-wishlist` and `xbox-wishlist` |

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
| `GET /v1/sources` | read or admin | Source states |
| `GET /v1/titles` | read | Title rows. Query: `list` (`library`, `wishlist`; default both), `status` (default `owned`; also `subscription`, `no_longer_have`, `unconfirmed`), `exclude_format` (any format), `require` (sources) |
| `PUT /v1/entries/{id}/{key}/title` | admin | `{"title": "..."}`; an empty string clears the override |
| `PUT /v1/entries/{id}/{key}/ignore` | admin | `{"ignored": true}` |

Each `/v1/titles` parameter may be repeated and may hold a comma-separated list (`require=a&require=b` is `require=a,b`); values are case-sensitive. An unknown value, a `list` or `status` with no value, a `require` naming an unknown or disabled source, or any other query parameter answers 400 `{"error", "message"}`, so a misspelt gate never passes silently.

`GET /v1/titles?require=a,b` returns 503 `{"error": "sources_not_ready", "not_ready": [{"id", "state", "reason"}], "generated_at"}` if any required source is not `ok`. Without `require` it never answers 503. Source states, in precedence: `never_imported`, `failed`, `held`, `partial`, `titles_pending`, `stale`, `ok`. A source is `stale` when its accepted generation is more than twice its expected interval older than the clock.

## Sources and entry contract

Each entry is `{"key", "title", "kind", "fields"}`; `key` is a unique non-empty string, `fields` an object. Whitespace-only titles are stored as empty (an untitled entry holds the source in `titles_pending` until a title arrives or the entry is ignored). `kind` is lower-cased; an entry delivered without one (absent, null or blank) is `game` on first sight and otherwise keeps its stored kind; only `game` entries are listed. Fields the mapping reads must have the documented JSON type (strings, or lists of strings for `platforms` and `gens`; null is allowed): anything else, a bare string included, makes the snapshot invalid.

| Source | List | Interval | Proof | Copies derived from `fields` |
|---|---|---|---|---|
| `xbox-ta` | library | 24 h | `{"proof": "count", "expected": N}` | `platform` (comma list of TA slugs or TA display names, both accepted: `xbox-series-x-s` and `Xbox Series X\|S` become `xbox-series`, `Xbox 360` becomes `xbox-360`), `ownership`, `media` (`Disc`, `Digital`, `Disc-to-Digital`, `Disc & Digital` gives two copies), `released` |
| `xbox-microsoft` | library | 24 h | `{"proof": "pagination", "chains": [{"name", "exhausted"}], "inputs": N, "accounted": N}`; chains `licences` and `orders` must be exhausted | `platforms`, `gens`, `evidence` (`paid` or `claim` is owned), `acquired`; always a digital copy |
| `xbox-wishlist` | wishlist | 15 min | `count` | none (title only) |
| `steam-wishlist` | wishlist | 15 min | `{"proof": "ids", "expected": N}` | none (title only) |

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
