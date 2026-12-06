# syntax=docker/dockerfile:1

# renovate: datasource=github-commits depName=DevDock-AI/claude-unlimited branch=main
ARG CLAUDE_UNLIMITED_COMMIT=010dc3f18f2f7c98d032e7e1f4d5a8edadcab1fb

FROM python:3.14.10-alpine3.24@sha256:5862d971d1f0ae26b258cefa4e893556b1d3aba81bd2ff30888704ad378bab67 AS base

FROM base AS builder
ARG CLAUDE_UNLIMITED_COMMIT
RUN apk add --no-cache git

WORKDIR /build
COPY container.patch openai-plan.patch scheduler-plan.patch siwc.py test_siwc.py test_scheduler_plan.py /tmp/
RUN git init \
    && git remote add origin https://github.com/DevDock-AI/claude-unlimited.git \
    && git fetch --depth=1 origin "${CLAUDE_UNLIMITED_COMMIT}" \
    && git checkout --detach FETCH_HEAD \
    && git apply /tmp/container.patch /tmp/openai-plan.patch /tmp/scheduler-plan.patch \
    && cp /tmp/siwc.py claude_unlimited/siwc.py \
    && cp /tmp/test_siwc.py tests/test_siwc_auth.py \
    && cp /tmp/test_scheduler_plan.py tests/test_scheduler_plan.py

RUN --mount=type=cache,target=/root/.cache/pip \
    python3 -m pip install --only-binary=:all: --prefix=/deps . \
    && python3 -m venv /tmp/pool-tests \
    && /tmp/pool-tests/bin/python -m pip install --only-binary=:all: '.[dev]' \
    && /tmp/pool-tests/bin/python -m pytest -q tests/test_siwc_auth.py tests/test_siwc_spike.py tests/test_scheduler_plan.py

FROM base AS runtime
ARG BUILD_DATE
ARG VCS_REF
ARG CLAUDE_UNLIMITED_COMMIT
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${CLAUDE_UNLIMITED_COMMIT}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/DevDock-AI/claude-unlimited" \
      org.opencontainers.image.title="claude-unlimited" \
      org.opencontainers.image.description="Loopback Claude inference pool and authenticated gateway"

RUN apk add --no-cache curl dbus dumb-init gnome-keyring libsecret \
    && dbus-uuidgen --ensure=/etc/machine-id \
    && addgroup -g 10000 appgroup \
    && adduser -u 10000 -G appgroup -h /data -s /bin/false -D appuser \
    && chown 10000:10000 /data \
    && chmod 0700 /data

WORKDIR /app
COPY --from=builder /deps/ /usr/local/
COPY entrypoint.py dbus.conf gateway.py /app/
COPY --chmod=0555 readiness /app/readiness

ENV HOME=/data \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 10000:10000

RUN --mount=type=bind,source=test_runtime.py,target=/app/test_runtime.py,readonly \
    python3 -m unittest -v test_runtime

ENTRYPOINT ["/usr/bin/dumb-init", "--single-child", "--"]
CMD ["python3", "/app/entrypoint.py"]
