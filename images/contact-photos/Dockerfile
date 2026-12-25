# syntax=docker/dockerfile:1

# Image tag. Raise it with every change to the code here.
ARG CONTACT_PHOTOS_VERSION=1.2.0

# renovate: datasource=docker depName=python versioning=docker
ARG PYTHON_VERSION=3.14-slim

# ============================================================================
# Builder: Python packages and the face model
# ============================================================================
FROM python:${PYTHON_VERSION} AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system --prefix=/deps --only-binary :all: -r requirements.txt

# Google publishes the model under a version directory (/1/) that does not change.
ADD --checksum=sha256:64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff --chmod=0444 \
    https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task /model/face_landmarker.task

# ============================================================================
# Runtime
# ============================================================================
FROM python:${PYTHON_VERSION} AS runtime

ARG BUILD_DATE
ARG VCS_REF
ARG CONTACT_PHOTOS_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${CONTACT_PHOTOS_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.title="contact-photos" \
      org.opencontainers.image.description="Keeps CardDAV contact photos good and current, picked from Immich"

# MediaPipe and OpenCV load these even without a display or GPU.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libegl1 libgles2 libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10000 appgroup \
    && useradd -u 10000 -g appgroup -s /usr/sbin/nologin -M appuser

COPY --from=builder /deps /usr/local
COPY --from=builder /model /model
COPY contact_photos /app/contact_photos

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MPLCONFIGDIR=/tmp MODEL_PATH=/model/face_landmarker.task
WORKDIR /app
USER appuser
ENTRYPOINT ["python", "-m", "contact_photos"]
CMD ["preview"]

# ============================================================================
# Tests, in the runtime itself (.ci-test builds this stage; it is never published)
# ============================================================================
FROM runtime AS test
USER root
COPY --from=builder /bin/uv /bin/uv
RUN uv pip install -q --system pytest scikit-image
COPY pytest.ini .
COPY tests tests
USER appuser
RUN python -m pytest -q -p no:cacheprovider --durations=5

# The published image is the last stage.
FROM runtime
