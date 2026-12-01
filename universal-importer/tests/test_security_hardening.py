"""Security edges: DNS rebinding, upload malware heuristics, PII/retention.

All tests are offline: DNS is monkeypatched and databases are temporary SQLite
files using the table shapes from ``app.py``.
"""
from __future__ import annotations

import gzip
import io
import json
import socket
import sqlite3
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import malware_scan, pii, security  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_dns(monkeypatch):
    """Any accidental real DNS lookup fails the test immediately."""

    def blocked(*args, **kwargs):
        raise AssertionError("real DNS resolution is not allowed in tests")

    monkeypatch.setattr(security.socket, "getaddrinfo", blocked)


def _answer(ip: str, port: int = 443) -> tuple:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, 6, "", sockaddr)


# ---------------------------------------------------------------------------
# security.assert_safe_url_resolved / safe_hostname
# ---------------------------------------------------------------------------

def test_safe_hostname_normalises_and_validates():
    assert security.safe_hostname("https://Example.COM.:443/path?q=1") == "example.com"
    with pytest.raises(ValueError):
        security.safe_hostname("http://localhost/")
    with pytest.raises(ValueError):
        security.safe_hostname("http://user:pw@example.com/")
    with pytest.raises(ValueError):
        security.safe_hostname("file:///etc/passwd")


def test_public_dns_answer_passes(monkeypatch):
    monkeypatch.setattr(
        security.socket, "getaddrinfo",
        lambda host, port: [_answer("93.184.216.34", port)],
    )
    assert security.assert_safe_url_resolved("https://example.com/data") is True


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "192.168.0.1", "169.254.169.254", "::1",
    "::ffff:127.0.0.1",
])
def test_private_dns_answer_raises(monkeypatch, ip):
    monkeypatch.setattr(
        security.socket, "getaddrinfo",
        lambda host, port: [_answer(ip, port)],
    )
    with pytest.raises(ValueError) as exc:
        security.assert_safe_url_resolved("https://public.example/api")
    assert "resolves to blocked address" in str(exc.value)
    assert "public.example" in str(exc.value)


def test_every_resolved_address_is_checked(monkeypatch):
    monkeypatch.setattr(
        security.socket, "getaddrinfo",
        lambda host, port: [_answer("8.8.8.8", port), _answer("10.0.0.4", port)],
    )
    with pytest.raises(ValueError, match="10.0.0.4"):
        security.assert_safe_url_resolved("https://public.example/")


def test_allow_private_still_enforces_scheme(monkeypatch):
    monkeypatch.setattr(
        security.socket, "getaddrinfo",
        lambda host, port: [_answer("127.0.0.1", port)],
    )
    assert security.assert_safe_url_resolved(
        "http://localhost:8080/form", allow_private=True
    ) is True
    with pytest.raises(ValueError):
        security.assert_safe_url_resolved("file:///etc/passwd", allow_private=True)


def test_resolution_failure_is_descriptive(monkeypatch):
    def fail(host, port):
        raise socket.gaierror("Temporary failure in name resolution")

    monkeypatch.setattr(security.socket, "getaddrinfo", fail)
    with pytest.raises(ValueError, match="Could not resolve host"):
        security.assert_safe_url_resolved("https://public.example/")

    monkeypatch.setattr(security.socket, "getaddrinfo", lambda host, port: [])
    with pytest.raises(ValueError, match="no addresses returned"):
        security.assert_safe_url_resolved("https://public.example/")


def test_syntax_check_does_not_resolve():
    # The autouse fixture makes any DNS call fail; pure syntax stays unchanged.
    assert security.is_safe_target_url("https://example.com/") == (True, "")
    assert security.is_safe_target_url("http://127.0.0.1/")[0] is False


# ---------------------------------------------------------------------------
# malware_scan.scan_bytes
# ---------------------------------------------------------------------------

def test_clean_upload_is_low_risk():
    assert malware_scan.scan_bytes(b"a,b\n1,2\n", "data.csv") == {
        "ok": True, "findings": [], "risk": "low",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("sheet1.xml", "<row>small</row>")
    result = malware_scan.scan_bytes(buffer.getvalue(), "data.xlsx")
    assert result["ok"] is True and result["risk"] == "low"


@pytest.mark.parametrize("filename", [
    "payload.exe", "payload.scr", "payload.js", "payload.vbs",
    "payload.ps1", "report.exe.csv",
])
def test_dangerous_extensions_are_blocked(filename):
    result = malware_scan.scan_bytes(b"harmless-looking bytes", filename)
    assert result["ok"] is False
    assert result["risk"] == "high"
    assert any(f.startswith("dangerous_extension") for f in result["findings"])


def test_zip_and_gzip_bombs_detected():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("payload.bin", b"A" * (8 * 1024 * 1024))
    result = malware_scan.scan_bytes(buffer.getvalue(), "archive.zip")
    assert result["ok"] is False
    assert any(f.startswith("archive_bomb") for f in result["findings"])

    gzipped = gzip.compress(b"A" * (4 * 1024 * 1024))
    result = malware_scan.scan_bytes(gzipped, "logs.csv.gz")
    assert any(f.startswith("archive_bomb") for f in result["findings"])


@pytest.mark.parametrize("filename,data", [
    ("data.csv", b"id,note\n1,<script>alert(1)</script>\n"),
    ("page.html", b"<html><img src=x onerror=alert(1)></html>"),
])
def test_embedded_scripts_in_text_are_blocked(filename, data):
    result = malware_scan.scan_bytes(data, filename)
    assert result["risk"] == "high" and result["ok"] is False
    assert any(f.startswith("script_in_text") for f in result["findings"])


def test_magic_byte_mismatch_detected():
    pe = b"MZ" + b"\x90\x00" + b"\x00" * 58 + b"PE\x00\x00" + b"\x00" * 64
    result = malware_scan.scan_bytes(pe, "invoice.xlsx")
    assert result["risk"] == "high" and result["ok"] is False
    assert any(f.startswith("magic_mismatch") for f in result["findings"])
    assert any(f.startswith("executable_magic") for f in result["findings"])


def test_clamav_is_opt_in_and_guarded(monkeypatch):
    monkeypatch.delenv("UI_CLAMAV_HOST", raising=False)

    def unexpected(*args, **kwargs):
        raise AssertionError("ClamAV must not be contacted without UI_CLAMAV_HOST")

    monkeypatch.setattr(malware_scan, "_clamav_instream", unexpected)
    assert malware_scan.scan_bytes(b"plain text", "note.csv")["risk"] == "low"

    monkeypatch.setenv("UI_CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setattr(
        malware_scan, "_clamav_instream",
        lambda *args, **kwargs: "stream: EICAR-Test-File FOUND",
    )
    infected = malware_scan.scan_bytes(b"plain text", "note.csv")
    assert infected["ok"] is False
    assert any(f.startswith("clamav") for f in infected["findings"])

    def offline(*args, **kwargs):
        raise OSError("scanner unavailable")

    monkeypatch.setattr(malware_scan, "_clamav_instream", offline)
    assert malware_scan.scan_bytes(b"plain text", "note.csv")["risk"] == "low"


# ---------------------------------------------------------------------------
# pii.tag_pii / retention_cutoff
# ---------------------------------------------------------------------------

def test_tag_pii_uses_names_and_values():
    tags = pii.tag_pii({
        "email_address": "alice@example.com",
        "phone_number": "+1 555 123 4567",
        "iban": "DE89 3704 0044 0532 0130 00",
        "card_number": "4111 1111 1111 1111",
        "full_name": "Jane Doe",
        "notes": "Contact bob@example.org",
        "age": 41,
    })
    assert "email" in tags["email_address"]
    assert tags["phone_number"] == ["phone"]
    assert tags["iban"] == ["iban"]
    assert "card" in tags["card_number"]
    assert tags["full_name"] == ["name"]
    assert tags["notes"] == ["email"]
    assert tags["age"] == []


def test_tag_pii_has_no_domain_specific_names():
    assert pii.tag_pii({
        "student_id": "123", "inventory_sku": "ABC-1",
    }) == {"student_id": [], "inventory_sku": []}


def test_retention_cutoff():
    cutoff = datetime.fromisoformat(pii.retention_cutoff(30))
    assert cutoff.tzinfo is not None
    elapsed = (datetime.now(timezone.utc) - cutoff).total_seconds()
    assert 29 * 86400 <= elapsed <= 30 * 86400 + 5
    with pytest.raises(ValueError):
        pii.retention_cutoff(-1)


# ---------------------------------------------------------------------------
# pii.purge_job_data / erase_subject on app-shaped tables
# ---------------------------------------------------------------------------

@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "security_hardening.sqlite3"
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE import_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_id INTEGER,
            template_id INTEGER,
            source_filename TEXT,
            sheet_name TEXT,
            status TEXT NOT NULL DEFAULT 'uploaded',
            ai_source TEXT,
            column_mapping_json TEXT,
            summary_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            dedupe_key_json TEXT NOT NULL DEFAULT '[]',
            dry_run INTEGER NOT NULL DEFAULT 0,
            replay_of INTEGER
        );
        CREATE TABLE import_job_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            import_job_id INTEGER NOT NULL,
            source_row_number INTEGER NOT NULL,
            raw_row_json TEXT NOT NULL,
            mapped_payload_json TEXT,
            skipped_fields_json TEXT,
            matched_target_id TEXT,
            skip_row INTEGER NOT NULL DEFAULT 0,
            already_exists INTEGER NOT NULL DEFAULT 0,
            needs_review INTEGER NOT NULL DEFAULT 0,
            confidence TEXT NOT NULL DEFAULT 'high',
            anomaly_warning TEXT,
            reason TEXT,
            override_note TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            error_message TEXT,
            updated_at TEXT NOT NULL,
            validation_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(import_job_id, source_row_number)
        );
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            import_job_id INTEGER,
            row_id INTEGER,
            event TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL,
            prev_hash TEXT NOT NULL DEFAULT '',
            hash TEXT NOT NULL DEFAULT ''
        );
    """)
    yield connection
    connection.close()


def _job(conn, job_id, created_at):
    conn.execute(
        "INSERT INTO import_jobs (id, source_filename, status, created_at, updated_at) "
        "VALUES (?, 'upload.csv', 'uploaded', ?, ?)",
        (job_id, created_at, created_at),
    )


def _row(conn, row_id, job_id, raw_json, mapped_json=None, reason=None):
    conn.execute(
        """INSERT INTO import_job_rows
           (id, import_job_id, source_row_number, raw_row_json, mapped_payload_json,
            reason, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00+00:00')""",
        (row_id, job_id, row_id, raw_json, mapped_json, reason),
    )


def _audit(conn, log_id, job_id, detail, prev_hash="prev", digest="hash"):
    conn.execute(
        """INSERT INTO audit_logs
           (id, import_job_id, row_id, event, detail, created_at, prev_hash, hash)
           VALUES (?, ?, ?, 'uploaded', ?, '2026-01-01T00:00:00+00:00', ?, ?)""",
        (log_id, job_id, log_id, detail, prev_hash, digest),
    )


def test_purge_clears_payloads_but_keeps_audit_metadata(conn):
    _job(conn, 1, "2020-01-01T00:00:00+00:00")
    _job(conn, 2, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    _row(conn, 1, 1, '{"name": "Alice"}', '{"mapped": 1}', "reason")
    _row(conn, 2, 2, '{"name": "Bob"}', '{"mapped": 2}', "keep")
    _audit(conn, 1, 1, '{"filename": "old.csv"}', "prev-1", "hash-1")
    _audit(conn, 2, 2, '{"filename": "new.csv"}', "prev-2", "hash-2")

    summary = pii.purge_job_data(1, conn, cutoff_days=30)
    assert summary["purged"] is True
    assert summary["rows_cleared"] == 1
    assert summary["audit_details_cleared"] == 1

    old_row = conn.execute(
        "SELECT raw_row_json, mapped_payload_json, reason FROM import_job_rows WHERE id = 1"
    ).fetchone()
    assert (old_row["raw_row_json"], old_row["mapped_payload_json"], old_row["reason"]) == (
        "{}", None, None,
    )
    old_audit = conn.execute(
        "SELECT detail, prev_hash, hash FROM audit_logs WHERE id = 1"
    ).fetchone()
    assert old_audit["detail"] is None
    assert (old_audit["prev_hash"], old_audit["hash"]) == ("prev-1", "hash-1")

    new_row = conn.execute(
        "SELECT raw_row_json, mapped_payload_json FROM import_job_rows WHERE id = 2"
    ).fetchone()
    assert new_row["raw_row_json"] == '{"name": "Bob"}'
    assert new_row["mapped_payload_json"] == '{"mapped": 2}'
    new_audit = conn.execute("SELECT detail FROM audit_logs WHERE id = 2").fetchone()
    assert new_audit["detail"] == '{"filename": "new.csv"}'

    again = pii.purge_job_data(1, conn, cutoff_days=30)
    assert again["purged"] is False and again["rows_cleared"] == 0
    assert pii.purge_job_data(999, conn, 30)["purged"] is False


def test_erase_subject_redacts_rows_and_audit_detail(conn):
    marker = "alice@example.com"
    _job(conn, 1, "2026-01-01T00:00:00+00:00")
    _row(
        conn, 1, 1,
        json.dumps({"email": marker, "nested": {"note": f"call {marker}"}}),
        json.dumps({"contact": marker}),
        f"seen {marker}",
    )
    _row(conn, 2, 1, '{"email": "bob@example.org"}', None, "unrelated")
    _audit(conn, 1, 1, json.dumps({"message": f"updated {marker}"}), "prev-a", "hash-a")
    _audit(conn, 2, 1, "nothing to hide", "prev-b", "hash-b")
    _audit(conn, 3, 1, f"legacy detail for {marker}", "prev-c", "hash-c")

    summary = pii.erase_subject(marker, conn)
    assert summary == {"rows_redacted": 1, "audit_details_redacted": 2}

    row = conn.execute(
        """SELECT raw_row_json, mapped_payload_json, reason
           FROM import_job_rows WHERE id = 1"""
    ).fetchone()
    payload_text = " ".join(str(value) for value in row)
    assert marker.lower() not in payload_text.lower()
    assert "[REDACTED]" in row["raw_row_json"]

    other = conn.execute(
        "SELECT raw_row_json FROM import_job_rows WHERE id = 2"
    ).fetchone()
    assert other["raw_row_json"] == '{"email": "bob@example.org"}'

    logs = {
        log_id: detail for log_id, detail in conn.execute(
            "SELECT id, detail FROM audit_logs"
        )
    }
    assert marker.lower() not in (logs[1] + logs[3]).lower()
    assert logs[2] == "nothing to hide"
    assert conn.execute("SELECT prev_hash, hash FROM audit_logs WHERE id = 1").fetchone()[:] == (
        "prev-a", "hash-a",
    )
    assert pii.erase_subject(marker, conn) == {
        "rows_redacted": 0, "audit_details_redacted": 0,
    }


def test_erase_rejects_empty_marker_and_unsafe_identifiers(conn):
    with pytest.raises(ValueError):
        pii.erase_subject("  ", conn)
    with pytest.raises(ValueError):
        pii._validate_identifier("audit_logs; DROP TABLE audit_logs")
    with pytest.raises(ValueError):
        pii._qualified("import_job_rows", "id OR 1=1")
