"""Offline tests for structured logging, metrics, telemetry and notifications."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import notifications, observability  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def event_logger():
    """Isolate the event logger's handlers from the rest of the test suite."""
    logger = logging.getLogger(observability.EVENT_LOGGER_NAME)
    saved = (list(logger.handlers), logger.level, logger.propagate)
    logger.handlers.clear()
    yield logger
    logger.handlers.clear()
    for handler in saved[0]:
        logger.addHandler(handler)
    logger.setLevel(saved[1])
    logger.propagate = saved[2]


@pytest.fixture
def wired_db(monkeypatch):
    """One shared in-memory SQLite database for both new services."""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    factory = lambda: conn  # noqa: E731
    monkeypatch.setattr(observability, "_db_factory", factory)
    monkeypatch.setattr(notifications, "_db_factory", factory)
    yield conn
    conn.close()


class _FakeResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# ---------------------------------------------------------------------------
# Structured logging
# ---------------------------------------------------------------------------

def test_configure_logging_has_no_duplicate_handlers(event_logger):
    stream = io.StringIO()
    observability.configure_logging("DEBUG", stream=stream)
    observability.configure_logging("INFO", stream=stream)
    assert len(event_logger.handlers) == 1
    assert event_logger.level == logging.INFO
    assert event_logger.propagate is False

    # A stale marked handler (e.g. from a reload) is removed, not duplicated.
    stale = logging.StreamHandler(io.StringIO())
    setattr(stale, observability._HANDLER_MARKER, True)
    event_logger.addHandler(stale)
    observability.configure_logging(stream=stream)
    assert len(event_logger.handlers) == 1

    observability.log_event("import.started", job_id=7, note="željko")
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "import.started"
    assert record["job_id"] == 7
    assert record["note"] == "željko"
    assert record["level"] == "INFO"


def test_log_event_self_configures_without_a_stream(event_logger):
    # No handlers configured: log_event must install one lazily and not raise
    # even when stdout has no reconfigure() method (pytest capture / Windows).
    observability.log_event("startup", component="observability")
    assert len(event_logger.handlers) == 1


# ---------------------------------------------------------------------------
# Request metrics
# ---------------------------------------------------------------------------

def test_metrics_counts_and_latency_histograms():
    metrics = observability.RequestMetrics()
    metrics.observe("/api/jobs/12", 200, 0.01)
    metrics.observe("/api/jobs/13", 200, 0.40)
    metrics.observe("/api/jobs/12", 500, 1.20)

    data = metrics.snapshot()
    assert data["totals"] == {"requests": 3, "errors": 1}
    ok = data["paths"]["/api/jobs/:id"]["200"]
    assert ok["count"] == 2
    assert ok["min_seconds"] == 0.01
    assert ok["max_seconds"] == 0.4
    assert ok["sum_seconds"] == pytest.approx(0.41)
    assert ok["buckets"]["0.01"] == 1
    assert ok["buckets"]["0.5"] == 2
    assert ok["buckets"]["+Inf"] == 2
    assert data["paths"]["/api/jobs/:id"]["500"]["buckets"]["+Inf"] == 1


def test_metrics_snapshot_text_and_json():
    metrics = observability.RequestMetrics()
    metrics.observe("/api/health", 200, 0.002)
    snapshot = observability.metrics_snapshot(metrics)

    assert 'ui_http_requests_total{path="/api/health",status="200"} 1' in snapshot["text"]
    assert 'ui_http_request_duration_seconds_bucket{path="/api/health",status="200",le="+Inf"} 1' in snapshot["text"]
    assert "ui_http_request_duration_seconds_count" in snapshot["text"]
    assert snapshot["json"]["paths"]["/api/health"]["200"]["count"] == 1


def test_metrics_are_thread_safe():
    metrics = observability.RequestMetrics()

    def observe(_: int) -> None:
        metrics.observe("/api/concurrent", 200, 0.001)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(observe, range(100)))
    assert metrics.snapshot()["paths"]["/api/concurrent"]["200"]["count"] == 100


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------

def test_trace_insert_and_prune(wired_db):
    row_id = observability.trace(42, "job_completed", status="completed", counts={"ok": 2})
    assert isinstance(row_id, int)

    row = wired_db.execute("SELECT * FROM telemetry WHERE id = ?", (row_id,)).fetchone()
    assert row["job_id"] == 42
    assert row["event"] == "job_completed"
    assert row["created_at"]
    assert json.loads(row["fields_json"]) == {"status": "completed", "counts": {"ok": 2}}

    items = observability.get_telemetry(job_id=42)
    assert items[0]["event"] == "job_completed"
    assert items[0]["fields"]["counts"] == {"ok": 2}

    old = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")
    wired_db.execute(
        "INSERT INTO telemetry (job_id, event, fields_json, created_at) VALUES (?, ?, ?, ?)",
        (1, "stale", "{}", old),
    )
    wired_db.commit()
    assert observability.prune(days=3) == 1
    remaining = wired_db.execute("SELECT event FROM telemetry ORDER BY id").fetchall()
    assert [item["event"] for item in remaining] == ["job_completed"]


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------

def test_health_dependencies_with_fake_db(wired_db):
    result = observability.health_dependencies()
    assert result["ok"] is True
    assert result["checks"][0]["name"] == "database"
    assert result["checks"][0]["ok"] is True
    assert result["checks"][0]["latency_ms"] >= 0
    assert result["checked_at"]


def test_health_dependencies_db_failure(monkeypatch):
    def broken():
        raise OSError("db down")

    monkeypatch.setattr(observability, "_db_factory", broken)
    result = observability.health_dependencies()
    assert result["ok"] is False
    assert "db down" in result["checks"][0]["detail"]


def test_health_dependencies_ai_endpoint_timeout_and_url_safety(wired_db, monkeypatch):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append((request.full_url, timeout))
        return _FakeResponse()

    monkeypatch.setattr(observability.urllib.request, "urlopen", fake_urlopen)
    result = observability.health_dependencies(
        check_ai=True, ai_endpoint="https://example.com/health", timeout=0.25,
    )
    assert result["ok"] is True  # AI is an optional dependency
    ai = result["checks"][1]
    assert ai["name"] == "ai_endpoint" and ai["ok"] is True
    assert calls == [("https://example.com/health", 0.25)]

    calls.clear()
    unsafe = observability.health_dependencies(
        check_ai=True, ai_endpoint="http://127.0.0.1:11434/api/generate",
    )
    assert unsafe["checks"][1]["ok"] is False
    assert calls == []  # rejected before opening a socket


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

JOB_PAYLOAD = {
    "job_id": 7, "status": "completed", "counts": {"done": 3, "failed": 1},
}


def test_notification_inapp_records_domain_agnostic_message(wired_db, monkeypatch):
    monkeypatch.delenv("UI_NOTIFY_CHANNELS", raising=False)
    result = notifications.notify("job_completed", JOB_PAYLOAD, channels=["inapp"])[0]
    assert result["status"] == "sent"

    row = wired_db.execute("SELECT * FROM notifications WHERE id = ?", (result["id"],)).fetchone()
    assert row["channel"] == "inapp"
    assert row["attempts"] == 1
    assert row["sent_at"]
    for fragment in ("7", "completed", "done: 3", "failed: 1"):
        assert fragment in row["message"]


def test_slack_signature_and_url_rejection(wired_db, monkeypatch):
    monkeypatch.setenv("UI_SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/token")
    monkeypatch.setenv("UI_SLACK_SIGNING_SECRET", "s3cr3t")
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        return _FakeResponse(status=204)

    monkeypatch.setattr(notifications.urllib.request, "urlopen", fake_urlopen)
    result = notifications.notify("job_completed", JOB_PAYLOAD, channels=["slack"])[0]
    assert result["status"] == "sent" and len(seen) == 1

    request = seen[0]
    assert request.full_url == "https://hooks.slack.com/services/T/B/token"
    body = json.loads(request.data.decode("utf-8"))
    assert "job 7" in body["text"]
    assert "completed" in body["text"] and "done: 3" in body["text"]
    # Request.add_header() normalises keys with .capitalize().
    timestamp = request.headers["X-slack-request-timestamp"]
    expected = "v0=" + hmac.new(
        b"s3cr3t", b"v0:" + timestamp.encode("ascii") + b":" + request.data, hashlib.sha256,
    ).hexdigest()
    assert request.headers["X-slack-signature"] == expected

    # Private/loopback webhook targets are rejected without any network call.
    monkeypatch.setenv("UI_SLACK_WEBHOOK_URL", "http://127.0.0.1:9000/hook")
    seen.clear()
    rejected = notifications.notify("job_failed", JOB_PAYLOAD, channels=["slack"])[0]
    assert rejected["status"] == "failed" and seen == []
    row = wired_db.execute(
        "SELECT last_error FROM notifications WHERE id = ?", (rejected["id"],)
    ).fetchone()
    assert "URL" in row["last_error"]


def test_teams_webhook_payload(wired_db, monkeypatch):
    monkeypatch.setenv("UI_TEAMS_WEBHOOK_URL", "https://outlook.office.com/webhook/abc")
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        return _FakeResponse(status=200)

    monkeypatch.setattr(notifications.urllib.request, "urlopen", fake_urlopen)
    result = notifications.notify("job_failed", JOB_PAYLOAD, channels=["teams"])[0]
    assert result["status"] == "sent"
    body = json.loads(seen[0].data.decode("utf-8"))
    assert body["@type"] == "MessageCard"
    assert "job 7" in body["text"] and "failed: 1" in body["text"]


def test_email_notification_via_fake_smtp(wired_db, monkeypatch):
    env = {
        "UI_SMTP_HOST": "smtp.example.com", "UI_SMTP_PORT": "587",
        "UI_SMTP_USER": "bot@example.com", "UI_SMTP_PASSWORD": "pw",
        "UI_SMTP_FROM": "bot@example.com", "UI_SMTP_TO": "ops@example.com",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.host, self.port, self.timeout = host, port, timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            sent.append("starttls")

        def login(self, user, password):
            sent.append("login")

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr(notifications.smtplib, "SMTP", FakeSMTP)
    result = notifications.notify("job_completed", JOB_PAYLOAD, channels=["email"])[0]
    assert result["status"] == "sent"
    assert sent[:2] == ["starttls", "login"]
    content = sent[-1].get_content()
    assert "job 7" in content and "completed" in content and "done: 3" in content

    row = wired_db.execute("SELECT recipient FROM notifications WHERE id = ?", (result["id"],)).fetchone()
    assert row["recipient"] == "ops@example.com"


def test_retry_failed_delivery(wired_db, monkeypatch):
    monkeypatch.setenv("UI_SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/token")
    monkeypatch.delenv("UI_SLACK_SIGNING_SECRET", raising=False)
    state = {"fail": True}

    def fake_urlopen(request, timeout=None):
        if state["fail"]:
            raise OSError("network down")
        return _FakeResponse(status=200)

    monkeypatch.setattr(notifications.urllib.request, "urlopen", fake_urlopen)
    first = notifications.notify("job_failed", JOB_PAYLOAD, channels=["slack"])[0]
    assert first["status"] == "failed"
    row = wired_db.execute(
        "SELECT status, attempts, last_error FROM notifications WHERE id = ?", (first["id"],)
    ).fetchone()
    assert row["status"] == "failed" and row["attempts"] == 1
    assert "network down" in row["last_error"]

    state["fail"] = False
    assert notifications.retry_failed(max_attempts=3) == {
        "attempted": 1, "succeeded": 1, "failed": 0,
    }
    row = wired_db.execute(
        "SELECT status, attempts, sent_at FROM notifications WHERE id = ?", (first["id"],)
    ).fetchone()
    assert row["status"] == "sent" and row["attempts"] == 2 and row["sent_at"]
    assert notifications.retry_failed(max_attempts=3)["attempted"] == 0
