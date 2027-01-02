# syntax=docker/dockerfile:1

# renovate: datasource=github-releases depName=tssujt/miniflux-mcp
ARG MINIFLUX_MCP_VERSION=v0.10.1

# renovate: datasource=github-releases depName=sparfenyuk/mcp-proxy
ARG MCP_PROXY_VERSION=v0.15.4

# Held at 1.x ON PURPOSE. mcp-proxy 0.12.0 declares `mcp>=1.17.0` with no upper
# bound, but mcp 2.x dropped `mcp.server.lowlevel.server.request_ctx`, which
# proxy_server.py imports at module scope -- an unpinned build resolves mcp 2.x
# and the entrypoint dies with ImportError before it ever listens (the alpine
# 3.24 rebuild of 2026-09-16 put mcp 2.2.0 in every mcp-proxy image). Only
# unpin when mcp-proxy ships a release that supports mcp 2.x. Renovate tracks
# 1.x only (allowedVersions in renovate.json); lift that rule when unpinning.
# renovate: datasource=pypi depName=mcp
ARG MCP_SDK_VERSION=1.30.0

# renovate: datasource=docker depName=golang
ARG GOLANG_VERSION=1.27

# renovate: datasource=docker depName=python versioning=docker
ARG PYTHON_VERSION=3.15

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.25

# ============================================================================
# Go builder stage (compiles miniflux-mcp binary)
# ============================================================================
FROM golang:${GOLANG_VERSION}-alpine${ALPINE_VERSION} AS go-builder

ARG MINIFLUX_MCP_VERSION

WORKDIR /build

# Download and extract miniflux-mcp source
RUN wget -qO- "https://github.com/tssujt/miniflux-mcp/archive/refs/tags/${MINIFLUX_MCP_VERSION}.tar.gz" \
    | tar xz --strip-components=1

# Build static binary
RUN CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o /miniflux-mcp .

# ============================================================================
# Python builder stage (installs mcp-proxy)
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS py-builder

ARG MCP_PROXY_VERSION
ARG MCP_SDK_VERSION

# Copy uv from official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /build

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python

RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /app/.venv && \
    uv pip install --python=/app/.venv/bin/python \
      "mcp-proxy==${MCP_PROXY_VERSION#v}" "mcp==${MCP_SDK_VERSION}"

# Fail the build, not the deploy: mcp-proxy imports mcp internals at startup
# (see MCP_SDK_VERSION above), so an incompatible SDK bump surfaces here as an
# ImportError instead of a crash-looping pod after it automerges.
RUN /app/.venv/bin/mcp-proxy --help > /dev/null

# ============================================================================
# Runtime stage
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS runtime

ARG BUILD_DATE
ARG VCS_REF
ARG MINIFLUX_MCP_VERSION
ARG MCP_PROXY_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${MINIFLUX_MCP_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/tssujt/miniflux-mcp" \
      org.opencontainers.image.title="miniflux-mcp-sse" \
      org.opencontainers.image.description="Miniflux MCP server with SSE transport for Kubernetes"

# Create non-root user
RUN addgroup -g 10000 appgroup && \
    adduser -u 10000 -G appgroup -s /bin/false -D appuser

WORKDIR /app

# Copy mcp-proxy venv from python builder
COPY --from=py-builder --chown=appuser:appgroup /app/.venv /app/.venv

# Copy compiled Go binary
COPY --from=go-builder /miniflux-mcp /usr/local/bin/miniflux-mcp

ENV VIRTUAL_ENV=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

USER appuser

EXPOSE 8080

# Wrap stdio miniflux-mcp with mcp-proxy SSE transport
# --pass-environment forwards MINIFLUX_URL and MINIFLUX_API_KEY to miniflux-mcp
ENTRYPOINT ["mcp-proxy", "--host", "0.0.0.0", "--port", "8080", "--pass-environment", "--", "/usr/local/bin/miniflux-mcp"]
