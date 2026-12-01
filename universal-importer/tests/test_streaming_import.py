"""Tests for the low-memory streaming import readers."""

from __future__ import annotations

import io
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import streaming_import  # noqa: E402


def _xlsx_bytes(rows: list[list[Any]]) -> bytes:
    """Build a small in-memory XLSX workbook."""
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _pdf_bytes(pages: list[list[str]]) -> bytes:
    """Build a tiny text PDF without external dependencies."""
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for lines in pages:
        page = writer.add_blank_page(width=400, height=400)
        commands = [b"BT /F1 12 Tf 40 360 Td"]
        for index, line in enumerate(lines):
            if index:
                commands.append(b"0 -20 Td")
            escaped = line.encode("ascii").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
            commands.append(b"(" + escaped + b") Tj")
        commands.append(b"ET")
        content = DecodedStreamObject()
        content.set_data(b" ".join(commands))
        page[NameObject("/Contents")] = content
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_iter_csv_rows_batches_headers_and_source_rows() -> None:
    data = b"\nNapomena\nIme;Kolicina\nAna;12\nMarko;7\nIva;3\nBojan;9\n"
    batches = list(
        streaming_import.iter_csv_rows(io.BytesIO(data), delimiter=";", batch_size=2)
    )
    assert [len(batch) for batch in batches] == [2, 2]
    assert batches[0][0] == {"Ime": "Ana", "Kolicina": "12", "source_row": 1}
    assert batches[1][-1]["source_row"] == 4


def test_iter_csv_rows_sniffs_delimiter_and_accepts_path(tmp_path: Path) -> None:
    path = tmp_path / "podaci.csv"
    path.write_text("Ime,Kolicina\nAna,12\nMarko,7\n", encoding="utf-8")
    batches = list(streaming_import.iter_csv_rows(path, batch_size=10))
    assert len(batches) == 1
    assert batches[0][0]["Ime"] == "Ana"
    assert batches[0][1]["Kolicina"] == "7"


def test_iter_xlsx_rows_read_only_batches_and_normalization(monkeypatch: Any) -> None:
    original = streaming_import.load_workbook
    calls: list[dict[str, Any]] = []
    sheet_types: list[str] = []

    def tracked(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        workbook = original(*args, **kwargs)
        sheet_types.append(type(workbook.active).__name__)
        return workbook

    monkeypatch.setattr(streaming_import, "load_workbook", tracked)

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Napomena"])  # empty header row (only one cell) is skipped
    sheet.append(["Ime", None, "Kolicina"])  # merged header continuation
    sheet.merge_cells("A2:B2")
    sheet.append(["Ana", 12, 5])
    sheet.append([datetime(2026, 1, 31), 7, 1.5])
    sheet.cell(row=5, column=3, value="sparse")  # sparse row addressed by column C
    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)

    batches = list(streaming_import.iter_xlsx_rows(buffer, batch_size=2))
    assert [len(batch) for batch in batches] == [2, 1]
    assert calls[0]["read_only"] is True
    assert calls[0]["data_only"] is True
    assert sheet_types == ["ReadOnlyWorksheet"]

    first = batches[0][0]
    assert first["Ime"] == "Ana"
    assert first["stupac_2"] == 12
    assert first["Kolicina"] == 5
    assert first["source_row"] == 1

    second = batches[0][1]
    assert second["Ime"] == "2026-01-31"
    assert second["stupac_2"] == 7
    assert second["Kolicina"] == 1.5

    assert batches[1] == [{"Kolicina": "sparse", "source_row": 3}]


def test_iter_pdf_rows_streams_pages() -> None:
    pages = [
        ["Ime   Kolicina", "Ana   12", "Marko   7"],
        ["Ime   Kolicina", "Iva   3", "Bojan   9"],
    ]
    batches = list(streaming_import.iter_pdf_rows(io.BytesIO(_pdf_bytes(pages)), batch_size=1))
    assert [len(batch) for batch in batches] == [1, 1, 1, 1]
    rows = [batch[0] for batch in batches]
    assert [row["source_row"] for row in rows] == [1, 2, 3, 4]
    assert rows[0] == {"Ime": "Ana", "Kolicina": "12", "source_row": 1}
    assert rows[3] == {"Ime": "Bojan", "Kolicina": "9", "source_row": 4}


def test_iter_table_rows_dispatch(monkeypatch: Any) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def fake(name: str) -> Any:
        def parser(*args: Any, **kwargs: Any) -> Any:
            seen.append((name, kwargs))
            return iter([[{"parser": name}]])
        return parser

    monkeypatch.setattr(streaming_import, "iter_xlsx_rows", fake("xlsx"))
    monkeypatch.setattr(streaming_import, "iter_csv_rows", fake("csv"))
    monkeypatch.setattr(streaming_import, "iter_pdf_rows", fake("pdf"))

    for filename in ("a.xlsx", "b.xlsm", "c.csv", "d.tsv", "e.txt", "f.pdf"):
        rows = streaming_import.iter_table_rows(io.BytesIO(), filename, batch_size=3)
        assert next(rows) == [{"parser": seen[-1][0]}]

    assert [name for name, _ in seen] == ["xlsx", "xlsx", "csv", "csv", "csv", "pdf"]
    assert seen[2][1]["delimiter"] is None
    assert seen[3][1]["delimiter"] == "\t"
    assert all(kwargs["batch_size"] == 3 for _, kwargs in seen)

    with pytest.raises(ValueError, match="Unsupported file type"):
        streaming_import.iter_table_rows(io.BytesIO(), "podaci.docx")


def test_stream_to_sqlite_inserts_batches_and_reports_progress(tmp_path: Path) -> None:
    data = b"Ime,Kolicina\nAna,12\nMarko,7\nIva,3\nBojan,9\n"
    batches = streaming_import.iter_csv_rows(io.BytesIO(data), batch_size=2)
    progress: list[int] = []
    db_path = tmp_path / "staging" / "import.db"

    count = streaming_import.stream_to_sqlite(
        batches, db_path, "import_rows", ["Ime", "Kolicina"],
        batch_size=2, on_progress=progress.append,
    )
    assert count == 4
    assert progress == [2, 4]

    with sqlite3.connect(db_path) as connection:
        stored = connection.execute(
            'SELECT "Ime", "Kolicina" FROM "import_rows" ORDER BY rowid'
        ).fetchall()
    assert stored == [("Ana", "12"), ("Marko", "7"), ("Iva", "3"), ("Bojan", "9")]


def test_stream_to_sqlite_rejects_sql_injection_identifiers(tmp_path: Path) -> None:
    db_path = tmp_path / "safe.db"
    with pytest.raises(ValueError, match="Invalid table identifier"):
        streaming_import.stream_to_sqlite([], db_path, 'rows"; DROP TABLE rows;--', ["a"])
    with pytest.raises(ValueError, match="Invalid column identifier"):
        streaming_import.stream_to_sqlite([], db_path, "rows", ['a"); DROP TABLE rows;--'])
    assert not db_path.exists()


def test_estimate_row_count_for_csv_and_xlsx(tmp_path: Path) -> None:
    csv_path = tmp_path / "podaci.csv"
    csv_path.write_text("Ime,Kolicina\nAna,12\nMarko,7\nIva,3\n", encoding="utf-8")
    assert streaming_import.estimate_row_count(csv_path, "podaci.csv") == 3

    xlsx_path = tmp_path / "podaci.xlsx"
    xlsx_path.write_bytes(_xlsx_bytes([
        ["Ime", "Kolicina"], ["Ana", 12], ["Marko", 7], ["Iva", 3],
    ]))
    assert streaming_import.estimate_row_count(xlsx_path, "podaci.xlsx") == 3
