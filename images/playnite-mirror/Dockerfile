# syntax=docker/dockerfile:1

# This directory is the source: there is no upstream. Bump on every change that should ship;
# the build workflow tags the image with the first *_VERSION ARG in this file.
ARG PLAYNITE_MIRROR_VERSION=v0.1.0

# renovate: datasource=docker depName=python versioning=docker
ARG PYTHON_VERSION=3.14

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.25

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
# its hash. The test extra and the project itself are left out. pydantic-core and pillow are the
# native dependencies and publish musllinux wheels; --only-binary turns a missing wheel into a
# build error instead of a source build that would need a Rust toolchain.
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --format requirements-txt -o requirements.txt

RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --target /app/deps --require-hashes --only-binary :all: -r requirements.txt

# The project itself is plain Python with no build step: copy the package next to its
# dependencies and compile it, rather than building a wheel with an unpinned setuptools.
COPY mirror /app/deps/mirror
RUN python -m compileall -q /app/deps/mirror

# ============================================================================
# Runtime stage
# ============================================================================
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS runtime

# Labels
ARG BUILD_DATE
ARG VCS_REF
ARG PLAYNITE_MIRROR_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${PLAYNITE_MIRROR_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.title="playnite-mirror" \
      org.opencontainers.image.description="Playnite mirror: stores Playnite game metadata and state for the household hosts, with image renditions per host profile"

# Create non-root user plus the data (database, blobs) and cache (renditions) directories;
# mount a persistent volume over /data and a volume or emptyDir over /cache
RUN addgroup -g 10000 appgroup && \
    adduser -u 10000 -G appgroup -s /bin/false -D appuser && \
    install -d -o appuser -g appgroup /data /cache

WORKDIR /

COPY --from=builder /app/deps /app/deps

# Safe for a read-only root filesystem: no bytecode writes, and HOME points at /tmp (mount an
# emptyDir there). The database and blobs live on /data, renditions on /cache. The default
# umask is kept, so the files SQLite
# creates stay readable by other users (a backup job reads them as a different uid).
ENV PYTHONPATH=/app/deps \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp

VOLUME ["/data", "/cache"]

USER appuser
EXPOSE 8080

# Exec form: python is PID 1 and uvicorn receives SIGTERM directly for a clean shutdown.
ENTRYPOINT ["python", "-m", "mirror"]
