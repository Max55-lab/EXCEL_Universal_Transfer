"""Small stdlib CLI for the running Universal Importer app.

Configuration is entirely via environment variables:

``UI_URL``
    Base URL of the app (default ``http://127.0.0.1:5000``).  ``--url`` overrides
    it for a single invocation.
``UI_TOKEN``
    Optional ``ui_session`` cookie value (used when auth is enabled).
``ui_csrf``
    Optional CSRF token; sent as both ``X-CSRF-Token`` header and ``ui_csrf``
    cookie so the app's double-submit check passes.

Every command prints a single JSON document to stdout, including errors.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://127.0.0.1:5000"
TIMEOUT = 30


def _base_url(base: str | None = None) -> str:
    return (base or os.environ.get("UI_URL") or DEFAULT_URL).strip().rstrip("/")


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers: dict[str, str] = {
        "User-Agent": "uimport/1.0",
        "Accept": "application/json",
    }
    cookies: list[str] = []
    session = os.environ.get("UI_TOKEN", "").strip()
    csrf = os.environ.get("ui_csrf", "").strip()
    if session:
        cookies.append(f"ui_session={session}")
    if csrf:
        headers["X-CSRF-Token"] = csrf
        cookies.append(f"ui_csrf={csrf}")
    if cookies:
        headers["Cookie"] = "; ".join(cookies)
    if extra:
        headers.update(extra)
    return headers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decode(raw: bytes, status: int) -> tuple[Any, int]:
    if not raw:
        return {}, 0
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text), 0
    except json.JSONDecodeError:
        return {"status": status, "body": text[:4000]}, 0


def api_request(
    method: str,
    path: str,
    *,
    base: str | None = None,
    json_body: Any = None,
    raw_body: bytes | None = None,
    content_type: str | None = None,
) -> tuple[Any, int]:
    """Call ``UI_URL + path`` and return ``(parsed_json, exit_code)``."""
    url = _base_url(base) + path
    headers = _headers()
    data = raw_body
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    elif content_type and data is not None:
        headers["Content-Type"] = content_type

    request = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
        return _decode(raw, status)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except OSError:
            raw = b""
        parsed, _ = _decode(raw, exc.code)
        if not isinstance(parsed, dict):
            parsed = {"body": parsed}
        parsed.setdefault("status", exc.code)
        if "error" not in parsed:
            parsed["error"] = f"HTTP {exc.code}"
        return parsed, 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Never echo headers/cookies from the request in an error message.
        return {"error": f"{type(exc).__name__}: cannot reach {url}"}, 1


def _multipart(file_path: str | Path, fields: dict[str, Any]) -> tuple[bytes, str]:
    path = Path(file_path)
    if not path.is_file():
        raise ValueError(f"File not found: {path}")
    boundary = uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        if value is None or value == "":
            continue
        chunks.extend([
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"),
            f"{value}\r\n".encode("utf-8"),
        ])
    filename = path.name.replace('"', "").replace("\r", "").replace("\n", "")
    chunks.extend([
        f"--{boundary}\r\n".encode("ascii"),
        ('Content-Disposition: form-data; name="file"; filename="'
         + filename + '"\r\n').encode("utf-8"),
        b"Content-Type: application/octet-stream\r\n\r\n",
        path.read_bytes(),
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ])
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="uimport", description="Universal Importer CLI (prints JSON)"
    )
    parser.add_argument("--url", help=f"App base URL (default: ${{UI_URL}} or {DEFAULT_URL})")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("health", help="GET /api/health")

    upload = commands.add_parser("upload", help="Upload a file and create a job")
    upload.add_argument("file")
    upload.add_argument("--target", type=int, help="Target id")
    upload.add_argument("--template", type=int, help="Template id")
    upload.add_argument("--sheet", help="Sheet name for XLSX")
    upload.add_argument("--dedupe-key", help="JSON list of dedupe field names")
    upload.add_argument("--dry-run", action="store_true", help="Mark the job as dry-run")

    for name in ("analyze", "execute", "status", "report"):
        sub = commands.add_parser(name, help=f"{name} a job")
        sub.add_argument("job", type=int, help="Job id")

    queue = commands.add_parser("queue", help="Enqueue background work")
    queue.add_argument("kind", help="Queue handler name (analyze, execute, email, cloud, ...)")
    queue.add_argument("--payload", default="{}", help="JSON object payload")

    commands.add_parser("backup", help="Export configuration, jobs and queue as JSON")
    return parser


def _report(job: int, base: str | None) -> tuple[Any, int]:
    """Prefer a dedicated report endpoint; fall back to the job API."""
    data, code = api_request("GET", f"/api/report/{job}", base=base)
    if code == 0 and isinstance(data, dict) and "body" not in data:
        return data, 0
    data, code = api_request("GET", f"/api/jobs/{job}", base=base)
    if code != 0:
        return data, code
    job_data = data.get("job") or {}
    return {
        "job_id": job,
        "status": job_data.get("status"),
        "source_filename": job_data.get("source_filename"),
        "summary": job_data.get("summary") or {},
        "rows": data.get("rows") or [],
        "logs": data.get("logs") or [],
    }, 0


def _backup(base: str | None) -> tuple[Any, int]:
    data, code = api_request("GET", "/api/backup", base=base)
    if code == 0 and isinstance(data, dict) and "body" not in data:
        return data, 0
    snapshot: dict[str, Any] = {"generated_at": _now()}
    failures = 0
    for key, path in (
        ("config", "/api/config"), ("jobs", "/api/jobs"), ("queue", "/api/queue"),
    ):
        part, result_code = api_request("GET", path, base=base)
        snapshot[key] = part
        failures += int(result_code != 0)
    return snapshot, 1 if failures == 3 else 0


def run(args: argparse.Namespace) -> tuple[Any, int]:
    base = args.url
    command = args.command
    if command == "health":
        return api_request("GET", "/api/health", base=base)
    if command == "upload":
        dedupe = None
        if args.dedupe_key:
            try:
                dedupe = json.dumps(json.loads(args.dedupe_key))
            except json.JSONDecodeError as exc:
                return {"error": f"--dedupe-key is not valid JSON: {exc}"}, 1
        body, content_type = _multipart(args.file, {
            "target_id": args.target, "template_id": args.template,
            "sheet": args.sheet, "dedupe_key": dedupe,
            "dry_run": "1" if args.dry_run else None,
        })
        return api_request(
            "POST", "/api/upload", base=base,
            raw_body=body, content_type=content_type,
        )
    if command == "analyze":
        return api_request("POST", f"/api/jobs/{args.job}/analyze", base=base, json_body={})
    if command == "execute":
        return api_request("POST", f"/api/jobs/{args.job}/execute", base=base, json_body={})
    if command == "status":
        return api_request("GET", f"/api/jobs/{args.job}", base=base)
    if command == "report":
        return _report(args.job, base)
    if command == "queue":
        try:
            payload = json.loads(args.payload)
        except json.JSONDecodeError as exc:
            return {"error": f"--payload is not valid JSON: {exc}"}, 1
        if not isinstance(payload, dict):
            return {"error": "--payload must be a JSON object"}, 1
        return api_request(
            "POST", "/api/queue", base=base,
            json_body={"kind": args.kind, "payload": payload},
        )
    if command == "backup":
        return _backup(base)
    return {"error": f"Unknown command: {command}"}, 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result, code = run(args)
    except ValueError as exc:
        result, code = {"error": str(exc)}, 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    sys.exit(main())
