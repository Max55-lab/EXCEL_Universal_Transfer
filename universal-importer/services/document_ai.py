"""Besplatni AI za razumijevanje dokumenata (radi bez ključa i bez interneta).

Modul je namjerno domen-agnostičan. Ne zna što je student, proizvod ni
narudžba — gleda samo strukturu tablice:

1. prepoznaje vrstu datoteke (PDF / Excel / CSV / ugrađeni primjer),
2. profilira svaki stupac (broj, datum, e-mail, URL, tekst),
3. ako postoji par "brojčani stupac -> stupac s malim brojem kategorija",
   sam zaključuje pravilo preslikavanja (npr. `Bodovi -> Ocjena: 90-100 -> 5`),
4. opisuje kvalitetu izvora za izvještaj.

Kad je dostupan pravi LLM (Gemini / OpenRouter / Groq), njegov se odgovor
spaja s ovim profilom — profil je "zdrav razum" koji provjerava je li model
ispravno pročitao dokument.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any


_NUM_RE = re.compile(r"^\d+(?:[.,]\d+)?\s*$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL_RE = re.compile(r"^(?:https?://|www\.)", re.I)
_DATE_RE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}(?:\s.*)?$")


def slug(value: Any) -> str:
    """Smanji dijakritiku i razdvoji tekst na normalizirane tokene."""
    text = str(value or "").lower()
    for src, dst in (("ž", "z"), ("đ", "d"), ("č", "c"), ("ć", "c"), ("š", "s")):
        text = text.replace(src, dst)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").replace(",", ".").replace(" ", "").strip()
    if not _NUM_RE.match(text):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def columns_of(rows: list[dict[str, Any]]) -> list[str]:
    """Redoslijedom pojavljivanja izdvaja sve stupce iz redaka."""
    columns: list[str] = []
    for row in rows:
        for key in row.keys():
            if key != "source_row" and key not in columns:
                columns.append(key)
    return columns


def column_types(rows: list[dict[str, Any]], columns: list[str]) -> dict[str, str]:
    """Jednostavna, ali pouzdana detekcija tipa prema vrijednostima."""
    types: dict[str, str] = {}
    for column in columns:
        values = [v for r in rows for v in [r.get(column)] if v not in (None, "")]
        sample = [str(v).strip() for v in values[:40]]
        if not sample:
            types[column] = "prazno"
        elif all(_as_number(v) is not None for v in sample):
            types[column] = "broj"
        elif all(_EMAIL_RE.match(v) for v in sample):
            types[column] = "e-mail"
        elif all(_URL_RE.match(v) for v in sample):
            types[column] = "url"
        elif all(_DATE_RE.match(v) for v in sample):
            types[column] = "datum"
        else:
            types[column] = "tekst"
    return types


def detect_rules(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pronalazi parove broj -> kategorija i izračunava granice.

    Ne pretpostavlja nazive stupaca. Kategorija može biti broj (1-5), slovo
    (A-E) ili kratki tekst (npr. "visoko", "nisko").
    """
    columns = columns_of(rows)
    types = column_types(rows, columns)
    numeric = [c for c in columns if types[c] == "broj"]
    candidates = [c for c in columns if types[c] == "tekst" and c not in numeric]

    found: list[dict[str, Any]] = []
    for source in numeric:
        for target in candidates:
            pairs: dict[str, list[float]] = {}
            for row in rows:
                number = _as_number(row.get(source))
                label = row.get(target)
                if number is None or label in (None, ""):
                    continue
                label_text = str(label).strip()
                if len(label_text) > 24:
                    continue
                pairs.setdefault(label_text, []).append(number)
            if len(pairs) < 2 or len(pairs) > 12:
                continue
            if sum(len(v) for v in pairs.values()) < 2:
                continue
            # Svaka kategorija mora imati jasno odvojen raspon (bez preklapanja).
            ranges = sorted(
                ((label, min(vals), max(vals)) for label, vals in pairs.items()),
                key=lambda x: x[1],
            )
            if any(ranges[i][2] >= ranges[i + 1][1] for i in range(len(ranges) - 1)):
                continue
            found.append({
                "source": source,
                "target": target,
                "ranges": [
                    {"label": label, "min": round(lo, 2), "max": round(hi, 2), "count": len(pairs[label])}
                    for label, lo, hi in ranges
                ],
            })
        if found:
            break  # jedan pouzdan par je dovoljan; izbjegava lažna pravila
    return found


def grade_scale(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Kompatibilni prikaz prvog pronađenog pravila za izvještaj."""
    rules = detect_rules(rows)
    if not rules:
        return []
    return [
        {
            "grade": item["label"],
            "min": item["min"],
            "max": item["max"],
            "count": item["count"],
            "source": rules[0]["source"],
            "target": rules[0]["target"],
        }
        for item in rules[0]["ranges"]
    ]


def infer_grade_rules(rows: list[dict[str, Any]]) -> str | None:
    """Vraća pravila u obliku `Izvor -> Cilj: donjaGranica-gornja -> vrijednost`.

    Ako nema pouzdanog para, vraća None i ostaju pravila iz predloška.
    """
    found = detect_rules(rows)
    if not found:
        return None
    lines: list[str] = []
    for rule in found:
        ranges = rule["ranges"]
        prefix = f"{rule['source']} -> {rule['target']}: "
        upper = ranges[-1]["max"]
        for item in reversed(ranges[:-1]):
            lo = int(item["min"] // 5 * 5) if item["min"] >= 10 else int(item["min"])
            lines.append(f"{prefix}{lo}-{int(upper)} -> {item['label']}")
            upper = lo - 1
        lines.append(f"{prefix}{int(ranges[0]['min'])}-{int(upper)} -> {ranges[0]['label']}")
    return "\n".join(lines)


def rules_to_text(rules: str | None) -> list[dict[str, Any]]:
    """Pretvara pravila u čitljiv popis za izvještaj."""
    items: list[dict[str, Any]] = []
    for line in (rules or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        scope = ""
        body = line
        # Oblik: "Izvor -> Cilj: 90-100 -> 5"
        scoped = re.match(r"^([^:]+?)\s*->\s*([^:]+?):\s*(.+)$", line)
        if scoped:
            scope = f"{scoped.group(1)} -> {scoped.group(2)}"
            body = scoped.group(3)
        match = re.match(r"^(\d+(?:[.,]\d+)?)\s*-\s*(\d+(?:[.,]\d+)?)\s*->\s*(\S+)", body)
        if match:
            lo, hi, value = match.groups()
            items.append({
                "from": lo.replace(",", "."), "to": hi.replace(",", "."),
                "grade": value, "type": "grade", "scope": scope,
            })
        elif "->" in body:
            left, right = body.split("->", 1)
            items.append({"from": left.strip(), "to": "", "grade": right.strip(),
                          "type": "value", "scope": scope})
        else:
            items.append({"from": "", "to": "", "grade": body, "type": "note", "scope": scope})
    return items


def analyze_document(rows: list[dict[str, Any]], *, source_filename: str = "") -> dict[str, Any]:
    """Profilira bilo koji izvor i vraća zaključke koje AI koristi pri mapiranju."""
    columns = columns_of(rows)
    types = column_types(rows, columns)

    filled = sum(
        1 for r in rows
        if any(v not in (None, "") for k, v in r.items() if k != "source_row")
    )
    scale = grade_scale(rows)
    rules = infer_grade_rules(rows)
    detected = detect_rules(rows)
    lower_name = (source_filename or "").lower()

    if lower_name.endswith(".pdf"):
        kind = "PDF tablica"
    elif lower_name.endswith((".xlsx", ".xlsm")):
        kind = "Excel tablica"
    elif lower_name.endswith((".csv", ".tsv", ".txt")):
        kind = "CSV / tekstualna tablica"
    else:
        kind = "ugrađeni primjer"

    notes: list[str] = []
    if detected:
        for rule in detected:
            notes.append(
                f"AI je sam prepoznao odnos '{rule['source']} → {rule['target']}' "
                "i izračunao granice iz samih podataka."
            )
    else:
        notes.append("Izvor nema javan odnos broj → kategorija; korištena je ciljna shema i predložak pravila.")
    if types:
        text_cols = ", ".join(c for c in columns if types[c] in ("tekst", "e-mail", "url"))
        if text_cols:
            notes.append(f"Tekstualni stupci: {text_cols}.")
    if filled and filled < len(rows):
        notes.append(f"{len(rows) - filled} praznih redaka preskočeno je automatski.")

    confidence = 70 if detected else 85
    if filled == len(rows):
        confidence += 10
    if filled < len(rows):
        confidence -= 10

    return {
        "kind": kind,
        "filename": source_filename or "primjer",
        "column_count": len(columns),
        "columns": columns,
        "column_types": types,
        "row_count": len(rows),
        "filled_rows": filled,
        "name_columns": [c for c in columns if types[c] == "tekst"],
        "points_columns": [c for c in columns if types[c] == "broj"],
        "rule_columns": [{"source": r["source"], "target": r["target"]} for r in detected],
        "grade_scale": scale,
        "inferred_rules": rules,
        "rules_preview": rules_to_text(rules),
        "notes": notes,
        "quality": max(0, min(100, confidence)),
    }
