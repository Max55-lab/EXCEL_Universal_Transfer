"""Offline AI质量/成本控制测试：版本化提示词、用量计费、golden-case 评测。

所有数据库操作都指向 ``tmp_path`` 下的 SQLite；mapper 全部是假函数，不发网络请求。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import ai_eval, cost_tracker, prompt_registry  # noqa: E402
from services.db_backend import connect  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / generic golden cases (no students, no inventory)
# ---------------------------------------------------------------------------

@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Point db_backend at a fresh SQLite file for every test."""
    db_path = tmp_path / "ai_quality.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    monkeypatch.delenv("UI_PRICE_TABLE", raising=False)
    return db_path


CUSTOMERS = ai_eval.golden_case(
    name="customer_contacts",
    source_rows=[
        {"source_row": 1, "Full Name": "Ada Lovelace", "E-mail": "ada@example.org", "Phone": "+1 555 0100"},
        {"source_row": 2, "Full Name": "Grace Hopper", "E-mail": "grace@example.org", "Phone": "+1 555 0101"},
    ],
    target_schema=[
        {"name": "contact_name", "type": "string"},
        {"name": "email_address", "type": "string"},
        {"name": "phone_number", "type": "string"},
    ],
    expected_mapping={
        "Full Name": "contact_name",
        "E-mail": "email_address",
        "Phone": "phone_number",
    },
    expected_fields={
        1: {"contact_name": "Ada Lovelace", "email_address": "ada@example.org",
            "phone_number": "+1 555 0100"},
        2: {"contact_name": "Grace Hopper", "email_address": "grace@example.org",
            "phone_number": "+1 555 0101"},
    },
)

INVOICES = ai_eval.golden_case(
    name="invoice_payments",
    source_rows=[
        {"source_row": 1, "Invoice No": "INV-7", "Issue Date": "2026-01-05",
         "Total": "1250.50", "Currency": "EUR"},
    ],
    target_schema=[
        {"name": "invoice_number", "type": "string"},
        {"name": "issue_date", "type": "date"},
        {"name": "total_amount", "type": "number"},
        {"name": "currency", "type": "string"},
    ],
    expected_mapping={
        "Invoice No": "invoice_number",
        "Issue Date": "issue_date",
        "Total": "total_amount",
        "Currency": "currency",
    },
    expected_fields={
        1: {"invoice_number": "INV-7", "issue_date": "2026-01-05",
            "total_amount": 1250.5, "currency": "EUR"},
    },
)

EVENTS = ai_eval.golden_case(
    name="event_registrations",
    source_rows=[
        {"source_row": 1, "Attendee": "Linus Torvalds", "Session": "Open Source",
         "Registered": "2026-03-11", "Opt In": "yes"},
        {"source_row": 2, "Attendee": "Barbara Liskov", "Session": "Design",
         "Registered": "2026-03-12", "Opt In": "no"},
    ],
    target_schema=[
        {"name": "attendee_name", "type": "string"},
        {"name": "session_title", "type": "string"},
        {"name": "registered_on", "type": "date"},
        {"name": "opt_in", "type": "boolean"},
    ],
    expected_mapping=[
        ("Attendee", "attendee_name"),
        ("Session", "session_title"),
        ("Registered", "registered_on"),
        ("Opt In", "opt_in"),
    ],
    expected_fields=[
        {"source_row": 1, "fields_to_fill": {
            "attendee_name": "Linus Torvalds", "session_title": "Open Source",
            "registered_on": "2026-03-11", "opt_in": True}},
        {"source_row": 2, "fields_to_fill": {
            "attendee_name": "Barbara Liskov", "session_title": "Design",
            "registered_on": "2026-03-12", "opt_in": False}},
    ],
)

SAMPLE_CASES = [CUSTOMERS, INVOICES, EVENTS]


def _case_for(rows):
    return next(case for case in SAMPLE_CASES if case["source_rows"] is rows)


def _perfect_mapper(rows, schema):
    case = _case_for(rows)
    return {
        "column_mapping": [
            {"excel_column": source, "target_field": target,
             "action": "fill", "reason": "golden"}
            for source, target in case["expected_mapping"].items()
        ],
        "records": [
            {"source_row": row, "fields_to_fill": dict(fields),
             "confidence": "high", "needs_review": False}
            for row, fields in case["expected_fields"].items()
        ],
        "global_notes": [],
    }


def _partial_mapper(rows, schema):
    plan = _perfect_mapper(rows, schema)
    first_record = plan["records"][0]
    first_field = next(iter(first_record["fields_to_fill"]))
    first_record["fields_to_fill"][first_field] = "WRONG"
    plan["column_mapping"][0]["target_field"] = "wrong_target"
    return plan


def _broken_mapper(rows, schema):
    raise RuntimeError("offline mapper failed")


# ---------------------------------------------------------------------------
# prompt_registry
# ---------------------------------------------------------------------------

def test_prompt_registry_schema_and_deterministic_versions(temp_db):
    with connect() as conn:
        v1 = prompt_registry.register("demo", "Hello {{NAME}}", conn=conn)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(prompt_versions)").fetchall()}
        assert columns == {"name", "version", "body", "created_at", "is_active"}


        assert v1 == prompt_registry.register("demo", "Hello {{NAME}}", conn=conn)
        assert v1.startswith("v1-")
        v2 = prompt_registry.register("demo", "Hello again {{NAME}}", conn=conn)
        assert v2 != v1

        record = prompt_registry.get("demo", conn=conn)
        assert record["body"] == "Hello {{NAME}}"  # first version stays active
        assert record.body == "Hello {{NAME}}"
        assert str(record) == "Hello {{NAME}}"
        assert prompt_registry.get("demo", version=v2, conn=conn)["body"] == "Hello again {{NAME}}"
        assert prompt_registry.get("missing", conn=conn) is None


def test_prompt_registry_activate_and_render_is_safe(temp_db):
    with connect() as conn:
        original = prompt_registry.register("greet", "Hi {{NAME}} / {MISSING}! Data: {\"a\": 1}", conn=conn)
        revised = prompt_registry.register("greet", "Hello {{NAME}}", conn=conn)
        assert prompt_registry.activate("greet", original, conn=conn) is True
        assert prompt_registry.activate("greet", "v1-does-not-exist", conn=conn) is False
        assert prompt_registry.get("greet", conn=conn)["version"] == original

        rendered = prompt_registry.render("greet", NAME="Ada", conn=conn)
        assert rendered == 'Hi Ada / ! Data: {"a": 1}'
        # No variable supplied at all: still no KeyError.
        assert prompt_registry.render("greet", conn=conn) == 'Hi  / ! Data: {"a": 1}'
        with pytest.raises(KeyError):
            prompt_registry.render("unknown", conn=conn)


def test_prompt_registry_seed_from_file_and_alias(temp_db, tmp_path):
    prompt_file = tmp_path / "universal_mapper_prompt.txt"
    prompt_file.write_text(
        "Contract: {{TARGET_FIELDS_JSON}}\n{\"column_mapping\": [], \"records\": []}\n",
        encoding="utf-8",
    )
    with connect() as conn:
        first = prompt_registry.seed_from_file(prompt_file, conn=conn)
        assert prompt_registry.seed_from_file(prompt_file, conn=conn) == first
        assert prompt_registry.get("universal_mapper", conn=conn)["version"] == first
        assert prompt_registry.get("universal_mapper_prompt", conn=conn)["version"] == first
        rendered = prompt_registry.render(
            "universal_mapper", TARGET_FIELDS_JSON="[{\"name\": \"email\"}]", conn=conn
        )
        assert 'Contract: [{"name": "email"}]' in rendered
        assert '"column_mapping": []' in rendered


def test_prompt_registry_render_real_prompt_preserves_json_example(temp_db):
    with connect() as conn:
        prompt_registry.seed_from_file(conn=conn)
        rendered = prompt_registry.render(
            "universal_mapper",
            PRAVILA_TRANSFORMACIJE="keep original values",
            DODATNE_UPUTE="",
            KNOWN_ALIASES_JSON="{}",
            TARGET_FIELDS_JSON="[]",
            EXCEL_ROWS_JSON="[]",
            EXISTING_RECORDS_JSON="[]",
            DRIVER="api",
            TARGET_URL="",
            conn=conn,
        )
    assert "{{" not in rendered
    assert "keep original values" in rendered
    assert '"column_mapping"' in rendered
    assert '"fields_to_fill": {' in rendered  # literal JSON braces survived


# ---------------------------------------------------------------------------
# cost_tracker
# ---------------------------------------------------------------------------

def test_cost_tracker_records_free_usage_and_no_secrets(temp_db):
    with connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(ai_usage)").fetchall()}
        assert not any("key" in column or "secret" in column for column in columns)

        row = cost_tracker.record_usage(
            job_id=7, provider="gemini", model="gemini-2.0-flash",
            prompt_tokens=100, completion_tokens=50, conn=conn,
        )
    assert row["job_id"] == 7
    assert row["estimated_cost_usd"] == 0.0
    assert row["created_at"]

    rows = cost_tracker.usage_for_job(7)
    assert len(rows) == 1
    assert rows[0]["provider"] == "gemini"
    assert rows[0]["prompt_tokens"] == 100
    assert cost_tracker.usage_for_job(999) == []


def test_cost_tracker_price_table_env_and_unknown_model(temp_db, monkeypatch):
    assert cost_tracker.PRICE_TABLE["llama3.2"] == 0.0
    assert cost_tracker.estimate_cost("ollama", "llama3.2", 1000, 1000) == 0.0
    assert cost_tracker.estimate_cost("other", "unpriced-model", 100, 10) is None

    monkeypatch.setenv("UI_PRICE_TABLE", json.dumps({
        "paid-model": {"prompt": 1.0, "completion": 2.0},
        "flat-model": 0.5,
    }))
    assert cost_tracker.estimate_cost("custom", "paid-model", 1_000_000, 500_000) == 2.0
    row = cost_tracker.record_usage(
        job_id=1, provider="custom", model="flat-model",
        prompt_tokens=1_000_000, completion_tokens=0,
    )
    assert row["estimated_cost_usd"] == 0.5

    explicit = cost_tracker.record_usage(
        job_id=1, provider="custom", model="flat-model",
        prompt_tokens=10, completion_tokens=10, estimated_cost_usd=0.123456,
    )
    assert explicit["estimated_cost_usd"] == 0.123456

    monkeypatch.setenv("UI_PRICE_TABLE", "{not json}")
    assert cost_tracker.estimate_cost("ollama", "llama3.2", 1, 1) == 0.0


def test_cost_tracker_summary_groups_and_filters(temp_db):
    with connect() as conn:
        cost_tracker.record_usage(1, "gemini", "gemini-2.0-flash", 100, 20, conn=conn)
        cost_tracker.record_usage(1, "gemini", "gemini-2.0-flash", 50, 10, conn=conn)
        cost_tracker.record_usage(1, "groq", "llama-3.3-70b-versatile", 30, 5, conn=conn)
        old = cost_tracker.record_usage(1, "ollama", "llama3.2", 999, 999, conn=conn)
        old_date = (datetime.now(timezone.utc).date() - timedelta(days=40)).isoformat()
        conn.execute("UPDATE ai_usage SET created_at = ? WHERE id = ?",
                     (old_date + "T00:00:00+00:00", old["id"]))

    today = datetime.now(timezone.utc).date().isoformat()
    summary = cost_tracker.usage_summary(start=today)
    assert summary["calls"] == 3
    assert summary["prompt_tokens"] == 180
    assert summary["completion_tokens"] == 35
    assert summary["total_tokens"] == 215
    assert summary["estimated_cost_usd"] == 0.0
    assert summary["providers"]["gemini"]["calls"] == 2
    assert summary["models"]["gemini-2.0-flash"]["prompt_tokens"] == 150
    assert len(summary["by_provider_model"]) == 2
    assert "UI_PRICE_TABLE" in summary["price_note"]

    all_time = cost_tracker.usage_summary()
    assert all_time["calls"] == 4
    assert all_time["prompt_tokens"] == 1179
    assert "precision" not in all_time and "recall" not in all_time


def test_cost_tracker_estimate_tokens_helper():
    assert cost_tracker.estimate_tokens("abcd") == 1
    assert cost_tracker.estimate_tokens("abcde") == 2
    assert cost_tracker.estimate_tokens(17) == 17
    assert cost_tracker.estimate_tokens(None) == 0


# ---------------------------------------------------------------------------
# ai_eval
# ---------------------------------------------------------------------------

def test_ai_eval_golden_case_normalises_both_shapes():
    assert CUSTOMERS["expected_mapping"] == {
        "Full Name": "contact_name", "E-mail": "email_address", "Phone": "phone_number"
    }
    assert EVENTS["expected_mapping"]["Opt In"] == "opt_in"
    assert EVENTS["expected_fields"][1]["opt_in"] is True
    assert CUSTOMERS["source_rows"][0]["source_row"] == 1


def test_ai_eval_perfect_mapper_scores_one():
    result = ai_eval.run_eval(SAMPLE_CASES, _perfect_mapper)
    assert result["score"] == 1.0
    assert result["field_accuracy"] == 1.0
    assert result["mapping_accuracy"] == 1.0
    assert result["case_count"] == 3
    assert [case["name"] for case in result["cases"]] == [
        "customer_contacts", "invoice_payments", "event_registrations"
    ]
    for case in result["cases"]:
        assert case["score"] == 1.0
        assert case["mismatched_fields"] == []
        assert case["missing_fields"] == []
        assert "precision" not in case and "recall" not in case


def test_ai_eval_partial_and_broken_mappers():
    result = ai_eval.run_eval([CUSTOMERS], _partial_mapper)
    case = result["cases"][0]
    assert case["matched_fields"] == 5  # one of six golden fields changed
    assert case["field_accuracy"] == round(5 / 6, 4)
    assert case["matched_mappings"] == 2  # one of three mappings changed
    assert case["mapping_accuracy"] == round(2 / 3, 4)
    assert case["score"] == round((5 / 6 + 2 / 3) / 2, 4)
    assert case["mismatched_fields"][0]["field"] == "contact_name"
    assert case["mismatched_fields"][0]["actual"] == "WRONG"
    assert case["mismatched_mappings"][0]["source"] == "Full Name"

    broken = ai_eval.run_eval([CUSTOMERS, INVOICES], _broken_mapper)
    assert broken["score"] == 0.0
    assert broken["case_count"] == 2
    assert all(case["error"].startswith("RuntimeError:") for case in broken["cases"])


def test_ai_eval_compare_providers_ranking():
    ranked = ai_eval.compare_providers(
        SAMPLE_CASES,
        {"broken": _broken_mapper, "perfect": _perfect_mapper, "partial": _partial_mapper},
    )
    assert [row["provider"] for row in ranked] == ["perfect", "partial", "broken"]
    assert [row["rank"] for row in ranked] == [1, 2, 3]
    assert ranked[0]["score"] > ranked[1]["score"] > ranked[2]["score"]
    assert len(ranked[0]["cases"]) == 3
    assert "precision" not in ranked[0] and "recall" not in ranked[0]


def test_ai_eval_does_not_call_real_ai(monkeypatch):
    """A mapper raising immediately is contained; evaluation stays offline."""
    calls: list[tuple[list[dict], list[dict]]] = []

    def counting_mapper(rows, schema):
        calls.append((rows, schema))
        return {"column_mapping": [], "records": [], "global_notes": []}

    result = ai_eval.run_eval([INVOICES], counting_mapper)
    assert len(calls) == 1
    assert result["score"] == 0.0  # no fields produced, no precision/recall maths
    assert result["cases"][0]["missing_fields"]
