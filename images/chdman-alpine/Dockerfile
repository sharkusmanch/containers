# syntax=docker/dockerfile:1

# Curated version: bump manually when the build changes.
# NOTE: the build workflow tags the image from the FIRST `^ARG.*_VERSION=` line in
# this file, so this must stay above the other *_VERSION ARGs.
ARG CHDMAN_ALPINE_VERSION=1.0.0

# The same MAME release as images/chdman. That image is a Debian/glibc build, so its
# binary can't run on Alpine; this one is built against musl for Alpine images
# (daedalus) to copy in.
# renovate: datasource=github-releases depName=mamedev/mame versioning=regex:^mame(?<major>\d)(?<minor>\d+)$
ARG MAME_VERSION=mame0289

# renovate: datasource=docker depName=alpine
ARG ALPINE_VERSION=3.24

# ============================================================================
# Builder stage: tools-only MAME build, then keep just chdman
# ============================================================================
FROM alpine:${ALPINE_VERSION} AS builder

ARG MAME_VERSION

# The headers images/chdman gets from Debian's libsdl2-dev; MAME's project
# generation queries pkg-config for sdl2, fontconfig and alsa.
RUN --mount=type=cache,target=/var/cache/apk \
    apk add --no-cache \
        build-base coreutils git python3 linux-headers alsa-lib-dev \
        sdl2-dev sdl2_ttf-dev fontconfig-dev

# git verifies the fetched tree against the tag's commit.
RUN git clone --depth 1 --branch "${MAME_VERSION}" https://github.com/mamedev/mame.git /src

WORKDIR /src
# TOOLS=1 EMULATOR=0 with images/chdman's flags generates the tools projects; then
# only chdman and the libraries it links are built. The full tools build also
# compiles bgfx's bx library, which has no musl case: it takes its no-libc path and
# fails (3rdparty/bx/src/crtnone.cpp: crt0.h: No such file or directory). chdman
# doesn't link bx, so skipping it leaves MAME's source unpatched.
RUN make -j"$(nproc)" TOOLS=1 EMULATOR=0 NOWERROR=1 PYTHON_EXECUTABLE=python3 \
        NO_X11=1 NO_USE_XINPUT=1 NO_OPENGL=1 USE_QTDEBUG=0 NO_USE_PORTAUDIO=1 NO_USE_PULSEAUDIO=1 \
        generate build/projects/sdl/mame/gmake-linux/Makefile \
    && make -j"$(nproc)" -R -C build/projects/sdl/mame/gmake-linux config=release64 chdman \
    && strip chdman \
    && { ./chdman 2>&1 || true; } | grep -q "MAME Compressed Hunks of Data" \
    # Record chdman's shared libraries (scanelf: its NEEDED entries; ldd: where they
    # resolve) and the Alpine packages owning them, so the runtime stage (and
    # daedalus) installs exactly those. musl is the base image's libc.
    && echo "chdman NEEDED: $(scanelf --needed --nobanner --format '%n#F' chdman)" \
    && ldd chdman \
    && ldd chdman | awk '/=> \//{print $3}' | xargs -r apk info -q --who-owns \
       | grep -vx musl | sort -u > /runtime-packages \
    && echo "runtime packages:" && cat /runtime-packages

# ============================================================================
# Runtime stage
# ============================================================================
FROM alpine:${ALPINE_VERSION} AS runtime

ARG BUILD_DATE
ARG VCS_REF
ARG CHDMAN_ALPINE_VERSION
ARG MAME_VERSION

LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${CHDMAN_ALPINE_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.upstream="https://github.com/mamedev/mame" \
      org.opencontainers.image.title="chdman-alpine" \
      org.opencontainers.image.description="MAME chdman (${MAME_VERSION}) built against musl, for Alpine images to copy in"

COPY --from=builder /runtime-packages /tmp/runtime-packages

RUN xargs -r apk add --no-cache < /tmp/runtime-packages \
    && rm /tmp/runtime-packages \
    && addgroup -g 10000 appgroup \
    && adduser -u 10000 -G appgroup -s /bin/false -D appuser

COPY --from=builder /src/chdman /usr/local/bin/chdman

USER 10000

ENTRYPOINT ["chdman"]

# chdman exits non-zero when printing usage; assert the binary runs (and its shared
# libraries resolve) in the runtime image.
RUN { chdman 2>&1 || true; } | grep -q "MAME Compressed Hunks of Data"
