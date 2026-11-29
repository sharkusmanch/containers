# chdman-alpine

MAME's `chdman` built against musl, for Alpine-based images to copy in. The
[chdman](../chdman/) image is a Debian/glibc build, so its binary can't run on Alpine.
The daedalus image copies this binary so jobs running in it can convert disc images
(`.cue`/`.bin`, `.gdi`, `.iso`) to CHD locally.

## Upstream

- **Repository**: [mamedev/mame](https://github.com/mamedev/mame)
- **Version**: mame0289 (built from source, tools only)

## Usage

Copy the binary into an Alpine image and install its shared libraries (the build log
lists them under `runtime packages:`; for mame0289 that is `sdl2`, `libstdc++` and
`libgcc`):

```dockerfile
FROM ghcr.io/sharkusmanch/containers/chdman-alpine:1.0.0 AS chdman

FROM alpine:3.24
RUN apk add --no-cache sdl2 libstdc++ libgcc
COPY --from=chdman /usr/local/bin/chdman /usr/local/bin/chdman
```

Or run it directly:

```bash
docker run --rm -v "$PWD:/data" ghcr.io/sharkusmanch/containers/chdman-alpine:1.0.0 \
  createdvd -i "/data/Game (USA).iso" -o "/data/Game (USA).chd"
```

The entrypoint is `chdman` and the image runs as UID 10000.

## Modifications from Upstream

- Only `chdman` is kept from a tools-only build (`TOOLS=1 EMULATOR=0`, the same make flags
  as the [chdman](../chdman/) image), on Alpine instead of Debian.
- The image tag is `CHDMAN_ALPINE_VERSION`, bumped by hand; Renovate moves `MAME_VERSION`.
- amd64 only (`.platforms`), like its only consumer, daedalus.
