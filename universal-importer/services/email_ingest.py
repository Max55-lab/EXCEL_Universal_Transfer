"""IMAP email ingest connector for Universal Importer.

Only the Python standard library is used (``imaplib`` + ``email``).  Messages
are fetched with ``BODY.PEEK[]`` and the mailbox is selected read-only, so
fetching attachments never marks a message as ``\\Seen``.

Expected ``settings`` keys:

``host`` (required), ``user`` (required), ``password`` (required), ``port``
(default 993), ``folder`` (default ``INBOX``), ``use_ssl`` (default ``True``)
and ``since`` (optional IMAP date such as ``01-Jan-2026`` or ISO ``2026-01-01``).
"""

from __future__ import annotations

import imaplib
import mimetypes
import re
from datetime import date
from email import policy
from email.parser import BytesParser
from typing import Any

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
DEFAULT_PORT = 993
DEFAULT_FOLDER = "INBOX"

_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_RE_IMAP_DATE = re.compile(r"^\d{1,2}-[A-Za-z]{3}-\d{4}$")
_RE_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_RE_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _imap_error_type() -> type[Exception]:
    """Return ``imaplib.IMAP4.error``, tolerating stub modules in tests."""
    imap4 = getattr(imaplib, "IMAP4", None)
    error = getattr(imap4, "error", None)
    if isinstance(error, type) and issubclass(error, Exception):
        return error
    return Exception


def _parse_settings(settings: dict) -> tuple[str, int, str, str, str, bool]:
    """Validate settings and return host, port, user, password, folder, ssl."""
    if not isinstance(settings, dict):
        raise ValueError("Email settings must be a dictionary.")

    host = str(settings.get("host") or "").strip()
    user = str(settings.get("user") or "").strip()
    password = settings.get("password")
    if not host:
        raise ValueError("Email settings are missing a valid 'host'.")
    if not user:
        raise ValueError("Email settings are missing a valid 'user'.")
    if password is None or str(password) == "":
        raise ValueError("Email settings are missing a valid 'password'.")

    try:
        port = int(settings.get("port") or DEFAULT_PORT)
    except (TypeError, ValueError) as exc:
        raise ValueError("Email setting 'port' must be an integer.") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"Email setting 'port' must be between 1 and 65535 (got {port}).")

    folder = str(settings.get("folder") or DEFAULT_FOLDER).strip() or DEFAULT_FOLDER
    use_ssl = bool(settings.get("use_ssl", True))
    return host, port, user, str(password), folder, use_ssl


def _normalise_since(value: Any) -> str:
    """Convert an ISO date to IMAP's ``DD-Mon-YYYY`` form."""
    text = str(value).strip()
    if _RE_IMAP_DATE.match(text):
        return text
    match = _RE_ISO_DATE.match(text)
    if match:
        try:
            parsed = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"Invalid 'since' date: {text!r}.") from exc
        return f"{parsed.day:02d}-{_MONTHS[parsed.month - 1]}-{parsed.year:04d}"
    raise ValueError(
        f"Invalid 'since' date {text!r}; use '01-Jan-2026' or '2026-01-01'."
    )


def _check(response: Any, label: str) -> None:
    """Raise a clear exception when an IMAP command does not return OK."""
    if response is None:  # tolerate minimal stub clients
        return
    status = response.decode("ascii", "replace") if isinstance(response, bytes) else str(response)
    if status.upper() != "OK":
        raise ConnectionError(f"{label} failed: {status}")


def _connect(settings: dict) -> tuple[Any, str, str]:
    """Connect and log in; the caller must always call ``logout()``."""
    host, port, user, password, folder, use_ssl = _parse_settings(settings)
    client_class = imaplib.IMAP4_SSL if use_ssl else imaplib.IMAP4
    mode = "SSL" if use_ssl else "plain"
    try:
        client = client_class(host, port)
    except Exception as exc:
        raise ConnectionError(
            f"Cannot connect to IMAP server {host}:{port} ({mode}): {exc}"
        ) from exc

    try:
        response, _ = client.login(user, password)
        _check(response, f"IMAP login for {user} at {host}")
    except Exception as exc:
        try:
            client.logout()
        except Exception:
            pass
        raise ConnectionError(f"IMAP login failed for {user}@{host}: {exc}") from exc
    return client, folder, host


def _select(client: Any, folder: str) -> None:
    """Select a folder read-only, with a fallback for simple IMAP stubs."""
    try:
        response, _ = client.select(folder, readonly=True)
    except TypeError:
        response, _ = client.select(folder)
    _check(response, f"IMAP SELECT of folder {folder!r}")


def _message_ids(data: Any) -> list[str]:
    """Extract numeric message IDs from a SEARCH response."""
    if not data:
        return []
    first = data[0] if isinstance(data, (list, tuple)) else data
    if isinstance(first, (list, tuple)) and first:
        first = first[0]
    if isinstance(first, bytes):
        text = first.decode("ascii", "replace")
    elif isinstance(first, str):
        text = first
    else:
        return []
    return [token for token in text.split() if token.isdigit()]


def _message_bytes(data: Any) -> bytes:
    """Extract the raw RFC822 message from a FETCH response."""
    for item in data or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            candidate = item[1]
            if isinstance(candidate, (bytes, bytearray)) and candidate:
                return bytes(candidate)
        elif isinstance(item, (bytes, bytearray)) and len(item) > 128:
            return bytes(item)
    return b""


def _header_text(message: Any, name: str) -> str:
    """Return a decoded header value (``policy.default`` decodes RFC 2047)."""
    value = message.get(name)
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    try:
        return str(value)
    except Exception:
        return ""


def _safe_filename(part: Any, index: int) -> str:
    """Build a safe base filename for a MIME part."""
    declared = part.get_filename() or part.get_param("name", header="content-type") or ""
    if isinstance(declared, bytes):
        declared = declared.decode("utf-8", "replace")
    name = _RE_CONTROL.sub("", str(declared).replace("\\", "/").split("/")[-1]).strip()
    if not name:
        extension = mimetypes.guess_extension(part.get_content_type() or "") or ".bin"
        name = f"attachment-{index}{extension}"
    return name


def fetch_attachments(settings: dict, limit: int = 10) -> list[dict]:
    """Return MIME attachments from the newest ``limit`` matching messages.

    Messages are searched with ``UNSEEN``; when ``since`` is configured the
    search becomes ``ALL SINCE <date>`` so older unread mail is not ignored.
    Each returned item has ``filename``, ``data``, ``subject``, ``from`` and
    ``date`` keys.  Parts larger than 25 MB are skipped with a printed note.
    Errors are raised as ``ValueError`` (bad settings) or ``ConnectionError``
    (server/login/command failure) with descriptive messages.
    """
    if limit <= 0:
        return []
    since = settings.get("since") if isinstance(settings, dict) else None
    criteria: list[str] = ["ALL"] if since else ["UNSEEN"]
    if since:
        criteria.extend(["SINCE", _normalise_since(since)])

    client, folder, host = _connect(settings)
    results: list[dict] = []
    try:
        _select(client, folder)
        try:
            response, data = client.search(None, *criteria)
        except _imap_error_type() as exc:
            raise ConnectionError(f"IMAP SEARCH failed in folder {folder!r}: {exc}") from exc
        _check(response, f"IMAP SEARCH in folder {folder!r}")

        message_ids = _message_ids(data)
        for message_id in message_ids[-limit:][::-1]:
            try:
                # BODY.PEEK[] (not RFC822/BODY[]) avoids setting the \Seen flag.
                response, fetched = client.fetch(message_id, "(BODY.PEEK[])")
            except _imap_error_type() as exc:
                raise ConnectionError(
                    f"IMAP FETCH of message {message_id} at {host} failed: {exc}"
                ) from exc
            _check(response, f"IMAP FETCH of message {message_id}")
            raw = _message_bytes(fetched)
            if not raw:
                print(f"[email_ingest] Message {message_id} had no readable body; skipped.")
                continue

            message = BytesParser(policy=policy.default).parsebytes(raw)
            subject = _header_text(message, "Subject")
            sender = _header_text(message, "From")
            sent = _header_text(message, "Date")
            for index, part in enumerate(message.walk()):
                if part.is_multipart():
                    continue
                declared = part.get_filename() or part.get_param("name", header="content-type")
                if not declared and part.get_content_disposition() != "attachment":
                    continue  # inline body text is not an attachment
                try:
                    payload = part.get_payload(decode=True)
                except Exception as exc:
                    print(f"[email_ingest] Could not decode MIME part {index}: {exc}")
                    continue
                if not isinstance(payload, (bytes, bytearray)) or not payload:
                    continue
                filename = _safe_filename(part, index)
                if len(payload) > MAX_ATTACHMENT_BYTES:
                    print(
                        f"[email_ingest] Skipping {filename!r}: {len(payload)} bytes "
                        f"exceeds the 25 MB attachment limit."
                    )
                    continue
                results.append({
                    "filename": filename,
                    "data": bytes(payload),
                    "subject": subject,
                    "from": sender,
                    "date": sent,
                })
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return results


def test_connection(settings: dict) -> tuple[bool, str]:
    """Log in and log out; return ``(success, human-readable message)``."""
    try:
        client, folder, host = _connect(settings)
    except Exception as exc:
        return False, str(exc)
    try:
        client.logout()
    except Exception as exc:
        return False, f"IMAP login at {host} succeeded but logout failed: {exc}"
    return True, f"Connected to {host} and logged in successfully (folder {folder!r})."
