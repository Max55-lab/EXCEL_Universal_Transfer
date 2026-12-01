"""Token/cost accounting for AI calls, stored in the ``ai_usage`` table.

No credential is ever written here: the table has columns for job id, provider,
model, token counts, a cost estimate and a timestamp -- nothing else.

Cost estimates are USD per 1M tokens.  The known free tiers in
``services.ai_service.FREE_MODELS`` (plus the built-in DocumentAI fallback)
are priced at **0.0** explicitly.  Estimates for paid/custom models are
configurable with the ``UI_PRICE_TABLE`` environment variable, a JSON object::

    UI_PRICE_TABLE='{"gpt-4o-mini": {"prompt": 0.15, "completion": 0.6},
                     "my-model": 0.5}'

A bare number is applied to both prompt and completion tokens.  Unknown models
have no estimate (``None``) rather than a silently wrong zero.  If the API
response exposes real usage, pass ``estimated_cost_usd`` explicitly and it wins.

All helpers accept an optional ``conn`` from ``services.db_backend.connect``;
otherwise they open a short-lived connection of their own.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from services import ai_service, db_backend

SCHEMA = """CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL,
    created_at TEXT NOT NULL
)"""

INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_ai_usage_job ON ai_usage (job_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_usage_created ON ai_usage (created_at)",
)

PRICE_NOTE = (
    "Estimates are USD per 1M tokens; known free models are 0. "
    "Override/extend them with the UI_PRICE_TABLE JSON environment variable."
)

# Snapshot for documentation/inspection. Helpers re-read UI_PRICE_TABLE at call
# time so changing the env var does not require a process restart in tests.
PRICE_TABLE: dict[str, Any] = {
    "gemini": 0.0,
    "gemini-2.0-flash": 0.0,
    "openrouter": 0.0,
    "meta-llama/llama-3.3-70b-instruct:free": 0.0,
    "groq": 0.0,
    "llama-3.3-70b-versatile": 0.0,
    "openai": 0.0,
    "gpt-4o-mini": 0.0,
    "ollama": 0.0,
    "llama3.2": 0.0,
    "documentai": 0.0,
    "DocumentAI 1.0": 0.0,
}


@contextmanager
def _connection(conn: Any | None) -> Iterator[Any]:
    own = conn is None
    if own:
        conn = db_backend.connect()
    try:
        yield conn
        if own:
            conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def _ensure_schema(conn: Any) -> None:
    statements = (SCHEMA,) + INDEX_STATEMENTS
    for statement in statements:
        sql = statement if isinstance(conn, sqlite3.Connection) else db_backend.to_postgres_sql(statement)
        conn.execute(sql)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _non_negative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def estimate_tokens(text: Any) -> int:
    """Cheap character-based token estimate (~4 chars/token); ints pass through."""
    if text is None:
        return 0
    if isinstance(text, int) and not isinstance(text, bool):
        return max(0, text)
    raw = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
    return (len(raw) + 3) // 4


def _price_table() -> dict[str, Any]:
    table: dict[str, Any] = {}
    for provider, config in ai_service.FREE_MODELS.items():
        table[provider] = 0.0
        model = config.get("model") if isinstance(config, dict) else ""
        if model:
            table[model] = 0.0
    table.setdefault("documentai", 0.0)
    table.setdefault("DocumentAI 1.0", 0.0)

    raw = os.environ.get("UI_PRICE_TABLE", "").strip()
    if raw:
        try:
            overrides = json.loads(raw)
        except (ValueError, TypeError):
            overrides = None
        if isinstance(overrides, dict):
            for key, value in overrides.items():
                table[str(key)] = value
    return table


def estimate_cost(
    provider: Any = None,
    model: Any = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> float | None:
    """Return estimated USD cost, or ``None`` when no price is configured."""
    prompt = _non_negative_int(prompt_tokens)
    completion = _non_negative_int(completion_tokens)
    table = _price_table()

    candidates: list[str] = []
    for value in (model, provider):
        if value:
            candidates.append(str(value))
            candidates.append(str(value).lower())
    if model and provider:
        candidates.extend([f"{provider}:{model}", f"{provider}/{model}"])

    entry: Any = None
    for key in candidates:
        if key in table:
            entry = table[key]
            break
    if entry is None:
        return None

    if isinstance(entry, dict):
        prompt_rate = entry.get("prompt", entry.get("input", 0.0))
        completion_rate = entry.get("completion", entry.get("output", prompt_rate))
    else:
        prompt_rate = completion_rate = entry
    try:
        cost = (prompt * float(prompt_rate) + completion * float(completion_rate)) / 1_000_000.0
    except (TypeError, ValueError):
        return None
    return round(cost, 8)


def record_usage(
    job_id: int,
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    estimated_cost_usd: float | None = None,
    conn: Any | None = None,
) -> dict[str, Any]:
    """Append one AI usage row and return it (including id and created_at)."""
    try:
        job = int(job_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("job_id must be an integer job id") from exc

    prompt = _non_negative_int(prompt_tokens)
    completion = _non_negative_int(completion_tokens)
    if estimated_cost_usd is None:
        cost = estimate_cost(provider, model, prompt, completion)
    else:
        cost = round(float(estimated_cost_usd), 8)

    with _connection(conn) as active_conn:
        _ensure_schema(active_conn)
        cursor = active_conn.execute(
            """INSERT INTO ai_usage
               (job_id, provider, model, prompt_tokens, completion_tokens,
                estimated_cost_usd, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (job, str(provider or "unknown"), str(model or "unknown"),
             prompt, completion, cost, _now()),
        )
        row_id = cursor.lastrowid
        row = active_conn.execute(
            """SELECT id, job_id, provider, model, prompt_tokens, completion_tokens,
                      estimated_cost_usd, created_at
               FROM ai_usage WHERE id = ?""",
            (row_id,),
        ).fetchone()
    return dict(row)


def usage_for_job(job_id: int, conn: Any | None = None) -> list[dict[str, Any]]:
    """All recorded AI calls for a job, oldest first."""
    with _connection(conn) as active_conn:
        _ensure_schema(active_conn)
        rows = active_conn.execute(
            """SELECT id, job_id, provider, model, prompt_tokens, completion_tokens,
                      estimated_cost_usd, created_at
               FROM ai_usage WHERE job_id = ? ORDER BY id""",
            (int(job_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def _bound(value: Any, *, end: bool) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 10 and "T" not in text:  # YYYY-MM-DD
        return text + ("T23:59:59.999999" if end else "T00:00:00")
    return text


def _empty_totals() -> dict[str, Any]:
    return {
        "calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
    }


def usage_summary(
    start: Any = None,
    end: Any = None,
    conn: Any | None = None,
) -> dict[str, Any]:
    """Aggregate usage overall and per provider / model / provider+model."""
    start_at = _bound(start, end=False)
    end_at = _bound(end, end=True)
    clauses: list[str] = []
    params: list[str] = []
    if start_at:
        clauses.append("created_at >= ?")
        params.append(start_at)
    if end_at:
        clauses.append("created_at <= ?")
        params.append(end_at)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""

    with _connection(conn) as active_conn:
        _ensure_schema(active_conn)
        rows = active_conn.execute(
            """SELECT provider, model, COUNT(*) AS calls,
                      SUM(prompt_tokens) AS prompt_tokens,
                      SUM(completion_tokens) AS completion_tokens,
                      SUM(COALESCE(estimated_cost_usd, 0)) AS estimated_cost_usd
               FROM ai_usage""" + where + """
               GROUP BY provider, model ORDER BY provider, model""",
            tuple(params),
        ).fetchall()

    grouped: list[dict[str, Any]] = []
    providers: dict[str, dict[str, Any]] = {}
    models: dict[str, dict[str, Any]] = {}
    totals = _empty_totals()
    for row in rows:
        item = dict(row)
        item["total_tokens"] = int(item["prompt_tokens"] or 0) + int(item["completion_tokens"] or 0)
        item["estimated_cost_usd"] = round(float(item["estimated_cost_usd"] or 0.0), 8)
        grouped.append(item)
        for bucket, key in ((providers, item["provider"]), (models, item["model"])):
            acc = bucket.setdefault(key, _empty_totals())
            acc["calls"] += int(item["calls"])
            acc["prompt_tokens"] += int(item["prompt_tokens"])
            acc["completion_tokens"] += int(item["completion_tokens"])
            acc["total_tokens"] += int(item["total_tokens"])
            acc["estimated_cost_usd"] = round(
                acc["estimated_cost_usd"] + item["estimated_cost_usd"], 8
            )
        totals["calls"] += int(item["calls"])
        totals["prompt_tokens"] += int(item["prompt_tokens"])
        totals["completion_tokens"] += int(item["completion_tokens"])
        totals["total_tokens"] += int(item["total_tokens"])
        totals["estimated_cost_usd"] = round(
            totals["estimated_cost_usd"] + item["estimated_cost_usd"], 8
        )

    result: dict[str, Any] = dict(totals)
    result.update({
        "providers": providers,
        "models": models,
        "by_provider": providers,
        "by_model": models,
        "by_provider_model": grouped,
        "rows": grouped,
        "start": start_at,
        "end": end_at,
        "price_note": PRICE_NOTE,
    })
    return result
