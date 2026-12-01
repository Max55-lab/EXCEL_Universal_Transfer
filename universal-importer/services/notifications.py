"""Domain-agnostic job notifications: in-app, email, Slack and Teams.

Delivery attempts are always recorded in the ``notifications`` table.  External
channels use only the standard library; webhook URLs are validated with
``services.security.is_safe_target_url`` before any socket is opened.  Failed
attempts remain in the table and can be replayed with ``retry_failed()``.

Configuration (environment):
    UI_NOTIFY_CHANNELS      comma-separated default channels (default: inapp)
    UI_SMTP_HOST/PORT/USER/PASSWORD/FROM/TO, UI_SMTP_USE_TLS
    UI_SLACK_WEBHOOK_URL, UI_SLACK_SIGNING_SECRET (optional HMAC header)
    UI_TEAMS_WEBHOOK_URL
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import smtplib
import time
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any

from services.security import is_safe_target_url

log = logging.getLogger(__name__)

CHANNELS = ("inapp", "email", "slack", "teams")
_HTTP_TIMEOUT = 5.0
_MAX_MESSAGE_CHARS = 4_000

_db_factory: Callable[[], Any] | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def set_db_factory(factory: Callable[[], Any] | None) -> None:
    """Override the connection factory (used by tests / custom deployments)."""
    global _db_factory
    _db_factory = factory


def _connect() -> Any:
    if _db_factory is not None:
        return _db_factory()
    from services.db_backend import connect  # lazy: keeps import side effects minimal
    return connect()


# Portable DDL (no AUTOINCREMENT so it also works through the Postgres wrapper).
NOTIFICATIONS_DDL = """CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT
)"""


def ensure_tables(conn: Any | None = None) -> None:
    """Create the notifications table; safe to call on every startup."""
    if conn is not None:
        conn.execute(NOTIFICATIONS_DDL)
        return
    with _connect() as connection:
        connection.execute(NOTIFICATIONS_DDL)


def render_message(event_type: str, payload: dict[str, Any] | None) -> str:
    """Build one short, domain-agnostic line with job id, status and counts."""
    data = payload if isinstance(payload, dict) else {}
    job_id = data.get("job_id", data.get("import_job_id", "n/a"))
    status = data.get("status") or event_type
    counts = data.get("counts") or {}
    if isinstance(counts, dict):
        counts_text = ", ".join(
            f"{key}: {value}" for key, value in sorted(counts.items(), key=lambda item: str(item[0]))
        ) or "n/a"
    else:
        counts_text = str(counts)
    message = (
        f"Universal Importer notification | event: {event_type} | job {job_id} "
        f"| status: {status} | counts: {counts_text}"
    )
    return message[:_MAX_MESSAGE_CHARS]


def _normalize_channels(channels: Any) -> list[str]:
    if channels is None:
        channels = os.environ.get("UI_NOTIFY_CHANNELS", "inapp").split(",")
    elif isinstance(channels, str):
        channels = [channels]
    result: list[str] = []
    for item in channels or []:
        name = str(item).strip().lower()
        if name in CHANNELS and name not in result:
            result.append(name)
    return result


def _loads(value: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _slack_headers(body: bytes, secret: str) -> dict[str, str]:
    timestamp = str(int(time.time()))
    base = b"v0:" + timestamp.encode("ascii") + b":" + body
    signature = "v0=" + hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": signature}


def _post_webhook(url: str, body: dict[str, Any], signing_secret: str = "") -> tuple[bool, str, str]:
    safe, reason = is_safe_target_url(url)
    if not safe:
        return False, f"unsafe webhook URL: {reason or 'missing URL'}", ""
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if signing_secret:
        headers.update(_slack_headers(payload, signing_secret))
    request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
            code = int(getattr(response, "status", None)
                       or getattr(response, "code", 200))
    except Exception as exc:
        return False, f"webhook error: {type(exc).__name__}: {exc}", url
    if not 200 <= code < 400:
        return False, f"webhook returned HTTP {code}", url
    return True, f"webhook accepted (HTTP {code})", url


def _deliver_email(message: str, subject: str) -> tuple[bool, str, str]:
    host = os.environ.get("UI_SMTP_HOST", "").strip()
    if not host:
        return False, "no SMTP host configured (UI_SMTP_HOST)", ""
    try:
        port = int(os.environ.get("UI_SMTP_PORT") or 25)
    except ValueError:
        port = 25
    user = os.environ.get("UI_SMTP_USER", "")
    password = os.environ.get("UI_SMTP_PASSWORD", "")
    use_tls = os.environ.get(
        "UI_SMTP_USE_TLS", "1" if port == 587 else "0"
    ).strip().lower() in ("1", "true", "yes", "on")
    sender = os.environ.get("UI_SMTP_FROM") or user or "universal-importer@localhost"
    recipients = [part.strip() for part in os.environ.get("UI_SMTP_TO", "").split(",") if part.strip()]
    if not recipients and user:
        recipients = [user]
    if not recipients:
        return False, "no SMTP recipient configured (UI_SMTP_TO)", ""

    mail = EmailMessage()
    mail["Subject"] = subject
    mail["From"] = sender
    mail["To"] = ", ".join(recipients)
    mail.set_content(message)
    try:
        with smtplib.SMTP(host, port, timeout=_HTTP_TIMEOUT) as smtp:
            if use_tls:
                smtp.starttls()
            if user and password:
                smtp.login(user, password)
            smtp.send_message(mail)
    except Exception as exc:
        return False, f"SMTP error: {type(exc).__name__}: {exc}", ", ".join(recipients)
    return True, f"sent to {', '.join(recipients)}", ", ".join(recipients)


def _deliver(
    channel: str, message: str, subject: str, payload: dict[str, Any]
) -> tuple[bool, str, str]:
    """Attempt one delivery; return ``(ok, detail, recipient)`` without DB writes."""
    if channel == "inapp":
        # The in-app channel *is* the notifications row written by notify().
        return True, "stored in-app", ""
    if channel == "email":
        return _deliver_email(message, subject)
    if channel == "slack":
        url = os.environ.get("UI_SLACK_WEBHOOK_URL", "").strip()
        if not url:
            return False, "no Slack webhook configured (UI_SLACK_WEBHOOK_URL)", ""
        return _post_webhook(
            url, {"text": message}, os.environ.get("UI_SLACK_SIGNING_SECRET", "").strip()
        )
    if channel == "teams":
        url = os.environ.get("UI_TEAMS_WEBHOOK_URL", "").strip()
        if not url:
            return False, "no Teams webhook configured (UI_TEAMS_WEBHOOK_URL)", ""
        return _post_webhook(url, {
            "@type": "MessageCard",
            "@context": "http://schema.org/extensions",
            "summary": subject,
            "text": message,
        })
    return False, f"unknown channel: {channel}", ""


def _record(
    event_type: str,
    channel: str,
    recipient: str,
    payload: dict[str, Any],
    message: str,
    status: str,
    error: str | None = None,
    row_id: int | None = None,
) -> int | None:
    """Insert a new delivery record, or update an existing one on retry."""
    timestamp = _now()
    payload_json = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True)
    try:
        with _connect() as conn:
            conn.execute(NOTIFICATIONS_DDL)
            if row_id is None:
                cursor = conn.execute(
                    """INSERT INTO notifications
                       (event_type, channel, recipient, payload_json, message, status,
                        attempts, last_error, created_at, updated_at, sent_at)
                       VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                    (event_type, channel, recipient, payload_json, message, status,
                     error, timestamp, timestamp, timestamp if status == "sent" else None),
                )
                return int(cursor.lastrowid) if cursor.lastrowid is not None else None
            conn.execute(
                """UPDATE notifications SET status = ?, attempts = attempts + 1,
                          last_error = ?, recipient = ?, updated_at = ?, sent_at = ?
                   WHERE id = ?""",
                (status, error, recipient, timestamp,
                 timestamp if status == "sent" else None, row_id),
            )
            return int(row_id)
    except Exception as exc:
        log.warning("cannot record notification (%s/%s): %s", event_type, channel, exc)
        return None


def notify(
    event_type: str,
    payload: dict[str, Any] | None,
    channels: Any = None,
) -> list[dict[str, Any]]:
    """Deliver one event to each requested channel and record every attempt.

    Returns one result dict per channel:
    ``{"channel", "status", "id", "detail"}``.
    """
    name = str(event_type or "notification")
    data = payload if isinstance(payload, dict) else {}
    message = render_message(name, data)
    job_id = data.get("job_id", data.get("import_job_id", "n/a"))
    subject = f"[Universal Importer] {name}: job {job_id} / {data.get('status', name)}"

    results: list[dict[str, Any]] = []
    for channel in _normalize_channels(channels):
        try:
            ok, detail, recipient = _deliver(channel, message, subject, data)
        except Exception as exc:
            ok, detail, recipient = False, f"{type(exc).__name__}: {exc}", ""
        status = "sent" if ok else "failed"
        row_id = _record(name, channel, recipient, data, message, status,
                         None if ok else detail)
        if not ok:
            log.warning("notification delivery failed (%s): %s", channel, detail)
        results.append({
            "channel": channel, "status": status, "id": row_id, "detail": detail,
        })
    return results


def retry_failed(max_attempts: int = 3) -> dict[str, int]:
    """Replay failed external deliveries below ``max_attempts``.

    Each replay updates the original row (attempts + 1) rather than writing a
    duplicate.  Current environment configuration is used, so a missing or
    unsafe webhook URL stays failed until it is fixed.
    """
    try:
        cap = max(1, int(max_attempts))
    except (TypeError, ValueError):
        cap = 3
    try:
        with _connect() as conn:
            conn.execute(NOTIFICATIONS_DDL)
            rows = conn.execute(
                "SELECT * FROM notifications WHERE status = 'failed' AND attempts < ? "
                "ORDER BY id", (cap,),
            ).fetchall()
    except Exception as exc:
        log.warning("cannot list failed notifications: %s", exc)
        return {"attempted": 0, "succeeded": 0, "failed": 0}

    attempted = succeeded = failed = 0
    for row in rows:
        channel = str(row["channel"] or "").lower()
        if channel == "inapp":
            # The row itself is the delivery; there is nothing to resend.
            continue
        payload = _loads(row["payload_json"])
        message = row["message"] or render_message(row["event_type"], payload)
        subject = f"[Universal Importer] retry: {row['event_type']}"
        attempted += 1
        try:
            ok, detail, recipient = _deliver(channel, message, subject, payload)
        except Exception as exc:
            ok, detail, recipient = False, f"{type(exc).__name__}: {exc}", ""
        _record(str(row["event_type"]), channel, recipient, payload, message,
                "sent" if ok else "failed", None if ok else detail,
                row_id=int(row["id"]))
        if ok:
            succeeded += 1
        else:
            failed += 1
    return {"attempted": attempted, "succeeded": succeeded, "failed": failed}
