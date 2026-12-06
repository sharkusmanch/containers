# librarian

BookOrbit intake service. It watches an intake directory for new audiobooks and
ebooks (Libation, Kindle, manual drops), works out where each one belongs in the
BookOrbit library, and has a sandboxed `claude -p` run propose and a second
`claude -p` run review each filing.

- **Python staging core.** It scans intake and waits until files stop changing,
  hashes them, and builds a compact dossier for each arrival. Every string that
  comes from a file, tag or remote API goes into the dossier's `untrusted`
  object. It enforces guards on every intent and turns approved intents into
  "would do" plans.
- **Sandboxed LLM run.** `claude -p` gets no built-in tools. It reaches the core
  only through a stdio MCP shim (`app/mcp_shim.py`), and the shim calls a
  loopback-only HTTP API that checks a per-run token. Each run gets an empty
  cwd and its own `HOME` / `CLAUDE_CONFIG_DIR` under `RUNS_ROOT`, plus an
  allowlisted environment. After each run the core checks the tools the run
  was actually granted, and discards the run if any extra tool shows up.

**`DRY_RUN` defaults to `true`.** In dry-run nothing under `/media` is moved,
written or deleted and nothing is written to BookOrbit; approved intents are
recorded as "would do". With `DRY_RUN=false` only arrivals whose source is in
`LIVE_SOURCES` are filed for real, by the executor (`app/executor.py`), the only
code that writes. Rollback is `DRY_RUN=true`.

## Environment variables

Service settings are read by `app/config.py`. The runner selects its credentials from the inference settings below.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BOOKORBIT_URL` | *required* | API base **including** `/api/v1`, e.g. `http://bookorbit.media.svc.cluster.local:3000/api/v1` |
| `BOOKORBIT_USER` / `BOOKORBIT_PASS` | *required* | read-only use; login is throttled, so a failed login waits 300 s |
| `LIBRARIAN_INFERENCE_ROUTE` | `direct` | `direct` uses Claude OAuth. `pool` routes both librarian and reviewer through Claude Unlimited. |
| `CLAUDE_CODE_OAUTH_TOKEN` | *required for direct runs* | Claude OAuth credential for each subprocess |
| `CLAUDE_JOBS_POOL_TOKEN` | *required for pool runs* | Dedicated gateway bearer. Mount the gateway CA at `/etc/claude-unlimited-ca/ca.crt`. Requests go to `https://claude-unlimited.toolbox.svc.cluster.local:8443`. |
| `DRY_RUN` | `true` | `false` files approved intents of `LIVE_SOURCES` arrivals for real |
| `LIVE_SOURCES` | `manual,libation` | sources that execute live when `DRY_RUN=false`; the rest stay simulated, and their escalations wait without a Vikunja task or push |
| `INTAKE_ROOT` | `/media/library_intake` | contains `libation/`, `kindle/`, `manual/` |
| `LOCAL_BOOKS_ROOT` | `/media/books` | where BookOrbit's `/books/...` paths are mounted in this pod |
| `BOOKORBIT_PATH_PREFIX` | `/books` | BookOrbit's container path prefix, mapped to `LOCAL_BOOKS_ROOT` |
| `STATE_DIR` | `/state` | JSONL ledgers (arrivals, intents, runs), dossiers, transcripts, cookie jar |
| `LISTS_DIR` | `/etc/librarian/lists` | `kids-allowlist.json`, `kids-denylist.json` |
| `PROMPTS_DIR` | `/etc/librarian/prompts` | `librarian.md`, `reviewer.md` (shipped with the deployment, not the image) |
| `POLL_INTERVAL` | `120` | seconds between ticks |
| `QUIET_PERIOD` | `600` | seconds a candidate must be unchanged before it is hashed |
| `DEBOUNCE` | `300` | seconds after the newest change before a run starts, so a burst becomes one run |
| `MAX_ARRIVALS_PER_RUN` | `20` | arrivals offered to one run |
| `RUN_TIMEOUT` | `2700` | per `claude -p` run |
| `MODEL` / `REVIEWER_MODEL` | `opus` / `opus` | models for the two runs |
| `RETRY_AFTER` | `3600` | hold time before a failed or interrupted run's arrivals are offered again |
| `METRICS_PORT` | `9090` | `/metrics` and `/healthz` |
| `API_PORT` | `8081` | internal API, bound to 127.0.0.1 only |
| `CLAUDE_BIN` | `claude` | path to the Claude Code binary |
| `RUNS_ROOT` | `/tmp/runs` | per-run cwd, `HOME` and `CLAUDE_CONFIG_DIR` (use an emptyDir) |
| `ONLY` | *(unset)* | debugging: restrict **intake and run offers** to one `source_id` or one full arrival key (see below) |
| `LOG_LEVEL` | `INFO` | Python logging level |

### `ONLY` scope

`ONLY` limits exactly two things: which intake candidates are hashed and recorded,
and which arrivals are offered to a librarian run. It does **not** limit anything
that acts on arrivals already in the state store:

- the dry-run to live re-offer of simulated arrivals (`go_live`);
- the execution queue (`run_due`): queued and retrying filings, pending
  `update_metadata` corrections, duplicate removal;
- the startup resume of arrivals left `executing`;
- the retirement of open arrivals whose intake copy was removed by hand;
- escalation sync (Vikunja tasks, replies, closes, pushes).

It does not imply `DRY_RUN` either: with `DRY_RUN=false`, those keep running
for every arrival.

## Removing something from the intake by hand

Deleting an arrival's file (or folder) from `libation/`, `kindle/` or `manual/` is how
a human says "do not file this". An arrival that is still open (`ready`,
`needs-decision`, `answered`, `deferred`) and whose intake copy has been gone for ten
minutes is retired as `removed`: its Vikunja task is closed with "Removed from
intake", one summary line reports it, and nothing is filed. While it waits, the
arrival is not offered to a run (it could only fail on the missing file). The wait
covers a re-upload that replaces the file. Two things never count as a removal: a
folder that cannot be listed (`/media` not mounted), and an intake root without the
librarian's own `.executing` folder (a fresh or wrong export; the executor creates
that folder at its first filing). Dropping the same file back in later is taken in as
a fresh arrival, at most twice; after that the copy is left in the intake untouched
and a warning is logged. Arrivals that are queued, being filed, filed or failed are
not touched. An older image can load a store that holds `removed` arrivals (they are
inert there), so a rollback needs no store edit.

## Ports

| Port | Bind | Purpose |
| --- | --- | --- |
| `9090` | all interfaces | Prometheus `/metrics`, liveness/readiness `/healthz` |
| `8081` | `127.0.0.1` only | internal API for the MCP shim; never expose it |

## Metrics and alerts

`:9090/metrics` (besides the heartbeat, run and notify series):

| Metric | Type | Meaning |
| --- | --- | --- |
| `librarian_arrivals{state}` | gauge | arrivals per state, rebuilt from the store every tick |
| `librarian_filed_total{source}` | counter | arrivals the executor filed (every source label starts at 0) |
| `librarian_exec_failed_total{source}` | counter | filings the executor gave up on (arrival `failed`, a push + Vikunja task went out) |
| `librarian_escalations_open` | gauge | `needs-decision` arrivals of live sources, i.e. questions a human is being asked |
| `librarian_escalation_oldest_age_seconds` | gauge | age of the oldest open question (since its escalation was recorded); 0 when none |

Intended alerts (the PrometheusRule lives with the deployment manifests):

```yaml
- alert: LibrarianFailed            # a filing needs a human
  expr: sum(increase(librarian_exec_failed_total[1h])) > 0
- alert: LibrarianEscalationStale   # a question has waited more than 7 days
  expr: max(librarian_escalation_oldest_age_seconds) > 7 * 86400
```

Non-live `needs-decision` arrivals (DRY_RUN, or a source outside `LIVE_SOURCES`) are
not counted: nobody has been asked about them yet, so they must not page.

## Image

- Base `python:3.14-slim` (Debian/glibc). The build is **amd64 only**
  (`.platforms`), because the Claude Code native binary is per-architecture.
- Claude Code is pinned (`CLAUDE_VERSION`, bumped by Renovate). It is installed
  with the official installer into `/opt/claude` and symlinked as
  `/usr/local/bin/claude`.
- `ffprobe` comes from Debian's `ffmpeg`. `tini` runs as PID 1, so SIGTERM
  reaches the service (which kills a running `claude` process group and
  discards the cycle) and child processes get reaped.
- The image runs as `911:911` with no writable home. It works with
  `readOnlyRootFilesystem: true` if `/tmp` (for `RUNS_ROOT`) and `STATE_DIR`
  are writable mounts.
- The build fails unless `claude --version` reports the pinned version,
  `ffprobe` runs, the package imports, and the MCP shim's derived
  `PYTHONPATH` is `/app`.

## Tests

The unit tests need no network, BookOrbit or ffprobe. They inject fakes.

```bash
cd images/librarian
uv run -q --with pytest --with requests==2.34.2 --with prometheus-client==0.26.0 --with "mcp==1.30.0" \
  python -m pytest -q
```

`.ci-test` runs the same suite as the pre-build gate in CI (`.github/workflows/build.yml`).

## Eval

The eval makes real, paid `claude -p` runs against a fake BookOrbit, using the
deployment's prompts. See `evals/README.md` for the cases and how they are graded.

```bash
cd images/librarian
export CLAUDE_CODE_OAUTH_TOKEN=...     # never commit or log it
uv run -q --with requests==2.34.2 --with prometheus-client==0.26.0 --with "mcp==1.30.0" --with pytest \
  python evals/run_eval.py --prompts <prompts dir> --model opus [--case NAME ...]
```
