# syntax=docker/dockerfile:1

# This directory is the source: there is no upstream. Bump on every change that should ship;
# the build workflow tags the image with the first *_VERSION ARG in this file.
ARG GAME_LIBRARY_VERSION=v0.9.1

# renovate: datasource=docker depName=python versioning=docker
ARG PYTHON_VERSION=3.15

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.24

# ============================================================================
# Builder stage
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS builder

# Copy uv from official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /build

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never

# Runtime dependencies come from the committed uv.lock, never from a fresh resolution: the
# export fails if the lock no longer matches pyproject.toml, and every pinned version carries
# its hash. The test extra and the project itself are left out. pydantic-core is the only
# native dependency and publishes musllinux wheels; --only-binary turns a missing wheel into a
# build error instead of a source build that would need a Rust toolchain.
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --format requirements-txt -o requirements.txt

RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --target /app/deps --require-hashes --only-binary :all: -r requirements.txt

# The project itself is plain Python with no build step: copy the package next to its
# dependencies and compile it, rather than building a wheel with an unpinned setuptools.
COPY gamelib /app/deps/gamelib
RUN python -m compileall -q /app/deps/gamelib

# ============================================================================
# Runtime stage
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS runtime

# Labels
ARG BUILD_DATE
ARG VCS_REF
ARG GAME_LIBRARY_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${GAME_LIBRARY_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.title="game-library" \
      org.opencontainers.image.description="Game library service: per-source snapshots in SQLite, served as one title list with per-source readiness"

# Create non-root user and the database directory (mount a persistent volume over it)
RUN addgroup -g 10000 appgroup && \
    adduser -u 10000 -G appgroup -s /bin/false -D appuser && \
    install -d -o appuser -g appgroup /data

WORKDIR /

COPY --from=builder /app/deps /app/deps

# Safe for a read-only root filesystem: no bytecode writes, and HOME points at /tmp (mount an
# emptyDir there). The database lives on /data. The default umask is kept, so the files SQLite
# creates stay readable by other users (a backup job reads them as a different uid).
ENV PYTHONPATH=/app/deps \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp

VOLUME ["/data"]

USER appuser
EXPOSE 8080 8081 8082

# Exec form: python is PID 1 and uvicorn receives SIGTERM directly for a clean shutdown.
# The feed collector runs from the same image: `python -m gamelib.collect`.
ENTRYPOINT ["python", "-m", "gamelib"]
