"""Backup/restore tests — SQLite only, no server and no real project DB."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import backup, db_backend, restore  # noqa: E402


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
"""


@pytest.fixture
def app_db(monkeypatch, tmp_path):
    db_file = tmp_path / "app.db"
    monkeypatch.delenv("UI_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")

    conn = db_backend.connect()
    try:
        conn.executescript(SAMPLE_SCHEMA)
        conn.execute("INSERT INTO items (name, payload_json) VALUES (?, ?)", ("prvi", "{}"))
        conn.execute("INSERT INTO flags (key, value) VALUES ('ready', '1')")
        conn.commit()
    finally:
        conn.close()
    return db_file


def _manifest_for(db_file: Path) -> dict:
    return backup.read_manifest(db_file.with_name(f"{db_file.stem}.manifest.json"))


def test_backup_contains_schema_data_and_manifest(app_db):
    path = backup.create_backup()
    assert path.is_absolute()
    assert path.is_file()
    assert path.parent == app_db.parent / "backups"

    manifest = _manifest_for(path)
    assert manifest["version"] == backup.MANIFEST_VERSION
    assert manifest["created_at"]
    assert manifest["engine"] == "sqlite"
    assert manifest["database_file"] == path.name
    assert manifest["sha256"] == backup.sha256_file(path)
    assert manifest["size_bytes"] == path.stat().st_size
    assert manifest["alembic_revision"] is None

    conn = sqlite3.connect(path)
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()}
        assert {"items", "flags"} <= tables
        assert conn.execute("SELECT name FROM items").fetchone()[0] == "prvi"
        assert conn.execute("SELECT value FROM flags WHERE key = 'ready'").fetchone()[0] == "1"
    finally:
        conn.close()


def test_backup_to_custom_dest_dir_is_absolute(app_db, tmp_path):
    custom = tmp_path / "custom"
    path = backup.create_backup(dest_dir=custom)
    assert path.is_absolute()
    assert path.parent == custom.resolve()
    assert _manifest_for(path)["id"] in path.name


def test_list_and_prune_keep_newest(app_db):
    paths = [backup.create_backup() for _ in range(3)]
    items = backup.list_backups()
    assert [item["path"] for item in items] == [str(p) for p in reversed(paths)]
    newest_id = paths[-1].stem.removeprefix("backup_")

    removed = backup.prune_backups(keep=1)
    assert len(removed) == 2
    assert newest_id not in removed

    remaining = backup.list_backups()
    assert len(remaining) == 1
    assert remaining[0]["id"] == newest_id
    assert Path(remaining[0]["path"]) == paths[-1]
    for old in paths[:2]:
        assert not old.exists()
        assert not old.with_name(f"{old.stem}.manifest.json").exists()


def test_prune_rejects_negative_keep(app_db):
    with pytest.raises(ValueError, match="non-negative"):
        backup.prune_backups(keep=-1)


def test_restore_replaces_db_and_keeps_data(app_db):
    path = backup.create_backup()
    manifest = _manifest_for(path)

    conn = sqlite3.connect(app_db)
    try:
        conn.execute("DELETE FROM items")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    finally:
        conn.close()

    result = restore.restore_from(path, confirm_token=manifest["id"])
    assert result == app_db.resolve()

    conn = sqlite3.connect(app_db)
    try:
        assert conn.execute("SELECT name FROM items").fetchone()[0] == "prvi"
        assert conn.execute("SELECT value FROM flags WHERE key = 'ready'").fetchone()[0] == "1"
    finally:
        conn.close()

    # No staging files left behind.
    assert not list(app_db.parent.glob(".restore-*"))


def test_restore_requires_matching_confirm_token(app_db):
    path = backup.create_backup()
    manifest = _manifest_for(path)

    with pytest.raises(PermissionError, match="confirm_token"):
        restore.restore_from(path)
    with pytest.raises(PermissionError, match="confirm_token"):
        restore.restore_from(path, confirm_token="not-the-id")

    conn = sqlite3.connect(app_db)
    try:
        assert conn.execute("SELECT name FROM items").fetchone()[0] == "prvi"
    finally:
        conn.close()
    assert path.is_file()  # backup itself is untouched


def test_restore_rejects_path_traversal(app_db, tmp_path):
    path = backup.create_backup()
    manifest = _manifest_for(path)
    outside = tmp_path / "outside"
    outside.mkdir()
    evil_db = outside / "evil.db"
    evil_db.write_bytes(path.read_bytes())
    (outside / "evil.manifest.json").write_text(
        json.dumps({**manifest, "id": "evil-id", "database_file": "evil.db"}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="must be inside"):
        restore.restore_from(evil_db, confirm_token="evil-id")
    with pytest.raises(ValueError, match="must be inside"):
        restore.restore_from(outside / "evil.manifest.json", confirm_token="evil-id")
    with pytest.raises(ValueError, match="must be inside"):
        restore.restore_from(Path("..") / "outside" / "evil.db", confirm_token="evil-id")


def test_restore_detects_tampered_backup(app_db):
    path = backup.create_backup()
    manifest = _manifest_for(path)
    with open(path, "ab") as handle:
        handle.write(b"tampered")

    with pytest.raises(backup.BackupIntegrityError, match="checksum"):
        restore.restore_from(path, confirm_token=manifest["id"])


def test_restore_refuses_locked_database(app_db):
    path = backup.create_backup()
    manifest = _manifest_for(path)
    locker = sqlite3.connect(app_db, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(restore.RestoreInUseError, match="in use|locked"):
            restore.restore_from(path, confirm_token=manifest["id"])
    finally:
        locker.execute("ROLLBACK")
        locker.close()


def test_postgres_has_clear_not_implemented_error(app_db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/universal")
    with pytest.raises(NotImplementedError, match="pg_dump"):
        backup.create_backup()
    with pytest.raises(NotImplementedError, match="pg_dump"):
        backup.list_backups()
    with pytest.raises(NotImplementedError, match="pg_dump"):
        restore.restore_from("anything.db", confirm_token="x")
