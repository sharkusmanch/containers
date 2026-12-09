# forgejo-runner

Forgejo Actions runner that executes jobs directly in its own container (the `host` label), one job per container lifetime. Bundles `buildctl` (to drive a BuildKit daemon) and `cosign` (to sign pushed images), and wipes processes and scratch directories between jobs so nothing leaks from one job to the next.

## Upstream

- **Repository**: [forgejo/runner](https://code.forgejo.org/forgejo/runner)
- **Version**: 13.3.0 (BuildKit `buildctl` v0.35.1, cosign v3.1.6)

## Usage

```bash
docker run --rm -v ./config.yaml:/config/config.yaml:ro \
  ghcr.io/sharkusmanch/containers/forgejo-runner:13.3.0
```

The default command is `runner-loop`: wipe the scrub directories, run `forgejo-runner one-job --wait`, then `kill -9 -1` to remove every leftover process in the container, and repeat. After a failure other than "no job available" (exit 2) it waits 10 seconds before retrying. It exits 1 (after 10 seconds) only if a scrub directory cannot be emptied, so the container restarts instead of running a job in a dirty sandbox. The container must have its own PID namespace (the default).

The runner must already be registered; the config file points at its credentials.

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `RUNNER_CONFIG` | No | Path to the runner config file (default `/config/config.yaml`) |
| `RUNNER_SCRUB_DIRS` | No | Space-separated directories whose contents are deleted before each job (default `/data /tmp`) |

## Volumes

| Path | Description |
|------|-------------|
| `/config` | Runner config (`config.yaml`), read-only is fine |
| `/data` | Job work directory; emptied before every job |

## Modifications from Upstream

- Alpine base with `bash`, `git`, `jq`, `curl`, `coreutils`, `ca-certificates` and `dumb-init`; no Node.js
- `/usr/local/bin/{forgejo-runner,buildctl,cosign}` are copied from the pinned upstream images (`code.forgejo.org/forgejo/runner`, `moby/buildkit`, `ghcr.io/sigstore/cosign/cosign`)
- Adds the `runner-loop` entrypoint script; runs as UID/GID 1000:1000
- linux/amd64 only
