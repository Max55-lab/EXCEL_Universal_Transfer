"""Provjera CSRF zaštite kad je UI_AUTH_ENABLED=1."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402


@pytest.fixture()
def auth_client():
    previous = backend.AUTH_ENABLED
    backend.AUTH_ENABLED = True
    with backend.db() as conn:
        conn.execute("DELETE FROM users WHERE username = 'csrf_test'")
        conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'admin', ?)",
            ("csrf_test", generate_password_hash("test-password"), backend.now()),
        )
    client = backend.app.test_client()
    try:
        yield client
    finally:
        backend.AUTH_ENABLED = previous
        with backend.db() as conn:
            conn.execute("DELETE FROM users WHERE username = 'csrf_test'")
            conn.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE username = 'csrf_test')")


def test_login_sets_csrf_cookie(auth_client):
    r = auth_client.post("/api/login", json={"username": "csrf_test", "password": "test-password"})
    assert r.status_code == 200, r.json
    assert r.json["csrf_token"]
    cookies = {c.split("=")[0] for c in auth_client._cookies if "=" in c}
    assert "ui_csrf" in cookies or any("ui_csrf" in c for c in auth_client._cookies)


def test_write_without_csrf_rejected(auth_client):
    assert auth_client.post("/api/login", json={"username": "csrf_test", "password": "test-password"}).status_code == 200
    auth_client.set_cookie("ui_csrf", "")
    r = auth_client.post("/api/demo/reset", json={})
    assert r.status_code == 403, r.json
    assert "CSRF" in r.json["error"]


def test_write_with_valid_csrf_accepted(auth_client):
    login = auth_client.post("/api/login", json={"username": "csrf_test", "password": "test-password"})
    token = login.json["csrf_token"]
    r = auth_client.post("/api/demo/reset", json={}, headers={"X-CSRF-Token": token})
    assert r.status_code == 200, r.json


def test_csrf_endpoint_rotates_missing_token(auth_client):
    auth_client.post("/api/login", json={"username": "csrf_test", "password": "test-password"})
    auth_client.set_cookie("ui_csrf", "")
    r = auth_client.get("/api/csrf")
    assert r.status_code == 200
    assert r.json["csrf_token"]
    assert auth_client.post("/api/demo/reset", json={}, headers={"X-CSRF-Token": r.json["csrf_token"]}).status_code == 200


def test_extension_endpoints_exempt(auth_client):
    auth_client.post("/api/login", json={"username": "csrf_test", "password": "test-password"})
    auth_client.set_cookie("ui_csrf", "")
    r = auth_client.post("/api/extension/token", json={})
    assert r.status_code in (200, 201), r.json
