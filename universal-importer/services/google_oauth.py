"""Three-legged Google OAuth with PKCE and refresh-token support.

The existing ``ya29.`` access token works for a few minutes but dies after
about an hour. This module implements the durable path: redirect the user to
Google, exchange the code for an offline refresh token, and exchange that
refresh token for a fresh access token whenever the old one expires.

Nothing here touches the database — the caller owns token storage and should
encrypt refresh tokens with :mod:`services.crypto`.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from .google_sheets import DEFAULT_TOKEN_URL, SCOPES, _http

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


def pkce_pair() -> tuple[str, str]:
    """Return ``(verifier, S256 challenge)`` for the PKCE flow."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorization_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    *,
    scopes: str = SCOPES,
    auth_url: str = AUTH_URL,
) -> str:
    """Build the consent-screen URL (no network call)."""
    if not client_id or not redirect_uri or not state or not code_challenge:
        raise ValueError("client_id, redirect_uri, state and code_challenge are required")
    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scopes,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
    })
    return f"{auth_url}?{query}"


def _token_post(payload: dict[str, Any], token_url: str) -> tuple[dict[str, Any], str]:
    if not token_url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        return {}, "Neispravan Google token endpoint (očekuje se https://)."
    response, error = _http(token_url, method="POST", payload=payload, form=True)
    if error:
        return {}, error
    if not isinstance(response, dict):
        return {}, "Token endpoint nije vratio JSON objekt."
    return response, ""


def exchange_code(
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code_verifier: str,
    *,
    token_url: str = DEFAULT_TOKEN_URL,
) -> tuple[dict[str, Any], str]:
    """Exchange an authorization code for access + refresh tokens."""
    if not code or not client_id or not redirect_uri or not code_verifier:
        return {}, "Nedostaje code, client_id, redirect_uri ili PKCE verifier."
    payload: dict[str, Any] = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": code_verifier,
    }
    response, error = _token_post(payload, token_url)
    if error:
        return {}, error
    access = str(response.get("access_token") or "").strip()
    if not access:
        return {}, "Token endpoint nije vratio access_token."
    return {
        "access_token": access,
        "refresh_token": str(response.get("refresh_token") or "").strip(),
        "expires_in": response.get("expires_in"),
        "scope": str(response.get("scope") or "").strip(),
        "token_type": str(response.get("token_type") or "Bearer").strip(),
    }, ""


def refresh_access_token(
    refresh_token: str,
    client_id: str,
    client_secret: str,
    *,
    token_url: str = DEFAULT_TOKEN_URL,
) -> tuple[dict[str, Any], str]:
    """Obtain a new access token from a stored refresh token."""
    if not refresh_token or not client_id:
        return {}, "Nedostaje refresh_token ili client_id."
    payload: dict[str, Any] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    response, error = _token_post(payload, token_url)
    if error:
        return {}, error
    access = str(response.get("access_token") or "").strip()
    if not access:
        return {}, "Token endpoint nije vratio access_token."
    return {
        "access_token": access,
        # Google may omit the refresh token on refresh; keep the old one.
        "refresh_token": str(response.get("refresh_token") or "").strip(),
        "expires_in": response.get("expires_in"),
        "scope": str(response.get("scope") or "").strip(),
        "token_type": str(response.get("token_type") or "Bearer").strip(),
    }, ""


def expires_at(expires_in: Any, *, now: datetime | None = None) -> str:
    """Convert Google's ``expires_in`` seconds to an ISO timestamp."""
    try:
        seconds = max(1, int(expires_in))
    except (TypeError, ValueError):
        seconds = 3600
    moment = now or datetime.now(timezone.utc)
    return (moment + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def is_expired(timestamp: str, *, skew: int = 60) -> bool:
    """True when the token is expired or expires within ``skew`` seconds."""
    if not timestamp:
        return True
    try:
        value = datetime.fromisoformat(timestamp)
    except ValueError:
        return True
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value <= datetime.now(timezone.utc) + timedelta(seconds=max(0, skew))


def mask(value: str) -> str:
    """Short, non-reversible-looking label for UI status."""
    clean = str(value or "")
    if len(clean) <= 8:
        return "****" if clean else ""
    return f"****{clean[-4:]}"
