"""Testovi pozadinskog reda poslova i streaming uvoza."""
from __future__ import annotations

import io
import sys
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402

client = backend.app.test_client()


@pytest.fixture(autouse=True)
def clean_queue():
    with backend.db() as conn:
        conn.execute("DELETE FROM job_queue")
    yield


def _xlsx(rows: list[list]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_queue_processes_noop_job():
    queue = backend._queue()
    item_id = queue.enqueue("noop", {"message": "test"})
    assert queue.run_once() is True
    item = queue.get(item_id)
    assert item["status"] == "done"
    assert item["result"] == {"ok": True}


def test_queue_retries_and_cancels():
    queue = backend._queue()
    item_id = queue.enqueue("noop", {})
    assert queue.run_once() is True
    assert queue.cancel(item_id) is False  # već je gotovo
    item_id = queue.enqueue("noop", {})
    with backend.db() as conn:
        conn.execute("UPDATE job_queue SET status = 'failed' WHERE id = ?", (item_id,))
    assert queue.retry(item_id) is True
    assert queue.get(item_id)["status"] == "queued"


def test_queue_api_endpoints():
    r = client.post("/api/queue", json={"kind": "noop", "message": "api"})
    assert r.status_code == 202, r.json
    item_id = r.json["id"]
    assert client.get("/api/queue").status_code == 200
    assert client.get(f"/api/queue/{item_id}").json["id"] == item_id
    bad = client.post("/api/queue", json={"kind": "nepostojeci"})
    assert bad.status_code == 400


def test_stream_upload_endpoint():
    data = _xlsx([["Naziv", "Količina"], ["A", 1], ["B", 2], ["C", 3]])
    r = client.post("/api/upload/stream", data={
        "file": (io.BytesIO(data), "stream-test.xlsx"),
        "batch_size": "2",
        "dedupe_key": '["Naziv"]',
    }, content_type="multipart/form-data")
    assert r.status_code == 201, r.json
    assert r.json["rows"] == 3
    job = client.get(f"/api/jobs/{r.json['job_id']}").json
    assert len(job["rows"]) == 3
    assert job["job"]["dedupe_key"] == ["Naziv"]


def test_stream_upload_rejects_unknown_extension():
    r = client.post("/api/upload/stream", data={
        "file": (io.BytesIO(b"x"), "test.exe"),
    }, content_type="multipart/form-data")
    assert r.status_code == 400


def test_job_metadata_without_rows_and_server_paging():
    """UI može dohvatiti metapodatke i retke u stranicama (item 1 proširenja)."""
    data = _xlsx([["Naziv", "Količina"], ["A", 1], ["B", 2], ["C", 3]])
    up = client.post("/api/upload", data={
        "file": (io.BytesIO(data), "paging-test.xlsx"),
    }, content_type="multipart/form-data")
    assert up.status_code == 201, up.json
    job_id = up.json["job_id"]

    meta = client.get(f"/api/jobs/{job_id}?rows=0").json
    assert meta["rows"] == []
    assert meta["job"]["id"] == job_id

    page1 = client.get(f"/api/jobs/{job_id}/rows?offset=0&limit=2").json
    assert page1["total"] == 3
    assert page1["overall"] == 3
    assert len(page1["items"]) == 2
    assert "raw_row" in page1["items"][0]

    page2 = client.get(f"/api/jobs/{job_id}/rows?offset=2&limit=2").json
    assert len(page2["items"]) == 1
    assert page2["items"][0]["source_row_number"] != page1["items"][0]["source_row_number"]

    ids = client.get(f"/api/jobs/{job_id}/rows?ids_only=1&filter=all").json
    assert ids["items"] == [r["id"] for r in page1["items"] + page2["items"]]

    searched = client.get(f"/api/jobs/{job_id}/rows?search=B").json
    assert searched["total"] == 1
    assert "B" in str(searched["items"][0]["raw_row"])
