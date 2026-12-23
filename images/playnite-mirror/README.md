# playnite-mirror

A small HTTP service that mirrors Playnite game metadata and state between the household's Playnite
hosts. Hosts push operations (one changed field of one game, idempotent by `op_id`), each field
keeps a revision so sequential edits fast-forward and only concurrent ones are decided by time,
subscribers pull a change feed, and image blobs are stored by hash with renditions per host
profile.

## Upstream

- **Repository**: none. This directory is the source.
- **Version**: v0.1.0

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MIRROR_TOKENS` | required | `host:scope+scope=token,...`; scopes are `publish`, `state`, `read`. A host with `publish` has role `publisher`, otherwise `subscriber`. |
| `MIRROR_PROFILES` | `{}` | JSON object of per-host image rendition profiles |
| `MIRROR_LOCAL_TAGS` | built-in list | JSON list of tag globs that stay local to each host |
| `MIRROR_LOCAL_FEATURES` | `[]` | JSON list of feature globs that stay local |
| `MIRROR_LOCAL_CATEGORIES` | `[]` | JSON list of category globs that are never synced |
| `MIRROR_KEYED_PLUGINS` | built-in list | JSON list of library plugin ids whose games are synced; others get `scope` |
| `MIRROR_KEY_ALLOWLIST` | unset | JSON list of game keys; when set, only these are written and served |
| `MIRROR_DB` | `/data/mirror.sqlite` | database path |
| `MIRROR_BLOBS` | `/data/blobs` | blob directory |
| `MIRROR_CACHE` | `/cache` | rendition cache |
| `MIRROR_PORT` | `8080` | listen port |

Authentication is `Authorization: Bearer <token>`: 401 for a missing or unknown token, 403 when the
token lacks the scope a route requires. Routes use `mirror.auth.require(scope)`, which reads the
`Config` from `app.state.config`.

## Container

The entrypoint is `python -m mirror`. The image runs as UID/GID 10000 and works with a read-only
root filesystem (`HOME=/tmp`, no bytecode writes): mount writable volumes at `/data` and `/cache`
and an emptyDir at `/tmp`.

`.ci-test` runs the suite, builds the image and starts it read-only with tmpfs mounts. Until the
application factory lands, the smoke run checks imports, token parsing and writable mounts; it
gains the `/healthz` probe with the API.

## Development

```bash
uv run --extra test pytest -q
```
