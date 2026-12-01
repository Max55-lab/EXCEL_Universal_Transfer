"""Offline golden-case evaluation of mapping plans.

Pure Python: no network, no database, no AI calls.  A caller supplies a
``mapper_callable(rows, schema)`` returning the same plan contract as
``services.ai_service.generate_plan`` (``column_mapping``, ``records``,
``global_notes``) and this module scores it against golden expectations.

Metrics are deliberately narrow: exact-match field accuracy (strict value
equality, including type), exact-match column mapping accuracy, per-case
results and an aggregate score.  Precision, recall and F1 are intentionally
*not* computed -- skip decisions and human-review flags are out of scope here.
"""
from __future__ import annotations

from typing import Any, Callable

Mapper = Callable[[list[dict[str, Any]], list[dict[str, Any]]], dict[str, Any]]


def _row_key(value: Any) -> Any:
    """Normalise a source row id so 1 and "1" compare equal."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.lstrip("+-").isdigit():
        try:
            return int(text)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return text
    return text


def _exact(a: Any, b: Any) -> bool:
    """Exact match: same value *and* same type (1 is not "1", nor True)."""
    return type(a) is type(b) and a == b


def _normalise_mapping(value: Any) -> dict[str, Any]:
    """Accept ``{col: field}``, pairs, or app-style column_mapping dicts."""
    result: dict[str, Any] = {}
    if value is None:
        return result
    if isinstance(value, dict):
        for key, target in value.items():
            result[str(key)] = None if target is None else str(target)
        return result
    for item in value:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            source, target = item[0], item[1]
        elif isinstance(item, dict):
            source = item.get("excel_column", item.get("source_column", item.get("source")))
            target = item.get("target_field", item.get("target"))
        else:
            continue
        if source is None:
            continue
        result[str(source)] = None if target is None else str(target)
    return result


def _normalise_fields(value: Any) -> dict[Any, dict[str, Any]]:
    """Accept ``{row: {field: value}}`` or a list of record-like dicts."""
    result: dict[Any, dict[str, Any]] = {}
    if value is None:
        return result
    if isinstance(value, dict):
        for row, fields in value.items():
            if isinstance(fields, dict):
                result[_row_key(row)] = dict(fields)
        return result
    for item in value:
        if not isinstance(item, dict):
            continue
        row = item.get("source_row")
        fields = item.get("fields_to_fill")
        if not isinstance(fields, dict):
            fields = {
                key: val for key, val in item.items()
                if key not in {"source_row", "fields_to_fill"}
            }
        result[_row_key(row)] = dict(fields)
    return result


def golden_case(
    name: str,
    source_rows: list[dict[str, Any]],
    target_schema: list[dict[str, Any]],
    expected_mapping: Any,
    expected_fields: Any,
) -> dict[str, Any]:
    """Build one immutable-by-convention golden case.

    ``expected_mapping`` may be ``{source_column: target_field}``, a list of
    ``(source_column, target_field)`` pairs, or plan-style mapping dicts.
    ``expected_fields`` may be ``{source_row: {field: value}}`` or a list of
    record-like dicts with ``source_row`` and ``fields_to_fill``.
    """
    return {
        "name": str(name),
        "source_rows": list(source_rows or []),
        "target_schema": list(target_schema or []),
        "expected_mapping": _normalise_mapping(expected_mapping),
        "expected_fields": _normalise_fields(expected_fields),
    }


def _actual_mapping(plan: dict[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for entry in plan.get("column_mapping") or []:
        if not isinstance(entry, dict):
            continue
        source = str(entry.get("excel_column") or "")
        target = entry.get("target_field")
        action = str(entry.get("action") or "").lower()
        if source and target and action != "skip":
            mapping[source] = str(target)
    return mapping


def _actual_fields(plan: dict[str, Any]) -> dict[Any, dict[str, Any]]:
    rows: dict[Any, dict[str, Any]] = {}
    for record in plan.get("records") or []:
        if not isinstance(record, dict):
            continue
        fields = record.get("fields_to_fill")
        rows[_row_key(record.get("source_row"))] = dict(fields) if isinstance(fields, dict) else {}
    return rows


def _ratio(matched: int, expected: int, *, unexpected: int = 0) -> float:
    if expected:
        return round(matched / expected, 4)
    return 1.0 if not unexpected else 0.0


def _score_case(case: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    expected_fields = case["expected_fields"]
    expected_mapping = case["expected_mapping"]
    actual_fields = _actual_fields(plan)
    actual_mapping = _actual_mapping(plan)

    matched_fields = 0
    expected_field_count = 0
    missing_fields: list[str] = []
    mismatched_fields: list[dict[str, Any]] = []
    extra_fields: list[str] = []
    consumed: set[Any] = set()

    for row, wanted in expected_fields.items():
        got = actual_fields.get(row)
        consumed.add(row)
        for field, value in wanted.items():
            expected_field_count += 1
            label = f"{row}:{field}"
            if got is None:
                missing_fields.append(label)
            elif field in got and _exact(got[field], value):
                matched_fields += 1
            else:
                mismatched_fields.append({
                    "row": row,
                    "field": field,
                    "expected": value,
                    "actual": got.get(field),
                })
        if got is not None:
            extra_fields.extend(f"{row}:{field}" for field in got if field not in wanted)
    for row, got in actual_fields.items():
        if row not in consumed:
            extra_fields.extend(f"{row}:{field}" for field in got)

    matched_mappings = 0
    missing_mappings: list[str] = []
    mismatched_mappings: list[dict[str, Any]] = []
    extra_mappings: list[str] = []
    for source, target in expected_mapping.items():
        if source not in actual_mapping:
            if target is None:
                matched_mappings += 1  # "skip" expectation honoured
            else:
                missing_mappings.append(source)
        elif target is None:
            mismatched_mappings.append({"source": source, "expected": None,
                                        "actual": actual_mapping[source]})
        elif actual_mapping[source] == target:
            matched_mappings += 1
        else:
            mismatched_mappings.append({
                "source": source,
                "expected": target,
                "actual": actual_mapping[source],
            })
    extra_mappings = [source for source in actual_mapping if source not in expected_mapping]

    field_accuracy = _ratio(matched_fields, expected_field_count, unexpected=len(extra_fields))
    mapping_accuracy = _ratio(
        matched_mappings, len(expected_mapping), unexpected=len(extra_mappings)
    )
    parts = [field_accuracy]
    if expected_mapping:
        parts.append(mapping_accuracy)
    score = round(sum(parts) / len(parts), 4)

    return {
        "name": case["name"],
        "score": score,
        "field_accuracy": field_accuracy,
        "mapping_accuracy": mapping_accuracy,
        "expected_fields": expected_field_count,
        "matched_fields": matched_fields,
        "unexpected_fields": len(extra_fields),
        "expected_mappings": len(expected_mapping),
        "matched_mappings": matched_mappings,
        "unexpected_mappings": len(extra_mappings),
        "missing_fields": missing_fields,
        "mismatched_fields": mismatched_fields,
        "extra_fields": extra_fields,
        "missing_mappings": missing_mappings,
        "mismatched_mappings": mismatched_mappings,
        "extra_mappings": extra_mappings,
        "error": "",
    }


def run_eval(cases: Any, mapper_callable: Mapper) -> dict[str, Any]:
    """Score every case with one mapper; a failing mapper scores 0 for that case."""
    results: list[dict[str, Any]] = []
    for case in cases or []:
        try:
            plan = mapper_callable(case["source_rows"], case["target_schema"])
            if not isinstance(plan, dict):
                raise TypeError("mapper must return a plan dict")
            result = _score_case(case, plan)
        except Exception as exc:  # keep evaluating the remaining golden cases
            result = {
                "name": case.get("name", ""),
                "score": 0.0,
                "field_accuracy": 0.0,
                "mapping_accuracy": 0.0,
                "expected_fields": len(case.get("expected_fields") or {}),
                "matched_fields": 0,
                "unexpected_fields": 0,
                "expected_mappings": len(case.get("expected_mapping") or {}),
                "matched_mappings": 0,
                "unexpected_mappings": 0,
                "missing_fields": [],
                "mismatched_fields": [],
                "extra_fields": [],
                "missing_mappings": [],
                "mismatched_mappings": [],
                "extra_mappings": [],
                "error": f"{type(exc).__name__}: {exc}"[:500],
            }
        results.append(result)

    def mean(key: str) -> float:
        return round(sum(float(row[key]) for row in results) / len(results), 4) if results else 0.0

    return {
        "score": mean("score"),
        "field_accuracy": mean("field_accuracy"),
        "mapping_accuracy": mean("mapping_accuracy"),
        "case_count": len(results),
        "cases": results,
    }


def compare_providers(cases: Any, mappers: Any) -> list[dict[str, Any]]:
    """Rank mappers by aggregate score (best first); mappers stay offline."""
    items = mappers.items() if isinstance(mappers, dict) else mappers
    ranked: list[dict[str, Any]] = []
    for provider, mapper in items:
        result = run_eval(cases, mapper)
        ranked.append({
            "provider": str(provider),
            "score": result["score"],
            "field_accuracy": result["field_accuracy"],
            "mapping_accuracy": result["mapping_accuracy"],
            "case_count": result["case_count"],
            "cases": result["cases"],
        })
    ranked.sort(key=lambda row: (-row["score"], row["provider"]))
    for rank, row in enumerate(ranked, start=1):
        row["rank"] = rank
    return ranked
