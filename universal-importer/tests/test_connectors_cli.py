"""Registry, outbound webhook and CLI tests — no live services or network."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import sqlite3
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cli import uimport  # noqa: E402
from services import integration_connectors as ic  # noqa: E402
from services import outbound_webhook as ow  # noqa: E402


class _FakeResponse:
    """Minimal urlopen response with context management."""

    def __init__(self, body: bytes, *, status: int = 200, url: str = "https://example.test/x") -> None:
        self.body = body
        self.status = status
        self._url = url

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            return self.body
        return self.body[:size]

    def geturl(self) -> str:
        return self._url


@pytest.fixture
def webhook_db(tmp_path: Path, monkeypatch: Any) -> Path:
    path = tmp_path / "webhooks.db"
    monkeypatch.setenv("UI_WEBHOOK_DB", str(path))
    monkeypatch.setenv("UI_WEBHOOK_BACKOFF_BASE", "0")
    return path


def test_webhooks_use_app_database_by_default(tmp_path: Path, monkeypatch: Any) -> None:
    app_db = tmp_path / "app.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{app_db.as_posix()}")
    monkeypatch.delenv("UI_WEBHOOK_DB", raising=False)
    calls: list[bool] = []
    real_connect = ow.db_backend.connect

    def _counted_connect():
        calls.append(True)
        return real_connect()

    monkeypatch.setattr(ow.db_backend, "connect", _counted_connect)
    sub = ow.subscribe("https://hooks.example.test/default", ["job.completed"], "default-secret")

    with sqlite3.connect(app_db) as conn:
        rows = conn.execute("SELECT id, url FROM webhook_subscriptions").fetchall()
    assert calls
    assert rows and rows[0][1] == "https://hooks.example.test/default"
    assert rows[0][0] == sub["id"]


def test_webhook_db_override_stays_isolated(tmp_path: Path, monkeypatch: Any) -> None:
    app_db = tmp_path / "app.db"
    legacy_db = tmp_path / "legacy-webhooks.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{app_db.as_posix()}")
    monkeypatch.setenv("UI_WEBHOOK_DB", str(legacy_db))

    ow.subscribe("https://hooks.example.test/legacy", ["job.completed"], "legacy-secret")

    with sqlite3.connect(legacy_db) as conn:
        legacy_rows = conn.execute("SELECT url FROM webhook_subscriptions").fetchall()
    with sqlite3.connect(app_db) as conn:
        app_tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()}
    assert legacy_rows and legacy_rows[0][0] == "https://hooks.example.test/legacy"
    assert "webhook_subscriptions" not in app_tables


# ---------------------------------------------------------------------------
# Connector registry
# ---------------------------------------------------------------------------

def test_registry_exposes_expected_sources_and_targets() -> None:
    assert {"postgres", "mysql", "airtable", "notion", "salesforce", "api", "webhook"} <= set(
        ic.TARGET_HANDLERS
    )
    assert {"sharepoint", "onedrive", "sftp", "rest", "s3_event"} <= set(ic.SOURCE_HANDLERS)
    assert all(callable(fn) for fn in ic.SOURCE_HANDLERS.values())
    assert all(callable(fn) for fn in ic.TARGET_HANDLERS.values())

    with pytest.raises(ValueError, match="Unknown source kind"):
        ic.fetch_rows("nope", {})
    with pytest.raises(ValueError, match="Unknown target kind"):
        ic.write_rows("nope", {}, [{"a": 1}])


@pytest.mark.parametrize("kind,config", [
    ("rest", {"url": "http://127.0.0.1:5000/rows"}),
    ("rest", {"url": "file:///C:/temp/rows.json"}),
    ("rest", {"url": "https://user:pass@example.test/rows"}),
    ("sharepoint", {"url": "https://localhost/share/file.csv", "access_token": "t"}),
])
def test_connectors_reject_unsafe_urls(kind: str, config: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Unsafe"):
        ic.fetch_rows(kind, config)


@pytest.mark.parametrize("module,kind,is_source", [
    ("psycopg", "postgres", False),
    ("pymysql", "mysql", False),
    ("paramiko", "sftp", True),
])
def test_missing_optional_driver_has_actionable_error(
    monkeypatch: Any, module: str, kind: str, is_source: bool,
) -> None:
    monkeypatch.setitem(sys.modules, module, None)
    if is_source:
        config = {"host": "sftp.example.test", "username": "u", "password": "p", "remote_path": "/in/a.csv"}
        with pytest.raises(ValueError, match="pip install paramiko"):
            ic.fetch_rows(kind, config)
    else:
        with pytest.raises(ValueError, match="pip install"):
            ic.write_rows(kind, {"table": "items"}, [{"a": 1}])


def test_rest_source_reads_nested_rows_with_bearer_token(monkeypatch: Any) -> None:
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        captured.append(request)
        body = json.dumps({"data": {"items": [{"id": 1, "name": "A"}]}}).encode("utf-8")
        return _FakeResponse(body, url=request.full_url)

    monkeypatch.setattr(ic, "_http_open", fake_urlopen)
    monkeypatch.setattr(ic, "assert_safe_url_resolved", lambda *a, **k: True)
    rows = ic.fetch_rows("rest", {
        "url": "https://api.example.test/v1/rows", "token": "secret-token",
        "rows_path": "data.items",
    })
    assert rows == [{"id": 1, "name": "A"}]
    assert captured[0].get_header("Authorization") == "Bearer secret-token"
    assert captured[0].get_method() == "GET"


def test_airtable_target_batches_and_retries_429(monkeypatch: Any) -> None:
    calls: list[Any] = []
    sleeps: list[float] = []
    state = {"attempts": 0}

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        state["attempts"] += 1
        if state["attempts"] == 1:
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", {"Retry-After": "0"}, None
            )
        calls.append(request)
        return _FakeResponse(b'{"records":[{"id":"rec1"}]}', url=request.full_url)

    monkeypatch.setattr(ic, "_http_open", fake_urlopen)
    monkeypatch.setattr(ic, "assert_safe_url_resolved", lambda *a, **k: True)
    monkeypatch.setattr(ic.time, "sleep", sleeps.append)
    result = ic.write_rows("airtable", {
        "api_key": "pat-secret", "base_id": "app123", "table": "Items",
        "batch_size": 10, "retry_base": 0,
    }, [{"Name": "A"}, {"Name": "B"}])
    assert result["written"] == 2
    assert result["ids"] == ["rec1"]
    assert len(sleeps) == 1
    assert calls[0].full_url == "https://api.airtable.com/v0/app123/Items"
    assert calls[0].get_method() == "POST"
    assert calls[0].get_header("Authorization") == "Bearer pat-secret"
    assert len(json.loads(calls[0].data)["records"]) == 2


def test_graph_source_parses_downloaded_workbook(monkeypatch: Any) -> None:
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        captured.append(request)
        return _FakeResponse(b"Name,Qty\nAlpha,2\n", url=request.full_url)

    monkeypatch.setattr(ic, "_http_open", fake_urlopen)
    monkeypatch.setattr(ic, "assert_safe_url_resolved", lambda *a, **k: True)
    rows = ic.fetch_rows("sharepoint", {
        "url": "https://graph.microsoft.com/v1.0/me/drive/root:/book.csv:/content",
        "access_token": "graph-token", "filename": "book.csv",
    })
    assert rows and rows[0]["Name"] == "Alpha"
    assert captured[0].get_header("Authorization") == "Bearer graph-token"


def test_s3_event_source_uses_event_object_key(monkeypatch: Any) -> None:
    calls: list[tuple[Any, ...]] = []

    def fake_s3_object(*args: Any) -> bytes:
        calls.append(args)
        return b"Name,Qty\nBeta,3\n"

    monkeypatch.setattr(ic.cloud_ingest, "s3_object", fake_s3_object)
    body = json.dumps({"Records": [{
        "s3": {"bucket": {"name": "inbox"}, "object": {"key": "in/report%20one.csv"}}
    }]})
    rows = ic.fetch_rows("s3_event", {
        "messages": [body], "access_key": "AKID", "secret_key": "s3-secret",
    })
    assert rows and rows[0]["Qty"] == "3"
    assert calls[0][0] == "inbox"
    assert calls[0][1] == "in/report one.csv"


def test_notion_and_salesforce_targets_build_expected_requests(monkeypatch: Any) -> None:
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        captured.append(request)
        payload = {"id": "page1"} if "notion" in request.full_url else [
            {"id": "001", "success": True, "errors": []}
        ]
        return _FakeResponse(json.dumps(payload).encode("utf-8"), url=request.full_url)

    monkeypatch.setattr(ic, "_http_open", fake_urlopen)
    monkeypatch.setattr(ic, "assert_safe_url_resolved", lambda *a, **k: True)
    notion = ic.write_rows("notion", {
        "api_key": "notion-secret", "database_id": "db1", "title_property": "Title",
    }, [{"Title": "A", "Qty": 2}])
    assert notion["written"] == 1
    assert captured[0].get_header("Notion-version") == "2022-06-28"
    properties = json.loads(captured[0].data)["properties"]
    assert properties["Title"]["title"][0]["text"]["content"] == "A"
    assert properties["Qty"]["number"] == 2

    salesforce = ic.write_rows("salesforce", {
        "instance_url": "https://example.my.salesforce.com", "object": "Account",
        "access_token": "sf-token",
    }, [{"Name": "Acme"}])
    assert salesforce["written"] == 1
    assert captured[1].full_url.startswith(
        "https://example.my.salesforce.com/services/data/v59.0/composite/sobjects"
    )
    assert json.loads(captured[1].data)["records"][0]["attributes"]["type"] == "Account"


# ---------------------------------------------------------------------------
# Outbound webhooks
# ---------------------------------------------------------------------------

def test_subscribe_signs_and_logs_delivery(
    webhook_db: Path, monkeypatch: Any,
) -> None:
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        captured.append(request)
        return _FakeResponse(b"ok", status=200, url=request.full_url)

    monkeypatch.setattr(ow.urllib.request, "urlopen", fake_urlopen)
    sub = ow.subscribe("https://hooks.example.test/in", ["job.completed"], "supersecret")
    assert sub["id"] >= 1
    assert "secret" not in sub
    assert "supersecret" not in json.dumps(ow.list_subscriptions())

    results = ow.dispatch("job.completed", {"job_id": 7})
    assert results[0]["ok"] is True
    assert results[0]["attempts"] == 1
    body = b'{"job_id":7}'
    expected = "sha256=" + hmac.new(b"supersecret", body, hashlib.sha256).hexdigest()
    assert captured[0].get_header("X-uimporter-signature") == expected
    assert captured[0].get_header("X-uimporter-event") == "job.completed"
    assert captured[0].data == body

    deliveries = ow.list_deliveries()
    assert len(deliveries) == 1
    assert deliveries[0]["status"] == "delivered"
    assert deliveries[0]["payload_bytes"] == len(body)
    assert deliveries[0]["subscription_id"] == sub["id"]

    assert ow.unsubscribe(sub["id"]) is True
    assert ow.unsubscribe(sub["id"]) is False
    assert ow.list_subscriptions() == []


def test_dispatch_retries_failures_and_caps_payload(
    webhook_db: Path, monkeypatch: Any,
) -> None:
    ow.subscribe("https://hooks.example.test/retry", ["job.failed"], "retry-secret-123")
    attempts: list[str] = []
    sleeps: list[float] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        attempts.append(request.full_url)
        if len(attempts) < 3:
            raise urllib.error.HTTPError(
                request.full_url, 503, "Unavailable", {}, io.BytesIO(b"")
            )
        return _FakeResponse(b"ok", status=200, url=request.full_url)

    monkeypatch.setattr(ow.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ow.time, "sleep", sleeps.append)
    results = ow.dispatch("job.failed", {"ok": False})
    assert results[0]["ok"] is True
    assert results[0]["attempts"] == 3
    assert len(attempts) == 3
    assert len(sleeps) == 2

    log = ow.list_deliveries(event_type="job.failed")[0]
    assert log["attempts"] == 3
    assert log["status"] == "delivered"

    with pytest.raises(ValueError, match="256 KB"):
        ow.dispatch("job.failed", {"blob": "x" * (300 * 1024)})


def test_webhook_subscriptions_reject_unsafe_urls(webhook_db: Path) -> None:
    with pytest.raises(ValueError, match="Unsafe webhook URL"):
        ow.subscribe("http://127.0.0.1:5000/hook", ["job.completed"], "supersecret")
    with pytest.raises(ValueError, match="event_types"):
        ow.subscribe("https://hooks.example.test/hook", [], "supersecret")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class _CliResponse:
    def __init__(self, payload: Any, *, status: int = 200) -> None:
        self.body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status

    def __enter__(self) -> "_CliResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self.body if size < 0 else self.body[:size]


def test_cli_health_sends_url_token_and_csrf(
    monkeypatch: Any, capsys: Any,
) -> None:
    captured: list[Any] = []
    monkeypatch.setenv("UI_URL", "http://app.example.test:5000")
    monkeypatch.setenv("UI_TOKEN", "session-token")
    monkeypatch.setenv("ui_csrf", "csrf-token")

    def fake_urlopen(request: Any, timeout: int | None = None) -> _CliResponse:
        captured.append(request)
        return _CliResponse({"checks": [{"name": "Baza", "ok": True}]})

    monkeypatch.setattr(uimport.urllib.request, "urlopen", fake_urlopen)
    assert uimport.main(["health"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["checks"][0]["ok"] is True
    request = captured[0]
    assert request.full_url == "http://app.example.test:5000/api/health"
    assert request.get_header("Cookie") == "ui_session=session-token; ui_csrf=csrf-token"
    assert request.get_header("X-csrf-token") == "csrf-token"


def test_cli_upload_and_queue_build_expected_bodies(
    monkeypatch: Any, capsys: Any, tmp_path: Path,
) -> None:
    source = tmp_path / "rows.csv"
    source.write_text("a,b\n1,2\n", encoding="utf-8")
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _CliResponse:
        captured.append(request)
        return _CliResponse({"job_id": 9} if "/upload" in request.full_url else {"id": 3}, status=202)

    monkeypatch.setattr(uimport.urllib.request, "urlopen", fake_urlopen)
    assert uimport.main(["upload", str(source), "--target", "5"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["job_id"] == 9
    upload_request = captured[0]
    assert upload_request.full_url.endswith("/api/upload")
    assert upload_request.get_method() == "POST"
    assert upload_request.get_header("Content-type").startswith("multipart/form-data; boundary=")
    assert b'name="target_id"' in upload_request.data
    assert b'name="file"; filename="rows.csv"' in upload_request.data

    assert uimport.main(["queue", "noop", "--payload", '{"x": 1}']) == 0
    assert json.loads(capsys.readouterr().out) == {"id": 3}
    queue_request = captured[1]
    assert queue_request.full_url.endswith("/api/queue")
    assert json.loads(queue_request.data) == {"kind": "noop", "payload": {"x": 1}}


def test_cli_report_falls_back_to_job_endpoint(monkeypatch: Any, capsys: Any) -> None:
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _CliResponse:
        captured.append(request)
        if "/api/report/" in request.full_url:
            raise urllib.error.HTTPError(
                request.full_url, 404, "Not Found", {},
                io.BytesIO(b'{"error":"no report endpoint"}'),
            )
        return _CliResponse({
            "job": {"status": "completed", "source_filename": "rows.csv", "summary": {"done": 2}},
            "rows": [{"id": 1}], "logs": [{"event": "execution_finished"}],
        })

    monkeypatch.setattr(uimport.urllib.request, "urlopen", fake_urlopen)
    assert uimport.main(["report", "7"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["job_id"] == 7
    assert output["status"] == "completed"
    assert output["summary"] == {"done": 2}
    assert len(captured) == 2
    assert captured[1].full_url.endswith("/api/jobs/7")
