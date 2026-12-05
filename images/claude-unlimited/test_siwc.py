import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from claude_unlimited import siwc


class MemoryStore:
    def __init__(self, path):
        self.lock_path = path
        self.payload = None

    def save(self, record):
        self.payload = json.dumps(record)

    def load(self):
        return json.loads(self.payload) if self.payload else None


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def rsa_fields(value):
    return b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


@pytest.fixture
def signer():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key().public_numbers()
    keys = {"keys": [{"kid": "test-key", "kty": "RSA", "alg": "RS256", "use": "sig", "n": rsa_fields(public.n), "e": rsa_fields(public.e)}]}

    def sign(**claims):
        header = {"kid": "test-key", "alg": "RS256"}
        data = ".".join(b64(json.dumps(x).encode()) for x in (header, claims)).encode()
        sig = private.sign(data, padding.PKCS1v15(), hashes.SHA256())
        return f"{data.decode()}.{b64(sig)}"

    return sign, keys


def token(instant, signer, *, subject="test-subject", nonce=None, **overrides):
    sign, _ = signer
    claims = {"iss": "https://auth.openai.com", "aud": "oaiapp_test", "iat": instant, "exp": instant + 600, "sub": subject}
    if nonce:
        claims["nonce"] = nonce
    return {
        "access_token": "synthetic-access-token",
        "refresh_token": "synthetic-refresh-token",
        "token_type": "Bearer",
        "scope": "openid offline_access resource.invoke chatgpt.tokens.use.direct",
        "expires_in": 600,
        "id_token": sign(**claims),
        **overrides,
    }


def test_authorization_uses_issued_registration_and_verified_plan_scope(tmp_path, signer):
    from urllib.request import urlopen
    from urllib.parse import urlencode

    store = MemoryStore(tmp_path / "lock")
    now = 1700000000
    seen = {}

    def browser(address):
        query = parse_qs(urlsplit(address).query)
        seen.update({key: values[0] for key, values in query.items()})
        assert seen["client_id"] == "dynamic_agent_client"
        assert seen["ext_agent_host_id"].startswith("urn:uuid:")
        with pytest.raises(Exception, match="HTTP Error 400"):
            urlopen(seen["redirect_uri"] + "?state=wrong", timeout=2)
        query = urlencode({"state": seen["state"], "client_id": "oaiapp_test", "code": "one-time"})
        with urlopen(seen["redirect_uri"] + "?" + query, timeout=2) as response:
            assert response.status == 200
            assert b"one-time" not in response.read()

    def request(url, form=None):
        if form is None:
            return signer[1]
        assert form["client_id"] == "oaiapp_test"
        assert b64(hashlib.sha256(form["code_verifier"].encode()).digest()) == seen["code_challenge"]
        return token(now, signer, nonce=seen["nonce"])

    auth = siwc.SignIn(store, request=request, now=lambda: now)
    auth.enroll(port=0, present=browser)
    assert auth.access_token() == "synthetic-access-token"
    assert store.load()["client_id"] == "oaiapp_test"


def test_refresh_checkpoints_before_signing_key_retrieval_and_recovers(tmp_path, signer):
    store = MemoryStore(tmp_path / "lock")
    now = 1700000000
    store.save({
        "host_id": "urn:uuid:2fb04fe0-1957-4523-9d2f-bd02586a116c",
        "client_id": "oaiapp_test",
        "subject": "test-subject",
        "credentials": {"access_token": "old", "refresh_token": "join-once", "scope": "openid offline_access resource.invoke chatgpt.tokens.use.direct", "expires_at": now},
    })
    attempts = []

    def first_request(url, form=None):
        if form is None:
            raise siwc.AuthError("Signing keys temporarily unavailable")
        attempts.append(form["refresh_token"])
        assert form["grant_type"] == "refresh_token"
        assert "scope" not in form
        return token(now, signer)

    auth = siwc.SignIn(store, request=first_request, now=lambda: now)
    with pytest.raises(siwc.AuthError, match="Signing keys temporarily unavailable"):
        auth.access_token()
    assert store.load()["pending_refresh"]["credentials"]["refresh_token"] == "synthetic-refresh-token"

    def retry_request(url, form=None):
        assert form is None, "an interrupted rotation must not reuse the consumed grant"
        return signer[1]

    resumed = siwc.SignIn(store, request=retry_request, now=lambda: now + 10)
    assert resumed.access_token() == "synthetic-access-token"
    assert attempts == ["join-once"]
    assert "pending_refresh" not in store.load()


def test_claim_verification_rejects_different_nonce(tmp_path, signer):
    instant = 1700000000
    auth = siwc.SignIn(MemoryStore(tmp_path / "lock"), request=lambda url: signer[1], now=lambda: instant)
    wrong = token(instant, signer, nonce="different")
    with pytest.raises(siwc.AuthError, match="identity"):
        auth.verify_identity(wrong["id_token"], "oaiapp_test", instant, "expected")


def test_temporary_refresh_error_stays_on_valid_token_with_backoff(tmp_path):
    store = MemoryStore(tmp_path / "lock")
    instant = 1700000000
    store.save({
        "host_id": "urn:uuid:2fb04fe0-1957-4523-9d2f-bd02586a116c",
        "client_id": "oaiapp_test", "subject": "test-subject",
        "credentials": {"access_token": "old", "refresh_token": "join-once",
                        "scope": "openid offline_access resource.invoke chatgpt.tokens.use.direct", "expires_at": instant + 30},
    })
    refreshes = []

    def request(url, form=None):
        refreshes.append(form)
        raise siwc.Retryable("temporarily unavailable")

    auth = siwc.SignIn(store, request=request, now=lambda: instant)
    assert auth.access_token() == "old"
    assert auth.access_token() == "old"
    assert len(refreshes) == 1


def test_rejected_refresh_preserves_registration_without_using_old_token(tmp_path):
    store = MemoryStore(tmp_path / "lock")
    instant = 1700000000
    store.save({
        "host_id": "urn:uuid:2fb04fe0-1957-4523-9d2f-bd02586a116c",
        "client_id": "oaiapp_test", "subject": "test-subject",
        "credentials": {"access_token": "old", "refresh_token": "join-once",
                        "scope": "openid offline_access resource.invoke chatgpt.tokens.use.direct", "expires_at": instant + 30},
    })

    def rejected(url, form=None):
        raise siwc.GrantRejected("grant revoked")

    auth = siwc.SignIn(store, request=rejected, now=lambda: instant)
    with pytest.raises(siwc.GrantRejected, match="revoked"):
        auth.access_token()
    assert store.load()["client_id"] == "oaiapp_test"
    assert "credentials" not in store.load()


def test_keyring_writes_through_stdin_and_never_copies_secret_to_args(tmp_path, monkeypatch):
    import subprocess

    calls = []
    def fake_run(args, **options):
        calls.append((args, options))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/test-bus")
    monkeypatch.setattr(siwc.subprocess, "run", fake_run)
    siwc.SecretService().save({"refresh_token": "synthetic-fixture"})
    args, options = calls[0]
    assert "synthetic-fixture" not in " ".join(args)
    assert json.loads(options["input"])["refresh_token"] == "synthetic-fixture"
    assert options["capture_output"] is True


def test_refresh_that_loses_plan_scope_retires_the_connection(tmp_path, signer):
    store = MemoryStore(tmp_path / "lock")
    instant = 1700000000
    store.save({
        "host_id": "urn:uuid:2fb04fe0-1957-4523-9d2f-bd02586a116c",
        "client_id": "oaiapp_test", "subject": "test-subject",
        "credentials": {"access_token": "old", "refresh_token": "join-once",
                        "scope": "openid offline_access resource.invoke chatgpt.tokens.use.direct", "expires_at": instant},
    })
    auth = siwc.SignIn(store, request=lambda url, form: token(instant, signer, scope="openid offline_access"), now=lambda: instant)
    with pytest.raises(siwc.AuthError, match="plan access"):
        auth.access_token()
    assert store.load()["client_id"] == "oaiapp_test"
    assert "credentials" not in store.load()
