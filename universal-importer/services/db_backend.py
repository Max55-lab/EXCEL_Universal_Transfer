"""Optional database backend adapter for ``app.py`` (SQLite by default, Postgres on demand).

The rest of the application speaks the small SQLite subset used by ``app.py``:
``with ... as conn``, ``conn.execute(sql, params)`` with ``?`` placeholders,
cursors with ``fetchone()``/``fetchall()``/``lastrowid``, rows supporting
``row["col"]``/``row.keys()``/``dict(row)``, ``executescript()``,
``executemany()``, ``commit()`` and ``rollback()``.  This module keeps that
surface unchanged for SQLite (a real ``sqlite3.Connection`` is returned) and
provides a thin compatibility wrapper when ``DATABASE_URL`` points at Postgres.

Switching to Postgres
---------------------
1. Install the optional driver: ``pip install "psycopg[binary]"``.
2. Set ``DATABASE_URL`` (or ``UI_DATABASE_URL``) to a ``postgres://`` or
   ``postgresql://`` URL.  With no URL, or with a ``sqlite:///...`` URL, the
   app behaves exactly as before (including the original data/universal_importer.db).
3. In ``app.py`` import::

       from services.db_backend import (
           connect, init_schema, migrate_add_column, table_columns,
       )

   Replace every ``with db() as conn:`` with ``with connect() as conn:``
   (the old ``db()`` helper can stay as an alias for backwards compatibility).
4. Replace the manual ``PRAGMA table_info(...)`` migration checks in
   ``init_db()`` with ``table_columns("targets", conn)`` etc., or use
   ``migrate_add_column("import_jobs", "dry_run", "INTEGER NOT NULL DEFAULT 0", conn)``.
   Call ``init_schema(SCHEMA, conn)`` instead of ``conn.executescript(SCHEMA)``;
   it rewrites ``INTEGER PRIMARY KEY AUTOINCREMENT`` to ``BIGSERIAL PRIMARY KEY``
   and ``INSERT OR IGNORE`` to ``INSERT ... ON CONFLICT DO NOTHING`` for Postgres.
5. Keep to the portable SQL subset: no SQLite-only functions (``strftime``,
   ``rowid``, ``GLOB``), no detached-row assumptions, and prefer
   ``ON CONFLICT(...) DO UPDATE`` over ``REPLACE INTO``.  JSON payloads remain
   plain ``TEXT`` columns, so ``json.dumps``/``json.loads`` and ``row_dict``
   need no changes.

Caveats for the caller
----------------------
* ``row_dict(row)`` keeps working: wrapper rows expose ``keys()`` and
  ``__getitem__`` (plus integer indexing), so ``dict(row)`` still succeeds.
* ``cur.lastrowid`` is emulated on Postgres with ``lastval()``; it is correct
  for the single-row ``INSERT`` statements used by ``app.py``.  Code reading
  ``lastrowid`` after an upsert that takes the conflict branch should use
  ``RETURNING id`` instead.
* ``sqlite3.IntegrityError`` handlers must also catch ``psycopg.errors.IntegrityError``
  when running on Postgres (use a shared tuple, e.g. ``_INTEGRITY_ERRORS``).
* Postgres wrapper connections close at the end of ``with connect() as conn:``
  (SQLite context managers only commit).  Do not reuse the connection after
  the block; rows returned by ``fetch*()`` are detached copies and remain safe.
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import unquote, urlparse

_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_SQLITE_PATH = _ROOT / "data" / "universal_importer.db"

_PG_SCHEMES = ("postgres://", "postgresql://", "postgresql+psycopg://", "pg://")

PSYCOPG_HINT = 'Postgres support requires psycopg: pip install "psycopg[binary]"'

_AUTOINCREMENT_RE = re.compile(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.IGNORECASE)
_INSERT_OR_IGNORE_RE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOLLAR_TAG_RE = re.compile(r"\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$")


# ---------------------------------------------------------------------------
# Environment / URL handling
# ---------------------------------------------------------------------------

def database_url() -> str | None:
    """Return the configured ``DATABASE_URL`` (or ``UI_DATABASE_URL`` fallback).

    Empty/whitespace-only values are ignored, so an explicitly blank variable
    behaves like no configuration at all.
    """
    for name in ("DATABASE_URL", "UI_DATABASE_URL"):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return None


def is_postgres() -> bool:
    """True when the configured URL selects a Postgres backend."""
    url = database_url()
    return bool(url and url.lower().startswith(_PG_SCHEMES))


def _is_sqlite_url(url: str) -> bool:
    return url.lower().startswith("sqlite:")


def _sqlite_target(url: str | None) -> str:
    """Resolve the SQLite filename for ``connect()``.

    No URL -> the app's original ``data/universal_importer.db``.  A
    ``sqlite:///relative.db`` URL resolves relative to the project root;
    ``sqlite:///:memory:`` stays in memory.
    """
    if not url:
        return str(_DEFAULT_SQLITE_PATH)
    parsed = urlparse(url)
    raw_path = unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        # sqlite://hostname/path is not a thing; treat the host as the first path part.
        return str(_ROOT / parsed.netloc / raw_path.lstrip("/"))
    path = raw_path.lstrip("/") if raw_path.startswith("/") else raw_path
    if not path or path == ":memory:":
        return ":memory:"
    candidate = Path(path)
    return str(candidate if candidate.is_absolute() else _ROOT / candidate)


# ---------------------------------------------------------------------------
# Portable SQL helpers
# ---------------------------------------------------------------------------

def _iter_sql_chars(sql: str) -> Iterator[tuple[str, bool]]:
    """Yield ``(character, is_code)``; strings/comments are marked as non-code.

    Used by both placeholder translation and statement splitting so that a
    ``?`` or ``;`` inside a JSON string literal is never mistaken for syntax.
    """
    i, size = 0, len(sql)
    while i < size:
        ch = sql[i]
        if ch == "-" and sql.startswith("--", i):
            end = sql.find("\n", i + 2)
            end = size if end < 0 else end
            for c in sql[i:end]:
                yield c, False
            i = end
            continue
        if ch == "/" and sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            end = size if end < 0 else end + 2
            for c in sql[i:end]:
                yield c, False
            i = end
            continue
        if ch in ("'", '"'):
            quote = ch
            start = i
            i += 1
            while i < size:
                if sql[i] == quote:
                    if i + 1 < size and sql[i + 1] == quote:  # SQL escaped quote
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            for c in sql[start:i]:
                yield c, False
            continue
        dollar = _DOLLAR_TAG_RE.match(sql, i)
        if dollar:
            tag = dollar.group(0)
            end = sql.find(tag, dollar.end())
            end = size if end < 0 else end + len(tag)
            for c in sql[i:end]:
                yield c, False
            i = end
            continue
        yield ch, True
        i += 1


def translate_placeholders(sql: str) -> str:
    """Translate SQLite ``?`` placeholders to Postgres ``%s``.

    Question marks inside string literals, quoted identifiers, dollar-quoted
    blocks and comments are left untouched.  Postgres JSON operators ``?``,
    ``?|`` and ``?&`` are not used by this app; use a literal string or
    ``jsonb_exists`` if you need them on Postgres.
    """
    out: list[str] = []
    for ch, code in _iter_sql_chars(sql):
        out.append("%s" if (code and ch == "?") else ch)
    return "".join(out)


def to_postgres_sql(sql: str) -> str:
    """Rewrite the small SQLite dialect used by ``app.py`` for Postgres."""
    had_insert_or_ignore = bool(_INSERT_OR_IGNORE_RE.search(sql))
    converted = _AUTOINCREMENT_RE.sub("BIGSERIAL PRIMARY KEY", sql)
    converted = _INSERT_OR_IGNORE_RE.sub("INSERT INTO", converted)
    # INSERT OR IGNORE needs an explicit conflict clause on Postgres; a bare
    # DO NOTHING covers both primary-key and unique-index conflicts.
    if had_insert_or_ignore and "ON CONFLICT" not in converted.upper():
        converted = re.sub(r";\s*$", "", converted).rstrip() + " ON CONFLICT DO NOTHING"
    return translate_placeholders(converted)


def split_sql(script: str) -> list[str]:
    """Split a schema script on semicolons outside strings/comments."""
    statements: list[str] = []
    buffer: list[str] = []
    for ch, code in _iter_sql_chars(script):
        if ch == ";" and code:
            statement = "".join(buffer).strip()
            if statement and any(is_code for _, is_code in _iter_sql_chars(statement)):
                statements.append(statement)
            buffer = []
        else:
            buffer.append(ch)
    statement = "".join(buffer).strip()
    if statement and any(is_code for _, is_code in _iter_sql_chars(statement)):
        statements.append(statement)
    return statements


def _validate_identifier(name: str) -> None:
    if not _IDENTIFIER_RE.match(name or ""):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")


# ---------------------------------------------------------------------------
# Postgres compatibility wrappers
# ---------------------------------------------------------------------------

class _Row:
    """Detached, dict-backed row compatible with ``sqlite3.Row`` usage."""

    __slots__ = ("_data",)

    def __init__(self, data: dict[str, Any] | Any) -> None:
        self._data = dict(data)

    def keys(self):
        return self._data.keys()

    def values(self):
        return self._data.values()

    def items(self):
        return self._data.items()

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return list(self._data.values())[key]
        return self._data[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._data.values())

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: str) -> bool:
        return key in self._data

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return f"_Row({self._data!r})"


class _Cursor:
    """Cursor adapter with a SQLite-like ``execute``/``lastrowid`` surface."""

    __slots__ = ("_cursor", "_connection")

    def __init__(self, cursor: Any, connection: "_PostgresConnection") -> None:
        self._cursor = cursor
        self._connection = connection

    def execute(self, sql: str, params: Any = None) -> "_Cursor":
        self._cursor.execute(to_postgres_sql(sql), params)
        return self

    def executemany(self, sql: str, seq: Iterable[Any]) -> "_Cursor":
        self._cursor.executemany(to_postgres_sql(sql), seq)
        return self

    def fetchone(self) -> _Row | None:
        row = self._cursor.fetchone()
        return _Row(row) if row is not None else None

    def fetchall(self) -> list[_Row]:
        return [_Row(row) for row in self._cursor.fetchall()]

    def fetchmany(self, size: int | None = None) -> list[_Row]:
        rows = self._cursor.fetchmany(size) if size is not None else self._cursor.fetchmany()
        return [_Row(row) for row in rows]

    @property
    def lastrowid(self) -> Any:
        """Emulate SQLite's ``lastrowid`` via the session's last sequence value."""
        return self._connection._lastrowid()

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def description(self) -> Any:
        return self._cursor.description

    def close(self) -> None:
        self._cursor.close()


class _PostgresConnection:
    """Minimal SQLite-shaped facade over a psycopg connection."""

    __slots__ = ("_conn", "_cursors")

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._cursors: list[_Cursor] = []

    def _cursor(self) -> _Cursor:
        # sqlite3.Connection.execute() returns a fresh cursor per call; mirror
        # that so concurrent result sets and lastrowid do not clobber each other.
        cursor = _Cursor(self._conn.cursor(), self)
        self._cursors.append(cursor)
        return cursor

    def execute(self, sql: str, params: Any = None) -> _Cursor:
        return self._cursor().execute(sql, params)

    def executemany(self, sql: str, seq: Iterable[Any]) -> _Cursor:
        return self._cursor().executemany(sql, seq)

    def executescript(self, script: str) -> _Cursor:
        cursor = self._cursor()
        for statement in split_sql(script):
            cursor.execute(statement)
        return cursor

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        for cursor in self._cursors:
            try:
                cursor.close()
            except Exception:  # pragma: no cover - defensive cleanup
                pass
        self._cursors.clear()
        if not getattr(self._conn, "closed", False):
            self._conn.close()

    def _lastrowid(self) -> Any:
        try:
            with self._conn.cursor() as cursor:
                cursor.execute("SELECT lastval()")
                row = cursor.fetchone()
                return row[0] if row else None
        except Exception:  # no sequence used yet / no privilege: mirror SQLite's None
            return None

    def __enter__(self) -> "_PostgresConnection":
        return self

    def __exit__(self, exc_type, exc: Any, tb: Any) -> bool:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def _connect_postgres(url: str) -> _PostgresConnection:  # pragma: no cover - needs a server
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError(PSYCOPG_HINT) from exc
    if url.lower().startswith("postgresql+psycopg://"):
        url = "postgresql://" + url.split("://", 1)[1]
    elif url.lower().startswith("pg://"):
        url = "postgresql://" + url.split("://", 1)[1]
    return _PostgresConnection(psycopg.connect(url, row_factory=dict_row))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def connect() -> sqlite3.Connection | _PostgresConnection:
    """Open a connection for the configured backend.

    SQLite (the default) returns a plain ``sqlite3.Connection`` with
    ``row_factory = sqlite3.Row`` and ``PRAGMA foreign_keys = ON``, exactly
    like ``app.db()``.  Postgres returns a wrapper that accepts the same SQL
    and cursor patterns; see the module docstring for the required driver and
    the ``app.py`` integration steps.
    """
    url = database_url()
    if not url or _is_sqlite_url(url):
        conn = sqlite3.connect(_sqlite_target(url), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn
    if is_postgres():
        return _connect_postgres(url)
    raise RuntimeError(
        f"Unsupported DATABASE_URL scheme in {url!r}; use postgres://, "
        "postgresql:// or sqlite:///... (or leave it unset)."
    )


def table_columns(table: str, conn: sqlite3.Connection | _PostgresConnection | None = None) -> set[str]:
    """Return the set of column names for ``table`` on either backend.

    Pass the active ``conn`` from ``init_db()`` so freshly added columns are
    visible inside the same transaction.  With no connection, a short-lived
    one is opened and closed.  Replaces all ``PRAGMA table_info(...)`` checks.
    """
    _validate_identifier(table)
    if conn is None:
        conn = connect()
        try:
            return table_columns(table, conn)
        finally:
            conn.close()
    if isinstance(conn, sqlite3.Connection):
        return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    rows = conn.execute(
        """SELECT column_name AS name FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = ?""",
        (table,),
    ).fetchall()
    return {row["name"] for row in rows}


def migrate_add_column(
    table: str,
    name: str,
    definition: str,
    conn: sqlite3.Connection | _PostgresConnection | None = None,
) -> bool:
    """Add ``name <definition>`` to ``table`` if it is missing; return whether added.

    ``definition`` is trusted SQL (e.g. ``"TEXT NOT NULL DEFAULT '{}'"``).
    Identifiers are validated; values must be passed via placeholders.
    """
    _validate_identifier(table)
    _validate_identifier(name)
    if conn is None:
        conn = connect()
        try:
            return migrate_add_column(table, name, definition, conn)
        finally:
            conn.close()
    if name in table_columns(table, conn):
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    return True


def init_schema(
    schema_sql: str,
    conn: sqlite3.Connection | _PostgresConnection | None = None,
) -> None:
    """Execute the app's ``SCHEMA`` script on either backend.

    SQLite keeps ``executescript()`` byte-for-byte.  Postgres gets one
    statement at a time with ``INTEGER PRIMARY KEY AUTOINCREMENT`` ->
    ``BIGSERIAL PRIMARY KEY`` and ``INSERT OR IGNORE`` -> ``ON CONFLICT DO
    NOTHING`` rewrites.  Pass the active ``conn`` when calling from
    ``init_db()``; otherwise a short-lived connection is used.
    """
    if conn is None:
        conn = connect()
        try:
            init_schema(schema_sql, conn)
            if not isinstance(conn, sqlite3.Connection):
                conn.commit()
        finally:
            conn.close()
        return
    # Both connection types expose executescript(); for SQLite this is the
    # original sqlite3.Connection call, unchanged.
    conn.executescript(schema_sql)
