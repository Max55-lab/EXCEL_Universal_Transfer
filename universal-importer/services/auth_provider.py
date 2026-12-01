"""Optional OIDC login helpers (authorization code + PKCE, JWKS verification).

The module keeps no login state: the caller stores the record returned by
:func:`new_authorization_request` in the user session, sends the user to
:func:`authorize_url`, and on the callback passes that record to
:func:`exchange_code` and :func:`verify_id_token`.

Configuration is read from the environment on every call:

``UI_OIDC_ENABLED``
    Set to ``0``/``false``/``no``/``off`` to disable OIDC explicitly (default on).
``UI_OIDC_ISSUER``
    Issuer URL; required. ``/.well-known/openid-configuration`` is appended
    unless ``UI_OIDC_DISCOVERY_URL`` is set.
``UI_OIDC_CLIENT_ID`` / ``UI_OIDC_CLIENT_SECRET``
    Client credentials; the secret is optional for public PKCE clients.
``UI_OIDC_REDIRECT_URI``
    Callback URL registered with the provider.
``UI_OIDC_SCOPES``, ``UI_OIDC_AUDIENCE``, ``UI_OIDC_JWKS_URL``,
``UI_OIDC_TIMEOUT``, ``UI_OIDC_LEEWAY``
    Optional overrides (defaults: ``openid profile email``, client id,
    discovery ``jwks_uri``, 10 seconds, 60 seconds).

All network access goes through the module-level ``urlopen`` name, so tests can
replace it with a fake. Only RS256 ID tokens signed by a JWKS RSA key are
accepted; ``alg=none``, symmetric algorithms, unknown ``kid`` values, and bad
``iss``/``aud``/``exp``/``nbf``/``nonce`` claims are rejected with an
:class:`OIDCError` subclass that never includes token contents.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

try:  # requirements.txt pins cryptography, but keep a clear failure message.
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    _CRYPTO_ERROR: Exception | None = None
except ImportError as exc:  # pragma: no cover - depends on the environment
    InvalidSignature = Exception  # type: ignore[assignment,misc]
    hashes = padding = rsa = None  # type: ignore[assignment]
    _CRYPTO_ERROR = exc

DEFAULT_SCOPES = "openid profile email"
CACHE_TTL_SECONDS = 300.0
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_LEEWAY_SECONDS = 60.0

_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_JWKS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


class OIDCError(RuntimeError):
    """Base class for configuration, network and token validation failures."""


class OIDCConfigurationError(OIDCError):
    """Required configuration is missing or invalid."""


class DiscoveryError(OIDCError):
    """Discovery/JWKS document could not be fetched or is malformed."""


class TokenExchangeError(OIDCError):
    """The token endpoint rejected the authorization code."""


class TokenValidationError(OIDCError):
    """An ID token failed signature or claim validation."""


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _issuer() -> str:
    return _env("UI_OIDC_ISSUER").rstrip("/")


def _client_id() -> str:
    return _env("UI_OIDC_CLIENT_ID")


def _client_secret() -> str:
    return _env("UI_OIDC_CLIENT_SECRET")


def _redirect_uri() -> str:
    return _env("UI_OIDC_REDIRECT_URI")


def _scopes() -> str:
    return _env("UI_OIDC_SCOPES", DEFAULT_SCOPES)


def _audience() -> str:
    return _env("UI_OIDC_AUDIENCE") or _client_id()


def _timeout() -> float:
    try:
        value = float(_env("UI_OIDC_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS)))
    except ValueError as exc:
        raise OIDCConfigurationError("UI_OIDC_TIMEOUT must be a number") from exc
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _leeway() -> float:
    try:
        value = float(_env("UI_OIDC_LEEWAY", str(DEFAULT_LEEWAY_SECONDS)))
    except ValueError as exc:
        raise OIDCConfigurationError("UI_OIDC_LEEWAY must be a number") from exc
    return max(0.0, value)


def clear_cache() -> None:
    """Forget cached discovery/JWKS documents (call after config changes)."""
    _DISCOVERY_CACHE.clear()
    _JWKS_CACHE.clear()


def oidc_enabled() -> bool:
    """True when an issuer and client id are configured and OIDC is not disabled."""
    return (
        _flag("UI_OIDC_ENABLED", True)
        and bool(_issuer())
        and bool(_client_id())
    )


def provider_status() -> dict[str, Any]:
    """Non-secret, network-free summary for an admin/status endpoint."""
    issuer = _issuer()
    discovery = _env("UI_OIDC_DISCOVERY_URL")
    return {
        "enabled": oidc_enabled(),
        "issuer": issuer,
        "discovery_url": discovery or (issuer + "/.well-known/openid-configuration" if issuer else ""),
        "client_id": _client_id(),
        "client_id_configured": bool(_client_id()),
        "client_secret_configured": bool(_client_secret()),
        "redirect_uri": _redirect_uri(),
        "scopes": _scopes(),
        "audience": _audience(),
        "jwks_url_override": _env("UI_OIDC_JWKS_URL"),
        "timeout_seconds": _timeout(),
        "leeway_seconds": _leeway(),
    }


# ---------------------------------------------------------------------------
# Encoding / HTTP helpers
# ---------------------------------------------------------------------------

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str, *, label: str = "value") -> bytes:
    if not isinstance(text, str) or not text:
        raise TokenValidationError(f"Empty {label}")
    padded = text + "=" * (-len(text) % 4)
    try:
        decoded = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise TokenValidationError(f"Invalid base64url in {label}") from exc
    # base64 ignores the unused padding bits of the final character, so two
    # different textual signatures can decode to the same bytes.  JWTs are
    # canonical base64url: reject such aliases before signature verification.
    if _b64e(decoded) != text.rstrip("="):
        raise TokenValidationError(f"Non-canonical base64url in {label}")
    return decoded


def _decode_json_segment(segment: str, label: str) -> dict[str, Any]:
    try:
        obj = json.loads(_b64d(segment, label=label).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise TokenValidationError(f"Invalid ID token {label}: {exc}") from exc
    if not isinstance(obj, dict):
        raise TokenValidationError(f"ID token {label} must be a JSON object")
    return obj


def _validate_http_url(value: Any, label: str) -> str:
    url = str(value or "").strip()
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as exc:
        raise DiscoveryError(f"Invalid {label} URL: {exc}") from exc
    if parts.scheme.lower() not in {"http", "https"} or not host:
        raise DiscoveryError(f"Invalid {label} URL (http/https required)")
    if parts.username is not None or parts.password is not None:
        raise DiscoveryError(f"Invalid {label} URL (userinfo is not allowed)")
    return url


def _read_json(
    url: str,
    *,
    label: str,
    error_type: type[OIDCError],
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    request = Request(
        url,
        data=data,
        headers=headers or {"Accept": "application/json"},
        method="POST" if data is not None else "GET",
    )
    try:
        response = urlopen(request, timeout=_timeout())
        try:
            payload = response.read()
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
    except OIDCError:
        raise
    except Exception as exc:
        raise error_type(f"Could not {label}: {exc}") from exc
    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise error_type(f"Invalid encoding in {label} response") from exc
    elif isinstance(payload, str):
        text = payload
    else:
        raise error_type(f"Invalid {label} response body")
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise error_type(f"Invalid JSON in {label} response") from exc
    if not isinstance(obj, dict):
        raise error_type(f"{label} response must be a JSON object")
    return obj


# ---------------------------------------------------------------------------
# Discovery and JWKS
# ---------------------------------------------------------------------------

def fetch_discovery(*, issuer: str | None = None, refresh: bool = False) -> dict[str, Any]:
    """Fetch (and briefly cache) the provider discovery document."""
    expected = (issuer or _issuer()).rstrip("/")
    override = _env("UI_OIDC_DISCOVERY_URL")
    url = override or (expected + "/.well-known/openid-configuration")
    if not override and not expected:
        raise OIDCConfigurationError("UI_OIDC_ISSUER is not configured")
    _validate_http_url(url, "discovery")

    cached = _DISCOVERY_CACHE.get(url)
    if cached and not refresh and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
        return dict(cached[1])

    document = _read_json(url, label="fetch OIDC discovery document", error_type=DiscoveryError)
    found_issuer = str(document.get("issuer") or "").rstrip("/")
    if not found_issuer or found_issuer != expected:
        raise DiscoveryError(
            f"Discovery issuer mismatch: expected {expected!r}, got {found_issuer!r}"
        )
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        document[key] = _validate_http_url(document.get(key), key)
    _DISCOVERY_CACHE[url] = (time.monotonic(), dict(document))
    return document


def fetch_jwks(*, discovery: dict[str, Any] | None = None, refresh: bool = False) -> dict[str, Any]:
    """Fetch (and briefly cache) the provider's RSA signing keys."""
    metadata = discovery or fetch_discovery()
    uri = _env("UI_OIDC_JWKS_URL") or str(metadata.get("jwks_uri") or "")
    if not uri:
        raise DiscoveryError("Discovery document has no jwks_uri")
    _validate_http_url(uri, "jwks_uri")

    cached = _JWKS_CACHE.get(uri)
    if cached and not refresh and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
        return dict(cached[1])

    document = _read_json(uri, label="fetch OIDC JWKS", error_type=DiscoveryError)
    if not isinstance(document.get("keys"), list):
        raise DiscoveryError("JWKS document has no keys array")
    _JWKS_CACHE[uri] = (time.monotonic(), dict(document))
    return document


# ---------------------------------------------------------------------------
# PKCE and the authorization-code flow
# ---------------------------------------------------------------------------

def pkce_challenge(verifier: str) -> str:
    """Return the RFC 7636 S256 challenge (base64url SHA-256, no padding)."""
    if not isinstance(verifier, str) or not (43 <= len(verifier) <= 128):
        raise OIDCConfigurationError("PKCE verifier must be 43-128 characters")
    if any(ord(char) < 0x21 or ord(char) > 0x7E for char in verifier):
        raise OIDCConfigurationError("PKCE verifier contains invalid characters")
    return _b64e(hashlib.sha256(verifier.encode("ascii")).digest())


def new_authorization_request() -> dict[str, str]:
    """Create state, nonce and a fresh PKCE verifier/challenge pair.

    Store the whole dict server-side (keyed by ``state``) until the callback;
    never send ``code_verifier`` to the browser.
    """
    verifier = secrets.token_urlsafe(64)
    return {
        "state": secrets.token_urlsafe(32),
        "nonce": secrets.token_urlsafe(32),
        "code_verifier": verifier,
        "code_challenge": pkce_challenge(verifier),
        "code_challenge_method": "S256",
    }


def authorize_url(
    request: dict[str, Any],
    *,
    discovery: dict[str, Any] | None = None,
    extra_params: dict[str, str] | None = None,
) -> str:
    """Build the provider authorization URL for a stored request record."""
    client_id = _client_id()
    redirect_uri = _redirect_uri()
    if not client_id or not redirect_uri:
        raise OIDCConfigurationError("UI_OIDC_CLIENT_ID and UI_OIDC_REDIRECT_URI are required")
    state = str(request.get("state") or "")
    challenge = str(request.get("code_challenge") or "")
    nonce = str(request.get("nonce") or "")
    if not state or not challenge:
        raise OIDCConfigurationError("Authorization request is missing state or code_challenge")

    metadata = discovery or fetch_discovery()
    endpoint = _validate_http_url(metadata.get("authorization_endpoint"), "authorization_endpoint")

    params: dict[str, str] = {}
    if extra_params:
        for key, value in extra_params.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise OIDCConfigurationError("OIDC extra parameters must be strings")
            params[key] = value
    # Core parameters always win: callers cannot downgrade PKCE or redirect URI.
    params.update({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": _scopes(),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    if nonce:
        params["nonce"] = nonce
    return endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)


def exchange_code(
    code: str,
    *,
    request: dict[str, Any] | None = None,
    code_verifier: str | None = None,
    discovery: dict[str, Any] | None = None,
    require_id_token: bool = True,
) -> dict[str, Any]:
    """Exchange an authorization code for tokens, proving the PKCE verifier."""
    client_id = _client_id()
    redirect_uri = _redirect_uri()
    if not code or not client_id or not redirect_uri:
        raise OIDCConfigurationError("code, UI_OIDC_CLIENT_ID and UI_OIDC_REDIRECT_URI are required")
    verifier = str((request or {}).get("code_verifier") or code_verifier or "")
    if not verifier:
        raise OIDCConfigurationError("Missing PKCE code_verifier for token exchange")

    metadata = discovery or fetch_discovery()
    endpoint = _validate_http_url(metadata.get("token_endpoint"), "token_endpoint")
    params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    secret = _client_secret()
    methods = metadata.get("token_endpoint_auth_methods_supported")
    use_basic = bool(secret) and isinstance(methods, list) and methods and all(
        method != "client_secret_post" for method in methods
    )
    if secret and use_basic:
        credentials = quote(client_id, safe="") + ":" + quote(secret, safe="")
        headers["Authorization"] = "Basic " + base64.b64encode(credentials.encode("utf-8")).decode("ascii")
    elif secret:
        params["client_secret"] = secret

    body = urlencode(params).encode("utf-8")
    tokens = _read_json(
        endpoint,
        label="exchange authorization code",
        error_type=TokenExchangeError,
        data=body,
        headers=headers,
    )
    if "error" in tokens:
        code_error = str(tokens.get("error") or "unknown error")
        detail = str(tokens.get("error_description") or "").strip()
        message = f"Token endpoint rejected the code: {code_error}"
        if detail:
            message += f" ({detail})"
        raise TokenExchangeError(message)
    if not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
        raise TokenExchangeError("Token response has no access_token")
    if require_id_token and (not isinstance(tokens.get("id_token"), str) or not tokens["id_token"]):
        raise TokenExchangeError("Token response has no id_token")
    return tokens


# ---------------------------------------------------------------------------
# ID token verification
# ---------------------------------------------------------------------------

def _select_rsa_key(jwks: dict[str, Any], kid: str | None) -> dict[str, Any]:
    candidates = [
        key for key in jwks.get("keys", [])
        if isinstance(key, dict)
        and key.get("kty") == "RSA"
        and key.get("use", "sig") == "sig"
        and key.get("alg", "RS256") == "RS256"
        and (not kid or key.get("kid") == kid)
    ]
    if not candidates:
        raise TokenValidationError("No matching RSA signing key in JWKS")
    if len(candidates) > 1:
        raise TokenValidationError("Ambiguous signing key in JWKS")
    return candidates[0]


def _rsa_public_key(jwk: dict[str, Any]) -> Any:
    if _CRYPTO_ERROR is not None or rsa is None:
        raise OIDCError("cryptography is required to verify OIDC ID tokens") from _CRYPTO_ERROR
    modulus = _b64d(str(jwk.get("n") or ""), label="JWKS modulus")
    exponent = _b64d(str(jwk.get("e") or ""), label="JWKS exponent")
    if not modulus or not exponent:
        raise TokenValidationError("RSA signing key has no modulus/exponent")
    numbers = rsa.RSAPublicNumbers(
        int.from_bytes(exponent, "big"), int.from_bytes(modulus, "big")
    )
    try:
        return numbers.public_key()
    except Exception as exc:
        raise TokenValidationError("Invalid RSA signing key in JWKS") from exc


def _number_claim(claims: dict[str, Any], name: str, *, required: bool = False) -> float | None:
    value = claims.get(name)
    if value is None:
        if required:
            raise TokenValidationError(f"ID token has no {name} claim")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TokenValidationError(f"ID token {name} claim must be numeric")
    return float(value)


def _hash_claim(value: str) -> str:
    """Left half of SHA-256, base64url encoded (RFC 6376 at_hash/c_hash)."""
    try:
        digest = hashlib.sha256(value.encode("ascii")).digest()
    except UnicodeEncodeError as exc:
        raise TokenValidationError("Cannot hash non-ASCII token value") from exc
    return _b64e(digest[: len(digest) // 2])


def verify_id_token(
    id_token: str,
    *,
    nonce: str | None = None,
    discovery: dict[str, Any] | None = None,
    jwks: dict[str, Any] | None = None,
    access_token: str | None = None,
    code: str | None = None,
    issuer: str | None = None,
    audience: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify an RS256 ID token and return its claims on success.

    ``now`` is injectable for deterministic tests; in production it is
    ``time.time()``. Pass the stored ``nonce`` and, when available, the
    ``access_token``/``code`` to validate ``at_hash``/``c_hash`` as well.
    """
    if _CRYPTO_ERROR is not None or hashes is None or padding is None:
        raise OIDCError("cryptography is required to verify OIDC ID tokens") from _CRYPTO_ERROR

    parts = str(id_token or "").split(".")
    if len(parts) != 3:
        raise TokenValidationError("ID token must have three segments")
    header = _decode_json_segment(parts[0], "header")
    claims = _decode_json_segment(parts[1], "payload")
    if header.get("alg") != "RS256":
        raise TokenValidationError(f"Unsupported ID token algorithm: {header.get('alg')!r}")
    signature = _b64d(parts[2], label="ID token signature")
    if not signature:
        raise TokenValidationError("ID token signature is empty")

    metadata = discovery or fetch_discovery()
    keys = jwks if jwks is not None else fetch_jwks(discovery=metadata)
    public_key = _rsa_public_key(_select_rsa_key(keys, header.get("kid")))
    signed = (parts[0] + "." + parts[1]).encode("ascii")
    try:
        public_key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise TokenValidationError("ID token signature verification failed") from exc
    except Exception as exc:
        raise TokenValidationError(f"ID token signature verification failed: {exc}") from exc

    expected_issuer = (issuer or str(metadata.get("issuer") or "") or _issuer()).rstrip("/")
    token_issuer = str(claims.get("iss") or "").rstrip("/")
    if not expected_issuer or token_issuer != expected_issuer:
        raise TokenValidationError("ID token issuer mismatch")

    expected_audience = audience or _audience()
    token_audience = claims.get("aud")
    if isinstance(token_audience, str):
        audiences = [token_audience]
    elif isinstance(token_audience, list):
        audiences = [item for item in token_audience if isinstance(item, str)]
    else:
        audiences = []
    if not expected_audience or expected_audience not in audiences:
        raise TokenValidationError("ID token audience mismatch")

    current = time.time() if now is None else float(now)
    leeway = _leeway()
    expiration = _number_claim(claims, "exp", required=True)
    assert expiration is not None
    if current > expiration + leeway:
        raise TokenValidationError("ID token has expired")
    not_before = _number_claim(claims, "nbf")
    if not_before is not None and current + leeway < not_before:
        raise TokenValidationError("ID token is not yet valid")
    issued_at = _number_claim(claims, "iat")
    if issued_at is not None and issued_at > current + leeway:
        raise TokenValidationError("ID token was issued in the future")

    if nonce is not None and claims.get("nonce") != nonce:
        raise TokenValidationError("ID token nonce mismatch")
    if access_token is not None and "at_hash" in claims:
        if not secrets.compare_digest(str(claims["at_hash"]), _hash_claim(access_token)):
            raise TokenValidationError("ID token at_hash mismatch")
    if code is not None and "c_hash" in claims:
        if not secrets.compare_digest(str(claims["c_hash"]), _hash_claim(code)):
            raise TokenValidationError("ID token c_hash mismatch")
    return claims
