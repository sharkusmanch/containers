"""Private Sign in with ChatGPT enrollment and token renewal for the pool."""

import argparse
import base64
import fcntl
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ISSUER = "https://auth.openai.com"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
JWKS = ISSUER + "/.well-known/jwks.json"
RESOURCE = "https://api.openai.com/v1"
SHARING = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {SHARING}"
UNUSABLE_GRANTS = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}
ATTRIBUTES = ("service", "org.claude-unlimited.container", "account", "chatgpt-plan")
CALLBACK = "/auth/callback"


class AuthError(RuntimeError):
    """Only diagnostics safe to display outside the trusted process."""


class Retryable(AuthError):
    def __init__(self, message, after=0):
        super().__init__(message)
        self.after = after


class GrantRejected(AuthError):
    pass


class IdentityRejected(AuthError):
    pass


class SecretService:
    lock_path = Path("/data/.chatgpt-plan.lock")

    def _command(self, args, text=None):
        env = dict(os.environ)
        if not env.get("DBUS_SESSION_BUS_ADDRESS"):
            # kubectl exec starts outside entrypoint.py's child environment.
            buses = [p for p in Path("/tmp").glob("claude-unlimited-*/bus") if p.is_socket() and p.stat().st_uid == os.getuid()]
            if len(buses) != 1:
                raise AuthError("The pool's private keyring session is unavailable.")
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={buses[0]}"
        try:
            return subprocess.run(
                ["secret-tool", *args, *ATTRIBUTES], env=env, input=text, capture_output=True,
                text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise AuthError("The pool's private keyring session is unavailable.") from None

    def load(self):
        result = self._command(["lookup"])
        if result.returncode == 1 and not (result.stdout or result.stderr):
            return None
        if result.returncode != 0 or not result.stdout:
            raise AuthError("Could not read the ChatGPT connection from the pool keyring.")
        try:
            record = json.loads(result.stdout)
        except ValueError:
            raise AuthError("The stored ChatGPT connection is invalid.") from None
        if not isinstance(record, dict) or not isinstance(record.get("host_id"), str):
            raise AuthError("The stored ChatGPT connection is invalid.")
        return record

    def save(self, record):
        result = self._command(["store", "--label", "Claude pool ChatGPT plan"], json.dumps(record))
        if result.returncode != 0:
            raise AuthError("Could not save the ChatGPT connection in the pool keyring.")


def request_json(url, form=None):
    parsed = urlsplit(url)
    if (parsed.scheme, parsed.netloc, parsed.query, parsed.fragment) != ("https", "auth.openai.com", "", ""):
        raise AuthError("Invalid ChatGPT authentication endpoint.")
    connection = http.client.HTTPSConnection(parsed.hostname, timeout=15)
    try:
        headers = {"Accept": "application/json"}
        method, body = "GET", None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            method, body = "POST", urlencode(form)
        connection.request(method, parsed.path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise AuthError("ChatGPT returned an oversized authentication response.")
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if response.status != 200:
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, str) and error in UNUSABLE_GRANTS:
                raise GrantRejected("ChatGPT declined the authorization grant. Sign in again.")
            message = f"ChatGPT authentication returned HTTP {response.status}."
            if response.status == 429 or response.status >= 500:
                after = (response.getheader("Retry-After") or "").strip()
                after = int(after) if after.isascii() and after.isdecimal() and len(after) <= 8 else 0
                raise Retryable(message, after)
            raise AuthError(message)
        if not isinstance(data, dict):
            raise AuthError("ChatGPT returned an invalid authentication response.")
        return data
    except (OSError, http.client.HTTPException):
        raise Retryable("ChatGPT authentication is unavailable.") from None
    finally:
        connection.close()


def _base64url(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _decode(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _valid_client_id(value):
    return isinstance(value, str) and value != "dynamic_agent_client" and re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value)


def _token_fields(data, now, previous_scope=None):
    scope = data.get("scope", previous_scope)
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    expires = data.get("expires_in")
    if not (isinstance(scope, str) and SHARING in scope.split() and "offline_access" in scope.split()):
        raise AuthError("ChatGPT did not grant renewable plan access.")
    if not (isinstance(access, str) and re.fullmatch(r"[!-~]+", access)
            and isinstance(refresh, str) and refresh
            and isinstance(expires, (int, float)) and not isinstance(expires, bool)
            and math.isfinite(expires) and 0 < expires <= 86_400
            and str(data.get("token_type", "")).casefold() == "bearer"):
        raise AuthError("ChatGPT returned incomplete connection credentials.")
    earliest = data.get("earliest_refresh_at", 0)
    if isinstance(earliest, str):
        try:
            when = datetime.fromisoformat(earliest)
            earliest = when.timestamp() if when.tzinfo else 0
        except ValueError:
            earliest = 0
    if not isinstance(earliest, (int, float)) or not math.isfinite(earliest):
        earliest = 0
    return {"access_token": access, "refresh_token": refresh, "scope": scope,
            "expires_at": now + expires, "refresh_not_before": earliest}


def _callback_handler(expected_state, client_id, completed):
    scrub_url = 'history.replaceState(null, "", "/auth/complete");'
    scrub_hash = base64.b64encode(hashlib.sha256(scrub_url.encode()).digest()).decode()
    class CallbackHandler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def respond(self, status, message):
            self.send_response(status)
            self.send_header("Content-Type",
                             "text/html; charset=utf-8" if status == 200 else "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; frame-ancestors 'none'; script-src 'sha256-{scrub_hash}'")
            self.end_headers()
            self.wfile.write(message.encode())

        def do_GET(self):
            location = urlsplit(self.path)
            host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get_all("Host") != [host] or location.scheme or location.netloc or location.path != CALLBACK:
                self.respond(404, "Not found")
                return
            try:
                query = parse_qs(location.query, keep_blank_values=True, max_num_fields=24)
            except ValueError:
                self.respond(400, "Invalid sign-in response")
                return
            state = query.get("state", [])
            if len(state) != 1 or not hmac.compare_digest(state[0].encode(), expected_state.encode()):
                self.respond(400, "Invalid sign-in state")
                return
            callback_id = query.get("client_id", [client_id])
            code = query.get("code", [])
            if "error" in query:
                result = AuthError("ChatGPT sign-in was declined or cancelled.")
            elif (len(callback_id) != 1 or not _valid_client_id(callback_id[0])
                    or client_id and callback_id[0] != client_id or len(code) != 1 or not code[0]):
                result = AuthError("ChatGPT returned an incomplete registration.")
            else:
                result = (callback_id[0], code[0])
            with completed["lock"]:
                if "result" in completed:
                    self.respond(409, "Sign-in was already received")
                    return
                completed["result"] = result
            try:
                self.respond(200, '<!doctype html><meta charset="utf-8"><title>ChatGPT sign-in</title>'
                             '<p>Return to the pool enrollment terminal to see the result.</p>'
                             f'<script>{scrub_url}</script>')
            finally:
                completed["event"].set()

    return CallbackHandler


class SignIn:
    def __init__(self, store, request=request_json, now=time.time):
        self.store = store
        self.request = request
        self.now = now

    @contextmanager
    def _locked(self):
        fd = os.open(self.store.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def verify_identity(self, token, client_id, instant, nonce=None):
        def bad():
            return IdentityRejected("The ChatGPT identity could not be verified.")

        try:
            if len(token) > 65_536:
                raise bad()
            head, claims, signature = token.split(".")
            header = json.loads(_decode(head))
            identity = json.loads(_decode(claims))
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str) or header.get("crit"):
                raise bad()
            signed = f"{head}.{claims}".encode("ascii")
            signature_bytes = _decode(signature)
        except (AttributeError, ValueError, TypeError):
            raise bad() from None

        keys = self.request(JWKS).get("keys", [])
        matches = [key for key in keys if isinstance(key, dict) and key.get("kid") == header["kid"]
                   and key.get("kty") == "RSA" and key.get("use", "sig") == "sig" and key.get("alg", "RS256") == "RS256"]
        if len(matches) != 1:
            raise AuthError("ChatGPT signing keys are unavailable.")
        try:
            key = matches[0]
            exponent = int.from_bytes(_decode(key["e"]), "big")
            modulus = int.from_bytes(_decode(key["n"]), "big")
            rsa.RSAPublicNumbers(exponent, modulus).public_key().verify(signature_bytes, signed, padding.PKCS1v15(), hashes.SHA256())
            audience = identity["aud"]
            audience = audience if isinstance(audience, list) else [audience]
            subject = identity["sub"]
            if (identity["iss"] != ISSUER or client_id not in audience or not isinstance(subject, str) or not subject
                    or identity.get("azp", client_id) != client_id or len(audience) > 1 and identity.get("azp") != client_id
                    or not isinstance(identity["iat"], int) or identity["iat"] > instant + 5
                    or not isinstance(identity["exp"], int) or identity["exp"] <= instant - 5
                    or "nbf" in identity and (not isinstance(identity["nbf"], int) or identity["nbf"] > instant + 5)
                    or nonce is not None and identity.get("nonce") != nonce):
                raise bad()
            return subject
        except (AttributeError, InvalidSignature, KeyError, ValueError, TypeError):
            raise bad() from None

    def enroll(self, port, present, timeout=600):
        with self._locked():
            original = self.store.load()
            if original is None:
                original = {"host_id": f"urn:uuid:{uuid.uuid4()}"}
                self.store.save(original)
        client_id = original.get("client_id")
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        completed = {"event": threading.Event(), "lock": threading.Lock()}
        handler = _callback_handler(state, client_id, completed)
        with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
            callback_url = f"http://127.0.0.1:{server.server_port}{CALLBACK}"
            params = {"client_id": client_id or "dynamic_agent_client", "ext_agent_host_id": original["host_id"],
                      "redirect_uri": callback_url, "response_type": "code", "scope": SCOPES,
                      "state": state, "nonce": nonce, "resource": RESOURCE, "code_challenge_method": "S256",
                      "code_challenge": _base64url(hashlib.sha256(verifier.encode()).digest())}
            if not client_id:
                params["agent_name_hint"] = "Claude Inference Pool"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                present(f"{AUTHORIZE}?{urlencode(params)}")
                if not completed["event"].wait(timeout):
                    raise AuthError("ChatGPT sign-in expired before the browser returned.")
            finally:
                server.shutdown()
                thread.join()
        result = completed["result"]
        if isinstance(result, AuthError):
            raise result
        issued_id, code = result
        with self._locked():
            current = self.store.load()
            if current != original:
                raise AuthError("The ChatGPT connection changed during sign-in. Try again.")
            if not client_id:
                current["client_id"] = issued_id
                self.store.save(current)
            data = self.request(TOKEN, {"grant_type": "authorization_code", "client_id": issued_id, "code": code,
                                        "code_verifier": verifier, "redirect_uri": callback_url, "resource": RESOURCE})
            instant = self.now()
            credentials = _token_fields(data, instant)
            subject = self.verify_identity(data.get("id_token"), issued_id, instant, nonce)
            if current.get("subject") and current["subject"] != subject:
                raise IdentityRejected("The ChatGPT account does not match the existing registration.")
            self.store.save({"host_id": current["host_id"], "client_id": issued_id, "subject": subject,
                             "credentials": credentials, "id_token": data["id_token"]})

    def _clear_tokens(self, record):
        for field in ("credentials", "pending_refresh", "id_token", "next_refresh_attempt", "refresh_retry_delay"):
            record.pop(field, None)
        self.store.save(record)

    def access_token(self):
        with self._locked():
            record = self.store.load()
            if not record or not record.get("credentials"):
                raise AuthError("The pool needs a ChatGPT plan sign-in.")
            current = record["credentials"]
            now = self.now()
            pending = record.get("pending_refresh")
            if not pending:
                if SHARING not in current.get("scope", "").split():
                    raise AuthError("ChatGPT plan access is unavailable for the saved connection.")
                if current["expires_at"] > now + 60:
                    return current["access_token"]
                if max(current.get("refresh_not_before", 0), record.get("next_refresh_attempt", 0)) > now:
                    if current["expires_at"] > now:
                        return current["access_token"]
                    raise AuthError("The saved ChatGPT connection cannot refresh yet.")
                try:
                    data = self.request(TOKEN, {"grant_type": "refresh_token", "client_id": record["client_id"],
                                                "refresh_token": current["refresh_token"], "resource": RESOURCE})
                except GrantRejected:
                    self._clear_tokens(record)
                    raise
                except Retryable as error:
                    delay = min(900, 2 * record.get("refresh_retry_delay", 30))
                    record["refresh_retry_delay"] = delay
                    record["next_refresh_attempt"] = self.now() + max(delay, error.after)
                    self.store.save(record)
                    if current["expires_at"] > self.now():
                        return current["access_token"]
                    raise
                received = self.now()
                try:
                    credentials = _token_fields(data, received, current.get("scope"))
                except AuthError:
                    # A successful exchange consumed the old grant. An unusable
                    # replacement cannot be served or retried with that grant.
                    self._clear_tokens(record)
                    raise
                pending = {"credentials": credentials, "id_token": data.get("id_token"), "received_at": received}
                record["pending_refresh"] = pending
                self.store.save(record)
            if pending["id_token"] is not None:
                try:
                    subject = self.verify_identity(pending["id_token"], record["client_id"], pending["received_at"])
                    if subject != record["subject"]:
                        raise IdentityRejected("ChatGPT returned a different account during refresh.")
                except IdentityRejected:
                    record.pop("pending_refresh")
                    self._clear_tokens(record)
                    raise
                record["id_token"] = pending["id_token"]
            updated = pending["credentials"]
            record["credentials"] = updated
            record.pop("pending_refresh")
            record.pop("next_refresh_attempt", None)
            record.pop("refresh_retry_delay", None)
            self.store.save(record)
            if updated["expires_at"] <= self.now():
                raise AuthError("The recovered ChatGPT connection needs to refresh again.")
            return updated["access_token"]


def main():
    parser = argparse.ArgumentParser(description="Enroll ChatGPT plan access for the inference pool")
    parser.add_argument("command", choices=("enroll", "status"))
    parser.add_argument("--port", type=int, default=1455)
    args = parser.parse_args()
    auth = SignIn(SecretService())
    try:
        if args.command == "enroll":
            def present(url):
                print("Open this one-time sign-in URL from the computer running the port-forward:", url, sep="\n", flush=True)
            auth.enroll(args.port, present)
            print("ChatGPT plan access enrolled in the pool keyring.")
        else:
            # Expose no claims, access token, or refresh token to the terminal.
            record = auth.store.load()
            if not record or not record.get("credentials"):
                raise AuthError("No ChatGPT plan connection is saved.")
            print("A ChatGPT plan connection is saved.")
    except (AuthError, OSError) as error:
        print(f"ChatGPT enrollment: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
