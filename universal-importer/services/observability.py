"""Observability helpers: structured logs, HTTP metrics, telemetry and health checks.

Everything here is standard-library only.  Storage uses the same small SQLite
subset as the rest of the application (via ``services.db_backend.connect``), so
it works with the default SQLite database and with the optional Postgres
backend.  All database access is lazy and failures in telemetry are swallowed:
observability must never break the request it is observing.

Integration (see the project notes): call ``configure_logging()`` at startup,
``ensure_tables()`` from ``init_db()``, ``REQUEST_METRICS.observe(...)`` from an
``after_request`` hook, ``trace(...)`` next to ``audit(...)``, and expose
``metrics_snapshot()`` / ``get_telemetry()`` from small API routes.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from services.security import is_safe_target_url

EVENT_LOGGER_NAME = "universal_importer.events"
_HANDLER_MARKER = "_ui_observability_handler"
_MAX_FIELD_CHARS = 16_000
_MAX_TRACKED_PATHS = 500
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------

class JsonEventFormatter(logging.Formatter):
    """Render every log record as one line of UTF-8 JSON."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _now(),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "event", None) or record.getMessage(),
            "message": record.getMessage(),
        }
        fields = getattr(record, "event_fields", None)
        if isinstance(fields, dict):
            for key, value in fields.items():
                if key not in payload:
                    payload[key] = _jsonable(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = record.stack_info
        return json.dumps(payload, ensure_ascii=False, default=str)


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value


class _Utf8SafeStreamHandler(logging.StreamHandler):
    """Stream handler that degrades to escaped ASCII if a console rejects UTF-8."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            try:
                self.stream.write(line + self.terminator)
            except UnicodeEncodeError:
                self.stream.write(json.dumps(json.loads(line), ensure_ascii=True) + self.terminator)
            self.flush()
        except Exception:  # logging must never take down the caller
            self.handleError(record)


def _safe_stream(stream: Any) -> Any:
    # Windows consoles default to cp1252; reconfigure when the stream allows it.
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError, TypeError):
        pass
    return stream


def _resolve_level(level: Any) -> int:
    if level is None:
        level = os.environ.get("UI_LOG_LEVEL", "INFO")
    if isinstance(level, str):
        resolved = logging.getLevelName(level.strip().upper())
        return resolved if isinstance(resolved, int) else logging.INFO
    try:
        return int(level)
    except (TypeError, ValueError):
        return logging.INFO


def configure_logging(level: Any = None, *, stream: Any | None = None) -> logging.Logger:
    """Install exactly one JSON handler on the event logger and return it.

    ``level`` accepts a name or number; unset means ``UI_LOG_LEVEL`` or INFO.
    The dedicated logger does not propagate, so root handlers cannot duplicate
    events.  Repeated calls reuse/replace the existing handler in place.
    """
    logger = logging.getLogger(EVENT_LOGGER_NAME)
    resolved = _resolve_level(level)
    target = _safe_stream(sys.stdout if stream is None else stream)

    marked = [handler for handler in logger.handlers
              if getattr(handler, _HANDLER_MARKER, False)]
    handler = marked[0] if marked else None
    for duplicate in marked[1:]:
        logger.removeHandler(duplicate)
    if handler is None:
        handler = _Utf8SafeStreamHandler(target)
        setattr(handler, _HANDLER_MARKER, True)
        logger.addHandler(handler)
    else:
        handler.stream = target
    handler.setLevel(resolved)
    handler.setFormatter(JsonEventFormatter())

    logger.setLevel(resolved)
    logger.propagate = False
    return logger


def log_event(event: str, *, level: Any = logging.INFO, **fields: Any) -> None:
    """Emit ``event`` plus ``fields`` as a structured JSON log line."""
    logger = logging.getLogger(EVENT_LOGGER_NAME)
    if not any(getattr(handler, _HANDLER_MARKER, False) for handler in logger.handlers):
        configure_logging()  # lazy default: events are never silently dropped
    logger.log(
        _resolve_level(level), "%s", event,
        extra={"event": event, "event_fields": fields},
    )


# ---------------------------------------------------------------------------
# Request metrics (process-local, thread-safe)
# ---------------------------------------------------------------------------

def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _bound_name(value: float) -> str:
    return format(value, "g")


class RequestMetrics:
    """Counters and latency histograms keyed by ``(path, status)``.

    ``observe`` takes wall-clock seconds (``time.perf_counter()`` deltas).
    Numeric path segments are collapsed to ``:id`` to keep cardinality bounded;
    beyond ``MAX_TRACKED_PATHS`` distinct paths everything falls into ``other``.
    """

    def __init__(self, buckets: tuple[float, ...] = _LATENCY_BUCKETS) -> None:
        self._buckets = tuple(float(value) for value in buckets)
        self._data: dict[tuple[str, int], dict[str, Any]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def normalize_path(path: Any) -> str:
        raw = str(path or "/").split("?", 1)[0] or "/"
        parts = [
            ":id" if segment.isdigit() else segment
            for segment in raw.split("/")
        ]
        return "/".join(parts)

    def observe(self, path: Any, status: Any, duration_seconds: float) -> float:
        try:
            seconds = max(0.0, float(duration_seconds))
        except (TypeError, ValueError):
            seconds = 0.0
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = 0
        key = (self.normalize_path(path), code)
        with self._lock:
            if key not in self._data and len(self._data) >= _MAX_TRACKED_PATHS:
                key = ("other", code)
            entry = self._data.setdefault(key, {
                "count": 0,
                "sum": 0.0,
                "min": seconds,
                "max": seconds,
                "buckets": [0] * len(self._buckets),
            })
            entry["count"] += 1
            entry["sum"] += seconds
            entry["min"] = min(entry["min"], seconds)
            entry["max"] = max(entry["max"], seconds)
            for index, bound in enumerate(self._buckets):
                if seconds <= bound:
                    entry["buckets"][index] += 1
        return seconds

    # Friendly alias used by some callers.
    record = observe

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            paths: dict[str, dict[str, Any]] = {}
            total = 0
            errors = 0
            for (path, code), entry in sorted(self._data.items()):
                count = entry["count"]
                total += count
                if code >= 400:
                    errors += count
                buckets = {_bound_name(bound): entry["buckets"][index]
                           for index, bound in enumerate(self._buckets)}
                buckets["+Inf"] = count
                paths.setdefault(path, {})[str(code)] = {
                    "count": count,
                    "sum_seconds": round(entry["sum"], 6),
                    "avg_seconds": round(entry["sum"] / count, 6) if count else 0.0,
                    "min_seconds": round(entry["min"], 6),
                    "max_seconds": round(entry["max"], 6),
                    "buckets": buckets,
                }
        return {
            "generated_at": _now(),
            "paths": paths,
            "totals": {"requests": total, "errors": errors},
        }

    def reset(self) -> None:
        with self._lock:
            self._data.clear()


REQUEST_METRICS = RequestMetrics()


def metrics_snapshot(metrics: RequestMetrics | None = None) -> dict[str, str | dict[str, Any]]:
    """Return ``{"text": Prometheus exposition, "json": machine-readable data}``."""
    data = (metrics or REQUEST_METRICS).snapshot()
    lines = [
        "# HELP ui_http_requests_total Total HTTP requests observed by this process.",
        "# TYPE ui_http_requests_total counter",
        "# HELP ui_http_request_duration_seconds HTTP request latency in seconds.",
        "# TYPE ui_http_request_duration_seconds histogram",
    ]
    for path, statuses in data["paths"].items():
        for status, stats in statuses.items():
            labels = f'path="{_escape_label(path)}",status="{status}"'
            lines.append(f"ui_http_requests_total{{{labels}}} {stats['count']}")
            for bound, count in stats["buckets"].items():
                lines.append(
                    f'ui_http_request_duration_seconds_bucket{{{labels},le="{bound}"}} {count}'
                )
            lines.append(
                f"ui_http_request_duration_seconds_sum{{{labels}}} {stats['sum_seconds']}"
            )
            lines.append(
                f"ui_http_request_duration_seconds_count{{{labels}}} {stats['count']}"
            )
    return {"text": "\n".join(lines) + "\n", "json": data}


# ---------------------------------------------------------------------------
# Telemetry storage
# ---------------------------------------------------------------------------

_db_factory: Callable[[], Any] | None = None


def set_db_factory(factory: Callable[[], Any] | None) -> None:
    """Override the connection factory (used by tests / custom deployments)."""
    global _db_factory
    _db_factory = factory


def _connect() -> Any:
    if _db_factory is not None:
        return _db_factory()
    from services.db_backend import connect  # lazy: keeps import side effects minimal
    return connect()


# Portable DDL: no AUTOINCREMENT (Postgres uses BIGSERIAL via init_schema only).
TELEMETRY_DDL = """CREATE TABLE IF NOT EXISTS telemetry (
    id INTEGER PRIMARY KEY,
    job_id INTEGER,
    event TEXT NOT NULL,
    fields_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
)"""


def ensure_tables(conn: Any | None = None) -> None:
    """Create the telemetry table; safe to call on every startup or connection."""
    if conn is not None:
        conn.execute(TELEMETRY_DDL)
        return
    with _connect() as connection:
        connection.execute(TELEMETRY_DDL)


def trace(job_id: int | None, event: str, **fields: Any) -> int | None:
    """Append a telemetry row.  Returns its id, or ``None`` on storage failure."""
    event_name = str(event or "").strip() or "unknown"
    payload = json.dumps(fields, ensure_ascii=False, default=str, sort_keys=True)
    if len(payload) > _MAX_FIELD_CHARS:
        payload = json.dumps(
            {"truncated": True, "preview": payload[:_MAX_FIELD_CHARS]},
            ensure_ascii=False,
        )
    try:
        with _connect() as conn:
            conn.execute(TELEMETRY_DDL)
            cursor = conn.execute(
                "INSERT INTO telemetry (job_id, event, fields_json, created_at) "
                "VALUES (?, ?, ?, ?)",
                (job_id, event_name, payload, _now()),
            )
            row_id = int(cursor.lastrowid) if cursor.lastrowid is not None else None
        return row_id
    except Exception as exc:
        log_event("telemetry_write_failed", job_id=job_id, event=event_name, error=str(exc))
        return None


def get_telemetry(job_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
    """Newest telemetry rows, optionally filtered by job, for an API endpoint."""
    try:
        cap = max(1, min(int(limit), 500))
        with _connect() as conn:
            conn.execute(TELEMETRY_DDL)
            if job_id is None:
                rows = conn.execute(
                    "SELECT id, job_id, event, fields_json, created_at FROM telemetry "
                    "ORDER BY id DESC LIMIT ?", (cap,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, job_id, event, fields_json, created_at FROM telemetry "
                    "WHERE job_id = ? ORDER BY id DESC LIMIT ?", (job_id, cap),
                ).fetchall()
    except Exception as exc:
        log_event("telemetry_read_failed", job_id=job_id, error=str(exc))
        return []
    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            parsed = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            parsed = {}
        items.append({
            "id": row["id"], "job_id": row["job_id"], "event": row["event"],
            "fields": parsed if isinstance(parsed, dict) else {},
            "created_at": row["created_at"],
        })
    return items


def prune(days: float = 30) -> int:
    """Delete telemetry rows older than ``days``; return the deleted count."""
    try:
        span = max(0.0, float(days))
    except (TypeError, ValueError):
        span = 30.0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=span)).isoformat(timespec="seconds")
    try:
        with _connect() as conn:
            conn.execute(TELEMETRY_DDL)
            cursor = conn.execute("DELETE FROM telemetry WHERE created_at < ?", (cutoff,))
            deleted = int(cursor.rowcount or 0)
        return deleted
    except Exception as exc:
        log_event("telemetry_prune_failed", error=str(exc))
        return 0


# ---------------------------------------------------------------------------
# Dependency health
# ---------------------------------------------------------------------------

def health_dependencies(
    *,
    check_ai: bool = False,
    ai_endpoint: str | None = None,
    timeout: float = 1.5,
    allow_private_ai: bool = False,
) -> dict[str, Any]:
    """Check the database and, on request, an AI endpoint with a hard timeout.

    The AI check is non-required (the app has a local DocumentAI fallback) and
    is skipped unless ``check_ai=True``.  Private/loopback URLs are rejected by
    default; pass ``allow_private_ai=True`` for a local Ollama instance.
    """
    checks: list[dict[str, Any]] = []

    started = time.monotonic()
    try:
        with _connect() as conn:
            conn.execute("SELECT 1").fetchone()
        ok, detail = True, "database reachable"
    except Exception as exc:
        ok, detail = False, f"database error: {str(exc)[:200]}"
    checks.append({
        "name": "database", "ok": ok, "required": True, "detail": detail,
        "latency_ms": round((time.monotonic() - started) * 1000, 2),
    })

    if check_ai:
        endpoint = (ai_endpoint or os.environ.get("UI_AI_ENDPOINT")
                    or os.environ.get("AI_API_ENDPOINT") or "")
        started = time.monotonic()
        safe, reason = is_safe_target_url(endpoint, allow_private=allow_private_ai)
        if not safe:
            ok, detail = False, f"unsafe AI endpoint: {reason or 'missing URL'}"
        else:
            try:
                request = urllib.request.Request(
                    endpoint, method="GET",
                    headers={"User-Agent": "universal-importer-health/1"},
                )
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    code = int(getattr(response, "status", None)
                               or getattr(response, "code", 200))
                ok, detail = 200 <= code < 400, f"HTTP {code}"
            except Exception as exc:
                ok, detail = False, f"AI endpoint error: {str(exc)[:200]}"
        checks.append({
            "name": "ai_endpoint", "ok": ok, "required": False, "detail": detail,
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
        })

    return {
        "ok": all(check["ok"] for check in checks if check["required"]),
        "checks": checks,
        "checked_at": _now(),
    }
