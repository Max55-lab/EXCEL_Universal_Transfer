"""Provjera univerzalnog toka s ne-studentskim XLSX-om (AI → demo forma)."""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402


def _xlsx_bytes(rows: list[list]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Podaci"
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_xlsx_nonstudent_to_demo_form():
    data = _xlsx_bytes([
        ["Artikl", "Kategorija", "Komada", "Jedinicna cijena", "Status"],
        ["Kava Arabica", "Pića", 24, 12.5, "aktivan"],
        ["Bilježnica A5", "Uredski materijal", 60, 4.2, "aktivan"],
        ["Olovka plava", "Uredski materijal", 0, 1.8, "neaktivan"],
    ])

    c = backend.app.test_client()
    config = c.get("/api/config").json
    demo_id = next(t["id"] for t in config["targets"] if t["driver"] == "demo_form")
    template_id = config["templates"][0]["id"]

    upload = c.post("/api/upload", data={
        "target_id": str(demo_id),
        "template_id": str(template_id),
        "file": (io.BytesIO(data), "inventar.xlsx"),
    }, content_type="multipart/form-data")
    assert upload.status_code == 201
    assert upload.json["rows"] == 3
    job_id = upload.json["job_id"]

    assert c.post(f"/api/jobs/{job_id}/analyze").status_code == 200
    payload = c.get(f"/api/jobs/{job_id}").json
    assert payload["job"]["ai_source"] == "DocumentAI"
    assert any(m["target_field"] == "naziv" for m in payload["job"]["column_mapping"])

    row_ids = [r["id"] for r in payload["rows"]]
    assert c.post(f"/api/jobs/{job_id}/rows/bulk",
                  json={"action": "approve", "row_ids": row_ids}).status_code == 200
    assert c.post(f"/api/jobs/{job_id}/execute", json={"delay_ms": 0}).status_code == 202

    for _ in range(100):
        state = c.get(f"/api/jobs/{job_id}").json
        if state["job"]["status"] == "completed":
            break
        time.sleep(0.05)
    assert state["job"]["status"] == "completed"

    demo_state = c.get("/api/demo/form-state").json["values"]
    assert len(demo_state) >= 3
    recent = demo_state[-3:]
    assert {v["naziv"] for v in recent} == {"Kava Arabica", "Bilježnica A5", "Olovka plava"}
    assert all("kategorija" in v and "kolicina" in v for v in recent)
