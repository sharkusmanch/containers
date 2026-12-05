# oauth2-ext-authz

Envoy v3 gRPC authorization adapter for OAuth2 Proxy. Configure the gateway to send HTTPS request attributes and session headers, disable fail-open, and restrict adapter ingress to the gateway. Standard gRPC health checks use the same port.

## Usage

```sh
docker run --env-file adapter.env -p 9000:9000 ghcr.io/sharkusmanch/containers/oauth2-ext-authz:0.1.0
```

## Environment variables

| Variable | Required | Description |
|---|---|---|
| ADMIN_AUTH_URL, ADULTS_AUTH_URL | Yes | Complete trusted OAuth2 Proxy session-check URLs for each tier, typically ending in /oauth2/auth |
| ADMIN_SIGN_IN_URL, ADULTS_SIGN_IN_URL | Yes | Complete HTTPS sign-in URLs for each tier, typically ending in /oauth2/start |
| ALLOWED_HOSTS | Yes | Comma-separated exact request authorities, including explicit port when applicable |
| DEFAULT_TIER | If route omits tier | Fixed admin or adults tier |
| DEFAULT_MODE | If route omits mode | Fixed browser or api behavior |

Route policy can set trusted gRPC context extensions named `tier` and `mode`. Conflicts with fixed settings fail closed. The adapter forwards Cookie and Authorization to the selected session check. A 202 allows the request and supplies the verified X-Auth-Request-User and X-Auth-Request-Email values. Missing identity fields are stripped. Configure applications to trust only these two headers. Refreshed Set-Cookie fields are returned individually to the downstream client. On a 401 browser requests redirect to the tier's sign-in URL with the original HTTPS URL as rd. A 401 that clears a cookie returns 403 with the deletion cookies. This prevents a sign-in loop when the provider rejects an existing session. A subsequent browser request after expiration or deletion starts sign-in. Other API requests with a backend 401 receive 401. Backend 403 is preserved. Unexpected responses and connection failures produce 503.
