"""PII tagging, retention and GDPR erasure helpers (standard library only).

No domain-specific field names are assumed: ``tag_pii`` combines generic
field-name tokens with value regexes (e-mail, phone, IBAN, card-like numbers).
SQL helpers use ``?`` placeholders and an allow-listed identifier validator;
they are portable to the SQLite/PostgreSQL subset used by ``app.py``.

Both ``purge_job_data`` and ``erase_subject`` deliberately leave the audit
hash columns (``prev_hash``/``hash``) untouched.  Callers should append a new
signed audit event documenting the erasure; existing entries will no longer
pass ``verify_chain`` because their ``detail`` payload changed.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

_REDACTED = "[REDACTED]"
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Generic PII field-name tokens (no student/inventory/domain vocabulary).
_NAME_TOKENS: dict[str, str] = {
    "email": "email", "mail": "email", "phone": "phone", "mobile": "phone",
    "tel": "phone", "telephone": "phone", "telefon": "phone", "fax": "phone",
    "iban": "iban", "bic": "iban", "swift": "iban", "account": "iban",
    "card": "card", "credit": "card", "debit": "card", "pan": "card",
    "cvv": "card", "cvc": "card",
    "name": "name", "surname": "name", "prezime": "name", "ime": "name",
    "address": "address", "adresa": "address", "street": "address",
    "city": "address", "zip": "address", "postcode": "address",
    "postal": "address",
    "dob": "birth_date", "birth": "birth_date", "birthday": "birth_date",
    "born": "birth_date",
    "ssn": "national_id", "passport": "national_id",
    "national_id": "national_id", "tax_id": "national_id",
    "personal_id": "national_id", "oib": "national_id",
}

_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_IBAN_CANDIDATE_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9\s]{11,35}\b", re.IGNORECASE)
_IBAN_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$", re.IGNORECASE)
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ \-]?){12,18}\d(?!\d)")
_PHONE_CANDIDATE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d\s().\-]{7,}\d)(?!\w)")
_CARD_PREFIXES = ("4", "5", "34", "37", "6")

# Columns cleared by retention / scanned for erasure.
_ROW_PAYLOAD_COLUMNS = (
    "raw_row_json", "mapped_payload_json", "skipped_fields_json",
    "reason", "override_note", "error_message", "anomaly_warning",
)


def _validate_identifier(identifier: str) -> str:
    """Reject anything that is not a plain SQL identifier."""
    if not isinstance(identifier, str) or not _IDENTIFIER_RE.fullmatch(identifier):
        raise ValueError(f"Invalid SQL identifier: {identifier!r}")
    return identifier


def _qualified(table: str, column: str) -> str:
    return f"{_validate_identifier(table)}.{_validate_identifier(column)}"


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _is_card(candidate: str) -> bool:
    digits = _digits(candidate)
    return 13 <= len(digits) <= 19 and (
        digits.startswith(_CARD_PREFIXES) or _luhn_ok(digits)
    )


def _value_tags(text: str) -> set[str]:
    tags: set[str] = set()
    if _EMAIL_RE.search(text):
        tags.add("email")
    for match in _IBAN_CANDIDATE_RE.finditer(text):
        candidate = re.sub(r"\s+", "", match.group(0)).upper()
        if 15 <= len(candidate) <= 34 and _IBAN_RE.fullmatch(candidate):
            tags.add("iban")
            break
    for match in _CARD_CANDIDATE_RE.finditer(text):
        if _is_card(match.group(0)):
            tags.add("card")
            break
    for match in _PHONE_CANDIDATE_RE.finditer(text):
        digits = _digits(match.group(0))
        if 8 <= len(digits) <= 15 and not _is_card(match.group(0)):
            tags.add("phone")
            break
    return tags


def tag_pii(values: dict) -> dict[str, list[str]]:
    """Return ``{field: [tags]}`` for a flat mapping of field -> value.

    Tags are stable, sorted strings drawn from ``email``, ``phone``, ``iban``,
    ``card``, ``name``, ``address``, ``birth_date`` and ``national_id``.
    A field can be tagged by its name, by its value, or by both.
    """
    if not isinstance(values, dict):
        raise TypeError("values must be a dict")
    result: dict[str, list[str]] = {}
    for key, value in values.items():
        field = str(key)
        tokens = set(re.split(r"[^a-z0-9]+", field.lower()))
        tags = {_NAME_TOKENS[token] for token in tokens if token in _NAME_TOKENS}
        if value is not None:
            tags.update(_value_tags(str(value)))
        result[field] = sorted(tags)
    return result


def retention_cutoff(days: int | float) -> str:
    """Return an ISO-8601 UTC timestamp ``days`` ago (app-compatible format)."""
    try:
        span = float(days)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid retention period: {days!r}") from exc
    if span < 0 or span != span:  # negative or NaN
        raise ValueError(f"Retention days must be non-negative: {days!r}")
    return (datetime.now(timezone.utc) - timedelta(days=span)).isoformat(
        timespec="seconds"
    )


def _timestamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def purge_job_data(job_id: int, conn: Any, cutoff_days: int) -> dict[str, Any]:
    """Clear payload columns of an expired job; keep IDs and hash metadata.

    Returns a summary dict.  Nothing is changed when the job is missing or
    newer than ``cutoff_days``.  Row/audit records themselves are retained so
    the audit trail and hash chain metadata (``prev_hash``/``hash``) survive.
    """
    cutoff = retention_cutoff(cutoff_days)
    summary: dict[str, Any] = {
        "purged": False, "rows_cleared": 0, "audit_details_cleared": 0,
        "cutoff": cutoff,
    }
    found = conn.execute(
        f"SELECT created_at FROM {_validate_identifier('import_jobs')} WHERE id = ?",
        (job_id,),
    ).fetchone()
    if not found:
        return summary
    created = _timestamp(found[0])
    cutoff_dt = _timestamp(cutoff)
    if created is None or cutoff_dt is None:
        if str(found[0]) >= cutoff:
            return summary
    elif created > cutoff_dt:
        return summary

    # Idempotence: once every payload column is cleared there is nothing left
    # to purge, even though the job itself is still older than the cutoff.
    remaining = " OR ".join(
        f"{_qualified('import_job_rows', name)} IS NOT NULL"
        if name != "raw_row_json"
        else f"{_qualified('import_job_rows', name)} <> '{{}}'"
        for name in _ROW_PAYLOAD_COLUMNS
    )
    has_rows = conn.execute(
        f"SELECT 1 FROM {_validate_identifier('import_job_rows')} "
        f"WHERE import_job_id = ? AND ({remaining}) LIMIT 1", (job_id,),
    ).fetchone()
    has_audit = conn.execute(
        f"SELECT 1 FROM {_validate_identifier('audit_logs')} "
        f"WHERE import_job_id = ? AND detail IS NOT NULL LIMIT 1", (job_id,),
    ).fetchone()
    if not has_rows and not has_audit:
        return summary

    for name in _ROW_PAYLOAD_COLUMNS:
        _validate_identifier(name)
    assignments = ", ".join(f"{name} = ?" for name in _ROW_PAYLOAD_COLUMNS)
    params: list[Any] = [
        "{}" if name == "raw_row_json" else None for name in _ROW_PAYLOAD_COLUMNS
    ]
    params.append(job_id)
    cursor = conn.execute(
        f"UPDATE {_validate_identifier('import_job_rows')} SET {assignments} "
        f"WHERE import_job_id = ?", params,
    )
    summary["rows_cleared"] = max(int(cursor.rowcount or 0), 0)

    cursor = conn.execute(
        f"UPDATE {_validate_identifier('audit_logs')} SET detail = ? "
        f"WHERE import_job_id = ?", (None, job_id),
    )
    summary["audit_details_cleared"] = max(int(cursor.rowcount or 0), 0)
    summary["purged"] = True
    return summary


def _redact_text(text: str, marker: str) -> str:
    return re.sub(re.escape(marker), _REDACTED, text, flags=re.IGNORECASE)


def _redact_tree(value: Any, marker: str) -> Any:
    if isinstance(value, str):
        return _redact_text(value, marker)
    if isinstance(value, list):
        return [_redact_tree(item, marker) for item in value]
    if isinstance(value, dict):
        return {
            _redact_text(key, marker) if isinstance(key, str) else key:
            _redact_tree(item, marker) for key, item in value.items()
        }
    return value


def _redact_value(value: Any, marker: str) -> Any:
    """Redact a TEXT column, parsing JSON when possible."""
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            return _redact_text(value, marker)
        redacted = _redact_tree(parsed, marker)
        return json.dumps(redacted, ensure_ascii=False, default=str)
    return _redact_text(value, marker)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def erase_subject(marker: str, conn: Any) -> dict[str, int]:
    """Redact every occurrence of ``marker`` in row payloads and audit detail.

    Matching and updating use parameterized SQL (case-insensitive, with LIKE
    wildcards in the marker escaped).  Returns ``{"rows_redacted", 
    "audit_details_redacted"}``.  Hash metadata is not modified.
    """
    marker = str(marker or "").strip()
    if not marker:
        raise ValueError("A non-empty erasure marker is required")
    like = f"%{_escape_like(marker)}%"

    row_table = _validate_identifier("import_job_rows")
    audit_table = _validate_identifier("audit_logs")
    for name in _ROW_PAYLOAD_COLUMNS + ("id", "detail"):
        _validate_identifier(name)

    row_columns = ("id",) + _ROW_PAYLOAD_COLUMNS
    row_select = ", ".join(_qualified(row_table, name) for name in row_columns)
    row_where = " OR ".join(
        f"LOWER({_qualified(row_table, name)}) LIKE LOWER(?) ESCAPE '\\'"
        for name in _ROW_PAYLOAD_COLUMNS
    )
    row_updates = ", ".join(f"{name} = ?" for name in _ROW_PAYLOAD_COLUMNS)
    rows = conn.execute(
        f"SELECT {row_select} FROM {row_table} WHERE {row_where}",
        (like,) * len(_ROW_PAYLOAD_COLUMNS),
    ).fetchall()

    rows_redacted = 0
    for row in rows:
        values = [_redact_value(row[index], marker) for index in range(1, len(row_columns))]
        if values == [row[index] for index in range(1, len(row_columns))]:
            continue
        conn.execute(
            f"UPDATE {row_table} SET {row_updates} WHERE id = ?",
            (*values, row[0]),
        )
        rows_redacted += 1

    audit_rows = conn.execute(
        f"SELECT id, detail FROM {audit_table} "
        f"WHERE LOWER(detail) LIKE LOWER(?) ESCAPE '\\'", (like,),
    ).fetchall()
    audit_details_redacted = 0
    for row_id, detail in audit_rows:
        redacted = _redact_value(detail, marker)
        if redacted == detail:
            continue
        conn.execute(
            f"UPDATE {audit_table} SET detail = ? WHERE id = ?", (redacted, row_id),
        )
        audit_details_redacted += 1

    return {
        "rows_redacted": rows_redacted,
        "audit_details_redacted": audit_details_redacted,
    }
