"""Cloud/download ingest connectors for Universal Importer.

All HTTP traffic goes through the standard-library ``urllib.request`` module.
Every download is restricted to ``http``/``https`` and capped at 50 MB.  The
S3 connector implements AWS Signature Version 4 with ``hmac``/``hashlib``
(no boto3 required).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
_READ_CHUNK = 1024 * 1024
USER_AGENT = "Universal-Importer/1.0"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3/files"
DROPBOX_DOWNLOAD_URL = "https://content.dropboxapi.com/2/files/download"


def _validate_http_url(url: str, label: str = "URL") -> urllib.parse.SplitResult:
    """Reject non-HTTP(S) URLs before any request is made."""
    text = str(url).strip()
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Only http:// and https:// URLs are supported ({label}: {text!r})."
        )
    return parsed


def _header(response: Any, name: str) -> str:
    """Read a response header without assuming a specific response class."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    try:
        return str(headers.get(name) or "")
    except Exception:
        return ""


def _check_final_url(response: Any, request: urllib.request.Request) -> None:
    """Also enforce the scheme after redirects."""
    geturl = getattr(response, "geturl", None)
    final_url = geturl() if callable(geturl) else getattr(request, "full_url", "")
    if final_url:
        _validate_http_url(final_url, "redirect target")


def _consume(response: Any, request: urllib.request.Request, max_bytes: int,
             context: str) -> bytes:
    """Read a capped response body in chunks."""
    _check_final_url(response, request)
    limit_mb = max_bytes // (1024 * 1024)
    declared = _header(response, "Content-Length")
    if declared.isdigit() and int(declared) > max_bytes:
        raise ValueError(
            f"{context} exceeds the {limit_mb} MB download limit "
            f"(Content-Length: {declared} bytes)."
        )

    chunks: list[bytes] = []
    total = 0
    while True:
        # Ask for one extra byte so an oversized body is detected while reading.
        chunk = response.read(max(1, min(_READ_CHUNK, max_bytes - total + 1)))
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8", "replace")
        chunk = bytes(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(
                f"{context} exceeds the {limit_mb} MB download limit "
                f"(received at least {total} bytes)."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _read_limited(request: urllib.request.Request, *, timeout: int = 20,
                  max_bytes: int = MAX_DOWNLOAD_BYTES,
                  context: str = "Download") -> bytes:
    """Open ``request`` and return at most ``max_bytes`` bytes."""
    response = urllib.request.urlopen(request, timeout=timeout)
    if not hasattr(response, "__enter__"):  # tolerate minimal stub responses
        try:
            return _consume(response, request, max_bytes, context)
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    with response:
        return _consume(response, request, max_bytes, context)


def _network_error(exc: Exception, context: str) -> Exception:
    """Translate urllib errors into descriptive exceptions."""
    if isinstance(exc, urllib.error.HTTPError):
        return ConnectionError(f"{context} failed with HTTP {exc.code}.")
    reason = getattr(exc, "reason", exc)
    return ConnectionError(f"{context} failed: {reason}")


def fetch_url(url: str, timeout: int = 20) -> bytes:
    """Download ``url`` using urllib, allowing only http/https and 50 MB."""
    _validate_http_url(url, "download URL")
    request = urllib.request.Request(
        str(url).strip(), headers={"User-Agent": USER_AGENT}, method="GET"
    )
    try:
        return _read_limited(request, timeout=timeout, context=f"Download from {url}")
    except (ValueError, ConnectionError):
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _network_error(exc, f"Download from {url}") from exc


def drive_file(file_id: str, access_token: str) -> bytes:
    """Download a Google Drive file by ID with a Bearer access token."""
    identifier = str(file_id).strip()
    token = str(access_token).strip()
    if not identifier:
        raise ValueError("Google Drive 'file_id' must not be empty.")
    if not token:
        raise ValueError("Google Drive 'access_token' must not be empty.")

    url = f"{DRIVE_API_BASE}/{urllib.parse.quote(identifier, safe='')}?alt=media"
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        method="GET",
    )
    try:
        return _read_limited(
            request, context=f"Google Drive download of file {identifier!r}"
        )
    except (ValueError, ConnectionError):
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _network_error(exc, f"Google Drive download of file {identifier!r}") from exc


def _quote_s3_path(value: str) -> str:
    """Percent-encode a path while preserving ``/`` separators."""
    return "/".join(urllib.parse.quote(segment, safe="") for segment in value.split("/"))


def s3_object(bucket: str, key: str, endpoint: str, access_key: str,
              secret_key: str, region: str = "us-east-1") -> bytes:
    """Download an S3 object using SigV4 signing (path-style addressing).

    ``endpoint`` must be an http(s) URL, e.g.
    ``https://s3.us-east-1.amazonaws.com`` or ``http://localhost:9000`` for
    MinIO.  A regional endpoint is recommended for AWS so the signature's host
    matches the host that receives the request.
    """
    bucket_name = str(bucket).strip().strip("/")
    object_key = str(key).strip().lstrip("/")
    access = str(access_key).strip()
    secret = str(secret_key)
    scope_region = str(region).strip() or "us-east-1"
    if not bucket_name:
        raise ValueError("S3 'bucket' must not be empty.")
    if not object_key:
        raise ValueError("S3 'key' must not be empty.")
    if not access:
        raise ValueError("S3 'access_key' must not be empty.")
    if not secret:
        raise ValueError("S3 'secret_key' must not be empty.")

    parsed = _validate_http_url(endpoint, "S3 endpoint")
    host = parsed.netloc.rsplit("@", 1)[-1].lower()
    prefix = parsed.path.rstrip("/")
    canonical_uri = (
        f"{prefix}/{urllib.parse.quote(bucket_name, safe='')}/{_quote_s3_path(object_key)}"
    )
    url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, canonical_uri, "", ""))

    now = dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(b"").hexdigest()
    scope = f"{date_stamp}/{scope_region}/s3/aws4_request"

    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join((
        "GET", canonical_uri, "", canonical_headers, signed_headers, payload_hash
    ))
    string_to_sign = "\n".join((
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ))

    signing_key = hmac.new(
        f"AWS4{secret}".encode("utf-8"), date_stamp.encode("utf-8"), hashlib.sha256
    ).digest()
    for component in (scope_region, "s3", "aws4_request"):
        signing_key = hmac.new(
            signing_key, component.encode("utf-8"), hashlib.sha256
        ).digest()
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    authorization = (
        f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": authorization,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )
    try:
        return _read_limited(
            request, context=f"S3 download of s3://{bucket_name}/{object_key}"
        )
    except (ValueError, ConnectionError):
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _network_error(exc, f"S3 download of s3://{bucket_name}/{object_key}") from exc


def dropbox_file(path: str, access_token: str) -> bytes:
    """Download a Dropbox file using the ``/2/files/download`` content API."""
    file_path = str(path).strip()
    token = str(access_token).strip()
    if not file_path:
        raise ValueError("Dropbox 'path' must not be empty.")
    if not token:
        raise ValueError("Dropbox 'access_token' must not be empty.")

    api_arg = json.dumps({"path": file_path}, ensure_ascii=False)
    request = urllib.request.Request(
        DROPBOX_DOWNLOAD_URL,
        data=b"",  # urllib uses POST whenever data is supplied
        headers={
            "Authorization": f"Bearer {token}",
            "Dropbox-API-Arg": api_arg,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        return _read_limited(request, context=f"Dropbox download of {file_path!r}")
    except (ValueError, ConnectionError):
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _network_error(exc, f"Dropbox download of {file_path!r}") from exc
