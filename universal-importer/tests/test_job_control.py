"""Prekid/timeout posla i eksplicitni undo ugovor po driveru."""
from __future__ import annotations

import io
import json
import sys
from datetime import datetime as real_datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402
from services import driver_undo, job_queue as jq_mod  # noqa: E402


client = backend.app.test_client()


def _prepared_job(target_id: int | None = None) -> int:
    data = {
        "file": (io.BytesIO(
            b"Ime,Kolicina\nA,1\nB,2\nC,3\nD,4\nE,5\n"
        ), "job-control.csv")
    }
    if target_id:
        data["target_id"] = str(target_id)
    upload = client.post("/api/upload", data=data, content_type="multipart/form-data")
    assert upload.status_code == 201, upload.json
    job_id = int(upload.json["job_id"])
    assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    rows = client.get(f"/api/jobs/{job_id}").json["rows"]
    assert client.post(f"/api/jobs/{job_id}/rows/bulk",
                       json={"action": "approve", "row_ids": [r["id"] for r in rows]}).status_code == 200
    return job_id


def _always_check(job_id, control, last):
    """U testovima ne čekamo 250 ms throttle."""
    return backend._stop_reason(backend._execution_control(job_id))


def test_stale_cancel_flag_blocks_direct_execution():
    job_id = _prepared_job()
    with backend.db() as conn:
        conn.execute("UPDATE import_jobs SET cancel_requested = 1, cancel_reason = 'staro' WHERE id = ?",
                     (job_id,))
    backend._run_execution(job_id, 0)
    state = client.get(f"/api/jobs/{job_id}").json
    assert state["job"]["status"] == "cancelled"
    assert state["job"]["summary"]["stop_reason"] == "cancelled"
    assert len([r for r in state["rows"] if r["status"] == "filled"]) == 0


def test_execute_endpoint_resets_stale_flag_and_passes_timeout(monkeypatch):
    job_id = _prepared_job()
    with backend.db() as conn:
        conn.execute("UPDATE import_jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
    started: dict[str, object] = {}

    class _FakeThread:
        def __init__(self, target, args=(), daemon=False):
            started["target"] = target
            started["args"] = tuple(args)
            started["daemon"] = daemon

        def start(self):
            started["started"] = True

    monkeypatch.setattr(backend.threading, "Thread", _FakeThread)
    r = client.post(f"/api/jobs/{job_id}/execute", json={"timeout_seconds": 7})
    assert r.status_code == 202, r.json
    assert r.json["timeout_seconds"] == 7
    assert started["started"] is True
    assert started["args"][2] == 7
    control = client.get(f"/api/jobs/{job_id}/control").json
    assert control["cancel_requested"] is False


def test_cancel_before_execution_marks_job_cancelled(monkeypatch):
    job_id = _prepared_job()
    r = client.post(f"/api/jobs/{job_id}/cancel", json={"reason": "test prekida"})
    assert r.status_code == 202, r.json
    assert r.json["cancel_requested"] is True

    control = client.get(f"/api/jobs/{job_id}/control").json
    assert control["cancel_requested"] is True
    assert control["cancel_reason"] == "test prekida"
    assert control["stop_reason"] == "cancelled"

    monkeypatch.setattr(backend, "_control_check", _always_check)
    backend._run_execution(job_id, 0)
    state = client.get(f"/api/jobs/{job_id}").json
    assert state["job"]["status"] == "cancelled"
    assert state["job"]["summary"]["stop_reason"] == "cancelled"

    again = client.post(f"/api/jobs/{job_id}/cancel")
    assert again.status_code == 409, again.json


def test_cancel_during_execution_stops_between_rows(monkeypatch):
    job_id = _prepared_job()
    monkeypatch.setattr(backend, "_control_check", _always_check)
    writes = {"n": 0}
    original = backend._write_to_demo_form

    def _write_then_cancel(values):
        writes["n"] += 1
        if writes["n"] == 1:
            cancelled = client.post(f"/api/jobs/{job_id}/cancel", json={"reason": "stop"})
            assert cancelled.status_code == 202, cancelled.json
        return original(values)

    monkeypatch.setattr(backend, "_write_to_demo_form", _write_then_cancel)
    backend._run_execution(job_id, 0)

    state = client.get(f"/api/jobs/{job_id}").json
    assert writes["n"] == 1
    assert state["job"]["status"] == "cancelled"
    assert len([r for r in state["rows"] if r["status"] == "filled"]) == 1


def test_cancel_browserextension_job_closes_running_job():
    target = client.post("/api/targets", json={
        "name": "Ekstenzija cancel", "driver": "browser_extension",
        "target_url": "http://example.invalid", "target_schema": [], "target_config": {},
    })
    assert target.status_code == 201, target.json
    job_id = _prepared_job(int(target.json["id"]))
    backend._run_execution(job_id, 0)
    assert client.get(f"/api/jobs/{job_id}").json["job"]["status"] == "running"

    r = client.post(f"/api/jobs/{job_id}/cancel", json={"reason": "prekid ekstenzije"})
    assert r.status_code == 202, r.json
    state = client.get(f"/api/jobs/{job_id}").json
    assert state["job"]["status"] == "cancelled"
    assert all(row["status"] == "skipped" for row in state["rows"])


def test_timeout_marks_job_failed(monkeypatch):
    job_id = _prepared_job()
    monkeypatch.setattr(backend, "_control_check", _always_check)
    backend._run_execution(job_id, 250, timeout_seconds=1)

    state = client.get(f"/api/jobs/{job_id}").json
    assert state["job"]["status"] == "failed", state["job"]
    assert state["job"]["summary"]["stop_reason"] == "timeout"
    assert len([r for r in state["rows"] if r["status"] == "filled"]) < 5


def test_timeout_watchdog_sweeps_abandoned_job():
    job_id = _prepared_job()
    with backend.db() as conn:
        conn.execute(
            """UPDATE import_jobs SET status = 'running', started_at = ?, timeout_seconds = 1
               WHERE id = ?""",
            ((real_datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds"), job_id),
        )
    swept = backend._timeout_watchdog()
    assert job_id in swept
    state = client.get(f"/api/jobs/{job_id}").json
    assert state["job"]["status"] == "failed"
    assert state["job"]["summary"]["stop_reason"] == "timeout"


def test_queue_cancel_running_and_retry_clears_flag():
    with backend.db() as conn:
        conn.execute("DELETE FROM job_queue")
    holder: dict[str, jq_mod.JobQueue] = {}

    def _handler(payload):
        holder["queue"].cancel(int(payload["item_id"]))
        return {"ok": True}

    queue = jq_mod.JobQueue(backend.db, {"cancelme": _handler}, workers=1, poll_seconds=0.01)
    holder["queue"] = queue
    item_id = queue.enqueue("cancelme", {"item_id": -1}, timeout_seconds=30)
    with backend.db() as conn:
        conn.execute("UPDATE job_queue SET payload_json = ? WHERE id = ?",
                     (json.dumps({"item_id": item_id}), item_id))
    assert queue.run_once() is True
    item = queue.get(item_id)
    assert item["status"] == "cancelled"
    assert item["cancel_requested"] == 1
    assert item["result"]["cancelled"] is True
    assert queue.retry(item_id) is True
    assert queue.get(item_id)["cancel_requested"] == 0


def test_queue_reports_timeout_after_handler(monkeypatch):
    with backend.db() as conn:
        conn.execute("DELETE FROM job_queue")

    class _ShiftedDateTime:
        @staticmethod
        def fromisoformat(value):
            return real_datetime.fromisoformat(value)

        @staticmethod
        def now(tz=None):
            return real_datetime.now(tz) + timedelta(seconds=3)

    monkeypatch.setattr(jq_mod, "datetime", _ShiftedDateTime)
    monkeypatch.setattr(jq_mod, "_now", lambda: real_datetime.now(timezone.utc).isoformat(timespec="seconds"))
    queue = jq_mod.JobQueue(backend.db, {"slow": lambda payload: {"ok": True}}, workers=1)
    item_id = queue.enqueue("slow", {"slow": True}, timeout_seconds=1)
    assert queue.run_once() is True
    item = queue.get(item_id)
    assert item["status"] == "failed"
    assert "Timeout" in item["error"]


def test_undo_contracts_are_explicit_per_driver():
    r = client.get("/api/undo/contracts")
    assert r.status_code == 200
    drivers = {item["driver"] for item in r.json["contracts"]}
    assert {"demo_form", "google_sheets", "api", "browser_extension", "desktop_agent"} <= drivers

    api_contract = client.get("/api/undo/contracts?driver=api").json["contract"]
    assert api_contract["requires_snapshot"] is True
    assert "undo_endpoint" in api_contract["guidance"]
    assert client.get("/api/undo/contracts?driver=desktop_agent").json["contract"]["level"] == "none"

    sheets = driver_undo.plan("google_sheets", {"sheets": {"created_url": "http://x"}}, {})
    assert sheets["method"] == "delete_spreadsheet"
    assert driver_undo.plan("google_sheets", {}, {})["issues"]


def test_undo_plan_endpoint_and_api_compensating_post(monkeypatch):
    config = {"undo_endpoint": "http://127.0.0.1:9/undo"}
    target = client.post("/api/targets", json={
        "name": "API undo", "driver": "api", "target_url": "http://127.0.0.1:9/write",
        "target_schema": [], "target_config": config,
    })
    assert target.status_code == 201, target.json
    job_id = _prepared_job(int(target.json["id"]))
    plan = client.get(f"/api/jobs/{job_id}/undo-plan").json
    assert plan["driver"] == "api"
    assert plan["method"] == "post_undo_endpoint"
    assert plan["actionable"] is False and "snimke" in " ".join(plan["issues"])

    monkeypatch.setattr(backend, "_write_to_api", lambda *a, **kw: (True, "HTTP 200"))
    backend._run_execution(job_id, 0)
    assert client.get(f"/api/jobs/{job_id}/undo-plan").json["actionable"] is True
    calls: list[dict] = []

    def _fake_undo(target_row, cfg, snapshot):
        calls.append({"cfg": cfg, "snapshot": snapshot})
        return True, "HTTP 200"

    monkeypatch.setattr(backend, "_api_undo_request", _fake_undo)
    r = client.post(f"/api/jobs/{job_id}/undo")
    assert r.status_code == 200, r.json
    assert r.json["method"] == "post_undo_endpoint"
    assert r.json["level"] == "conditional"
    assert calls and calls[0]["cfg"]["undo_endpoint"] == config["undo_endpoint"]
    assert calls[0]["snapshot"]["job_id"] == job_id
