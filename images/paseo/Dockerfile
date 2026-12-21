# syntax=docker/dockerfile:1

# renovate: datasource=npm depName=@getpaseo/cli
ARG PASEO_VERSION=0.15.4

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.25

# renovate: datasource=npm depName=@anthropic-ai/claude-code
ARG CLAUDE_VERSION=2.1.354

# renovate: datasource=npm depName=@openai/codex
ARG CODEX_VERSION=0.179.0

# Muse Code ships only through Meta's own release channel; renovate.json reads it
# through the custom.muse-code datasource. Versions look like 1.4.24-R9131.1.
# Keep it below PASEO_VERSION: CI tags the image with the first *_VERSION ARG.
# renovate: datasource=custom.muse-code depName=muse-code versioning=regex:^(?<major>\d+)\.(?<minor>\d+)\.(?<patch>\d+)-R(?<build>\d+)(?:\.(?<revision>\d+))?$
ARG MUSE_VERSION=1.5.1-R11278.1

# renovate: datasource=github-releases depName=kubernetes/kubernetes
ARG KUBECTL_VERSION=v1.38.0

# renovate: datasource=github-releases depName=helm/helm
ARG HELM_VERSION=v4.3.3

# renovate: datasource=github-releases depName=sigstore/cosign
ARG COSIGN_VERSION=v3.1.7

# renovate: datasource=github-releases depName=fluxcd/flux2
ARG FLUX_VERSION=v2.10.2

# renovate: datasource=github-releases depName=yannh/kubeconform
ARG KUBECONFORM_VERSION=v0.8.0

# ============================================================================
# Builder — install paseo, compile node-pty from source (musl), fetch toolchain
# ============================================================================
FROM alpine:${ALPINE_VERSION} AS builder

ARG PASEO_VERSION
ARG CLAUDE_VERSION
ARG CODEX_VERSION
ARG MUSE_VERSION
ARG KUBECTL_VERSION
ARG HELM_VERSION
ARG COSIGN_VERSION
ARG FLUX_VERSION
ARG KUBECONFORM_VERSION

# g++/make/python3/libuv-dev are node-gyp's toolchain for compiling node-pty.
# jq reads the Muse release manifest.
RUN apk add --no-cache nodejs npm python3 make g++ libuv-dev curl bash tar jq patch

# Paseo CLI. --ignore-scripts skips lifecycle scripts (onnxruntime-node/sherpa try
# to download glibc binaries; voice is intentionally unbuilt and degrades gracefully).
RUN npm install -g --ignore-scripts @getpaseo/cli@${PASEO_VERSION}

# Apply the Claude session resume implementation to the pinned Paseo distribution.
# A version bump that moves the lifecycle code must be checked against the patch.
COPY claude-quota-fallback.patch /tmp/claude-quota-fallback.patch
RUN patch --batch --forward --fuzz=0 \
      "$(npm root -g)/@getpaseo/cli/node_modules/@getpaseo/server/dist/server/server/agent/providers/claude/agent.js" \
      < /tmp/claude-quota-fallback.patch

# Backport getpaseo/paseo#8126 so Muse child sessions cannot close the provider.
# Remove once the fix ships in PASEO_VERSION.
RUN --mount=type=bind,source=muse-subsession.patch,target=/tmp/muse-subsession.patch \
    patch --batch --forward --fuzz=0 -p3 \
      -d "$(npm root -g)/@getpaseo/cli/node_modules/@getpaseo/server/dist/server/builtin-plugins/muse-provider" \
      -i /tmp/muse-subsession.patch

# Add Opus 5.6 and Sonnet 5.6 to Paseo's hardcoded Claude model picker
# (CLAUDE_MODEL_MANIFEST); no Paseo release has them yet (checked 0.22.2). Gated on
# Claude Code 2.1.354, verified to know both ids (2.1.346 does not). Remove once the
# entries ship in PASEO_VERSION: --forward then fails the build on the applied hunks.
RUN --mount=type=bind,source=claude-5-6-models.patch,target=/tmp/claude-5-6-models.patch \
    patch --batch --forward --fuzz=0 \
      "$(npm root -g)/@getpaseo/cli/node_modules/@getpaseo/server/dist/server/server/agent/providers/claude/model-manifest.js" \
      < /tmp/claude-5-6-models.patch

# node-pty: the bundled prebuilds are glibc and will NOT load on musl. Delete them
# and compile from source so build/Release/pty.node links against ld-musl. Fail the
# build loudly if the compiled addon is missing.
RUN PTY_DIR="$(find /usr/local/lib/node_modules -type d -name node-pty | head -1)" \
    && cd "$PTY_DIR" \
    && rm -rf prebuilds \
    && node-gyp rebuild \
    && test -f build/Release/pty.node

# kubectl (single binary)
RUN curl -fsSL -o /usr/local/bin/kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
    && chmod +x /usr/local/bin/kubectl

# helm (tarball -> extract the binary)
RUN curl -fsSL "https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz" \
      | tar -xz -C /tmp \
    && install -m 0755 /tmp/linux-amd64/helm /usr/local/bin/helm

# cosign — verify image signatures/attestations (single static binary; baked on the real
# PATH, matching daedalus — replaces the off-PATH mise copy the /new-app security scan used).
RUN curl -fsSL -o /usr/local/bin/cosign \
      "https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-amd64" \
    && chmod +x /usr/local/bin/cosign

# flux CLI — real `flux reconcile/build/diff` for the GitOps flow. The release tag is
# vX.Y.Z but the asset filename drops the leading v (${FLUX_VERSION#v}); extract just `flux`.
RUN curl -fsSL "https://github.com/fluxcd/flux2/releases/download/${FLUX_VERSION}/flux_${FLUX_VERSION#v}_linux_amd64.tar.gz" \
      | tar -xz -C /tmp flux \
    && install -m 0755 /tmp/flux /usr/local/bin/flux

# kubeconform — CRD-schema validation of rendered manifests before commit.
RUN curl -fsSL "https://github.com/yannh/kubeconform/releases/download/${KUBECONFORM_VERSION}/kubeconform-linux-amd64.tar.gz" \
      | tar -xz -C /tmp kubeconform \
    && install -m 0755 /tmp/kubeconform /usr/local/bin/kubeconform

# Claude Code — native musl binary into a fixed HOME; bake the whole tree so the
# launcher symlink resolves. The installer has a history of not creating the bin
# symlink — assert it resolves to a real executable.
RUN HOME=/opt/claude bash -c "curl -fsSL https://claude.ai/install.sh | bash -s ${CLAUDE_VERSION}" \
    && test -x "$(readlink -f /opt/claude/.local/bin/claude)" \
    && chmod -R a+rX /opt/claude

# Codex CLI — paseo's Codex provider finds `codex` on PATH and runs `codex app-server`.
# OpenAI's standalone musl package, the layout its install.sh lays down (bin/codex +
# codex-code-mode-host, bundled rg and bwrap); Codex finds the package from its
# resolved path, so the /usr/local/bin symlink works. Release tags are rust-v<npm
# version>. Root-owned, so it can't self-update; it only shows a notice.
RUN mkdir -p /opt/codex \
    && curl -fsSL "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-package-x86_64-unknown-linux-musl.tar.gz" \
      | tar -xz --no-same-owner -C /opt/codex \
    && /opt/codex/bin/codex --version \
    && chmod -R a+rX /opt/codex

# Muse Code (Meta) — paseo's built-in Muse Code provider finds `muse` on PATH and runs
# `muse serve`. A single statically linked x86_64 binary, so it runs on musl as-is.
# Meta's install.sh can't pin a version: it installs a launcher script that downloads
# whatever the release channel serves and then updates itself hourly. So fetch the
# pinned release directly and verify it against that release's manifest (the same
# checksum the launcher checks). The bare binary has no updater of its own: nothing
# self-updates at runtime. Fail the build unless it reports MUSE_VERSION.
RUN base="https://lookaside.facebook.com/lookaside/muse/download/?channel=muse&version=${MUSE_VERSION}" \
    && curl -fsSL -o /tmp/muse-manifest.json "${base}&file=manifest.json" \
    && jq -e --arg v "${MUSE_VERSION}" '.version == $v and .checksum_algorithm == "sha256"' /tmp/muse-manifest.json \
    && url="$(jq -r '.artifacts.x86_linux.url' /tmp/muse-manifest.json)" \
    && sum="$(jq -r '.artifacts.x86_linux.checksum' /tmp/muse-manifest.json)" \
    && case "${url}" in https://lookaside.facebook.com/*) ;; *) echo "unexpected Muse URL: ${url}" >&2; exit 1 ;; esac \
    && curl -fsSL -o /tmp/muse "${url}" \
    && echo "${sum}  /tmp/muse" | sha256sum -c - \
    && install -m 0755 /tmp/muse /usr/local/bin/muse \
    && rm -f /tmp/muse /tmp/muse-manifest.json \
    && /usr/local/bin/muse --version | grep -F "(${MUSE_VERSION})"

# ============================================================================
# Runtime — minimal Alpine + paseo daemon (single foreground process under tini)
# ============================================================================
FROM alpine:${ALPINE_VERSION} AS runtime

ARG BUILD_DATE
ARG VCS_REF
ARG PASEO_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${PASEO_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/getpaseo/paseo" \
      org.opencontainers.image.title="paseo" \
      org.opencontainers.image.description="Headless Paseo agent-orchestration daemon (claude + codex + muse + kubectl/helm/flux/kustomize/kubeconform/cosign GitOps toolchain baked)"

# coreutils: paseo launcher shebang uses `env -S` (busybox env can't parse it).
# libuv: node-pty runtime lib. libstdc++/libgcc: node + claude native binaries.
# tini: PID-1 init so claude subprocesses (spawned via node-pty) are reaped, not zombied.
# nodejs/npm: paseo runs on node, and launched agents build node projects at runtime.
# openssh-client: repos use git@ SSH remotes — without `ssh`, every git fetch/push fails
#   ("cannot run ssh: No such file or directory"). github-cli (`gh`): paseo's GitHub PR
#   self-heal poll + agent `gh` usage.
# python3/py3-pip/py3-virtualenv/uv: agents build & run Python projects (dev parity with
#   daedalus). jq + yq-go (`yq` binary): JSON/YAML processing for agents and kubectl output.
# GitOps/secrets/image CLIs for the /new-app deploy flow (all Alpine community, on real
#   PATH): openbao(->`bao`)/sops/age read+seed OpenBao KV & SOPS secrets; crane/skopeo
#   inspect candidate image manifests (amd64) + config (user/ports); kustomize renders
#   overlays for kubeconform; grype/syft do image CVE scan + SBOM.
# android-tools (adb/fastboot): phone debugging over adb wireless debugging on the LAN.
RUN apk add --no-cache \
      nodejs npm coreutils libuv libstdc++ libgcc tini \
      git openssh-client github-cli ca-certificates bash curl tzdata \
      python3 py3-pip py3-virtualenv uv jq yq-go \
      openbao crane skopeo kustomize sops age grype syft \
      android-tools \
    # Non-root dev user; HOME is the persistent /config PVC (mounted at runtime).
    && adduser -D -u 1000 -h /config paseo

# Baked paseo (global node_modules) and toolchain.
COPY --from=builder /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=builder /usr/local/bin/kubectl     /usr/local/bin/kubectl
COPY --from=builder /usr/local/bin/helm        /usr/local/bin/helm
COPY --from=builder /usr/local/bin/cosign      /usr/local/bin/cosign
COPY --from=builder /usr/local/bin/flux        /usr/local/bin/flux
COPY --from=builder /usr/local/bin/kubeconform /usr/local/bin/kubeconform
COPY --from=builder /opt/claude                /opt/claude
COPY --from=builder /opt/codex                 /opt/codex
COPY --from=builder /usr/local/bin/muse        /usr/local/bin/muse
# Recreate the launcher symlinks (do NOT COPY the npm bin symlink — COPY dereferences
# it into a plain file, breaking the launcher's `import '../dist/index.js'` relative
# resolution; Node must follow the symlink to the package's real bin/ to find dist/).
RUN ln -sf ../lib/node_modules/@getpaseo/cli/bin/paseo /usr/local/bin/paseo \
    && ln -sf /opt/claude/.local/bin/claude /usr/local/bin/claude \
    && ln -sf /opt/codex/bin/codex /usr/local/bin/codex

# rootfs/ carries the entrypoint (seeds a default config.json, voice off, then execs
# the daemon).
COPY rootfs/ /
RUN chmod +x /entrypoint.sh

# claude is root-owned in /opt/claude and runs as uid 1000 → cannot self-update.
# PATH: append the mise shims dir so mise-managed tools (installed at runtime under the
# /config PVC) are reachable in NON-interactive shells too (Claude/agents don't source
# ~/.bashrc, so `mise activate` never runs). APPENDED so baked /usr/local/bin wins over any
# stale mise `latest` shim; the dir is created lazily by mise and may not exist at build.
# NODE_OPTIONS is deliberately NOT set. It used to preload /opt/paseo-patches
# (deflate.cjs, lease-hook.mjs); both were dropped on 2026-09-22 with paseo 0.9.1.
# The lease patch is obsolete — 0.9.x pings every 10s (client HEARTBEAT_INTERVAL_MS),
# so the unchanged 45s APPLICATION_SOCKET_LEASE_MS now has a 4.5x cushion instead of
# the 1.8x that made iOS timer throttling trip it. permessage-deflate is still off
# upstream (websocket-server.js constructs WebSocketServer with no perMessageDeflate),
# so if uncompressed session_message frames stall the socket on cellular again —
# code 1006 and a permanent "reconnecting" on mobile — that patch is what to restore;
# see git history for the measurements.
# MUSE_CONTRIBUTOR_MODE=0: Muse Code's contributor mode (Meta may train on session
# content) is off for every run paseo starts, whatever the account setting. It lives
# here, not in the HelmRelease env, so it ships with the binary it configures.
ENV DISABLE_AUTOUPDATER=1 \
    MUSE_CONTRIBUTOR_MODE=0 \
    HOME=/config \
    PATH="${PATH}:/config/.local/share/mise/shims"

USER 1000

EXPOSE 6767

# tini as PID 1 reaps zombies (claude is spawned via node-pty); the entrypoint seeds
# config then execs `paseo daemon run` as the main process.
ENTRYPOINT ["/sbin/tini", "--", "/entrypoint.sh"]
