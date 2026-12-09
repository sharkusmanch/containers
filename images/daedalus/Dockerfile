# syntax=docker/dockerfile:1

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.24

# MAME chdman built against musl (images/chdman-alpine), for jobs that convert disc
# images to CHD locally. Stays below ALPINE_VERSION: the build workflow tags this
# image from the first `^ARG.*_VERSION=` line.
# renovate: datasource=docker depName=ghcr.io/sharkusmanch/containers/chdman-alpine
ARG CHDMAN_ALPINE_VERSION=1.0.0

# renovate: datasource=github-releases depName=kubernetes/kubernetes
ARG KUBECTL_VERSION=v1.37.4

# renovate: datasource=github-releases depName=helm/helm
ARG HELM_VERSION=v4.3.3

# renovate: datasource=npm depName=@anthropic-ai/claude-code
ARG CLAUDE_VERSION=2.1.337

# renovate: datasource=npm depName=@openai/codex
ARG CODEX_VERSION=0.172.0

# Muse Code ships only through Meta's own release channel; renovate.json reads it
# through the custom.muse-code datasource. Versions look like 1.4.24-R9131.1.
# renovate: datasource=custom.muse-code depName=muse-code versioning=regex:^(?<major>\d+)\.(?<minor>\d+)\.(?<patch>\d+)-R(?<build>\d+)(?:\.(?<revision>\d+))?$
ARG MUSE_VERSION=1.4.28-R10562.1

# renovate: datasource=github-releases depName=sigstore/cosign
ARG COSIGN_VERSION=v3.1.6

# renovate: datasource=github-releases depName=fluxcd/flux2
ARG FLUX_VERSION=v2.10.1

# renovate: datasource=github-releases depName=yannh/kubeconform
ARG KUBECONFORM_VERSION=v0.8.0

# renovate: datasource=pypi depName=claude-agent-sdk
ARG CLAUDE_AGENT_SDK_VERSION=0.2.190

# ============================================================================
# Builder stage — fetch pinned binaries (amd64 only; see images/daedalus/.platforms)
# ============================================================================
FROM alpine:${ALPINE_VERSION} AS builder

ARG KUBECTL_VERSION
ARG HELM_VERSION
ARG CLAUDE_VERSION
ARG CODEX_VERSION
ARG MUSE_VERSION
ARG COSIGN_VERSION
ARG FLUX_VERSION
ARG KUBECONFORM_VERSION

RUN apk add --no-cache curl bash tar jq

RUN mkdir -p /out

# kubectl (single binary)
RUN curl -fsSL -o /out/kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
    && chmod +x /out/kubectl

# helm (tarball -> extract the binary)
RUN curl -fsSL "https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz" \
      | tar -xz -C /tmp \
    && install -m 0755 /tmp/linux-amd64/helm /out/helm

# cosign (single binary) — verify image signatures/attestations from the dev box
RUN curl -fsSL -o /out/cosign \
      "https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-amd64" \
    && chmod +x /out/cosign

# flux CLI — real `flux reconcile/build/diff` for the GitOps flow. Release tag is vX.Y.Z
# but the asset filename drops the leading v (${FLUX_VERSION#v}); extract just `flux`.
RUN curl -fsSL "https://github.com/fluxcd/flux2/releases/download/${FLUX_VERSION}/flux_${FLUX_VERSION#v}_linux_amd64.tar.gz" \
      | tar -xz -C /tmp flux \
    && install -m 0755 /tmp/flux /out/flux

# kubeconform — CRD-schema validation of rendered manifests before commit.
RUN curl -fsSL "https://github.com/yannh/kubeconform/releases/download/${KUBECONFORM_VERSION}/kubeconform-linux-amd64.tar.gz" \
      | tar -xz -C /tmp kubeconform \
    && install -m 0755 /tmp/kubeconform /out/kubeconform

# Claude Code — native musl binary. Install into a fixed HOME and bake the whole
# tree so the launcher symlink (bin/claude -> share/claude/versions/<v>) resolves
# at runtime. The install dir is separate from the user's runtime HOME (/config).
RUN HOME=/opt/claude bash -c "curl -fsSL https://claude.ai/install.sh | bash -s ${CLAUDE_VERSION}" \
    # Assert the launcher resolves to a real executable (the installer has a history
    # of not creating the bin symlink — fail the build loudly rather than ship a stub).
    && test -x "$(readlink -f /opt/claude/.local/bin/claude)" \
    && chmod -R a+rX /opt/claude

# Codex CLI — OpenAI's standalone musl package, the layout its install.sh lays down
# (bin/codex + codex-code-mode-host, bundled rg and bwrap). Codex finds the package
# from its resolved path, so the /usr/local/bin symlink works. Release tags are
# rust-v<npm version>. Root-owned, so it can't self-update; it only shows a notice.
RUN mkdir -p /opt/codex \
    && curl -fsSL "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-package-x86_64-unknown-linux-musl.tar.gz" \
      | tar -xz --no-same-owner -C /opt/codex \
    && /opt/codex/bin/codex --version \
    && chmod -R a+rX /opt/codex

# Muse Code (Meta) — a single statically linked x86_64 binary, so it runs on musl as-is.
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
    && install -m 0755 /tmp/muse /out/muse \
    && rm -f /tmp/muse /tmp/muse-manifest.json \
    && /out/muse --version | grep -F "(${MUSE_VERSION})"

# chdman (musl build); copied into the runtime stage below.
FROM ghcr.io/sharkusmanch/containers/chdman-alpine:${CHDMAN_ALPINE_VERSION} AS chdman

# ============================================================================
# Runtime stage — minimal Alpine + sshd + dev toolchain (single process: sshd)
# ============================================================================
FROM alpine:${ALPINE_VERSION} AS runtime

ARG BUILD_DATE
ARG VCS_REF
ARG ALPINE_VERSION
ARG CLAUDE_AGENT_SDK_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${ALPINE_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://www.openssh.com/" \
      org.opencontainers.image.title="daedalus" \
      org.opencontainers.image.description="Minimal self-owned SSH dev box (sshd + baked kubectl/helm/flux/kustomize/kubeconform/cosign/claude/codex/muse toolchain)"

# openssh (server+client; client needed for git-over-ssh), the dev toolchain, and
# the runtime libs the Claude/node binaries need (libstdc++/libgcc).
# GitOps/secrets/image CLIs for the /new-app deploy flow (Alpine community, real PATH):
#   openbao(->`bao`)/sops/age read+seed OpenBao KV & SOPS secrets; crane/skopeo inspect
#   candidate image manifests+config; kustomize renders overlays; grype/syft CVE scan + SBOM.
# android-tools (adb/fastboot): phone debugging over adb wireless debugging on the LAN.
# sdl2: chdman's shared libraries beyond libstdc++/libgcc (the chdman-alpine build log
# lists them under "runtime packages:").
RUN apk add --no-cache \
      openssh openssh-server openssh-sftp-server openssh-keygen \
      bash curl ca-certificates su-exec tzdata \
      git nodejs npm go make python3 py3-pip py3-virtualenv uv tmux \
      jq yq-go \
      openbao crane skopeo kustomize sops age grype syft \
      android-tools \
      libstdc++ libgcc \
      sdl2 \
    # Interactive dev user; HOME is the persistent /config PVC (mounted at runtime).
    && adduser -D -u 1000 -s /bin/bash -h /config abc \
    # adduser -D leaves the shadow password "!" (locked). OpenSSH 10 (non-PAM)
    # rejects ALL auth — including pubkey — for !-locked accounts. Set it to "*"
    # (no password, but not "locked") so pubkey login works; password login stays
    # impossible via sshd_config PasswordAuthentication no.
    && sed -i 's/^abc:!:/abc:*:/' /etc/shadow

# Claude Agent SDK for the claude-jobs runner (`python3 -I`). System-wide because -I
# ignores the user site and PYTHON* vars. The assert fails the build if pip left a
# different version (or none) importable.
RUN pip install --no-cache-dir --break-system-packages "claude-agent-sdk==${CLAUDE_AGENT_SDK_VERSION}" \
    && python3 -I -c "import claude_agent_sdk as s; assert s.__version__ == '${CLAUDE_AGENT_SDK_VERSION}', s.__version__"

# Baked toolchain
COPY --from=builder /out/kubectl     /usr/local/bin/kubectl
COPY --from=builder /out/helm        /usr/local/bin/helm
COPY --from=builder /out/cosign      /usr/local/bin/cosign
COPY --from=builder /out/flux        /usr/local/bin/flux
COPY --from=builder /out/kubeconform /usr/local/bin/kubeconform
COPY --from=builder /opt/claude      /opt/claude
COPY --from=builder /opt/codex       /opt/codex
COPY --from=builder /out/muse        /usr/local/bin/muse
COPY --from=chdman  /usr/local/bin/chdman /usr/local/bin/chdman
RUN ln -sf /opt/claude/.local/bin/claude /usr/local/bin/claude \
    && ln -sf /opt/codex/bin/codex /usr/local/bin/codex

# chdman exits non-zero when printing usage; assert the binary runs (and its shared
# libraries resolve) in this image.
RUN { chdman 2>&1 || true; } | grep -q "MAME Compressed Hunks of Data"

# Our sshd config + entrypoint
COPY rootfs/ /
RUN chmod +x /entrypoint.sh

EXPOSE 2222

# Runs entirely as the unprivileged "abc" (uid 1000). sshd is single-user
# (AllowUsers abc) and the daemon runs as that SAME uid, so OpenSSH skips
# privsep-setuid — no root, no SYS_CHROOT/SETUID/SETGID/CHOWN. Host keys, ~/.ssh
# and all config live on the abc-owned /config PVC (fsGroup 1000). The entrypoint
# runs natively as abc (no su-exec drop). Verified: sshd binds :2222 + pubkey
# login as abc succeeds with zero added capabilities.
USER abc
ENTRYPOINT ["/entrypoint.sh"]
