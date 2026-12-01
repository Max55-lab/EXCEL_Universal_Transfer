"""Testovi za domenski neovisnu validaciju i normalizaciju (services.validation)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.validation import (  # noqa: E402
    normalize_payload,
    validate_payload,
    validate_rows,
)


def _rules(result: dict) -> set[str]:
    return {item["rule"] for item in result["errors"]}


def _warning_rules(result: dict) -> set[str]:
    return {item["rule"] for item in result["warnings"]}


def test_required_missing_or_blank():
    rules = {"naziv": {"type": "text", "required": True}}

    result = validate_payload({}, rules)
    assert set(result) == {"errors", "warnings", "normalized"}
    assert result["errors"][0]["field"] == "naziv"
    assert result["errors"][0]["rule"] == "required"
    assert isinstance(result["errors"][0]["message"], str)
    assert result["normalized"] == {}

    blank = validate_payload({"naziv": "   "}, rules)
    assert "required" in _rules(blank)

    with_default = validate_payload({"naziv": ""}, {"naziv": {"type": "text", "required": True, "default": "n/a"}})
    assert with_default["errors"] == []
    assert with_default["normalized"]["naziv"] == "n/a"


def test_number_with_comma_decimal_separator():
    normalized, warnings = normalize_payload(
        {"cijena": " 12,5 "}, {"cijena": {"type": "number"}}
    )
    assert normalized["cijena"] == 12.5
    assert warnings == []

    result = validate_payload(
        {"cijena": "1.234,56", "kolicina": "24,0"},
        {"cijena": {"type": "number"}, "kolicina": {"type": "integer"}},
    )
    assert result["errors"] == []
    assert result["normalized"]["cijena"] == 1234.56
    assert result["normalized"]["kolicina"] == 24

    broken = validate_payload({"cijena": "abc"}, {"cijena": {"type": "number"}})
    assert "type" in _rules(broken)
    assert broken["normalized"]["cijena"] == "abc"
    assert "normalization" in _warning_rules(broken)


def test_enum_and_regex():
    rules = {
        "status": {"type": "enum", "enum": ["aktivan", "neaktivan"]},
        "sifra": {"type": "text", "regex": r"^[A-Z]{2}-\d+$"},
    }

    valid = validate_payload({"status": " AKTIVAN ", "sifra": "AB-12"}, rules)
    assert valid["errors"] == []
    assert valid["normalized"]["status"] == "aktivan"
    assert valid["normalized"]["sifra"] == "AB-12"

    invalid = validate_payload({"status": "nepoznat", "sifra": "ab-12"}, rules)
    assert _rules(invalid) == {"enum", "regex"}
    assert {e["field"] for e in invalid["errors"]} == {"status", "sifra"}


def test_date_normalization():
    rules = {"datum": {"type": "date"}}
    for raw in ("2026-11-24", "24.11.2026", "24/11/2026", "2026/11/24"):
        result = validate_payload({"datum": raw}, rules)
        assert result["errors"] == [], raw
        assert result["normalized"]["datum"] == "2026-11-24", raw

    custom = validate_payload(
        {"datum": "11/24/2026"}, {"datum": {"type": "date", "date_format": "%m/%d/%Y"}}
    )
    assert custom["normalized"]["datum"] == "2026-11-24"

    broken = validate_payload({"datum": "nije datum"}, rules)
    assert "type" in _rules(broken)
    assert "normalization" in _warning_rules(broken)


def test_bool_parsing():
    rules = {"aktivno": {"type": "bool"}}
    payload = {
        "aktivno": "da",
        "drugo": "ne",
        "trece": "TRUE",
        "cetvrto": "1",
        "peto": 0,
    }
    result = validate_payload(
        payload,
        {**rules, **{k: {"type": "bool"} for k in ("drugo", "trece", "cetvrto", "peto")}},
    )
    assert result["errors"] == []
    assert [result["normalized"][k] for k in payload] == [True, False, True, True, False]

    broken = validate_payload({"aktivno": "mozda"}, rules)
    assert "type" in _rules(broken)
    assert "normalization" in _warning_rules(broken)


def test_cross_rule_error_and_warning():
    fields = {
        "status": {"type": "text"},
        "kolicina": {"type": "integer"},
        "napomena": {"type": "text"},
    }
    cross = [
        {
            "if": {"field": "status", "op": "==", "value": "aktivan"},
            "then": {"field": "kolicina", "op": ">", "value": 0},
            "severity": "error",
            "message": "Aktivni artikl mora imati kolicinu vecu od nule.",
        },
        {
            "if": {"field": "status", "op": "==", "value": "aktivan"},
            "then": {"field": "napomena", "op": "exists"},
            "severity": "warning",
            "message": "Dodajte napomenu za aktivni artikl.",
        },
    ]

    result = validate_payload(
        {"status": "aktivan", "kolicina": 0, "napomena": ""}, fields, cross
    )
    assert result["errors"] == [
        {
            "field": "kolicina",
            "rule": "cross_rule",
            "message": "Aktivni artikl mora imati kolicinu vecu od nule.",
        }
    ]
    assert any(w["field"] == "napomena" and w["rule"] == "cross_rule" for w in result["warnings"])

    ok = validate_payload(
        {"status": "aktivan", "kolicina": 2, "napomena": "na zalihi"}, fields, cross
    )
    assert ok["errors"] == []
    assert [w for w in ok["warnings"] if w["rule"] == "cross_rule"] == []

    neaktivan = validate_payload({"status": "neaktivan", "kolicina": 0}, fields, cross)
    assert neaktivan["errors"] == []
    assert [w for w in neaktivan["warnings"] if w["rule"] == "cross_rule"] == []


def test_cross_rule_field_to_field_comparison():
    rules = {"status": {"type": "text"}, "kolicina": {"type": "number"}}
    cross = [
        {
            "if": {"field": "status", "op": "==", "value": "aktivan"},
            "then": {"field": "kolicina", "op": ">=", "other_field": "min_kolicina"},
            "message": "Kolicina manja od minimalne.",
        }
    ]

    bad = validate_payload(
        {"status": "aktivan", "kolicina": 2, "min_kolicina": 5}, rules, cross
    )
    assert bad["errors"][0]["field"] == "kolicina"
    assert bad["errors"][0]["message"] == "Kolicina manja od minimalne."

    good = validate_payload(
        {"status": "aktivan", "kolicina": 5, "min_kolicina": 5}, rules, cross
    )
    assert good["errors"] == []

    generated = validate_payload(
        {"status": "aktivan", "kolicina": 1, "min_kolicina": 3},
        rules,
        [{**cross[0], "message": None}],
    )
    assert generated["errors"][0]["message"]
    assert "min_kolicina" in generated["errors"][0]["message"]


def test_malformed_rules_never_crash():
    fields = {
        "status": {"type": "text"},
        "cijena": {"type": "number"},
        "slomljeno": "nije objekt",
        "nepoznat_tip": {"type": "nepostojeci_tip"},
        "los_regex": {"type": "text", "regex": "["},
    }
    cross = [
        {"if": {"field": "status", "op": "???", "value": "x"}, "then": {"field": "cijena", "op": ">", "value": 0}},
        {"if": "nije objekt", "then": {}},
        {"if": {"field": "status", "op": "==", "value": "aktivan"}, "then": "nije objekt"},
        {"if": {"field": "status", "op": "==", "value": "aktivan"}, "then": {"field": "cijena", "op": ">", "value": "abc"}},
        "nije objekt",
        {
            "if": {"field": "status", "op": "==", "value": "aktivan"},
            "then": {"field": "cijena", "op": ">", "value": 10},
            "severity": "banana",
        },
    ]

    result = validate_payload({"status": "aktivan", "cijena": 1}, fields, cross)
    assert isinstance(result, dict)
    assert set(result) == {"errors", "warnings", "normalized"}
    assert any(e["rule"] == "cross_rule" for e in result["errors"])
    assert "cross_rule" in _warning_rules(result)
    assert "rule" in _warning_rules(result)
    assert "regex" in _warning_rules(result)

    broken_input = validate_payload(None, None, "nije lista")  # type: ignore[arg-type]
    assert isinstance(broken_input, dict)
    assert broken_input["normalized"] == {}


def test_validate_rows():
    rows = [
        {"row_id": 1, "values": {"naziv": " Kava ", "kolicina": "3,5"}},
        {"row_id": 2, "values": {"naziv": " ", "kolicina": "abc"}},
    ]
    rules = {
        "fields": {
            "naziv": {"type": "text", "required": True},
            "kolicina": {"type": "number"},
        },
        "cross_rules": [],
    }

    results = validate_rows(rows, rules)
    assert len(results) == 2
    assert [r["row_id"] for r in results] == [1, 2]
    assert [r["valid"] for r in results] == [True, False]
    assert set(results[0]) == {"row_id", "valid", "errors", "warnings", "normalized"}
    assert results[0]["normalized"] == {"naziv": "Kava", "kolicina": 3.5}
    assert {e["rule"] for e in results[1]["errors"]} == {"required", "type"}

    assert validate_rows([{"row_id": 3}], {"fields": "krivo"})[0]["valid"] is False
