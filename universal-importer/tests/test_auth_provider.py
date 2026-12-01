"""Offline tests for OIDC/PKCE, TOTP MFA and tenant isolation helpers.

No test touches the network: ``urlopen`` is replaced with a route-based fake,
and JWTs are signed with a locally generated RSA key. Tenant tests use a
temporary SQLite database.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import auth_provider, mfa, tenants  # noqa: E402

ISSUER = "https://idp.example.test/realms/demo"
CLIENT_ID = "ui-client"
CLIENT_SECRET = "client-secret-value"
REDIRECT_URI = "https://app.example.test/api/auth/oidc/callback"
OIDC_ENV_VARS = (
    "UI_OIDC_ENABLED",
    "UI_OIDC_ISSUER",
    "UI_OIDC_CLIENT_ID",
    "UI_OIDC_CLIENT_SECRET",
    "UI_OIDC_REDIRECT_URI",
    "UI_OIDC_DISCOVERY_URL",
    "UI_OIDC_JWKS_URL",
    "UI_OIDC_AUDIENCE",
    "UI_OIDC_SCOPES",
    "UI_OIDC_TIMEOUT",
    "UI_OIDC_LEEWAY",
)


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def discovery_doc() -> dict[str, str]:
    return {
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/authorize",
        "token_endpoint": ISSUER + "/token",
        "jwks_uri": ISSUER + "/jwks",
    }


class _Response:
    """Minimal urlopen response supporting read() and close()."""

    def __init__(self, body: object) -> None:
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        pass


def _install_fake_urlopen(monkeypatch: pytest.MonkeyPatch, routes: dict[str, object]) -> list[dict]:
    calls: list[dict] = []

    def fake(request, timeout=None):
        url = getattr(request, "full_url", str(request))
        calls.append({
            "url": url,
            "data": getattr(request, "data", None),
            "headers": dict(getattr(request, "headers", {})),
            "method": request.get_method() if hasattr(request, "get_method") else "GET",
            "timeout": timeout,
        })
        for fragment, body in routes.items():
            if fragment in url:
                return _Response(body)
        raise AssertionError(f"Unexpected request to {url}")

    monkeypatch.setattr(auth_provider, "urlopen", fake)
    return calls


@pytest.fixture
def oidc_env(monkeypatch: pytest.MonkeyPatch):
    for name in OIDC_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("UI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("UI_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("UI_OIDC_REDIRECT_URI", REDIRECT_URI)
    auth_provider.clear_cache()
    yield
    auth_provider.clear_cache()


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwk_for(key, kid: str = "key-1") -> dict[str, str]:
    numbers = key.public_key().public_numbers()
    n = numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")
    e = numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")
    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256", "n": _b64e(n), "e": _b64e(e)}


def sign_jwt(claims: dict, key, *, kid: str = "key-1", header: dict | None = None) -> str:
    protected = {"alg": "RS256", "typ": "JWT", "kid": kid}
    if header:
        protected.update(header)
    first = _b64e(json.dumps(protected, separators=(",", ":")).encode("utf-8"))
    second = _b64e(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signature = key.sign((first + "." + second).encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return first + "." + second + "." + _b64e(signature)


def base_claims(**overrides) -> dict:
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "user-42",
        "nonce": "nonce-1",
        "iat": 1000,
        "exp": 2000,
    }
    claims.update(overrides)
    return claims


# ---------------------------------------------------------------------------
# PKCE / authorization code
# ---------------------------------------------------------------------------

def test_pkce_challenge_known_vector():
    """RFC 7636 Appendix B S256 vector."""
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert auth_provider.pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    with pytest.raises(auth_provider.OIDCConfigurationError):
        auth_provider.pkce_challenge("too-short")


def test_authorize_url_uses_discovery_and_never_leaks_verifier(oidc_env, monkeypatch):
    calls = _install_fake_urlopen(monkeypatch, {"/.well-known/openid-configuration": discovery_doc()})
    request = auth_provider.new_authorization_request()

    url = auth_provider.authorize_url(request)
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https" and parsed.netloc == "idp.example.test"
    assert parsed.path == "/realms/demo/authorize"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["scope"] == ["openid profile email"]
    assert query["state"] == [request["state"]]
    assert query["nonce"] == [request["nonce"]]
    assert query["code_challenge"] == [request["code_challenge"]]
    assert query["code_challenge_method"] == ["S256"]
    assert "code_verifier" not in query
    assert len(request["code_verifier"]) >= 43
    assert "openid-configuration" in calls[0]["url"]


def test_authorize_url_does_not_allow_pkce_downgrade(oidc_env, monkeypatch):
    _install_fake_urlopen(monkeypatch, {"/.well-known/openid-configuration": discovery_doc()})
    request = auth_provider.new_authorization_request()
    url = auth_provider.authorize_url(request, extra_params={
        "code_challenge_method": "plain",
        "redirect_uri": "https://evil.example.test/cb",
        "prompt": "login",
    })
    query = parse_qs(urlsplit(url).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["prompt"] == ["login"]


def test_exchange_code_posts_pkce_verifier_and_secret(oidc_env, monkeypatch):
    calls = _install_fake_urlopen(monkeypatch, {
        "/.well-known/openid-configuration": discovery_doc(),
        "/token": {"access_token": "access-123", "token_type": "Bearer", "id_token": "unused"},
    })
    request = auth_provider.new_authorization_request()

    tokens = auth_provider.exchange_code("code-abc", request=request)
    assert tokens["access_token"] == "access-123"
    token_call = next(call for call in calls if call["url"] == ISSUER + "/token")
    assert token_call["method"] == "POST"
    assert token_call["headers"]["Content-type"] == "application/x-www-form-urlencoded"
    body = parse_qs(token_call["data"].decode("utf-8"))
    assert body["grant_type"] == ["authorization_code"]
    assert body["code"] == ["code-abc"]
    assert body["code_verifier"] == [request["code_verifier"]]
    assert body["redirect_uri"] == [REDIRECT_URI]
    assert body["client_secret"] == [CLIENT_SECRET]


def test_exchange_code_reports_provider_error(oidc_env, monkeypatch):
    _install_fake_urlopen(monkeypatch, {
        "/.well-known/openid-configuration": discovery_doc(),
        "/token": {"error": "invalid_grant", "error_description": "expired code"},
    })
    with pytest.raises(auth_provider.TokenExchangeError, match="invalid_grant"):
        auth_provider.exchange_code("bad-code", code_verifier="v" * 50)


def test_discovery_failure_has_clear_error(oidc_env, monkeypatch):
    def boom(request, timeout=None):
        raise URLError("connection refused")

    monkeypatch.setattr(auth_provider, "urlopen", boom)
    with pytest.raises(auth_provider.DiscoveryError, match="Could not fetch OIDC discovery document"):
        auth_provider.fetch_discovery()


def test_discovery_rejects_issuer_mismatch(oidc_env, monkeypatch):
    document = discovery_doc()
    document["issuer"] = "https://attacker.example.test"
    _install_fake_urlopen(monkeypatch, {"/.well-known/openid-configuration": document})
    with pytest.raises(auth_provider.DiscoveryError, match="issuer mismatch"):
        auth_provider.fetch_discovery()


# ---------------------------------------------------------------------------
# ID token verification
# ---------------------------------------------------------------------------

def test_verify_id_token_accepts_valid_rs256_token(oidc_env, rsa_key):
    jwks = {"keys": [jwk_for(rsa_key)]}
    at_hash = _b64e(hashlib.sha256(b"access-123").digest()[:16])
    token = sign_jwt(base_claims(at_hash=at_hash), rsa_key)

    claims = auth_provider.verify_id_token(
        token,
        nonce="nonce-1",
        discovery=discovery_doc(),
        jwks=jwks,
        access_token="access-123",
        now=1500,
    )
    assert claims["sub"] == "user-42"
    assert claims["iss"] == ISSUER


@pytest.mark.parametrize("mutation", [
    "expired",
    "wrong_audience",
    "wrong_issuer",
    "wrong_nonce",
    "future_nbf",
    "missing_exp",
    "bad_signature",
    "alg_none",
    "alg_hs256",
    "unknown_kid",
    "at_hash_mismatch",
])
def test_verify_id_token_rejects_bad_tokens(oidc_env, rsa_key, mutation):
    jwks = {"keys": [jwk_for(rsa_key)]}
    claims = base_claims()
    header: dict[str, str] | None = None
    at_hash = _b64e(hashlib.sha256(b"access-123").digest()[:16])
    access_token = None

    if mutation == "expired":
        claims["exp"] = 1000
    elif mutation == "wrong_audience":
        claims["aud"] = "another-client"
    elif mutation == "wrong_issuer":
        claims["iss"] = ISSUER + "/evil"
    elif mutation == "future_nbf":
        claims["nbf"] = 3000
    elif mutation == "missing_exp":
        claims.pop("exp")
    elif mutation == "at_hash_mismatch":
        claims["at_hash"] = _b64e(b"wrong-hash-value-123")
        access_token = "access-123"
    elif mutation == "alg_none":
        header = {"alg": "none"}
    elif mutation == "alg_hs256":
        header = {"alg": "HS256"}
    elif mutation == "unknown_kid":
        header = {"kid": "unknown-key"}

    token = sign_jwt(claims, rsa_key, header=header)
    if mutation == "bad_signature":
        token = token[:-1] + ("A" if token[-1] != "A" else "B")

    with pytest.raises(auth_provider.TokenValidationError):
        auth_provider.verify_id_token(
            token,
            nonce="different-nonce" if mutation == "wrong_nonce" else "nonce-1",
            discovery=discovery_doc(),
            jwks=jwks,
            access_token=access_token,
            now=1500,
        )


def test_provider_status_is_enabled_and_never_contains_secret(monkeypatch):
    for name in OIDC_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    auth_provider.clear_cache()
    assert auth_provider.oidc_enabled() is False
    assert auth_provider.provider_status()["enabled"] is False

    monkeypatch.setenv("UI_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("UI_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("UI_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("UI_OIDC_REDIRECT_URI", REDIRECT_URI)
    status = auth_provider.provider_status()
    assert status["enabled"] is True
    assert status["issuer"] == ISSUER
    assert status["client_secret_configured"] is True
    assert CLIENT_SECRET not in json.dumps(status)

    monkeypatch.setenv("UI_OIDC_ENABLED", "0")
    assert auth_provider.oidc_enabled() is False


# ---------------------------------------------------------------------------
# TOTP / backup codes
# ---------------------------------------------------------------------------

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # ASCII "12345678901234567890"


@pytest.mark.parametrize("timestamp, expected8", [
    (59, "94287082"),
    (1111111109, "07081804"),
    (1111111111, "14050471"),
    (1234567890, "89005924"),
    (2000000000, "69279037"),
    (20000000000, "65353130"),
])
def test_totp_rfc6238_sha1_vectors(timestamp, expected8):
    assert mfa.totp_at(RFC_SECRET, timestamp, digits=8) == expected8
    assert mfa.totp_at(RFC_SECRET, timestamp) == expected8[-6:]


@pytest.mark.parametrize("counter, expected", [
    (0, 755224), (1, 287082), (2, 359152), (3, 969429), (4, 338314),
    (5, 254676), (6, 287922), (7, 162583), (8, 399871), (9, 520489),
])
def test_hotp_rfc4226_vectors(counter, expected):
    assert mfa.hotp(RFC_SECRET, counter) == expected


def test_totp_window_and_step_tracking():
    center = 1111111109
    assert mfa.verify_totp(RFC_SECRET, "081804", now=center)
    assert mfa.verify_totp(RFC_SECRET, "050471", now=center)
    assert mfa.totp_counter(RFC_SECRET, "081804", now=center) == center // 30
    assert not mfa.verify_totp(RFC_SECRET, "287082", now=center)
    assert mfa.verify_totp(RFC_SECRET, "081804", now=center, window=0)
    assert not mfa.verify_totp(RFC_SECRET, "050471", now=center, window=0)
    assert mfa.verify_totp(RFC_SECRET, "07081804", now=center, digits=8)
    assert not mfa.verify_totp(RFC_SECRET, "94287082", now=center, digits=8)


def test_generated_secret_and_provisioning_uri():
    secret = mfa.generate_secret()
    assert len(secret) == 32 and secret == secret.upper() and "=" not in secret
    uri = mfa.provisioning_uri(secret, account_name="user@example.test", issuer_name="Acme")
    parsed = urlsplit(uri)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "otpauth" and parsed.netloc == "totp"
    assert unquote(parsed.path) == "/Acme:user@example.test"
    assert query["secret"] == [secret]
    assert query["issuer"] == ["Acme"]
    assert query["algorithm"] == ["SHA1"]
    assert query["digits"] == ["6"]
    assert query["period"] == ["30"]
    assert mfa.verify_totp(secret, mfa.totp(secret, now=1234567890), now=1234567890)


def test_backup_codes_are_hashed_and_verifiable():
    codes = mfa.generate_backup_codes(8)
    assert len(codes) == 8
    assert all(re.fullmatch(r"[0-9A-F]{4}-[0-9A-F]{4}", code) for code in codes)
    hashes = [mfa.hash_backup_code(code) for code in codes]
    assert all(len(digest) == 64 and code.lower() not in digest for code, digest in zip(codes, hashes))
    assert mfa.verify_backup_code(codes[0], hashes)
    assert mfa.verify_backup_code(codes[1].lower().replace("-", ""), hashes)
    assert mfa.match_backup_code(codes[2], hashes) == 2
    assert not mfa.verify_backup_code("0000-0000", hashes)
    assert not mfa.verify_backup_code("not-a-code", hashes)


# ---------------------------------------------------------------------------
# Tenant isolation
# ---------------------------------------------------------------------------

@pytest.fixture
def tenant_db(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "tenants.db")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'editor',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE targets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE import_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_id INTEGER,
            created_at TEXT NOT NULL
        );
    """)
    yield conn
    conn.close()


def _add_user(conn: sqlite3.Connection, name: str, tenant_id: int | None) -> int:
    cursor = conn.execute(
        "INSERT INTO users (username, password_hash, role, created_at, tenant_id) VALUES (?, ?, ?, ?, ?)",
        (name, "hash", "editor", "2026-01-01T00:00:00+00:00", tenant_id),
    )
    return int(cursor.lastrowid)


def test_ensure_tenant_schema_is_idempotent(tenant_db):
    tenants.ensure_tenant_schema(tenant_db)
    first = tenants.create_tenant(tenant_db, "Alpha")
    tenants.ensure_tenant_schema(tenant_db)

    for table in ("users", "targets", "import_jobs"):
        columns = {row[1] for row in tenant_db.execute(f"PRAGMA table_info({table})")}
        assert "tenant_id" in columns
    rows = tenant_db.execute("SELECT id, name FROM tenants WHERE id = ?", (first["id"],)).fetchone()
    assert rows["name"] == "Alpha"


def test_tenant_crud_and_cross_tenant_access_is_denied(tenant_db):
    tenants.ensure_tenant_schema(tenant_db)
    alpha = tenants.create_tenant(tenant_db, "Alpha")
    beta = tenants.create_tenant(tenant_db, "Beta")
    assert alpha["id"] != beta["id"]

    with pytest.raises(tenants.TenantExistsError):
        tenants.create_tenant(tenant_db, "Alpha")
    with pytest.raises(tenants.TenantError):
        tenants.create_tenant(tenant_db, "   ")

    user_a = _add_user(tenant_db, "alice", alpha["id"])
    user_b = _add_user(tenant_db, "bob", beta["id"])
    user_none = _add_user(tenant_db, "carol", None)
    assert tenants.tenant_for_user(tenant_db, user_a) == alpha["id"]
    assert tenants.tenant_for_user(tenant_db, user_none) is None
    with pytest.raises(tenants.TenantError):
        tenants.tenant_for_user(tenant_db, 99999)

    target_a = tenant_db.execute(
        "INSERT INTO targets (name, created_at, tenant_id) VALUES (?, ?, ?)",
        ("target-a", "2026-01-01", alpha["id"]),
    ).lastrowid
    target_b = tenant_db.execute(
        "INSERT INTO targets (name, created_at, tenant_id) VALUES (?, ?, ?)",
        ("target-b", "2026-01-01", beta["id"]),
    ).lastrowid
    job_b = tenant_db.execute(
        "INSERT INTO import_jobs (target_id, created_at, tenant_id) VALUES (?, ?, ?)",
        (target_b, "2026-01-01", beta["id"]),
    ).lastrowid
    legacy = tenant_db.execute(
        "INSERT INTO targets (name, created_at, tenant_id) VALUES (?, ?, NULL)", ("legacy", "2026-01-01")
    ).lastrowid

    assert tenants.assert_tenant_access(tenant_db, user_a, "target", target_a) is True
    assert tenants.can_access_tenant_resource(tenant_db, user_a, "target", target_a) is True
    assert tenants.can_access_tenant_resource(tenant_db, user_a, "target", target_b) is False
    assert tenants.can_access_tenant_resource(tenant_db, user_b, "target", target_a) is False

    with pytest.raises(tenants.TenantAccessError):
        tenants.assert_tenant_access(tenant_db, user_a, "import_job", job_b)
    with pytest.raises(tenants.TenantAccessError):
        tenants.assert_tenant_access(tenant_db, user_none, "target", target_a)
    with pytest.raises(tenants.TenantAccessError):
        tenants.assert_tenant_access(tenant_db, user_a, "target", legacy)
    with pytest.raises(tenants.TenantAccessError):
        tenants.assert_tenant_access(tenant_db, user_a, "target", 987654)
    with pytest.raises(tenants.TenantError):
        tenants.assert_tenant_access(tenant_db, user_a, "targets; DROP TABLE users", 1)


def test_tenant_values_are_parameterized(tenant_db):
    tenants.ensure_tenant_schema(tenant_db)
    hostile = "O'Brien; DROP TABLE tenants; --"
    created = tenants.create_tenant(tenant_db, hostile)
    row = tenant_db.execute("SELECT name FROM tenants WHERE id = ?", (created["id"],)).fetchone()
    assert row["name"] == hostile
    assert tenant_db.execute("SELECT COUNT(*) FROM tenants").fetchone()[0] == 1
