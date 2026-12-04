"""
Univerzalni import aplikacije — Flask backend.

Tok (tvoja skica + ono što je falilo):
  PDF/Excel/CSV -> auto-read + auto-format -> AI/Translation layer -> Review (human-in-the-loop)
            -> Execution (demo forma / API / browser ekstenzija) -> Audit + izvoz

Pokretanje:  python app.py      (ili run.bat)
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flask import (
    Flask, g, has_request_context, jsonify, redirect, render_template, request,
    send_file, send_from_directory, session,
)
from openpyxl import load_workbook

from services import desktop_agent
from services import driver_undo
from services.ai_service import (
    FREE_MODELS, answer_question, auto_approve, generate_plan, get_model_health, provider_status,
)
from services.document_ai import analyze_document, rules_to_text
from services.validation import validate_payload, validate_rows
from services.email_ingest import fetch_attachments, test_connection as email_test_connection
from services.cloud_ingest import drive_file, dropbox_file, fetch_url, s3_object
from services.watch_service import Watcher
from services.security import RateLimiter, audit_hash, is_safe_target_url, verify_chain
from services.google_sheets import (
    append_rows as sheets_append_rows,
    access_token as sheets_access_token,
    clear_range as sheets_clear_range,
    delete_spreadsheet as sheets_delete_spreadsheet,
    read_header as sheets_read_header,
    read_rows as sheets_read_rows,
    spreadsheet_id_from,
    test_connector as sheets_test_connector,
    upsert_rows as sheets_upsert_rows,
    write_document as sheets_write_document,
)
from services.pdf_import import parse_pdf
from services.export_formats import (
    FORMATS as EXPORT_FORMATS, columns_from_rows, export_bytes,
)
from services.job_queue import JobQueue
from services.streaming_import import iter_table_rows
from services.conflict import describe as conflict_description, is_upsert, merge_payload
from services.db_backend import (
    connect as db_connect, init_schema, migrate_add_column,
)
from services import auth_provider as oidc
from services import mfa as mfa_service
from services import notifications as notify_service
from services import observability as telemetry
from services import outbound_webhook
from services import prompt_registry
from services import workflow_adapters
from services import tenants as tenant_service
from services import google_oauth
from services import google_sheets
from services import inbound_auth
from services.ai_eval import compare_providers, golden_case
from services.backup import create_backup, list_backups
from services.cost_tracker import (
    estimate_tokens, record_usage, usage_for_job, usage_summary,
)
from services.integration_connectors import (
    SOURCE_HANDLERS, TARGET_HANDLERS, fetch_rows, write_rows,
)
from services.malware_scan import scan_bytes
from services.pii import erase_subject, purge_job_data, retention_cutoff, tag_pii
from services.restore import restore_from
from services.security import assert_safe_url_resolved
from services.prompt_registry import seed_from_file as seed_prompt

# Windows konzola defaultno koristi cp1252 — osiguraj UTF-8 ispis hrvatskih znakova.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "universal_importer.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
app.config["SECRET_KEY"] = os.environ.get("UI_SECRET_KEY") or secrets.token_hex(32)
# Struktuirano logiranje postavlja se u start_background_workers() / wsgi.main().
# Import modula namjerno ne dira event logger (pytest i drugi alati mogu imati
# vlastite handlere, a dvostruka inicijalizacija bi ih prebrisala).
# Sigurni zadani režim: prijava je UKLJUČENA ako nije izričito isključena.
# Za lokalni demo / testove postavi UI_AUTH_ENABLED=0.
AUTH_ENABLED = os.environ.get("UI_AUTH_ENABLED", "1") == "1"
INCOMING_SECRET = os.environ.get("UI_INCOMING_SECRET", "").strip()
INCOMING_ALLOW_UNSIGNED = os.environ.get("UI_INCOMING_ALLOW_UNSIGNED", "0") == "1"
INCOMING_TOLERANCE = int(os.environ.get("UI_INCOMING_TOLERANCE", "300") or 300)
_INCOMING_REPLAY = inbound_auth.ReplayCache()
_LOCK = threading.Lock()
_AUDIT_LOCK = threading.Lock()
_RATE = RateLimiter()
_WATCHER: Watcher | None = None
_SCHEDULER_STOP = threading.Event()
_QUEUE: JobQueue | None = None
_WEBHOOK_ACTIVE = False


def _rate_limited(key: str, limit: int = 120, window: int = 60):
    """Vraća JSON odgovor ako je zahtjev prespor, inače None."""
    allowed, remaining = _RATE.allow(key, limit, window)
    if allowed:
        return None
    return jsonify({"error": "Previše zahtjeva. Pokušaj ponovno za nekoliko sekundi."}), 429


# ---------------------------------------------------------------------------
# Baza
# ---------------------------------------------------------------------------

def db():
    """Konekcija na bazu. SQLite je zadan; `DATABASE_URL` može izabrati Postgres."""
    return db_connect()


telemetry.set_db_factory(db)
notify_service.set_db_factory(db)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rehash_audit_chain(conn) -> None:
    """Rekonstruira lanac hashova (migracija i GDPR brisanje mijenjaju detalje)."""
    logs = conn.execute(
        "SELECT id, import_job_id, row_id, event, detail, created_at FROM audit_logs ORDER BY id"
    ).fetchall()
    previous = ""
    for log in logs:
        try:
            old_detail = json.loads(log["detail"]) if log["detail"] else None
        except (ValueError, TypeError):
            old_detail = log["detail"]
        payload = {
            "import_job_id": log["import_job_id"], "row_id": log["row_id"],
            "event": log["event"], "detail": old_detail,
            "created_at": log["created_at"],
        }
        digest = audit_hash(previous, payload)
        conn.execute("UPDATE audit_logs SET prev_hash = ?, hash = ? WHERE id = ?",
                     (previous, digest, log["id"]))
        previous = digest
    conn.execute(
        """INSERT INTO ai_settings (key, value) VALUES ('__audit_hash_version', '3')
           ON CONFLICT(key) DO UPDATE SET value = '3'"""
    )


SCHEMA = """
CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    driver TEXT NOT NULL DEFAULT 'demo_form',
    target_url TEXT,
    encrypted_api_key TEXT,
    target_schema_json TEXT NOT NULL DEFAULT '[]',
    target_config_json TEXT NOT NULL DEFAULT '{}',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    rules_text TEXT,
    extra_instructions TEXT,
    column_aliases_json TEXT NOT NULL DEFAULT '{}',
    ai_provider TEXT NOT NULL DEFAULT 'local',
    ai_model TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS import_jobs (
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
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    cancel_requested_at TEXT,
    cancel_reason TEXT,
    timeout_seconds INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS import_job_rows (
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
    UNIQUE(import_job_id, source_row_number)
);
CREATE TABLE IF NOT EXISTS extension_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT UNIQUE NOT NULL,
    last_seen_at TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_job_id INTEGER,
    row_id INTEGER,
    event TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_form_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    values_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS mapping_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL,
    source_key TEXT NOT NULL,
    source_value TEXT NOT NULL,
    target_field TEXT NOT NULL,
    hits INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(target_id, source_key, source_value, target_field)
);
CREATE TABLE IF NOT EXISTS job_snapshots (
    job_id INTEGER PRIMARY KEY,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watch_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 0,
    folder TEXT NOT NULL DEFAULT '',
    interval_sec INTEGER NOT NULL DEFAULT 10,
    extensions_json TEXT NOT NULL DEFAULT '[\".xlsx\",\".xls\",\".csv\",\".tsv\",\".pdf\",\".txt\"]',
    recursive INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    every_minutes INTEGER NOT NULL DEFAULT 60,
    action TEXT NOT NULL DEFAULT 'watch',
    config_json TEXT NOT NULL DEFAULT '{}',
    is_active INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    next_run_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'editor',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    csrf_hash TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS integration_settings (
    name TEXT PRIMARY KEY,
    encrypted_config TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    job_id INTEGER,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    timeout_seconds INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT,
    lease_until TEXT
);
CREATE TABLE IF NOT EXISTS oidc_auth_requests (
    state TEXT PRIMARY KEY,
    code_verifier TEXT NOT NULL,
    nonce TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mfa_settings (
    user_id INTEGER PRIMARY KEY,
    totp_secret TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 0,
    last_totp_step INTEGER NOT NULL DEFAULT -1,
    backup_code_hashes TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS recipes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    target_id INTEGER,
    template_id INTEGER,
    source_signature TEXT NOT NULL DEFAULT '',
    column_mapping_json TEXT NOT NULL DEFAULT '[]',
    rules_json TEXT NOT NULL DEFAULT '',
    validation_json TEXT NOT NULL DEFAULT '{}',
    target_config_json TEXT NOT NULL DEFAULT '{}',
    dedupe_key_json TEXT NOT NULL DEFAULT '[]',
    hits INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS google_oauth_tokens (
    user_id INTEGER PRIMARY KEY,
    tenant_id INTEGER,
    email TEXT NOT NULL DEFAULT '',
    refresh_token_enc TEXT NOT NULL DEFAULT '',
    access_token_enc TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL DEFAULT '',
    scopes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT OR IGNORE INTO watch_config (id, enabled, folder, interval_sec, extensions_json, recursive, updated_at)
VALUES (1, 0, '', 10, '[\".xlsx\",\".xls\",\".csv\",\".tsv\",\".pdf\",\".txt\"]', 0, '');
"""


def init_db() -> None:
    with db() as conn:
        init_schema(SCHEMA, conn)
        # Migracija postojećih baza (radi i na SQLite i na Postgresu).
        migrate_add_column("targets", "target_config_json", "TEXT NOT NULL DEFAULT '{}'", conn)
        migrate_add_column("sessions", "csrf_hash", "TEXT NOT NULL DEFAULT ''", conn)
        migrate_add_column("import_jobs", "dedupe_key_json", "TEXT NOT NULL DEFAULT '[]'", conn)
        migrate_add_column("import_jobs", "dry_run", "INTEGER NOT NULL DEFAULT 0", conn)
        migrate_add_column("import_jobs", "replay_of", "INTEGER", conn)
        migrate_add_column("import_job_rows", "validation_json", "TEXT NOT NULL DEFAULT '{}'", conn)
        # Prekid i timeout posla (kooperativni prekid na granicama redaka).
        for column, definition in (
            ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
            ("cancel_requested_at", "TEXT"),
            ("cancel_reason", "TEXT"),
            ("timeout_seconds", "INTEGER NOT NULL DEFAULT 0"),
            ("started_at", "TEXT"),
            ("finished_at", "TEXT"),
        ):
            migrate_add_column("import_jobs", column, definition, conn)
        migrate_add_column("job_queue", "cancel_requested", "INTEGER NOT NULL DEFAULT 0", conn)
        migrate_add_column("job_queue", "timeout_seconds", "INTEGER NOT NULL DEFAULT 0", conn)
        # Najam posla (v4.1/v4.3): atomičko preuzimanje i oporavak nakon restarta.
        migrate_add_column("job_queue", "worker_id", "TEXT", conn)
        migrate_add_column("job_queue", "lease_until", "TEXT", conn)
        migrate_add_column("audit_logs", "prev_hash", "TEXT NOT NULL DEFAULT ''", conn)
        migrate_add_column("audit_logs", "hash", "TEXT NOT NULL DEFAULT ''", conn)
        tenant_service.ensure_tenant_schema(conn)
        telemetry.ensure_tables(conn)
        notify_service.ensure_tables(conn)
        try:
            seed_prompt(conn=conn)
        except Exception as exc:
            print(f"[ai] Prompt registry nije inicijaliziran: {exc}")
        # Jednokratna migracija lanca hashova na kanonski oblik iz services.security.
        # Verzija 3 također popravlja lance narušene istovremenim upisima (vidi _AUDIT_LOCK).
        version = conn.execute("SELECT value FROM ai_settings WHERE key = '__audit_hash_version'").fetchone()
        if not version or version["value"] != "3":
            rehash_audit_chain(conn)
        # Početni admin korisnik (samo ako nema korisnika). Lozinka se može zadati env varijablom.
        if not conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            from werkzeug.security import generate_password_hash
            admin_user = os.environ.get("UI_ADMIN_USER", "admin")
            admin_pass = os.environ.get("UI_ADMIN_PASSWORD") or secrets.token_urlsafe(12)
            conn.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'admin', ?)",
                (admin_user, generate_password_hash(admin_pass), now()),
            )
            print(f"[auth] Početni korisnik: {admin_user} / {admin_pass} (promijeni ili postavi UI_ADMIN_PASSWORD)")
        conn.execute(
            "INSERT OR IGNORE INTO demo_form_state (id, values_json, updated_at) VALUES (1, '[]', ?)",
            (now(),),
        )

        # Ogledna shema je domen-agnostička (inventar) — nema studentskih polja.
        schema = [
            {"name": "naziv", "label": "Naziv", "type": "text", "required": True, "selector": "input[name=naziv]"},
            {"name": "kategorija", "label": "Kategorija", "type": "text", "required": False, "selector": "input[name=kategorija]"},
            {"name": "kolicina", "label": "Količina", "type": "number", "required": False, "selector": "input[name=kolicina]"},
            {"name": "cijena", "label": "Cijena", "type": "number", "required": False, "selector": "input[name=cijena]"},
            {"name": "status", "label": "Status", "type": "select", "required": False, "options": ["aktivan", "neaktivan"], "selector": "select[name=status]"},
        ]
        schema_json = json.dumps(schema, ensure_ascii=False)
        # Migracija starog studentskog demo cilja i popunjavanje nove baze.
        old_demo = conn.execute(
            "SELECT target_schema_json FROM targets WHERE driver = 'demo_form' LIMIT 1"
        ).fetchone()
        if old_demo:
            current = old_demo["target_schema_json"] or ""
            if not current.strip() or '"ime"' in current and '"ocjena"' in current:
                conn.execute("UPDATE targets SET target_schema_json = ? WHERE driver = 'demo_form'", (schema_json,))

        if not conn.execute("SELECT 1 FROM targets LIMIT 1").fetchone():
            conn.executemany(
                """INSERT INTO targets (name, driver, target_url, target_config_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    ("Demo web forma (bez API-ja)", "demo_form", "/demo/target-form", "{}", now()),
                    ("Primjer API cilja", "api", "", "{}", now()),
                    ("Bilo koja web stranica (ekstenzija)", "browser_extension", "", "{}", now()),
                    (
                        "Lokalni Desktop Agent",
                        "desktop_agent",
                        "http://127.0.0.1:8765",
                        json.dumps({"agent_url": "http://127.0.0.1:8765", "hwnd": "",
                                    "window_title": "", "submit_label": ""}, ensure_ascii=False),
                        now(),
                    ),
                    (
                        "Google Sheets",
                        "google_sheets",
                        "",
                        json.dumps({"spreadsheet_id": "", "sheet": "Sheet1", "mode": "append"}, ensure_ascii=False),
                        now(),
                    ),
                ],
            )
        elif not conn.execute("SELECT 1 FROM targets WHERE driver = 'google_sheets' LIMIT 1").fetchone():
            conn.execute(
                """INSERT INTO targets (name, driver, target_url, target_config_json, created_at)
                   VALUES ('Google Sheets', 'google_sheets', '', ?, ?)""",
                (json.dumps({"spreadsheet_id": "", "sheet": "Sheet1", "mode": "append"}, ensure_ascii=False), now()),
            )
        if not conn.execute("SELECT 1 FROM targets WHERE driver = 'desktop_agent' LIMIT 1").fetchone():
            conn.execute(
                """INSERT INTO targets (name, driver, target_url, target_config_json, created_at)
                   VALUES ('Lokalni Desktop Agent', 'desktop_agent', 'http://127.0.0.1:8765', ?, ?)""",
                (json.dumps({"agent_url": "http://127.0.0.1:8765", "hwnd": "",
                             "window_title": "", "submit_label": ""}, ensure_ascii=False), now()),
            )
        conn.execute(
            """UPDATE targets SET target_schema_json = ?
               WHERE driver = 'demo_form' AND (target_schema_json = '' OR target_schema_json = '[]')""",
            (schema_json,),
        )

        # Predložak je domen-agnostičan: pravila izvodi iz samih podataka.
        conn.execute(
            """UPDATE templates SET rules_text = ?, extra_instructions = ?, column_aliases_json = ?
               WHERE name = 'Univerzalni predložak'""",
            (
                "",
                "Mapiraj stupce prema ciljnoj shemi. Ne izmišljaj podatke. Nejasne retke označi za provjeru.",
                json.dumps({}, ensure_ascii=False),
            ),
        )
        if not conn.execute("SELECT 1 FROM templates LIMIT 1").fetchone():
            conn.execute(
                """INSERT INTO templates
                   (name, rules_text, extra_instructions, column_aliases_json, ai_provider, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "Univerzalni predložak",
                    "",
                    "Mapiraj stupce prema ciljnoj shemi. Ne izmišljaj podatke. Nejasne retke označi za provjeru.",
                    "{}",
                    "local",
                    now(),
                ),
            )


init_db()
outbound_webhook.init_tables()
try:
    _WEBHOOK_ACTIVE = bool(outbound_webhook.list_subscriptions())
except Exception:
    _WEBHOOK_ACTIVE = False


def get_ai_settings() -> dict[str, str]:
    """Postavke AI modela iz baze; ključ se ovdje dekriptira za internu uporabu."""
    with db() as conn:
        rows = conn.execute("SELECT key, value FROM ai_settings").fetchall()
    out = {r["key"]: r["value"] for r in rows}
    if out.get("api_key"):
        # Stari zapisi mogu biti u čistom tekstu — decrypt_secret tada vraća "".
        out["api_key"] = decrypt_secret(out["api_key"]) or out["api_key"]
    return out


def _canonical_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    """Deterministički lanac hashova za audit (fiscal-style tamper evidence)."""
    return audit_hash(prev_hash, payload)


def audit(job_id: int | None, event: str, detail: Any = None, row_id: int | None = None) -> None:
    # Lanac hashova je osjetljiv na redoslijed: dva istovremena upisa bez brave
    # mogu dobiti isti prev_hash i trajno pokvariti dokaz o nepromjenjivosti.
    with _AUDIT_LOCK:
        with db() as conn:
            last = conn.execute("SELECT hash FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["hash"] if last and last["hash"] else ""
            timestamp = now()
            payload = {
                "import_job_id": job_id, "row_id": row_id, "event": event,
                "detail": detail, "created_at": timestamp,
            }
            digest = _canonical_hash(prev, payload)
            conn.execute(
                """INSERT INTO audit_logs
                   (import_job_id, row_id, event, detail, created_at, prev_hash, hash)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (job_id, row_id, event,
                 json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None,
                 timestamp, prev, digest),
            )
    _dispatch_webhook(event, {
        "job_id": job_id, "row_id": row_id, "event": event,
        "detail": detail, "at": timestamp,
    })


def refresh_webhook_flag() -> None:
    """Keširamo ima li aktivnih pretplata da audit ne otvara DB po događaju."""
    global _WEBHOOK_ACTIVE
    try:
        _WEBHOOK_ACTIVE = bool(outbound_webhook.list_subscriptions())
    except Exception:
        _WEBHOOK_ACTIVE = False


def _dispatch_webhook(event: str, payload: dict[str, Any]) -> None:
    """Ivanje audit događaja vanjskim webhookovima (nikad ne prekida upis)."""
    if not _WEBHOOK_ACTIVE:
        return
    try:
        outbound_webhook.dispatch(event, payload)
    except Exception as exc:
        print(f"[webhook] slanje '{event}' nije uspjelo: {type(exc).__name__}")


# ---------------------------------------------------------------------------
# Pomoćne funkcije
# ---------------------------------------------------------------------------

def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None


def parse_json(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def encrypt_secret(value: str) -> str:
    """Šifriranje tajni: DPAPI/Fernet ako je dostupno, inače legacy base64."""
    if not value:
        return ""
    try:
        from services.crypto import encrypt_secret as strong_encrypt
        return strong_encrypt(value)
    except Exception:
        return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str | None) -> str:
    if not value:
        return ""
    try:
        from services.crypto import decrypt_secret as strong_decrypt
        plain = strong_decrypt(value)
        if plain:
            return plain
    except Exception:
        pass
    try:
        return base64.urlsafe_b64decode(value.encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def mask_secret(value: str | None) -> str:
    plain = decrypt_secret(value)
    if not plain:
        return ""
    return f"{'*' * max(0, len(plain) - 4)}{plain[-4:]}"


def mask_plain(value: str | None) -> str:
    """Maskira već dekriptirani tajni ključ za prikaz u sučelju."""
    if not value:
        return ""
    return f"{'*' * max(0, len(value) - 4)}{value[-4:]}"


# ---------------------------------------------------------------------------
# Autentikacija i uloge (opcionalno: UI_AUTH_ENABLED=1)
# ---------------------------------------------------------------------------

def current_user() -> dict[str, Any] | None:
    if not AUTH_ENABLED:
        return {"id": 0, "username": "local", "role": "admin"}
    token = request.cookies.get("ui_session", "")
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with db() as conn:
        row = conn.execute(
            """SELECT u.id, u.username, u.role FROM sessions s
               JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ? AND u.is_active = 1""",
            (digest, now()),
        ).fetchone()
    return row_dict(row)


def require_role(*roles: str):
    from functools import wraps

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if not user:
                return jsonify({"error": "Prijava je obavezna."}), 401
            if roles and user.get("role") not in roles and user.get("role") != "admin":
                return jsonify({"error": "Nedovoljna ovlast."}), 403
            return fn(*args, **kwargs)
        return wrapper
    return decorator


_PUBLIC_API = {
    "/api/login", "/api/me", "/api/health", "/api/extension/token", "/api/csrf",
    "/api/auth/oidc/start", "/api/auth/oidc/callback", "/api/mfa/verify",
    # Ulazni webhook autentificira se HMAC-om (UI_INCOMING_SECRET), ne sessionom.
    "/api/incoming",
}
_CSRF_EXEMPT = frozenset({"/api/login", "/api/csrf", "/api/logout"})


def _current_user_id() -> int | None:
    """Authenticated DB user id, or ``None`` for anonymous/local requests."""
    if not has_request_context():
        return None
    user = current_user()
    if not user or not user.get("id"):
        return None
    try:
        uid = int(user["id"])
    except (TypeError, ValueError):
        return None
    return uid or None


def _is_global_user() -> bool:
    """True for local mode and admins (no tenant restriction)."""
    if not AUTH_ENABLED or not has_request_context():
        return True
    return (current_user() or {}).get("role") == "admin"


def _deny_foreign_job(job_id: int):
    """Return a 404 response when a non-admin crosses tenant boundaries."""
    if not AUTH_ENABLED or _is_global_user():
        return None
    uid = _current_user_id()
    if uid is None:
        return jsonify({"error": "Prijava je obavezna."}), 401
    try:
        with db() as conn:
            tenant_service.assert_tenant_access(conn, uid, "import_job", job_id)
    except tenant_service.TenantError:
        return jsonify({"error": "Posao nije dostupan."}), 404
    return None


def _tenant_id_for_request(conn) -> int | None:
    """Tenant of the current user; ``None`` for admin/local (global) access."""
    if not AUTH_ENABLED:
        return None
    uid = _current_user_id()
    if uid is None:
        return None
    user = current_user() or {}
    if user.get("role") == "admin":
        return None
    try:
        return tenant_service.tenant_for_user(conn, uid)
    except tenant_service.TenantError:
        return None


def _tenant_scope(conn, *, alias: str = "") -> tuple[str, list[Any]]:
    """SQL fragment + params limiting a query to the current tenant.

    Admin and local (auth disabled) callers see everything. A non-admin user
    without an assigned tenant gets an impossible id, so the query returns no
    rows instead of leaking global data (fail closed).
    """
    if not AUTH_ENABLED:
        return "", []
    uid = _current_user_id()
    if uid is None or (current_user() or {}).get("role") == "admin":
        return "", []
    try:
        tenant_id = tenant_service.tenant_for_user(conn, uid)
    except tenant_service.TenantError:
        tenant_id = None
    prefix = f"{alias}." if alias else ""
    if tenant_id is None:
        return f"{prefix}tenant_id = -1", []
    return f"{prefix}tenant_id = ?", [tenant_id]


def _hash_token(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _csrf_for_session() -> tuple[str, str]:
    """Vraća (raw_token, hash) za trenutnu session.

    Baza drži samo hash. Ako session već ima hash, raw token se ne može
    rekonstruirati pa se vraća prazan string — `/api/csrf` tada izdaje novi.
    """
    raw = request.cookies.get("ui_session", "")
    if not raw:
        return "", ""
    digest = _hash_token(raw)
    with db() as conn:
        row = conn.execute("SELECT csrf_hash FROM sessions WHERE token_hash = ?", (digest,)).fetchone()
    if not row:
        return "", ""
    stored = row["csrf_hash"] or ""
    if not stored:
        token = secrets.token_urlsafe(24)
        with db() as conn:
            conn.execute("UPDATE sessions SET csrf_hash = ? WHERE token_hash = ?", (_hash_token(token), digest))
        return token, _hash_token(token)
    return "", stored


def _new_csrf_for_session() -> str:
    """Izdaje novi CSRF token i sprema samo njegov hash (rotacija)."""
    raw = request.cookies.get("ui_session", "")
    if not raw:
        return ""
    digest = _hash_token(raw)
    token = secrets.token_urlsafe(24)
    with db() as conn:
        conn.execute("UPDATE sessions SET csrf_hash = ? WHERE token_hash = ?", (_hash_token(token), digest))
    return token


def _csrf_valid() -> bool:
    """Double-submit cookie: zaglavlje mora odgovarati cookieju i session hashu."""
    if not AUTH_ENABLED or request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    if request.path in _CSRF_EXEMPT or request.path.startswith("/api/v1/extension/"):
        return True
    cookie = request.cookies.get("ui_csrf", "")
    header = request.headers.get("X-CSRF-Token", "")
    if not cookie or not header or not secrets.compare_digest(cookie, header):
        return False
    _, expected = _csrf_for_session()
    return bool(expected) and secrets.compare_digest(_hash_token(cookie), expected)


@app.get("/api/csrf")
def api_csrf():
    if not AUTH_ENABLED:
        return jsonify({"csrf_token": "", "auth_enabled": False})
    token, _ = _csrf_for_session()
    if not token:
        token = _new_csrf_for_session()
    if not token:
        return jsonify({"error": "Prijava je obavezna."}), 401
    resp = jsonify({"csrf_token": token, "auth_enabled": True})
    resp.set_cookie("ui_csrf", token, samesite="Lax", max_age=12 * 3600)
    return resp


@app.before_request
def start_request_timer():
    g.request_started = time.perf_counter()


@app.after_request
def record_request_metrics(response):
    started = getattr(g, "request_started", None)
    if started is not None:
        telemetry.REQUEST_METRICS.observe(
            request.path, response.status_code, time.perf_counter() - started
        )
    # Zajednička sigurnosna zaglavlja (OWASP preporuke). demo_form.html koristi
    # inline skriptu pa je script-src zasad 'unsafe-inline'; frame-ancestors,
    # base-uri i object-src ipak sprječavaju klasične clickjacking/XSS vektore.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "font-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; frame-ancestors 'none'",
    )
    return response


@app.before_request
def enforce_auth():
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path.startswith("/api/"):
        limited = _rate_limited(f"{request.remote_addr}:{request.path}", limit=120, window=60)
        if limited:
            return limited
    if not AUTH_ENABLED or not request.path.startswith("/api/"):
        return None
    if request.path in _PUBLIC_API or request.path.startswith("/api/v1/extension/"):
        return None
    if not current_user():
        return jsonify({"error": "Prijava je obavezna."}), 401
    if not _csrf_valid():
        return jsonify({"error": "Nedostaje ili je neispravan CSRF token."}), 403
    return None


@app.before_request
def enforce_job_tenant_scope():
    """Non-admin users may only touch jobs inside their own tenant."""
    if not AUTH_ENABLED or not request.path.startswith("/api/"):
        return None
    user = current_user()
    if not user or user.get("role") == "admin":
        return None
    match = re.match(r"^/api/jobs/(\d+)(?:/|$)", request.path)
    if not match:
        return None
    uid = _current_user_id()
    if uid is None:
        return jsonify({"error": "Prijava je obavezna."}), 401
    try:
        with db() as conn:
            tenant_service.assert_tenant_access(conn, uid, "import_job", int(match.group(1)))
    except tenant_service.TenantError:
        # Ne otkrivamo postoji li tuđi posao.
        return jsonify({"error": "Posao nije dostupan."}), 404
    return None


def parse_table(data: bytes, filename: str, sheet: str | None = None) -> tuple[list[dict[str, Any]], list[str], str | None]:
    """Čita CSV/TSV/XLSX. Preskače prazne redove i bilješke iznad zaglavlja."""
    lower = filename.lower()
    rows: list[dict[str, Any]] = []
    sheets: list[str] = []
    used_sheet: str | None = None

    if lower.endswith(".pdf"):
        pdf_rows = parse_pdf(data)
        for r in pdf_rows:
            r["source_row"] = len(rows) + 1
            rows.append(r)
        return rows, ["PDF"], "PDF"

    if lower.endswith((".xlsx", ".xlsm")):
        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        sheets = wb.sheetnames
        ws = wb[sheet] if sheet and sheet in sheets else wb[wb.sheetnames[0]]
        used_sheet = ws.title
        raw_rows = [list(r) for r in ws.iter_rows(values_only=True)]
    else:
        text = data.decode("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        raw_rows = list(csv.reader(io.StringIO(text), dialect))

    header_idx = None
    for idx, raw in enumerate(raw_rows[:20]):
        cells = [str(c).strip() for c in raw if c not in (None, "")]
        if len(cells) >= 2:
            header_idx = idx
            break
    if header_idx is None:
        return [], sheets, used_sheet

    headers = []
    for i, cell in enumerate(raw_rows[header_idx]):
        value = str(cell).strip() if cell not in (None, "") else ""
        headers.append(value or f"stupac_{i + 1}")

    counter = 0
    for raw in raw_rows[header_idx + 1:]:
        if not raw or all(c in (None, "") for c in raw):
            continue
        values: dict[str, Any] = {}
        for i, header in enumerate(headers):
            value = raw[i] if i < len(raw) else None
            if value in (None, ""):
                continue
            if isinstance(value, datetime):
                value = value.strftime("%Y-%m-%d")
            values[header] = value
        if not values:
            continue
        counter += 1
        values["source_row"] = counter
        rows.append(values)

    return rows, sheets, used_sheet


def sample_rows() -> list[dict[str, Any]]:
    """Domen-agnostički primjer: inventar, ne vezan uz studentski slučaj."""
    return [
        {"source_row": 1, "Proizvod": "Kava Arabica", "Kategorija": "Pića", "Količina": 24, "Cijena": 12.5, "Status": "aktivan"},
        {"source_row": 2, "Proizvod": "Bilježnica A5", "Kategorija": "Uredski materijal", "Količina": 60, "Cijena": 4.2, "Status": "aktivan"},
        {"source_row": 3, "Proizvod": "Olovka plava", "Kategorija": "Uredski materijal", "Količina": 0, "Cijena": 1.8, "Status": "neaktivan"},
        {"source_row": 4, "Proizvod": "Čaj Zeleni", "Kategorija": "Pića", "Količina": 15, "Cijena": 6.9, "Status": "aktivan"},
        {"source_row": 5, "Proizvod": "Kava Arabica", "Kategorija": "Pića", "Količina": 24, "Cijena": 12.5, "Status": "aktivan"},
    ]


def apply_plan(job_id: int, plan: dict[str, Any]) -> None:
    with db() as conn:
        conn.execute("UPDATE import_jobs SET column_mapping_json = ?, status = 'review', updated_at = ? WHERE id = ?",
                     (json.dumps(plan.get("column_mapping", []), ensure_ascii=False), now(), job_id))
        job = conn.execute("SELECT target_id FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
        rules = validation_rules_for_target(job["target_id"] if job else None)
        has_rules = bool(rules and (rules.get("fields") or rules.get("cross_rules")))
        by_row = {int(r.get("source_row", 0)): r for r in plan.get("records", [])}
        db_rows = conn.execute("SELECT * FROM import_job_rows WHERE import_job_id = ?", (job_id,)).fetchall()
        for row in db_rows:
            ai = by_row.get(row["source_row_number"])
            if not ai:
                continue
            skip = bool(ai.get("skip_row", False))
            review = (bool(ai.get("needs_review", False)) or str(ai.get("confidence", "high")) == "low") \
                and not bool(ai.get("approved_by_ai"))
            validation: dict[str, Any] = {}
            if has_rules:
                checked = validate_payload(
                    ai.get("fields_to_fill", {}), rules.get("fields") or {},
                    rules.get("cross_rules") or None,
                )
                validation = checked
                ai["fields_to_fill"] = checked["normalized"]
                if checked["errors"]:
                    review = True
                    notes = list(ai.get("skipped_fields") or [])
                    notes.extend(f"{e['field']}: {e['message']}" for e in checked["errors"])
                    ai["skipped_fields"] = notes
                if checked["warnings"] and not ai.get("anomaly_warning"):
                    ai["anomaly_warning"] = "; ".join(w["message"] for w in checked["warnings"])[:300]
            status = "skipped" if skip else ("needs_review" if review else "approved")
            conn.execute(
                """UPDATE import_job_rows SET
                     mapped_payload_json = ?, skipped_fields_json = ?, matched_target_id = ?,
                     skip_row = ?, already_exists = ?, needs_review = ?, confidence = ?,
                     anomaly_warning = ?, reason = ?, status = ?, validation_json = ?, updated_at = ?
                   WHERE id = ?""",
                (
                    json.dumps(ai.get("fields_to_fill", {}), ensure_ascii=False),
                    json.dumps(ai.get("skipped_fields", []), ensure_ascii=False),
                    ai.get("matched_target_id"),
                    int(skip), int(bool(ai.get("already_exists", False))), int(review),
                    str(ai.get("confidence", "high")), ai.get("anomaly_warning"), ai.get("reason"),
                    status, json.dumps(validation, ensure_ascii=False, default=str), now(), row["id"],
                ),
            )
        conn.execute("UPDATE import_jobs SET summary_json = ?, updated_at = ? WHERE id = ?",
                     (json.dumps({"notes": plan.get("global_notes", [])}, ensure_ascii=False), now(), job_id))


def get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM import_jobs WHERE id = ?", (job_id,)).fetchone()


def job_payload(job_id: int, with_rows: bool = True) -> dict[str, Any]:
    with db() as conn:
        job = get_job(conn, job_id)
        if not job:
            return {}
        rows = conn.execute(
            "SELECT * FROM import_job_rows WHERE import_job_id = ? ORDER BY source_row_number", (job_id,)
        ).fetchall() if with_rows else []
        target = conn.execute("SELECT * FROM targets WHERE id = ?", (job["target_id"],)).fetchone() if job["target_id"] else None
        template = conn.execute("SELECT * FROM templates WHERE id = ?", (job["template_id"],)).fetchone() if job["template_id"] else None
        logs = conn.execute(
            "SELECT * FROM audit_logs WHERE import_job_id = ? ORDER BY id DESC LIMIT 100", (job_id,)
        ).fetchall()

        out_rows = []
        for r in rows:
            item = row_dict(r) or {}
            item["raw_row"] = parse_json(item.pop("raw_row_json", "{}"), {})
            item["mapped_payload"] = parse_json(item.pop("mapped_payload_json", "{}"), {})
            item["skipped_fields"] = parse_json(item.pop("skipped_fields_json", "[]"), [])
            item["validation"] = parse_json(item.pop("validation_json", "{}"), {})
            out_rows.append(item)

        target_out = row_dict(target) or {}
        if target_out:
            target_out["api_key_masked"] = mask_secret(target_out.pop("encrypted_api_key", ""))
            target_out["target_schema"] = parse_json(target_out.pop("target_schema_json", "[]"), [])
        template_out = row_dict(template) or {}
        if template_out:
            template_out["column_aliases"] = parse_json(template_out.pop("column_aliases_json", "{}"), {})

        return {
            "job": {**row_dict(job),
                    "column_mapping": parse_json(job["column_mapping_json"], []),
                    "summary": parse_json(job["summary_json"], {}),
                    "dedupe_key": parse_json(job["dedupe_key_json"], []),
                    "dry_run": bool(job["dry_run"]),
                    "replay_of": job["replay_of"]},
            "target": target_out,
            "template": template_out,
            "rows": out_rows,
            "logs": [row_dict(x) for x in logs],
        }


def ai_settings_cfg() -> dict[str, str]:
    """Trenutačne postavke AI-ja (ključ je dekriptiran samo u backendu)."""
    settings = get_ai_settings()
    return {
        "provider": settings.get("provider", ""),
        "api_key": settings.get("api_key", ""),
        "model": settings.get("model", ""),
        "endpoint": settings.get("endpoint", ""),
    }


def google_target_config(target: dict[str, Any]) -> dict[str, Any]:
    """Spaja target_url i dodatnu konfiguraciju Google Sheets cilja."""
    cfg = parse_json(target.get("target_config_json"), {})
    if not isinstance(cfg, dict):
        cfg = {}
    cfg = dict(cfg)
    raw_id = str(target.get("target_url") or "") or str(cfg.get("spreadsheet_id") or "")
    sid = spreadsheet_id_from(raw_id)
    cfg["spreadsheet_id"] = sid or raw_id.strip()
    cfg.setdefault("sheet", "Sheet1")
    cfg.setdefault("mode", "append")
    return cfg


def desktop_target_config(target: dict[str, Any]) -> dict[str, Any]:
    """Spaja konfiguraciju cilja za lokalni Desktop Agent."""
    cfg = parse_json(target.get("target_config_json"), {})
    if not isinstance(cfg, dict):
        cfg = {}
    cfg = dict(cfg)
    cfg["agent_url"] = str(cfg.get("agent_url") or target.get("target_url") or desktop_agent.DEFAULT_AGENT_URL)
    cfg.setdefault("hwnd", "")
    cfg.setdefault("window_title", "")
    cfg.setdefault("submit_label", "")
    cfg.setdefault("submit_on_finish", False)
    return cfg


def validation_rules_for_target(target_id: int | None) -> dict[str, Any]:
    """Pravila validacije pohranjena u konfiguraciji cilja (domen-agnostički)."""
    if not target_id:
        return {}
    with db() as conn:
        row = conn.execute("SELECT target_config_json FROM targets WHERE id = ?", (target_id,)).fetchone()
    cfg = parse_json(row["target_config_json"], {}) if row else {}
    rules = cfg.get("validation") if isinstance(cfg, dict) else {}
    return rules if isinstance(rules, dict) else {}


def target_overrides(data: dict[str, Any]) -> dict[str, Any]:
    """Izmjene cilja iz UI-ja prije testiranja / skeniranja (ne mijenjaju AI plan)."""
    overrides: dict[str, Any] = {}
    if data.get("driver"):
        overrides["driver"] = str(data["driver"])
    if "target_url" in data:
        overrides["target_url"] = str(data.get("target_url") or "")
    if isinstance(data.get("target_config"), dict):
        overrides["target_config_json"] = json.dumps(data["target_config"], ensure_ascii=False)
    if data.get("api_key"):
        overrides["encrypted_api_key"] = encrypt_secret(str(data["api_key"]))
    return overrides


def apply_target_overrides(target_id: int, overrides: dict[str, Any]) -> None:
    if not overrides:
        return
    with db() as conn:
        assignments = ", ".join(f"{k} = ?" for k in overrides)
        conn.execute(f"UPDATE targets SET {assignments} WHERE id = ?", (*overrides.values(), target_id))


def _slug_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")


def remember_mappings(target_id: int | None, column_mapping: list[dict[str, Any]], row_count: int = 1) -> None:
    """Pamti odobrene odluke AI-ja po cilju (AI uči iz korisnikovih ispravki)."""
    if not target_id or not isinstance(column_mapping, list):
        return
    with db() as conn:
        for item in column_mapping:
            if not isinstance(item, dict):
                continue
            source = str(item.get("excel_column") or "").strip()
            target = str(item.get("target_field") or "").strip()
            if not source or not target:
                continue
            key, value = _slug_key(source), source
            conn.execute(
                """INSERT INTO mapping_memory
                   (target_id, source_key, source_value, target_field, hits, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(target_id, source_key, source_value, target_field)
                   DO UPDATE SET hits = hits + excluded.hits, updated_at = excluded.updated_at""",
                (target_id, key, value, target, max(1, int(row_count)), now(), now()),
            )


def learn_field_override(target_id: int | None, rows: list, field: str, value: Any) -> int:
    """AI uči iz ručne ispravke: pronađi izvorni stupac koji odgovara novoj vrijednosti.

    Radi u oba smjera — sprema se i u memoriju mapiranja i u alias predloška,
    pa se ista ispravka ne mora ponavljati kod sljedećeg uvoza.
    """
    if not target_id or not field:
        return 0
    needle = str(value or "").strip().lower()
    if not needle:
        return 0
    columns: list[str] = []
    for row in rows:
        raw = parse_json(row["raw_row_json"], {})
        if not isinstance(raw, dict):
            continue
        for key, raw_value in raw.items():
            if key == "source_row":
                continue
            if str(raw_value).strip().lower() == needle and key not in columns:
                columns.append(str(key))
    if not columns:
        return 0
    with db() as conn:
        for column in columns:
            conn.execute(
                """INSERT INTO mapping_memory
                   (target_id, source_key, source_value, target_field, hits, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(target_id, source_key, source_value, target_field)
                   DO UPDATE SET hits = hits + 1, updated_at = excluded.updated_at""",
                (target_id, _slug_key(column), column, str(field), now(), now()),
            )
        job = conn.execute(
            "SELECT template_id FROM import_jobs WHERE target_id = ? ORDER BY id DESC LIMIT 1", (target_id,)
        ).fetchone()
        if job and job["template_id"]:
            tpl = conn.execute(
                "SELECT column_aliases_json FROM templates WHERE id = ?", (job["template_id"],)
            ).fetchone()
            aliases = parse_json(tpl["column_aliases_json"], {}) if tpl else {}
            if not isinstance(aliases, dict):
                aliases = {}
            bucket = aliases.setdefault(str(field), [])
            if not isinstance(bucket, list):
                bucket = aliases[str(field)] = []
            for column in columns:
                if column not in bucket:
                    bucket.append(column)
            conn.execute("UPDATE templates SET column_aliases_json = ? WHERE id = ?",
                         (json.dumps(aliases, ensure_ascii=False), job["template_id"]))
    return len(columns)


def mapping_hints(target_id: int | None, source_columns: list[str]) -> dict[str, list[str]]:
    """Vraća naučene aliase za stupce koji postoje u izvoru."""
    if not target_id or not source_columns:
        return {}
    keys = {_slug_key(c) for c in source_columns}
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    with db() as conn:
        rows = conn.execute(
            f"""SELECT source_value, target_field, hits FROM mapping_memory
                WHERE target_id = ? AND source_key IN ({placeholders})
                ORDER BY hits DESC LIMIT 200""",
            (target_id, *keys),
        ).fetchall()
    hints: dict[str, list[str]] = {}
    for row in rows:
        hints.setdefault(row["target_field"], []).append(row["source_value"])
    return hints


def perform_mapping(
    job_id: int,
    *,
    target_fields: list[dict[str, Any]] | None = None,
    extra_instructions: str | None = None,
) -> dict[str, Any]:
    """Jedan AI tok za dokument, API i web stranicu — bez domenskih pretpostavki."""
    payload = job_payload(job_id)
    if not payload:
        raise ValueError("Posao ne postoji.")
    job = payload["job"]
    target = payload["target"] or {}
    template = payload["template"] or {}
    source_rows = [r["raw_row"] for r in payload["rows"]]

    profile = analyze_document(source_rows, source_filename=job.get("source_filename") or "")
    inferred_rules = profile["inferred_rules"]
    rules = inferred_rules or template.get("rules_text") or ""

    provider_cfg = ai_settings_cfg()
    fields = target_fields if target_fields is not None else (target.get("target_schema") or [])
    known_aliases = dict(template.get("column_aliases") or {})
    source_columns: list[str] = []
    for raw in source_rows:
        if isinstance(raw, dict):
            source_columns.extend(str(k) for k in raw.keys() if k != "source_row")
    learned = mapping_hints(target.get("id"), source_columns)
    for field, aliases in learned.items():
        known_aliases.setdefault(field, [])
        for alias in aliases:
            if alias not in known_aliases[field]:
                known_aliases[field].append(alias)
    extra = extra_instructions if extra_instructions is not None else (template.get("extra_instructions") or "")
    if (target.get("driver") or "") == "desktop_agent" and "Desktop Agent" not in extra:
        extra += (
            " Cilj je otvoreni prozor lokalne desktop aplikacije. Polja su UI kontrole"
            " (ime, automation_id, tip, opcije) koje je skenirao Desktop Agent."
            " Nemoj izmišljati kontrole koje nisu u ciljnoj shemi."
        )

    plan, source = generate_plan(
        rules=rules,
        extra_instructions=extra,
        known_aliases=known_aliases,
        target_fields=fields,
        source_rows=source_rows,
        existing_records=[],
        driver=target.get("driver") or "demo_form",
        target_url=target.get("target_url") or "",
        provider=provider_cfg,
    )

    # Trošak i korištenje modela (procjena tokena — provideri još ne vraćaju brojače).
    try:
        if source == "DocumentAI":
            usage_provider, usage_model = "documentai", "DocumentAI 1.0"
        else:
            status = provider_status(provider_cfg, include_health=False)
            usage_provider, usage_model = status["provider"], status["model"]
        with db() as conn:
            record_usage(
                job_id=job_id, provider=usage_provider, model=usage_model,
                prompt_tokens=estimate_tokens(
                    f"{rules} {extra} " + json.dumps(
                        {"fields": fields, "aliases": known_aliases, "rows": source_rows},
                        ensure_ascii=False, default=str,
                    )
                ),
                completion_tokens=estimate_tokens(json.dumps(plan, ensure_ascii=False, default=str)),
                conn=conn,
            )
    except Exception as exc:
        print(f"[ai] evidencija korištenja nije spremljena: {type(exc).__name__}")

    target_cfg = parse_json(target.get("target_config_json"), {})
    threshold = str(target_cfg.get("auto_approve_threshold") or "off") if isinstance(target_cfg, dict) else "off"
    if threshold != "off":
        plan = auto_approve(plan, threshold)

    for note in profile["notes"]:
        plan.setdefault("global_notes", []).insert(0, note)
    if inferred_rules and "AI je automatski prepoznao" not in " ".join(plan.get("global_notes", [])):
        plan.setdefault("global_notes", []).insert(
            0, "AI je automatski prepoznao odnos u podacima i primijenio ga bez ručnog podešavanja."
        )

    apply_plan(job_id, plan)
    pii_tags: dict[str, list[str]] = {}
    for record in plan.get("records", []):
        if isinstance(record, dict):
            for field, tags in tag_pii(record.get("fields_to_fill") or {}).items():
                current = pii_tags.setdefault(field, [])
                for tag in tags:
                    if tag not in current:
                        current.append(tag)
    summary = {
        "pii_tags": pii_tags,
        "notes": plan.get("global_notes", []),
        "document": profile,
        "inferred_rules": inferred_rules,
        "rules_preview": rules_to_text(rules),
        "auto_formatted": bool(inferred_rules),
        "model": source,
        "model_status": provider_status(provider_cfg),
    }
    with db() as conn:
        conn.execute("UPDATE import_jobs SET ai_source = ?, updated_at = ? WHERE id = ?", (source, now(), job_id))
        conn.execute(
            "UPDATE import_jobs SET summary_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(summary, ensure_ascii=False), now(), job_id),
        )
    audit(job_id, "ai_plan_applied", {
        "source": source,
        "records": len(plan.get("records", [])),
        "inferred_rules": inferred_rules,
        "document_kind": profile["kind"],
        "target_fields": len(fields),
    })
    return {"plan": plan, "profile": profile, "source": source, "rules": rules, "summary": summary}


# ---------------------------------------------------------------------------
# Autentikacija / korisnici
# ---------------------------------------------------------------------------

@app.post("/api/login")
def api_login():
    from werkzeug.security import check_password_hash
    data = request.get_json(silent=True) or {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    with db() as conn:
        user = conn.execute("SELECT * FROM users WHERE username = ? AND is_active = 1", (username,)).fetchone()
    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "Neispravno korisničko ime ili lozinka."}), 401
    with db() as conn:
        needs_mfa = conn.execute(
            "SELECT 1 FROM mfa_settings WHERE user_id = ? AND enabled = 1", (user["id"],)
        ).fetchone()
    if needs_mfa:
        session.clear()
        session["mfa_user_id"] = user["id"]
        session["mfa_until"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()
        return jsonify({"mfa_required": True})
    token = secrets.token_urlsafe(32)
    digest = _hash_token(token)
    csrf = secrets.token_urlsafe(24)
    expires = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at, created_at, csrf_hash) VALUES (?, ?, ?, ?, ?)",
            (digest, user["id"], expires, now(), _hash_token(csrf)),
        )
    audit(None, "user_login", {"username": username, "role": user["role"]})
    resp = jsonify({"ok": True, "user": {"username": user["username"], "role": user["role"]}, "csrf_token": csrf})
    resp.set_cookie("ui_session", token, httponly=True, samesite="Lax", max_age=12 * 3600)
    resp.set_cookie("ui_csrf", csrf, samesite="Lax", max_age=12 * 3600)
    return resp


@app.post("/api/logout")
def api_logout():
    token = request.cookies.get("ui_session", "")
    if token:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
    resp = jsonify({"ok": True})
    resp.delete_cookie("ui_session")
    resp.delete_cookie("ui_csrf")
    return resp


@app.get("/api/me")
def api_me():
    user = current_user()
    if not user:
        return jsonify({"user": None, "auth_enabled": AUTH_ENABLED}), 401
    return jsonify({"user": user, "auth_enabled": AUTH_ENABLED})


# --- OIDC (SSO) i MFA ------------------------------------------------------

@app.get("/api/auth/oidc/start")
def api_oidc_start():
    if not oidc.oidc_enabled():
        return jsonify({"error": "OIDC nije konfiguriran."}), 404
    try:
        req = oidc.new_authorization_request()
        url = oidc.authorize_url(req)
    except oidc.OIDCError as exc:
        return jsonify({"error": str(exc)}), 500
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            """INSERT INTO oidc_auth_requests (state, code_verifier, nonce, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?)""",
            (req["state"], req["code_verifier"], req["nonce"], now(), expiry),
        )
    return redirect(url, code=302)


@app.get("/api/auth/oidc/callback")
def api_oidc_callback():
    if request.args.get("error"):
        return jsonify({"error": "OIDC prijava nije uspjela."}), 401
    state = request.args.get("state", "")
    with db() as conn:
        row = conn.execute(
            """SELECT code_verifier, nonce FROM oidc_auth_requests
               WHERE state = ? AND expires_at > ?""", (state, now())
        ).fetchone()
        if row:
            conn.execute("DELETE FROM oidc_auth_requests WHERE state = ?", (state,))
    if not row:
        return jsonify({"error": "Neispravan ili istekao OIDC state."}), 401
    try:
        tokens = oidc.exchange_code(request.args.get("code", ""), code_verifier=row["code_verifier"])
        claims = oidc.verify_id_token(
            tokens["id_token"], nonce=row["nonce"], access_token=tokens.get("access_token")
        )
    except oidc.OIDCError as exc:
        return jsonify({"error": str(exc)}), 401
    username = str(claims.get("email") or claims.get("preferred_username") or claims.get("sub") or "").strip()
    with db() as conn:
        user = conn.execute("SELECT * FROM users WHERE username = ? AND is_active = 1", (username,)).fetchone()
    if not user:
        return jsonify({"error": "Korisnik nije registriran."}), 403
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    expiry = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            """INSERT INTO sessions (token_hash, user_id, expires_at, created_at, csrf_hash)
               VALUES (?, ?, ?, ?, ?)""",
            (_hash_token(token), user["id"], expiry, now(), _hash_token(csrf)),
        )
    audit(None, "user_login", {"username": user["username"], "role": user["role"], "via": "oidc"})
    resp = redirect("/", code=302)
    resp.set_cookie("ui_session", token, httponly=True, samesite="Lax", max_age=12 * 3600)
    resp.set_cookie("ui_csrf", csrf, samesite="Lax", max_age=12 * 3600)
    return resp


@app.post("/api/mfa/setup")
@require_role()
def api_mfa_setup():
    from services import crypto as crypto_svc
    user = current_user()
    secret = mfa_service.generate_secret()
    uri = mfa_service.provisioning_uri(
        secret, account_name=user["username"], issuer_name="Universal Importer"
    )
    with db() as conn:
        conn.execute(
            """INSERT INTO mfa_settings (user_id, totp_secret, enabled, backup_code_hashes)
               VALUES (?, ?, 0, '[]') ON CONFLICT(user_id) DO UPDATE SET
               totp_secret = excluded.totp_secret, enabled = 0, last_totp_step = -1""",
            (user["id"], crypto_svc.encrypt_secret(secret)),
        )
    return jsonify({"provisioning_uri": uri, "secret": secret})


@app.post("/api/mfa/enable")
@require_role()
def api_mfa_enable():
    from services import crypto as crypto_svc
    user = current_user()
    code = str((request.get_json(silent=True) or {}).get("code") or "")
    with db() as conn:
        row = conn.execute(
            "SELECT totp_secret, enabled FROM mfa_settings WHERE user_id = ?", (user["id"],)
        ).fetchone()
    if not row or row["enabled"]:
        return jsonify({"error": "Pokreni postavljanje MFA-e prije aktivacije."}), 400
    secret = crypto_svc.decrypt_secret(row["totp_secret"])
    if mfa_service.totp_counter(secret, code) is None:
        return jsonify({"error": "Neispravan TOTP kod."}), 401
    codes = mfa_service.generate_backup_codes()
    hashes = [mfa_service.hash_backup_code(c) for c in codes]
    with db() as conn:
        conn.execute(
            "UPDATE mfa_settings SET enabled = 1, backup_code_hashes = ? WHERE user_id = ?",
            (json.dumps(hashes), user["id"]),
        )
    audit(user["id"], "mfa_enabled")
    return jsonify({"ok": True, "backup_codes": codes})


@app.post("/api/mfa/verify")
def api_mfa_verify():
    from services import crypto as crypto_svc
    user = current_user()
    if user and not _csrf_valid():
        return jsonify({"error": "Nedostaje ili je neispravan CSRF token."}), 403
    pending = None
    if not user:
        uid, until = session.get("mfa_user_id"), float(session.get("mfa_until") or 0)
        if isinstance(uid, int) and time.time() <= until:
            pending = uid
        else:
            return jsonify({"error": "Prijava je obavezna."}), 401
    target_id = user["id"] if user else pending
    code = str((request.get_json(silent=True) or {}).get("code") or "")
    with db() as conn:
        row = conn.execute(
            """SELECT totp_secret, enabled, last_totp_step, backup_code_hashes
               FROM mfa_settings WHERE user_id = ? AND enabled = 1""", (target_id,)
        ).fetchone()
    if not row:
        return jsonify({"error": "MFA nije omogućena."}), 400
    secret = crypto_svc.decrypt_secret(row["totp_secret"])
    step = mfa_service.totp_counter(secret, code)
    hashes = parse_json(row["backup_code_hashes"], [])
    used_backup = mfa_service.match_backup_code(code, hashes) if step is None else None
    if step is None and used_backup is None:
        return jsonify({"error": "Neispravan TOTP ili backup kod."}), 401
    if step is not None and step <= int(row["last_totp_step"] or -1):
        return jsonify({"error": "TOTP kod je već iskorišten."}), 401
    if used_backup is not None:
        hashes.pop(used_backup)
    with db() as conn:
        conn.execute(
            "UPDATE mfa_settings SET last_totp_step = ?, backup_code_hashes = ? WHERE user_id = ?",
            (step if step is not None else int(row["last_totp_step"] or -1), json.dumps(hashes), target_id),
        )
    if not pending:
        return jsonify({"ok": True})
    session.clear()
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    expiry = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at, created_at, csrf_hash) VALUES (?, ?, ?, ?, ?)",
            (_hash_token(token), target_id, expiry, now(), _hash_token(csrf)),
        )
    resp = jsonify({"ok": True})
    resp.set_cookie("ui_session", token, httponly=True, samesite="Lax", max_age=12 * 3600)
    resp.set_cookie("ui_csrf", csrf, samesite="Lax", max_age=12 * 3600)
    return resp


@app.get("/api/users")
@require_role("admin")
def api_users():
    with db() as conn:
        rows = [row_dict(r) for r in conn.execute("SELECT id, username, role, is_active, created_at FROM users ORDER BY id")]
    return jsonify({"users": rows, "auth_enabled": AUTH_ENABLED})


@app.post("/api/users")
@require_role("admin")
def api_create_user():
    from werkzeug.security import generate_password_hash
    data = request.get_json(force=True) or {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    role = str(data.get("role") or "editor")
    if not username or len(password) < 6:
        return jsonify({"error": "Korisničko ime je obavezno, lozinka min. 6 znakova."}), 400
    if role not in ("admin", "editor", "viewer"):
        return jsonify({"error": "Nevažeća uloga."}), 400
    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (username, generate_password_hash(password), role, now()),
            )
            uid = cur.lastrowid
    except sqlite3.IntegrityError:
        return jsonify({"error": "Korisničko ime već postoji."}), 409
    audit(None, "user_created", {"username": username, "role": role})
    return jsonify({"id": uid, "username": username, "role": role}), 201


@app.get("/api/tenants")
@require_role("admin")
def api_tenants():
    with db() as conn:
        rows = conn.execute("SELECT id, name, created_at FROM tenants ORDER BY id").fetchall()
    return jsonify({"tenants": [row_dict(r) for r in rows]})


@app.post("/api/tenants")
@require_role("admin")
def api_tenant_create():
    name = str((request.get_json(silent=True) or {}).get("name") or "").strip()
    try:
        with db() as conn:
            tenant = tenant_service.create_tenant(conn, name)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    audit(None, "tenant_created", {"tenant_id": tenant["id"]})
    return jsonify(tenant), 201


@app.post("/api/tenants/<int:tenant_id>/users/<int:user_id>")
@require_role("admin")
def api_tenant_assign(tenant_id: int, user_id: int):
    with db() as conn:
        if not conn.execute("SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)).fetchone():
            return jsonify({"error": "Tenant ne postoji."}), 404
        if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
            return jsonify({"error": "Korisnik ne postoji."}), 404
        conn.execute("UPDATE users SET tenant_id = ? WHERE id = ?", (tenant_id, user_id))
    audit(None, "tenant_assigned", {"tenant_id": tenant_id, "user_id": user_id})
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Stranice
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return render_template("index.html")


@app.get("/report/<int:job_id>")
def report_page(job_id: int):
    """Samostalni, print-ready izvještaj o uvozu."""
    denied = _deny_foreign_job(job_id)
    if denied:
        return denied
    payload = job_payload(job_id)
    if not payload:
        return "Izvještaj ne postoji.", 404
    counts: dict[str, int] = {}
    for row in payload["rows"]:
        status = row.get("status") or "pending"
        counts[status] = counts.get(status, 0) + 1
    summary = payload["job"].get("summary") or {}
    document = summary.get("document") or {}
    rules = summary.get("inferred_rules") or (payload.get("template") or {}).get("rules_text") or ""

    source_columns: list[str] = list(document.get("columns") or [])
    for row in payload["rows"]:
        for key in (row.get("raw_row") or {}).keys():
            if key != "source_row" and key not in source_columns:
                source_columns.append(key)
    target_columns: list[str] = []
    for row in payload["rows"]:
        for key in (row.get("mapped_payload") or {}).keys():
            if key not in target_columns:
                target_columns.append(key)

    return render_template(
        "report.html",
        job=payload,
        job_id=job_id,
        counts=counts,
        summary=summary,
        document=document,
        rules=rules,
        rules_preview=summary.get("rules_preview") or rules_to_text(rules),
        notes=summary.get("notes") or [],
        source_columns=source_columns[:6],
        target_columns=target_columns[:6],
    )


@app.get("/demo/target-form")
def demo_target_form():
    """Lažna 'druga aplikacija' u koju se upisuje — vidi se uživo tijekom izvršavanja."""
    return render_template("demo_form.html")


@app.get("/extension/<path:filename>")
def chrome_extension_file(filename: str):
    """Datoteke Chrome/Edge dodatka (korisno za provjeru i preuzimanje)."""
    return send_from_directory(BASE_DIR / "extension", filename)


@app.get("/extension-firefox/<path:filename>")
def firefox_extension_file(filename: str):
    """Datoteke Firefox dodatka (manifest.json se učitava u about:debugging)."""
    return send_from_directory(BASE_DIR / "extension-firefox", filename)


# ---------------------------------------------------------------------------
# Konfiguracija: ciljevi i predlošci
# ---------------------------------------------------------------------------

@app.get("/api/config")
def api_config():
    with db() as conn:
        targets = [row_dict(r) for r in conn.execute("SELECT * FROM targets WHERE is_active = 1 ORDER BY id")]
        templates = [row_dict(r) for r in conn.execute("SELECT * FROM templates ORDER BY id")]
    for t in targets:
        t["api_key_masked"] = mask_secret(t.pop("encrypted_api_key", ""))
        t["target_schema"] = parse_json(t.pop("target_schema_json", "[]"), [])
        t["target_config"] = parse_json(t.pop("target_config_json", "{}"), {})
    for t in templates:
        t["column_aliases"] = parse_json(t.pop("column_aliases_json", "{}"), {})
    return jsonify({"targets": targets, "templates": templates})


@app.post("/api/targets")
def api_create_target():
    data = request.get_json(force=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Naziv cilja je obavezan."}), 400
    schema = data.get("target_schema", [])
    config = data.get("target_config", {})
    if not isinstance(config, dict):
        config = {}
    tenant_id = None
    user = current_user()
    if AUTH_ENABLED and user and user["id"] > 0:
        try:
            with db() as conn:
                tenant_id = tenant_service.tenant_for_user(conn, user["id"])
        except Exception:
            tenant_id = None
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO targets
               (name, driver, target_url, encrypted_api_key, target_schema_json, target_config_json, created_at, tenant_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                str(data.get("driver") or "demo_form"),
                str(data.get("target_url") or ""),
                encrypt_secret(str(data.get("api_key") or "")),
                json.dumps(schema, ensure_ascii=False),
                json.dumps(config, ensure_ascii=False),
                now(),
                tenant_id,
            ),
        )
        target_id = cur.lastrowid
    audit(None, "target_created", {"name": name, "driver": data.get("driver")})
    return jsonify({"id": target_id}), 201


@app.post("/api/targets/<int:target_id>/test")
def api_test_target(target_id: int):
    """Health check veze prema ciljnoj aplikaciji (ne šalje prave podatke)."""
    data = request.get_json(silent=True) or {}
    apply_target_overrides(target_id, target_overrides(data))
    with db() as conn:
        target = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if not target:
        return jsonify({"ok": False, "error": "Cilj ne postoji."}), 404

    driver = target["driver"]
    result: dict[str, Any] = {"ok": True, "driver": driver, "checks": []}
    secret = decrypt_secret(target["encrypted_api_key"])
    has_key = bool(secret)
    result["checks"].append({
        "name": "API ključ", "ok": driver in ("google_sheets", "browser_extension", "desktop_agent") or has_key,
        "detail": "postavljen" if has_key else "nije potreban za ovaj kanal",
    })

    url = target["target_url"] or ""
    if driver == "google_sheets":
        cfg = google_target_config(row_dict(target) or {})
        sid = cfg.get("spreadsheet_id") or ""
        result["checks"].append({"name": "ID tablice", "ok": bool(sid), "detail": sid or "nedostaje"})
        if sid and has_key:
            check = sheets_test_connector(secret, cfg)
            result["checks"].append({
                "name": "Google Sheets veza", "ok": bool(check.get("ok")),
                "detail": check.get("error") or f"Zaglavlje: {', '.join(check.get('header') or []) or 'prazno'}",
            })
            if not check.get("ok"):
                result["ok"] = False
        elif sid:
            result["checks"].append({"name": "Google Sheets veza", "ok": False,
                                     "detail": "Dodaj OAuth token ili JSON servisnog računa."})
            result["ok"] = False
    elif driver == "desktop_agent":
        cfg = desktop_target_config(row_dict(target) or {})
        status, error = desktop_agent.health(cfg, secret)
        if error:
            result["checks"].append({"name": "Desktop Agent", "ok": False, "detail": error[:200]})
            result["ok"] = False
        else:
            result["checks"].append({
                "name": "Desktop Agent", "ok": bool(status.get("ok")),
                "detail": status.get("detail") or "aktivan",
            })
            result["ok"] = bool(status.get("ok"))
            window = str(cfg.get("window_title") or "")
            try:
                wins, werror = desktop_agent.windows(cfg, secret)
                match = next((w for w in wins if str(cfg.get("hwnd") or "") and
                              str(w.get("hwnd")) == str(cfg["hwnd"])), None)
                if not match and window:
                    match = next((w for w in wins if window.lower() in str(w.get("title", "")).lower()), None)
                if match:
                    result["checks"].append({"name": "Ciljni prozor", "ok": True,
                                             "detail": f"{match['title']} (hwnd {match['hwnd']})"})
                else:
                    result["checks"].append({
                        "name": "Ciljni prozor", "ok": not bool(cfg.get("hwnd") or window),
                        "detail": werror or (f"Nema prozora '{window}'" if window else "koristi aktivni prozor"),
                    })
                    if cfg.get("hwnd") or window:
                        result["ok"] = False
            except Exception as exc:
                result["checks"].append({"name": "Ciljni prozor", "ok": False, "detail": str(exc)[:160]})
                result["ok"] = False
    elif driver == "api" and url.startswith(("http://", "https://")):
        try:
            req = urllib.request.Request(url, method="HEAD")
            if has_key:
                req.add_header("Authorization", f"Bearer {secret}")
            with _safe_urlopen(req, timeout=8, allow_private=bool(os.environ.get("UI_WEBHOOK_ALLOW_PRIVATE"))) as resp:
                status = resp.status
            result["checks"].append({"name": "Ciljni URL", "ok": status < 400, "detail": f"HTTP {status}"})
        except Exception as exc:
            result["checks"].append({"name": "Ciljni URL", "ok": False, "detail": str(exc)[:160]})
            result["ok"] = False
    else:
        result["checks"].append({"name": "Ciljni URL", "ok": driver != "api",
                                 "detail": url or "nije potreban za ovaj driver"})

    schema = parse_json(target["target_schema_json"], [])
    needs_schema = driver not in ("google_sheets", "browser_extension", "desktop_agent")
    result["checks"].append({
        "name": "Ciljna shema",
        "ok": bool(schema) or not needs_schema,
        "detail": f"{len(schema)} polja" if schema else "AI čita cilj uživo" if not needs_schema else "nema polja",
    })
    if needs_schema and not schema:
        result["ok"] = False
    return jsonify(result)


@app.post("/api/targets/<int:target_id>/google-header")
def api_google_header(target_id: int):
    """Čita zaglavlje Google Sheets cilja bez slanja podataka."""
    data = request.get_json(silent=True) or {}
    apply_target_overrides(target_id, target_overrides(data))
    with db() as conn:
        target = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if not target:
        return jsonify({"error": "Cilj ne postoji."}), 404
    secret = decrypt_secret(target["encrypted_api_key"])
    if not secret:
        return jsonify({"error": "Dodaj OAuth token ili JSON servisnog računa."}), 400
    cfg = google_target_config(row_dict(target) or {})
    token, error = _resolve_sheet_token(secret)
    if error:
        return jsonify({"error": error}), 400
    header, error = sheets_read_header(cfg, token)
    if error:
        return jsonify({"error": error}), 400
    return jsonify({"header": header, "spreadsheet_id": cfg.get("spreadsheet_id", ""), "sheet": cfg.get("sheet", "")})


@app.post("/api/targets/<int:target_id>/desktop/windows")
def api_desktop_windows(target_id: int):
    """Popis otvorenih prozora lokalnog računala (preko Desktop Agenta)."""
    data = request.get_json(silent=True) or {}
    apply_target_overrides(target_id, target_overrides(data))
    with db() as conn:
        target = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if not target:
        return jsonify({"error": "Cilj ne postoji."}), 404
    cfg = desktop_target_config(row_dict(target) or {})
    items, error = desktop_agent.windows(cfg, decrypt_secret(target["encrypted_api_key"]))
    if error:
        return jsonify({"error": error}), 400
    return jsonify({"windows": items})


@app.post("/api/targets/<int:target_id>/desktop/scan")
def api_desktop_scan(target_id: int):
    """Skenira UI kontrole prozora i opcionalno sprema shemu cilja."""
    data = request.get_json(silent=True) or {}
    apply_target_overrides(target_id, target_overrides(data))
    with db() as conn:
        target = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if not target:
        return jsonify({"error": "Cilj ne postoji."}), 404
    cfg = desktop_target_config(row_dict(target) or {})
    fields, error = desktop_agent.scan(
        cfg,
        decrypt_secret(target["encrypted_api_key"]),
        hwnd=data.get("hwnd") or cfg.get("hwnd"),
        window_title=str(data.get("window_title") or cfg.get("window_title") or ""),
    )
    if error:
        return jsonify({"error": error}), 400
    if data.get("save_schema"):
        with db() as conn:
            conn.execute("UPDATE targets SET target_schema_json = ? WHERE id = ?",
                         (json.dumps(fields, ensure_ascii=False), target_id))
        audit(None, "desktop_schema_synced", {"target_id": target_id, "fields": len(fields)})
    return jsonify({"fields": fields, "count": len(fields)})


@app.get("/api/health")
def api_health():
    checks = []
    with db() as conn:
        checks.append({"name": "Baza", "ok": True, "detail": str(DB_PATH.name)})
    status = provider_status({
        "provider": get_ai_settings().get("provider", ""),
        "api_key": get_ai_settings().get("api_key", ""),
        "model": get_ai_settings().get("model", ""),
        "endpoint": get_ai_settings().get("endpoint", ""),
    })
    checks.append({"name": "AI model", "ok": True, "detail": status["detail"]})
    with db() as conn:
        token = conn.execute("SELECT 1 FROM extension_tokens WHERE expires_at > ? LIMIT 1", (now(),)).fetchone()
    checks.append({"name": "Browser ekstenzija", "ok": bool(token),
                   "detail": "povezana" if token else "nije povezana (nije obavezno)"})
    agent, agent_error = desktop_agent.health(desktop_target_config({}))
    checks.append({
        "name": "Desktop Agent", "ok": bool(agent.get("ok")),
        "detail": agent.get("detail") if agent else "nije pokrenut (nije obavezno): " + agent_error[:80],
    })
    optional = {"Browser ekstenzija", "Desktop Agent"}
    return jsonify({"ok": all(c["ok"] for c in checks if c["name"] not in optional),
                    "checks": checks, "dependencies": telemetry.health_dependencies()})


@app.get("/api/metrics")
@require_role("admin")
def api_metrics():
    snapshot = telemetry.metrics_snapshot()
    if request.args.get("format") == "json":
        return jsonify(snapshot["json"])
    return snapshot["text"], 200, {
        "Content-Type": "text/plain; version=0.0.4; charset=utf-8"
    }


@app.get("/api/telemetry")
@require_role("admin")
def api_telemetry():
    return jsonify({"items": telemetry.get_telemetry(
        job_id=request.args.get("job_id", type=int),
        limit=request.args.get("limit", 100, type=int) or 100,
    )})


@app.get("/api/ai/models")
def api_ai_models():
    """Popis besplatnih modela i trenutačne postavke (ključ je maskiran)."""
    settings = get_ai_settings()
    active = provider_status({
        "provider": settings.get("provider", ""),
        "api_key": settings.get("api_key", ""),
        "model": settings.get("model", ""),
        "endpoint": settings.get("endpoint", ""),
    })
    return jsonify({
        "models": [{"id": key, **value} for key, value in FREE_MODELS.items()],
        "settings": {
            "provider": settings.get("provider", ""),
            "model": settings.get("model", ""),
            "endpoint": settings.get("endpoint", ""),
            "has_key": bool(settings.get("api_key")),
            "key_masked": mask_plain(settings.get("api_key", "")),
        },
        "active": active,
    })


@app.post("/api/ai/settings")
def api_ai_settings_save():
    """Sprema izbor besplatnog modela; prazan provider = ugrađeni DocumentAI."""
    data = request.get_json(force=True) or {}
    provider = str(data.get("provider") or "").strip().lower()
    if provider and provider not in FREE_MODELS:
        return jsonify({"error": "Nepoznat provider."}), 400

    preset = FREE_MODELS.get(provider, {})
    model = str(data.get("model") or preset.get("model") or "").strip()
    endpoint = str(data.get("endpoint") or preset.get("endpoint") or "").strip()
    values = {
        "provider": provider,
        "model": model,
        "endpoint": endpoint,
    }
    with db() as conn:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO ai_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        # Prazno polje u UI-ju = zadrži ključ; samo clear_key ga stvarno briše.
        key = str(data.get("api_key") or "").strip()
        if data.get("clear_key") or key:
            conn.execute(
                "INSERT INTO ai_settings (key, value) VALUES ('api_key', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (encrypt_secret(key) if key else "",),
            )
    audit(None, "ai_settings_updated", {"provider": provider or "DocumentAI", "model": model})
    return jsonify({"ok": True, "active": provider_status({
        "provider": provider,
        "api_key": get_ai_settings().get("api_key", ""),
        "model": model,
        "endpoint": endpoint,
    })})


# ---------------------------------------------------------------------------
# Upload -> AI -> Review
# ---------------------------------------------------------------------------

@app.post("/api/upload/stream")
def api_upload_stream():
    """Batch-uvoz velikih XLSX/CSV/PDF datoteka (low-memory parser)."""
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "Odaberi datoteku."}), 400
    filename = str(upload.filename)
    try:
        data = upload.read()
        scan = scan_bytes(data, filename)
        if not scan["ok"]:
            return jsonify({"error": "Datoteka nije prošla sigurnosnu provjeru: "
                            + "; ".join(scan["findings"][:5])}), 400
        dedupe = parse_json(request.form.get("dedupe_key") or "[]", [])
        if not isinstance(dedupe, list):
            dedupe = []
        batches = iter_table_rows(
            io.BytesIO(data), filename,
            sheet=request.form.get("sheet") or None,
            batch_size=int(request.form.get("batch_size", 1000)),
        )
        job_id, count = _create_job_from_stream(
            batches, filename,
            request.form.get("target_id", type=int),
            request.form.get("template_id", type=int),
            dedupe_fields=dedupe,
        )
    except (ValueError, OSError, UnicodeError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Streaming uvoz nije uspio: {exc}"}), 500
    return jsonify({"job_id": job_id, "rows": count, "streamed": True}), 201


@app.post("/api/upload")
def api_upload():
    target_id = request.form.get("target_id", type=int)
    template_id = request.form.get("template_id", type=int)
    filename = "primjer.csv"
    sheet = request.form.get("sheet") or None

    # Robustnost: ako klijent ne pošalje cilj/predložak, uzmi prvi aktivni.
    with db() as conn:
        if not target_id:
            scope, params = _tenant_scope(conn)
            extra = f" AND {scope}" if scope else ""
            row = conn.execute(
                f"SELECT id FROM targets WHERE is_active = 1{extra} ORDER BY id LIMIT 1", params
            ).fetchone()
            target_id = row["id"] if row else None
        if not template_id:
            row = conn.execute("SELECT id FROM templates ORDER BY id LIMIT 1").fetchone()
            template_id = row["id"] if row else None

    # Konfiguracija cilja iz UI-ja sprema se prije uvoza (novi cilj ili izmjena postojećeg).
    form_config = parse_json(request.form.get("target_config") or "{}", {})
    if not isinstance(form_config, dict):
        form_config = {}
    new_name = str(request.form.get("new_target_name") or "").strip()
    form_key = str(request.form.get("api_key") or "").strip()
    form_driver = str(request.form.get("driver") or "").strip()
    form_url = str(request.form.get("target_url") or "").strip()
    with db() as conn:
        if new_name:
            cur = conn.execute(
                """INSERT INTO targets
                   (name, driver, target_url, encrypted_api_key, target_schema_json, target_config_json,
                    tenant_id, created_at)
                   VALUES (?, ?, ?, ?, '[]', ?, ?, ?)""",
                (new_name, form_driver or "demo_form", form_url, encrypt_secret(form_key),
                 json.dumps(form_config, ensure_ascii=False), _tenant_id_for_request(conn), now()),
            )
            target_id = cur.lastrowid
        elif target_id:
            updates: dict[str, Any] = {}
            if form_driver:
                updates["driver"] = form_driver
            if "target_url" in request.form:
                updates["target_url"] = form_url
            if form_config:
                updates["target_config_json"] = json.dumps(form_config, ensure_ascii=False)
            if form_key:
                updates["encrypted_api_key"] = encrypt_secret(form_key)
            if updates:
                assignments = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(f"UPDATE targets SET {assignments} WHERE id = ?", (*updates.values(), target_id))

    if "file" in request.files and request.files["file"].filename:
        f = request.files["file"]
        filename = f.filename
        data = f.read()
        scan = scan_bytes(data, filename)
        if not scan["ok"]:
            return jsonify({"error": "Datoteka nije prošla sigurnosnu provjeru: "
                            + "; ".join(scan["findings"][:5])}), 400
        rows, sheets, used_sheet = parse_table(data, filename, sheet)
    else:
        rows, sheets, used_sheet = sample_rows(), [], None

    if not rows:
        return jsonify({"error": "Nije pronađen nijedan red podataka. Provjeri datoteku i list (sheet)."}), 400

    dedupe_fields = parse_json(request.form.get("dedupe_key") or "[]", [])
    if not isinstance(dedupe_fields, list):
        dedupe_fields = []
    dry_run = request.form.get("dry_run") in ("1", "true", "True", "on")
    with db() as conn:
        tenant_id = _tenant_id_for_request(conn)
        cur = conn.execute(
            """INSERT INTO import_jobs
               (target_id, template_id, source_filename, sheet_name, status, dedupe_key_json, dry_run,
                tenant_id, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'uploaded', ?, ?, ?, ?, ?)""",
            (target_id, template_id, filename, used_sheet,
             json.dumps(dedupe_fields, ensure_ascii=False), int(dry_run), tenant_id, now(), now()),
        )
        job_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO import_job_rows
               (import_job_id, source_row_number, raw_row_json, status, updated_at)
               VALUES (?, ?, ?, 'pending', ?)""",
            [(job_id, r["source_row_number"] if "source_row_number" in r else r["source_row"],
              json.dumps(r, ensure_ascii=False, default=str), now()) for r in rows],
        )

    audit(job_id, "uploaded", {"filename": filename, "sheet": used_sheet, "rows": len(rows), "target_id": target_id})
    return jsonify({"job_id": job_id, "rows": len(rows), "sheets": sheets, "sheet": used_sheet,
                    "target_id": target_id}), 201


@app.post("/api/jobs/<int:job_id>/analyze")
def api_analyze(job_id: int):
    if not job_payload(job_id):
        return jsonify({"error": "Posao ne postoji."}), 404
    with db() as conn:
        conn.execute("UPDATE import_jobs SET status = 'mapping', updated_at = ? WHERE id = ?", (now(), job_id))
    try:
        result = perform_mapping(job_id)
    except Exception as exc:
        with db() as conn:
            conn.execute("UPDATE import_jobs SET status = 'uploaded', updated_at = ? WHERE id = ?", (now(), job_id))
        audit(job_id, "ai_failed", {"error": str(exc)})
        return jsonify({"error": f"AI mapiranje nije uspjelo: {exc}"}), 500
    return jsonify({
        "job_id": job_id,
        "source": result["source"],
        "model": result["source"],
        "document": result["profile"],
        "plan": result["plan"],
        "status": "review",
    })


@app.post("/api/jobs/<int:job_id>/apply-plan")
def api_apply_plan(job_id: int):
    data = request.get_json(force=True) or {}
    if "records" not in data:
        return jsonify({"error": "Nedostaje 'records'."}), 400
    apply_plan(job_id, data)
    audit(job_id, "plan_applied_manually")
    return jsonify({"ok": True})


@app.post("/api/jobs/<int:job_id>/rows/bulk")
def api_bulk_rows(job_id: int):
    data = request.get_json(force=True) or {}
    row_ids = [int(x) for x in data.get("row_ids", [])]
    action = data.get("action")
    if not row_ids or action not in ("approve", "skip", "set_field", "reset", "revoke"):
        return jsonify({"error": "Neispravan zahtjev."}), 400

    touched: list = []
    before_statuses: dict[int, str] = {}
    reapproval_required = False
    with db() as conn:
        for rid in row_ids:
            row = conn.execute("SELECT * FROM import_job_rows WHERE id = ? AND import_job_id = ?", (rid, job_id)).fetchone()
            if not row:
                continue
            previous = str(row["status"] or "")
            if action == "revoke" and previous not in ("approved", "failed"):
                continue
            touched.append(row)
            before_statuses[int(rid)] = previous
            payload = parse_json(row["mapped_payload_json"], {})
            if action == "set_field" and data.get("field"):
                payload[str(data["field"])] = data.get("value")
            # Opoziv ili izmjena već neuspjelog/finished reda uvijek vraća
            # na provjeru — bez eksplicitnog odobrenja nema novog upisa.
            force_review = action == "revoke" or (
                action == "set_field" and previous in ("failed", "filled")
            )
            reapproval_required = reapproval_required or force_review
            status = {
                "approve": "approved",
                "skip": "skipped",
                "reset": "pending",
                "revoke": "pending",
                "set_field": "pending" if force_review else (
                    "approved" if not row["needs_review"] else "needs_review"
                ),
            }[action]
            needs_review = 1 if force_review else (
                0 if action in ("approve", "skip", "set_field") else int(row["needs_review"] or 0)
            )
            conn.execute(
                """UPDATE import_job_rows SET mapped_payload_json = ?, status = ?, skip_row = ?,
                   needs_review = ?, override_note = ?, updated_at = ? WHERE id = ?""",
                (
                    json.dumps(payload, ensure_ascii=False, default=str), status,
                    int(action == "skip"), needs_review,
                    (data.get("override_note") or row["override_note"] or None), now(), rid,
                ),
            )
    if action == "revoke":
        cancelled = _queue().cancel_by_job(job_id)
        audit(job_id, "approval_revoked", {
            "row_ids": sorted(before_statuses), "before": before_statuses,
            "queue_cancelled": cancelled,
        })
    if action in ("approve", "set_field") and not reapproval_required:
        with db() as conn:
            job = conn.execute("SELECT target_id, column_mapping_json FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
            cfg = {}
            if job and job["target_id"]:
                target_row = conn.execute("SELECT target_config_json FROM targets WHERE id = ?", (job["target_id"],)).fetchone()
                cfg = parse_json(target_row["target_config_json"], {}) if target_row else {}
        if job:
            remember_mappings(job["target_id"], parse_json(job["column_mapping_json"], []), len(row_ids))
            if action == "set_field" and data.get("field"):
                learned = learn_field_override(job["target_id"], touched, str(data["field"]), data.get("value"))
                if learned:
                    audit(job_id, "mapping_learned_from_correction", {
                        "field": str(data["field"]), "columns": learned,
                    })
            threshold = str(cfg.get("auto_approve_threshold") or "off")
            if threshold != "off":
                levels = ["high"] if threshold == "high" else ["high", "medium"]
                with db() as conn:
                    conn.execute(
                        f"""UPDATE import_job_rows SET status = 'approved', updated_at = ?
                            WHERE import_job_id = ? AND status = 'pending' AND needs_review = 0
                              AND confidence IN ({','.join('?' for _ in levels)})""",
                        (now(), job_id, *levels),
                    )
    audit(job_id, "bulk_row_action", {"action": action, "count": len(row_ids), "field": data.get("field"),
                                      "note": data.get("override_note")})
    return jsonify({"updated": len(row_ids)})


@app.post("/api/jobs/<int:job_id>/mapping")
def api_set_mapping(job_id: int):
    """Ručno mapiranje stupac → polje (drag & drop u UI-ju)."""
    data = request.get_json(force=True) or {}
    raw_mapping = data.get("mapping")
    if not isinstance(raw_mapping, list):
        return jsonify({"error": "Očekuje se lista 'mapping'."}), 400
    mapping = []
    for item in raw_mapping:
        if not isinstance(item, dict):
            continue
        source, target = str(item.get("source") or item.get("excel_column") or "").strip(), \
            str(item.get("target") or item.get("target_field") or "").strip()
        if source and target:
            mapping.append({"excel_column": source, "target_field": target})
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    records = []
    for row in payload["rows"]:
        fields = dict(row.get("mapped_payload") or {})
        for item in mapping:
            if item["excel_column"] in (row.get("raw_row") or {}):
                fields[item["target_field"]] = row["raw_row"][item["excel_column"]]
        records.append({
            "source_row": row["source_row_number"], "fields_to_fill": fields,
            "skip_row": row["skip_row"], "already_exists": row["already_exists"],
            "needs_review": row["needs_review"], "confidence": row["confidence"],
            "reason": "Ručno mapiranje stupaca.",
        })
    apply_plan(job_id, {"column_mapping": mapping, "records": records,
                        "global_notes": ["Ručno mapiranje stupaca primijenjeno."]})
    remember_mappings(payload["job"].get("target_id"), mapping, len(records))
    audit(job_id, "mapping_set_manually", {"pairs": len(mapping)})
    return jsonify({"ok": True, "pairs": len(mapping)})


@app.get("/api/jobs/<int:job_id>")
def api_get_job(job_id: int):
    # ?rows=0 vraća samo metapodatke — UI zatim dohvaća retke stranicama
    # preko /api/jobs/<id>/rows (veliki uvozi ne prelaze cijelom mrežom).
    payload = job_payload(job_id, with_rows=request.args.get("rows", "1") != "0")
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    return jsonify(payload)


ROW_FILTERS = {
    "all": "",
    "review": "(needs_review = 1 OR confidence = 'low' OR status = 'needs_review')",
    "skipped": "(skip_row = 1 OR status = 'skipped')",
    "failed": "status = 'failed'",
    "approved": "status = 'approved'",
    "filled": "status = 'filled'",
    "pending": "status = 'pending'",
}


def paged_rows(
    job_id: int, *, offset: int = 0, limit: int = 200,
    filter_name: str = "all", search: str = "", ids_only: bool = False,
) -> dict[str, Any]:
    """Stranični dohvat redaka — UI ne šalje cijelu tablicu preko mreže."""
    where = ["import_job_id = ?"]
    params: list[Any] = [job_id]
    clause = ROW_FILTERS.get(filter_name, "")
    if clause:
        where.append(clause)
    if search:
        like = f"%{search}%"
        where.append("(raw_row_json LIKE ? OR mapped_payload_json LIKE ? OR reason LIKE ? "
                     "OR CAST(source_row_number AS TEXT) LIKE ?)")
        params.extend([like] * 4)
    sql_where = " AND ".join(where)
    with db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM import_job_rows WHERE {sql_where}", params
        ).fetchone()["c"]
        counts = dict(conn.execute(
            "SELECT status, COUNT(*) AS c FROM import_job_rows WHERE import_job_id = ? GROUP BY status", (job_id,)
        ).fetchall())
        overall = conn.execute(
            "SELECT COUNT(*) AS c FROM import_job_rows WHERE import_job_id = ?", (job_id,)
        ).fetchone()["c"]
        if ids_only:
            ids = [r["id"] for r in conn.execute(
                f"SELECT id FROM import_job_rows WHERE {sql_where} ORDER BY source_row_number", params
            ).fetchall()]
            return {"items": ids, "total": total, "overall": overall, "counts": counts,
                    "offset": offset, "limit": limit, "filter": filter_name, "search": search}
        rows = conn.execute(
            f"SELECT * FROM import_job_rows WHERE {sql_where} ORDER BY source_row_number LIMIT ? OFFSET ?",
            (*params, max(1, min(int(limit), 20000)), max(0, int(offset))),
        ).fetchall()
    items = []
    for r in rows:
        item = row_dict(r) or {}
        item["raw_row"] = parse_json(item.pop("raw_row_json", "{}"), {})
        item["mapped_payload"] = parse_json(item.pop("mapped_payload_json", "{}"), {})
        item["skipped_fields"] = parse_json(item.pop("skipped_fields_json", "[]"), [])
        item["validation"] = parse_json(item.pop("validation_json", "{}"), {})
        items.append(item)
    return {"items": items, "total": total, "overall": overall, "counts": counts,
            "offset": offset, "limit": limit, "filter": filter_name, "search": search}


@app.get("/api/jobs/<int:job_id>/rows")
def api_job_rows(job_id: int):
    if not get_job(db(), job_id):
        return jsonify({"error": "Posao ne postoji."}), 404
    return jsonify(paged_rows(
        job_id,
        offset=request.args.get("offset", 0, type=int) or 0,
        limit=request.args.get("limit", 200, type=int) or 200,
        filter_name=request.args.get("filter", "all") or "all",
        search=request.args.get("search", "") or "",
        ids_only=request.args.get("ids_only", "0") in ("1", "true", "yes"),
    ))


@app.get("/api/jobs")
def api_list_jobs():
    with db() as conn:
        scope, params = _tenant_scope(conn)
        where = f" WHERE {scope}" if scope else ""
        jobs = [row_dict(r) for r in conn.execute(
            f"SELECT * FROM import_jobs{where} ORDER BY id DESC LIMIT 50", params
        ).fetchall()]
    return jsonify({"jobs": jobs})


# ---------------------------------------------------------------------------
# Izvršavanje: demo forma / API / browser ekstenzija
# ---------------------------------------------------------------------------

def _write_to_demo_form(payload: dict[str, Any]) -> None:
    with db() as conn:
        row = conn.execute("SELECT values_json FROM demo_form_state WHERE id = 1").fetchone()
        values = parse_json(row["values_json"], [])
        values.append({"id": len(values) + 1, **payload, "upisano": now()})
        conn.execute("UPDATE demo_form_state SET values_json = ?, updated_at = ? WHERE id = 1",
                     (json.dumps(values, ensure_ascii=False), now()))


def _update_demo_form_record(
    values: dict[str, Any], key_fields: list[str], target_cfg: dict[str, Any]
) -> tuple[bool, str]:
    """Upsert u demo cilj s pravilima po polju (tko pobjeđuje kod sukoba)."""
    with db() as conn:
        row = conn.execute("SELECT values_json FROM demo_form_state WHERE id = 1").fetchone()
        records = parse_json(row["values_json"], []) if row else []
        wanted = _dedupe_key(values, key_fields)
        if not wanted:
            return False, "Nema ključa za ažuriranje."
        for index, existing in enumerate(records):
            if not isinstance(existing, dict) or _dedupe_key(existing, key_fields) != wanted:
                continue
            merged = merge_payload(existing, values, target_cfg)
            merged["upisano"] = now()
            records[index] = merged
            conn.execute("UPDATE demo_form_state SET values_json = ?, updated_at = ? WHERE id = 1",
                         (json.dumps(records, ensure_ascii=False, default=str), now()))
            return True, "Ažuriran postojeći zapis."
    return False, "Zapis s tim ključem nije pronađen."


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Blokira HTTP redirecte da spriječi SSRF/redirect-based bypass."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(
            newurl, code, f"Redirect blocked ({code})", headers, fp
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _safe_urlopen(req: urllib.request.Request, *, timeout: int,
                  allow_private: bool = False) -> Any:
    """urlopen bez redirecta; URL se ponovno provjerava prije poziva."""
    url = req.full_url
    safe, reason = is_safe_target_url(url, allow_private=allow_private)
    if not safe:
        raise ValueError(f"Nesiguran URL: {reason}")
    assert_safe_url_resolved(url, allow_private=allow_private)
    return _NO_REDIRECT_OPENER.open(req, timeout=timeout)


def _assert_fetch_url(url: str, allow_private: bool = False) -> None:
    """Provjera sintakse i DNS-a prije dohvaćanja vanjskog URL-a (SSRF)."""
    safe, reason = is_safe_target_url(url, allow_private=allow_private)
    if not safe:
        raise ValueError(f"Nesiguran URL: {reason}")
    assert_safe_url_resolved(url, allow_private=allow_private)


def _scoped_idempotency_key(job_id: int, row: Any, target: dict[str, Any],
                            payload: dict[str, Any], source_file: str = "",
                            method: str = "POST") -> str:
    """Stabilan ključ po retku, vezan uz cilj, metodu, izvor i sadržaj.

    Preneseno iz EXCEL Universal Transfer v4.3: isti red na isti endpoint s
    istim podacima zadržava ključ kroz retry, ali promjena URL-a, metode,
    izvorne datoteke ili vrijednosti polja stvara novi ključ.
    """
    identity = {
        "endpoint": str(target.get("target_url") or ""),
        "method": str(method or "POST").upper(),
        "source_file": str(source_file or ""),
        "source_row": int(row["source_row_number"]),
        "row_id": int(row["id"]),
        "fields": payload,
    }
    canonical = json.dumps(identity, ensure_ascii=False, sort_keys=True,
                           default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _response_detail(resp: Any, body: bytes) -> str:
    detail = f"HTTP {getattr(resp, 'status', '?')}"
    try:
        parsed = json.loads(body.decode("utf-8", "replace"))
        if isinstance(parsed, dict):
            for key in ("id", "message", "detail", "error"):
                if parsed.get(key):
                    return f"{detail}; {key}={parsed[key]}"
    except Exception:
        pass
    return detail


def _lookup_api_record(target: dict[str, Any], cfg: dict[str, Any],
                       row: dict[str, Any], payload: dict[str, Any]) -> tuple[bool, list[dict[str, Any]], str]:
    """Lookup za create/update/skip strategiju. Ambiguous match fail-closed."""
    lookup_url = str(cfg.get("lookup_url") or "").strip()
    lookup_field = str(cfg.get("lookup_field") or cfg.get("match_field") or "").strip()
    if not lookup_url or not lookup_field:
        return True, [], ""
    source_field = str(cfg.get("lookup_source_field") or lookup_field).strip()
    needle = row.get(source_field)
    if needle is None:
        needle = payload.get(source_field)
    if needle is None or str(needle).strip() == "":
        return False, [], f"Lookup preskočen: nedostaje vrijednost za '{source_field}'."

    method = str(cfg.get("lookup_method") or "GET").upper()
    allow_private = bool(cfg.get("allow_private_url"))
    try:
        if method == "GET":
            sep = "&" if "?" in lookup_url else "?"
            url = lookup_url + sep + urllib.parse.urlencode({lookup_field: str(needle)})
            req = urllib.request.Request(url, method="GET")
        else:
            body = json.dumps({lookup_field: needle}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(lookup_url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
        key = decrypt_secret(target.get("encrypted_api_key"))
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        with _safe_urlopen(req, timeout=15, allow_private=allow_private) as resp:
            raw = resp.read()
            data = json.loads(raw.decode("utf-8", "replace") or "[]")
    except urllib.error.HTTPError as exc:
        return False, [], f"Lookup HTTP {exc.code}"
    except Exception as exc:
        return False, [], f"Lookup greška: {str(exc)[:200]}"

    matches = data
    if isinstance(data, dict):
        for k in ("items", "results", "data", "rows"):
            if isinstance(data.get(k), list):
                matches = data[k]
                break
        else:
            matches = [data]
    if not isinstance(matches, list):
        matches = [matches]
    filtered = [m for m in matches if isinstance(m, dict) and str(m.get(lookup_field, "")) == str(needle)]
    if len(filtered) > 1:
        return False, filtered, f"Ambiguous lookup: {len(filtered)} zapisa za {lookup_field}={needle!r}"
    return True, filtered, ""


def _api_id_from_response(body: bytes, cfg: dict[str, Any]) -> str:
    path = str(cfg.get("response_id_path") or "id").strip()
    try:
        parsed = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return ""
    cur: Any = parsed
    for part in [p for p in path.split(".") if p]:
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return ""
    return "" if cur is None else str(cur)


def _write_to_api(
    target: dict[str, Any], payload: dict[str, Any], idempotency_key: str = "",
    row: dict[str, Any] | None = None, source_file: str = "", job_id: int = 0,
) -> tuple[bool, str]:
    cfg = parse_json(target.get("target_config_json"), {})
    if not isinstance(cfg, dict):
        cfg = {}
    url = str(target.get("target_url") or "").strip()
    allow_private = bool(cfg.get("allow_private_url"))
    try:
        safe, reason = is_safe_target_url(url, allow_private=allow_private)
        if not safe:
            return False, f"Nesiguran ciljni URL: {reason}"
        assert_safe_url_resolved(url, allow_private=allow_private)
    except ValueError as exc:
        return False, f"Nesiguran ciljni URL: {exc}"
    except Exception:
        if not url.startswith(("http://", "https://")):
            return False, "Ciljni URL nije valjan (nema http:// ili https://)."

    strategy = str(cfg.get("duplicate_strategy") or "create").lower()
    matches: list[dict[str, Any]] = []
    if strategy in ("update", "skip") and row is not None:
        ok, matches, detail = _lookup_api_record(target, cfg, row, payload)
        if not ok:
            return False, detail
        if not matches and strategy == "skip":
            return False, detail or "Lookup nije pronašao zapis za skip strategiju."
        if strategy == "skip" and matches:
            return True, f"Preskočeno: zapis već postoji ({detail or 'lookup match'})."

    method = "POST"
    endpoint = url
    if strategy == "update" and matches:
        match_id = matches[0].get(str(cfg.get("response_id_path") or "id").split(".")[0]) or matches[0].get("id")
        if not match_id:
            return False, "Update strategija: lookup zapis nema ID."
        endpoint = str(cfg.get("update_url_template") or url).replace("{id}", str(match_id))
        method = str(cfg.get("update_method") or "PUT").upper()

    # idempotency key mora pratiti stvarni endpoint/metodu
    if row is not None and not idempotency_key:
        idempotency_key = _scoped_idempotency_key(job_id, row, {"target_url": endpoint}, payload, source_file, method)

    key = decrypt_secret(target.get("encrypted_api_key"))
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {key}" if key else ""}
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    req = urllib.request.Request(endpoint, data=body, method=method, headers=headers)
    try:
        with _safe_urlopen(req, timeout=15, allow_private=allow_private) as resp:
            raw = resp.read()
            detail = _response_detail(resp, raw)
            if strategy == "create" and method == "POST":
                created_id = _api_id_from_response(raw, cfg)
                if created_id:
                    detail += f"; created_id={created_id}"
            return True, detail
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        detail = _response_detail(exc, raw)
        return False, detail
    except Exception as exc:
        return False, str(exc)[:200]


def _mark_rows(job_id: int, rows: list[sqlite3.Row], success: bool, detail: str) -> None:
    with db() as conn:
        conn.executemany(
            "UPDATE import_job_rows SET status = ?, error_message = ?, updated_at = ? WHERE id = ?",
            [("filled" if success else "failed", None if success else detail[:300], now(), r["id"]) for r in rows],
        )
    for row in rows:
        audit(job_id, "row_filled" if success else "row_failed",
              {"source_row": row["source_row_number"], "detail": detail}, row_id=row["id"])


def _skip_rows(job_id: int, rows: list[sqlite3.Row], detail: str) -> None:
    with db() as conn:
        conn.executemany(
            "UPDATE import_job_rows SET status = 'skipped', error_message = ?, updated_at = ? WHERE id = ?",
            [(detail[:300], now(), r["id"]) for r in rows],
        )
    for row in rows:
        audit(job_id, "row_skipped_duplicate", {"source_row": row["source_row_number"], "detail": detail},
              row_id=row["id"])


def _dedupe_key(values: dict[str, Any], fields: list[str]) -> str:
    parts = [str(values.get(f, "")).strip().lower() for f in fields]
    return "|".join(parts) if any(parts) else ""


def _existing_dedupe_keys(job_id: int, target: dict[str, Any], fields: list[str]) -> set[str]:
    """Ključevi koji već postoje u cilju (lokalno ili iz Google Sheetsa)."""
    if not fields:
        return set()
    keys: set[str] = set()
    driver = target.get("driver") or "demo_form"
    if driver == "demo_form":
        with db() as conn:
            row = conn.execute("SELECT values_json FROM demo_form_state WHERE id = 1").fetchone()
        for item in parse_json(row["values_json"], []) if row else []:
            if isinstance(item, dict):
                keys.add(_dedupe_key(item, fields))
    elif driver == "google_sheets":
        try:
            cfg = google_target_config(target)
            secret = decrypt_secret(target.get("encrypted_api_key"))
            token, error = _resolve_sheet_token(secret) if secret else ("", "")
            if not error:
                _, existing, error = sheets_read_rows(cfg, token)
                for item in existing:
                    keys.add(_dedupe_key(item, fields))
        except Exception as exc:
            audit(job_id, "dedupe_lookup_failed", {"error": str(exc)})
    return {k for k in keys if k}


def _save_snapshot(job_id: int, rows: list[sqlite3.Row], extra: dict[str, Any] | None = None) -> None:
    """Snimka stanja prije upisa, za naknadni undo."""
    with db() as conn:
        job = conn.execute("SELECT status, summary_json FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
        form = conn.execute("SELECT values_json FROM demo_form_state WHERE id = 1").fetchone()
    snapshot = {
        "job": {"status": job["status"] if job else "", "summary_json": job["summary_json"] if job else "{}"},
        "rows": [{"id": r["id"], "status": r["status"], "error_message": r["error_message"]} for r in rows],
        "demo_form_values": parse_json(form["values_json"], []) if form else [],
    }
    snapshot.update(extra or {})
    with db() as conn:
        conn.execute(
            """INSERT INTO job_snapshots (job_id, snapshot_json, created_at) VALUES (?, ?, ?)
               ON CONFLICT(job_id) DO UPDATE SET snapshot_json = excluded.snapshot_json, created_at = excluded.created_at""",
            (job_id, json.dumps(snapshot, ensure_ascii=False, default=str), now()),
        )


def _patch_snapshot(job_id: int, patch: dict[str, Any]) -> None:
    """Dopuni snimku nakon što cilj vrati informacije (npr. URL nove tablice)."""
    with db() as conn:
        row = conn.execute("SELECT snapshot_json FROM job_snapshots WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return
    snapshot = parse_json(row["snapshot_json"], {})
    snapshot.update(patch)
    with db() as conn:
        conn.execute("UPDATE job_snapshots SET snapshot_json = ? WHERE job_id = ?",
                     (json.dumps(snapshot, ensure_ascii=False, default=str), job_id))


# ---------------------------------------------------------------------------
# Prekid i timeout izvršavanja (kooperativni, bez nasilnog gašenja threada)
# ---------------------------------------------------------------------------

def _reset_execution_control(job_id: int) -> None:
    """Briše staru zastavicu prekida samo pri *novom* pokretanju posla."""
    with db() as conn:
        conn.execute(
            """UPDATE import_jobs SET cancel_requested = 0, cancel_requested_at = NULL,
                                      cancel_reason = NULL WHERE id = ?""", (job_id,)
        )


def _execution_control(job_id: int) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute(
            """SELECT status, cancel_requested, cancel_reason, timeout_seconds, started_at
               FROM import_jobs WHERE id = ?""", (job_id,)
        ).fetchone()
    if not row:
        return {}
    return {
        "status": row["status"],
        "cancel_requested": bool(row["cancel_requested"]),
        "cancel_reason": row["cancel_reason"] or "",
        "timeout_seconds": int(row["timeout_seconds"] or 0),
        "started_at": row["started_at"],
    }


def _stop_reason(control: dict[str, Any]) -> str:
    """``cancelled`` / ``timeout`` / ``missing`` ili prazno ako smije nastaviti."""
    if not control:
        return "missing"
    if control.get("cancel_requested"):
        return "cancelled"
    timeout = int(control.get("timeout_seconds") or 0)
    started = control.get("started_at")
    if timeout > 0 and started:
        try:
            start = datetime.fromisoformat(str(started))
            if (datetime.now(timezone.utc) - start).total_seconds() > timeout:
                return "timeout"
        except (ValueError, TypeError):
            pass
    return ""


def _control_check(job_id: int, control: dict[str, Any], last: list[float]) -> str:
    """Provjerava zastavicu najviše jednom u 250 ms (DB čitanje nije besplatno)."""
    monotonic = time.monotonic()
    if monotonic - last[0] < 0.25:
        return ""
    last[0] = monotonic
    return _stop_reason(_execution_control(job_id))


def _finalize_execution(job_id: int, driver: str, status: str, reason: str = "") -> None:
    """Zajednički završetak: status, sažetak, audit, telemetrija, obavijest."""
    with db() as conn:
        counts = dict(conn.execute(
            "SELECT status, COUNT(*) AS c FROM import_job_rows WHERE import_job_id = ? GROUP BY status",
            (job_id,),
        ).fetchall())
        summary_row = conn.execute("SELECT summary_json FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
    summary = parse_json(summary_row["summary_json"] if summary_row else None, {})
    if not isinstance(summary, dict):
        summary = {}
    summary["counts"] = counts
    if reason:
        summary["stop_reason"] = reason
    stamp = now()
    with db() as conn:
        conn.execute(
            """UPDATE import_jobs SET status = ?, summary_json = ?, finished_at = ?, updated_at = ?
               WHERE id = ?""",
            (status, json.dumps(summary, ensure_ascii=False, default=str), stamp, stamp, job_id),
        )
    audit(job_id, "execution_finished", {"driver": driver, "status": status,
                                          "counts": counts, "reason": reason or None})
    telemetry.trace(job_id, "execution_finished", status=status, counts=counts,
                    driver=driver, reason=reason or None)
    notify_service.notify(
        "job_completed" if status == "completed" else "job_failed",
        {"job_id": job_id, "status": status, "counts": counts,
         "driver": driver, "reason": reason or None},
    )


def _stop_execution(job_id: int, driver: str, reason: str) -> None:
    """Prekid → ``cancelled``, istek roka → ``failed`` (s razlogom u sažetku)."""
    _finalize_execution(job_id, driver, "failed" if reason == "timeout" else "cancelled", reason)


def _run_execution(job_id: int, delay_ms: int, timeout_seconds: int = 0) -> None:
    with _LOCK:
        payload = job_payload(job_id)
        if not payload:
            return
        job = payload["job"]
        target = payload["target"] or {}
        driver = target.get("driver") or "demo_form"

        # Prekid može stići i prije nego što thread uopće krene.
        control = _execution_control(job_id)
        reason = _stop_reason(control)
        if reason:
            _stop_execution(job_id, driver, reason)
            return

        timeout = max(0, int(timeout_seconds or control.get("timeout_seconds") or 0))
        stamp = now()
        with db() as conn:
            # Uvjet cancel_requested = 0 zatvara utrku između prekida i pokretanja:
            # ako je prekid stigao prije prelaska u 'running', ne kreći s upisom.
            cur = conn.execute(
                """UPDATE import_jobs SET status = 'running', timeout_seconds = ?,
                                          started_at = ?, finished_at = NULL, updated_at = ?
                   WHERE id = ? AND cancel_requested = 0""",
                (timeout, stamp, stamp, job_id),
            )
            rows = conn.execute(
                "SELECT * FROM import_job_rows WHERE import_job_id = ? AND status = 'approved' AND skip_row = 0 ORDER BY source_row_number",
                (job_id,),
            ).fetchall() if cur.rowcount else []
        if not cur.rowcount:
            current = _execution_control(job_id)
            if current.get("status") not in ("cancelled", "failed", "completed"):
                _stop_execution(job_id, driver, _stop_reason(current) or "cancelled")
            return
        control = _execution_control(job_id)
        last_check = [0.0]  # prva provjera uvijek čita zastavicu

        def _maybe_stop() -> str:
            return _control_check(job_id, control, last_check)

        reason = _maybe_stop()
        if reason:
            _stop_execution(job_id, driver, reason)
            return

        # Idempotnost prema već postojećem cilju (ne samo prema izvornim duplikatima).
        target_cfg = parse_json(target.get("target_config_json"), {})
        if not isinstance(target_cfg, dict):
            target_cfg = {}
        upsert_mode = is_upsert(target_cfg)
        key_fields = parse_json(job.get("dedupe_key_json"), [])
        if not isinstance(key_fields, list):
            key_fields = []
        update_ids: set[int] = set()
        if key_fields and rows:
            existing_keys = _existing_dedupe_keys(job_id, target, key_fields)
            keep, duplicates, updates = [], [], []
            for row in rows:
                key = _dedupe_key(parse_json(row["mapped_payload_json"], {}), key_fields)
                if key and key in existing_keys:
                    (updates if upsert_mode else duplicates).append(row)
                else:
                    keep.append(row)
                    if key:
                        existing_keys.add(key)
            rows = keep + updates
            update_ids = {r["id"] for r in updates}
            if duplicates:
                _skip_rows(job_id, duplicates, "Dupliciran ključ: red već postoji u cilju.")
        if update_ids:
            audit(job_id, "upsert_conflicts", {
                "rows": len(update_ids), "policy": conflict_description(target_cfg),
            })

        snapshot_extra: dict[str, Any] = {}
        if driver == "google_sheets":
            cfg = google_target_config(target)
            mode = str(cfg.get("mode") or "append").lower()
            snapshot_extra = {"sheets": {"mode": mode, "spreadsheet_id": cfg.get("spreadsheet_id"),
                                         "sheet": cfg.get("sheet"), "previous": []}}
            if mode != "new":
                try:
                    secret = decrypt_secret(target.get("encrypted_api_key"))
                    token, error = _resolve_sheet_token(secret) if secret else ("", "")
                    if not error:
                        header, _ = sheets_read_header(cfg, token)
                        _, previous, _ = sheets_read_rows(cfg, token)
                        snapshot_extra["sheets"]["previous"] = previous
                        snapshot_extra["sheets"]["header"] = header
                        first = len(previous) + 2 if previous else 2
                        snapshot_extra["sheets"]["start_row"] = first
                        snapshot_extra["sheets"]["end_row"] = first + max(0, len(rows) - 1)
                except Exception:
                    snapshot_extra["sheets"]["previous"] = []
        _save_snapshot(job_id, rows, snapshot_extra)

        audit(job_id, "execution_started", {"driver": driver, "rows": len(rows)})
        reason = _maybe_stop()
        if reason:
            _stop_execution(job_id, driver, reason)
            return

        if driver == "browser_extension":
            # Ekstenzija povlači odobrene retke i javlja rezultat preko /api/v1/extension/...
            pass
        elif driver == "google_sheets":
            reason = _maybe_stop()
            if reason:
                _stop_execution(job_id, driver, reason)
                return
            values = [parse_json(r["mapped_payload_json"], {}) for r in rows]
            cfg = google_target_config(target)
            secret = decrypt_secret(target.get("encrypted_api_key"))
            token, error = _resolve_sheet_token(secret) if secret else ("", "Nedostaju credentials za Google Sheets.")
            if error:
                _mark_rows(job_id, rows, False, error)
            elif values:
                mode = str(cfg.get("mode") or "append").lower()
                if mode == "new":
                    title = job.get("source_filename") or f"Universal Importer #{job_id}"
                    url, error = sheets_write_document(cfg, token, [], values, title=title)
                    if not error:
                        _patch_snapshot(job_id, {"sheets": {**snapshot_extra.get("sheets", {}), "created_url": url}})
                    detail = f"Novi dokument: {url}" if not error else error
                elif mode in ("update", "upsert"):
                    key_field = str(cfg.get("key_field") or (key_fields[0] if key_fields else ""))
                    if not key_field:
                        error, detail = True, "Za update/upsert odaberi ključno polje (dedupe key)."
                    else:
                        if update_ids:
                            previous = snapshot_extra.get("sheets", {}).get("previous") or []
                            by_key = {_dedupe_key(item, [key_field]): item for item in previous
                                      if isinstance(item, dict)}
                            values = [merge_payload(by_key.get(_dedupe_key(v, [key_field])), v, cfg)
                                      for v in values]
                        created, updated, error = sheets_upsert_rows(
                            cfg, token, key_field, values, write_header_if_missing=True
                        )
                        detail = f"Dodano {created}, ažurirano {updated} redaka." if not error else error
                else:
                    header, header_error = sheets_read_header(cfg, token)
                    if header_error and "prvom retku" not in header_error.lower():
                        error, detail = header_error, header_error
                    else:
                        written, error = sheets_append_rows(
                            cfg, token, header, values, write_header_if_missing=True
                        )
                        detail = f"Dodano {written} redaka u Google Sheets." if not error else error
                reason = _maybe_stop()
                if reason:
                    _stop_execution(job_id, driver, reason)
                    return
                _mark_rows(job_id, rows, not error, detail)
                audit(job_id, "google_sheets_execution", {"mode": cfg.get("mode"), "detail": detail})
        elif driver == "desktop_agent":
            reason = _maybe_stop()
            if reason:
                _stop_execution(job_id, driver, reason)
                return
            cfg = desktop_target_config(target)
            secret = decrypt_secret(target.get("encrypted_api_key"))
            batch = [{
                "row_id": r["id"],
                "source_row": r["source_row_number"],
                "values": parse_json(r["mapped_payload_json"], {}),
            } for r in rows]
            results, error = desktop_agent.fill(
                cfg, secret, rows=batch, submit=bool(cfg.get("submit_on_finish"))
            )
            reason = _maybe_stop()
            if reason:
                _stop_execution(job_id, driver, reason)
                return
            if error:
                _mark_rows(job_id, rows, False, error)
            else:
                by_id = {str(item.get("row_id")): item for item in results if isinstance(item, dict)}
                for row in rows:
                    item = by_id.get(str(row["id"])) or {}
                    failed = item.get("failed") or []
                    detail = ("Upisano u prozor: " + str(item.get("window_title") or cfg.get("window_title") or "aktivni")) \
                        if item.get("ok") else "; ".join(
                            f"{f.get('field')}: {f.get('error')}" for f in failed
                        ) or "Agent nije vratio rezultat za ovaj red."
                    _mark_rows(job_id, [row], bool(item.get("ok")), detail)
            audit(job_id, "desktop_agent_execution", {"rows": len(rows), "error": error or None})
        else:
            for row in rows:
                reason = _maybe_stop()
                if reason:
                    _stop_execution(job_id, driver, reason)
                    return
                time.sleep(max(0, delay_ms) / 1000.0)
                values = parse_json(row["mapped_payload_json"], {})
                if driver == "demo_form" and row["id"] in update_ids:
                    success, detail = _update_demo_form_record(values, key_fields, target_cfg)
                elif driver == "demo_form":
                    _write_to_demo_form(values)
                    success, detail = True, "Demo forma popunjena."
                else:
                    success, detail = _write_to_api(
                        target, values, row=row, source_file=job.get("source_filename") or "",
                        job_id=job_id,
                    )
                _mark_rows(job_id, [row], success, detail)

        _finalize_execution(job_id, driver,
                            "running" if driver == "browser_extension" else "completed")


def _execute_with_observability(job_id: int, delay_ms: int, timeout_seconds: int = 0) -> None:
    try:
        _run_execution(job_id, delay_ms, timeout_seconds)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        telemetry.log_event("job_failed", job_id=job_id, error=error)
        telemetry.trace(job_id, "execution_failed", error=error)
        notify_service.notify("job_failed", {
            "job_id": job_id, "status": "failed", "counts": {}, "error": error,
        })
        raise


def _requested_timeout(data: dict[str, Any]) -> int:
    """Rok iz zahtjeva ili env varijable; 1 s – 24 h."""
    raw = data.get("timeout_seconds", os.environ.get("UI_JOB_TIMEOUT_SECONDS", "900"))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 900
    return min(max(value, 1), 86400)


@app.post("/api/jobs/<int:job_id>/execute")
def api_execute(job_id: int):
    data = request.get_json(silent=True) or {}
    delay = min(max(int(data.get("delay_ms", 180)), 0), 2000)
    timeout = _requested_timeout(data)
    _reset_execution_control(job_id)
    thread = threading.Thread(target=_execute_with_observability,
                              args=(job_id, delay, timeout), daemon=True)
    thread.start()
    return jsonify({"started": True, "job_id": job_id, "timeout_seconds": timeout}), 202


@app.get("/api/jobs/<int:job_id>/control")
def api_job_control(job_id: int):
    """Trenutačno stanje prekida/roka za UI i klijente."""
    if not job_payload(job_id):
        return jsonify({"error": "Posao ne postoji."}), 404
    control = _execution_control(job_id)
    control["job_id"] = job_id
    control["stop_reason"] = _stop_reason(control)
    deadline = ""
    if control.get("started_at") and control.get("timeout_seconds"):
        try:
            start = datetime.fromisoformat(str(control["started_at"]))
            deadline = (start + timedelta(seconds=control["timeout_seconds"])).isoformat(timespec="seconds")
        except (ValueError, TypeError):
            pass
    control["deadline_at"] = deadline
    return jsonify(control)


@app.post("/api/jobs/<int:job_id>/cancel")
def api_job_cancel(job_id: int):
    """Kooperativni prekid posla: zastavica + prekid rednih poslova."""
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    job = payload["job"]
    status = str(job.get("status") or "")
    driver = (payload["target"] or {}).get("driver") or "demo_form"
    # browser_extension namjerno ostaje 'running' i ima finished_at — take
    # stanje je i dalje prekidivo dok ekstenzija nije predala sve rezultate.
    if status in ("completed", "failed", "cancelled") or (
        job.get("finished_at") and not (status == "running" and driver == "browser_extension")
    ):
        return jsonify({"error": f"Posao je već završio ({status}).", "status": status}), 409
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason") or "").strip()[:200]
    with db() as conn:
        cur = conn.execute(
            """UPDATE import_jobs SET cancel_requested = 1, cancel_requested_at = ?,
                                      cancel_reason = ? WHERE id = ?
               AND status NOT IN ('completed','failed','cancelled')""",
            (now(), reason, job_id),
        )
        if not cur.rowcount:
            return jsonify({"error": "Posao je već završio."}), 409
    queue_cancelled = _queue().cancel_by_job(job_id)
    # Ekstenzijski posao namjerno ostaje 'running' nakon pokretanja, pa ga
    # prekid mora sam zatvoriti; ostale poslove zatvara njihov thread.
    if status != "running" or driver == "browser_extension":
        with db() as conn:
            if driver == "browser_extension":
                conn.execute(
                    """UPDATE import_job_rows SET status = 'skipped', error_message = ?,
                                                updated_at = ?
                       WHERE import_job_id = ? AND status IN ('approved','running')""",
                    ("Prekinuo korisnik", now(), job_id),
                )
            else:
                running = conn.execute(
                    "SELECT id FROM import_job_rows WHERE import_job_id = ? AND status = 'running'", (job_id,)
                ).fetchall()
                if running:
                    conn.executemany(
                        "UPDATE import_job_rows SET status = 'approved', updated_at = ? WHERE id = ?",
                        [(now(), int(r["id"])) for r in running],
                    )
        _stop_execution(job_id, driver, "cancelled")
    audit(job_id, "job_cancel_requested", {
        "reason": reason, "queue_cancelled": queue_cancelled, "previous_status": status,
    })
    return jsonify({"ok": True, "job_id": job_id, "cancel_requested": True,
                    "queue_cancelled": queue_cancelled, "previous_status": status}), 202


def _dry_run_plan(job_id: int) -> dict[str, Any]:
    """Simulacija upisa: što bi se dogodilo bez ikakvih promjena u cilju."""
    payload = job_payload(job_id)
    if not payload:
        return {}
    job, target = payload["job"], payload["target"] or {}
    driver = target.get("driver") or "demo_form"
    cfg = google_target_config(target) if driver == "google_sheets" else \
        (parse_json(target.get("target_config_json"), {}) or {})
    mode = str(cfg.get("mode") or cfg.get("write_mode") or "append").lower()
    fields = parse_json(job.get("dedupe_key_json"), [])
    if not isinstance(fields, list):
        fields = []
    existing = _existing_dedupe_keys(job_id, target, fields)
    items: list[dict[str, Any]] = []
    counts: dict[str, int] = {"write": 0, "update": 0, "duplicate": 0, "skipped": 0}
    for row in payload["rows"]:
        if row["status"] not in ("approved", "running") or row["skip_row"]:
            counts["skipped"] += 1
            action = "skipped"
        else:
            values = row["mapped_payload"] or {}
            key = _dedupe_key(values, fields)
            seen = bool(key and key in existing)
            if not seen and key:
                existing.add(key)
            action = ("update" if mode in ("update", "upsert") else "duplicate") if seen else "write"
            counts[action] = counts.get(action, 0) + 1
        items.append({
            "row_id": row["id"], "source_row": row["source_row_number"], "action": action,
            "values": row["mapped_payload"], "validation": row.get("validation") or {},
        })
    return {"job_id": job_id, "driver": driver, "mode": mode, "dedupe_fields": fields,
            "conflict_policy": conflict_description(cfg), "items": items, "summary": counts}


@app.get("/api/jobs/<int:job_id>/dry-run")
def api_dry_run(job_id: int):
    plan = _dry_run_plan(job_id)
    if not plan:
        return jsonify({"error": "Posao ne postoji."}), 404
    audit(job_id, "dry_run", {"summary": plan["summary"]})
    return jsonify(plan)


@app.get("/api/undo/contracts")
def api_undo_contracts():
    """Javni ugovor: koji driver što može vratiti i pod kojim uvjetom."""
    driver = str(request.args.get("driver") or "").strip()
    if driver:
        return jsonify({"driver": driver, "contract": driver_undo.plan(driver)})
    return jsonify({"contracts": driver_undo.contracts(), "levels": list(driver_undo.LEVELS)})


@app.get("/api/jobs/<int:job_id>/undo-plan")
def api_job_undo_plan(job_id: int):
    """Undo plan za konkretan posao ( Bez izvršavanja kompenzacijske radnje)."""
    payload = job_payload(job_id, with_rows=False)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    with db() as conn:
        snap = conn.execute("SELECT snapshot_json FROM job_snapshots WHERE job_id = ?", (job_id,)).fetchone()
    snapshot = parse_json(snap["snapshot_json"], {}) if snap else {}
    target = payload["target"] or {}
    cfg = parse_json(target.get("target_config_json"), {}) or {}
    detail = driver_undo.plan(target.get("driver") or "demo_form", snapshot, cfg)
    detail["has_snapshot"] = bool(snap)
    detail["job_id"] = job_id
    return jsonify(detail)


def _api_undo_request(target: dict[str, Any], cfg: dict[str, Any],
                      snapshot: dict[str, Any]) -> tuple[bool, str]:
    """Kompenzacijski POST na ``target_config.undo_endpoint`` (isti SSRF okvir)."""
    url = str(cfg.get("undo_endpoint") or "").strip()
    if not url:
        return False, "Nije postavljen target_config.undo_endpoint."
    try:
        from services.security import is_safe_target_url
        allow_private = bool(cfg.get("allow_private_url"))
        safe, reason = is_safe_target_url(url, allow_private=allow_private)
        if not safe:
            return False, f"Nesiguran undo URL: {reason}"
        assert_safe_url_resolved(url, allow_private=allow_private)
    except ValueError as exc:
        return False, f"Nesiguran undo URL: {exc}"
    except Exception:
        if not url.startswith(("http://", "https://")):
            return False, "Undo URL nije valjan (nema http:// ili https://)."
    row_ids = sorted(int(r.get("id") or 0) for r in (snapshot.get("rows") or []))
    seed = f"undo:{int(snapshot.get('job_id') or 0)}:{','.join(str(i) for i in row_ids)}"
    key = "undo-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    body = json.dumps({"job_id": int(snapshot.get("job_id") or 0), "row_ids": row_ids,
                       "idempotency_key": key}, ensure_ascii=False).encode("utf-8")
    key_secret = decrypt_secret(target.get("encrypted_api_key"))
    headers = {"Content-Type": "application/json", "X-Idempotency-Key": key}
    if key_secret:
        headers["Authorization"] = f"Bearer {key_secret}"
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with _safe_urlopen(req, timeout=15, allow_private=allow_private) as resp:
            return resp.status < 400, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, str(exc)[:200]


@app.post("/api/jobs/<int:job_id>/undo")
def api_undo(job_id: int):
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    with db() as conn:
        snap = conn.execute("SELECT snapshot_json FROM job_snapshots WHERE job_id = ?", (job_id,)).fetchone()
    if not snap:
        return jsonify({"error": "Nema snimke prije upisa za ovaj posao."}), 404
    snapshot = parse_json(snap["snapshot_json"], {})
    snapshot.setdefault("job_id", job_id)
    target = payload["target"] or {}
    driver = target.get("driver") or "demo_form"
    cfg = parse_json(target.get("target_config_json"), {}) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    secret = decrypt_secret(target.get("encrypted_api_key")) if target.get("encrypted_api_key") else ""

    def _resolve_sheet_secret():
        return _resolve_sheet_token(secret) if secret else ("", "Nedostaju credentials.")

    outcome = driver_undo.undo(driver, snapshot, cfg, {
        "restore_demo": lambda values: _with_db_demo_restore(values),
        "resolve_token": _resolve_sheet_secret,
        "sheets_config": lambda: google_target_config(target),
        "sheets_delete": sheets_delete_spreadsheet,
        "sheets_upsert": sheets_upsert_rows,
        "sheets_clear": sheets_clear_range,
        "api_undo": lambda config, snap: _api_undo_request(
            target, config, {**snap, "job_id": job_id}
        ),
    })

    with db() as conn:
        conn.executemany(
            "UPDATE import_job_rows SET status = ?, error_message = ?, updated_at = ? WHERE id = ?",
            [(r.get("status") or "pending", r.get("error_message"), now(), int(r["id"]))
             for r in snapshot.get("rows") or []],
        )
        old = snapshot.get("job") or {}
        conn.execute("UPDATE import_jobs SET status = ?, summary_json = ?, updated_at = ? WHERE id = ?",
                     (old.get("status") or "uploaded", old.get("summary_json") or "{}", now(), job_id))
        conn.execute("DELETE FROM job_snapshots WHERE job_id = ?", (job_id,))
    contract = driver_undo.plan(driver, snapshot, cfg)
    audit(job_id, "undo", {"driver": driver, "note": outcome["note"],
                           "error": outcome["error"] or None, "method": outcome["method"]})
    body = {"ok": outcome["ok"], "note": outcome["note"], "error": outcome["error"] or None,
            "driver": driver, "method": outcome["method"], "level": contract["level"],
            "contract_supported": contract["supported"]}
    if not outcome["ok"]:
        return jsonify(body), 502
    return jsonify(body)


def _with_db_demo_restore(values: list[dict[str, Any]]) -> None:
    with db() as conn:
        conn.execute("UPDATE demo_form_state SET values_json = ?, updated_at = ? WHERE id = 1",
                     (json.dumps(values, ensure_ascii=False, default=str), now()))


@app.post("/api/jobs/<int:job_id>/replay")
def api_replay(job_id: int):
    """Kreira novi posao s istim retcima i postavkama, na (opcionalno) drugi cilj."""
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    data = request.get_json(silent=True) or {}
    old = payload["job"]
    target_id = int(data.get("target_id") or old.get("target_id") or 0) or None
    template_id = int(data.get("template_id") or old.get("template_id") or 0) or None
    with db() as conn:
        tenant_id = old.get("tenant_id") if _is_global_user() else _tenant_id_for_request(conn)
        cur = conn.execute(
            """INSERT INTO import_jobs
               (target_id, template_id, source_filename, sheet_name, status, column_mapping_json,
                summary_json, dedupe_key_json, dry_run, replay_of, tenant_id, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'uploaded', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (target_id, template_id, old.get("source_filename"), old.get("sheet_name"),
             json.dumps(old.get("column_mapping") or [], ensure_ascii=False),
             json.dumps(old.get("summary") or {}, ensure_ascii=False),
             json.dumps(old.get("dedupe_key_json") or [], ensure_ascii=False),
             int(bool(old.get("dry_run"))), job_id, tenant_id, now(), now()),
        )
        new_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO import_job_rows
               (import_job_id, source_row_number, raw_row_json, mapped_payload_json, skipped_fields_json,
                matched_target_id, skip_row, already_exists, needs_review, confidence, anomaly_warning,
                reason, override_note, status, validation_json, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(new_id, r["source_row_number"], json.dumps(r["raw_row"], ensure_ascii=False, default=str),
              json.dumps(r["mapped_payload"], ensure_ascii=False, default=str),
              json.dumps(r["skipped_fields"], ensure_ascii=False), r["matched_target_id"],
              r["skip_row"], r["already_exists"], r["needs_review"], r["confidence"],
              r["anomaly_warning"], r["reason"], r["override_note"], r["status"],
              json.dumps(r.get("validation") or {}, ensure_ascii=False), now()) for r in payload["rows"]],
        )
    audit(new_id, "job_replayed", {"from_job": job_id, "target_id": target_id})
    return jsonify({"job_id": new_id, "rows": len(payload["rows"]), "replay_of": job_id}), 201


@app.post("/api/jobs/<int:job_id>/retry-failed")
def api_retry_failed(job_id: int):
    """Neuspjeli retci moraju biti ponovno odobreni prije ponovnog upisa."""
    with db() as conn:
        rows = conn.execute(
            "SELECT id FROM import_job_rows WHERE import_job_id = ? AND status = 'failed'",
            (job_id,),
        ).fetchall()
        if not rows:
            return jsonify({"retried": 0, "requires_reapproval": False})
        conn.executemany(
            """UPDATE import_job_rows
               SET status = 'pending', needs_review = 1, error_message = NULL, updated_at = ?
               WHERE id = ?""",
            [(now(), r["id"]) for r in rows],
        )
    _queue().cancel_by_job(job_id)
    audit(job_id, "retry_failed_reapproval_required", {"count": len(rows)})
    return jsonify({
        "retried": 0,
        "queued_for_reapproval": len(rows),
        "requires_reapproval": True,
        "message": "Neuspjeli retci su vraćeni na provjeru. Odobri ih prije ponovnog upisa.",
    })


@app.get("/api/demo/form-state")
def api_demo_form_state():
    with db() as conn:
        row = conn.execute("SELECT values_json, updated_at FROM demo_form_state WHERE id = 1").fetchone()
    return jsonify({"values": parse_json(row["values_json"], []), "updated_at": row["updated_at"]})


@app.post("/api/demo/reset")
def api_demo_reset():
    with db() as conn:
        conn.execute("UPDATE demo_form_state SET values_json = '[]', updated_at = ? WHERE id = 1", (now(),))
    audit(None, "demo_form_reset")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Validacija, AI chat, memorija mapiranja, revizija
# ---------------------------------------------------------------------------

@app.get("/api/jobs/<int:job_id>/diff")
def api_job_diff(job_id: int):
    """Source ↔ AI prijedlog ↔ konačna vrijednost ↔ validacija."""
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    mapping = {str(m.get("excel_column") or ""): m for m in payload["job"].get("column_mapping") or []
               if isinstance(m, dict)}
    items = []
    for r in payload["rows"]:
        sources = {k: v for k, v in (r["raw_row"] or {}).items() if k != "source_row"}
        proposed = r["mapped_payload"] or {}
        validation = r.get("validation") or {}
        items.append({
            "row_id": r["id"], "source_row": r["source_row_number"], "source": sources,
            "proposed": proposed, "final": validation.get("normalized") or proposed,
            "errors": validation.get("errors") or [], "warnings": validation.get("warnings") or [],
            "mapping": [{"source": k, "target": (mapping.get(k) or {}).get("target_field") or ""}
                        for k in sources],
            "status": r["status"], "confidence": r["confidence"],
        })
    return jsonify({"job_id": job_id, "items": items})


@app.get("/api/targets/<int:target_id>/validation")
def api_validation_get(target_id: int):
    return jsonify({"target_id": target_id, "validation": validation_rules_for_target(target_id)})


@app.post("/api/targets/<int:target_id>/validation")
def api_validation_save(target_id: int):
    data = request.get_json(force=True) or {}
    rules = data.get("validation")
    if not isinstance(rules, dict):
        return jsonify({"error": "Očekuje se objekt 'validation'."}), 400
    fields = rules.get("fields") or {}
    cross = rules.get("cross_rules") or []
    if not isinstance(fields, dict) or not isinstance(cross, list):
        return jsonify({"error": "'fields' mora biti objekt, 'cross_rules' lista."}), 400
    with db() as conn:
        row = conn.execute("SELECT target_config_json FROM targets WHERE id = ?", (target_id,)).fetchone()
        if not row:
            return jsonify({"error": "Cilj ne postoji."}), 404
        cfg = parse_json(row["target_config_json"], {})
        if not isinstance(cfg, dict):
            cfg = {}
        cfg["validation"] = {"fields": fields, "cross_rules": cross}
        conn.execute("UPDATE targets SET target_config_json = ? WHERE id = ?",
                     (json.dumps(cfg, ensure_ascii=False), target_id))
    audit(target_id, "validation_rules_saved", {"fields": len(fields), "cross_rules": len(cross)})
    return jsonify({"ok": True, "validation": cfg["validation"]})


@app.post("/api/ai/ask")
def api_ai_ask():
    data = request.get_json(force=True) or {}
    question = str(data.get("question") or "").strip()
    if not question:
        return jsonify({"error": "Pitanje je obavezno."}), 400
    job_id = int(data.get("job_id") or 0) or None
    payload = job_payload(job_id) if job_id else {}
    context = {
        "job": payload.get("job") or {},
        "rows": payload.get("rows") or [],
        "logs": payload.get("logs") or [],
        "ai_settings": ai_settings_cfg(),
    }
    result = answer_question(question, context)
    audit(job_id, "ai_question", {"question": question[:200], "actions": result.get("actions")})
    return jsonify(result)


@app.get("/api/ai/health")
def api_ai_health():
    return jsonify({"health": get_model_health(), "providers": FREE_MODELS})


def _offline_eval_mapper(rows: list[dict[str, Any]], schema: list[dict[str, Any]]) -> dict[str, Any]:
    """Offline evaluator: mapira samo identična ili slug-identična imena polja."""
    fields = [str(s.get("name") or s.get("target_field") or "") for s in (schema or [])
              if isinstance(s, dict)]
    fields = [f for f in fields if f]
    mapping: list[dict[str, str]] = []
    records = []
    for index, row in enumerate(rows or []):
        values: dict[str, Any] = {}
        for key, value in (row or {}).items():
            if key == "source_row":
                continue
            target = next((f for f in fields if _slug_key(f) == _slug_key(key)), None)
            if target:
                values[target] = value
                pair = {"excel_column": str(key), "target_field": target}
                if pair not in mapping:
                    mapping.append(pair)
        records.append({
            "source_row": row.get("source_row", index + 1),
            "fields_to_fill": values,
            "skip_row": False, "already_exists": False, "needs_review": False,
            "confidence": "high" if values else "low", "reason": "Offline evaluator.",
        })
    return {"column_mapping": mapping, "records": records, "global_notes": []}


_EVAL_MAPPERS = {"local_rule_based": _offline_eval_mapper}


@app.get("/api/ai/usage")
def api_ai_usage():
    job_id = request.args.get("job_id", type=int)
    if job_id:
        return jsonify({"job_id": job_id, "rows": usage_for_job(job_id)})
    return jsonify(usage_summary(
        start=request.args.get("start") or None, end=request.args.get("end") or None
    ))


@app.route("/api/ai/prompts", methods=["GET", "POST"])
def api_ai_prompts():
    if request.method == "GET":
        name = request.args.get("name") or prompt_registry.DEFAULT_PROMPT_NAME
        with db() as conn:
            rows = conn.execute(
                """SELECT name, version, created_at, is_active FROM prompt_versions
                   WHERE name = ? ORDER BY created_at DESC""", (name,)
            ).fetchall()
        return jsonify({"items": [row_dict(r) for r in rows]})
    data = request.get_json(force=True) or {}
    action = str(data.get("action") or "register").lower()
    name = str(data.get("name") or prompt_registry.DEFAULT_PROMPT_NAME)
    with db() as conn:
        if action == "register":
            version = prompt_registry.register(name, str(data.get("body") or ""), conn=conn)
        elif action == "activate":
            version = str(data.get("version") or "")
            if not prompt_registry.activate(name, version, conn=conn):
                return jsonify({"error": "Nepoznata verzija prompta."}), 404
        elif action == "render":
            variables = data.get("vars") if isinstance(data.get("vars"), dict) else {}
            return jsonify({"rendered": prompt_registry.render(name, conn=conn, **variables)})
        else:
            return jsonify({"error": "Nepoznata akcija."}), 400
    audit(None, "prompt_changed", {"name": name, "version": version, "action": action})
    return jsonify({"ok": True, "name": name, "version": version})


@app.post("/api/ai/eval")
def api_ai_eval():
    data = request.get_json(silent=True) or {}
    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        return jsonify({"error": "Pošalji 'cases' listu golden caseova."}), 400
    cases = [
        golden_case(
            str(case.get("name") or ""), case.get("source_rows") or [],
            case.get("target_schema") or [], case.get("expected_mapping"),
            case.get("expected_fields"),
        )
        for case in raw_cases if isinstance(case, dict)
    ]
    providers = data.get("providers") or list(_EVAL_MAPPERS)
    if not isinstance(providers, list):
        return jsonify({"error": "'providers' mora biti lista."}), 400
    mappers = {}
    for provider in providers:
        mapper = _EVAL_MAPPERS.get(str(provider))
        if mapper is None:
            return jsonify({"error": f"Nepoznat evaluator: {provider}"}), 400
        mappers[str(provider)] = mapper
    return jsonify({"ranking": compare_providers(cases, mappers)})


@app.get("/api/mapping-memory")
def api_mapping_memory():
    target_id = request.args.get("target_id", type=int)
    with db() as conn:
        if target_id:
            rows = conn.execute(
                """SELECT target_field, source_value, hits, updated_at FROM mapping_memory
                   WHERE target_id = ? ORDER BY hits DESC, target_field""", (target_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT target_id, target_field, source_value, SUM(hits) AS hits FROM mapping_memory
                   GROUP BY target_id, target_field, source_value ORDER BY hits DESC LIMIT 500"""
            ).fetchall()
    return jsonify({"items": [row_dict(r) for r in rows]})


@app.delete("/api/mapping-memory")
def api_mapping_memory_clear():
    target_id = request.args.get("target_id", type=int)
    with db() as conn:
        if target_id:
            conn.execute("DELETE FROM mapping_memory WHERE target_id = ?", (target_id,))
        else:
            conn.execute("DELETE FROM mapping_memory")
    audit(target_id, "mapping_memory_cleared")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Recepti, pretraga i nadzorna ploča
# ---------------------------------------------------------------------------

def source_signature(rows: list[dict[str, Any]]) -> str:
    """Potpis zaglavlja izvora — upozorava ako se stupci promijene."""
    columns: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            columns.update(str(k) for k in row.keys() if k != "source_row")
    return "|".join(sorted(_slug_key(c) for c in columns if c))


def recipe_dict(row) -> dict[str, Any]:
    item = row_dict(row) or {}
    for field, key, default in (
        ("column_mapping", "column_mapping_json", []),
        ("validation", "validation_json", {}),
        ("target_config", "target_config_json", {}),
        ("dedupe_key", "dedupe_key_json", []),
    ):
        item[field] = parse_json(item.pop(key, ""), default)
    return item


@app.get("/api/adapters")
def api_adapters_catalog():
    """Popis clean-room adaptera za vanjske workflow formate."""
    return jsonify({"items": workflow_adapters.catalog()})


@app.post("/api/adapters/import")
def api_adapters_import():
    """Pretvori tuđi workflow/konfiguraciju u naš ugovor (bez kopiranja koda)."""
    data = request.get_json(silent=True) or {}
    source = str(data.get("source") or "").strip()
    try:
        draft = workflow_adapters.normalize(source, data.get("payload"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    audit(None, "external_workflow_imported", {"source": source})
    return jsonify(draft)


@app.get("/api/recipes")
def api_recipes():
    with db() as conn:
        rows = conn.execute("SELECT * FROM recipes ORDER BY hits DESC, id DESC LIMIT 100").fetchall()
    return jsonify({"items": [recipe_dict(r) for r in rows]})


@app.post("/api/recipes")
def api_recipe_create():
    data = request.get_json(force=True) or {}
    job_id = int(data.get("job_id") or 0)
    name = str(data.get("name") or "").strip()
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    if not name:
        name = f"Recept iz posla #{job_id}"
    job = payload["job"]
    target = payload["target"] or {}
    template = payload["template"] or {}
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO recipes
               (name, target_id, template_id, source_signature, column_mapping_json, rules_json,
                validation_json, target_config_json, dedupe_key_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, job.get("target_id"), job.get("template_id"),
             source_signature([r["raw_row"] for r in payload["rows"]]),
             json.dumps(job.get("column_mapping") or [], ensure_ascii=False),
             str(template.get("rules_text") or ""),
             json.dumps(validation_rules_for_target(job.get("target_id")), ensure_ascii=False),
             json.dumps(parse_json(target.get("target_config_json"), {}), ensure_ascii=False),
             json.dumps(job.get("dedupe_key") or [], ensure_ascii=False), now(), now()),
        )
        item_id = cur.lastrowid
        saved = conn.execute("SELECT * FROM recipes WHERE id = ?", (item_id,)).fetchone()
    audit(job_id, "recipe_saved", {"recipe_id": item_id, "name": name})
    return jsonify({"recipe": recipe_dict(saved)}), 201


@app.get("/api/recipes/<int:recipe_id>")
def api_recipe_get(recipe_id: int):
    with db() as conn:
        row = conn.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not row:
        return jsonify({"error": "Recept ne postoji."}), 404
    return jsonify({"recipe": recipe_dict(row)})


@app.delete("/api/recipes/<int:recipe_id>")
def api_recipe_delete(recipe_id: int):
    with db() as conn:
        cur = conn.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
    if not cur.rowcount:
        return jsonify({"error": "Recept ne postoji."}), 404
    audit(None, "recipe_deleted", {"recipe_id": recipe_id})
    return jsonify({"ok": True})


@app.post("/api/recipes/<int:recipe_id>/apply")
def api_recipe_apply(recipe_id: int):
    """Primijeni naučeno mapiranje na novi posao; upozori ako se zaglavlje promijenilo."""
    data = request.get_json(force=True) or {}
    job_id = int(data.get("job_id") or 0)
    with db() as conn:
        recipe_row = conn.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if not recipe_row:
        return jsonify({"error": "Recept ne postoji."}), 404
    recipe = recipe_dict(recipe_row)
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    signature = source_signature([r["raw_row"] for r in payload["rows"]])
    warnings: list[str] = []
    if signature != recipe.get("source_signature"):
        warnings.append("Zaglavlje izvora se razlikuje od recepta — provjeri mapiranje prije upisa.")
    mapping = recipe.get("column_mapping") or []
    records = []
    for row in payload["rows"]:
        fields = dict(row.get("mapped_payload") or {})
        for item in mapping:
            if not isinstance(item, dict):
                continue
            source, target_field = str(item.get("excel_column") or ""), str(item.get("target_field") or "")
            if source and target_field and source in (row.get("raw_row") or {}):
                fields[target_field] = row["raw_row"][source]
        records.append({"source_row": row["source_row_number"], "fields_to_fill": fields,
                        "skip_row": row["skip_row"], "already_exists": row["already_exists"],
                        "needs_review": row["needs_review"], "confidence": row["confidence"],
                        "reason": row.get("reason") or "Primijenjen recept."})
    notes = warnings + [f"Recept: {recipe['name']}"]
    apply_plan(job_id, {"column_mapping": mapping, "records": records, "global_notes": notes})
    remember_mappings(payload["job"].get("target_id"), mapping, len(records))
    with db() as conn:
        conn.execute("UPDATE recipes SET hits = hits + 1, updated_at = ? WHERE id = ?", (now(), recipe_id))
    audit(job_id, "recipe_applied", {"recipe_id": recipe_id, "warnings": len(warnings)})
    return jsonify({"ok": True, "warnings": warnings, "recipe": recipe["name"]})


@app.get("/api/search")
def api_search():
    term = str(request.args.get("q") or "").strip()
    if not term:
        return jsonify({"items": [], "term": ""})
    like = f"%{term}%"
    with db() as conn:
        scope, tenant_params = _tenant_scope(conn)
        jobs = [row_dict(r) for r in conn.execute(
            f"""SELECT id, source_filename, status, created_at FROM import_jobs
                WHERE (source_filename LIKE ? OR CAST(id AS TEXT) LIKE ? OR status LIKE ?)
                {f'AND ({scope})' if scope else ''}
                ORDER BY id DESC LIMIT 30""", (like, like, like, *tenant_params)
        ).fetchall()]
        rows = conn.execute(
            f"""SELECT r.id, r.import_job_id, r.source_row_number, r.status, r.mapped_payload_json,
                       j.source_filename
                FROM import_job_rows r JOIN import_jobs j ON j.id = r.import_job_id
                WHERE (r.raw_row_json LIKE ? OR r.mapped_payload_json LIKE ? OR r.reason LIKE ?)
                {f'AND (j.{scope})' if scope else ''}
                ORDER BY r.id DESC LIMIT 50""", (like, like, like, *tenant_params)
        ).fetchall()
        recipes = [row_dict(r) for r in conn.execute(
            "SELECT id, name, hits FROM recipes WHERE name LIKE ? ORDER BY hits DESC LIMIT 20", (like,)
        ).fetchall()]
    items = ([{"kind": "job", **j} for j in jobs]
             + [{"kind": "row", "id": r["id"], "job_id": r["import_job_id"],
                 "source_row": r["source_row_number"], "status": r["status"],
                 "filename": r["source_filename"],
                 "values": parse_json(r["mapped_payload_json"], {})} for r in rows]
             + [{"kind": "recipe", **r} for r in recipes])
    return jsonify({"items": items, "term": term})


@app.get("/api/dashboard")
def api_dashboard():
    with db() as conn:
        scope, params = _tenant_scope(conn)
        where = f" WHERE {scope}" if scope else ""
        totals = dict(conn.execute(
            f"""SELECT COUNT(*) AS jobs,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                       SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed
                FROM import_jobs{where}""", params
        ).fetchone())
        row_extra = f" WHERE j.{scope}" if scope else ""
        by_status = [dict(r) for r in conn.execute(
            f"""SELECT r.status, COUNT(*) AS c FROM import_job_rows r
                JOIN import_jobs j ON j.id = r.import_job_id{row_extra}
                GROUP BY r.status ORDER BY c DESC""", params
        ).fetchall()]
        model_where = f" WHERE ai_source IS NOT NULL AND ({scope})" if scope else " WHERE ai_source IS NOT NULL"
        by_model = [dict(r) for r in conn.execute(
            f"SELECT ai_source, COUNT(*) AS c FROM import_jobs{model_where} "
            "GROUP BY ai_source ORDER BY c DESC LIMIT 10", params
        ).fetchall()]
        by_day = [dict(r) for r in conn.execute(
            f"""SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS c FROM import_jobs{where}
                GROUP BY day ORDER BY day DESC LIMIT 30""", params
        ).fetchall()]
        recent = [row_dict(r) for r in conn.execute(
            f"SELECT id, source_filename, status, created_at FROM import_jobs{where} "
            "ORDER BY id DESC LIMIT 10", params
        ).fetchall()]
    return jsonify({"totals": totals, "by_status": by_status, "by_model": by_model,
                    "by_day": list(reversed(by_day)), "recent": recent})


@app.get("/api/audit/verify")
def api_audit_verify():
    job_id = request.args.get("job_id", type=int)
    with db() as conn:
        logs = conn.execute("SELECT * FROM audit_logs ORDER BY id").fetchall()
    entries = []
    for log in logs:
        entries.append({
            "hash": log["hash"], "prev_hash": log["prev_hash"],
            "payload": {"import_job_id": log["import_job_id"], "row_id": log["row_id"],
                        "event": log["event"],
                        "detail": parse_json(log["detail"], None) if log["detail"] else None,
                        "created_at": log["created_at"]},
        })
    # Stari zapisi nemaju hash — provjerava se samo od prvog hashiranog zapisa.
    first = next((i for i, e in enumerate(entries) if e["hash"]), len(entries))
    ok, detail = verify_chain(entries[first:]) if first < len(entries) else (True, "Nema hashiranih zapisa.")
    relevant = [e for e in entries if not job_id or e["payload"]["import_job_id"] == job_id]
    return jsonify({"ok": ok, "detail": detail, "entries": len(relevant), "verified": len(entries) - first})


@app.get("/api/privacy/tags")
def api_privacy_tags():
    job_id = request.args.get("job_id", type=int)
    if not job_id:
        return jsonify({"error": "Navedi job_id."}), 400
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    summary = parse_json(payload["job"].get("summary_json"), {})
    return jsonify({"job_id": job_id, "tags": summary.get("pii_tags") or {}})


@app.post("/api/privacy/erase")
def api_privacy_erase():
    marker = str((request.get_json(silent=True) or {}).get("marker") or "").strip()
    if not marker:
        return jsonify({"error": "Navedi 'marker' (vrijednost koju treba ukloniti)."}), 400
    try:
        with db() as conn:
            summary = erase_subject(marker, conn)
            rehash_audit_chain(conn)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    audit(None, "subject_erased", {"rows_redacted": summary.get("rows_redacted", 0),
                                   "audit_details_redacted": summary.get("audit_details_redacted", 0)})
    return jsonify({"ok": True, **summary})


# ---------------------------------------------------------------------------
# Browser ekstenzija — token, shema, batch, rezultat
# ---------------------------------------------------------------------------

def _token_valid(token: str) -> bool:
    if not token:
        return False
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with db() as conn:
        row = conn.execute("SELECT 1 FROM extension_tokens WHERE token_hash = ? AND expires_at > ?", (digest, now())).fetchone()
        if row:
            conn.execute("UPDATE extension_tokens SET last_seen_at = ? WHERE token_hash = ?", (now(), digest))
        return bool(row)


def require_extension_token(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else header.strip()
        if not _token_valid(token):
            return jsonify({"error": "Nevažeći ili istekao token ekstenzije."}), 401
        return fn(*args, **kwargs)

    return wrapper


@app.post("/api/extension/token")
def api_extension_token():
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expires = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(timespec="seconds")
    with db() as conn:
        conn.execute("INSERT INTO extension_tokens (token_hash, expires_at, created_at) VALUES (?, ?, ?)",
                     (digest, expires, now()))
    audit(None, "extension_token_created", {"expires_at": expires})
    return jsonify({"token": token, "expires_at": expires,
                    "api_base": request.host_url.rstrip("/")})


@app.post("/api/v1/extension/targets/<int:target_id>/schema")
@require_extension_token
def api_extension_schema(target_id: int):
    data = request.get_json(force=True) or {}
    fields = data.get("fields")
    if not isinstance(fields, list):
        return jsonify({"error": "Nedostaje 'fields'."}), 400
    with db() as conn:
        conn.execute("UPDATE targets SET target_schema_json = ?, target_url = ? WHERE id = ?",
                     (json.dumps(fields, ensure_ascii=False), data.get("target_url") or "", target_id))
    audit(None, "target_schema_synced", {"target_id": target_id, "fields": len(fields)})
    return jsonify({"synced": True, "target_id": target_id})


@app.post("/api/v1/extension/jobs/<int:job_id>/map")
@require_extension_token
def api_extension_map(job_id: int):
    """AI mapira izvorne retke na polja bilo koje otvorene web stranice."""
    data = request.get_json(force=True) or {}
    raw_fields = data.get("fields")
    if not isinstance(raw_fields, list) or not raw_fields:
        return jsonify({"error": "Ekstenzija nije poslala polja stranice."}), 400

    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_fields):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("label") or f"polje_{index + 1}").strip()
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or f"polje_{index + 1}"
        if slug in seen:
            continue
        seen.add(slug)
        fields.append({
            "name": slug,
            "label": str(item.get("label") or name)[:160],
            "type": str(item.get("type") or item.get("input_type") or "text"),
            "required": bool(item.get("required")),
            "options": item.get("options") if isinstance(item.get("options"), list) else [],
            "selector": str(item.get("selector") or "")[:300],
            "kind": str(item.get("kind") or "field"),
        })
    if not fields:
        return jsonify({"error": "Nema iskoristivih polja na stranici."}), 400

    page_url = str(data.get("url") or "")
    extra = (
        "Cilj je otvorena web stranica u pregledniku, ne API. "
        f"URL stranice: {page_url or 'nije dostavljen'}. "
        "Koristi imena i labele polja sa stranice; selector je samo pomoć za upis. "
        "Ako je stranica Google Sheets, polja su ćelije/ stupci tablice i vrijednosti moraju "
        "slijediti redoslijed zaglavlja. Nemoj izmišljati polja koja stranica nema."
    )
    try:
        result = perform_mapping(job_id, target_fields=fields, extra_instructions=extra)
    except Exception as exc:
        audit(job_id, "browser_map_failed", {"error": str(exc)})
        return jsonify({"error": f"AI mapiranje stranice nije uspjelo: {exc}"}), 500
    return jsonify({
        "ok": True,
        "source": result["source"],
        "mapped_fields": len(fields),
        "column_mapping": result["plan"].get("column_mapping", []),
        "notes": result["plan"].get("global_notes", []),
    })


@app.get("/api/v1/extension/jobs/<int:job_id>/next-batch")
@require_extension_token
def api_extension_next_batch(job_id: int):
    """Ekstenzija smije dohvatiti samo trenutno odobrene retke."""
    limit = min(max(int(request.args.get("limit", 10)), 1), 50)
    with db() as conn:
        job = conn.execute("SELECT id, status FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            return jsonify({"error": "Posao ne postoji."}), 404
        rows = conn.execute(
            """SELECT * FROM import_job_rows
               WHERE import_job_id = ? AND status = 'approved' AND skip_row = 0
               ORDER BY source_row_number LIMIT ?""",
            (job_id, limit),
        ).fetchall()
        conn.executemany("UPDATE import_job_rows SET status = 'running', updated_at = ? WHERE id = ?",
                         [(now(), r["id"]) for r in rows])
        target = conn.execute("SELECT target_url FROM targets WHERE id = (SELECT target_id FROM import_jobs WHERE id = ?)", (job_id,)).fetchone()
    payload = []
    for r in rows:
        payload.append({
            "row_id": r["id"],
            "source_row": r["source_row_number"],
            "values": parse_json(r["mapped_payload_json"], {}),
            "target_url": target["target_url"] if target else "",
        })
    audit(job_id, "extension_batch", {"count": len(payload)})
    return jsonify({"job_id": job_id, "rows": payload})


@app.post("/api/v1/extension/jobs/<int:job_id>/rows/<int:row_id>/result")
@require_extension_token
def api_extension_result(job_id: int, row_id: int):
    data = request.get_json(force=True) or {}
    success = bool(data.get("success"))
    with db() as conn:
        job = conn.execute("SELECT status, cancel_requested FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            return jsonify({"error": "Posao ne postoji."}), 404
        if job["cancel_requested"] or job["status"] in ("completed", "failed", "cancelled"):
            return jsonify({"error": "Posao je završen ili prekinut; rezultat se ne prihvaća."}), 409
        row = conn.execute("SELECT id FROM import_job_rows WHERE id = ? AND import_job_id = ?", (row_id, job_id)).fetchone()
        if not row:
            return jsonify({"error": "Red ne postoji."}), 404
        # rezultat prihvaćamo samo za red koji je trenutno u running stanju za ovaj batch
        current = conn.execute("SELECT status FROM import_job_rows WHERE id = ?", (row_id,)).fetchone()
        if not current or current["status"] not in ("running", "approved"):
            return jsonify({"error": "Red više nije u aktivnom batchu."}), 409
        conn.execute("UPDATE import_job_rows SET status = ?, error_message = ?, updated_at = ? WHERE id = ?",
                     ("filled" if success else "failed", None if success else str(data.get("error_message") or "Greška.")[:300], now(), row_id))
    audit(job_id, "extension_result", {"success": success}, row_id=row_id)
    return jsonify({"row_id": row_id, "status": "filled" if success else "failed"})


# ---------------------------------------------------------------------------
# Ulazni konektori: email, cloud, watch folder, webhook, raspored
# ---------------------------------------------------------------------------

def _json_ids(data: dict[str, Any]) -> tuple[int | None, int | None]:
    target = int(data.get("target_id") or 0) or None
    template = int(data.get("template_id") or 0) or None
    return target, template


def _default_target_template() -> tuple[int | None, int | None]:
    with db() as conn:
        scope, params = _tenant_scope(conn)
        extra = f" AND {scope}" if scope else ""
        t = conn.execute(
            f"SELECT id FROM targets WHERE is_active = 1{extra} ORDER BY id LIMIT 1", params
        ).fetchone()
        p = conn.execute("SELECT id FROM templates ORDER BY id LIMIT 1").fetchone()
    return (t["id"] if t else None), (p["id"] if p else None)


def _create_job_from_rows(
    rows: list[dict[str, Any]], filename: str, target_id: int | None = None,
    template_id: int | None = None, sheet: str | None = None,
    dedupe_fields: list[str] | None = None, source: str = "ingest",
    tenant_id: int | None = None,
) -> int:
    if not target_id or not template_id:
        default_target, default_template = _default_target_template()
        target_id = target_id or default_target
        template_id = template_id or default_template
    with db() as conn:
        job_tenant = tenant_id if tenant_id is not None else _tenant_id_for_request(conn)
        cur = conn.execute(
            """INSERT INTO import_jobs
               (target_id, template_id, source_filename, sheet_name, status, dedupe_key_json,
                tenant_id, created_at, updated_at) VALUES (?, ?, ?, ?, 'uploaded', ?, ?, ?, ?)""",
            (target_id, template_id, filename, sheet,
             json.dumps(dedupe_fields or [], ensure_ascii=False), job_tenant, now(), now()),
        )
        job_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO import_job_rows
               (import_job_id, source_row_number, raw_row_json, status, updated_at)
               VALUES (?, ?, ?, 'pending', ?)""",
            [(job_id, r.get("source_row") or r.get("source_row_number") or i + 1,
              json.dumps(r, ensure_ascii=False, default=str), now()) for i, r in enumerate(rows)],
        )
    audit(job_id, "ingest_created", {"source": source, "filename": filename, "rows": len(rows)})
    return job_id


def _create_job_from_stream(
    batches, filename: str, target_id: int | None = None, template_id: int | None = None,
    dedupe_fields: list[str] | None = None, source: str = "stream",
) -> tuple[int, int]:
    """Kreira posao i upisuje retke u batchovima (bez cijele tablice u memoriji)."""
    if not target_id or not template_id:
        default_target, default_template = _default_target_template()
        target_id = target_id or default_target
        template_id = template_id or default_template
    with db() as conn:
        job_tenant = _tenant_id_for_request(conn)
        cur = conn.execute(
            """INSERT INTO import_jobs
               (target_id, template_id, source_filename, status, dedupe_key_json, tenant_id,
                created_at, updated_at)
               VALUES (?, ?, ?, 'uploaded', ?, ?, ?, ?)""",
            (target_id, template_id, filename,
             json.dumps(dedupe_fields or [], ensure_ascii=False), job_tenant, now(), now()),
        )
        job_id = cur.lastrowid
    total = 0
    with db() as conn:
        for batch in batches:
            if not batch:
                continue
            conn.executemany(
                """INSERT INTO import_job_rows
                   (import_job_id, source_row_number, raw_row_json, status, updated_at)
                   VALUES (?, ?, ?, 'pending', ?)""",
                [(job_id, r.get("source_row") or r.get("source_row_number") or total + i + 1,
                  json.dumps(r, ensure_ascii=False, default=str), now())
                 for i, r in enumerate(batch)],
            )
            total += len(batch)
    if not total:
        with db() as conn:
            conn.execute("DELETE FROM import_jobs WHERE id = ?", (job_id,))
        raise ValueError("Datoteka nema redaka podataka.")
    audit(job_id, "stream_ingest_created", {"source": source, "filename": filename, "rows": total})
    return job_id, total


def _create_job_from_bytes(
    data: bytes, filename: str, target_id: int | None = None, template_id: int | None = None,
    sheet: str | None = None, source: str = "ingest",
) -> tuple[int | None, int, str]:
    try:
        scan = scan_bytes(data, filename)
        if not scan["ok"]:
            return None, 0, f"'{filename}' nije prošao sigurnosnu provjeru: " + \
                "; ".join(scan["findings"][:5])
        rows, _, used_sheet = parse_table(data, filename, sheet)
    except Exception as exc:
        return None, 0, f"Ne mogu pročitati '{filename}': {exc}"
    if not rows:
        return None, 0, f"'{filename}' nema redaka podataka."
    return _create_job_from_rows(rows, filename, target_id, template_id, used_sheet, source=source), len(rows), ""


@app.post("/api/ingest/email")
def api_ingest_email():
    data = request.get_json(force=True) or {}
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else data
    try:
        attachments = fetch_attachments(settings, limit=min(max(int(data.get("limit", 10)), 1), 50))
    except Exception as exc:
        return jsonify({"error": f"Email ingest nije uspio: {exc}"}), 502
    created = []
    for item in attachments:
        job_id, count, error = _create_job_from_bytes(
            item.get("data") or b"", str(item.get("filename") or "attachment.csv"),
            *_json_ids(data),
            source="email",
        )
        created.append({"filename": item.get("filename"), "subject": item.get("subject"),
                        "job_id": job_id, "rows": count, "error": error})
    audit(None, "email_ingest", {"attachments": len(created)})
    return jsonify({"created": created})


@app.post("/api/ingest/test-email")
def api_ingest_test_email():
    data = request.get_json(force=True) or {}
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else data
    try:
        ok, detail = email_test_connection(settings)
    except Exception as exc:
        ok, detail = False, str(exc)
    return jsonify({"ok": ok, "detail": detail})


@app.post("/api/ingest/cloud")
def api_ingest_cloud():
    data = request.get_json(force=True) or {}
    filename = str(data.get("filename") or "cloud_import.xlsx")
    try:
        provider = str(data.get("provider") or "url").lower()
        if provider == "url":
            _assert_fetch_url(str(data.get("url") or ""), bool(data.get("allow_private_url")))
            content = fetch_url(str(data.get("url") or ""), timeout=int(data.get("timeout", 20)))
        elif provider == "drive":
            content = drive_file(str(data.get("file_id") or ""), str(data.get("access_token") or ""))
        elif provider == "dropbox":
            content = dropbox_file(str(data.get("path") or ""), str(data.get("access_token") or ""))
        elif provider == "s3":
            content = s3_object(str(data.get("bucket") or ""), str(data.get("key") or ""),
                                str(data.get("endpoint") or ""), str(data.get("access_key") or ""),
                                str(data.get("secret_key") or ""), str(data.get("region") or "us-east-1"))
        else:
            return jsonify({"error": "Nepodržan provider. Koristi url, drive, dropbox ili s3."}), 400
    except Exception as exc:
        return jsonify({"error": f"Cloud ingest nije uspio: {exc}"}), 502
    job_id, count, error = _create_job_from_bytes(
        content, filename, *_json_ids(data),
        data.get("sheet"), source=f"cloud:{provider}",
    )
    if error:
        return jsonify({"error": error}), 400
    return jsonify({"job_id": job_id, "rows": count}), 201


@app.post("/api/incoming")
def api_incoming():
    """Inbound webhook: primi već strukturirane retke i odmah kreiraj posao.

    Kada je postavljen ``UI_INCOMING_SECRET`` zahtjev mora imati valjan HMAC
    zaglavlja ``X-UI-Timestamp`` / ``X-UI-Signature`` (vidi
    :mod:`services.inbound_auth`). U produkciji bez tajne prihvat je odbijen.
    """
    raw_body = request.get_data(cache=True)
    if INCOMING_SECRET:
        try:
            inbound_auth.verify_body(
                INCOMING_SECRET, raw_body, request.headers,
                tolerance=INCOMING_TOLERANCE, replay_cache=_INCOMING_REPLAY,
            )
        except inbound_auth.InboundAuthError as exc:
            audit(None, "incoming_rejected", {"reason": str(exc)[:200]})
            return jsonify({"error": str(exc)}), 401
    elif AUTH_ENABLED and not INCOMING_ALLOW_UNSIGNED:
        audit(None, "incoming_rejected", {"reason": "unsigned_webhook"})
        return jsonify({"error": "Ulazni webhook zahtijeva UI_INCOMING_SECRET."}), 503
    data = request.get_json(force=True, cache=True) or {}
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        return jsonify({"error": "Očekuje se neprazna lista 'rows'."}), 400
    normalized = []
    for i, item in enumerate(rows, start=1):
        if isinstance(item, dict):
            record = dict(item)
            record.setdefault("source_row", i)
            normalized.append(record)
    if not normalized:
        return jsonify({"error": "Nema valjanih redaka."}), 400
    incoming_tenant = None
    if INCOMING_SECRET and data.get("tenant_id") is not None:
        try:
            incoming_tenant = int(data["tenant_id"])
        except (TypeError, ValueError):
            return jsonify({"error": "Neispravan tenant_id."}), 400
        with db() as conn:
            if not conn.execute("SELECT 1 FROM tenants WHERE id = ?", (incoming_tenant,)).fetchone():
                return jsonify({"error": "Tenant ne postoji."}), 400
    job_id = _create_job_from_rows(
        normalized, str(data.get("filename") or "webhook.json"),
        *_json_ids(data),
        dedupe_fields=data.get("dedupe_key") if isinstance(data.get("dedupe_key"), list) else None,
        source="webhook", tenant_id=incoming_tenant,
    )
    return jsonify({"job_id": job_id, "rows": len(normalized)}), 201


# ---------------------------------------------------------------------------
# Google OAuth (refresh token) i Google Sheets konektor
# ---------------------------------------------------------------------------

def _google_oauth_config() -> dict[str, str]:
    """OAuth klijentske postavke iz okoline (čita se po zahtjevu)."""
    return {
        "client_id": os.environ.get("UI_GOOGLE_CLIENT_ID", "").strip(),
        "client_secret": os.environ.get("UI_GOOGLE_CLIENT_SECRET", "").strip(),
        "redirect_uri": os.environ.get("UI_GOOGLE_REDIRECT_URI", "").strip(),
        "token_url": os.environ.get("UI_GOOGLE_TOKEN_URL", google_sheets.DEFAULT_TOKEN_URL).strip(),
    }


def _google_token_row(conn, user_id: int):
    return conn.execute(
        "SELECT * FROM google_oauth_tokens WHERE user_id = ?", (user_id,)
    ).fetchone()


def _google_refresh(conn, user_id: int) -> tuple[str, str]:
    """Vrati svježi access token, osvježivši ga iz refresh tokena ako treba."""
    row = _google_token_row(conn, user_id)
    if not row or not row["refresh_token_enc"]:
        return "", "Google račun nije povezan (nema refresh tokena)."
    cfg = _google_oauth_config()
    if not cfg["client_id"]:
        return "", "Nije postavljen UI_GOOGLE_CLIENT_ID."
    refresh = decrypt_secret(row["refresh_token_enc"])
    cached = decrypt_secret(row["access_token_enc"]) if row["access_token_enc"] else ""
    if cached and not google_oauth.is_expired(row["expires_at"]):
        return cached, ""
    tokens, error = google_oauth.refresh_access_token(
        refresh, cfg["client_id"], cfg["client_secret"], token_url=cfg["token_url"]
    )
    if error:
        return "", error
    new_refresh = tokens.get("refresh_token") or refresh
    conn.execute(
        """UPDATE google_oauth_tokens SET access_token_enc = ?, refresh_token_enc = ?,
               expires_at = ?, scopes = ?, updated_at = ? WHERE user_id = ?""",
        (encrypt_secret(tokens["access_token"]), encrypt_secret(new_refresh),
         google_oauth.expires_at(tokens.get("expires_in")), tokens.get("scope") or row["scopes"],
         now(), user_id),
    )
    return tokens["access_token"], ""


def _resolve_sheet_token(secret: str) -> tuple[str, str]:
    """``oauth[:user_id]`` rješava spremljeni refresh token; inače stari put."""
    text = str(secret or "").strip()
    if not text.startswith("oauth"):
        return sheets_access_token(text)
    suffix = text[5:].lstrip(":")
    uid = _current_user_id()
    if suffix:
        try:
            wanted = int(suffix)
        except ValueError:
            return "", "Neispravan oauth korisnički identifikator."
        if wanted != uid and not _is_global_user():
            return "", "Nedovoljna ovlast za tuđi Google račun."
        uid = wanted
    if not uid:
        return "", "Prijavi se ili postavi UI_AUTH_ENABLED=1 za OAuth konektor."
    with db() as conn:
        return _google_refresh(conn, uid)


@app.get("/api/integrations/google/oauth/start")
def api_google_oauth_start():
    """Pokreće OAuth + PKCE tok; vraća redirect na Google consent ekran."""
    cfg = _google_oauth_config()
    if not cfg["client_id"] or not cfg["redirect_uri"]:
        return jsonify({"error": "Postavi UI_GOOGLE_CLIENT_ID i UI_GOOGLE_REDIRECT_URI."}), 400
    state = secrets.token_urlsafe(24)
    verifier, challenge = google_oauth.pkce_pair()
    session["google_oauth_state"] = state
    session["google_oauth_verifier"] = verifier
    session["google_oauth_uid"] = _current_user_id()
    return redirect(google_oauth.authorization_url(
        cfg["client_id"], cfg["redirect_uri"], state, challenge
    ))


@app.get("/api/integrations/google/oauth/callback")
def api_google_oauth_callback():
    if request.args.get("error"):
        return jsonify({"error": f"Google OAuth odbijen: {request.args.get('error')}"}), 400
    code = str(request.args.get("code") or "").strip()
    state = str(request.args.get("state") or "").strip()
    expected = str(session.get("google_oauth_state") or "")
    if not expected or not secrets.compare_digest(state, expected):
        return jsonify({"error": "Neispravan OAuth state (moguća CSRF).", "state": ""}), 400
    if not code:
        return jsonify({"error": "Google nije vratio authorization code."}), 400
    verifier = str(session.pop("google_oauth_verifier", "") or "")
    session.pop("google_oauth_state", None)
    uid = session.pop("google_oauth_uid", None) or _current_user_id()
    if not uid:
        return jsonify({"error": "Prijava je obavezna za povezivanje Google računa."}), 401
    cfg = _google_oauth_config()
    tokens, error = google_oauth.exchange_code(
        code, cfg["client_id"], cfg["client_secret"], cfg["redirect_uri"], verifier,
        token_url=cfg["token_url"],
    )
    if error:
        return jsonify({"error": error}), 502
    email = ""
    profile, _ = google_sheets._http(
        "https://www.googleapis.com/oauth2/v3/userinfo", token=tokens["access_token"]
    )
    if isinstance(profile, dict):
        email = str(profile.get("email") or "")[:200]
    with db() as conn:
        conn.execute(
            """INSERT INTO google_oauth_tokens
               (user_id, tenant_id, email, refresh_token_enc, access_token_enc, expires_at,
                scopes, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 tenant_id = excluded.tenant_id, email = excluded.email,
                 refresh_token_enc = excluded.refresh_token_enc,
                 access_token_enc = excluded.access_token_enc,
                 expires_at = excluded.expires_at, scopes = excluded.scopes,
                 updated_at = excluded.updated_at""",
            (uid, _tenant_id_for_request(conn), email,
             encrypt_secret(tokens.get("refresh_token") or ""),
             encrypt_secret(tokens["access_token"]),
             google_oauth.expires_at(tokens.get("expires_in")),
             tokens.get("scope") or google_sheets.SCOPES, now(), now()),
        )
    audit(None, "google_oauth_connected", {"user_id": uid, "email": email})
    return redirect("/?google_oauth=connected")


@app.get("/api/integrations/google/oauth/status")
def api_google_oauth_status():
    uid = _current_user_id()
    if AUTH_ENABLED and uid is None:
        return jsonify({"error": "Prijava je obavezna."}), 401
    with db() as conn:
        row = _google_token_row(conn, uid) if uid else None
    if not row:
        return jsonify({"connected": False, "credential": "oauth"})
    return jsonify({
        "connected": bool(row["refresh_token_enc"]),
        "credential": f"oauth:{uid}",
        "email": row["email"],
        "expires_at": row["expires_at"],
        "refresh": google_oauth.mask(decrypt_secret(row["refresh_token_enc"])),
    })


@app.post("/api/integrations/google/oauth/disconnect")
def api_google_oauth_disconnect():
    uid = _current_user_id()
    if AUTH_ENABLED and uid is None:
        return jsonify({"error": "Prijava je obavezna."}), 401
    with db() as conn:
        conn.execute("DELETE FROM google_oauth_tokens WHERE user_id = ?", (uid or -1,))
    audit(None, "google_oauth_disconnected", {"user_id": uid})
    return jsonify({"ok": True})


def _watch_config() -> dict[str, Any]:
    with db() as conn:
        row = conn.execute("SELECT * FROM watch_config WHERE id = 1").fetchone()
    if not row:
        return {"enabled": False, "folder": "", "interval_sec": 10, "extensions": [], "recursive": False}
    return {"enabled": bool(row["enabled"]), "folder": row["folder"],
            "interval_sec": row["interval_sec"], "extensions": parse_json(row["extensions_json"], []),
            "recursive": bool(row["recursive"])}


def _watcher_callback(path: str) -> None:
    file = Path(path)
    job_id, count, error = _create_job_from_bytes(
        file.read_bytes(), file.name, source="watch_folder",
    )
    audit(None, "watch_file_detected", {"path": path, "job_id": job_id, "rows": count, "error": error})


def _sync_watcher() -> tuple[bool, str]:
    global _WATCHER
    cfg = _watch_config()
    if _WATCHER and _WATCHER.is_running and (not cfg["enabled"] or
                                            _WATCHER.config_getter().get("folder") != cfg["folder"]):
        _WATCHER.stop()
        _WATCHER = None
    if cfg["enabled"] and cfg["folder"] and Path(cfg["folder"]).is_dir():
        if not _WATCHER or not _WATCHER.is_running:
            _WATCHER = Watcher(lambda: _watch_config())
            _WATCHER.callback = _watcher_callback
            _WATCHER.start()
            return True, f"Watch folder aktivan: {cfg['folder']}"
        return True, "Watch folder već aktivan."
    return False, "Watch folder nije pokrenut (provjeri enabled i folder)."


@app.get("/api/watch/config")
def api_watch_get():
    cfg = _watch_config()
    cfg["running"] = bool(_WATCHER and _WATCHER.is_running)
    return jsonify(cfg)


@app.post("/api/watch/config")
def api_watch_save():
    data = request.get_json(force=True) or {}
    folder = str(data.get("folder") or "").strip()
    with db() as conn:
        conn.execute(
            """UPDATE watch_config SET enabled = ?, folder = ?, interval_sec = ?,
               extensions_json = ?, recursive = ?, updated_at = ? WHERE id = 1""",
            (int(bool(data.get("enabled"))), folder,
             max(5, int(data.get("interval_sec", 10))),
             json.dumps(data.get("extensions") or [".xlsx", ".xls", ".csv", ".tsv", ".pdf", ".txt"], ensure_ascii=False),
             int(bool(data.get("recursive"))), now()),
        )
    state, detail = _sync_watcher()
    audit(None, "watch_config_saved", {"folder": folder, "running": state})
    return jsonify({"ok": True, "running": state, "detail": detail})


@app.post("/api/watch/start")
def api_watch_start():
    state, detail = _sync_watcher()
    return jsonify({"running": state, "detail": detail}), (200 if state else 400)


@app.post("/api/watch/stop")
def api_watch_stop():
    global _WATCHER
    if _WATCHER:
        _WATCHER.stop()
        _WATCHER = None
    audit(None, "watch_stopped")
    return jsonify({"running": False})


@app.get("/api/schedules")
def api_schedules():
    with db() as conn:
        rows = conn.execute("SELECT * FROM schedules ORDER BY id").fetchall()
    return jsonify({"items": [row_dict(r) for r in rows]})


@app.post("/api/schedules")
def api_schedule_create():
    data = request.get_json(force=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Naziv rasporeda je obavezan."}), 400
    minutes = max(5, int(data.get("every_minutes", 60)))
    next_run = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec="seconds")
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO schedules (name, every_minutes, action, config_json, is_active,
                                      last_run_at, next_run_at, created_at)
               VALUES (?, ?, ?, ?, 1, NULL, ?, ?)""",
            (name, minutes, str(data.get("action") or "watch"),
             json.dumps(data.get("config") or {}, ensure_ascii=False), next_run, now()),
        )
        sid = cur.lastrowid
    audit(None, "schedule_created", {"id": sid, "minutes": minutes})
    return jsonify({"id": sid, "next_run_at": next_run}), 201


@app.delete("/api/schedules/<int:schedule_id>")
def api_schedule_delete(schedule_id: int):
    with db() as conn:
        conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
    audit(None, "schedule_deleted", {"id": schedule_id})
    return jsonify({"ok": True})


def _desktop_cfg(target_id: int) -> tuple[dict[str, Any], str]:
    with db() as conn:
        row = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if not row:
        return {}, "Cilj ne postoji."
    return desktop_target_config(row_dict(row) or {}), decrypt_secret(row["encrypted_api_key"])


@app.get("/api/targets/<int:target_id>/desktop/status")
def api_desktop_status(target_id: int):
    cfg, secret = _desktop_cfg(target_id)
    if not cfg:
        return jsonify({"error": secret}), 404
    data, error = desktop_agent.status(cfg, secret)
    return jsonify(data if not error else {"error": error}), (200 if not error else 502)


@app.post("/api/targets/<int:target_id>/desktop/pause")
def api_desktop_pause(target_id: int):
    cfg, secret = _desktop_cfg(target_id)
    if not cfg:
        return jsonify({"error": secret}), 404
    data, error = desktop_agent.pause(cfg, secret)
    return jsonify(data if not error else {"error": error}), (200 if not error else 502)


@app.post("/api/targets/<int:target_id>/desktop/resume")
def api_desktop_resume(target_id: int):
    cfg, secret = _desktop_cfg(target_id)
    if not cfg:
        return jsonify({"error": secret}), 404
    data, error = desktop_agent.resume(cfg, secret)
    return jsonify(data if not error else {"error": error}), (200 if not error else 502)


@app.get("/api/targets/<int:target_id>/desktop/screenshot")
def api_desktop_screenshot(target_id: int):
    cfg, secret = _desktop_cfg(target_id)
    if not cfg:
        return jsonify({"error": secret}), 404
    image, error = desktop_agent.screenshot(cfg, secret, hwnd=request.args.get("hwnd") or None)
    if error:
        return jsonify({"error": error}), 502
    return jsonify({"image": image})


# ---------------------------------------------------------------------------
# Pozadinski red poslova
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Konektori, odlazni webhookovi, backup i CLI endpointi
# ---------------------------------------------------------------------------

def _connector_config(data: dict[str, Any]) -> dict[str, Any]:
    target_id = data.get("target_id")
    if not target_id:
        return data.get("config") if isinstance(data.get("config"), dict) else {}
    with db() as conn:
        target = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if not target:
        raise ValueError("Cilj ne postoji.")
    cfg = dict(parse_json(target["target_config_json"], {}) or {})
    key = decrypt_secret(target["encrypted_api_key"])
    if key:
        cfg.setdefault("api_key", key)
        cfg.setdefault("access_token", key)
    for key_name, value in (data.get("config") or {}).items():
        if key_name not in ("api_key", "access_token", "token", "password", "secret_key"):
            cfg[key_name] = value
    return cfg


@app.get("/api/connectors")
def api_connectors():
    return jsonify({"sources": sorted(SOURCE_HANDLERS), "targets": sorted(TARGET_HANDLERS)})


@app.post("/api/connectors/fetch")
def api_connectors_fetch():
    data = request.get_json(force=True) or {}
    try:
        rows = fetch_rows(str(data.get("kind") or ""), _connector_config(data))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: connector failed"}), 502
    return jsonify({"rows": rows, "count": len(rows)})


@app.post("/api/connectors/write")
def api_connectors_write():
    data = request.get_json(force=True) or {}
    try:
        result = write_rows(str(data.get("kind") or ""), _connector_config(data), data.get("rows") or [])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: connector failed"}), 502
    audit(data.get("job_id"), "connector_write", {
        "kind": data.get("kind"), "rows": len(data.get("rows") or [])
    })
    return jsonify(result)


@app.get("/api/webhooks")
def api_webhooks_list():
    return jsonify({"subscriptions": outbound_webhook.list_subscriptions()})


@app.post("/api/webhooks")
def api_webhooks_subscribe():
    data = request.get_json(force=True) or {}
    try:
        sub = outbound_webhook.subscribe(data.get("url"), data.get("event_types"), data.get("secret"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    refresh_webhook_flag()
    audit(None, "webhook_subscribed", {"id": sub["id"], "events": sub["event_types"]})
    return jsonify(sub), 201


@app.delete("/api/webhooks/<int:sub_id>")
def api_webhooks_unsubscribe(sub_id: int):
    ok = outbound_webhook.unsubscribe(sub_id)
    refresh_webhook_flag()
    audit(None, "webhook_unsubscribed", {"id": sub_id})
    return jsonify({"ok": ok}), (200 if ok else 404)


@app.get("/api/webhooks/deliveries")
def api_webhooks_deliveries():
    return jsonify({"deliveries": outbound_webhook.list_deliveries(
        limit=request.args.get("limit", type=int) or 50,
        subscription_id=request.args.get("subscription_id", type=int),
        event_type=request.args.get("event_type") or None,
    )})


@app.post("/api/backup")
@require_role("admin")
def api_backup_create():
    try:
        path = create_backup()
    except NotImplementedError as exc:
        return jsonify({"error": str(exc)}), 501
    except Exception as exc:
        return jsonify({"error": f"Backup nije uspio: {exc}"}), 500
    audit(None, "backup_created", {"file": Path(path).name})
    return jsonify({"ok": True, "name": Path(path).name, "path": str(path)}), 201


@app.get("/api/backups")
@require_role("admin")
def api_backups_list():
    try:
        items = list_backups()
    except NotImplementedError as exc:
        return jsonify({"error": str(exc)}), 501
    return jsonify({"backups": items, "count": len(items)})


@app.post("/api/restore")
@require_role("admin")
def api_restore():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or data.get("path") or "").strip()
    token = str(data.get("confirm_token") or "").strip()
    if not name or not token:
        return jsonify({"error": "Potrebni su 'name' i 'confirm_token' (id iz manifesta)."}), 400
    safe_name = Path(name).name
    if safe_name != name:
        return jsonify({"error": "Neispravan naziv backupa."}), 400
    try:
        target = restore_from(safe_name, confirm_token=token)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"error": str(exc)}), 400
    except NotImplementedError as exc:
        return jsonify({"error": str(exc)}), 501
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "restored": str(target)})


@app.get("/api/backup")
def api_backup_json():
    """JSON izvoz konfiguracije za CLI (sadrži šifrirane tajne — zaštiti pristup)."""
    with db() as conn:
        return jsonify({
            "generated_at": now(),
            "targets": [row_dict(r) for r in conn.execute("SELECT * FROM targets")],
            "templates": [row_dict(r) for r in conn.execute("SELECT * FROM templates")],
            "jobs": [row_dict(r) for r in conn.execute("SELECT * FROM import_jobs")],
        })


@app.get("/api/report/<int:job_id>")
def api_report_json(job_id: int):
    denied = _deny_foreign_job(job_id)
    if denied:
        return denied
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    return jsonify({
        "job_id": job_id, "status": payload["job"]["status"],
        "source_filename": payload["job"].get("source_filename"),
        "summary": payload["job"].get("summary") or {},
        "rows": payload["rows"], "logs": payload["logs"],
    })


def _queue_handlers() -> dict[str, Any]:
    def _analyze(payload):
        job_id = int(payload.get("job_id") or 0)
        if not job_payload(job_id):
            raise ValueError("Posao ne postoji.")
        with db() as conn:
            conn.execute("UPDATE import_jobs SET status = 'mapping', updated_at = ? WHERE id = ?", (now(), job_id))
        result = perform_mapping(job_id)
        return {"job_id": job_id, "source": result.get("source")}

    def _execute(payload):
        _run_execution(int(payload.get("job_id") or 0), int(payload.get("delay_ms", 180)),
                       int(payload.get("timeout_seconds") or 0))
        return {"started": True}

    def _email(payload):
        settings = payload.get("settings") if isinstance(payload.get("settings"), dict) else payload
        limit = min(max(int(payload.get("limit", 10)), 1), 50)
        items = fetch_attachments(settings, limit=limit)
        created = []
        for item in items:
            job_id, count, error = _create_job_from_bytes(
                item.get("data") or b"", str(item.get("filename") or "attachment.csv"),
                *_json_ids(payload), source="email",
            )
            created.append({"filename": item.get("filename"), "job_id": job_id, "rows": count, "error": error})
        audit(None, "email_ingest_queued", {"attachments": len(created)})
        return {"created": created}

    def _cloud(payload):
        provider = str(payload.get("provider") or "url").lower()
        filename = str(payload.get("filename") or "cloud_import.xlsx")
        if provider == "url":
            _assert_fetch_url(str(payload.get("url") or ""), bool(payload.get("allow_private_url")))
            content = fetch_url(str(payload.get("url") or ""))
        elif provider == "drive":
            content = drive_file(str(payload.get("file_id") or ""), str(payload.get("access_token") or ""))
        elif provider == "dropbox":
            content = dropbox_file(str(payload.get("path") or ""), str(payload.get("access_token") or ""))
        elif provider == "s3":
            content = s3_object(str(payload.get("bucket") or ""), str(payload.get("key") or ""),
                                str(payload.get("endpoint") or ""), str(payload.get("access_key") or ""),
                                str(payload.get("secret_key") or ""), str(payload.get("region") or "us-east-1"))
        else:
            raise ValueError("Nepodržan provider.")
        job_id, count, error = _create_job_from_bytes(
            content, filename, *_json_ids(payload), payload.get("sheet"), source=f"cloud:{provider}")
        if error:
            raise ValueError(error)
        return {"job_id": job_id, "rows": count}

    def _connector_source(payload):
        kind = str(payload.get("kind") or "")
        rows = fetch_rows(kind, _connector_config(payload))
        job_id = _create_job_from_rows(
            rows, str(payload.get("filename") or f"{kind}.json"),
            *_json_ids(payload), payload.get("sheet"), payload.get("dedupe_key"),
            source=f"connector:{kind}",
        )
        return {"job_id": job_id, "rows": len(rows)}

    return {
        "analyze": _analyze,
        "execute": _execute,
        "email": _email,
        "cloud": _cloud,
        "watch": lambda payload: {"running": _sync_watcher()[0]},
        "dry_run": lambda payload: _dry_run_plan(int(payload.get("job_id") or 0))["summary"],
        "source": _connector_source,
        "connector_write": lambda payload: write_rows(
            str(payload.get("kind") or ""), _connector_config(payload), payload.get("rows") or []
        ),
        "noop": lambda payload: {"ok": True},
    }


def _queue() -> JobQueue:
    global _QUEUE
    if _QUEUE is None:
        workers = int(os.environ.get("UI_JOB_WORKERS", "2"))

        def _notifying(kind, handler):
            def wrapped(payload):
                try:
                    return handler(payload)
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    telemetry.trace((payload or {}).get("job_id"), "queue_job_failed",
                                    kind=kind, error=error)
                    notify_service.notify("job_failed", {
                        "job_id": (payload or {}).get("job_id"), "status": "failed",
                        "counts": {}, "error": error,
                    })
                    raise
            return wrapped

        handlers = {k: _notifying(k, fn) for k, fn in _queue_handlers().items()}
        _QUEUE = JobQueue(db, handlers, workers=workers)
    return _QUEUE


@app.post("/api/queue")
def api_queue_enqueue():
    data = request.get_json(silent=True) or {}
    kind = str(data.get("kind") or "").strip()
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else dict(data)
    payload.pop("kind", None)
    try:
        item_id = _queue().enqueue(kind, payload, data.get("job_id"),
                                   data.get("timeout_seconds", payload.get("timeout_seconds")))
    except ValueError as exc:
        return jsonify({"error": str(exc), "available": sorted(_queue_handlers())}), 400
    if kind == "execute" and data.get("job_id"):
        _reset_execution_control(int(data["job_id"]))
    audit(data.get("job_id"), "job_queued", {"kind": kind, "queue_id": item_id})
    return jsonify({"id": item_id, "kind": kind, "status": "queued"}), 202


@app.get("/api/queue")
def api_queue_list():
    return jsonify({"items": _queue().list(
        limit=int(request.args.get("limit", 50)),
        status=request.args.get("status") or None,
        job_id=request.args.get("job_id", type=int),
    )})


@app.get("/api/queue/<int:item_id>")
def api_queue_get(item_id: int):
    item = _queue().get(item_id)
    if not item:
        return jsonify({"error": "Posao u redu ne postoji."}), 404
    return jsonify(item)


@app.post("/api/queue/<int:item_id>/cancel")
def api_queue_cancel(item_id: int):
    ok = _queue().cancel(item_id)
    return jsonify({"ok": ok}), (200 if ok else 409)


@app.post("/api/queue/<int:item_id>/retry")
def api_queue_retry(item_id: int):
    ok = _queue().retry(item_id)
    if ok:
        item = _queue().get(item_id) or {}
        if item.get("job_id"):
            _reset_execution_control(int(item["job_id"]))
    return jsonify({"ok": ok}), (200 if ok else 409)


def _timeout_watchdog() -> list[int]:
    """Označi poslove čiji je thread nestao ili zapao, iznad roka + 60 s."""
    with db() as conn:
        candidates = conn.execute(
            """SELECT j.id, j.started_at, j.timeout_seconds, t.driver
               FROM import_jobs j LEFT JOIN targets t ON t.id = j.target_id
               WHERE j.status = 'running' AND j.started_at IS NOT NULL
                 AND j.timeout_seconds > 0"""
        ).fetchall()
    swept: list[int] = []
    for row in candidates:
        if str(row["driver"] or "") == "browser_extension":
            continue  # ekstenzija namjerno ostaje u 'running' dok ne pošalje rezultat
        try:
            start = datetime.fromisoformat(str(row["started_at"]))
        except (ValueError, TypeError):
            continue
        if (datetime.now(timezone.utc) - start).total_seconds() > int(row["timeout_seconds"]) + 60:
            _stop_execution(int(row["id"]), str(row["driver"] or "demo_form"), "timeout")
            swept.append(int(row["id"]))
    if swept:
        audit(None, "timeout_sweep", {"jobs": swept})
    return swept


@app.post("/api/maintenance/timeout-sweep")
def api_timeout_sweep():
    swept = _timeout_watchdog()
    return jsonify({"swept": swept, "count": len(swept)})


def _scheduler_loop() -> None:
    while not _SCHEDULER_STOP.wait(30):
        try:
            _timeout_watchdog()
        except Exception as exc:
            telemetry.log_event("timeout_watchdog_failed", error=str(exc))
        with db() as conn:
            due = conn.execute(
                "SELECT * FROM schedules WHERE is_active = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?",
                (now(),),
            ).fetchall()
        for item in due:
            cfg = parse_json(item["config_json"], {})
            try:
                if str(item["action"]) == "watch":
                    _sync_watcher()
                elif str(item["action"]) == "cloud" and isinstance(cfg, dict):
                    _assert_fetch_url(str(cfg.get("url") or ""), bool(cfg.get("allow_private_url")))
                    _create_job_from_bytes(
                        fetch_url(str(cfg.get("url") or "")), str(cfg.get("filename") or "scheduled.xlsx"),
                        source="schedule",
                    )
                elif str(item["action"]) == "retention":
                    days = int(cfg.get("days", 90)) if isinstance(cfg, dict) else 90
                    with db() as conn:
                        expired = conn.execute(
                            "SELECT id FROM import_jobs WHERE created_at < ?", (retention_cutoff(days),)
                        ).fetchall()
                        purged = sum(purge_job_data(r["id"], conn, days)["purged"] for r in expired)
                    audit(None, "retention_run", {"days": days, "purged": purged})
                audit(None, "schedule_fired", {"id": item["id"], "name": item["name"]})
            except Exception as exc:
                audit(None, "schedule_failed", {"id": item["id"], "error": str(exc)})
            nxt = (datetime.now(timezone.utc) + timedelta(minutes=int(item["every_minutes"]))).isoformat(timespec="seconds")
            with db() as conn:
                conn.execute("UPDATE schedules SET last_run_at = ?, next_run_at = ? WHERE id = ?",
                             (now(), nxt, item["id"]))


# ---------------------------------------------------------------------------
# Izvoz
# ---------------------------------------------------------------------------

@app.get("/api/jobs/<int:job_id>/export")
def api_export(job_id: int):
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    fields: list[str] = []
    for r in payload["rows"]:
        for k in r["mapped_payload"].keys():
            if k not in fields:
                fields.append(k)
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["source_row", "status", "confidence", "needs_review", "skip_row", "reason",
                     "error_message", "override_note", *fields])
    for r in payload["rows"]:
        writer.writerow([
            r["source_row_number"], r["status"], r["confidence"], r["needs_review"], r["skip_row"],
            r["reason"] or "", r["error_message"] or "", r["override_note"] or "",
            *[r["mapped_payload"].get(f, "") for f in fields],
        ])
    data = output.getvalue().encode("utf-8-sig")
    return send_file(io.BytesIO(data), mimetype="text/csv", as_attachment=True,
                     download_name=f"import_{job_id}_izvjestaj.csv")


@app.get("/api/convert/formats")
def api_convert_formats():
    """Popis izlaznih formata (PDF, XLSX, ODS, CSV, JSON, XML)."""
    return jsonify({"items": [
        {"key": key, **info} for key, info in EXPORT_FORMATS.items()
    ]})


@app.post("/api/convert")
def api_convert():
    """Pretvori uploadani Excel/CSV/PDF u traženi izlazni format.

    Koristi isti sigurnosni lanac kao i uvoz: malware skeniranje, openpyxl /
    pypdf / pdfplumber parsiranje i reportlab/openpyxl za izlaz. Tajne i tuđi
    izvorni kod se ne prenose; sve se događa lokalno na serveru.
    """
    fmt = str(request.form.get("format") or "pdf").lower().strip()
    if fmt not in EXPORT_FORMATS:
        return jsonify({"error": f"Nepodržan format: {fmt}."}), 400
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "Nedostaje datoteka."}), 400
    data = upload.read()
    scan = scan_bytes(data, upload.filename)
    if not scan["ok"]:
        return jsonify({"error": "Datoteka nije prošla sigurnosnu provjeru: "
                        + "; ".join(scan["findings"][:5])}), 400
    try:
        rows, _columns, sheet = parse_table(data, upload.filename)
    except Exception as exc:
        return jsonify({"error": f"Datoteka se ne može pročitati: {exc}"}), 400
    if not rows:
        return jsonify({"error": "U datoteci nema tabličnih redaka."}), 400
    title = f"Pretvorba: {upload.filename}"
    if sheet:
        title += f" ({sheet})"
    try:
        payload, mimetype, ext = export_bytes(rows, fmt, title=title)
    except Exception as exc:
        return jsonify({"error": f"Izvoz nije uspio: {exc}"}), 500
    audit(None, "file_converted", {"source": upload.filename, "format": fmt,
                                   "rows": len(rows)})
    return send_file(io.BytesIO(payload), mimetype=mimetype, as_attachment=True,
                     download_name=f"convert_{fmt}.{ext}")


@app.get("/api/jobs/<int:job_id>/download")
def api_job_download(job_id: int):
    """Preuzmi obrađeni posao u PDF/XLSX/ODS/CSV/JSON/XML formatu."""
    payload = job_payload(job_id)
    if not payload:
        return jsonify({"error": "Posao ne postoji."}), 404
    fmt = str(request.args.get("format") or "pdf").lower().strip()
    if fmt not in EXPORT_FORMATS:
        return jsonify({"error": f"Nepodržan format: {fmt}."}), 400
    rows: list[dict[str, Any]] = []
    for row in payload["rows"]:
        merged: dict[str, Any] = {
            "source_row": row["source_row_number"],
            "status": row["status"],
            "needs_review": row["needs_review"],
            "reason": row["reason"] or "",
            "error_message": row["error_message"] or "",
        }
        mapped = row.get("mapped_payload") or {}
        if isinstance(mapped, dict):
            merged.update(mapped)
        rows.append(merged)
    try:
        data, mimetype, ext = export_bytes(
            rows, fmt, title=f"Uvoz #{job_id}",
            columns=["source_row", "status", "needs_review", "reason", "error_message"]
                    + columns_from_rows(rows),
        )
    except Exception as exc:
        return jsonify({"error": f"Izvoz nije uspio: {exc}"}), 500
    return send_file(io.BytesIO(data), mimetype=mimetype, as_attachment=True,
                     download_name=f"import_{job_id}.{ext}")


def production_security_issues(host: str | None = None) -> list[str]:
    """Popis sigurnosnih uvjeta koje produkcijska instalacija mora ispuniti."""
    issues: list[str] = []
    bound_host = host or os.environ.get("UI_HOST", "127.0.0.1")
    if not AUTH_ENABLED:
        issues.append("UI_AUTH_ENABLED=0 — prijava je isključena.")
        if bound_host not in ("127.0.0.1", "localhost", "::1", ""):
            issues.append(f"Poslužitelj sluša na {bound_host} bez prijave.")
    if not os.environ.get("UI_SECRET_KEY"):
        issues.append("UI_SECRET_KEY nije postavljen (tajne ovise o DPAPI-ju istog procesa).")
    if not INCOMING_SECRET:
        issues.append("UI_INCOMING_SECRET nije postavljen — ulazni webhook nije potpisan.")
    return issues


def start_background_workers() -> None:
    """Scheduler, watcher i red poslova pod DB leaseom.

    Više WSGI radnika može pozvati ovu funkciju: samo jedan drži lease za
    ``scheduler`` odnosno ``job-queue``. Ako leader padne, drugi radnik
    preuzima lease u roku od TTL-a. ``wsgi.main()`` i ``__main__`` koriste
    istu ulaznu točku.
    """
    telemetry.configure_logging()
    for issue in production_security_issues():
        telemetry.log_event("security.production_warning", issue=issue)
    from services.leader import leader_loop

    try:
        ttl = max(10, int(os.environ.get("UI_LEADER_TTL", "60")))
    except (TypeError, ValueError):
        ttl = 60
    telemetry.log_event("workers.starting", ttl=ttl)

    watcher_started = False

    def _scheduler_with_watcher() -> None:
        nonlocal watcher_started
        if not watcher_started:
            watcher_started = True
            try:
                _sync_watcher()
            except Exception as exc:
                telemetry.log_event("watcher.start_error", error=str(exc))
        _scheduler_loop()  # beskonačna petlja; heartbeat u leader_loopu drži lease

    def _queue_keepalive() -> None:
        _queue().start()  # idempotentno; samo održavamo lease i budnost radnika

    threading.Thread(
        target=leader_loop,
        args=("scheduler", _scheduler_with_watcher, 30.0),
        kwargs={"ttl_seconds": ttl, "stop": _SCHEDULER_STOP},
        name="leader-scheduler", daemon=True,
    ).start()
    threading.Thread(
        target=leader_loop,
        args=("job-queue", _queue_keepalive, 15.0),
        kwargs={"ttl_seconds": ttl},
        name="leader-job-queue", daemon=True,
    ).start()


if __name__ == "__main__":
    print("=" * 68)
    print("UNIVERZALNI IMPORT — aplikacija")
    print("Otvori: http://127.0.0.1:5000")
    print("Demo ciljna forma: http://127.0.0.1:5000/demo/target-form")
    print("AI: " + provider_status({
        "provider": get_ai_settings().get("provider", ""),
        "api_key": get_ai_settings().get("api_key", ""),
        "model": get_ai_settings().get("model", ""),
        "endpoint": get_ai_settings().get("endpoint", ""),
    })["detail"])
    print("=" * 68)
    start_background_workers()
    host = os.environ.get("UI_HOST", "127.0.0.1")
    port = int(os.environ.get("UI_PORT", "5000"))
    app.run(host=host, port=port, debug=False, threaded=True)
