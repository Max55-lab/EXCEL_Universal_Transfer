"""Consistent SQLite backups for Universal Importer.

SQLite is the supported backend.  The whole database (schema + data, including
``sqlite_sequence`` and ``alembic_version``) is copied with the online backup
API ``sqlite3.Connection.backup()``, so a backup taken while the app is running
is still a consistent snapshot.

Each backup is a pair of files in ``data/backups`` (or next to a redirected DB)::

    backup_<id>.db
    backup_<id>.manifest.json

The manifest carries the backup id, timestamp, format version, checksum and the
Alembic revision at the time of the backup.  Restore requires the manifest id
as an explicit confirmation token (see ``services.restore``).

Postgres is intentionally not implemented here: use ``pg_dump -Fc`` /
``pg_restore``.  Calling any function in this module with a Postgres
``DATABASE_URL`` raises ``NotImplementedError`` with that guidance.

Optional dependency note: this module uses only the standard library; Alembic
and SQLAlchemy are not needed for backup/restore.  To use the migration side,
install them with ``pip install alembic sqlalchemy``.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from services import db_backend

MANIFEST_VERSION = 1
_PG_HINT = (
    "Backup/restore is implemented for SQLite only. For Postgres use pg_dump "
    '(e.g. pg_dump -Fc -f backup.dump "$DATABASE_URL") and pg_restore.'
)


class BackupError(RuntimeError):
    """Base class for backup metadata/IO failures."""


class BackupNotFoundError(BackupError):
    """The requested backup file or manifest does not exist."""


class BackupIntegrityError(BackupError):
    """The backup file does not match its manifest checksum."""


def _pg_guard() -> None:
    if db_backend.is_postgres():
        raise NotImplementedError(_PG_HINT)


def db_path() -> Path:
    """Absolute path of the active SQLite database (env-var aware)."""
    _pg_guard()
    url = db_backend.database_url()
    target = db_backend._sqlite_target(url)
    if target == ":memory:":
        raise NotImplementedError(
            "Backup/restore does not support an in-memory SQLite database; "
            "set DATABASE_URL to a file-based sqlite:///... URL."
        )
    return Path(target).resolve()


def backups_dir(directory: str | os.PathLike[str] | None = None) -> Path:
    """Canonical backup directory.

    Defaults to ``<database directory>/backups`` (normally
    ``<project>/data/backups``).  ``UI_BACKUP_DIR`` can move it; the explicit
    ``directory`` argument is used by ``list_backups``/``prune_backups`` and by
    tests.  A user-supplied ``dest_dir`` in :func:`create_backup` may be
    anywhere, but :func:`services.restore.restore_from` only accepts files in
    this canonical directory.
    """
    _pg_guard()
    if directory is not None:
        return Path(directory).expanduser().resolve()
    override = os.environ.get("UI_BACKUP_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return db_path().parent / "backups"


def sha256_file(path: str | os.PathLike[str]) -> str:
    """Return the SHA-256 hex digest of ``path``."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _alembic_revision(conn: sqlite3.Connection) -> str | None:
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()}
    if "alembic_version" not in tables:
        return None
    row = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
    return str(row[0]) if row and row[0] is not None else None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def create_backup(dest_dir: str | os.PathLike[str] | None = None) -> Path:
    """Create a consistent backup and return the absolute path to the .db file.

    The manifest is written last, after the database copy and its checksum, so
    :func:`list_backups` never reports a half-written backup.
    """
    _pg_guard()
    source = db_path()
    if not source.is_file():
        raise FileNotFoundError(f"Database file does not exist: {source}")
    directory = backups_dir(dest_dir) if dest_dir is not None else backups_dir()
    directory.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_id = f"{stamp}-{secrets.token_hex(4)}"
    db_file = directory / f"backup_{backup_id}.db"
    manifest_file = directory / f"backup_{backup_id}.manifest.json"

    fd, temp_name = tempfile.mkstemp(prefix=f".backup_{backup_id}-", suffix=".db", dir=directory)
    os.close(fd)
    try:
        # mode=ro guarantees we never create a stray DB if the path is wrong.
        src_uri = source.as_uri() + "?mode=ro"
        src = sqlite3.connect(src_uri, uri=True)
        dst = sqlite3.connect(temp_name)
        try:
            src.backup(dst)  # consistent snapshot, safe while the app is running
        finally:
            dst.close()
            src.close()

        checksum = sha256_file(temp_name)
        probe = sqlite3.connect(Path(temp_name).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            revision = _alembic_revision(probe)
        finally:
            probe.close()

        manifest = {
            "id": backup_id,
            "version": MANIFEST_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            "engine": "sqlite",
            "database_file": db_file.name,
            "source_database": source.name,
            "size_bytes": Path(temp_name).stat().st_size,
            "sha256": checksum,
            "alembic_revision": revision,
        }
        os.replace(temp_name, db_file)
        _write_json_atomic(manifest_file, manifest)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        db_file.unlink(missing_ok=True)
        manifest_file.unlink(missing_ok=True)
        raise
    return db_file.resolve()


def read_manifest(manifest_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Load and minimally validate a backup manifest."""
    path = Path(manifest_path).resolve()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise BackupNotFoundError(f"Manifest not found: {path}") from exc
    except (ValueError, OSError) as exc:
        raise BackupError(f"Invalid backup manifest {path}: {exc}") from exc
    if not isinstance(data, dict) or not data.get("id") or not data.get("database_file"):
        raise BackupError(f"Invalid backup manifest {path}: missing id/database_file")
    return data


def resolve_backup(
    path: str | os.PathLike[str],
) -> tuple[dict[str, Any], Path, Path]:
    """Resolve ``path`` to ``(manifest, database_file, manifest_file)``.

    Accepts either the ``.db`` file or its ``.manifest.json``.  Both the given
    path and the database file named in the manifest must stay inside the
    canonical backups directory; relative paths are resolved against that
    directory rather than the process CWD.  Raises ``ValueError`` on traversal
    attempts and ``BackupNotFoundError`` for missing files.
    """
    _pg_guard()
    directory = backups_dir()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = directory / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(directory)
    except ValueError as exc:
        raise ValueError(
            f"Backup path must be inside {directory}; refusing: {resolved}"
        ) from exc

    if resolved.suffix.lower() == ".json":
        manifest_file = resolved
    elif resolved.suffix.lower() == ".db":
        manifest_file = resolved.with_name(f"{resolved.stem}.manifest.json")
    else:
        raise ValueError("Backup path must be a .db file or its .manifest.json")

    manifest = read_manifest(manifest_file)
    db_file = (manifest_file.parent / str(manifest["database_file"])).resolve()
    try:
        db_file.relative_to(directory)
    except ValueError as exc:
        raise ValueError(
            f"Manifest points outside {directory}: {manifest['database_file']}"
        ) from exc
    if db_file.name != str(manifest["database_file"]):
        raise ValueError("Manifest database_file must be a plain file name")
    if not db_file.is_file():
        raise BackupNotFoundError(f"Backup database file not found: {db_file}")
    return manifest, db_file, manifest_file


def list_backups(directory: str | os.PathLike[str] | None = None) -> list[dict[str, Any]]:
    """Return manifest dicts (plus ``path``/``manifest_path``), newest first.

    Malformed or incomplete manifests are skipped, so an interrupted backup
    never shows up as restorable.
    """
    root = backups_dir(directory)
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for manifest_file in sorted(root.glob("backup_*.manifest.json")):
        try:
            manifest = read_manifest(manifest_file)
            if manifest.get("version") != MANIFEST_VERSION:
                continue
            db_file = (manifest_file.parent / str(manifest["database_file"])).resolve()
            if not db_file.is_file():
                continue
        except (BackupError, OSError, ValueError):
            continue
        item = dict(manifest)
        item["path"] = str(db_file)
        item["manifest_path"] = str(manifest_file.resolve())
        items.append(item)
    items.sort(key=lambda entry: (entry.get("created_at") or "", entry.get("id") or ""), reverse=True)
    return items


def prune_backups(
    keep: int = 10,
    directory: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Delete all but the ``keep`` newest backups; return removed backup ids."""
    if not isinstance(keep, int) or isinstance(keep, bool) or keep < 0:
        raise ValueError("keep must be a non-negative integer")
    removed: list[str] = []
    for item in list_backups(directory)[keep:]:
        Path(item["manifest_path"]).unlink(missing_ok=True)
        Path(item["path"]).unlink(missing_ok=True)
        removed.append(str(item["id"]))
    return removed


def verify_backup(manifest: dict[str, Any], db_file: str | os.PathLike[str]) -> None:
    """Check the manifest checksum; raise ``BackupIntegrityError`` on mismatch."""
    expected = manifest.get("sha256")
    if expected and not secrets.compare_digest(str(expected), sha256_file(db_file)):
        raise BackupIntegrityError("Backup checksum does not match its manifest")
