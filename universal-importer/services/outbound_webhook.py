"""Outbound webhook subscriptions, signed delivery and delivery log.

Public API::

    subscribe(url, event_types, secret) -> dict
    list_subscriptions() -> list[dict]
    unsubscribe(id) -> bool
    dispatch(event_type, payload) -> list[dict]

Deliveries are HMAC-SHA256 signed (``X-UImporter-Signature: sha256=<hex>``)
over the exact JSON bytes sent.  Failed deliveries retry up to three times with
exponential backoff and every dispatch is recorded in ``webhook_deliveries``.
URLs are validated with ``services.security.is_safe_target_url`` both at
subscription time and immediately before each send.  Secrets are encrypted at
rest and never returned by the read APIs or included in error messages.

Storage follows the application's configured backend by default, so webhook
subscriptions and deliveries live in the same SQLite/Postgres database as jobs
and audit logs.  Set ``UI_WEBHOOK_DB`` only when a separate SQLite file is
explicitly wanted (legacy/test isolation).  Set ``UI_WEBHOOK_BACKOFF_BASE`` to
shorten delivery retries in tests (or monkeypatch ``time.sleep``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from services import crypto, db_backend
from services.security import is_safe_target_url

MAX_PAYLOAD_BYTES = 256 * 1024
DEFAULT_TIMEOUT = 10
DEFAULT_MAX_ATTEMPTS = 3
_RETRYABLE = frozenset({429, 500, 502, 503, 504})
_USER_AGENT = "Universal-Importer-Webhooks/1.0"

SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    event_types_json TEXT NOT NULL,
    secret_encrypted TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_bytes INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    response_status INTEGER,
    error TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
"""


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db_path() -> str | None:
    """Explicit SQLite override; ``None`` means use the application's backend."""
    override = os.environ.get("UI_WEBHOOK_DB", "").strip()
    return override or None


def _connect() -> sqlite3.Connection | Any:
    override = _db_path()
    if override:
        path = Path(override)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn
    return db_backend.connect()


@contextmanager
def _connection() -> Iterator[Any]:
    conn = _connect()
    try:
        db_backend.init_schema(SCHEMA, conn)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        # SQLite context managers only commit; Postgres wrapper closes on exit.
        # Closing here is safe for both and avoids leaking pooled-less handles.
        conn.close()


def init_tables(conn: Any | None = None) -> None:
    """Create the webhook tables on the configured app backend if desired."""
    if conn is not None:
        db_backend.init_schema(SCHEMA, conn)
        return
    with _connection():
        pass


def _validate_url(url: Any) -> str:
    candidate = str(url or "").strip()
    safe, reason = is_safe_target_url(candidate)
    if not safe:
        raise ValueError(f"Unsafe webhook URL: {reason}")
    return candidate


def _event_types(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        raise ValueError("event_types must be a list of event names.")
    names: list[str] = []
    for item in value:
        name = str(item).strip()
        if not name:
            raise ValueError("event_types must not contain empty names.")
        if name not in names:
            names.append(name)
    if not names:
        raise ValueError("event_types must contain at least one event name.")
    return names


def _public(row: Any) -> dict[str, Any]:
    """Subscription view without the stored secret."""
    return {
        "id": int(row["id"]),
        "url": row["url"],
        "event_types": json.loads(row["event_types_json"]),
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
    }


def subscribe(url: str, event_types: Any, secret: str) -> dict[str, Any]:
    """Register a webhook.  The secret is encrypted before storage."""
    safe_url = _validate_url(url)
    names = _event_types(event_types)
    secret_text = str(secret or "")
    if len(secret_text) < 8:
        raise ValueError("Webhook secret must be at least 8 characters long.")
    encrypted = crypto.encrypt_secret(secret_text)
    created = _now()
    with _connection() as conn:
        cur = conn.execute(
            """INSERT INTO webhook_subscriptions
               (url, event_types_json, secret_encrypted, is_active, created_at)
               VALUES (?, ?, ?, 1, ?)""",
            (safe_url, json.dumps(names, ensure_ascii=False), encrypted, created),
        )
        sub_id = int(cur.lastrowid)
    return {
        "id": sub_id, "url": safe_url, "event_types": names,
        "is_active": True, "created_at": created,
    }


def list_subscriptions(*, include_inactive: bool = False) -> list[dict[str, Any]]:
    """Return subscription metadata; secrets are never returned."""
    with _connection() as conn:
        if include_inactive:
            rows = conn.execute("SELECT * FROM webhook_subscriptions ORDER BY id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM webhook_subscriptions WHERE is_active = 1 ORDER BY id"
            ).fetchall()
    return [_public(row) for row in rows]


def unsubscribe(sub_id: Any) -> bool:
    """Deactivate a subscription.  Returns True when a row was deactivated."""
    try:
        identifier = int(sub_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("Subscription id must be an integer.") from exc
    with _connection() as conn:
        cur = conn.execute(
            "UPDATE webhook_subscriptions SET is_active = 0 WHERE id = ? AND is_active = 1",
            (identifier,),
        )
        return cur.rowcount > 0


def _backoff_base() -> float:
    try:
        return max(0.0, float(os.environ.get("UI_WEBHOOK_BACKOFF_BASE", "0.05")))
    except ValueError:
        return 0.05


def _signature(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _deliver(
    url: str, event_type: str, body: bytes, secret: str,
    *, max_attempts: int,
) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
        "X-UImporter-Signature": _signature(secret, body),
        "X-UImporter-Event": event_type,
    }
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    base = _backoff_base()
    last_error = "delivery failed"
    response_status: int | None = None
    for attempt in range(1, max_attempts + 1):
        retryable = False
        try:
            with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT) as response:
                final = getattr(response, "geturl", None)
                final_url = final() if callable(final) else ""
                if final_url:
                    _validate_url(final_url)
                response_status = int(getattr(response, "status", 200) or 200)
                if response_status < 400:
                    return {
                        "ok": True, "attempts": attempt,
                        "status": response_status, "error": None,
                    }
                last_error = f"HTTP {response_status}"
                retryable = response_status in _RETRYABLE
        except urllib.error.HTTPError as exc:
            response_status = int(exc.code)
            last_error = f"HTTP {exc.code}"
            retryable = exc.code in _RETRYABLE
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Do not include str(exc): it can contain the URL or headers.
            last_error = type(exc).__name__
            retryable = True
        if retryable and attempt < max_attempts:
            time.sleep(min(1.0, base * (2 ** (attempt - 1))))
        else:
            break
    return {
        "ok": False, "attempts": max_attempts,
        "status": response_status, "error": last_error,
    }


def dispatch(
    event_type: str, payload: Any, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> list[dict[str, Any]]:
    """Deliver ``payload`` to all subscribers of ``event_type`` and log results."""
    event = str(event_type or "").strip()
    if not event:
        raise ValueError("event_type must not be empty.")
    body = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    ).encode("utf-8")
    if len(body) > MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"Webhook payload is {len(body)} bytes; limit is {MAX_PAYLOAD_BYTES} bytes (256 KB)."
        )
    attempts = min(max(1, int(max_attempts)), 5)

    # Čitanje pretplata, mrežna isporuka i pisanje loga namjerno su odvojene
    # transakcije: DB konekcija ne smije ostati otvorena tijekom retry/spavanja.
    with _connection() as conn:
        subscriptions = [dict(row) for row in conn.execute(
            "SELECT * FROM webhook_subscriptions WHERE is_active = 1 ORDER BY id"
        ).fetchall()]
    results: list[dict[str, Any]] = []
    logs: list[tuple[Any, ...]] = []
    for row in subscriptions:
        names = json.loads(row["event_types_json"])
        if event not in names:
            continue
        result: dict[str, Any] = {
            "subscription_id": int(row["id"]), "url": row["url"], "event": event,
        }
        try:
            url = _validate_url(row["url"])
            secret = crypto.decrypt_secret(row["secret_encrypted"])
            if not secret:
                raise ValueError("Stored webhook secret cannot be decrypted.")
            outcome = _deliver(url, event, body, secret, max_attempts=attempts)
        except ValueError as exc:
            outcome = {"ok": False, "attempts": 0, "status": None, "error": str(exc)}
        result.update(outcome)
        stamp = _now()
        logs.append((
            int(row["id"]), event, len(body),
            "delivered" if outcome["ok"] else "failed",
            int(outcome["attempts"]), outcome.get("status"),
            outcome.get("error"), stamp, stamp if outcome["ok"] else None,
        ))
        results.append(result)
    if logs:
        with _connection() as conn:
            conn.executemany(
                """INSERT INTO webhook_deliveries
                   (subscription_id, event_type, payload_bytes, status, attempts,
                    response_status, error, created_at, delivered_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                logs,
            )
    return results


def list_deliveries(
    *, limit: int = 50, subscription_id: Any = None, event_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return the newest delivery log entries first."""
    clauses: list[str] = []
    params: list[Any] = []
    if subscription_id is not None:
        clauses.append("subscription_id = ?")
        params.append(int(subscription_id))
    if event_type:
        clauses.append("event_type = ?")
        params.append(str(event_type))
    sql = "SELECT * FROM webhook_deliveries"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(min(max(int(limit), 1), 500))
    with _connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]
