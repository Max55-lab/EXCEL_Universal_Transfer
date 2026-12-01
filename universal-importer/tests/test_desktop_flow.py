"""End-to-end prova: uzorak → AI → Desktop Agent (fake lokalni agent)."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402
from services import desktop_agent as client  # noqa: E402


class FakeAgent:
    def __init__(self):
        self.app = Flask("desktop-e2e-agent")
        self.filled: list[dict] = []

        @self.app.post("/fill")
        def fill():
            payload = request.get_json(silent=True) or {}
            results = []
            for row in payload.get("rows", []):
                self.filled.append(row)
                results.append({
                    "row_id": row.get("row_id"),
                    "ok": True,
                    "filled": list((row.get("values") or {}).keys()),
                    "failed": [],
                    "submitted": bool(payload.get("submit")),
                })
            return jsonify({"results": results})


def test_sample_to_desktop_agent(monkeypatch):
    fake = FakeAgent()
    server = make_server("127.0.0.1", 0, fake.app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    # Klijenter api koristi patchiranu URL adresu, a backend kroz isti modul.
    monkeypatch.setattr(client, "agent_url", lambda config=None: base)

    c = backend.app.test_client()
    targets = c.get("/api/config").json["targets"]
    desktop_id = next(t["id"] for t in targets if t["driver"] == "desktop_agent")
    template_id = c.get("/api/config").json["templates"][0]["id"]

    upload = c.post("/api/upload", data={
        "target_id": str(desktop_id),
        "template_id": str(template_id),
        "driver": "desktop_agent",
        "target_url": base,
        "target_config": json.dumps({
            "agent_url": base, "window_title": "ERP test", "submit_label": "",
            "submit_on_finish": False,
        }),
    })
    assert upload.status_code == 201
    job_id = upload.json["job_id"]

    mapped = c.post(f"/api/jobs/{job_id}/analyze")
    assert mapped.status_code == 200
    plan = c.get(f"/api/jobs/{job_id}").json
    assert plan["job"]["ai_source"] == "DocumentAI"
    assert len(plan["rows"]) > 0

    row_ids = [r["id"] for r in plan["rows"]]
    approve = c.post(f"/api/jobs/{job_id}/rows/bulk", json={"action": "approve", "row_ids": row_ids})
    assert approve.status_code == 200

    run = c.post(f"/api/jobs/{job_id}/execute", json={"delay_ms": 0})
    assert run.status_code == 202

    for _ in range(100):
        state = c.get(f"/api/jobs/{job_id}").json
        if state["job"]["status"] == "completed":
            break
        time.sleep(0.05)
    assert state["job"]["status"] == "completed"
    counts = state["job"].get("summary", {}).get("counts", {})
    assert counts.get("filled", 0) > 0
    assert len(fake.filled) == counts["filled"]
    assert all(row["values"] for row in fake.filled)

    server.shutdown()
    thread.join(timeout=5)
