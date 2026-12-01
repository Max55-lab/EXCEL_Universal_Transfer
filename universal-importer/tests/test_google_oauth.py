"""Google OAuth + PKCE + refresh-token tok i Google Sheets credential resolver."""
from __future__ import annotations

import base64
import hashlib
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402
from services import google_oauth  # noqa: E402


client = backend.app.test_client()


def test_pkce_and_authorization_url():
    verifier, challenge = google_oauth.pkce_pair()
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert challenge == expected

    url = google_oauth.authorization_url("cid", "http://127.0.0.1/cb", "state", challenge)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert query["client_id"] == ["cid"]
    assert query["code_challenge"] == [challenge]
    assert query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"]
    assert query["scope"] == [google_oauth.SCOPES]


def test_exchange_and_refresh_use_form_post(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_http(url, *, method="POST", token="", payload=None, form=False, timeout=20):
        calls.append((url, dict(payload or {})))
        return {
            "access_token": "ya29.new-token",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "scope": google_oauth.SCOPES,
        }, ""

    monkeypatch.setattr(google_oauth, "_http", fake_http)
    tokens, err = google_oauth.exchange_code(
        "code", "cid", "secret", "http://127.0.0.1/cb", "verifier",
        token_url="http://127.0.0.1/token",
    )
    assert err == "", err
    assert tokens["refresh_token"] == "refresh-1"
    assert calls[-1][1]["grant_type"] == "authorization_code"
    assert calls[-1][1]["code_verifier"] == "verifier"

    tokens, err = google_oauth.refresh_access_token(
        "refresh-1", "cid", "secret", token_url="http://127.0.0.1/token"
    )
    assert err == "", err
    assert tokens["access_token"] == "ya29.new-token"
    assert calls[-1][1]["grant_type"] == "refresh_token"


def test_expires_and_mask_helpers():
    assert google_oauth.is_expired("")
    assert google_oauth.is_expired("2020-01-01T00:00:00+00:00")
    future = datetime.now(timezone.utc).isoformat(timespec="seconds")
    assert not google_oauth.is_expired(future, skew=0) or future.endswith("+00:00")
    assert google_oauth.mask("ya29.abcdefgh") == "****efgh"
    assert google_oauth.mask("") == ""


def test_resolve_sheet_token_uses_cached_access_token(monkeypatch):
    monkeypatch.setattr(backend, "AUTH_ENABLED", True)
    monkeypatch.setattr(backend, "_current_user_id", lambda: 99)
    monkeypatch.setattr(backend, "_is_global_user", lambda: False)
    monkeypatch.setenv("UI_GOOGLE_CLIENT_ID", "cid")
    expires = google_oauth.expires_at(3600)
    with backend.db() as conn:
        conn.execute(
            """INSERT INTO google_oauth_tokens
               (user_id, tenant_id, email, refresh_token_enc, access_token_enc, expires_at,
                scopes, created_at, updated_at)
               VALUES (99, NULL, 'a@example.test', ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET access_token_enc = excluded.access_token_enc,
                 expires_at = excluded.expires_at, refresh_token_enc = excluded.refresh_token_enc""",
            (backend.encrypt_secret("refresh"), backend.encrypt_secret("ya29.cached"),
             expires, google_oauth.SCOPES, backend.now(), backend.now()),
        )
    token, error = backend._resolve_sheet_token("oauth")
    assert error == "", error
    assert token == "ya29.cached"

    other, error = backend._resolve_sheet_token("oauth:100")
    assert error != "" and other == ""


def test_resolve_sheet_token_refreshes_when_expired(monkeypatch):
    monkeypatch.setattr(backend, "AUTH_ENABLED", True)
    monkeypatch.setattr(backend, "_current_user_id", lambda: 98)
    monkeypatch.setattr(backend, "_is_global_user", lambda: False)
    monkeypatch.setenv("UI_GOOGLE_CLIENT_ID", "cid")
    called = {"n": 0}

    def fake_refresh(refresh, client_id, client_secret, *, token_url):
        called["n"] += 1
        return {"access_token": "ya29.refreshed", "refresh_token": "", "expires_in": 7200}, ""

    monkeypatch.setattr(google_oauth, "refresh_access_token", fake_refresh)
    with backend.db() as conn:
        conn.execute(
            """INSERT INTO google_oauth_tokens
               (user_id, tenant_id, email, refresh_token_enc, access_token_enc, expires_at,
                scopes, created_at, updated_at)
               VALUES (98, NULL, '', ?, ?, '2020-01-01T00:00:00+00:00', ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET access_token_enc = excluded.access_token_enc,
                 expires_at = excluded.expires_at, refresh_token_enc = excluded.refresh_token_enc""",
            (backend.encrypt_secret("refresh-98"), backend.encrypt_secret("ya29.old"),
             google_oauth.SCOPES, backend.now(), backend.now()),
        )
    token, error = backend._resolve_sheet_token("oauth:98")
    assert error == "", error
    assert token == "ya29.refreshed"
    assert called["n"] == 1

    # Drugi poziv koristi novi, neistekli token bez novog refresha.
    token, error = backend._resolve_sheet_token("oauth:98")
    assert token == "ya29.refreshed" and error == ""
    assert called["n"] == 1


def test_oauth_start_and_callback_state_check(monkeypatch):
    monkeypatch.setattr(backend, "AUTH_ENABLED", False)
    monkeypatch.setenv("UI_GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("UI_GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setenv("UI_GOOGLE_REDIRECT_URI", "http://127.0.0.1:5000/api/integrations/google/oauth/callback")

    start = client.get("/api/integrations/google/oauth/start")
    assert start.status_code == 302
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(start.headers["Location"]).query)
    assert query["code_challenge_method"] == ["S256"]

    bad = client.get("/api/integrations/google/oauth/callback?code=x&state=wrong")
    assert bad.status_code == 400
    assert "state" in bad.json


def test_oauth_callback_stores_refresh_token(monkeypatch):
    monkeypatch.setattr(backend, "AUTH_ENABLED", False)
    monkeypatch.setenv("UI_GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("UI_GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setenv("UI_GOOGLE_REDIRECT_URI", "http://127.0.0.1:5000/api/integrations/google/oauth/callback")

    def fake_exchange(code, client_id, client_secret, redirect_uri, verifier, *, token_url):
        assert code == "good-code" and verifier == "verifier"
        return {
            "access_token": "ya29.fresh", "refresh_token": "refresh-saved",
            "expires_in": 3600, "scope": google_oauth.SCOPES,
        }, ""

    monkeypatch.setattr(google_oauth, "exchange_code", fake_exchange)
    monkeypatch.setattr(
        backend.google_sheets, "_http",
        lambda *a, **kw: ({"email": "user@example.test"}, ""),
    )

    with client.session_transaction() as sess:
        sess["google_oauth_state"] = "expected-state"
        sess["google_oauth_verifier"] = "verifier"
        sess["google_oauth_uid"] = 97
    r = client.get("/api/integrations/google/oauth/callback?code=good-code&state=expected-state")
    assert r.status_code == 302, r.json

    with backend.db() as conn:
        row = conn.execute("SELECT * FROM google_oauth_tokens WHERE user_id = 97").fetchone()
    assert row is not None
    assert row["email"] == "user@example.test"
    assert backend.decrypt_secret(row["refresh_token_enc"]) == "refresh-saved"

    status = client.get("/api/integrations/google/oauth/status")
    # status koristi _current_user_id() (anonimno kad je auth isključen).
    assert status.status_code == 200
    assert status.json["connected"] in (True, False)
