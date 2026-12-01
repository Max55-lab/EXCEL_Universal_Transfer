"""Sigurni default, potpisani inbound webhook i tenant scope."""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402
from services import inbound_auth, tenants  # noqa: E402


client = backend.app.test_client()


def _signed_post(payload: dict, headers_extra: dict | None = None, timestamp: int | None = None):
    raw = json.dumps(payload).encode("utf-8")
    headers = inbound_auth.sign_body("s-secret", raw, timestamp=timestamp)
    if headers_extra:
        headers.update(headers_extra)
    return client.post("/api/incoming", data=raw, content_type="application/json", headers=headers)


def test_inbound_requires_signature_rejects_bad_stale_and_replay(monkeypatch):
    monkeypatch.setattr(backend, "INCOMING_SECRET", "s-secret")
    monkeypatch.setattr(backend, "INCOMING_ALLOW_UNSIGNED", False)
    payload = {"rows": [{"Artikl": "Sig", "Količina": 1}]}

    unsigned = client.post("/api/incoming", json=payload)
    assert unsigned.status_code == 401, unsigned.json

    raw = json.dumps(payload).encode("utf-8")
    bad = client.post(
        "/api/incoming", data=raw, content_type="application/json",
        headers={"X-UI-Timestamp": str(int(time.time())), "X-UI-Signature": "sha256=00"},
    )
    assert bad.status_code == 401, bad.json

    stale = _signed_post(payload, timestamp=int(time.time()) - 3600)
    assert stale.status_code == 401, stale.json

    now = int(time.time())
    ok = _signed_post(payload, timestamp=now)
    assert ok.status_code == 201, ok.json
    replay = _signed_post(payload, timestamp=now)
    assert replay.status_code == 401, replay.json


def test_inbound_rejects_unsigned_in_production(monkeypatch):
    monkeypatch.setattr(backend, "INCOMING_SECRET", "")
    monkeypatch.setattr(backend, "AUTH_ENABLED", True)
    monkeypatch.setattr(backend, "INCOMING_ALLOW_UNSIGNED", False)
    r = client.post("/api/incoming", json={"rows": [{"x": 1}]})
    assert r.status_code == 503, r.json
    assert "UI_INCOMING_SECRET" in r.json["error"]


def test_inbound_signed_payload_can_set_tenant(monkeypatch):
    monkeypatch.setattr(backend, "INCOMING_SECRET", "s-secret")
    with backend.db() as conn:
        tenant = tenants.create_tenant(conn, f"Webhook tenant {time.time_ns()}")
    r = _signed_post({
        "filename": "tenant-webhook.json",
        "tenant_id": tenant["id"],
        "rows": [{"Artikl": "T", "Količina": 2}],
    }, timestamp=int(time.time()) - 1)
    assert r.status_code == 201, r.json
    with backend.db() as conn:
        row = conn.execute(
            "SELECT tenant_id FROM import_jobs WHERE id = ?", (r.json["job_id"],)
        ).fetchone()
    assert row["tenant_id"] == tenant["id"]


def test_production_security_checks_report_all_gaps(monkeypatch):
    monkeypatch.setattr(backend, "AUTH_ENABLED", False)
    monkeypatch.setattr(backend, "INCOMING_SECRET", "")
    monkeypatch.delenv("UI_SECRET_KEY", raising=False)
    issues = backend.production_security_issues("0.0.0.0")
    joined = " ".join(issues)
    assert "UI_AUTH_ENABLED" in joined
    assert "0.0.0.0" in joined
    assert "UI_SECRET_KEY" in joined
    assert "UI_INCOMING_SECRET" in joined

    monkeypatch.setattr(backend, "AUTH_ENABLED", True)
    monkeypatch.setattr(backend, "INCOMING_SECRET", "s")
    monkeypatch.setenv("UI_SECRET_KEY", "x" * 32)
    assert backend.production_security_issues("0.0.0.0") == []


def _create_tenant_user(username: str, tenant_name: str) -> tuple[int, int, str, str]:
    suffix = str(time.time_ns())[-8:]
    username = f"{username}_{suffix}"
    with backend.db() as conn:
        tenant = tenants.create_tenant(conn, f"{tenant_name}_{suffix}")
        cur = conn.execute(
            """INSERT INTO users (username, password_hash, role, is_active, created_at, tenant_id)
               VALUES (?, ?, 'editor', 1, ?, ?)""",
            (username, generate_password_hash("test-password"), backend.now(), tenant["id"]),
        )
        return int(cur.lastrowid), int(tenant["id"]), username, "test-password"


def _login_as(username: str, password: str):
    local = backend.app.test_client()
    r = local.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.json
    return local, r.json["csrf_token"]


def _upload(local, csrf: str, filename: str) -> int:
    r = local.post(
        "/api/upload",
        data={"file": (io.BytesIO(b"Ime,Kolicina\nA,1\n"), filename)},
        content_type="multipart/form-data",
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 201, r.json
    return int(r.json["job_id"])


def test_tenant_scope_hides_foreign_jobs(monkeypatch):
    monkeypatch.setattr(backend, "AUTH_ENABLED", True)
    uid_a, tenant_a, user_a, pass_a = _create_tenant_user("tenant_a_user", "Tenant A")
    uid_b, tenant_b, user_b, pass_b = _create_tenant_user("tenant_b_user", "Tenant B")
    client_a, csrf_a = _login_as(user_a, pass_a)
    client_b, csrf_b = _login_as(user_b, pass_b)

    job_a = _upload(client_a, csrf_a, "a.csv")
    job_b = _upload(client_b, csrf_b, "b.csv")

    with backend.db() as conn:
        assert conn.execute(
            "SELECT tenant_id FROM import_jobs WHERE id = ?", (job_a,)
        ).fetchone()["tenant_id"] == tenant_a
        assert conn.execute(
            "SELECT tenant_id FROM import_jobs WHERE id = ?", (job_b,)
        ).fetchone()["tenant_id"] == tenant_b

    assert client_a.get(f"/api/jobs/{job_a}").status_code == 200
    hidden = client_a.get(f"/api/jobs/{job_b}")
    assert hidden.status_code == 404, hidden.json
    assert client_a.get(f"/report/{job_b}").status_code == 404
    listing = client_a.get("/api/jobs").json["jobs"]
    assert job_a in [j["id"] for j in listing]
    assert job_b not in [j["id"] for j in listing]

    found = client_a.get("/api/search?q=b.csv").json["items"]
    assert not [i for i in found if i.get("kind") == "job" and i.get("id") == job_b]

    dashboard = client_a.get("/api/dashboard").json
    assert dashboard["totals"]["jobs"] >= 1

    # Dokaz da je drugi korisnik vidljiv samo sebi.
    assert client_b.get(f"/api/jobs/{job_b}").status_code == 200
    assert client_b.get(f"/api/jobs/{job_a}").status_code == 404
