"""Unit tests for the optional DB backend adapter — SQLite only, no PG server."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import services.db_backend as backend  # noqa: E402


SAMPLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS flags (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO flags (key, value) VALUES ('ready', '1');
"""


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("UI_DATABASE_URL", raising=False)


@pytest.fixture
def sqlite_url(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path.as_posix()}/backend.db"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("UI_DATABASE_URL", raising=False)
    return url


def test_database_url_respects_env(clean_env, monkeypatch):
    assert backend.database_url() is None
    monkeypatch.setenv("UI_DATABASE_URL", "sqlite:///fallback.db")
    assert backend.database_url() == "sqlite:///fallback.db"
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/ui")
    assert backend.database_url() == "postgresql://localhost/ui"
    monkeypatch.setenv("DATABASE_URL", "   ")
    assert backend.database_url() == "sqlite:///fallback.db"


def test_is_postgres_false_for_sqlite_and_none(clean_env, monkeypatch):
    assert backend.is_postgres() is False
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    assert backend.is_postgres() is False
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/ui")
    assert backend.is_postgres() is True


def test_connect_returns_working_sqlite_connection(sqlite_url):
    conn = backend.connect()
    try:
        assert isinstance(conn, sqlite3.Connection)
        assert conn.row_factory is sqlite3.Row
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO probe (note) VALUES (?)", ("radi",))
        conn.commit()
        row = conn.execute("SELECT id, note FROM probe").fetchone()
        assert row["note"] == "radi"
        assert dict(row) == {"id": 1, "note": "radi"}
    finally:
        conn.close()


def test_connect_uses_default_db_without_url(clean_env):
    conn = backend.connect()
    try:
        assert isinstance(conn, sqlite3.Connection)
        assert conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
    finally:
        conn.close()


def test_connect_rejects_unsupported_scheme(clean_env, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mysql://localhost/ui")
    assert backend.is_postgres() is False
    with pytest.raises(RuntimeError, match="Unsupported DATABASE_URL scheme"):
        backend.connect()


def test_connect_postgres_missing_driver_has_clear_error(clean_env, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/ui")
    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.setitem(sys.modules, "psycopg.rows", None)
    with pytest.raises(RuntimeError, match=r"psycopg\[binary\]"):
        backend.connect()


def test_table_columns_works_on_sqlite(sqlite_url):
    conn = backend.connect()
    try:
        conn.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        conn.commit()
        assert backend.table_columns("sample", conn) == {"id", "title"}
        assert backend.table_columns("sample") == {"id", "title"}
        assert backend.table_columns("does_not_exist", conn) == set()
    finally:
        conn.close()


def test_table_columns_rejects_unsafe_identifier(sqlite_url):
    with pytest.raises(ValueError, match="Unsafe SQL identifier"):
        backend.table_columns("sample; DROP TABLE sample")


def test_migrate_add_column_works_on_sqlite(sqlite_url):
    conn = backend.connect()
    try:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        conn.commit()
        assert backend.migrate_add_column("notes", "flag", "INTEGER NOT NULL DEFAULT 0", conn) is True
        assert "flag" in backend.table_columns("notes", conn)
        assert backend.migrate_add_column("notes", "flag", "INTEGER NOT NULL DEFAULT 0", conn) is False
        conn.execute("INSERT INTO notes (body) VALUES ('test')")
        conn.commit()
        assert conn.execute("SELECT flag FROM notes").fetchone()["flag"] == 0
        assert backend.migrate_add_column("notes", "tag", "TEXT NOT NULL DEFAULT ''") is True
        assert "tag" in backend.table_columns("notes")
    finally:
        conn.close()


def test_init_schema_creates_tables_from_sample(sqlite_url):
    backend.init_schema(SAMPLE_SCHEMA)
    assert backend.table_columns("items") == {"id", "name", "payload_json"}
    assert backend.table_columns("flags") == {"key", "value"}
    conn = backend.connect()
    try:
        assert conn.execute("SELECT value FROM flags WHERE key = 'ready'").fetchone()["value"] == "1"
        conn.execute("INSERT INTO items (name) VALUES ('prvi')")
        conn.commit()
        assert conn.execute("SELECT id, payload_json FROM items").fetchone()["id"] == 1
    finally:
        conn.close()
    backend.init_schema(SAMPLE_SCHEMA)  # idempotent


def test_init_schema_accepts_active_connection(sqlite_url):
    conn = backend.connect()
    try:
        backend.init_schema(SAMPLE_SCHEMA, conn)
        assert backend.table_columns("items", conn) == {"id", "name", "payload_json"}
    finally:
        conn.close()


def test_translate_placeholders_ignores_literals_and_comments():
    assert backend.translate_placeholders("SELECT * FROM t WHERE a = ? AND b = ?") == (
        "SELECT * FROM t WHERE a = %s AND b = %s"
    )
    assert backend.translate_placeholders("SELECT '?' AS q, \"?\" AS c FROM t WHERE a = ?") == (
        "SELECT '?' AS q, \"?\" AS c FROM t WHERE a = %s"
    )
    assert backend.translate_placeholders("-- ? comment\nSELECT ?") == "-- ? comment\nSELECT %s"
    assert backend.translate_placeholders("SELECT $$?$$, $tag$?$tag$ WHERE x = ?") == (
        "SELECT $$?$$, $tag$?$tag$ WHERE x = %s"
    )
    assert backend.translate_placeholders("SELECT 'it''s ?' WHERE a = ?") == (
        "SELECT 'it''s ?' WHERE a = %s"
    )


def test_to_postgres_sql_rewrites_sqlite_dialect():
    ddl = backend.to_postgres_sql(
        "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '')"
    )
    assert ddl == "CREATE TABLE t (id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL DEFAULT '')"
    upsert = backend.to_postgres_sql(
        "INSERT OR IGNORE INTO flags (key, value) VALUES (?, ?)"
    )
    assert upsert == "INSERT INTO flags (key, value) VALUES (%s, %s) ON CONFLICT DO NOTHING"
    assert backend.to_postgres_sql("INSERT INTO t (a) VALUES (?)") == "INSERT INTO t (a) VALUES (%s)"


def test_split_sql_ignores_semicolons_in_strings():
    statements = backend.split_sql(SAMPLE_SCHEMA)
    assert len(statements) == 3
    assert statements[0].startswith("CREATE TABLE IF NOT EXISTS items")
    assert "VALUES ('ready', '1')" in statements[2]


def test_pg_style_row_is_dict_compatible():
    row = backend._Row({"id": 7, "name": "test"})
    assert row["id"] == 7
    assert row[0] == 7
    assert set(row.keys()) == {"id", "name"}
    assert dict(row) == {"id": 7, "name": "test"}
