"""Registry of domain-agnostic source and target connectors.

Every adapter has the same shape:

* sources: ``(config: dict) -> list[dict]``
* targets: ``(config: dict, rows: list[dict]) -> dict``

HTTP uses only the standard library.  All remote URLs are checked with
``services.security.is_safe_target_url`` before a request is made (and again
after redirects).  Optional drivers (psycopg, PyMySQL, paramiko) are imported
lazily and their absence produces an actionable ``ValueError``.  Secrets are
never printed, logged or included verbatim in error messages.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable

from services import cloud_ingest
from services.security import assert_safe_url_resolved, is_safe_target_url
from services.streaming_import import iter_table_rows

USER_AGENT = "Universal-Importer/1.0"
MAX_PAYLOAD_BYTES = 256 * 1024
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SALESFORCE_OBJECT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_RETRYABLE = frozenset({429, 500, 502, 503, 504})

SourceHandler = Callable[[dict[str, Any]], list[dict[str, Any]]]
TargetHandler = Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]


# ---------------------------------------------------------------------------
# Shared validation / sanitising helpers
# ---------------------------------------------------------------------------

def _config(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError("Connector config must be a dict.")
    return dict(config)


def _rows(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Connector rows must be a list of dicts.")
    return rows


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _validate_url(url: Any, label: str = "URL") -> str:
    """Reject unsafe (including private/loopback) HTTP(S) URLs."""
    candidate = _text(url)
    safe, reason = is_safe_target_url(candidate)
    if not safe:
        raise ValueError(f"Unsafe {label}: {reason}")
    return candidate


def _secret_values(config: dict[str, Any]) -> list[str]:
    keys = (
        "token", "api_key", "access_token", "secret", "secret_key", "password",
        "private_key", "client_secret", "dsn", "connection_string", "api_key_value",
    )
    return [_text(config.get(key)) for key in keys if _text(config.get(key))]


def _redact(message: str, config: dict[str, Any]) -> str:
    """Remove credential material from an exception message."""
    result = str(message)
    for secret in _secret_values(config):
        result = result.replace(secret, "***")
    # Bearer tokens may come from a header supplied by the caller.
    result = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1***", result)
    return result[:300]


def _error(exc: Exception, config: dict[str, Any], *, context: str) -> ConnectionError:
    detail = _redact(str(exc), config)
    return ConnectionError(f"{context}: {type(exc).__name__}: {detail}")


def _identifier(value: Any, label: str) -> str:
    name = _text(value)
    if not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"Invalid {label} identifier: {name!r}")
    return name


def _batch_size(value: Any, *, default: int, maximum: int | None = None) -> int:
    try:
        size = int(value if value is not None else default)
    except (TypeError, ValueError) as exc:
        raise ValueError("batch_size must be a positive integer") from exc
    if size < 1:
        raise ValueError("batch_size must be a positive integer")
    if maximum is not None:
        size = min(size, maximum)
    return size


def _batches(rows: list[dict[str, Any]], size: int):
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _retry_delay(config: dict[str, Any], attempt: int, retry_after: str = "") -> float:
    if retry_after.strip().isdigit():
        return min(float(retry_after.strip()), 5.0)
    base = max(0.0, float(config.get("retry_base", 0.25)))
    cap = max(base, float(config.get("retry_max", 2.0)))
    return min(cap, base * (2 ** attempt))


def _token(config: dict[str, Any]) -> str:
    for key in ("token", "api_key", "access_token"):
        value = _text(config.get(key))
        if value:
            return value
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(newurl, code, f"Redirect blocked ({code})", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _http_open(request: urllib.request.Request, timeout: int = 20):
    """Single HTTP entry point; no redirects are ever followed."""
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


def _request(
    url: str,
    config: dict[str, Any],
    *,
    method: str = "GET",
    payload: Any = None,
    label: str = "API",
    expect: str = "json",
    timeout: int = 20,
) -> tuple[Any, int]:
    """One HTTP request with URL checks, Bearer auth and 429/5xx backoff."""
    request_url = _validate_url(url, f"{label} URL")
    allow_private = bool(config.get("allow_private_url"))
    assert_safe_url_resolved(request_url, allow_private=allow_private)
    headers: dict[str, str] = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    token = _token(config)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    extra = config.get("headers")
    if isinstance(extra, dict):
        for key, value in extra.items():
            headers[str(key)] = str(value)

    data: bytes | None = None
    if payload is not None:
        data = json.dumps(_jsonable(payload), ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(request_url, data=data, headers=headers, method=method)

    attempts = max(1, min(int(config.get("retries", 3)), 5))
    for attempt in range(attempts):
        try:
            with _http_open(request, timeout=timeout) as response:
                geturl = getattr(response, "geturl", None)
                final_url = geturl() if callable(geturl) else request_url
                if final_url:
                    _validate_url(final_url, f"{label} redirect")
                    assert_safe_url_resolved(final_url, allow_private=allow_private)
                raw = response.read()
                status = int(getattr(response, "status", 200) or 200)
        except urllib.error.HTTPError as exc:
            retry_after = ""
            try:
                retry_after = str(exc.headers.get("Retry-After") or "")
            except Exception:
                pass
            if exc.code in _RETRYABLE and attempt + 1 < attempts:
                time.sleep(_retry_delay(config, attempt, retry_after))
                continue
            if 300 <= int(getattr(exc, "code", 0) or 0) < 400:
                raise ConnectionError(f"{label} failed: redirect blocked (HTTP {exc.code})") from None
            raise ConnectionError(f"{label} failed: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt + 1 < attempts:
                time.sleep(_retry_delay(config, attempt))
                continue
            raise _error(exc, config, context=f"{label} request failed") from None
        break

    if expect == "bytes":
        raw_bytes = raw if isinstance(raw, bytes) else str(raw).encode("utf-8")
        if len(raw_bytes) > cloud_ingest.MAX_DOWNLOAD_BYTES:
            raise ValueError(f"{label} response exceeds the 50 MB download limit.")
        return raw_bytes, status
    if not raw:
        return {}, status
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} returned invalid JSON.") from exc
    return parsed, status


def _parse_rows(content: bytes, filename: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    filename = _text(config.get("filename")) or _text(filename) or "source.csv"
    sheet = _text(config.get("sheet")) or None
    rows: list[dict[str, Any]] = []
    for batch in iter_table_rows(
        io.BytesIO(content), filename, sheet=sheet,
        batch_size=_batch_size(config.get("batch_size", 1000), default=1000),
    ):
        rows.extend(batch)
    return rows


# ---------------------------------------------------------------------------
# SQL targets (parameterised INSERT / upsert)
# ---------------------------------------------------------------------------

def _sql_fields(config: dict[str, Any], rows: list[dict[str, Any]]) -> list[str]:
    explicit = config.get("columns")
    if explicit is not None:
        if not isinstance(explicit, (list, tuple)) or not explicit:
            raise ValueError("SQL target 'columns' must be a non-empty list of identifiers.")
        return [_identifier(item, "column") for item in explicit]
    fields: list[str] = []
    for row in rows:
        for key in row:
            name = str(key)
            if name not in fields:
                fields.append(_identifier(name, "column"))
    if not fields:
        raise ValueError("SQL target needs 'columns' or rows with at least one column.")
    return fields


def _sql_value(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(_jsonable(value), ensure_ascii=False)
    if isinstance(value, bool):
        return int(value)
    return value


def _upsert_config(config: dict[str, Any]) -> tuple[bool, list[str]]:
    enabled = bool(config.get("upsert")) or _text(config.get("mode")).lower() in ("upsert", "update")
    raw = config.get("conflict_columns", config.get("unique_key", []))
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("SQL target 'conflict_columns' must be a list of column names.")
    return enabled, [_identifier(item, "conflict column") for item in raw]


def _postgres_write(config: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    table = _identifier(config.get("table"), "table")
    if not rows:
        return {"written": 0, "table": table, "upsert": False, "driver": "postgres"}
    fields = _sql_fields(config, rows)
    upsert, conflict = _upsert_config(config)
    if upsert and not conflict:
        raise ValueError("Postgres upsert requires 'conflict_columns' (unique/PK columns).")
    columns_sql = ", ".join(f'"{name}"' for name in fields)
    params_sql = ", ".join("%s" for _ in fields)
    sql = f"INSERT INTO {table} ({columns_sql}) VALUES ({params_sql})"
    if upsert:
        conflict_sql = ", ".join(f'"{name}"' for name in conflict)
        updates = [name for name in fields if name not in conflict]
        if updates:
            assignments = ", ".join(f'"{name}" = EXCLUDED."{name}"' for name in updates)
            sql += f" ON CONFLICT ({conflict_sql}) DO UPDATE SET {assignments}"
        else:
            sql += f" ON CONFLICT ({conflict_sql}) DO NOTHING"
    values = [tuple(_sql_value(row.get(name)) for name in fields) for row in rows]

    try:
        import psycopg
    except ImportError as exc:
        raise ValueError('Postgres target requires psycopg: pip install "psycopg[binary]"') from exc

    dsn = _text(config.get("dsn") or config.get("connection_string"))
    kwargs: dict[str, Any] = {}
    if not dsn:
        host = _text(config.get("host"))
        database = _text(config.get("database") or config.get("dbname"))
        if not host or not database:
            raise ValueError("Postgres target requires 'dsn' or both 'host' and 'database'.")
        kwargs = {
            "host": host, "dbname": database, "user": _text(config.get("user")),
            "password": _text(config.get("password")),
            "port": int(config.get("port", 5432)),
        }
    try:
        with psycopg.connect(dsn, **kwargs) as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, values)
    except Exception as exc:
        raise _error(exc, config, context="Postgres write failed") from None
    return {"written": len(rows), "table": table, "upsert": upsert, "driver": "postgres"}


def _mysql_write(config: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    table = _identifier(config.get("table"), "table")
    if not rows:
        return {"written": 0, "table": table, "upsert": False, "driver": "mysql"}
    fields = _sql_fields(config, rows)
    upsert, conflict = _upsert_config(config)
    columns_sql = ", ".join(f"`{name}`" for name in fields)
    params_sql = ", ".join("%s" for _ in fields)
    sql = f"INSERT INTO `{table}` ({columns_sql}) VALUES ({params_sql})"
    if upsert:
        updates = [name for name in fields if name not in conflict]
        if updates:
            assignments = ", ".join(f"`{name}` = VALUES(`{name}`)" for name in updates)
            sql += f" ON DUPLICATE KEY UPDATE {assignments}"
    values = [tuple(_sql_value(row.get(name)) for name in fields) for row in rows]

    try:
        import pymysql
    except ImportError as exc:
        raise ValueError("MySQL target requires PyMySQL: pip install pymysql") from exc

    kwargs: dict[str, Any] = {
        "host": _text(config.get("host")),
        "port": int(config.get("port", 3306)),
        "user": _text(config.get("user")),
        "password": _text(config.get("password")),
        "database": _text(config.get("database") or config.get("dbname")),
        "charset": _text(config.get("charset")) or "utf8mb4",
    }
    if not kwargs["host"] or not kwargs["database"]:
        raise ValueError("MySQL target requires 'host' and 'database'.")
    try:
        with pymysql.connect(**kwargs) as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, values)
    except Exception as exc:
        raise _error(exc, config, context="MySQL write failed") from None
    return {"written": len(rows), "table": table, "upsert": upsert, "driver": "mysql"}


# ---------------------------------------------------------------------------
# REST targets
# ---------------------------------------------------------------------------

def _rest_write(config: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    url = _validate_url(config.get("url") or config.get("target_url"), "REST target")
    # A Bearer token is optional for generic REST targets.
    size = _batch_size(config.get("batch_size", len(rows) or 1), default=len(rows) or 1)
    envelope = str(config.get("envelope", "records")).lower()
    statuses: list[int] = []
    for batch in _batches(rows, size):
        body: Any = {"records": batch} if envelope == "records" else batch
        _, status = _request(
            url, config, method=str(config.get("method") or "POST").upper(),
            payload=body, label="REST target",
            timeout=int(config.get("timeout", 20)),
        )
        statuses.append(status)
    return {"written": len(rows), "batches": len(statuses), "statuses": statuses}


def _airtable_write(config: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    base = _text(config.get("base_id") or config.get("base"))
    table = _text(config.get("table"))
    if not base or not table:
        raise ValueError("Airtable target requires 'base_id' and 'table'.")
    if not _text(config.get("api_key")):
        raise ValueError("Airtable target requires 'api_key' (personal access token).")
    api_base = _text(config.get("api_base") or "https://api.airtable.com/v0").rstrip("/")
    url = _validate_url(
        f"{api_base}/{urllib.parse.quote(base, safe='')}/{urllib.parse.quote(table, safe='')}",
        "Airtable",
    )
    size = _batch_size(config.get("batch_size", 10), default=10, maximum=10)
    ids: list[str] = []
    batches = 0
    for batch in _batches(rows, size) if rows else []:
        payload = {"records": [{"fields": _jsonable(row)} for row in batch]}
        response, _ = _request(url, config, method="POST", payload=payload, label="Airtable")
        records = response.get("records", []) if isinstance(response, dict) else []
        ids.extend(str(record.get("id")) for record in records if isinstance(record, dict))
        batches += 1
    return {"written": len(rows), "batches": batches, "ids": ids}


def _notion_write(config: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    database_id = _text(config.get("database_id"))
    if not database_id:
        raise ValueError("Notion target requires 'database_id'.")
    if not _text(config.get("api_key") or config.get("token")):
        raise ValueError("Notion target requires 'api_key' (integration token).")
    api_base = _text(config.get("api_base") or "https://api.notion.com/v1").rstrip("/")
    url = _validate_url(f"{api_base}/pages", "Notion")
    runtime_cfg = dict(config)
    headers = dict(runtime_cfg.get("headers") or {}) if isinstance(runtime_cfg.get("headers"), dict) else {}
    headers.setdefault("Notion-Version", _text(config.get("notion_version")) or "2022-06-28")
    runtime_cfg["headers"] = headers
    title_property = _text(config.get("title_property")) or "Name"
    size = _batch_size(config.get("batch_size", 1), default=1)
    created: list[str] = []
    batches = 0
    for batch in _batches(rows, size) if rows else []:
        for row in batch:
            properties = _notion_properties(row, title_property)
            response, _ = _request(
                url, runtime_cfg, method="POST",
                payload={"parent": {"database_id": database_id}, "properties": properties},
                label="Notion",
            )
            if isinstance(response, dict) and response.get("id"):
                created.append(str(response["id"]))
        batches += 1
    return {"written": len(rows), "batches": batches, "ids": created}


def _notion_properties(row: dict[str, Any], title_property: str) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for key, value in row.items():
        name = str(key)
        text = "" if value is None else str(value)
        if name == title_property:
            properties[name] = {"title": [{"text": {"content": text[:2000]}}]}
        elif isinstance(value, bool):
            properties[name] = {"checkbox": value}
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            properties[name] = {"number": value}
        else:
            properties[name] = {"rich_text": [{"text": {"content": text[:2000]}}]}
    if title_property not in properties:
        properties[title_property] = {"title": [{"text": {"content": ""}}]}
    return properties


def _salesforce_write(config: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    instance = _text(config.get("instance_url") or config.get("url"))
    object_name = _text(config.get("object") or config.get("sobject"))
    if not instance:
        raise ValueError("Salesforce target requires 'instance_url'.")
    if not _SALESFORCE_OBJECT_RE.fullmatch(object_name):
        raise ValueError("Salesforce target requires a valid 'object' name (e.g. Account).")
    if not _text(config.get("access_token") or config.get("token")):
        raise ValueError("Salesforce target requires 'access_token'.")
    version = _text(config.get("api_version")) or "v59.0"
    url = _validate_url(
        f"{instance.rstrip('/')}/services/data/{urllib.parse.quote(version, safe='.')}/composite/sobjects",
        "Salesforce",
    )
    size = _batch_size(config.get("batch_size", 200), default=200, maximum=200)
    ids: list[str] = []
    failed = 0
    batches = 0
    for batch in _batches(rows, size) if rows else []:
        payload = {
            "allOrNone": bool(config.get("all_or_none", True)),
            "records": [{"attributes": {"type": object_name}, **_jsonable(row)} for row in batch],
        }
        response, _ = _request(url, config, method="POST", payload=payload, label="Salesforce")
        items = response if isinstance(response, list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("success") and item.get("id"):
                ids.append(str(item["id"]))
            else:
                failed += 1
        batches += 1
    return {"written": len(ids), "failed": failed, "batches": batches, "ids": ids}


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

def _rest_fetch(config: dict[str, Any]) -> list[dict[str, Any]]:
    base = _validate_url(config.get("url") or config.get("endpoint"), "REST source")
    params = config.get("params")
    if isinstance(params, dict) and params:
        query = urllib.parse.urlencode({str(k): str(v) for k, v in params.items()})
        url = base + ("&" if "?" in base else "?") + query
    else:
        url = base
    response, _ = _request(
        url, config, method=str(config.get("method") or "GET").upper(),
        label="REST source", timeout=int(config.get("timeout", 20)),
    )
    rows_path = _text(config.get("rows_path"))
    for part in rows_path.split(".") if rows_path else []:
        if isinstance(response, dict):
            response = response.get(part)
        else:
            response = None
    if response is None:
        return []
    if isinstance(response, dict):
        response = [response]
    if not isinstance(response, list):
        raise ValueError("REST source must return a JSON list (or an object at 'rows_path').")
    limit = int(config.get("limit", 0) or 0)
    rows = []
    for item in response[:limit] if limit > 0 else response:
        if isinstance(item, dict):
            rows.append(_jsonable(item))
        else:
            rows.append({"value": _jsonable(item)})
    return rows


def _graph_fetch(config: dict[str, Any]) -> list[dict[str, Any]]:
    """SharePoint / OneDrive file via a Microsoft Graph ``/content`` URL."""
    url = _validate_url(config.get("url") or config.get("graph_url"), "Microsoft Graph")
    if not _token(config):
        raise ValueError("Microsoft Graph source requires 'access_token'.")
    content, _ = _request(url, config, label="Microsoft Graph", expect="bytes")
    default_name = urllib.parse.unquote(urllib.parse.urlsplit(url).path).rsplit("/", 1)[-1]
    default_name = default_name.replace(":", "") or "graph_import.csv"
    return _parse_rows(content, default_name, config)


def _sftp_fetch(config: dict[str, Any]) -> list[dict[str, Any]]:
    """SFTP source; host/port are validated directly (SFTP has no HTTP URL)."""
    try:
        import paramiko
    except ImportError as exc:
        raise ValueError("SFTP source requires paramiko: pip install paramiko") from exc
    host = _text(config.get("host"))
    remote_path = _text(config.get("remote_path") or config.get("path"))
    username = _text(config.get("username") or config.get("user"))
    if not host:
        raise ValueError("SFTP source requires 'host'.")
    if not remote_path:
        raise ValueError("SFTP source requires 'remote_path'.")
    if not username:
        raise ValueError("SFTP source requires 'username'.")
    port = int(config.get("port", 22))
    password = _text(config.get("password"))
    key_file = _text(config.get("key_filename") or config.get("private_key_path"))
    if not password and not key_file:
        raise ValueError("SFTP source requires 'password' or 'key_filename'.")

    transport = None
    sftp = None
    try:
        transport = paramiko.Transport((host, port))
        pkey = None
        if key_file:
            pkey = paramiko.RSAKey.from_private_key_file(key_file, password=password or None)
        transport.connect(username=username, password=password or None, pkey=pkey)
        sftp = paramiko.SFTPClient.from_transport(transport)
        buffer = io.BytesIO()
        sftp.getfo(remote_path, buffer)
        return _parse_rows(buffer.getvalue(), remote_path, config)
    except Exception as exc:
        raise _error(exc, config, context="SFTP source failed") from None
    finally:
        for closeable in (sftp, transport):
            close = getattr(closeable, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


def _aws_authorization(
    method: str, url: str, body: bytes, config: dict[str, Any],
    *, service: str, region: str, content_type: str = "",
) -> dict[str, str]:
    """Minimal AWS Signature V4 headers (stdlib only)."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    now = dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    canonical_headers = f"host:{host}\n"
    signed_headers = "host"
    if content_type:
        canonical_headers += f"content-type:{content_type}\n"
        signed_headers += ";content-type"
    canonical_headers += f"x-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
    signed_headers += ";x-amz-content-sha256;x-amz-date"
    canonical_uri = parsed.path or "/"
    canonical_request = "\n".join((
        method, canonical_uri, parsed.query, canonical_headers, signed_headers, payload_hash,
    ))
    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join((
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ))
    signing_key = hmac.new(
        f"AWS4{_text(config.get('secret_key'))}".encode("utf-8"),
        date_stamp.encode("utf-8"), hashlib.sha256,
    ).digest()
    for part in (region, service, "aws4_request"):
        signing_key = hmac.new(signing_key, part.encode("utf-8"), hashlib.sha256).digest()
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={_text(config.get('access_key'))}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _sqs_receive(config: dict[str, Any]) -> list[str]:
    """Poll an SQS queue with SigV4 and return raw message bodies."""
    queue_url = _validate_url(config.get("queue_url") or config.get("sqs_url"), "SQS queue")
    parsed = urllib.parse.urlsplit(queue_url)
    region = _text(config.get("region")) or ""
    if not region:
        match = re.match(r"sqs\.([a-z0-9-]+)\.", parsed.hostname or "")
        region = match.group(1) if match else "us-east-1"
    endpoint = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    form = {
        "Action": "ReceiveMessage", "Version": "2012-11-05",
        "MaxNumberOfMessages": str(min(max(int(config.get("max_messages", 10)), 1), 10)),
        "WaitTimeSeconds": str(min(max(int(config.get("wait_seconds", 0)), 0), 20)),
    }
    body = urllib.parse.urlencode(form).encode("utf-8")
    content_type = "application/x-www-form-urlencoded; charset=utf-8"
    headers = _aws_authorization(
        "POST", endpoint, body, config, service="sqs", region=region,
        content_type=content_type,
    )
    headers["User-Agent"] = USER_AGENT
    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=int(config.get("timeout", 20))) as response:
            geturl = getattr(response, "geturl", None)
            if callable(geturl) and geturl():
                _validate_url(geturl(), "SQS redirect")
            xml_body = response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _error(exc, config, context="SQS receive failed") from None
    try:
        root = ET.fromstring(xml_body)
    except ET.ParseError as exc:
        raise ValueError("SQS returned invalid XML.") from exc
    return [
        (node.text or "") for node in root.iter()
        if node.tag.rsplit("}", 1)[-1] == "Body"
    ]


def _event_targets(message: Any) -> list[tuple[str, str]]:
    """Extract (bucket, key) from an S3 event, a raw dict or a JSON string."""
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except json.JSONDecodeError as exc:
            raise ValueError("SQS message body is not valid JSON.") from exc
    if not isinstance(message, dict):
        raise ValueError("SQS message body must be a JSON object.")
    targets: list[tuple[str, str]] = []
    records = message.get("Records")
    if isinstance(records, list):
        for record in records:
            bucket = (((record or {}).get("s3") or {}).get("bucket") or {}).get("name")
            key = (((record or {}).get("s3") or {}).get("object") or {}).get("key")
            if bucket and key:
                targets.append((str(bucket), urllib.parse.unquote_plus(str(key))))
    if not targets and message.get("bucket") and message.get("key"):
        targets.append((str(message["bucket"]), urllib.parse.unquote_plus(str(message["key"]))))
    if not targets:
        raise ValueError("SQS message has no S3 object reference (Records[].s3 or bucket/key).")
    return targets


def _s3_event_fetch(config: dict[str, Any]) -> list[dict[str, Any]]:
    """S3 event source: SQS bodies point at objects downloaded via cloud_ingest."""
    endpoint = _validate_url(
        config.get("endpoint") or "https://s3.us-east-1.amazonaws.com", "S3 endpoint"
    )
    explicit = config.get("messages", config.get("message_body"))
    if explicit is None and config.get("queue_url"):
        messages = _sqs_receive(config)
    elif explicit is None:
        raise ValueError("S3 event source requires 'queue_url' or 'messages'/'message_body'.")
    elif isinstance(explicit, (str, dict)):
        messages = [explicit]
    elif isinstance(explicit, list):
        messages = explicit
    else:
        raise ValueError("S3 event 'messages' must be a string, object or list.")

    access_key = _text(config.get("access_key"))
    secret_key = _text(config.get("secret_key"))
    if not access_key or not secret_key:
        raise ValueError("S3 event source requires 'access_key' and 'secret_key'.")
    region = _text(config.get("region")) or "us-east-1"
    rows: list[dict[str, Any]] = []
    for message in messages:
        for bucket, key in _event_targets(message):
            content = cloud_ingest.s3_object(
                bucket, key, endpoint, access_key, secret_key, region
            )
            rows.extend(_parse_rows(content, key, config))
    return rows


# ---------------------------------------------------------------------------
# Public registry API
# ---------------------------------------------------------------------------

SOURCE_HANDLERS: dict[str, SourceHandler] = {
    "sharepoint": _graph_fetch,
    "onedrive": _graph_fetch,
    "graph": _graph_fetch,
    "sftp": _sftp_fetch,
    "rest": _rest_fetch,
    "rest_api": _rest_fetch,
    "api_poll": _rest_fetch,
    "s3_event": _s3_event_fetch,
    "sqs_s3": _s3_event_fetch,
}

TARGET_HANDLERS: dict[str, TargetHandler] = {
    "postgres": _postgres_write,
    "postgresql": _postgres_write,
    "mysql": _mysql_write,
    "airtable": _airtable_write,
    "notion": _notion_write,
    "salesforce": _salesforce_write,
    "api": _rest_write,
    "webhook": _rest_write,
    "rest": _rest_write,
}


def fetch_rows(kind: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch rows from a registered source kind."""
    name = _text(kind).lower()
    handler = SOURCE_HANDLERS.get(name)
    if handler is None:
        raise ValueError(f"Unknown source kind {kind!r}; available: {', '.join(sorted(SOURCE_HANDLERS))}")
    rows = handler(_config(config))
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"Source {name!r} did not return a list of dicts.")
    return rows


def write_rows(kind: str, config: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Write rows to a registered target kind."""
    name = _text(kind).lower()
    handler = TARGET_HANDLERS.get(name)
    if handler is None:
        raise ValueError(f"Unknown target kind {kind!r}; available: {', '.join(sorted(TARGET_HANDLERS))}")
    result = handler(_config(config), _rows(rows))
    if not isinstance(result, dict):
        raise ValueError(f"Target {name!r} did not return a result dict.")
    return result
