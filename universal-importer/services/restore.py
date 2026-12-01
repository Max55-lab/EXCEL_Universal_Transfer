"""Safe restore of a SQLite backup created by :mod:`services.backup`.

Restoring replaces the live database file, so **stop the Flask server (and any
worker/scheduler that uses the DB) first**.  An exclusive-lock probe plus a
WAL/SHM/journal-sidecar check refuse an obvious in-use database, but an open
connection that is not holding a transaction cannot be detected reliably.

The confirmation token must equal the ``id`` in the backup's manifest.  The
backup path is restricted to the canonical backups directory; ``..`` and
absolute paths outside it are rejected.  The copy is staged in a temporary
file next to the DB and moved into place with ``os.replace`` (atomic on the
same filesystem).
"""
from __future__ import annotations

import os
import secrets
import shutil
import sqlite3
import tempfile
from pathlib import Path

from services import backup


class RestoreInUseError(RuntimeError):
    """The target database appears to be open by another process."""


def _assert_idle(target: Path) -> None:
    """Best-effort guard against overwriting a database with live connections."""
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(target) + suffix)
        if sidecar.exists():
            raise RestoreInUseError(
                f"Database sidecar {sidecar.name} exists; stop the server before restore."
            )
    if not target.exists():
        return
    try:
        probe = sqlite3.connect(target, timeout=0.3, isolation_level=None)
        try:
            probe.execute("PRAGMA busy_timeout = 300")
            probe.execute("BEGIN EXCLUSIVE")
            probe.execute("ROLLBACK")
        finally:
            probe.close()
    except sqlite3.Error as exc:
        raise RestoreInUseError(
            "Database is locked or in use; stop the Flask server (including "
            "scheduler/workers) before restoring."
        ) from exc


def restore_from(path: str | os.PathLike[str], confirm_token: str | None = None) -> Path:
    """Restore ``path`` into the active DB and return the absolute DB path.

    ``path`` may be the backup ``.db`` file or its ``.manifest.json``.  Raises:

    * ``ValueError`` for a path outside the backups directory or a bad suffix;
    * ``PermissionError`` when ``confirm_token`` is missing/incorrect;
    * ``BackupIntegrityError`` if the checksum does not match the manifest;
    * ``RestoreInUseError`` if the DB appears open;
    * ``NotImplementedError`` for a Postgres ``DATABASE_URL``.
    """
    manifest, backup_file, _manifest_file = backup.resolve_backup(path)
    expected = str(manifest.get("id") or "")
    if not confirm_token or not isinstance(confirm_token, str) or not secrets.compare_digest(
        confirm_token, expected
    ):
        raise PermissionError(
            "Restore requires confirm_token equal to the backup manifest id."
        )

    backup.verify_backup(manifest, backup_file)
    target = backup.db_path()
    _assert_idle(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, temp_name = tempfile.mkstemp(
        prefix=f".restore-{target.stem}-", suffix=".db", dir=target.parent
    )
    os.close(fd)
    try:
        shutil.copyfile(backup_file, temp_name)
        # Verify the staged copy too, so a partial copy is never installed.
        backup.verify_backup(manifest, temp_name)
        os.replace(temp_name, target)
    finally:
        Path(temp_name).unlink(missing_ok=True)
    return target.resolve()
