"""Field-level conflict resolution for upserts (domain-agnostic).

A target may already contain a record with the same business key.  Instead of
choosing one global behaviour ("always overwrite" / "never overwrite"), the
caller can configure a per-field policy.  No field or policy name assumes a
particular business domain.

Configuration shape (all keys optional)::

    {
      "write_mode": "upsert",
      "conflict_policy": {
        "__default__": "overwrite",
        "some_field": "keep_existing"
      }
    }

Supported policies: ``overwrite``, ``keep_existing``, ``only_if_empty``,
``coalesce``, ``max``, ``min`` and ``concat``.  Unknown policies fall back to
the default policy so a bad configuration can never corrupt a write.
"""
from __future__ import annotations

from typing import Any

DEFAULT_POLICY = "overwrite"
POLICIES = {
    "overwrite", "keep_existing", "only_if_empty", "coalesce",
    "max", "min", "concat",
}


def _present(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _number(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def resolve_value(existing: Any, incoming: Any, policy: str) -> Any:
    """Return the winning value for one field."""
    policy = str(policy or DEFAULT_POLICY).lower()
    if policy not in POLICIES:
        policy = DEFAULT_POLICY
    if policy == "overwrite":
        return incoming if _present(incoming) else existing
    if policy == "keep_existing":
        return existing if _present(existing) else incoming
    if policy == "only_if_empty":
        return incoming if not _present(existing) else existing
    if policy == "coalesce":
        return existing if _present(existing) else incoming
    if policy in ("max", "min"):
        a, b = _number(existing), _number(incoming)
        if a is None:
            return incoming
        if b is None:
            return existing
        winner = a if (policy == "max" and a >= b) or (policy == "min" and a <= b) else b
        return incoming if winner == b else existing
    if policy == "concat":
        if not _present(existing):
            return incoming
        if not _present(incoming) or str(incoming) in str(existing):
            return existing
        return f"{existing}; {incoming}"
    return incoming


def conflict_policies(config: dict[str, Any] | None) -> dict[str, str]:
    """Extract a clean ``field -> policy`` map plus the ``__default__`` key."""
    raw = (config or {}).get("conflict_policy") or {}
    if not isinstance(raw, dict):
        return {"__default__": DEFAULT_POLICY}
    out = {"__default__": str(raw.get("__default__") or DEFAULT_POLICY).lower()}
    for key, value in raw.items():
        if key == "__default__" or not isinstance(key, str):
            continue
        policy = str(value or "").lower()
        if policy in POLICIES:
            out[key] = policy
    return out


def merge_payload(
    existing: dict[str, Any] | None, incoming: dict[str, Any], config: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Merge an incoming row into an existing row using configured policies.

    ``existing`` is never mutated; the returned dict contains all fields of
    both records, with conflicts resolved field by field.
    """
    policies = conflict_policies(config)
    default = policies.get("__default__", DEFAULT_POLICY)
    result: dict[str, Any] = dict(existing or {})
    for field, value in (incoming or {}).items():
        if field in result and field in policies:
            result[field] = resolve_value(result[field], value, policies[field])
        elif field in result and default != DEFAULT_POLICY:
            result[field] = resolve_value(result[field], value, default)
        else:
            result[field] = value
    return result


def is_upsert(config: dict[str, Any] | None) -> bool:
    """Whether a target is configured to update an existing matching record."""
    mode = str((config or {}).get("write_mode") or (config or {}).get("mode") or "append").lower()
    return mode in ("update", "upsert")


def describe(config: dict[str, Any] | None) -> str:
    """Short human-readable summary for dry-run and reports."""
    policies = conflict_policies(config)
    parts = [f"{k}={v}" for k, v in sorted(policies.items())]
    return "; ".join(parts) or f"__default__={DEFAULT_POLICY}"
