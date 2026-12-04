"""Izvoz tabličnih podataka u više formata (clean-room implementacija).

Koristi provjerene open-source biblioteke tamo gdje donose stvarnu vrijednost:
- ``reportlab`` (BSD-3-Clause) za formatirane PDF tablice,
- ``openpyxl`` (MIT) za XLSX,
- ``pypdf`` (BSD-3-Clause) već se koristi za ulazni PDF.

ODS se piše izravno kroz ``zipfile`` + XML iz standardne biblioteke: ``odfpy``
je na GitHubu označen kao GPL-2.0, pa ga ne ugrađujemo u ovaj projekt.

CSV, JSON i XML rade isključivo sa standardnom bibliotekom. Modul ne poznaje
poslovno područje: ulaz je generički popis rječnika.
"""
from __future__ import annotations

import csv
import io
import json
from typing import Any, Iterable
from xml.sax.saxutils import escape, quoteattr

from openpyxl import Workbook

FORMATS: dict[str, dict[str, str]] = {
    "pdf": {"mimetype": "application/pdf", "extension": "pdf", "label": "PDF tablica"},
    "xlsx": {"mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             "extension": "xlsx", "label": "Excel (XLSX)"},
    "ods": {"mimetype": "application/vnd.oasis.opendocument.spreadsheet",
            "extension": "ods", "label": "OpenDocument (ODS)"},
    "csv": {"mimetype": "text/csv", "extension": "csv", "label": "CSV"},
    "json": {"mimetype": "application/json", "extension": "json", "label": "JSON"},
    "xml": {"mimetype": "application/xml", "extension": "xml", "label": "XML"},
}

MAX_ROWS = 5000  # zaštita od prevelikog PDF-a u jednom zahtjevu


def columns_from_rows(rows: Iterable[dict[str, Any]], nested_key: str | None = None) -> list[str]:
    """Union ključeva svih redaka, stabilnim redoslijedom."""
    columns: list[str] = []
    for row in rows:
        source = row.get(nested_key, {}) if nested_key else row
        if not isinstance(source, dict):
            continue
        for key in source:
            key = str(key)
            if key not in columns:
                columns.append(key)
    return columns


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "DA" if value else "NE"
    if isinstance(value, float):
        return f"{value:.10g}"
    return str(value)


def _tabular(rows: list[dict[str, Any]], columns: list[str], nested_key: str | None):
    for row in rows:
        source = row.get(nested_key, {}) if nested_key else row
        if not isinstance(source, dict):
            source = {}
        yield [_cell(source.get(col, "")) for col in columns]


def _register_font() -> str:
    """Registriraj TrueType font koji pokriva hrvatska slova, ako postoji."""
    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
    except ImportError:
        return "Helvetica"
    if "UI-Font" in pdfmetrics.getRegisteredFontNames():
        return "UI-Font"
    candidates = [
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\calibri.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        try:
            pdfmetrics.registerFont(TTFont("UI-Font", path))
            return "UI-Font"
        except Exception:
            continue
    return "Helvetica"


def _to_pdf(rows: list[dict[str, Any]], columns: list[str], title: str,
            nested_key: str | None) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    font = _register_font()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4), leftMargin=28, rightMargin=28,
        topMargin=30, bottomMargin=30, title=title[:120],
    )
    width = doc.width
    n = max(1, len(columns))
    col_width = max(38.0, width / n)
    header_style = ParagraphStyle("ui_header", fontName=font, fontSize=8, leading=10,
                                  textColor=colors.white)
    cell_style = ParagraphStyle("ui_cell", fontName=font, fontSize=7.2, leading=9)

    data: list[list[Any]] = [[Paragraph(escape(col), header_style) for col in columns]]
    visible = rows[:MAX_ROWS]
    for values in _tabular(visible, columns, nested_key):
        data.append([Paragraph(escape(v).replace("\n", "<br/>"), cell_style) for v in values])

    table = Table(data, colWidths=[col_width] * n, repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f4e79")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#9bb0c4")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f6fa")]),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story: list[Any] = []
    title_style = ParagraphStyle("ui_title", fontName=font, fontSize=14, leading=17,
                                 spaceAfter=8)
    story.append(Paragraph(escape(title[:120]), title_style))
    if len(rows) > MAX_ROWS:
        note = ParagraphStyle("ui_note", fontName=font, fontSize=8, leading=10)
        story.append(Paragraph(
            escape(f"Prikazano je prvih {MAX_ROWS} od {len(rows)} redaka."), note))
        story.append(Spacer(1, 6))
    story.append(table)
    doc.build(story)
    return buf.getvalue()


def _safe_sheet_name(title: str) -> str:
    """Excel/ODS ne dopuštaju neke znakove u nazivu lista."""
    cleaned = "".join("_" if ch in '\\/*?:[]' else ch for ch in (title or "Izvoz"))
    return cleaned[:31] or "Izvoz"


def _to_xlsx(rows: list[dict[str, Any]], columns: list[str], title: str,
             nested_key: str | None) -> bytes:
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=_safe_sheet_name(title))
    ws.append(columns)
    for values in _tabular(rows[:MAX_ROWS], columns, nested_key):
        ws.append(values)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _to_ods(rows: list[dict[str, Any]], columns: list[str], title: str,
            nested_key: str | None) -> bytes:
    """Minimalni ODS po OASIS specifikaciji, bez GPL licenciranih ovisnosti."""
    import zipfile

    ns_office = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    ns_table = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    ns_text = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"

    def cell(value: str) -> str:
        return (f'<table:table-cell office:value-type="string">'
                f'<text:p>{escape(value)}</text:p></table:table-cell>')

    def row(values: list[str]) -> str:
        return "<table:table-row>" + "".join(cell(v) for v in values) + "</table:table-row>"

    body = "".join(row(values) for values in _tabular(rows[:MAX_ROWS], columns, nested_key))
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<office:document-content xmlns:office="{ns_office}" '
        f'xmlns:table="{ns_table}" xmlns:text="{ns_text}" office:version="1.2">'
        "<office:body><office:spreadsheet>"
        f'<table:table table:name={quoteattr(_safe_sheet_name(title))}>'
        + row(columns) + body +
        "</table:table></office:spreadsheet></office:body></office:document-content>"
    )
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" '
        'manifest:version="1.2">'
        '<manifest:file-entry manifest:full-path="/" '
        'manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        '<manifest:file-entry manifest:full-path="styles.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    styles = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<office:document-styles xmlns:office="{ns_office}" office:version="1.2"/>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        # ODS zahtijeva da 'mimetype' bude prvi i da nije komprimiran.
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet",
                         compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/manifest.xml", manifest)
        archive.writestr("content.xml", content)
        archive.writestr("styles.xml", styles)
    return buf.getvalue()


def _to_csv(rows: list[dict[str, Any]], columns: list[str],
            nested_key: str | None) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(columns)
    for values in _tabular(rows, columns, nested_key):
        writer.writerow(values)
    return out.getvalue().encode("utf-8-sig")


def _to_json(rows: list[dict[str, Any]], nested_key: str | None) -> bytes:
    if nested_key:
        payload = [row.get(nested_key, {}) for row in rows]
    else:
        payload = list(rows)
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def _to_xml(rows: list[dict[str, Any]], columns: list[str],
            nested_key: str | None) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<rows>"]
    for row in rows:
        source = row.get(nested_key, {}) if nested_key else row
        if not isinstance(source, dict):
            source = {}
        parts.append(f"<row source_row={quoteattr(_cell(row.get('source_row', '')))}>")
        for col in columns:
            parts.append(f"<field name={quoteattr(col)}>{escape(_cell(source.get(col, '')))}</field>")
        parts.append("</row>")
    parts.append("</rows>")
    return "\n".join(parts).encode("utf-8")


def export_bytes(rows: list[dict[str, Any]], fmt: str, *, title: str = "Universal Importer izvoz",
                 columns: list[str] | None = None, nested_key: str | None = None) -> tuple[bytes, str, str]:
    """Vrati ``(podaci, mimetype, ekstenzija)`` za traženi format."""
    key = str(fmt or "").lower().strip()
    if key not in FORMATS:
        raise ValueError(f"Nepodržan format: {fmt}. Podržano: {', '.join(FORMATS)}.")
    data = list(rows)
    cols = columns if columns is not None else columns_from_rows(data, nested_key)
    info = FORMATS[key]
    if key == "pdf":
        payload = _to_pdf(data, cols, title, nested_key)
    elif key == "xlsx":
        payload = _to_xlsx(data, cols, title, nested_key)
    elif key == "ods":
        payload = _to_ods(data, cols, title, nested_key)
    elif key == "csv":
        payload = _to_csv(data, cols, nested_key)
    elif key == "json":
        payload = _to_json(data, nested_key)
    else:
        payload = _to_xml(data, cols, nested_key)
    return payload, info["mimetype"], info["extension"]
