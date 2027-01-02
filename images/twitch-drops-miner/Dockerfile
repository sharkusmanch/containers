# syntax=docker/dockerfile:1

# Self-maintained TwitchDropsMiner image — attested, digest-pinned, non-root and without
# upstream's browser stack. Kept for as long as it earns its keep, not permanently: see
# OWN IMAGE vs UPSTREAM'S below. Built from the upstream RELEASE tarball (Renovate tracks
# github-releases and opens a bump PR on each new rangermix release) with one local
# patch applied on top:
#   patches/gql-transient-retry-budget... — local (no upstream PR): upstream retries a
#                      transient PersistedQueryNotFound/"service error" exactly ONCE, and
#                      the unguarded fetch_inventory() startup path turns a second one into
#                      exit 1 -> CrashLoopBackOff -> ingress 503. Gives those errors a
#                      5-retry budget in the GQL client, covering every call site at once.
# Maintenance model: on a Renovate bump PR, CI rebuilds from the new release + patches. When
# upstream ships one of these fixes IN A RELEASE, its patch stops applying → the build fails
# loudly → drop that patch.
#   PR #70 (Spade-POST drop-progress fix, upstream issue #69) shipped upstream in v1.2.5 —
#   its patch stopped applying on the v1.2.5 bump and was removed 2026-07-29, exactly as the
#   maintenance model predicts.
#   PR #62 (one failed game lookup crashed the miner) was closed unmerged, but upstream
#   shipped an equivalent (_discover_game_channels, v2.8.0) — removed on the v2.9.0 bump.
#   A patch that stops applying is NOT proof upstream fixed it: the retry-budget patch broke
#   on the same bump only because nearby code moved, and had to be rebased. Read the code.
#   Refs: https://github.com/rangermix/TwitchDropsMiner (issue #69, PRs #70/#62)
# OWN IMAGE vs UPSTREAM'S — re-evaluated at v2.9.0 (2026-12-14), kept. The retry patch is
# still needed: GQLClient.request() still raises on a second consecutive
# PersistedQueryNotFound/"service error" and fetch_inventory() is still unguarded. What
# upstream's image adds since v2.1.0 is a Twitch sign-in desktop (chromium, firefox since
# v2.7.1, Xvfb, openbox, x11vnc, xdotool, noVNC; ~354 MiB against our ~37 MiB at v2.2.0) that the miner starts as a second user, and therefore only when it
# runs as ROOT (BrowserIsolation requires geteuid() == 0). Our consumers run non-root with
# every capability dropped, so that stack would be dead weight: this image DELIBERATELY
# ships no browser. Revisit when upstream makes the transient retries count-based, or if
# Twitch revokes the Android tokens (a browser is then needed whichever image is used).
# RUNTIME NOTE: there is no sign-in path in this image. Device-code login was retired
# upstream in v2.0; the miner restores the ANDROID_APP auth-token already in cookies.jar
# (still honoured at v2.9.0) over plain HTTP. Never delete cookies.jar.
# RUNTIME NOTE: since v2.4.0 an unknown Host header gets 403 invalid_host (/healthz exempt).
# Set ALLOWED_HOSTS to the public host name and any dotted in-cluster name used by probes.
# RUNTIME NOTE: drop crediting needs beacon.twitch.tv to resolve — blocked by default on
# tracker-blocking DNS (NextDNS); must be allowlisted or the watch-event POST hits 0.0.0.0.

# FIRST `*_VERSION` ARG → build.yml tags the image with the upstream release (e.g. v1.2.4)
# and it drives the source tarball. Renovate bumps this on each new upstream release.
# renovate: datasource=github-releases depName=rangermix/TwitchDropsMiner
ARG UPSTREAM_VERSION=v2.10.0

# Pin to 3.14 to MATCH UPSTREAM (python:3-alpine → 3.14). Load-bearing: the app's aiohttp
# cookies.jar is pickled with Python 3.14's http.cookies, which added the `partitioned`
# cookie attribute — a 3.13 runtime raises CookieError loading it and silently drops the
# saved Twitch session (forces a device-code re-login). Keep >= 3.14.
# INTENTIONALLY NOT Renovate-tracked — do NOT add a `# renovate: ... depName=python`
# comment above this ARG. The custom manager only tracks ARGs that carry that comment, so
# its absence is what pins Python here. Bump manually + rebuild after checking the app.
ARG PYTHON_VERSION=3.14

# ============================================================================
# Builder — fetch upstream release, apply patches, install app + deps into a prefix
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine AS builder

ARG UPSTREAM_VERSION

# Build toolchain for any dep that falls back to an sdist (C extensions) + patch.
# Builder-stage only — never shipped to runtime.
RUN --mount=type=cache,target=/var/cache/apk \
    apk add --no-cache gcc musl-dev libffi-dev patch

WORKDIR /build
ADD https://github.com/rangermix/TwitchDropsMiner/archive/refs/tags/${UPSTREAM_VERSION}.tar.gz /build/src.tar.gz
RUN tar xzf src.tar.gz --strip-components=1 && rm src.tar.gz

# Apply every local patch (see patches/*.patch headers). A patch that fails to
# apply fails the build — that's the intended signal to check whether upstream
# has shipped the fix (remove the patch) or only moved the code around it (rebase it).
COPY patches/ /build/patches/
RUN for p in /build/patches/*.patch; do echo "== applying $p =="; patch -p1 < "$p"; done

# Install the package + its runtime dependencies into /install (copied to runtime).
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-cache-dir --prefix=/install .

# ============================================================================
# Runtime
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine AS runtime

ARG BUILD_DATE
ARG VCS_REF
ARG UPSTREAM_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${UPSTREAM_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/rangermix/TwitchDropsMiner" \
      org.opencontainers.image.title="twitch-drops-miner" \
      org.opencontainers.image.description="Self-maintained Twitch Drops Miner (upstream release + local GQL retry-budget patch)"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

# Non-root user (repo standard UID/GID 10000). The consuming pod's securityContext may
# override runAsUser; /app/data and /app/logs are world-writable so any UID + fsGroup works.
RUN addgroup -g 10000 appgroup && \
    adduser -u 10000 -G appgroup -s /bin/false -D appuser

WORKDIR /app

# Python deps from the builder prefix
COPY --from=builder /install /usr/local

# App source tree — the app runs `python main.py` importing the local ./src package
COPY --from=builder /build/main.py /app/main.py
COPY --from=builder /build/pyproject.toml /app/pyproject.toml
COPY --from=builder /build/src /app/src
COPY --from=builder /build/lang /app/lang
COPY --from=builder /build/icons /app/icons
COPY --from=builder /build/web /app/web

RUN mkdir -p /app/data /app/logs && chmod 777 /app/data /app/logs

USER appuser

EXPOSE 8080

# /healthz (1.3.0+) is the only always-public, always-present endpoint: it is on
# AuthMiddleware's PUBLIC list so it answers even with the dashboard password set, and it
# doesn't 503 before the GUI manager finishes initialising the way /api/status does.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/healthz')" || exit 1

CMD ["python", "main.py"]
