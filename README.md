# containers

Self-built Docker images from source. Trust but verify.

## Why?

Instead of blindly trusting Docker Hub images, this repo builds images directly from upstream source code. Every build is:

- **Auditable** - You can inspect the Dockerfile and see exactly what's included
- **Reproducible** - Pinned versions and build args tracked in git
- **Signed** - Cryptographically signed with build provenance attestations
- **Secure** - Follows security best practices (see below)
- **Current** - Renovate auto-merges upstream updates

## Images

| Image | Description | Upstream |
|-------|-------------|----------|
| [autoshift](./images/autoshift/) | Automatic SHiFT code redemption for Borderlands | [Fabbi/autoshift](https://github.com/Fabbi/autoshift) |
| [changedetection-mcp-sse](./images/changedetection-mcp-sse/) | ChangeDetection.io MCP server with SSE transport (k8s) | [rusty4444/changedetection-mcp](https://github.com/rusty4444/changedetection-mcp) |
| [claude-unlimited](./images/claude-unlimited/) | Claude API-key inference pool with a separate authenticated TLS gateway | [DevDock-AI/claude-unlimited](https://github.com/DevDock-AI/claude-unlimited) |
| [chdman](./images/chdman/) | MAME chdman + unzip for converting disc images to CHD | [mamedev/mame](https://github.com/mamedev/mame) |
| [chdman-alpine](./images/chdman-alpine/) | MAME chdman built against musl, for Alpine images (daedalus) to copy in | [mamedev/mame](https://github.com/mamedev/mame) |
| [daedalus](./images/daedalus/) | Minimal self-owned SSH dev box (sshd + baked kubectl/helm/Claude/Codex/Muse toolchain) | [OpenSSH](https://www.openssh.com/) |
| [db-backup](./images/db-backup/) | Database dump toolbox (PostgreSQL/MariaDB/MongoDB clients + curl/jq) for backup CronJobs | Original |
| [dq8-alchemy-planner](./images/dq8-alchemy-planner/) | Dragon Quest VIII alchemy planner, static site on unprivileged nginx, plus a watcher that publishes the newest PS2 save | [sharkusmanch/dq8-alchemy-planner](https://github.com/sharkusmanch/dq8-alchemy-planner) |
| [envsubst](./images/envsubst/) | Environment variable substitution with defaults | [a8m/envsubst](https://github.com/a8m/envsubst) |
| [forgejo-runner](./images/forgejo-runner/) | Forgejo Actions host runner with buildctl and cosign, one job per container | [forgejo/runner](https://code.forgejo.org/forgejo/runner) |
| [flareproxy](./images/flareproxy/) | HTTP proxy adapter for FlareSolverr | [mimnix/FlareProxy](https://github.com/mimnix/FlareProxy) |
| [game-companion](./images/game-companion/) | Second-screen page showing the current game's guide pages and achievement progress | Original |
| [game-library](./images/game-library/) | Game library service: per-source snapshots in SQLite, served as one title list with per-source readiness | Original |
| [hass-mcp](./images/hass-mcp/) | Home Assistant MCP server for Claude/LLMs (stdio) | [voska/hass-mcp](https://github.com/voska/hass-mcp) |
| [hass-mcp-sse](./images/hass-mcp-sse/) | Home Assistant MCP server with SSE transport (k8s) | [voska/hass-mcp](https://github.com/voska/hass-mcp) |
| [kindle-ingest](./images/kindle-ingest/) | Kindle -> BookOrbit ingest: decrypt, convert, upload | [Satsuoni/DeDRM_tools](https://github.com/Satsuoni/DeDRM_tools) |
| [loseit-mcp-sse](./images/loseit-mcp-sse/) | Lose It calorie-tracking MCP server with SSE transport (k8s) | [atfinke/loseit-mcp](https://github.com/atfinke/loseit-mcp) |
| [ludusavi](./images/ludusavi/) | Ludusavi game-save backup tool for headless CLI use | [mtkennerly/ludusavi](https://github.com/mtkennerly/ludusavi) |
| [mcp-proxy](./images/mcp-proxy/) | Bridge stdio MCP servers to SSE/HTTP transport | [sparfenyuk/mcp-proxy](https://github.com/sparfenyuk/mcp-proxy) |
| [miniflux-mcp-sse](./images/miniflux-mcp-sse/) | Miniflux MCP server with SSE transport (k8s) | [tssujt/miniflux-mcp](https://github.com/tssujt/miniflux-mcp) |
| [nextdns-rewrites-sync](./images/nextdns-rewrites-sync/) | Sync Tailscale devices + static entries to NextDNS rewrites API | Original |
| [oauth2-ext-authz](./images/oauth2-ext-authz/) | Envoy gRPC authorization adapter for OAuth2 Proxy | Original |
| [paseo](./images/paseo/) | Headless Paseo agent-orchestration daemon (claude/codex/muse/kubectl/helm baked) | [getpaseo/paseo](https://github.com/getpaseo/paseo) |
| [pod-reaper](./images/pod-reaper/) | Rule-based Kubernetes pod cleanup controller | [target/pod-reaper](https://github.com/target/pod-reaper) |
| [podcast-feed-filter](./images/podcast-feed-filter/) | Podcast RSS feed filter preserving enclosures | Original |
| [pokemon-red-mastery-companion](./images/pokemon-red-mastery-companion/) | Pokémon Red mastery guide with read-only save and scoped progress feeds | Original |
| [redlib](./images/redlib/) | Private Reddit frontend | [redlib-org/redlib](https://github.com/redlib-org/redlib) |
| [rss-youtube-downloader](./images/rss-youtube-downloader/) | RSS feed YouTube video downloader with series routing | Original |
| [steam-wishlist-calendar](./images/steam-wishlist-calendar/) | ICS calendar from Steam wishlist release dates | [icue/SteamWishlistCalendar](https://github.com/icue/SteamWishlistCalendar) |
| [tailscale-hosts-sync](./images/tailscale-hosts-sync/) | Sync Tailscale devices to hosts file for DNS | Original |
| [twitch-drops-miner](./images/twitch-drops-miner/) | Twitch drops miner web UI (self-maintained: upstream release + PR #62 and a local GQL retry-budget patch; no browser stack) | [rangermix/TwitchDropsMiner](https://github.com/rangermix/TwitchDropsMiner) |
| [xbox-wishlist-calendar](./images/xbox-wishlist-calendar/) | ICS calendar and text lists of exact unlock times from a public Xbox wishlist | [sharkusmanch/xbox-wishlist-tools](https://github.com/sharkusmanch/xbox-wishlist-tools) |
| [xbox-wishlist-sync](./images/xbox-wishlist-sync/) | Hourly one-way mirror of an Xbox wishlist onto Deku Deals and TrueAchievements | [sharkusmanch/xbox-wishlist-sync](https://github.com/sharkusmanch/xbox-wishlist-sync) |
| [yamtrack](./images/yamtrack/) | Media tracker, rootless overlay (drops the PUID/PGID remap that forces root) | [FuzzyGrim/Yamtrack](https://github.com/FuzzyGrim/Yamtrack) |

## Security Practices

All images follow these security standards:

### Image Signing

All container images are signed using GitHub's [attest-build-provenance](https://github.com/actions/attest-build-provenance) action. This provides cryptographic proof that images were built by this repository's CI pipeline.

**Verify with GitHub CLI:**

```bash
gh attestation verify --repo sharkusmanch/containers \
  oci://ghcr.io/sharkusmanch/containers/redlib:latest
```

**Verify with cosign:**

```bash
cosign verify-attestation \
  --type https://slsa.dev/provenance/v1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp "^https://github.com/sharkusmanch/containers/.github/workflows/build.yml@refs/heads/main$" \
  ghcr.io/sharkusmanch/containers/redlib:latest
```

### Build-time

- **Multi-stage builds** - Build dependencies don't ship to runtime
- **Pinned base images** - Versions tracked, updated via Renovate
- **Minimal final images** - Alpine or distroless where possible
- **No secrets in layers** - Build args for config, not credentials

### Runtime

- **Non-root user** - Explicit UID/GID (10000:10000)
- **No shell where possible** - Reduces attack surface
- **Health checks** - Built-in liveness probes
- **OCI labels** - Source repo, commit SHA, build date (see below)

### Deployment (for your k8s manifests)

Recommended security context:

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10000
  runAsGroup: 10000
  readOnlyRootFilesystem: true
  allowPrivilegeEscalation: false
  capabilities:
    drop:
      - ALL
```

## OCI Labels

All images include [OCI standard labels](https://github.com/opencontainers/image-spec/blob/main/annotations.md) for traceability. These are recognized by container registries (GHCR, Docker Hub, Quay), security scanners, and tooling.

| Label | Purpose |
|-------|---------|
| `org.opencontainers.image.created` | Build timestamp |
| `org.opencontainers.image.revision` | Git commit SHA of this repo |
| `org.opencontainers.image.version` | Upstream version or commit |
| `org.opencontainers.image.source` | URL to this repo |
| `org.opencontainers.image.upstream` | URL to upstream source |
| `org.opencontainers.image.title` | Image name |
| `org.opencontainers.image.description` | Short description |

Inspect labels with:

```bash
docker inspect ghcr.io/sharkusmanch/containers/redlib:latest \
  --format '{{json .Config.Labels}}' | jq
```

## Versioning Strategy

**This repo:**
- Renovate auto-merges base image updates and upstream version bumps
- Images pushed to `ghcr.io/sharkusmanch/containers/<name>:<tag>`
- Tags mirror upstream versions where possible, or use commit SHA for unmerged PRs

**Your deployment:**
- Pin to specific tags in your k8s manifests
- Use a separate Renovate config to control rollout

## Adding a New Image

1. Create `images/<name>/Dockerfile`
2. Create `images/<name>/README.md` documenting upstream source and any modifications
3. Add Renovate comments for version tracking
4. Submit PR - workflow will build and push on merge

## Local Building

```bash
# Build a specific image
docker build -t myimage images/autoshift/

# Build with specific version
docker build --build-arg VERSION=v1.2.3 -t myimage images/autoshift/
```
