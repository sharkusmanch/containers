# syntax=docker/dockerfile:1
ARG ADAPTER_VERSION=0.1.0
FROM golang:1.26.11-alpine@sha256:ecb67f987aa1a57794c91d19ade7ae0209f2f0f5496aaef9e6ae85ddf92d02ab AS builder
WORKDIR /src
COPY go.mod go.sum ./
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY *.go ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go test ./... && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /adapter .

FROM scratch AS runtime
ARG BUILD_DATE
ARG VCS_REF
ARG ADAPTER_VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${ADAPTER_VERSION}" \
      org.opencontainers.image.source="https://github.com/sharkusmanch/containers" \
      org.opencontainers.image.title="oauth2-ext-authz" \
      org.opencontainers.image.description="Envoy gRPC authorization adapter for OAuth2 Proxy"
COPY --from=builder /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=builder /adapter /adapter
USER 10000:10000
EXPOSE 9000
ENTRYPOINT ["/adapter"]
