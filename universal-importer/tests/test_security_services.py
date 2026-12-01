"""Tests for the security helpers (fully offline, no network calls)."""
from __future__ import annotations

import base64
import copy
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import crypto, security  # noqa: E402

LEGACY_PLAIN = "legacy-secret-1234"
LEGACY_BARE = base64.urlsafe_b64encode(LEGACY_PLAIN.encode("utf-8")).decode("ascii")


def test_v1_fallback_decrypt():
    """Old app.py values (bare base64) and explicit v1 values still decrypt."""
    assert crypto.decrypt_secret(LEGACY_BARE) == LEGACY_PLAIN
    assert crypto.decrypt_secret(crypto.V1_PREFIX + LEGACY_BARE) == LEGACY_PLAIN
    assert crypto.decrypt_secret("") == ""
    assert crypto.decrypt_secret("not-valid-base64!!") == ""


def test_v2_roundtrip():
    if crypto.current_scheme() != "v2":
        pytest.skip("no strong crypto backend available in this environment")
    secret = "super-tajní-tajnost-1234"
    token = crypto.encrypt_secret(secret)
    assert token.startswith("v2:")
    assert secret not in token
    assert crypto.decrypt_secret(token) == secret
    assert crypto.encrypt_secret("") == ""


def test_mask_secret():
    secret = "abcdEFGH1234"
    assert crypto.mask_secret(crypto.encrypt_secret(secret)) == "****1234"
    assert crypto.mask_secret(LEGACY_BARE) == "****1234"
    assert crypto.mask_secret("") == ""
    assert crypto.mask_secret("plain-api-key") == "****-key"


def test_rotate_secrets():
    second_plain = "drugi-tajni-kljuc-abcd"
    second_bare = base64.urlsafe_b64encode(second_plain.encode("utf-8")).decode("ascii")
    old_values = [LEGACY_BARE, crypto.V1_PREFIX + second_bare, ""]
    rotated = crypto.rotate_secrets(old_values)

    prefix = "v2:" if crypto.current_scheme() == "v2" else crypto.V1_PREFIX
    assert all(value.startswith(prefix) for value in rotated[:2])
    assert rotated[2] == ""
    assert [crypto.decrypt_secret(value) for value in rotated[:2]] == [
        LEGACY_PLAIN,
        second_plain,
    ]

    if crypto.current_scheme() == "v2":
        once = crypto.encrypt_secret("rotate-me")
        twice = crypto.encrypt_secret(once, rotate=True)
        assert twice.startswith("v2:")
        assert crypto.decrypt_secret(twice) == "rotate-me"


def test_persistent_key_prefers_fernet_over_process_dpapi(monkeypatch):
    monkeypatch.setenv("UI_SECRET_KEY", "pytest-persistent-key-1234567890")
    monkeypatch.delenv("UI_SECRET_BACKEND", raising=False)
    monkeypatch.setattr(crypto, "_BACKENDS", None)
    names = [backend.name for backend in crypto._backends()]
    assert names
    if "fernet" in names:
        assert names[0] == "fernet"


def test_secret_backend_override_is_honoured(monkeypatch):
    monkeypatch.setenv("UI_SECRET_BACKEND", "dpapi")
    monkeypatch.setattr(crypto, "_BACKENDS", None)
    names = [backend.name for backend in crypto._backends()]
    assert names
    assert names[0] == ("dpapi" if "dpapi" in names else "fernet")


@pytest.mark.parametrize("url", [
    "https://example.com/path?q=1",
    "http://8.8.8.8/",
])
def test_public_urls_allowed(url):
    assert security.is_safe_target_url(url) == (True, "")


@pytest.mark.parametrize("url", [
    "http://localhost:8080/form",
    "http://127.0.0.1/",
    "http://10.1.2.3/",
    "http://172.16.0.1/",
    "http://172.31.255.254/",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data",
    "http://[::1]/",
    "http://0.0.0.0/",
    "http://2130706433/",  # integer-encoded 127.0.0.1
])
def test_private_urls_blocked_unless_allowed(url):
    allowed, reason = security.is_safe_target_url(url)
    assert allowed is False
    assert reason
    assert security.is_safe_target_url(url, allow_private=True) == (True, "")


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://example.com/file",
    "javascript:alert(1)",
    "http://user:password@example.com/",
])
def test_unsafe_schemes_and_userinfo_blocked(url):
    assert security.is_safe_target_url(url)[0] is False
    assert security.is_safe_target_url(url, allow_private=True)[0] is False


class _FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_rate_limiter_sliding_window():
    clock = _FakeClock()
    limiter = security.RateLimiter(clock=clock)

    assert limiter.allow("user-1", 2, 10) == (True, 1)
    assert limiter.allow("user-1", 2, 10) == (True, 0)
    assert limiter.allow("user-1", 2, 10) == (False, 0)
    assert limiter.allow("user-2", 1, 10) == (True, 0)

    clock.now += 5
    assert limiter.allow("user-1", 2, 10) == (False, 0)
    clock.now += 5.1  # the two original hits (t=1000) leave the window
    assert limiter.allow("user-1", 2, 10) == (True, 1)


def test_rate_limiter_is_thread_safe():
    limiter = security.RateLimiter()

    def attempt(_: int) -> bool:
        return limiter.allow("shared", 5, 60)[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(50)))
    assert sum(results) == 5


def test_audit_chain_valid_and_tampered():
    first_payload = {"action": "login", "user": "željko", "ok": True}
    second_payload = {"action": "export", "rows": 2}
    first_hash = security.audit_hash("", first_payload)
    second_hash = security.audit_hash(first_hash, second_payload)
    entries = [
        {"payload": first_payload, "hash": first_hash, "prev_hash": ""},
        {"payload": second_payload, "hash": second_hash, "prev_hash": first_hash},
    ]

    assert security.verify_chain(entries) == (True, "")
    assert security.audit_hash("", {"b": 1, "a": 2}) == security.audit_hash(
        "", {"a": 2, "b": 1}
    )

    tampered_payload = copy.deepcopy(entries)
    tampered_payload[1]["payload"] = {"action": "export", "rows": 99}
    ok, reason = security.verify_chain(tampered_payload)
    assert ok is False and "1" in reason

    tampered_hash = copy.deepcopy(entries)
    tampered_hash[0]["hash"] = "0" * 64
    ok, reason = security.verify_chain(tampered_hash)
    assert ok is False and "0" in reason

    broken_link = copy.deepcopy(entries)
    broken_link[1]["prev_hash"] = "f" * 64
    ok, reason = security.verify_chain(broken_link)
    assert ok is False and "1" in reason
