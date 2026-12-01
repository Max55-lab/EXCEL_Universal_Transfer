"""Dodatci AI servisa: Ollama, health evidencija, popravka JSON-a, chat, auto-approve."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import services.ai_service as ai  # noqa: E402


def _valid_plan() -> dict:
    return {
        "column_mapping": [
            {"excel_column": "Ime", "target_field": "ime", "action": "fill", "reason": "točno ime"}
        ],
        "records": [
            {
                "source_row": 1,
                "confidence": "high",
                "needs_review": False,
                "fields_to_fill": {"ime": "Ana"},
            }
        ],
        "global_notes": ["OK"],
    }


def _args(**overrides) -> dict:
    args = {
        "rules": "",
        "extra_instructions": "",
        "known_aliases": {},
        "target_fields": [],
        "source_rows": [{"source_row": 1, "Ime": "Ana"}],
        "existing_records": [],
        "driver": "demo_form",
        "target_url": "",
    }
    args.update(overrides)
    return args


def _count(provider: str, field: str) -> int:
    return int(ai.get_model_health()["providers"].get(provider, {}).get(field, 0))


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self) -> bytes:
        return self._payload


# ---------------------------------------------------------------------------
# 1) auto_approve
# ---------------------------------------------------------------------------

def test_auto_approve_thresholds():
    plan = {"records": [
        {"source_row": 1, "confidence": "high", "needs_review": False},
        {"source_row": 2, "confidence": "medium", "needs_review": False},
        {"source_row": 3, "confidence": "low", "needs_review": True},
        {"source_row": 4, "confidence": "high", "needs_review": True},
    ]}

    high = ai.auto_approve(copy.deepcopy(plan), "high")
    assert [r["approved_by_ai"] for r in high["records"]] == [True, False, False, False]

    medium = ai.auto_approve(copy.deepcopy(plan), "MEDIUM")
    assert [r["approved_by_ai"] for r in medium["records"]] == [True, True, False, False]

    # needs_review retci ostaju u planu, ali se ne odobravaju.
    assert len(medium["records"]) == len(plan["records"])
    assert all("source_row" in r for r in medium["records"])

    off = ai.auto_approve(copy.deepcopy(plan), "off")
    assert off == plan  # "off" doista ne mijenja ništa
    assert "approved_by_ai" not in off["records"][0]


# ---------------------------------------------------------------------------
# 2) answer_question
# ---------------------------------------------------------------------------

def test_answer_question_map_like_intent():
    context = {
        "column_mapping": [
            {"excel_column": "Jedinicna cijena"},
            {"excel_column": "Naziv"},
        ],
        "rows": [],
        "logs": [],
    }

    result = ai.answer_question("Map all columns containing price to cijena", context)
    assert result["actions"] == [
        {"type": "map_like", "contains": "price", "target": "cijena"}
    ]
    assert isinstance(result["answer"], str) and result["answer"]

    croatian = ai.answer_question(
        "Mapiraj sve stupce koji sadrže 'cijena' u 'price'", context
    )
    assert croatian["actions"] == [
        {"type": "map_like", "contains": "cijena", "target": "price"}
    ]


def test_answer_question_offline_intents():
    context = {
        "job": {"status": "mapped", "ai_source": "DocumentAI"},
        "rows": [
            {
                "source_row": 2,
                "confidence": "low",
                "needs_review": True,
                "reason": "Format nevažeći",
                "anomaly_warning": "Datum izvan opsega",
                "fields_to_fill": {"datum": "2026-13-01"},
                "skipped_fields": ["napomena"],
            },
            {
                "source_row": 1,
                "confidence": "high",
                "needs_review": False,
                "fields_to_fill": {"ime": "Ana"},
            },
        ],
        "column_mapping": [{"excel_column": "Ime"}],
        "logs": [{"event": "row_failed", "detail": "timeout"}],
    }

    why = ai.answer_question("Why row 2?", context)
    assert "2" in why["answer"] and "Format nevažeći" in why["answer"]

    confidence = ai.answer_question("Show confidence", context)
    assert "high: 1" in confidence["answer"] and "low: 1" in confidence["answer"]

    errors = ai.answer_question("Pokaži greške", context)
    assert "Datum izvan opsega" in errors["answer"]

    summary = ai.answer_question("Summary", context)
    assert "Redaka: 2" in summary["answer"]


# ---------------------------------------------------------------------------
# 3) Health evidencija
# ---------------------------------------------------------------------------

def test_health_counters_after_mocked_provider_call(monkeypatch):
    successes = _count("groq", "successes")

    monkeypatch.setattr(ai, "_call_ai", lambda prompt, active: json.dumps(_valid_plan()))
    plan, source = ai.generate_plan(
        **_args(), provider={"provider": "groq", "api_key": "test-key"}
    )

    assert source.startswith("Groq")
    assert plan["records"][0]["source_row"] == 1

    stats = ai.get_model_health()["providers"]["groq"]
    assert stats["successes"] == successes + 1
    assert stats["success"] == stats["successes"]  # kompatibilni alias
    assert stats["avg_latency_ms"] >= 0
    assert stats["last_error"] == ""
    assert stats["last_seen"]

    status = ai.provider_status({"provider": "ollama"})
    assert "health" in status and "providers" in status["health"]
    legacy = ai.provider_status({"provider": "ollama"}, include_health=False)
    assert set(legacy) == {"active", "provider", "model", "label", "detail"}
    assert legacy["active"] is True


def test_health_records_failure_and_fallback(monkeypatch):
    failures = _count("groq", "failures")
    documentai_successes = _count("DocumentAI", "successes")
    calls = []

    def broken(prompt, active):
        calls.append(prompt)
        raise RuntimeError("mreža pala")

    monkeypatch.setattr(ai, "_call_ai", broken)
    plan, source = ai.generate_plan(
        **_args(), provider={"provider": "groq", "api_key": "test-key"}
    )

    assert source == "DocumentAI"
    assert len(calls) == 1  # mrežna greška ne izaziva dodatni repair poziv
    assert any("nije dostupan" in note for note in plan["global_notes"])
    assert _count("groq", "failures") == failures + 1
    assert _count("DocumentAI", "successes") == documentai_successes + 1
    assert ai.get_model_health()["providers"]["groq"]["last_error"] == "mreža pala"


def test_one_repair_attempt_then_valid_json(monkeypatch):
    prompts = []

    def flaky(prompt, active):
        prompts.append(prompt)
        if len(prompts) == 1:
            return '{"column_mapping": [], "records": ['
        return json.dumps(_valid_plan())

    monkeypatch.setattr(ai, "_call_ai", flaky)
    plan, source = ai.generate_plan(
        **_args(), provider={"provider": "groq", "api_key": "test-key"}
    )

    assert len(prompts) == 2
    assert prompts[1].startswith(prompts[0])
    assert ai.REPAIR_INSTRUCTION in prompts[1]
    assert plan["records"][0]["source_row"] == 1
    assert not source == "DocumentAI"


def test_two_invalid_replies_fall_back_to_document_ai(monkeypatch):
    failures = _count("groq", "failures")
    monkeypatch.setattr(ai, "_call_ai", lambda prompt, active: "ovo nije JSON")
    plan, source = ai.generate_plan(
        **_args(), provider={"provider": "groq", "api_key": "test-key"}
    )
    assert source == "DocumentAI"
    assert _count("groq", "failures") == failures + 2
    assert plan["column_mapping"]


# ---------------------------------------------------------------------------
# 4) Ollama
# ---------------------------------------------------------------------------

def test_ollama_request_payload_via_urlopen(monkeypatch):
    preset = ai.FREE_MODELS["ollama"]
    assert preset["label"] == "Ollama (lokalno, bez ključa)"
    assert preset["model"] == "llama3.2"
    assert preset["endpoint"] == "http://127.0.0.1:11434/api/generate"
    assert preset["docs"] == ""

    active = ai._resolve_provider({"provider": "ollama"})  # bez API ključa
    assert active is not None
    assert active["endpoint"] == preset["endpoint"]

    captured = []

    def fake_urlopen(req, timeout=None):
        captured.append(req)
        return _FakeResponse(json.dumps({"response": json.dumps(_valid_plan())}).encode("utf-8"))

    monkeypatch.setattr(ai.urllib.request, "urlopen", fake_urlopen)
    plan, source = ai.generate_plan(**_args(), provider={"provider": "ollama"})

    assert len(captured) == 1
    req = captured[0]
    assert req.full_url == "http://127.0.0.1:11434/api/generate"
    assert req.get_method() == "POST"

    body = json.loads(req.data.decode("utf-8"))
    assert body["model"] == "llama3.2"
    assert body["prompt"]
    assert "column_mapping" in body["prompt"]
    assert body["format"] == "json"
    assert body["stream"] is False

    headers = {key.lower(): value for key, value in req.header_items()}
    assert "content-type" in headers
    assert "authorization" not in headers

    assert source.startswith("Ollama")
    assert plan["records"][0]["source_row"] == 1
