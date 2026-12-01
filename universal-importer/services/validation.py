"""Sigurnosna, domenski neovisna validacija i normalizacija mapiranih redaka.

Modul namjerno ne koristi ``eval``/``exec`` niti bilo koji drugi mehanizam
izvršavanja proizvoljnog koda. Sva pravila su deklarativne strukture podataka,
a evaluacija cross-ruleova provodi se kroz ograničeni skup operatora.

Javni API:
    normalize_payload() -> (normalizirani podaci, upozorenja kao tekst)
    validate_payload()  -> {"errors", "warnings", "normalized"}
    validate_rows()     -> popis rezultata po retku
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any

Podatak = dict[str, Any]
Issue = dict[str, str]

POZNATI_TIPOVI = frozenset(
    {"text", "number", "integer", "email", "date", "enum", "bool"}
)
DEFAULT_FORMATI_DATUMA = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d")
EMAIL_UZORAK = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
BOOL_VRIJEDNOSTI = {
    "yes": True,
    "y": True,
    "true": True,
    "t": True,
    "1": True,
    "da": True,
    "no": False,
    "n": False,
    "false": False,
    "f": False,
    "0": False,
    "ne": False,
}
POZVANI_OPERATORI = frozenset(
    {"==", "!=", ">", ">=", "<", "<=", "in", "not_in", "exists", "not_exists", "contains"}
)


def _issue(field: Any, rule: str, message: Any) -> Issue:
    """Gradi jednoobrazan zapis greške ili upozorenja."""
    return {"field": str(field) if field is not None else "", "rule": str(rule), "message": str(message)}


def _upozorenje(field: Any, message: Any) -> str:
    """Tekstualno upozorenje normalizacije s nazivom polja kao prefiksom."""
    text = str(message)
    return f"{field}: {text}" if field not in (None, "") else text


def _izdvoji_polje(warning: str, poznata_polja: Any) -> tuple[str, str]:
    """Vraca (polje, poruka) iz tekstualnog upozorenja normalizacije."""
    if ": " in warning:
        maybe_field, message = warning.split(": ", 1)
        fields = list(poznata_polja) if isinstance(poznata_polja, dict) else []
        if maybe_field in fields:
            return maybe_field, message
    return "", warning


def _prazno(value: Any) -> bool:
    """Vrijedi li vrijednost kao nepopunjena (ukljucujuci razmake u tekstu)."""
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (list, tuple, dict, set)) and not value:
        return True
    return False


def _broj(value: Any) -> float | None:
    """Parsira broj, ukljucujuci decimalni zarez i europske tisućice."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if not isinstance(value, str):
        return None
    text = value.strip().replace("\u00a0", "").replace("\u202f", "").replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _bool(value: Any) -> bool | None:
    """Parsira da/ne, yes/no, true/false i 1/0."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        return BOOL_VRIJEDNOSTI.get(value.strip().casefold())
    return None


def _datum(value: Any, format_: Any = None) -> str | None:
    """Parsira datum u ISO oblik (YYYY-MM-DD)."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    formats: tuple[Any, ...]
    if format_ is None:
        formats = DEFAULT_FORMATI_DATUMA
    elif isinstance(format_, str):
        formats = (format_, *DEFAULT_FORMATI_DATUMA)
    else:
        return None
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except (TypeError, ValueError):
            continue
    try:
        return datetime.fromisoformat(text).date().isoformat()
    except ValueError:
        return None


def _trim(value: Any, rule: Podatak) -> Any:
    return value.strip() if isinstance(value, str) and rule.get("trim", True) else value


def normalize_payload(payload: dict, field_rules: dict) -> tuple[dict, list[str]]:
    """Normalizira vrijednosti prema pravilima i vraca (podaci, upozorenja).

    Neuspjela konverzija ostavlja izvornu vrijednost netaknutom i biljezi
    upozorenje, kako validacija kasnije moze prijaviti jasnu gresku tipa.
    Nepoznata polja iz ``payload``-a se ne uklanjaju.
    """
    result: Podatak = dict(payload) if isinstance(payload, dict) else {}
    warnings: list[str] = []
    if not isinstance(payload, dict):
        warnings.append(_upozorenje("", "payload must be a mapping"))
    if not isinstance(field_rules, dict):
        warnings.append(_upozorenje("", "field_rules must be a mapping"))
        return result, warnings

    for field, raw_rule in field_rules.items():
        name = str(field)
        if not isinstance(raw_rule, dict):
            warnings.append(_upozorenje(name, "rule must be a mapping; ignored"))
            continue
        try:
            rule: Podatak = raw_rule
            value = result.get(name)
            if (name not in result or _prazno(value)) and "default" in rule:
                value = rule["default"]
                result[name] = value
            if _prazno(value):
                if name in result:  # izostavljena polja ne dodajemo kao None
                    result[name] = _trim(value, rule)
                continue

            type_ = rule.get("type", "text")
            if type_ == "text":
                if isinstance(value, bool):
                    result[name] = "true" if value else "false"
                elif isinstance(value, (int, float)):
                    result[name] = str(value)
                else:
                    result[name] = _trim(value, rule)
            elif type_ in ("number", "integer"):
                number = _broj(value)
                if number is None:
                    warnings.append(_upozorenje(name, f"cannot parse number from {value!r}"))
                elif type_ == "integer":
                    if number.is_integer():
                        result[name] = int(number)
                    else:
                        warnings.append(_upozorenje(name, f"not an integer: {value!r}"))
                else:
                    result[name] = int(number) if number.is_integer() else number
            elif type_ == "email":
                result[name] = _trim(value, rule)
            elif type_ == "date":
                parsed_date = _datum(value, rule.get("date_format"))
                if parsed_date is None:
                    warnings.append(_upozorenje(name, f"cannot parse date from {value!r}"))
                else:
                    result[name] = parsed_date
            elif type_ == "bool":
                parsed_bool = _bool(value)
                if parsed_bool is None:
                    warnings.append(_upozorenje(name, f"cannot parse boolean from {value!r}"))
                else:
                    result[name] = parsed_bool
            elif type_ == "enum":
                allowed = rule.get("enum")
                if not isinstance(allowed, (list, tuple, set)):
                    warnings.append(_upozorenje(name, "enum must be a list of allowed values"))
                    continue
                text = _trim(value, rule)
                for option in allowed:
                    if text == option or (
                        isinstance(option, str)
                        and isinstance(text, str)
                        and option.casefold() == text.casefold()
                    ):
                        result[name] = option
                        break
            else:
                warnings.append(_upozorenje(name, f"unknown field type {type_!r}"))
        except Exception as exc:  # pravila mogu biti neispravna; ne smijemo pasti
            warnings.append(_upozorenje(name, f"rule could not be applied: {exc}"))
    return result, warnings


def _tip_ispravan(value: Any, rule: Podatak) -> bool:
    """Provjerava tip nakon normalizacije."""
    type_ = rule.get("type", "text")
    if type_ == "text":
        return isinstance(value, str)
    if type_ in ("number", "integer"):
        number = _broj(value)
        return number is not None and (type_ == "number" or number.is_integer())
    if type_ == "email":
        return isinstance(value, str) and bool(EMAIL_UZORAK.fullmatch(value.strip()))
    if type_ == "date":
        return _datum(value) is not None
    if type_ == "bool":
        return isinstance(value, bool)
    if type_ == "enum":
        allowed = rule.get("enum")
        return isinstance(allowed, (list, tuple, set)) and value in allowed
    return False


def _provjeri_polje(field: str, rule: Podatak, value: Any, errors: list[Issue], warnings: list[Issue]) -> None:
    """Primjenjuje pravila jednog polja na normaliziranu vrijednost."""
    # Konfiguracija pravila provjerava se i kada polje nije popunjeno.
    compiled_pattern: re.Pattern[str] | None = None
    if "regex" in rule:
        pattern = rule["regex"]
        if not isinstance(pattern, str):
            warnings.append(_issue(field, "regex", "Regex pravilo mora biti tekst."))
        else:
            try:
                compiled_pattern = re.compile(pattern)
            except re.error as exc:
                warnings.append(_issue(field, "regex", f"Neispravan regex: {exc}"))

    if rule.get("required", False) and _prazno(value):
        errors.append(_issue(field, "required", f"Polje '{field}' je obavezno."))
        return
    if _prazno(value):
        return

    type_ = rule.get("type", "text")
    if type_ not in POZNATI_TIPOVI:
        warnings.append(_issue(field, "rule", f"Nepoznat tip polja: {type_!r}."))
    elif type_ != "enum" and not _tip_ispravan(value, rule):
        errors.append(_issue(field, "type", f"Polje '{field}' nema ocekivani tip ({type_})."))

    if compiled_pattern is not None and compiled_pattern.search(str(value)) is None:
        errors.append(
            _issue(field, "regex", f"Polje '{field}' ne odgovara obrascu {compiled_pattern.pattern!r}.")
        )

    number = _broj(value)
    if number is not None:
        minimum = rule.get("min")
        if minimum is not None:
            min_number = _broj(minimum)
            if min_number is None:
                warnings.append(_issue(field, "min", "Pravilo 'min' mora biti broj."))
            elif number < min_number:
                errors.append(_issue(field, "min", f"Polje '{field}' je manje od {minimum}."))
        maximum = rule.get("max")
        if maximum is not None:
            max_number = _broj(maximum)
            if max_number is None:
                warnings.append(_issue(field, "max", "Pravilo 'max' mora biti broj."))
            elif number > max_number:
                errors.append(_issue(field, "max", f"Polje '{field}' je vece od {maximum}."))

    if "enum" in rule and type_ == "enum":
        allowed = rule.get("enum")
        if not isinstance(allowed, (list, tuple, set)):
            warnings.append(_issue(field, "enum", "Pravilo 'enum' mora biti lista vrijednosti."))
        elif value not in allowed:
            errors.append(_issue(field, "enum", f"Polje '{field}' nije medu dopustenim vrijednostima."))


def _desni_operand(condition: Podatak, normalized: Podatak) -> tuple[bool, Any]:
    """Vraca (postoji, vrijednost) iz 'value' ili 'other_field'."""
    if "value" in condition:
        return True, condition["value"]
    if "other_field" in condition:
        other = str(condition["other_field"])
        if other not in normalized:
            return False, None
        return True, normalized[other]
    return False, None


def _usporedi(a: Any, b: Any) -> tuple[Any, Any, bool]:
    """Priprema operande za usporedbu; zadnji clan kaze jesu li usporedivi."""
    number_a, number_b = _broj(a), _broj(b)
    if number_a is not None and number_b is not None:
        return number_a, number_b, True
    if isinstance(a, str) and isinstance(b, str):
        return a, b, True
    return a, b, False


def _evaluiraj_uvjet(condition: Any, normalized: Podatak) -> tuple[bool, str | None]:
    """Sigurno evaluira jedan uvjet; vraca (ispunjen, pogreska)."""
    if not isinstance(condition, dict):
        return False, "Uvjet mora biti objekt."
    field = condition.get("field")
    op = condition.get("op")
    if not isinstance(field, str) or not isinstance(op, str):
        return False, "Uvjet mora imati 'field' i 'op' kao tekst."
    if op not in POZVANI_OPERATORI:
        return False, f"Nepodrzan operator: {op!r}."

    exists = field in normalized and not _prazno(normalized.get(field))
    if op == "exists":
        return exists, None
    if op == "not_exists":
        return not exists, None
    if not exists:
        return False, None

    left = normalized[field]
    has_right, right = _desni_operand(condition, normalized)
    if not has_right:
        return False, None

    if op == "==":
        a, b, _ = _usporedi(left, right)
        return a == b, None
    if op == "!=":
        a, b, _ = _usporedi(left, right)
        return a != b, None
    if op in (">", ">=", "<", "<="):
        a, b, comparable = _usporedi(left, right)
        if not comparable:
            return False, f"Vrijednosti {left!r} i {right!r} nije moguce usporediti."
        if op == ">":
            return a > b, None
        if op == ">=":
            return a >= b, None
        if op == "<":
            return a < b, None
        return a <= b, None
    if op in ("in", "not_in"):
        if isinstance(right, str):
            found = isinstance(left, str) and right in left
        elif isinstance(right, (list, tuple, set, dict)):
            found = left in right
        else:
            return False, f"Operator '{op}' ocekuje listu ili tekst."
        return (found if op == "in" else not found), None
    if op == "contains":
        if isinstance(left, str):
            return str(right) in left, None
        if isinstance(left, (list, tuple, set, dict)):
            return right in left, None
        return False, f"Polje '{field}' ne podrzava operator 'contains'."
    return False, None


def _opis_uvjeta(condition: Podatak) -> str:
    """Human-readable condition description for generated messages."""
    field = condition.get("field", "?")
    op = condition.get("op", "?")
    if "other_field" in condition:
        return f"{field} {op} polje '{condition['other_field']}'"
    return f"{field} {op} {condition.get('value')!r}"


def validate_payload(
    payload: dict, field_rules: dict, cross_rules: list[dict] | None = None
) -> dict:
    """Validira i normalizira jedan payload.

    Vraća točno ``{"errors", "warnings", "normalized"}``. Greške su
    ``{"field", "rule", "message"}``; upozorenja imaju isti oblik.
    """
    errors: list[Issue] = []
    warnings: list[Issue] = []

    rules: Podatak = field_rules if isinstance(field_rules, dict) else {}
    if not isinstance(field_rules, dict):
        warnings.append(_issue("", "rule", "Pravila polja moraju biti objekt."))

    normalized, norm_warnings = normalize_payload(payload, rules)
    for warning in norm_warnings:
        field, message = _izdvoji_polje(warning, rules)
        warnings.append(_issue(field, "normalization", message))

    for field, raw_rule in rules.items():
        name = str(field)
        if not isinstance(raw_rule, dict):
            warnings.append(_issue(name, "rule", "Pravilo mora biti objekt; ignorirano."))
            continue
        try:
            _provjeri_polje(name, raw_rule, normalized.get(name), errors, warnings)
        except Exception as exc:  # neispravno pravilo ne smije prekinuti obradu
            warnings.append(_issue(name, "rule", f"Pravilo nije moguce primijeniti: {exc}"))

    rules_list: list[Any] = []
    if cross_rules is None:
        rules_list = []
    elif isinstance(cross_rules, list):
        rules_list = cross_rules
    else:
        warnings.append(_issue("", "cross_rules", "Cross pravila moraju biti lista."))

    for index, rule in enumerate(rules_list):
        if not isinstance(rule, dict):
            warnings.append(_issue("", "cross_rule", f"Cross pravilo #{index + 1} nije objekt."))
            continue
        condition = rule.get("if")
        then = rule.get("then")
        if not isinstance(condition, dict):
            warnings.append(_issue("", "cross_rule", f"Cross pravilo #{index + 1} nema ispravan 'if'."))
            continue
        if not isinstance(then, dict):
            warnings.append(_issue("", "cross_rule", f"Cross pravilo #{index + 1} nema ispravan 'then'."))
            continue
        try:
            matched, problem = _evaluiraj_uvjet(condition, normalized)
            if problem is not None:
                warnings.append(_issue(str(condition.get("field", "")), "cross_rule", problem))
                continue
            if not matched:
                continue
            holds, problem = _evaluiraj_uvjet(then, normalized)
            if problem is not None:
                warnings.append(_issue(str(then.get("field", "")), "cross_rule", problem))
                continue
            if holds:
                continue
            severity = rule.get("severity", "error")
            if severity not in ("error", "warning"):
                warnings.append(_issue("", "cross_rule", f"Nepoznata ozbiljnost: {severity!r}; koristi se 'error'."))
                severity = "error"
            message = rule.get("message") or (
                f"Uvjet '{_opis_uvjeta(then)}' nije ispunjen kada vrijedi '{_opis_uvjeta(condition)}'."
            )
            issue = _issue(then.get("field", ""), "cross_rule", message)
            (errors if severity == "error" else warnings).append(issue)
        except Exception as exc:  # malformirano cross pravilo ne smije pasti
            warnings.append(_issue("", "cross_rule", f"Cross pravilo #{index + 1} nije moguce evaluirati: {exc}"))

    return {"errors": errors, "warnings": warnings, "normalized": normalized}


def validate_rows(rows: list[dict], rules: dict) -> list[dict]:
    """Validira popis redaka oblika ``{"row_id": ..., "values": {...}}``."""
    if not isinstance(rows, list):
        return []
    config: Podatak = rules if isinstance(rules, dict) else {}
    fields = config.get("fields", {})
    cross_rules = config.get("cross_rules")
    base_warnings: list[Issue] = []
    if not isinstance(fields, dict):
        base_warnings.append(_issue("", "rule", "'fields' mora biti objekt; koristi se prazan skup."))
        fields = {}
    if cross_rules is not None and not isinstance(cross_rules, list):
        base_warnings.append(_issue("", "cross_rules", "'cross_rules' mora biti lista; ignorirano."))
        cross_rules = None

    results: list[Podatak] = []
    for row in rows:
        row_id = row.get("row_id") if isinstance(row, dict) else None
        values = row.get("values") if isinstance(row, dict) else None
        if not isinstance(values, dict):
            values = {}
            row_errors = [_issue("", "payload", "Vrijednosti retka moraju biti objekt.")]
        else:
            row_errors = []
        result = validate_payload(values, fields, cross_rules)
        results.append(
            {
                "row_id": row_id,
                "valid": not row_errors and not result["errors"],
                "errors": row_errors + result["errors"],
                "warnings": base_warnings + result["warnings"],
                "normalized": result["normalized"],
            }
        )
    return results
