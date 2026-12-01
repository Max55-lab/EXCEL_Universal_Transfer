"""Versioned, domain-agnostic prompt templates stored in ``prompt_versions``.

The registry keeps prompt bodies in the application database so a prompt can be
pinned, activated and compared without editing ``prompts/*.txt`` at runtime.
Bodies are never interpreted as code: rendering uses ``str.format_map`` with a
mapping that returns an empty string for *any* missing variable, so a template
can never raise ``KeyError`` because a caller forgot a variable.

Template syntax
---------------
Both ``{{NAME}}`` (the syntax used by ``universal_mapper_prompt.txt``) and
``{NAME}`` are treated as variables. Literal braces -- including the JSON
example embedded in the seeded prompt -- are escaped before formatting and
stay untouched.  For example::

    register("greet", 'Hi {{NAME}}! Payload: {"ok": true}')
    render("greet", NAME="Ada")  -> 'Hi Ada! Payload: {"ok": true}'

Versions are deterministic: ``v1-<sha256(name + body)[:12]>``. Registering the
same name/body twice is idempotent; the first version of a name is activated
automatically, later versions need an explicit :func:`activate`.

Storage uses ``services.db_backend``; pass ``conn=`` from an existing
transaction or leave it out to open a short-lived connection.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from services import db_backend

BASE_DIR = Path(__file__).resolve().parent.parent
PROMPT_PATH = BASE_DIR / "prompts" / "universal_mapper_prompt.txt"

DEFAULT_PROMPT_NAME = "universal_mapper"

# Friendly aliases so callers can use the file stem without creating a second
# copy of the same prompt body.
_ALIASES = {
    "universal_mapper_prompt": DEFAULT_PROMPT_NAME,
    "mapper": DEFAULT_PROMPT_NAME,
    "universal": DEFAULT_PROMPT_NAME,
}

SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS prompt_versions (
        name TEXT NOT NULL,
        version TEXT NOT NULL,
        body TEXT NOT NULL,
        created_at TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (name, version)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_prompt_versions_active ON prompt_versions (name, is_active)",
)

_TOKEN_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}|\{([A-Za-z_][A-Za-z0-9_]*)\}")


class _Empty(str):
    """Empty value that tolerates attribute/index access and format specs."""

    def __getattr__(self, name: str) -> "_Empty":
        return self

    def __getitem__(self, key: Any) -> "_Empty":
        return self

    def __format__(self, spec: str) -> str:
        return ""


class _SafeFormatDict(dict):
    """``format_map`` mapping: missing/unset variables render as empty text."""

    def __missing__(self, key: Any) -> _Empty:
        return _Empty("")


class PromptRecord(dict):
    """Dict-like prompt row: ``rec["body"]``, ``rec.body`` and ``str(rec)`` work."""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:  # pragma: no cover - defensive attribute access
            raise AttributeError(key) from exc

    def __str__(self) -> str:
        return str(self.get("body", ""))


@contextmanager
def _connection(conn: Any | None) -> Iterator[Any]:
    """Use the caller's connection, or own a short-lived one."""
    own = conn is None
    if own:
        conn = db_backend.connect()
    try:
        yield conn
        if own:
            conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def _ensure_schema(conn: Any) -> None:
    for statement in SCHEMA_STATEMENTS:
        sql = statement if isinstance(conn, sqlite3.Connection) else db_backend.to_postgres_sql(statement)
        conn.execute(sql)


def _resolve_name(name: str) -> str:
    key = str(name or "").strip()
    if not key:
        raise ValueError("Prompt name is required.")
    return _ALIASES.get(key.lower(), key)


def _version_id(name: str, body: str) -> str:
    digest = hashlib.sha256(f"{name}\x00{body}".encode("utf-8")).hexdigest()[:12]
    return f"v1-{digest}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def register(name: str, body: str, conn: Any | None = None) -> str:
    """Store a prompt body and return its deterministic version id."""
    key = _resolve_name(name)
    text = str(body or "")
    version = _version_id(key, text)
    with _connection(conn) as active_conn:
        _ensure_schema(active_conn)
        exists = active_conn.execute(
            "SELECT 1 FROM prompt_versions WHERE name = ? AND version = ?", (key, version)
        ).fetchone()
        if not exists:
            active_conn.execute(
                """INSERT INTO prompt_versions (name, version, body, created_at, is_active)
                   VALUES (?, ?, ?, ?, 0)""",
                (key, version, text, _now()),
            )
        # The first registered version becomes the default automatically.
        has_active = active_conn.execute(
            "SELECT 1 FROM prompt_versions WHERE name = ? AND is_active = 1 LIMIT 1", (key,)
        ).fetchone()
        if not has_active:
            active_conn.execute(
                "UPDATE prompt_versions SET is_active = 1 WHERE name = ? AND version = ?",
                (key, version),
            )
    return version


def activate(name: str, version: str, conn: Any | None = None) -> bool:
    """Make ``version`` the active one; return False if it does not exist."""
    key = _resolve_name(name)
    with _connection(conn) as active_conn:
        _ensure_schema(active_conn)
        found = active_conn.execute(
            "SELECT 1 FROM prompt_versions WHERE name = ? AND version = ?", (key, version)
        ).fetchone()
        if not found:
            return False
        active_conn.execute("UPDATE prompt_versions SET is_active = 0 WHERE name = ?", (key,))
        active_conn.execute(
            "UPDATE prompt_versions SET is_active = 1 WHERE name = ? AND version = ?",
            (key, version),
        )
    return True


def get(name: str, version: str | None = None, conn: Any | None = None) -> PromptRecord | None:
    """Return the active version, an explicit version, or ``None`` if absent."""
    key = _resolve_name(name)
    with _connection(conn) as active_conn:
        _ensure_schema(active_conn)
        if version:
            row = active_conn.execute(
                """SELECT name, version, body, created_at, is_active
                   FROM prompt_versions WHERE name = ? AND version = ?""",
                (key, str(version)),
            ).fetchone()
        else:
            row = active_conn.execute(
                """SELECT name, version, body, created_at, is_active
                   FROM prompt_versions WHERE name = ? AND is_active = 1
                   ORDER BY created_at DESC LIMIT 1""",
                (key,),
            ).fetchone()
            if not row:  # defensiveness: a row may exist with no active flag
                row = active_conn.execute(
                    """SELECT name, version, body, created_at, is_active
                       FROM prompt_versions WHERE name = ?
                       ORDER BY created_at DESC, version DESC LIMIT 1""",
                    (key,),
                ).fetchone()
    return PromptRecord(dict(row)) if row else None


def render(name: str, *, conn: Any | None = None, **vars: Any) -> str:
    """Render a stored template; missing variables become empty strings.

    ``conn`` is keyword-only and is never passed to the template itself.
    """
    record = get(name, conn=conn)
    if record is None:
        raise KeyError(f"Unknown prompt: {name!r}")
    values = {key: ("" if value is None else value) for key, value in vars.items()}
    safe = _SafeFormatDict(values)

    parts: list[str] = []
    position = 0
    for match in _TOKEN_RE.finditer(record["body"]):
        literal = record["body"][position:match.start()]
        parts.append(literal.replace("{", "{{").replace("}", "}}"))
        variable = match.group(1) or match.group(2)
        parts.append("{" + variable + "}")
        position = match.end()
    parts.append(record["body"][position:].replace("{", "{{").replace("}", "}}"))
    return "".join(parts).format_map(safe)


def seed_from_file(
    path: str | Path | None = None,
    name: str | None = None,
    conn: Any | None = None,
) -> str:
    """Register (or reuse) the prompt shipped in ``prompts/`` and return its id."""
    prompt_path = Path(path) if path is not None else PROMPT_PATH
    body = prompt_path.read_text(encoding="utf-8")
    return register(name or DEFAULT_PROMPT_NAME, body, conn=conn)
