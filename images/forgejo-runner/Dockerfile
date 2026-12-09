# syntax=docker/dockerfile:1

# First `^ARG.*_VERSION=` line: the build workflow tags the image from it, so it
# must stay above ALPINE_VERSION. Keep it equal to the runner tag in the FROM below.
# renovate: datasource=docker depName=code.forgejo.org/forgejo/runner
ARG FORGEJO_RUNNER_VERSION=13.3.0

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.24

# ============================================================================
# Binary sources — pinned upstream images (Renovate bumps tag and digest)
# ============================================================================
FROM code.forgejo.org/forgejo/runner:13.3.0@sha256:99467ac759767c1e47088d766dc452d70a64cd737b077e9a374cf97927c2f015 AS runner
FROM moby/buildkit:v0.35.1@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c AS buildkit
FROM ghcr.io/sigstore/cosign/cosign:v3.1.6@sha256:7d08ec40d6f6fd9ced81a498c367ee6d4dd90d73218f58a791f78661bdbef769 AS cosign

# ============================================================================
# Runtime stage
# ============================================================================
FROM alpine:${ALPINE_VERSION} AS runtime

ARG BUILD_DATE
ARG VCS_REF
ARG FORGEJO_RUNNER_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${FORGEJO_RUNNER_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://code.forgejo.org/forgejo/runner" \
      org.opencontainers.image.title="forgejo-runner" \
      org.opencontainers.image.description="Forgejo Actions host runner (one job per container) with buildctl and cosign"

RUN apk add --no-cache bash ca-certificates coreutils curl dumb-init git jq \
    && addgroup -g 1000 runner \
    && adduser -u 1000 -G runner -s /bin/bash -D runner

COPY --from=runner   /bin/forgejo-runner /usr/local/bin/forgejo-runner
COPY --from=buildkit /usr/bin/buildctl   /usr/local/bin/buildctl
COPY --from=cosign   /ko-app/cosign      /usr/local/bin/cosign
COPY --chmod=0755 rootfs/ /

RUN forgejo-runner --version && buildctl --version && cosign version >/dev/null

USER 1000:1000
WORKDIR /home/runner
ENTRYPOINT ["dumb-init", "--"]
CMD ["runner-loop"]
