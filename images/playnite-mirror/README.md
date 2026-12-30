# playnite-mirror

A small HTTP service that mirrors Playnite game metadata and state between the household's Playnite
hosts. Hosts push operations (one changed field of one game, idempotent by `op_id`), each field
keeps a revision so sequential edits fast-forward and only concurrent ones are decided by time,
subscribers pull a change feed, and image blobs are stored by hash with renditions per host
profile. It is reached at `https://playnite-mirror.<domain>`.

## Upstream

- **Repository**: none. This directory is the source.
- **Version**: v0.1.3

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MIRROR_TOKENS` | required | `host:scope+scope=token,...`; scopes are `publish`, `state`, `read`. A host with `publish` has role `publisher`, otherwise `subscriber`. |
| `MIRROR_PROFILES` | `{}` | JSON object of per-host image rendition profiles (below) |
| `MIRROR_LOCAL_TAGS` | built-in list | JSON list of tag globs that stay local to each host |
| `MIRROR_LOCAL_FEATURES` | `[]` | JSON list of feature globs that stay local |
| `MIRROR_LOCAL_CATEGORIES` | `[]` | JSON list of category globs that are never synced |
| `MIRROR_KEYED_PLUGINS` | built-in list | JSON list of library plugin ids whose games are synced; others get `scope` |
| `MIRROR_KEY_ALLOWLIST` | unset | JSON list of game keys; when set, only these are written and served |
| `MIRROR_DB` | `/data/mirror.sqlite` | database path |
| `MIRROR_BLOBS` | `/data/blobs` | blob directory |
| `MIRROR_CACHE` | `/cache` | rendition cache |
| `MIRROR_PORT` | `8080` | listen port |
| `MIRROR_LOG_LEVEL` | `INFO` | log level |

A profile maps a slot (`cover`, `background`, `icon`) to `{"fit": "WxH", "mode": ...}`:

```json
{"handheld": {"background": {"fit": "1920x1080", "mode": "contain"}}}
```

`contain` fits the whole picture inside the box at its own aspect ratio; `cover` fills the box's
shape and crops the rest. Neither upscales. A slot without a spec, and any GIF, BMP, ICO or
animation, is served as the master.

Renditions live in `MIRROR_CACHE` at `<sha>/<spec hash>`, each with a memo `<spec hash>.json`
saying what that pair serves: the rendition (its ETag and size), or the master because it already
fits, cannot be rendered, or failed to render (logged; tried again only once the memo is gone).
HEAD for the master (no slot, or a slot without a spec) answers from the blob's database row,
which also gives every answer's content type. With a memo, `HEAD ?slot=` reads only the memo and
the rendition's size. GET reads the memo, if any, and the one file it sends, and checks it: a
master must hash to its sha and a rendition to its memo's ETag. A master that does not, or
cannot be read, answers 503 with `Retry-After: 60` and is never sent; a corrupt rendition is
deleted and made again. Running out of memory while rendering also answers 503. A cache write
that fails is logged, and the answer is still served without a memo.

A warm-up thread makes the memos ahead of the hosts: at start-up, every 10 minutes and 5 s after
a push that accepted an image op, but never less than 60 s after its previous pass ended. It
renders, one at a time, every master the records hold in a slot that some profile renders,
skipping pairs that have a memo file, rests after each full decode as long as it took, even
when the cache could not be written (at most half a CPU), and logs one line per pass. At start-up, and then after a pass at most once an hour, it
deletes cache entries of specs (or renderer versions) no longer configured, partial `.tmp-*`
files older than an hour and empty directories. The cache can be deleted at any time; it is
rebuilt.

Authentication is `Authorization: Bearer <token>`: 401 for a missing or unknown token, 403 when the
token lacks the scope a route requires. Routes use `mirror.auth.require(scope)`, which reads the
`Config` from `app.state.config`.

## Endpoints without a token

`GET /healthz` and `GET /metrics`. `/metrics` is for in-cluster scraping only: do not route it
through the gateway. It carries counts, times and host ids, never game keys or values.

| Metric (`playnite_mirror_...`) | Meaning |
|---|---|
| `records`, `blob_bytes` | game records; bytes of image masters |
| `host_last_push_timestamp_seconds`, `host_last_pull_timestamp_seconds` | per host, absent until it first does |
| `host_outbox`, `host_conflicts`, `host_held` | the integers `outbox`, `conflicts` and `held` of the host's latest report |
| `host_braked` | 1 or 0 from the report's boolean `braked` |
| `host_stalled` | 1 while the report's `stalled_reason` is a non-empty string, 0 when it is null or empty |
| `ops_total{host,result}` | ops received by outcome |
| `brake_trips_total` | pushes refused by the brake; emitted for every host with a `publish` or `state` token and any host that has contacted the mirror, 0 until its first trip |
| `flapping_fields` | fields changed 6 or more times in a row, each by another host than the last, in 24 h |
| `snapshot_timestamp_seconds` | newest snapshot, 0 if there is none |
| `renditions_served_total{method,outcome}` | `GET` and `HEAD` requests for a slot with a rendition spec, by outcome: `rendition`, `master_fits`, `master_not_renderable`, `master_failed`, `unavailable` (503) |
| `rendition_warmup_last_pass_timestamp_seconds` | end of the warm-up's latest pass, 0 before the first |
| `rendition_warmup_last_pass_needed`, `_rendered`, `_failed`, `_pending`, `_missing` | that pass's counts; `pending` is needed renditions still without a memo file at its end (only the file's presence is checked, not that it is valid), `missing` those whose master file is gone (not pending; only pairs without a memo are checked, so a lost master whose pairs are memoised is not counted: do not rely on it alone to detect lost masters); absent before the first pass |
| `blob_corrupt_total` | master reads whose bytes did not hash to the blob's sha (answered 503, never sent) |
| `rendition_cache_corrupt_total` | cached renditions a GET found not to hash to their memo's ETag (deleted and rendered again) |
| `rendition_cache_deleted_total{kind}` | cache files the cleanup deleted: `stale` (a spec or renderer version no longer configured) or `partial` (a write cut short) |

A report without one of these fields has no series for it. The rendition series count this
process's work, so they start again at 0 when it restarts.

## History, brake and commands

Every op received is kept for 180 days and read at `GET /v1/history?game_key=`. A push not marked
`bulk` is refused (409 `brake`, nothing applied) when its state or category changes would take the
host past 50 games edited, or 200 games pushed, within an hour.

The database's directory also holds `snapshots/` (a consistent copy at start-up and every 6 h, the
newest two; this is what to back up and restore from) and `server.lock`.

| Command (`python -m mirror ...`) | When | Does |
|---|---|---|
| `revert --host H --since T [--until T] [--dry-run]` | service running | writes back the state and categories the host changed in that window (by receipt time), the default where there was no earlier value; prints counts |
| `snapshot` | service running | takes a snapshot now |
| `verify-snapshot FILE` | any | exit 0 if every blob it references is present and intact |
| `rotate-id` | service stopped | new `mirror_id`, after restoring a database |
| `wipe --yes` | service stopped | deletes the database, snapshots, blobs and cache |

`rotate-id` and `wipe` exit non-zero while the service holds the lock.

## Container

The entrypoint is `python -m mirror`. The image runs as UID/GID 10000 and works with a read-only
root filesystem (`HOME=/tmp`, no bytecode writes): mount writable volumes at `/data` and `/cache`
and an emptyDir at `/tmp`.

`.ci-test` runs the suite, builds the image, starts it read-only with tmpfs mounts and expects
200 from `/healthz`.

## Development

```bash
uv run --extra test pytest -q
```

## Maintenance pod

For `rotate-id`, `wipe` and restores, with the service scaled to 0. It runs as the image's user on
the service's three volumes, with the same `MIRROR_BLOBS` as the deployment, and meets the
restricted Pod Security Standard. Set the image to the deployed tag and digest, and check the
claim names with `kubectl get pvc -n games`: the database volume (`/data`), the NAS share that
holds the image masters (`/blobs`) and the rendition cache (`/cache`). Without the `/blobs` mount
and variable, `verify-snapshot` reports every master missing and `wipe` leaves them in place.

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: playnite-mirror-maintenance
  namespace: games
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  nodeSelector:
    role: worker
  securityContext:
    runAsNonRoot: true
    runAsUser: 10000
    runAsGroup: 10000
    fsGroup: 10000
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: maintenance
      image: ghcr.io/sharkusmanch/containers/playnite-mirror:v0.1.3@sha256:<digest>
      command: ["sleep", "86400"]
      env:
        - {name: MIRROR_BLOBS, value: /blobs}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      resources:
        requests: {cpu: 10m, memory: 128Mi}
        limits: {cpu: "1", memory: 512Mi}
      volumeMounts:
        - {name: data, mountPath: /data}
        - {name: blobs, mountPath: /blobs}
        - {name: cache, mountPath: /cache}
        - {name: tmp, mountPath: /tmp}
  volumes:
    - name: data
      persistentVolumeClaim:
        claimName: playnite-mirror-db
    - name: blobs
      persistentVolumeClaim:
        claimName: playnite-mirror-blobs-nfs
    - name: cache
      persistentVolumeClaim:
        claimName: playnite-mirror-cache
    - name: tmp
      emptyDir: {}
```

Every runbook below that uses it starts and ends the same way:

```bash
# stop: suspend first, so that Flux cannot scale the service back up half way through
flux suspend helmrelease playnite-mirror -n games
kubectl scale deployment playnite-mirror -n games --replicas=0
kubectl wait pod -n games -l app.kubernetes.io/name=playnite-mirror --for=delete --timeout=120s
kubectl apply -f maintenance-pod.yaml
kubectl wait pod playnite-mirror-maintenance -n games --for=condition=Ready --timeout=120s

# start again
kubectl delete pod playnite-mirror-maintenance -n games
kubectl scale deployment playnite-mirror -n games --replicas=1
flux resume helmrelease playnite-mirror -n games
```

## Runbook: restore

A restored database must get a new `mirror_id` before it serves, or hosts cannot tell that it went
back in time.

1. Suspend the HelmRelease and scale to 0, then restore the database volume from backup. The
   image masters are not in that backup: they live on the NAS share, and the deployment copies
   them off the NAS separately. If the share was lost, copy the masters back first; each file is
   named by its SHA-256, so `sha256sum` checks a copy. The snapshot check below needs them.
2. Start the maintenance pod and open a shell (`kubectl exec -it -n games
   playnite-mirror-maintenance -- sh`).
3. Check the restored snapshots, newest first. A backup can hold a snapshot that refers to an
   image uploaded after the images were copied, so do not trust the newest one blindly:

   ```sh
   ls -r /data/snapshots/mirror-*.sqlite
   python -m mirror verify-snapshot /data/snapshots/mirror-<time>.sqlite
   ```

4. Copy the newest one that passes (exit 0) over the database, drop the old write-ahead log and
   give the mirror a new id:

   ```sh
   cp /data/snapshots/mirror-<time>.sqlite /data/mirror.sqlite.new
   rm -f /data/mirror.sqlite-wal /data/mirror.sqlite-shm
   mv /data/mirror.sqlite.new /data/mirror.sqlite
   python -m mirror rotate-id
   ```

5. Delete the maintenance pod, scale to 1 and resume the HelmRelease.
6. On the hosts, switch the **publisher** live first and let its reconcile finish before any
   subscriber goes live.

## Runbook: metadata repair

`revert` undoes state and category changes only. Repair metadata on the publisher:

1. Read the earlier values from `GET /v1/history?game_key=<key>` (newest first; `old` and `new`).
2. Edit the games in Playnite on Apollo, through MCP, to those values.
3. The publisher sends them as ordinary edits and subscribers follow.

Never `revert` metadata.

## Runbook: wipe

This deletes the database, snapshots, images (on the NAS share) and cache. Nothing is kept. An
offsite copy that guards against mass deletions will refuse to mirror the wipe until it is let
through by hand.

1. Suspend the HelmRelease, scale to 0 and start the maintenance pod.
2. `kubectl exec -n games playnite-mirror-maintenance -- python -m mirror wipe --yes`
3. Delete the maintenance pod, scale to 1 and resume the HelmRelease.
4. Verify that `GET /v1/config` reports a new `mirror_id` and `GET /v1/status` reports 0 records.
