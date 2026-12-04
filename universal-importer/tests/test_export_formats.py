"""Provjera novih open-source exporta i pretvorbi dokumenata."""
from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import openpyxl
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as backend  # noqa: E402
from services.export_formats import FORMATS, export_bytes  # noqa: E402

client = backend.app.test_client()

ROWS = [
    {"Naziv": "Čić žđa", "Količina": 2, "Cijena": 12.5},
    {"Naziv": "Šuma & <test>", "Količina": 3, "Cijena": 4.2},
]


def _csv_bytes() -> bytes:
    return ("Naziv;Količina;Cijena\nKava;2;12.5\nČaj;3;4.2\n").encode("utf-8-sig")


def test_catalog_contains_all_formats():
    assert set(FORMATS) == {"pdf", "xlsx", "ods", "csv", "json", "xml"}


def test_pdf_export_preserves_croatian_characters():
    data, mime, ext = export_bytes(ROWS, "pdf", title="Test izvoz")
    assert mime == "application/pdf" and ext == "pdf"
    assert data.startswith(b"%PDF")
    text = "".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
    assert "Čić" in text and "žđa" in text and "Šuma" in text


def test_xlsx_export_is_readable():
    data, mime, ext = export_bytes(ROWS, "xlsx")
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb.active
    assert ws.max_row == 3 and ws.max_column == 3
    assert ws.cell(2, 1).value == "Čić žđa"
    assert mime.endswith("sheet") and ext == "xlsx"


def test_ods_export_is_valid_zip_with_content():
    data, mime, ext = export_bytes(ROWS, "ods")
    assert data.startswith(b"PK")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        content = archive.read("content.xml").decode("utf-8")
    assert "Čić žđa" in content and "Količina" in content
    assert "opendocument" in mime and ext == "ods"


def test_json_csv_xml_exports():
    j, _, _ = export_bytes(ROWS, "json")
    c, _, _ = export_bytes(ROWS, "csv")
    x, _, _ = export_bytes(ROWS, "xml")
    assert "Čić žđa" in j.decode("utf-8")
    assert "Naziv;Količina;Cijena" in c.decode("utf-8-sig")
    assert "&lt;test&gt;" in x.decode("utf-8")
    assert 'name="Naziv"' in x.decode("utf-8")


def test_unknown_format_raises():
    try:
        export_bytes(ROWS, "docx")
    except ValueError as exc:
        assert "Nepodržan format" in str(exc)
    else:
        raise AssertionError("Trebalo je baciti ValueError")


def test_convert_formats_endpoint():
    r = client.get("/api/convert/formats")
    assert r.status_code == 200
    assert {x["key"] for x in r.json["items"]} == set(FORMATS)


def test_convert_csv_to_pdf_and_xlsx():
    for fmt, magic in (("pdf", b"%PDF"), ("xlsx", b"PK")):
        r = client.post("/api/convert", data={
            "file": (io.BytesIO(_csv_bytes()), "ulaz.csv"),
            "format": fmt,
        }, content_type="multipart/form-data")
        assert r.status_code == 200, r.json
        assert r.data.startswith(magic)


def test_convert_generated_pdf_back_to_xlsx():
    pdf, _, _ = export_bytes(ROWS, "pdf", title="Krug")
    r = client.post("/api/convert", data={
        "file": (io.BytesIO(pdf), "ulaz.pdf"),
        "format": "xlsx",
    }, content_type="multipart/form-data")
    assert r.status_code == 200, r.json
    wb = openpyxl.load_workbook(io.BytesIO(r.data))
    values = [str(cell.value or "") for row in wb.active.iter_rows() for cell in row]
    assert any("Čić" in value for value in values)


def test_convert_rejects_unknown_format():
    r = client.post("/api/convert", data={
        "file": (io.BytesIO(_csv_bytes()), "ulaz.csv"), "format": "docx",
    }, content_type="multipart/form-data")
    assert r.status_code == 400
    assert "Nepodržan format" in r.json["error"]


def test_job_download_endpoint():
    upload = client.post("/api/upload", data={
        "file": (io.BytesIO(_csv_bytes()), "izvjestaj.csv"),
    }, content_type="multipart/form-data")
    assert upload.status_code == 201, upload.json
    job_id = upload.json["job_id"]
    for fmt, magic in (("pdf", b"%PDF"), ("xlsx", b"PK"), ("json", b"[")):
        r = client.get(f"/api/jobs/{job_id}/download?format={fmt}")
        assert r.status_code == 200, r.data[:200]
        assert r.data.startswith(magic)
    bad = client.get(f"/api/jobs/{job_id}/download?format=docx")
    assert bad.status_code == 400
