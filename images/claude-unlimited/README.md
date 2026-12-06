# claude-unlimited

Claude Unlimited manages API-key profiles in a shared inference pool. The image also ships an authenticated TLS gateway for running alongside the pool.

## Upstream

- **Repository** [DevDock-AI/claude-unlimited](https://github.com/DevDock-AI/claude-unlimited)
- **Commit** [010dc3f18f2f7c98d032e7e1f4d5a8edadcab1fb](https://github.com/DevDock-AI/claude-unlimited/tree/010dc3f18f2f7c98d032e7e1f4d5a8edadcab1fb)

## Usage

Mount a writable state directory owned by UID/GID 10000 and a read-only unlock file readable by that UID. The file must contain the exact password bytes. Create it through your secret manager without a trailing newline.

```bash
docker run --rm --read-only --tmpfs /tmp \
  --mount type=bind,source="$PWD/state",target=/data \
  --mount type=bind,source="$PWD/keyring-password",target=/run/claude-unlimited/keyring-password,readonly \
  ghcr.io/sharkusmanch/containers/claude-unlimited:010dc3f
```

The daemon listens on `127.0.0.1:4317`. In Kubernetes, port-forward the pod for the admin dashboard. Create an automatic **API Key** profile through the dashboard for the pilot. Confirm spending settings before using the dashboard’s metered **Test Connection** action. Use `/app/readiness` as an exec probe. The runtime starts the HTTP listener after it verifies that the persistent keyring is unlocked and can store, read, and delete through Secret Service.

Run `python3 /app/gateway.py` as the command in a second container in the same pod. Keep the keyring password and state mounts on the daemon container. Expose the gateway's authenticated TLS listener through the Service.

## Scheduled callers

Mount individual scheduler bearers in `/run/claude-unlimited/scheduled-callers`. The gateway pins
their requests, including subagents, to the single enabled Sign in with ChatGPT profile. A missing or
disabled profile, quota refusal, or interrupted response is an error. General caller bearers in
`/run/claude-unlimited/callers` use ordinary pool routing. A bearer present in both is rejected.

## ChatGPT plan fallback

The optional ChatGPT profile sends translated requests to the public Responses API. The
pool container needs access to `auth.openai.com` and `api.openai.com`. For enrollment, forward
TCP 1455 to the pool pod on the computer where you open the browser. Run
`python3 -m claude_unlimited.siwc enroll` in the pool container and open its one-time URL.
The pool saves the connection in its private Secret Service keyring and refreshes it there.

After enrollment, use an account-verified model slug with
`claude_unlimited.profiles.stage_siwc_profile(model)` to create the disabled fallback profile.
Test it with a synthetic request before enabling it. Anthropic API credit and spend-limit
rejections can rotate to the enabled fallback at a request boundary. Anthropic can continue
accepting requests if the linked organization has other billing sources, so confirm the
organization's credit policy before relying on the fallback to stop paid usage.

## Volumes

| Path | Description |
|------|-------------|
| `/data` | Persistent daemon state and encrypted login keyring |
| `/tmp` | Per-start private D-Bus socket and other temporary files |
| `/run/claude-unlimited/keyring-password` | Read-only keyring unlock file |

## Keyring recovery

A wrong password prevents the daemon from starting. Restore the unlock file to the current password and restart with the same volume. To change the password, schedule downtime and retain the old password and encrypted keyring until verification. Change the existing login keyring's password with GNOME Keyring on an isolated copy, put the updated keyring and unlock secret in place together, and verify startup and access to a disposable API key across a restart before reopening the Service. If the password or keyring cannot be recovered, initialize a fresh volume and enroll replacement API keys. Revoke the keys from the lost keyring with their providers.

## Modifications from Upstream

- Run under container supervision as UID/GID 10000 with a private D-Bus session and GNOME Keyring.
- Disable periodic self-update and automatic metered API-key priming, and omit the dashboard CSRF token from daemon stdout. Preserve the beta query through the Anthropic inference routes.
- Ship a separate inference-only gateway and the optional Sign in with ChatGPT enrollment module.
