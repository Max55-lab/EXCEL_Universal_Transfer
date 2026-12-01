"""
Univerzalni AI servis — pravi model + besplatni lokalni AI.

Redoslijed odlučivanja:
1. Provider iz postavki u aplikaciji (Gemini / OpenRouter / Groq / OpenAI-compatible).
2. Env varijable AI_API_KEY / AI_MODEL / AI_API_ENDPOINT.
3. Ugrađeni besplatni DocumentAI koji razumije dokument bez ključa i interneta.

Svi putovi vraćaju ISTI validirani JSON ugovor, pa je zamjena modela
potpuno nevidljiva ostatku aplikacije.
"""

from __future__ import annotations

import json
import os
import re
import difflib
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
PROMPT_PATH = BASE_DIR / "prompts" / "universal_mapper_prompt.txt"


# Besplatni modeli koji rade na besplatnim tierovima (ključ se dobiva besplatno).
FREE_MODELS: dict[str, dict[str, str]] = {
    "gemini": {
        "label": "Google Gemini 2.0 Flash (free)",
        "model": "gemini-2.0-flash",
        "endpoint": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent",
        "docs": "https://aistudio.google.com/apikey",
    },
    "openrouter": {
        "label": "OpenRouter — Llama 3.3 70B (free)",
        "model": "meta-llama/llama-3.3-70b-instruct:free",
        "endpoint": "https://openrouter.ai/api/v1/chat/completions",
        "docs": "https://openrouter.ai/keys",
    },
    "groq": {
        "label": "Groq — Llama 3.3 70B (free)",
        "model": "llama-3.3-70b-versatile",
        "endpoint": "https://api.groq.com/openai/v1/chat/completions",
        "docs": "https://console.groq.com/keys",
    },
    "openai": {
        "label": "OpenAI-compatible (prilagođeni endpoint)",
        "model": "gpt-4o-mini",
        "endpoint": "https://api.openai.com/v1/chat/completions",
        "docs": "",
    },
    "ollama": {
        "label": "Ollama (lokalno, bez ključa)",
        "model": "llama3.2",
        "endpoint": "http://127.0.0.1:11434/api/generate",
        "docs": "",
    },
}


BUILTIN_ALIASES: dict[str, list[str]] = {
    "ime": ["ime", "name", "first name", "firstname", "full name"],
    "prezime": ["prezime", "surname", "last name", "lastname"],
    "ime_prezime": ["ime i prezime", "ime prezime", "full name", "naziv", "name"],
    "naziv": ["naziv", "name", "title", "artikl", "naziv artikla", "proizvod", "product", "item", "opis", "description"],
    "vrsta": ["vrsta", "type", "category", "kategorija", "tip"],
    "ocjena": ["ocjena", "grade", "mark", "final grade", "result", "razred", "rating"],
    "bodovi": ["bodovi", "bodova", "points", "score", "postotak", "percent", "rezultat"],
    "email": ["email", "e-mail", "mail", "kontakt", "contact", "e mail"],
    "status": ["status", "stanje", "state", "active", "aktivno"],
    "id": ["id", "sifra", "šifra", "kod", "code", "broj", "number", "index"],
    "napomena": ["napomena", "note", "comment", "komentar", "opis", "description"],
    "datum": ["datum", "date", "vrijeme", "time"],
    "kolicina": ["količina", "kolicina", "kol.", "qty", "quantity", "komada", "kom", "pcs", "broj komada", "count"],
    "cijena": ["cijena", "price", "cost", "iznos", "amount", "total"],
}

REQUIRED_KEYS = {"column_mapping", "records", "global_notes"}
CONFIDENCES = {"high", "medium", "low"}

REPAIR_INSTRUCTION = "Return ONLY valid JSON matching the contract; fix the previous output."
MAX_HEALTH_EVENTS = 200

# Zdravlje modela: bounded, thread-safe evidencija pokušaja (ne pohranjuje tajne).
_health_lock = Lock()
_health_events: deque[dict[str, Any]] = deque(maxlen=MAX_HEALTH_EVENTS)
_health_stats: dict[str, dict[str, Any]] = {}


def record_model_event(
    provider: str, label: str, ok: bool, latency_ms: float, error: str = ""
) -> None:
    """Bilježi jedan pokušaj modela (uspješan ili ne) u ograničenu evidenciju."""
    key = str(provider or "unknown").strip() or "unknown"
    seen = datetime.now().isoformat(timespec="seconds")
    event = {
        "provider": key,
        "label": str(label or key),
        "ok": bool(ok),
        "latency_ms": round(float(latency_ms or 0.0), 3),
        "error": str(error or "")[:500],
        "last_seen": seen,
    }
    with _health_lock:
        _health_events.append(event)
        stats = _health_stats.setdefault(key, {
            "provider": key,
            "label": event["label"],
            "successes": 0,
            "failures": 0,
            "attempts": 0,
            "total_latency_ms": 0.0,
            "last_error": "",
            "last_seen": seen,
            "last_ok": bool(ok),
        })
        stats["label"] = event["label"]
        stats["attempts"] += 1
        if ok:
            stats["successes"] += 1
        else:
            stats["failures"] += 1
            stats["last_error"] = event["error"]
        stats["total_latency_ms"] += event["latency_ms"]
        stats["last_seen"] = seen
        stats["last_ok"] = bool(ok)


def get_model_health() -> dict[str, Any]:
    """Vraća brojače, prosječno kašnjenje i zadnju grešku po provideru."""
    with _health_lock:
        providers: dict[str, Any] = {}
        for key, stats in _health_stats.items():
            attempts = int(stats["attempts"])
            avg = round(stats["total_latency_ms"] / attempts, 3) if attempts else 0.0
            providers[key] = {
                "provider": key,
                "label": stats["label"],
                "successes": stats["successes"],
                "failures": stats["failures"],
                # Kraća imena su kompatibilna s jednostavnim health checkovima.
                "success": stats["successes"],
                "failure": stats["failures"],
                "attempts": attempts,
                "total": attempts,
                "avg_latency_ms": avg,
                "avg_latency": avg,
                "last_error": stats["last_error"],
                "last_seen": stats["last_seen"],
                "last_ok": stats["last_ok"],
            }
        events = [dict(event) for event in _health_events]

    total_successes = sum(row["successes"] for row in providers.values())
    total_failures = sum(row["failures"] for row in providers.values())
    result: dict[str, Any] = {
        "providers": providers,
        "recent_events": events,
        "events": events,
        "total_successes": total_successes,
        "total_failures": total_failures,
        "successes": total_successes,
        "failures": total_failures,
    }
    for key, row in providers.items():  # izravan pristup: health["gemini"]
        result.setdefault(key, row)
    return result


def _health_summary() -> dict[str, Any]:
    health = get_model_health()
    return {
        "providers": health["providers"],
        "total_successes": health["total_successes"],
        "total_failures": health["total_failures"],
    }


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def build_prompt(
    *,
    rules: str,
    extra_instructions: str,
    known_aliases: dict[str, Any],
    target_fields: list[dict[str, Any]],
    source_rows: list[dict[str, Any]],
    existing_records: list[dict[str, Any]],
    driver: str,
    target_url: str,
) -> str:
    prompt = load_prompt()
    return (
        prompt.replace("{{PRAVILA_TRANSFORMACIJE}}", rules or "Nema posebnih pravila.")
        .replace("{{DODATNE_UPUTE}}", extra_instructions or "Nema dodatnih uputa.")
        .replace("{{KNOWN_ALIASES_JSON}}", _j(known_aliases))
        .replace("{{TARGET_FIELDS_JSON}}", _j(target_fields))
        .replace("{{EXCEL_ROWS_JSON}}", _j(source_rows[:200]))
        .replace("{{EXISTING_RECORDS_JSON}}", _j(existing_records[:100]))
        .replace("{{DRIVER}}", driver)
        .replace("{{TARGET_URL}}", target_url or "nema")
    )


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def generate_plan(
    *,
    rules: str,
    extra_instructions: str,
    known_aliases: dict[str, Any],
    target_fields: list[dict[str, Any]],
    source_rows: list[dict[str, Any]],
    existing_records: list[dict[str, Any]],
    driver: str,
    target_url: str,
    provider: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Vraća (validirani plan, oznaka izvora: model ili 'DocumentAI')."""
    prompt = build_prompt(
        rules=rules,
        extra_instructions=extra_instructions,
        known_aliases=known_aliases,
        target_fields=target_fields,
        source_rows=source_rows,
        existing_records=existing_records,
        driver=driver,
        target_url=target_url,
    )

    active = _resolve_provider(provider)
    if active:
        try:
            plan = _generate_with_repair(
                prompt, active, expected_rows=len(source_rows)
            )
            return plan, active["label"]
        except Exception as exc:  # svaki model može pasti — lokalni AI preuzima
            note = (
                f"{active['label']} nije dostupan ({type(exc).__name__}); "
                "odluke je donio ugrađeni DocumentAI."
            )
            return _fallback_plan(
                rules=rules,
                extra_instructions=extra_instructions,
                known_aliases=known_aliases,
                target_fields=target_fields,
                source_rows=source_rows,
                existing_records=existing_records,
                note=note,
            ), "DocumentAI"

    return _fallback_plan(
        rules=rules,
        extra_instructions=extra_instructions,
        known_aliases=known_aliases,
        target_fields=target_fields,
        source_rows=source_rows,
        existing_records=existing_records,
        note="Besplatni DocumentAI je sam pročitao dokument, zaključio pravila i formatirao retke.",
    ), "DocumentAI"


def _resolve_provider(config: dict[str, Any] | None) -> dict[str, str] | None:
    """Spaja postavke iz UI-ja i env varijable u jedan opis aktivnog modela."""
    cfg = dict(config or {})
    name = str(cfg.get("provider") or "").strip().lower()
    key = str(cfg.get("api_key") or os.environ.get("AI_API_KEY") or "").strip()
    if not name:
        name = "openai" if os.environ.get("AI_API_KEY") else ""
    if not name:
        return None
    # Ollama je lokalni model — radi bez ikakvog API ključa.
    if name != "ollama" and not key:
        return None

    preset = FREE_MODELS.get(name, FREE_MODELS["openai"])
    model = str(cfg.get("model") or os.environ.get("AI_MODEL") or preset["model"]).strip()
    endpoint = str(cfg.get("endpoint") or os.environ.get("AI_API_ENDPOINT") or preset["endpoint"]).strip()
    if name == "gemini" and "{model}" not in endpoint and "/models/" not in endpoint:
        endpoint = preset["endpoint"]
    if name != "gemini" and (not endpoint.startswith("http") or "{model}" in endpoint):
        endpoint = preset["endpoint"]
    if name == "ollama" and "/api/generate" not in endpoint:
        endpoint = preset["endpoint"]
    if name == "gemini" and "/models/gemini-" in endpoint:
        endpoint = re.sub(r"/models/[^/:]+:", f"/models/{model}:", endpoint)

    return {
        "provider": name,
        "key": key,
        "model": model,
        "endpoint": endpoint,
        "label": f"{preset['label'].split(' (')[0]} · {model}",
    }


def provider_status(
    config: dict[str, Any] | None = None, include_health: bool = True
) -> dict[str, Any]:
    """Stanje AI modela za health check i gornju traku.

    Stari ključevi ostaju netaknuti; 'health' je dodan samo kad je zatražen.
    """
    active = _resolve_provider(config)
    if active:
        status: dict[str, Any] = {
            "active": True,
            "provider": active["provider"],
            "model": active["model"],
            "label": active["label"],
            "detail": f"{active['label']} (besplatni model)",
        }
    else:
        status = {
            "active": False,
            "provider": "documentai",
            "model": "DocumentAI 1.0",
            "label": "DocumentAI 1.0 — besplatni lokalni AI",
            "detail": "DocumentAI 1.0 — čita dokument bez ključa i interneta",
        }
    if include_health:
        status["health"] = _health_summary()
    return status


def _as_text(value: Any) -> str:
    """Sigurno pretvara odgovor modela u tekst — bez base64/eval nagađanja."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _call_ai(prompt: str, active: dict[str, str]) -> str:
    """Poziva Gemini, Ollama ili bilo koji OpenAI-compatible endpoint."""
    if active["provider"] == "gemini":
        endpoint = active["endpoint"]
        if "key=" not in endpoint:
            endpoint += ("&" if "?" in endpoint else "?") + "key=" + active["key"]
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        headers = {"Content-Type": "application/json"}
    elif active["provider"] == "ollama":
        endpoint = active["endpoint"]
        body = {
            "model": active["model"],
            "prompt": prompt,
            "format": "json",
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
    else:
        endpoint = active["endpoint"]
        body = {
            "model": active["model"],
            "temperature": 0.1,
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = {
            "Authorization": f"Bearer {active['key']}",
            "Content-Type": "application/json",
        }

    req = urllib.request.Request(
        endpoint, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    if active["provider"] == "gemini":
        candidates = data.get("candidates") or []
        if not candidates:
            raise ValueError(data.get("error") or "Gemini nije vratio odgovor.")
        parts = candidates[0].get("content", {}).get("parts") or []
        return _as_text(parts[0].get("text") or "")

    if active["provider"] == "ollama":
        # Ollama vraća gotov JSON tekst u polju "response" — nema ključa ni dekodiranja.
        if not isinstance(data, dict):
            raise ValueError("Ollama nije vratio validan odgovor.")
        if data.get("error"):
            raise ValueError(str(data["error"]))
        return _as_text(data.get("response") or "")

    choices = data.get("choices") or []
    if not choices:
        raise ValueError(data.get("error") or "Model nije vratio odgovor.")
    return _as_text(choices[0].get("message", {}).get("content") or "")


def _generate_with_repair(
    prompt: str, active: dict[str, str], *, expected_rows: int
) -> dict[str, Any]:
    """Jedan pokušaj + najviše jedna stroga popravka nevažećeg JSON-a."""
    last_error: Exception | None = None
    previous = ""
    for attempt in range(2):
        attempt_prompt = prompt
        if attempt:
            attempt_prompt = (
                f"{prompt}\n\n{REPAIR_INSTRUCTION}\n"
                f"Previous invalid output: {previous[:2000]}"
            )
        started = time.perf_counter()
        try:
            raw = _call_ai(attempt_prompt, active)
        except Exception as exc:
            # Mrežna greška nije nevažeći JSON — popravka ovdje nema smisla.
            record_model_event(
                active["provider"], active["label"], False,
                (time.perf_counter() - started) * 1000, str(exc)[:500],
            )
            raise
        try:
            plan = _parse_and_validate(raw, expected_rows=expected_rows)
        except Exception as exc:
            last_error = exc
            previous = _as_text(raw)
            record_model_event(
                active["provider"], active["label"], False,
                (time.perf_counter() - started) * 1000, str(exc)[:500],
            )
            continue
        record_model_event(
            active["provider"], active["label"], True,
            (time.perf_counter() - started) * 1000,
        )
        return plan
    raise last_error or ValueError("Model nije vratio validan JSON.")


def _parse_and_validate(raw: str, *, expected_rows: int) -> dict[str, Any]:
    content = raw.strip()
    content = re.sub(r"^```(?:json)?\s*", "", content, flags=re.I)
    content = re.sub(r"\s*```$", "", content)
    decoded = json.loads(content)
    if not isinstance(decoded, dict) or not REQUIRED_KEYS.issubset(decoded):
        raise ValueError("AI odgovor nema očekivana ključeva (column_mapping, records, global_notes).")

    records = decoded.get("records")
    if not isinstance(records, list):
        raise ValueError("AI odgovor: 'records' mora biti lista.")

    seen: set[int] = set()
    for rec in records:
        if not isinstance(rec, dict) or "source_row" not in rec:
            raise ValueError("Svaki zapis mora imati 'source_row'.")
        rec["source_row"] = int(rec["source_row"])
        if rec["source_row"] in seen:
            raise ValueError(f"Duplicirani source_row: {rec['source_row']}")
        seen.add(rec["source_row"])
        rec.setdefault("matched_target_id", None)
        rec.setdefault("skip_row", False)
        rec.setdefault("already_exists", False)
        rec["skip_row"] = bool(rec["skip_row"])
        rec["already_exists"] = bool(rec["already_exists"])
        rec.setdefault("fields_to_fill", {})
        if not isinstance(rec["fields_to_fill"], dict):
            rec["fields_to_fill"] = {}
        rec.setdefault("skipped_fields", [])
        if not isinstance(rec["skipped_fields"], list):
            rec["skipped_fields"] = []
        conf = str(rec.get("confidence", "high")).lower()
        rec["confidence"] = conf if conf in CONFIDENCES else "low"
        rec["needs_review"] = bool(rec.get("needs_review", False)) or rec["confidence"] == "low"
        rec.setdefault("anomaly_warning", None)
        rec.setdefault("reason", "")

    if expected_rows and not seen.issubset(set(range(1, expected_rows + 2))):
        # ne odbacujemo odgovor, ali bilježimo anomaliju
        decoded.setdefault("global_notes", []).append(
            "Upozorenje: neki source_row ne odgovara poslanim redcima."
        )
    return decoded


def _fallback_plan(
    *,
    rules: str,
    extra_instructions: str,
    known_aliases: dict[str, Any],
    target_fields: list[dict[str, Any]],
    source_rows: list[dict[str, Any]],
    existing_records: list[dict[str, Any]],
    note: str,
) -> dict[str, Any]:
    """Lokalni DocumentAI — uvijek bilježi pad/uspjeh u health evidenciju."""
    started = time.perf_counter()
    try:
        plan = _local_plan(
            rules=rules,
            extra_instructions=extra_instructions,
            known_aliases=known_aliases,
            target_fields=target_fields,
            source_rows=source_rows,
            existing_records=existing_records,
        )
        plan.setdefault("global_notes", []).append(note)
        validated = _parse_and_validate(_j(plan), expected_rows=len(source_rows))
    except Exception as exc:
        record_model_event(
            "DocumentAI", "DocumentAI 1.0", False,
            (time.perf_counter() - started) * 1000, str(exc)[:500],
        )
        raise
    record_model_event(
        "DocumentAI", "DocumentAI 1.0", True,
        (time.perf_counter() - started) * 1000,
    )
    return validated


# ---------------------------------------------------------------------------
# Lokalni deterministički mapper (radi bez AI ključa, isti JSON ugovor)
# ---------------------------------------------------------------------------

def _local_plan(
    *,
    rules: str,
    extra_instructions: str,
    known_aliases: dict[str, Any],
    target_fields: list[dict[str, Any]],
    source_rows: list[dict[str, Any]],
    existing_records: list[dict[str, Any]],
) -> dict[str, Any]:
    headers: list[str] = []
    for row in source_rows:
        for key in row.keys():
            if key == "source_row":
                continue
            if key not in headers:
                headers.append(key)

    target_names = [str(f.get("name") or f.get("field") or f.get("key")) for f in target_fields]
    target_names = [n for n in target_names if n and n != "None"]
    if not target_names:
        # Bez poznate ciljne sheme svrstavamo stupce u sami sebe — radimo nad
        # bilo kojom tablicom, bez domenskih pretpostavki.
        seen_slugs: set[str] = set()
        target_names = []
        for col in headers:
            base = _slug(col).replace(" ", "_") or "stupac"
            name = base
            n = 2
            while name in seen_slugs:
                name = f"{base}_{n}"
                n += 1
            seen_slugs.add(name)
            target_names.append(name)

    aliases = dict(BUILTIN_ALIASES)
    for k, v in (known_aliases or {}).items():
        aliases.setdefault(str(k), [])
        if isinstance(v, str):
            aliases[str(k)].append(v)
        elif isinstance(v, list):
            aliases[str(k)].extend(str(x) for x in v)

    # 1) mapiranje stupaca
    column_mapping: list[dict[str, Any]] = []
    col_to_target: dict[str, str | None] = {}
    for col in headers:
        matched, action, reason = _match_column(col, target_names, aliases)
        col_to_target[col] = matched
        column_mapping.append(
            {
                "excel_column": col,
                "target_field": matched,
                "action": action,
                "reason": reason,
            }
        )

    defaults = _parse_defaults(f"{rules}\n{extra_instructions}")
    grade_rules = _parse_grade_rules(rules)
    existing_keys = {_norm_key(r) for r in existing_records if _norm_key(r)}
    seen_source_keys: set[str] = set()

    records: list[dict[str, Any]] = []
    for row in source_rows:
        source_row = int(row.get("source_row", 0))
        values = {k: v for k, v in row.items() if k != "source_row"}

        nonempty = [v for v in values.values() if v not in (None, "")]
        if not nonempty:
            records.append(
                _empty_record(source_row, "Prazan red — preskočen.", skip=True)
            )
            continue

        # "Testni red" preskačemo samo kad korisnik to izričito zatraži u uputama.
        skip_test = bool(re.search(r"presko(či|ci).{0,20}test|testni red|test row", f"{rules} {extra_instructions}", re.I))
        if skip_test and any(
            _slug(v) in ("test", "testni", "testni red", "test row", "primjer za test")
            for v in nonempty if isinstance(v, str)
        ):
            records.append(_empty_record(source_row, "Testni red — preskočen.", skip=True))
            continue

        # Ključ za duplikate izvodimo izstupaca koji izgledaju kao identifikator,
        # a ne iz fiksnih imena stupaca.
        id_cols = [
            c for c in headers
            if any(h in _slug(c) for h in ("id", "sifra", "sif", "kod", "broj", "number", "email", "naziv", "name"))
        ]
        key_source = {c: values.get(c) for c in (id_cols or headers[:2])}
        raw_key = _norm_key(key_source)
        already = bool(raw_key and raw_key in existing_keys)
        duplicate = bool(raw_key and raw_key in seen_source_keys)
        if raw_key:
            seen_source_keys.add(raw_key)

        fields: dict[str, Any] = {}
        skipped: list[str] = []
        warnings: list[str] = []
        confidence = "high"
        reason_bits: list[str] = []

        for col, value in values.items():
            target = col_to_target.get(col)
            if value in (None, ""):
                skipped.append(col)
                continue
            if not target:
                skipped.append(col)
                reason_bits.append(f"{col}: nema ciljnog polja")
                continue

            transformed = _transform_value(col, target, value, grade_rules, rules)
            if transformed is None:
                skipped.append(col)
                reason_bits.append(f"{col}: nevažeći format")
                confidence = "low"
                continue
            if transformed != value:
                confidence = "medium" if confidence == "high" else confidence
                reason_bits.append(f"{col} -> {target} transformirano")

            fields[target] = transformed

        # spajanje ime + prezime ako cilj traži jedno polje
        for combined in ("ime_prezime", "full_name", "naziv", "student"):
            if combined in target_names and combined not in fields:
                first = fields.pop("ime", None) or fields.pop("first_name", None)
                last = fields.pop("prezime", None) or fields.pop("last_name", None)
                if first or last:
                    fields[combined] = " ".join(str(x) for x in (first, last) if x).strip()
                    confidence = "medium"
                    reason_bits.append("spojeno ime i prezime")
                break

        # zadane vrijednosti za obavezna polja
        missing_required = False
        for fname, spec in _field_specs(target_fields):
            if fname in fields:
                continue
            if str(spec.get("required", False)).lower() in ("true", "1", "yes"):
                if fname in defaults:
                    fields[fname] = defaults[fname]
                    reason_bits.append(f"zadano {fname}")
                    confidence = "medium" if confidence == "high" else confidence
                else:
                    confidence = "low"
                    missing_required = True
                    warnings.append(f"Obavezno polje '{fname}' nema vrijednost.")

        if missing_required:
            records.append(_empty_record(
                source_row,
                "Nedostaje obavezan podatak — red preskočen.",
                skip=True,
            ))
            continue

        if duplicate:
            already = True
            warnings.append("Mogući duplikat u izvoru.")
        if already:
            warnings.append("Zapis već postoji na cilju.")

        needs_review = confidence == "low" or already or bool(warnings)
        reason = "; ".join(reason_bits[:2]) or "Izravno mapiranje."
        if len(reason) > 130:
            reason = reason[:127] + "..."

        records.append(
            {
                "source_row": source_row,
                "matched_target_id": None,
                "skip_row": False,
                "already_exists": already,
                "fields_to_fill": fields,
                "skipped_fields": skipped,
                "confidence": confidence,
                "needs_review": needs_review,
                "anomaly_warning": " | ".join(warnings) if warnings else None,
                "reason": reason,
            }
        )

    return {
        "column_mapping": column_mapping,
        "records": records,
        "global_notes": [
            f"Obrađeno {len(records)} redaka.",
            f"Ciljnih polja: {', '.join(target_names)}.",
        ],
    }


def _field_specs(target_fields: list[dict[str, Any]]):
    for spec in target_fields or []:
        if not isinstance(spec, dict):
            continue
        name = spec.get("name") or spec.get("field") or spec.get("key")
        if name:
            yield str(name), spec


def _empty_record(source_row: int, reason: str, *, skip: bool = False) -> dict[str, Any]:
    return {
        "source_row": source_row,
        "matched_target_id": None,
        "skip_row": skip,
        "already_exists": False,
        "fields_to_fill": {},
        "skipped_fields": [],
        "confidence": "low" if not skip else "high",
        "needs_review": not skip,
        "anomaly_warning": reason if skip else None,
        "reason": reason,
    }


def _match_column(
    col: str, target_names: list[str], aliases: dict[str, list[str]]
) -> tuple[str | None, str, str]:
    col_norm = _slug(col)

    # 1) Točno ime ciljnog polja uvijek pobjeđuje (npr. cilj ima i "bodovi" i "ocjena").
    for target in target_names:
        if col_norm == _slug(target):
            return target, "fill", "Točno ime ciljnog polja."

    # 2) Inače traži najbolji alias. Grupe aliasa čiji je ključ sam alias cilja
    #    (npr. "bodovi" -> "points") također se računaju za taj cilj.
    best: tuple[float, str | None, str] = (0.0, None, "")
    for target in target_names:
        candidates = [target] + list(aliases.get(target, []))
        direct_slugs = {_slug(c) for c in candidates}
        for key, values in (aliases or {}).items():
            if _slug(key) in direct_slugs:
                candidates.append(key)
                candidates.extend(str(v) for v in values)

        for cand in candidates:
            cand_slug = _slug(cand)
            # Simboli poput "%" nemaju slug — nikad ih ne koristi za podudarnost.
            if not cand_slug:
                continue
            score = difflib.SequenceMatcher(None, col_norm, cand_slug).ratio()
            if col_norm == cand_slug:
                score = 1.0
            elif cand_slug in col_norm or col_norm in cand_slug:
                score = max(score, 0.85)
            if score > best[0]:
                best = (score, target, str(cand))

    if best[0] >= 0.62:
        action = "fill" if col_norm == _slug(best[1]) else "transform"
        return best[1], action, f"Podudarnost {best[0]:.0%} s '{best[2]}'."
    return None, "skip", "Nema podudarnog ciljnog polja."


def _slug(text: Any) -> str:
    s = str(text or "").lower().strip()
    s = s.replace("ž", "z").replace("č", "c").replace("ć", "c").replace("š", "s").replace("đ", "d")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _norm_key(row: dict[str, Any]) -> str:
    parts = [str(v) for v in row.values() if v not in (None, "")]
    return _slug(" ".join(parts))


def _parse_defaults(text: str) -> dict[str, str]:
    defaults: dict[str, str] = {}
    for match in re.finditer(r"(?:default|zadano|fixno|fiksno)\s+([A-Za-z_][\w\s]*?)\s*[:=]\s*([^\n,;]+)", text, re.I):
        defaults[_slug(match.group(1)).replace(" ", "_")] = match.group(2).strip()
    return defaults


def _parse_grade_rules(rules: str) -> list[dict[str, Any]]:
    """Parsira pravila `90-100 -> 5` i oblik `Izvor -> Cilj: 90-100 -> 5`.

    Drugi oblik vezuje pravilo na točan par stupaca, pa je primjenjiv na
    bilo koju domenu — ne samo na ocjene.
    """
    parsed: list[dict[str, Any]] = []
    for line in (rules or "").splitlines():
        scoped = re.match(
            r"^\s*(.+?)\s*->\s*(.+?)\s*:\s*(\d+(?:[.,]\d+)?)\s*(?:-|–|do|\.\.)\s*"
            r"(\d+(?:[.,]\d+)?)\s*(?:=>|->|:|je)\s*(\S+?)\s*$",
            line, re.I,
        )
        if scoped:
            source, target, lo, hi, value = scoped.groups()
            parsed.append({"source": source.strip(), "target": target.strip(),
                           "lo": float(lo.replace(",", ".")), "hi": float(hi.replace(",", ".")),
                           "value": value.lower()})
            continue
        global_rule = re.match(
            r"^\s*(\d+(?:[.,]\d+)?)\s*(?:-|–|do|\.\.)\s*(\d+(?:[.,]\d+)?)\s*"
            r"(?:=>|->|:|je)\s*(\S+?)\s*$",
            line, re.I,
        )
        if global_rule:
            lo, hi, value = global_rule.groups()
            parsed.append({"source": "", "target": "",
                           "lo": float(lo.replace(",", ".")), "hi": float(hi.replace(",", ".")),
                           "value": value.lower()})
    return parsed


def _transform_value(col: str, target: str, value: Any, grade_rules, rules: str) -> Any:
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None

    slug_target = _slug(target)

    # Brojevi: iz teksta (decimalni zarez, razmak tisućica, %) ili iz prave brojne ćelije.
    num: float | None = None
    if isinstance(value, str) and re.fullmatch(r"[\d\s.,%]+", value):
        v = value.replace(" ", "").replace(",", ".").replace("%", "")
        try:
            num = float(v)
        except ValueError:
            num = None
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)

    if num is not None:
        # Pravila transformacije imaju najviši prioritet (npr. 90-100 -> 5).
        # "Izvor -> Cilj: ..." vrijedi samo za taj par stupaca; obično pravilo
        # vrijedi za ciljna polja koja izgledaju kao ocjena/kategorija.
        for rule in grade_rules or []:
            if isinstance(rule, tuple):  # stari oblik (lo, hi, value)
                lo, hi, grade = rule
                applies = any(s in slug_target for s in ("ocjena", "grade", "mark"))
            else:
                lo, hi, grade = rule["lo"], rule["hi"], rule["value"]
                if rule["source"]:
                    applies = (_slug(col) == _slug(rule["source"])
                               and _slug(target) == _slug(rule["target"]))
                else:
                    applies = any(s in slug_target for s in ("ocjena", "grade", "mark"))
            if applies and lo <= num <= hi:
                return _grade_to_output(grade, target, rules)
        if any(s in slug_target for s in ("cijena", "price", "amount", "iznos")):
            return round(num, 2)
        if num.is_integer():
            return int(num)
        return round(num, 4)

    # datum DD.MM.YYYY -> YYYY-MM-DD
    if isinstance(value, str) and re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", value):
        d, m, y = value.split(".")
        return f"{y}-{int(m):02d}-{int(d):02d}"

    return value


def _grade_to_output(grade: str, target: str, rules: str) -> Any:
    mapping = {
        "odličan": 5, "odlican": 5, "vrlo dobar": 4, "dobar": 3,
        "dovoljan": 2, "nedovoljan": 1,
        "5": 5, "4": 4, "3": 3, "2": 2, "1": 1,
    }
    num = mapping.get(grade, grade)
    if re.search(r"(tekstualno|slovno|opisno)\s+(ocjen|format)", rules, re.I):
        return {5: "odličan", 4: "vrlo dobar", 3: "dobar", 2: "dovoljan", 1: "nedovoljan"}.get(num, grade)
    return num


# ---------------------------------------------------------------------------
# Chat / ask helper — radi potpuno offline, bez evala i bez API ključa
# ---------------------------------------------------------------------------

ANSWER_CONTRACT = (
    'Return ONLY valid JSON: {"answer": string, "actions": [object, ...]}. '
    "No markdown, no extra text."
)


def _context_list(context: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    """Izvlači listu zapisa iz konteksta ili iz ugnežđenog plana."""
    sources = [context]
    if isinstance(context.get("plan"), dict):
        sources.append(context["plan"])
    for source in sources:
        for key in keys:
            value = source.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _row_number(row: dict[str, Any]) -> int | None:
    for key in ("source_row", "row", "row_number", "n", "id"):
        value = row.get(key)
        if value is None or str(value).strip() == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _parse_map_like(question: str) -> tuple[str, str] | None:
    """Prepoznaje 'map all columns containing X to Y' i hrvatske inačice."""
    text = str(question or "").strip()
    lower = text.lower()
    if not re.search(r"\b(map\w*|preslikaj)\b", lower):
        return None
    if not re.search(r"stupac|stupaca|stupce|kolon|column", lower):
        return None

    quoted = re.findall(r"[\"']([^\"']{1,80})[\"']", text)
    if len(quoted) >= 2:
        return quoted[0], quoted[1]
    if len(quoted) == 1:
        target = re.search(r"(?:to|into|as|u|na|kao)\s+([\w\-.]+)", text, re.I)
        if target:
            return quoted[0], target.group(1)

    match = re.search(
        r"(?:contain\w*|sadr\w*)\s+([\w\-.]+)\s+(?:to|into|as|u|na|kao)\s+([\w\-.]+)",
        text, re.I,
    )
    if match:
        return match.group(1), match.group(2)
    match = re.search(
        r"(?:stupaca|stupce|stupac|columns?|kolona)\s+([\w\-.]+)\s+(?:->|to|u|na)\s+([\w\-.]+)",
        text, re.I,
    )
    if match:
        return match.group(1), match.group(2)
    return None


def _validate_answer(value: Any) -> dict[str, Any] | None:
    """Strogo provjerava ugovor odgovora; ništa se ne izvršava."""
    if not isinstance(value, dict):
        return None
    answer = value.get("answer")
    actions = value.get("actions", [])
    if not isinstance(answer, str) or not answer.strip():
        return None
    if not isinstance(actions, list) or not all(isinstance(item, dict) for item in actions):
        return None
    return {"answer": answer.strip(), "actions": actions}


def _answer_from_rules(question: str, context: dict[str, Any]) -> dict[str, Any]:
    q = str(question or "").strip()
    lower = _slug(q)
    rows = _context_list(context, "rows", "records")
    mapping = _context_list(context, "column_mapping", "columns")
    logs = _context_list(context, "logs", "audit_logs", "audit")

    map_like = _parse_map_like(q)
    if map_like:
        contains, target = map_like
        hits = [
            item for item in mapping
            if contains.lower() in str(
                item.get("excel_column") or item.get("column") or item.get("name") or ""
            ).lower()
        ]
        return {
            "answer": (
                f"Pronađeno {len(hits)} stupaca koji sadrže '{contains}'; "
                f"ciljno polje: '{target}'."
            ),
            "actions": [{"type": "map_like", "contains": contains, "target": target}],
        }

    why = re.search(
        r"(?:why|zasto|zašto)(?:\s+(?:is|je))?[\s#]*(?:row|red|redak|retak)\s*#?(\d+)",
        q, re.I,
    )
    if why:
        number = int(why.group(1))
        row = next((item for item in rows if _row_number(item) == number), None)
        if row is None:
            return {"answer": f"Red {number} nije pronađen u kontekstu posla.", "actions": []}
        bits = [f"Red {number}:"]
        reason = row.get("reason") or row.get("override_note") or ""
        if reason:
            bits.append(str(reason).rstrip(".") + ".")
        warning = row.get("anomaly_warning")
        if warning and _as_text(warning).strip().lower() not in ("", "none"):
            bits.append(f"Upozorenje: {warning}.")
        if row.get("needs_review"):
            bits.append("Red je označen za ručnu provjeru (needs_review).")
        if row.get("skip_row"):
            bits.append("Red je preskočen.")
        if row.get("already_exists"):
            bits.append("Zapis već postoji na cilju.")
        fields = row.get("fields_to_fill")
        if isinstance(fields, dict) and fields:
            bits.append("Popunjena polja: " + ", ".join(str(k) for k in list(fields)[:5]) + ".")
        skipped = row.get("skipped_fields")
        if isinstance(skipped, list) and skipped:
            bits.append("Preskočena polja: " + ", ".join(str(item) for item in skipped[:5]) + ".")
        if row.get("confidence"):
            bits.append(f"Pouzdanost: {row['confidence']}.")
        return {"answer": " ".join(bits), "actions": []}

    if any(word in lower for word in ("confidence", "pouzdan", "povjerenje", "sigurnost")):
        counts: dict[str, int] = {}
        for row in rows:
            conf = str(row.get("confidence") or "unknown").lower()
            counts[conf] = counts.get(conf, 0) + 1
        detail = ", ".join(f"{key}: {value}" for key, value in sorted(counts.items()))
        return {
            "answer": f"Pouzdanost redaka — {detail or 'nema podataka'}. Ukupno {len(rows)} redaka.",
            "actions": [],
        }

    if any(word in lower for word in ("error", "gresk", "problem", "fail")):
        problems: list[str] = []
        bad = re.compile(r"error|fail|grešk|gresk", re.I)
        for log in logs:
            event = str(log.get("event") or "")
            detail = log.get("detail")
            if bad.search(event) or (isinstance(detail, str) and bad.search(detail)):
                problems.append(event or detail)
        for row in rows:
            warning = row.get("anomaly_warning")
            if warning and _as_text(warning).strip().lower() not in ("", "none"):
                problems.append(f"Red {_row_number(row) or '?'}: {warning}")
            elif row.get("needs_review"):
                problems.append(f"Red {_row_number(row) or '?'}: potrebna provjera")
        summary = context.get("summary")
        notes: list[Any] = []
        if isinstance(summary, dict) and isinstance(summary.get("notes"), list):
            notes = summary["notes"]
        elif isinstance(context.get("notes"), list):
            notes = context["notes"]
        for note in notes:
            if re.search(r"warning|upozorenje|error|grešk|gresk", str(note), re.I):
                problems.append(str(note))
        answer = f"Pronađeno {len(problems)} problema/grešaka."
        if problems:
            answer += " Primjeri: " + "; ".join(str(item) for item in problems[:3])
        return {"answer": answer, "actions": []}

    if any(word in lower for word in ("summary", "sazetak", "pregled", "status")):
        job = context.get("job") if isinstance(context.get("job"), dict) else {}
        summary = context.get("summary") if isinstance(context.get("summary"), dict) else {}
        source = job.get("ai_source") or summary.get("model") or context.get("source") or "DocumentAI"
        status = job.get("status") or summary.get("status") or "nepoznato"
        approved = sum(1 for row in rows if row.get("approved_by_ai"))
        review = sum(1 for row in rows if row.get("needs_review"))
        return {
            "answer": (
                f"Posao: status {status}, izvor {source}. Redaka: {len(rows)}. "
                f"Mapiranih stupaca: {len(mapping)}. Odobreno AI-jem: {approved}; "
                f"za provjeru: {review}."
            ),
            "actions": [],
        }

    return {
        "answer": (
            "Mogu odgovoriti na: 'why row N', 'map all columns containing X to Y', "
            "'show confidence', 'show errors' i 'summary'."
        ),
        "actions": [],
    }


def answer_question(question: str, context: dict[str, Any]) -> dict[str, Any]:
    """Odgovara na pitanje o poslu; pravila rade offline, model je samo opcija."""
    context = context if isinstance(context, dict) else {}
    cfg = context.get("provider") or context.get("ai_provider")
    if isinstance(cfg, dict) and cfg:
        try:
            active = _resolve_provider(cfg)
        except Exception:
            active = None
        if active:
            snapshot = {k: v for k, v in context.items() if k not in ("provider", "ai_provider")}
            prompt = f"{ANSWER_CONTRACT}\nQuestion: {question}\nContext: {_j(snapshot)[:8000]}"
            started = time.perf_counter()
            try:
                content = _as_text(_call_ai(prompt, active)).strip()
                content = re.sub(r"^```(?:json)?\s*", "", content, flags=re.I)
                content = re.sub(r"\s*```$", "", content)
                validated = _validate_answer(json.loads(content))
                if validated is None:
                    raise ValueError("AI odgovor nema valjan 'answer' i 'actions'.")
                record_model_event(
                    active["provider"], active["label"], True,
                    (time.perf_counter() - started) * 1000,
                )
                return validated
            except Exception as exc:
                record_model_event(
                    active["provider"], active["label"], False,
                    (time.perf_counter() - started) * 1000, str(exc)[:500],
                )
    return _answer_from_rules(question, context)


def auto_approve(plan: dict[str, Any], threshold: str) -> dict[str, Any]:
    """Označava sigurne retke zastavicom approved_by_ai prema pragu pouzdanosti."""
    if not isinstance(plan, dict):
        return plan
    level = str(threshold or "").strip().lower()
    if level in ("", "off", "none", "false", "0"):
        return plan  # "off" doista ne mijenja ništa
    allowed = {"high"} if level == "high" else {"high", "medium"} if level == "medium" else set()
    if not allowed:
        return plan
    records = plan.get("records")
    if not isinstance(records, list):
        return plan
    for record in records:
        if not isinstance(record, dict):
            continue
        confidence = str(record.get("confidence") or "low").strip().lower()
        # needs_review retci ostaju u planu, ali se nikad automatski ne odobravaju.
        record["approved_by_ai"] = confidence in allowed and not bool(record.get("needs_review"))
    return plan
