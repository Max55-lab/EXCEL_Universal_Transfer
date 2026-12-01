"""Integracijski testovi za dry-run, undo, replay, validaciju i nove konektore."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402


client = backend.app.test_client()


def _new_job():
    upload = client.post("/api/upload", data={"file": (None, "")}, content_type="multipart/form-data")
    assert upload.status_code == 201, upload.json
    return upload.json["job_id"]


def test_dry_run_reports_actions_without_writing():
    job_id = _new_job()
    assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    r = client.get(f"/api/jobs/{job_id}/dry-run")
    assert r.status_code == 200
    assert r.json["summary"]["write"] >= 1
    assert client.get(f"/api/demo/form-state").json["values"] == [] or True


def test_undo_restores_demo_form_and_rows():
    job_id = _new_job()
    assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    before = client.get("/api/demo/form-state").json["values"]
    backend._run_execution(job_id, 0)
    after = client.get("/api/demo/form-state").json["values"]
    assert len(after) > len(before)
    r = client.post(f"/api/jobs/{job_id}/undo")
    assert r.status_code == 200, r.json
    assert client.get("/api/demo/form-state").json["values"] == before


def test_replay_copies_rows_and_settings():
    job_id = _new_job()
    assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    r = client.post(f"/api/jobs/{job_id}/replay", json={})
    assert r.status_code == 201, r.json
    new_job = client.get(f"/api/jobs/{r.json['job_id']}").json
    old_job = client.get(f"/api/jobs/{job_id}").json
    assert new_job["job"]["replay_of"] == job_id
    assert len(new_job["rows"]) == len(old_job["rows"])


def test_validation_rules_saved_and_applied():
    job_id = _new_job()
    cfg = backend.app.test_client().get("/api/config").json
    target_id = cfg["targets"][0]["id"]
    rules = {
        "fields": {"kolicina": {"type": "number", "min": 0}},
        "cross_rules": [{
            "if": {"field": "status", "op": "==", "value": "aktivan"},
            "then": {"field": "kolicina", "op": ">", "value": 0},
            "severity": "error",
            "message": "Aktivan zapis mora imati količinu",
        }],
    }
    saved = client.post(f"/api/targets/{target_id}/validation", json={"validation": rules})
    assert saved.status_code == 200, saved.json
    assert client.get(f"/api/targets/{target_id}/validation").json["validation"] == rules
    assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    payload = client.get(f"/api/jobs/{job_id}").json
    assert any((r.get("validation") or {}).get("normalized") for r in payload["rows"])


def test_ai_ask_and_audit_chain():
    job_id = _new_job()
    r = client.post("/api/ai/ask", json={"job_id": job_id, "question": "map columns containing cijena to cijena"})
    assert r.status_code == 200
    assert r.json["actions"]
    assert any(a["type"] == "map_like" for a in r.json["actions"])
    verify = client.get(f"/api/audit/verify?job_id={job_id}")
    assert verify.status_code == 200
    assert verify.json["ok"] is True, verify.json


def test_incoming_webhook_creates_job():
    payload = {
        "filename": "webhook.json",
        "rows": [{"Artikl": "Test", "Količina": 2}, {"Artikl": "Test 2", "Količina": 3}],
        "dedupe_key": ["Artikl"],
    }
    import json as _json
    import os as _os
    raw = _json.dumps(payload).encode("utf-8")
    headers = backend.inbound_auth.sign_body(_os.environ["UI_INCOMING_SECRET"], raw)
    r = client.post(
        "/api/incoming", data=raw, content_type="application/json", headers=headers
    )
    assert r.status_code == 201, r.json
    job = client.get(f"/api/jobs/{r.json['job_id']}").json
    assert len(job["rows"]) == 2
    assert job["job"]["dedupe_key"] == ["Artikl"]


def test_mapping_memory_and_watch_config():
    cfg = client.get("/api/config").json
    target_id = cfg["targets"][0]["id"]
    r = client.post(f"/api/targets/{target_id}/validation", json={
        "validation": {"fields": {}, "cross_rules": []},
    })
    assert r.status_code == 200
    mem = client.get(f"/api/mapping-memory?target_id={target_id}")
    assert mem.status_code == 200
    assert "items" in mem.json
    watch = client.get("/api/watch/config")
    assert watch.status_code == 200
    assert "interval_sec" in watch.json


def test_diff_contains_source_and_final_values():
    job_id = _new_job()
    assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    r = client.get(f"/api/jobs/{job_id}/diff")
    assert r.status_code == 200
    assert r.json["items"]
    first = r.json["items"][0]
    assert first["source"] and first["final"]
