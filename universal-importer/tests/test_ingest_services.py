"""Tests for the reusable email, cloud and folder ingest connectors."""

from __future__ import annotations

import json
import sys
import time
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import cloud_ingest, email_ingest, watch_service  # noqa: E402


class _FakeResponse:
    """Minimal urlopen response supporting context management and chunks."""

    def __init__(self, body: bytes, headers: dict[str, str] | None = None,
                 url: str = "https://example.test/file") -> None:
        self.body = body
        self.headers = headers or {}
        self._url = url
        self.reads: list[int] = []

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def geturl(self) -> str:
        return self._url

    def read(self, size: int = -1) -> bytes:
        self.reads.append(size)
        if not self.body:
            return b""
        if size < 0:
            chunk, self.body = self.body, b""
        else:
            chunk, self.body = self.body[:size], self.body[size:]
        return chunk


def test_fetch_url_rejects_file_scheme_and_oversized_response(monkeypatch: Any) -> None:
    with pytest.raises(ValueError, match="http"):
        cloud_ingest.fetch_url("file:///C:/temp/data.csv")

    calls: list[tuple[Any, int | None]] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        calls.append((request, timeout))
        oversized = cloud_ingest.MAX_DOWNLOAD_BYTES + 1
        return _FakeResponse(
            b"x" * 1024,
            {"Content-Length": str(oversized)},
            "https://example.test/big.bin",
        )

    monkeypatch.setattr(cloud_ingest.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ValueError, match="50 MB"):
        cloud_ingest.fetch_url("https://example.test/big.bin")
    assert calls and calls[0][1] == 20

    class _UnboundedResponse(_FakeResponse):
        def read(self, size: int = -1) -> bytes:  # ignore the requested size
            self.reads.append(size)
            return b"x" * (2 * 1024 * 1024)

    monkeypatch.setattr(
        cloud_ingest.urllib.request, "urlopen",
        lambda request, timeout=None: _UnboundedResponse(b""),
    )
    with pytest.raises(ValueError, match="50 MB"):
        cloud_ingest.fetch_url("https://example.test/stream.bin")


def test_watcher_detects_new_csv_once(tmp_path: Path) -> None:
    config = {
        "enabled": True,
        "folder": str(tmp_path),
        "interval_sec": 5,
        "extensions": [".csv"],
        "recursive": False,
    }
    received: list[str] = []
    watcher = watch_service.Watcher(lambda: config)
    watcher.callback = received.append

    target = tmp_path / "new.csv"
    target.write_text("a,b\n1,2\n", encoding="utf-8")
    watcher.start()
    assert watcher.is_running
    try:
        deadline = time.monotonic() + 2.0
        while not received and time.monotonic() < deadline:
            time.sleep(0.02)
        assert received == [str(target)]

        # A later scan (and a file change) must not fire the callback again.
        watcher._poll_once()
        target.write_text("a,b\n3,4\n", encoding="utf-8")
        watcher._poll_once()
        assert received == [str(target)]
        assert str(target) in watcher.processed
        assert target.exists()  # the source file was never moved or deleted
    finally:
        watcher.stop()
    assert not watcher.is_running


def test_email_ingest_with_fake_imaplib(monkeypatch: Any) -> None:
    message = EmailMessage()
    message["Subject"] = "Report for April"
    message["From"] = "sender@example.test"
    message["Date"] = "Wed, 01 Apr 2026 09:00:00 +0000"
    message.set_content("Please find the report attached.")
    message.add_attachment(
        b"a,b\n1,2\n", maintype="text", subtype="plain", filename="report.csv"
    )
    raw = message.as_bytes()
    calls: list[tuple[Any, ...]] = []

    class FakeIMAP:
        def __init__(self, host: str, port: int) -> None:
            calls.append(("connect", host, port))

        def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
            calls.append(("login", user, password))
            return "OK", [b"Logged in"]

        def select(self, folder: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            calls.append(("select", folder, readonly))
            return "OK", [b"1"]

        def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
            calls.append(("search", criteria))
            return "OK", [b"1"]

        def fetch(self, message_id: str, parts: str) -> tuple[str, list[Any]]:
            calls.append(("fetch", message_id, parts))
            header = ("1 (%s {%d}" % (parts, len(raw))).encode("ascii")
            return "OK", [(header, raw), b")"]

        def logout(self) -> None:
            calls.append(("logout",))

    monkeypatch.setattr(email_ingest.imaplib, "IMAP4_SSL", FakeIMAP)
    settings = {"host": "imap.test", "user": "u@example.test", "password": "secret"}
    items = email_ingest.fetch_attachments(settings)

    assert len(items) == 1
    item = items[0]
    assert item["filename"] == "report.csv"
    assert item["data"] == b"a,b\n1,2\n"
    assert item["subject"] == "Report for April"
    assert item["from"] == "sender@example.test"
    assert item["date"] == "Wed, 01 Apr 2026 09:00:00 +0000"
    assert ("connect", "imap.test", 993) in calls
    assert any(c[0] == "fetch" and "BODY.PEEK[]" in c[2] for c in calls)
    assert not any(c[0] in ("store", "uid") for c in calls)
    assert calls[-1][0] == "logout"

    connected, detail = email_ingest.test_connection(settings)
    assert connected is True
    assert "Connected to imap.test" in detail


def test_drive_and_dropbox_requests_use_expected_urls_and_headers(monkeypatch: Any) -> None:
    captured: list[tuple[Any, int | None]] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        captured.append((request, timeout))
        return _FakeResponse(b"payload", {}, "https://example.test/download")

    monkeypatch.setattr(cloud_ingest.urllib.request, "urlopen", fake_urlopen)

    assert cloud_ingest.drive_file("abc123", "ya29.token") == b"payload"
    drive_request, drive_timeout = captured[-1]
    assert drive_request.full_url == (
        "https://www.googleapis.com/drive/v3/files/abc123?alt=media"
    )
    assert drive_request.get_method() == "GET"
    assert drive_request.get_header("Authorization") == "Bearer ya29.token"
    assert drive_timeout == 20

    assert cloud_ingest.dropbox_file("/in/report.csv", "dbtoken") == b"payload"
    dropbox_request, _ = captured[-1]
    assert dropbox_request.full_url == cloud_ingest.DROPBOX_DOWNLOAD_URL
    assert dropbox_request.get_method() == "POST"
    assert dropbox_request.get_header("Authorization") == "Bearer dbtoken"
    assert json.loads(dropbox_request.get_header("Dropbox-api-arg")) == {
        "path": "/in/report.csv"
    }


def test_s3_object_request_is_sigv4_signed(monkeypatch: Any) -> None:
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: int | None = None) -> _FakeResponse:
        captured.append(request)
        return _FakeResponse(
            b"s3-body", {}, "https://s3.us-east-1.amazonaws.com/bucket/report.csv"
        )

    monkeypatch.setattr(cloud_ingest.urllib.request, "urlopen", fake_urlopen)
    data = cloud_ingest.s3_object(
        "bucket", "reports/report.csv", "https://s3.us-east-1.amazonaws.com",
        "AKIDEXAMPLE", "secret", "us-east-1",
    )
    assert data == b"s3-body"
    request = captured[0]
    assert request.full_url == (
        "https://s3.us-east-1.amazonaws.com/bucket/reports/report.csv"
    )
    authorization = request.get_header("Authorization")
    assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-east-1/s3/aws4_request" in authorization
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date" in authorization
    assert request.get_header("X-amz-date")
