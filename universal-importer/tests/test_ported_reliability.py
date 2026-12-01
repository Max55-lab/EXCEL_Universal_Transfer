"""Preneseni mehanizmi iz EXCEL Universal Transfer v4.1/v4.3.

Pokriće:
- idempotency ključ vezan uz cilj, metodu, izvor i payload,
- opoziv odobrenja koji vraća red na provjeru i prekida red poslova,
- izmjena neuspjelog reda zahtijeva ponovno odobrenje,
- oporavak posla s isteklim najmom,
- tajne u redu poslova ostaju samo u memoriji procesa.
"""
from __future__ import annotations

import io
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402
from services import job_queue as jq_mod  # noqa: E402

client = backend.app.test_client()


def _prepared_job() -> tuple[int, list[dict]]:
    upload = client.post("/api/upload", data={
        "file": (io.BytesIO(b"Ime,Kolicina\nA,1\nB,2\nC,3\n"), "reliability.csv")
    }, content_type="multipart/form-data")
    assert upload.status_code == 201, upload.json
    job_id = int(upload.json["job_id"])
    assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    rows = client.get(f"/api/jobs/{job_id}").json["rows"]
    assert client.post(f"/api/jobs/{job_id}/rows/bulk",
                       json={"action": "approve", "row_ids": [r["id"] for r in rows]}).status_code == 200
    return job_id, rows


def _statuses(job_id: int) -> dict[int, str]:
    with backend.db() as conn:
        return {int(r["id"]): r["status"] for r in conn.execute(
            "SELECT id, status FROM import_job_rows WHERE import_job_id = ?", (job_id,)
        )}


def test_idempotency_key_is_scoped_and_stable():
    row = {"id": 7, "source_row_number": 3}
    target = {"target_url": "https://example.test/api"}
    values = {"email": "a@b.test"}
    key = backend._scoped_idempotency_key(1, row, target, values, "source.xlsx")
    assert key == backend._scoped_idempotency_key(1, row, target, dict(values), "source.xlsx")
    assert key != backend._scoped_idempotency_key(1, row, target, values, "other.xlsx")
    assert key != backend._scoped_idempotency_key(1, {**row, "source_row_number": 4},
                                                 target, values, "source.xlsx")
    assert key != backend._scoped_idempotency_key(1, row, {"target_url": "https://other.test/api"},
                                                 values, "source.xlsx")
    assert key != backend._scoped_idempotency_key(1, row, target, {"email": "c@d.test"}, "source.xlsx")
    assert len(key) == 64


def test_revoke_resets_approval_and_cancels_queue():
    job_id, rows = _prepared_job()
    queue = backend._queue()
    item_id = queue.enqueue("noop", job_id=job_id)
    assert queue.get(item_id)["status"] == "queued"

    r = client.post(f"/api/jobs/{job_id}/rows/bulk",
                    json={"action": "revoke", "row_ids": [rows[0]["id"]]})
    assert r.status_code == 200, r.json
    with backend.db() as conn:
        row = conn.execute("SELECT status, needs_review FROM import_job_rows WHERE id = ?",
                           (rows[0]["id"],)).fetchone()
        audit = conn.execute(
            "SELECT 1 FROM audit_logs WHERE import_job_id = ? AND event = 'approval_revoked'",
            (job_id,)).fetchone()
    assert row["status"] == "pending"
    assert row["needs_review"] == 1
    assert audit is not None
    assert queue.get(item_id)["status"] == "cancelled"


def test_editing_failed_row_requires_reapproval():
    job_id, rows = _prepared_job()
    with backend.db() as conn:
        conn.execute("UPDATE import_job_rows SET status = 'failed', error_message = 'boom' WHERE id = ?",
                     (rows[0]["id"],))
    r = client.post(f"/api/jobs/{job_id}/rows/bulk", json={
        "action": "set_field", "row_ids": [rows[0]["id"]],
        "field": "Ime", "value": "Ispravljeno",
    })
    assert r.status_code == 200, r.json
    with backend.db() as conn:
        row = conn.execute("SELECT status, needs_review, mapped_payload_json FROM import_job_rows WHERE id = ?",
                           (rows[0]["id"],)).fetchone()
    assert row["status"] == "pending"  # ne smije ostati approved niti se automatski odobriti
    assert row["needs_review"] == 1
    assert "Ispravljeno" in (row["mapped_payload_json"] or "")


def test_queue_recovers_expired_lease_and_can_reclaim():
    queue = backend._queue()
    item_id = queue.enqueue("noop", {"message": "lease"})
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    with backend.db() as conn:
        conn.execute("UPDATE job_queue SET status = 'running', lease_until = ?, worker_id = 'dead' WHERE id = ?",
                     (past, item_id))
    assert queue.get(item_id)["status"] == "running"
    assert queue.recover() >= 1
    assert queue.get(item_id)["status"] == "queued"
    assert queue.run_once() is True
    assert queue.get(item_id)["status"] == "done"


def test_queue_secrets_are_not_persisted():
    queue = backend._queue()
    seen: dict[str, object] = {}

    def _handler(payload):
        seen["token"] = payload.get("access_token")
        seen["nested"] = (payload.get("settings") or {}).get("password")
        return {"ok": True}

    queue.register("secret_probe", _handler)
    item_id = queue.enqueue("secret_probe", {
        "access_token": "token-tajna-vrijednost",
        "settings": {"password": "lozinka-tajna"},
        "message": "javno",
    })
    with backend.db() as conn:
        raw = conn.execute("SELECT payload_json FROM job_queue WHERE id = ?", (item_id,)).fetchone()["payload_json"]
    assert "token-tajna-vrijednost" not in raw
    assert "lozinka-tajna" not in raw
    assert "javno" in raw
    assert queue.run_once() is True
    assert seen["token"] == "token-tajna-vrijednost"
    assert seen["nested"] == "lozinka-tajna"
    assert queue.get(item_id)["status"] == "done"


def test_split_secrets_handles_lists():
    safe, secrets = jq_mod._split_secrets({"rows": [{"api_key": "K"}, {"ok": 1}]})
    assert safe["rows"][0]["api_key"] is None
    assert safe["rows"][1] == {"ok": 1}
    assert secrets == {(("rows"), "0", "api_key"): "K"}


def test_retry_failed_requires_reapproval_and_cancels_queue():
    job_id, rows = _prepared_job()
    queue = backend._queue()
    item_id = queue.enqueue("noop", job_id=job_id)
    with backend.db() as conn:
        conn.execute("UPDATE import_job_rows SET status = 'failed', error_message = 'boom' WHERE id = ?",
                     (rows[0]["id"],))
    r = client.post(f"/api/jobs/{job_id}/retry-failed")
    assert r.status_code == 200, r.json
    assert r.json["requires_reapproval"] is True
    assert r.json["retried"] == 0
    with backend.db() as conn:
        row = conn.execute("SELECT status, needs_review, error_message FROM import_job_rows WHERE id = ?",
                           (rows[0]["id"],)).fetchone()
        audit = conn.execute(
            "SELECT 1 FROM audit_logs WHERE import_job_id = ? AND event = 'retry_failed_reapproval_required'",
            (job_id,)).fetchone()
    assert row["status"] == "pending"
    assert row["needs_review"] == 1
    assert row["error_message"] is None
    assert audit is not None
    assert queue.get(item_id)["status"] == "cancelled"


def test_extension_batch_contains_only_approved_rows():
    job_id, rows = _prepared_job()
    token_resp = client.post("/api/extension/token", json={})
    assert token_resp.status_code == 200, token_resp.json
    token = token_resp.json.get("token") or token_resp.json.get("access_token")
    headers = {"Authorization": f"Bearer {token}"}
    with backend.db() as conn:
        conn.execute("UPDATE import_job_rows SET status = 'failed' WHERE id = ?", (rows[0]["id"],))
    r = client.get(f"/api/v1/extension/jobs/{job_id}/next-batch?limit=10", headers=headers)
    assert r.status_code == 200, r.json
    got = {int(x["row_id"]) for x in r.json["rows"]}
    assert int(rows[0]["id"]) not in got
    assert {int(x["id"]) for x in rows[1:]} <= got
    assert all(int(x["id"]) not in got for x in rows[:1])


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._body

    def geturl(self):
        return "https://example.test/api/records"


def test_api_skip_strategy_avoids_second_write(monkeypatch):
    calls: list[object] = []

    def fake_open(req, *, timeout=15, allow_private=False):
        calls.append(req)
        return _FakeResponse(b'{"items":[{"id":11,"email":"a@b.test"}]}')

    monkeypatch.setattr(backend, "_safe_urlopen", fake_open)
    monkeypatch.setattr(backend, "assert_safe_url_resolved", lambda *a, **k: None)
    monkeypatch.setattr(backend, "is_safe_target_url", lambda *a, **k: (True, ""))
    target = {
        "target_url": "https://example.test/api/records",
        "target_config_json": backend.json.dumps({
            "duplicate_strategy": "skip",
            "lookup_url": "https://example.test/api/records",
            "lookup_field": "email",
            "response_id_path": "id",
        }),
        "encrypted_api_key": None,
    }
    ok, detail = backend._write_to_api(
        target, {"email": "a@b.test"}, row={"id": 7, "source_row_number": 2, "email": "a@b.test"},
        source_file="source.csv", job_id=1,
    )
    assert ok is True
    assert "Preskočeno" in detail
    assert len(calls) == 1  # samo lookup, nema POST upisa


def test_api_ambiguous_lookup_fails_closed(monkeypatch):
    def fake_open(req, *, timeout=15, allow_private=False):
        return _FakeResponse(b'{"items":[{"id":1,"email":"a@b.test"},{"id":2,"email":"a@b.test"}]}')

    monkeypatch.setattr(backend, "_safe_urlopen", fake_open)
    monkeypatch.setattr(backend, "assert_safe_url_resolved", lambda *a, **k: None)
    monkeypatch.setattr(backend, "is_safe_target_url", lambda *a, **k: (True, ""))
    target = {
        "target_url": "https://example.test/api/records",
        "target_config_json": backend.json.dumps({
            "duplicate_strategy": "update",
            "lookup_url": "https://example.test/api/records",
            "lookup_field": "email",
        }),
        "encrypted_api_key": None,
    }
    ok, detail = backend._write_to_api(
        target, {"email": "a@b.test"}, row={"id": 7, "source_row_number": 2, "email": "a@b.test"},
        source_file="source.csv", job_id=1,
    )
    assert ok is False
    assert "Ambiguous" in detail
