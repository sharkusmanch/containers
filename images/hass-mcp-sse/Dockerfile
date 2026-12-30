# syntax=docker/dockerfile:1

# renovate: datasource=github-releases depName=voska/hass-mcp
ARG HASS_MCP_VERSION=v0.12.0

# renovate: datasource=github-releases depName=sparfenyuk/mcp-proxy
ARG MCP_PROXY_VERSION=v0.15.4

# renovate: datasource=docker depName=python versioning=docker
ARG PYTHON_VERSION=3.13

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.25

# ============================================================================
# Builder stage
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS builder

ARG HASS_MCP_VERSION
ARG MCP_PROXY_VERSION

# Copy uv from official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /build

# Download and extract hass-mcp source
RUN wget -qO- "https://github.com/voska/hass-mcp/archive/refs/tags/${HASS_MCP_VERSION}.tar.gz" \
    | tar xz --strip-components=1

# Install dependencies with caching
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

# hass-mcp derives its version from git via hatch-vcs/setuptools-scm, but the
# release tarball has no .git directory. Provide the version explicitly.
RUN --mount=type=cache,target=/root/.cache/uv \
    SETUPTOOLS_SCM_PRETEND_VERSION="${HASS_MCP_VERSION#v}" uv sync --no-dev

# Install mcp-proxy into the same venv
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python=/app/.venv/bin/python "mcp-proxy==${MCP_PROXY_VERSION#v}"

# Fail the build, not the deploy: mcp-proxy imports mcp internals at startup, and
# mcp 2.x removed one it needs (request_ctx). Here the mcp version comes from
# hass-mcp's own uv.lock (1.x as of v0.6.0), so this only trips if a hass-mcp
# release moves its lock to mcp 2.x -- the other *-mcp-sse images pin
# MCP_SDK_VERSION for exactly that case.
RUN /app/.venv/bin/mcp-proxy --help > /dev/null

# ============================================================================
# Runtime stage
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS runtime

# Labels
ARG BUILD_DATE
ARG VCS_REF
ARG HASS_MCP_VERSION
ARG MCP_PROXY_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${HASS_MCP_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/voska/hass-mcp" \
      org.opencontainers.image.title="hass-mcp-sse" \
      org.opencontainers.image.description="Home Assistant MCP server with SSE transport for Kubernetes"

# Create non-root user
RUN addgroup -g 10000 appgroup && \
    adduser -u 10000 -G appgroup -s /bin/false -D appuser

WORKDIR /app

# Copy application and virtual environment from builder
COPY --from=builder --chown=appuser:appgroup /build /app
COPY --from=builder --chown=appuser:appgroup /app/.venv /app/.venv

ENV VIRTUAL_ENV=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1

USER appuser

EXPOSE 8080

# Use mcp-proxy to wrap hass-mcp stdio server as SSE
# --pass-environment forwards HA_URL and HA_TOKEN to hass-mcp
ENTRYPOINT ["mcp-proxy", "--host", "0.0.0.0", "--port", "8080", "--pass-environment", "--", "hass-mcp"]
