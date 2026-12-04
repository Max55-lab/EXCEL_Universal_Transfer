"""Općenito čitanje PDF tablica u redove koje Universal Importer razumije.

Modul ne poznaje nikakvo poslovno područje: iz PDF-a izvlači tekst, pronalazi
zaglavlje tablice prema općenitim obilježjima (više stupaca odvojenih razmacima,
kratke natpisne riječi, zaglavlje se ponavlja na stranicama) i preostale retke
razlaže prema položajima stupaca iz zaglavlja. Ako zaglavlje ne postoji, retci
se spremaju u pozicijske stupce ``Stupac 1``, ``Stupac 2`` ...

``pypdf`` u načinu rasporeda (layout) vraća tekst s razmacima koji čuvaju
stupce, pa se granice stupaca čitaju iz znakovnih položaja natpisa zaglavlja.
"""

from __future__ import annotations

import io
import re
from typing import Any

from pypdf import PdfReader

# Ćelija je neprekinuti niz znakova koji smije sadržavati najviše jedan razmak
# između riječi; dva ili više razmaka označavaju granicu stupca.
_CELL = re.compile(r"\S+(?:[ \t]\S+)*")
_SEPARATOR = re.compile(r"^[-=_*]{3,}$")
_PAGE_NUMBER = re.compile(r"^\d{1,4}$")
_URL_ONLY = re.compile(r"^(?:https?://|www\.)", re.IGNORECASE)
_NUMERIC = re.compile(r"^\d+(?:[.,]\d+)?%?$")


def _page_lines(page: Any) -> list[str]:
    """Vrati linije stranice; prvo pokušaj raspored, pa obično izdvajanje."""
    try:
        text = page.extract_text(extraction_mode="layout")
    except (TypeError, ValueError):
        text = None
    if not text:
        text = page.extract_text() or ""
    return text.splitlines()


def _cells(line: str) -> list[tuple[int, int, str]]:
    """Ćelije retka kao (početni znak, završni znak, tekst)."""
    return [(m.start(), m.end(), m.group(0)) for m in _CELL.finditer(line)]


def _signature(cells: list[str]) -> tuple[str, ...]:
    """Normalizirani potpis retka — koristi se za prepoznavanje zaglavlja."""
    return tuple(cell.strip().casefold() for cell in cells)


def _is_label(cell: str) -> bool:
    """Je li ćelija slična natpisu stupca, a ne broju ili URL-u."""
    value = cell.strip()
    if not value or _NUMERIC.fullmatch(value) or _URL_ONLY.match(value):
        return False
    return len(value) <= 40


def _header_score(cells: list[tuple[int, int, str]]) -> tuple[int, tuple[str, ...]] | None:
    """Ocijeni liniju kao kandidata za zaglavlje tablice."""
    texts = [cell[2] for cell in cells]
    if len(texts) < 2:
        return None
    labels = sum(1 for text in texts if _is_label(text))
    if labels / len(texts) < 0.6:
        return None
    # Više stupaca i više natpisnih ćelija daje sigurniji kandidat.
    return len(texts) + labels, _signature(texts)


def _find_header(
    pages: list[list[str]],
) -> tuple[tuple[str, ...], list[tuple[int, int, str]], set[tuple[str, ...]]] | None:
    """Pronađi zaglavlje koje se, po mogućnosti, ponavlja na više stranica."""
    appearances: dict[tuple[str, ...], int] = {}
    first: dict[tuple[str, ...], tuple[int, int, int, list[tuple[int, int, str]]]] = {}
    for page_idx, lines in enumerate(pages):
        for line_idx, line in enumerate(lines):
            cells = _cells(line)
            candidate = _header_score(cells)
            if candidate is None:
                continue
            score, signature = candidate
            appearances[signature] = appearances.get(signature, 0) + 1
            if signature not in first:
                first[signature] = (score, page_idx, line_idx, cells)

    best_key: tuple[int, int, int] | None = None
    best: tuple[tuple[str, ...], list[tuple[int, int, str]], int, int] | None = None
    for signature, count in appearances.items():
        score, page_idx, line_idx, cells = first[signature]
        # Ponovljeno zaglavlje na stranicama snažan je pokazatelj pravog zaglavlja.
        key = (score + 5 * (count - 1), -page_idx, -line_idx)
        if best_key is None or key > best_key:
            best_key = key
            best = (signature, cells, page_idx, line_idx)
    if best is None:
        return None

    signature, cells, page_idx, line_idx = best
    # Višeredno zaglavlje: natpisi neposredno iznad ili ispod odabranog retka
    # također pripadaju zaglavlju i ne smiju postati podatkovni red.
    signatures = {signature}
    for neighbor in (line_idx - 1, line_idx + 1):
        if 0 <= neighbor < len(pages[page_idx]):
            candidate = _header_score(_cells(pages[page_idx][neighbor]))
            if candidate is not None:
                signatures.add(candidate[1])
    return signature, cells, signatures


def _boundaries(cells: list[tuple[int, int, str]]) -> list[int]:
    """Završni znakovni položaji natpisa — granice pripadnih stupaca."""
    return [cell[1] for cell in cells]


def _column_for(position: int, bounds: list[int]) -> int:
    """Indeks stupca u koji pada dani znakovni položaj."""
    for idx, end in enumerate(bounds):
        if position <= end:
            return idx
    return len(bounds) - 1


def _assign(line: str, headers: list[str], bounds: list[int]) -> dict[str, str]:
    """Rasporedi ćelije retka u stupce prema granicama iz zaglavlja."""
    row = {header: "" for header in headers}
    for start, _end, text in _cells(line):
        value = text.strip()
        if not value:
            continue
        header = headers[_column_for(start, bounds)]
        row[header] = f"{row[header]} {value}".strip() if row[header] else value
    return row


def _is_skippable(line: str, header_signature: tuple[str, ...]) -> bool:
    """Preskoči prazne linije, razdjelnike, brojeve stranica i zaglavlja."""
    stripped = line.strip()
    if not stripped:
        return True
    if _SEPARATOR.fullmatch(stripped.replace(" ", "")):
        return True
    if _PAGE_NUMBER.fullmatch(stripped):
        return True
    if _signature([cell[2] for cell in _cells(line)]) == header_signature:
        return True
    # Linija koja je samo početak URL-a nije podatak; URL-ovi unutar retka se čuvaju.
    if _URL_ONLY.match(stripped) and len(_cells(line)) == 1:
        return True
    return False


def _is_data_row(row: dict[str, str], headers: list[str], filled: int) -> bool:
    """Red je podatak ako ima dovoljno ćelija i ispunjen prvi stupac."""
    if filled < 2:
        return False
    if row[headers[0]]:
        return True
    return filled >= 3


def _merge(
    target: dict[str, str],
    source: dict[str, str],
    headers: list[str],
    *,
    prepend: bool = False,
) -> None:
    """Spoji nastavak retka u postojeći red bez gubitka izvornog teksta."""
    for header in headers:
        extra = source[header]
        if not extra:
            continue
        current = target[header]
        target[header] = (
            f"{extra} {current}".strip() if prepend else f"{current} {extra}".strip()
        )


def _positional_records(pages: list[list[str]]) -> list[dict[str, Any]]:
    """Fallback: retci bez zaglavlja dobivaju pozicijske nazive stupaca."""
    records: list[dict[str, Any]] = []
    for lines in pages:
        for line in lines:
            if _is_skippable(line, ()):
                continue
            texts = [cell[2].strip() for cell in _cells(line)]
            if not texts:
                continue
            records.append({f"Stupac {idx + 1}": text for idx, text in enumerate(texts)})
    return records


def _parse_with_pypdf(data: bytes) -> list[dict[str, Any]]:
    """Izdvoji redove tablice iz PDF-a pomoću pypdf layout načina."""
    reader = PdfReader(io.BytesIO(data))
    pages = [_page_lines(page) for page in reader.pages]
    header = _find_header(pages)
    if header is None:
        return _positional_records(pages)

    signature, header_cells, header_signatures = header
    headers = [cell[2].strip() for cell in header_cells]
    bounds = _boundaries(header_cells)

    records: list[dict[str, Any]] = []
    pending: list[dict[str, str]] = []
    for lines in pages:
        for line in lines:
            cells = _cells(line)
            line_signature = _signature([cell[2] for cell in cells])
            if line_signature == signature:
                # Zaglavlje se može naći i na drugoj stranici s drukčijim razmacima.
                bounds = _boundaries(cells)
                continue
            if line_signature in header_signatures or _is_skippable(line, signature):
                continue
            row = _assign(line, headers, bounds)
            filled = sum(1 for value in row.values() if value)
            if filled == 0:
                continue
            if _is_data_row(row, headers, filled):
                for continuation in pending:
                    _merge(row, continuation, headers, prepend=True)
                pending.clear()
                records.append(dict(row))
            elif records:
                # Nastavak omotanog teksta pripada prethodnom retku.
                _merge(records[-1], row, headers)
            else:
                # Nastavci prije prvog retka pripadaju idućem retku.
                pending.append(row)
    return records


def parse_pdf_tables(data: bytes) -> list[dict[str, Any]]:
    """Čita tablice s pravim linijama pomoću ``pdfplumber`` (MIT).

    ``pdfplumber`` (via pdfminer.six) pouzdaniji je za tablice s vidljivim
    rubovima, dok je ``pypdf`` layout parser bolji za tablice bez rubova.
    Ako biblioteka nije instalirana ili tablice nisu pronađene, vraća se
    prazan popis i poziva se postojeći parser.
    """
    try:
        import pdfplumber
    except ImportError:
        return []
    records: list[dict[str, Any]] = []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for page in pdf.pages:
                for table in page.extract_tables() or []:
                    cleaned = [
                        [_cell_text(value) for value in row]
                        for row in table if row and any(value for value in row)
                    ]
                    if len(cleaned) < 2 or len(cleaned[0]) < 2:
                        continue
                    headers = cleaned[0]
                    seen: set[str] = set()
                    for idx, name in enumerate(headers):
                        base = name or f"Stupac {idx + 1}"
                        unique = base
                        suffix = 2
                        while unique in seen:
                            unique = f"{base} ({suffix})"
                            suffix += 1
                        headers[idx] = unique
                        seen.add(unique)
                    for values in cleaned[1:]:
                        if values == headers:
                            continue  # zaglavlje ponovljeno na idućoj stranici
                        row = {name: (values[i] if i < len(values) else "") or ""
                               for i, name in enumerate(headers)}
                        if any(str(v).strip() for v in row.values()):
                            records.append(row)
    except Exception:
        return []
    return records


def _cell_text(value: Any) -> str:
    """Normalizira tekst ćelije koju je vratio pdfplumber."""
    if value is None:
        return ""
    return " ".join(str(value).split())


def parse_pdf(data: bytes) -> list[dict[str, Any]]:
    """Izdvoji redove tablice iz PDF-a (pdfplumber + pypdf fallback)."""
    structured = parse_pdf_tables(data)
    if structured:
        return structured
    return _parse_with_pypdf(data)
