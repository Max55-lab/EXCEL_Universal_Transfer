"""Single-leader election across multiple WSGI workers.

Each worker owns a row in ``process_leaders`` (created with
``CREATE TABLE IF NOT EXISTS`` in the app database). A lease is acquired with
one atomic ``UPDATE ... WHERE expires_at <= now OR owner = me``; the row is
inserted only when it does not exist yet. Because the update and insert run in
a single transaction, exactly one process can hold a non-expired lease.

SQLite and Postgres are both supported through ``services.db_backend.connect()``.
Postgres serializes concurrent updates on the row; SQLite serializes writers
via its database lock (30s timeout in ``db_backend.connect()``).

Typical use in an WSGI worker::

    from services.leader import Leader

    leader = Leader()
    if leader.try_acquire("scheduler", ttl_seconds=60):
        threading.Thread(target=scheduler_worker, daemon=True).start()
"""
from __future__ import annotations

import logging
import os
import socket
import sqlite3
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from services import db_backend

log = logging.getLogger(__name__)

try:  # Postgres driver is optional; psycopg ships the same exception type.
    from psycopg import errors as _psycopg_errors
    _INTEGRITY_ERRORS: tuple[type[BaseException], ...] = (
        sqlite3.IntegrityError, _psycopg_errors.IntegrityError,
    )
except ImportError:  # pragma: no cover - depends on optional driver
    _INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

DEFAULT_TTL = 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS process_leaders (
    name TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    expires_at TEXT NOT NULL
)
"""


def _utc_now() -> datetime:
    """Current UTC time; monkeypatched in tests for deterministic expiry."""
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    """Timestamp format shared by every lease (lexicographically comparable)."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _owner_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"


class Leader:
    """A lease holder identified by process id plus a random suffix."""

    def __init__(self, connect_fn: Callable[[], Any] | None = None) -> None:
        self._connect = connect_fn or db_backend.connect
        self._owner = _owner_id()
        self._leases: dict[str, int] = {}
        self._lock = threading.RLock()
        self._ensure_table()

    # -- internals ---------------------------------------------------------
    def _ensure_table(self, conn: Any | None = None) -> None:
        own = conn is None
        conn = conn or self._connect()
        try:
            conn.execute(_SCHEMA)
            if own:
                conn.commit()
        except Exception:
            if own:
                conn.rollback()
            raise
        finally:
            if own:
                conn.close()

    def _names(self, name: str | None) -> list[str]:
        with self._lock:
            return [name] if name else list(self._leases)

    # -- public API --------------------------------------------------------
    def try_acquire(self, name: str, ttl_seconds: int = DEFAULT_TTL) -> bool:
        """Take the lease for ``name`` if it is free, expired or already ours."""
        name = str(name)
        ttl = max(1, int(ttl_seconds))
        acquired = False
        conn = self._connect()
        try:
            self._ensure_table(conn)
            for _attempt in range(3):
                now = _utc_now()
                expiry = _stamp(now + timedelta(seconds=ttl))
                cur = conn.execute(
                    """UPDATE process_leaders SET owner = ?, expires_at = ?
                       WHERE name = ? AND (expires_at <= ? OR owner = ?)""",
                    (self._owner, expiry, name, _stamp(now), self._owner),
                )
                if cur.rowcount:
                    acquired = True
                    break
                try:
                    conn.execute(
                        """INSERT INTO process_leaders (name, owner, expires_at)
                           VALUES (?, ?, ?)""",
                        (name, self._owner, expiry),
                    )
                    acquired = True
                    break
                except _INTEGRITY_ERRORS:
                    # Another worker inserted the row first. Postgres needs a
                    # rollback before the next statement in this transaction.
                    conn.rollback()
            if acquired:
                conn.commit()
                with self._lock:
                    self._leases[name] = ttl
            else:
                conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return acquired

    def renew(self, name: str | None = None) -> bool:
        """Extend leases we still own. False means leadership was lost."""
        names = self._names(name)
        if not names:
            return False
        now = _utc_now()
        now_s = _stamp(now)
        ok = True
        conn = self._connect()
        try:
            for item in names:
                ttl = self._leases.get(item, DEFAULT_TTL)
                cur = conn.execute(
                    """UPDATE process_leaders SET expires_at = ?
                       WHERE name = ? AND owner = ? AND expires_at > ?""",
                    (_stamp(now + timedelta(seconds=ttl)), item, self._owner, now_s),
                )
                if cur.rowcount:
                    continue
                ok = False
                with self._lock:
                    self._leases.pop(item, None)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return ok

    def release(self, name: str | None = None) -> bool:
        """Give up a lease so another worker can take over immediately."""
        names = self._names(name)
        if not names:
            return False
        released = False
        conn = self._connect()
        try:
            for item in names:
                cur = conn.execute(
                    "DELETE FROM process_leaders WHERE name = ? AND owner = ?",
                    (item, self._owner),
                )
                released = bool(cur.rowcount) or released
            conn.commit()
            with self._lock:
                if name:
                    self._leases.pop(name, None)
                else:
                    self._leases.clear()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return released

    def is_leader(self, name: str) -> bool:
        """True only while this instance owns a non-expired lease."""
        conn = self._connect()
        try:
            self._ensure_table(conn)
            row = conn.execute(
                "SELECT owner, expires_at FROM process_leaders WHERE name = ?", (str(name),)
            ).fetchone()
        finally:
            conn.close()
        return bool(
            row
            and str(row["owner"]) == self._owner
            and str(row["expires_at"]) > _stamp(_utc_now())
        )


def leader_loop(
    name: str,
    callback: Callable[[], Any],
    interval: float,
    *,
    leader: Leader | None = None,
    ttl_seconds: int = DEFAULT_TTL,
    stop: Any | None = None,
) -> None:
    """Run ``callback`` only while holding the lease for ``name``.

    ``interval`` is the pause between callback invocations (seconds). A
    heartbeat thread keeps renewing the lease even when ``callback`` blocks
    for longer than the TTL — e.g. when wrapping the app's infinite
    ``_scheduler_loop()``. Pass a ``threading.Event`` as ``stop`` to exit
    cleanly. The lease is released when the loop ends.
    """
    leader = leader or Leader()
    stop = stop or threading.Event()
    interval = max(0.0, float(interval))

    # Wait for the lease instead of exiting: if the current leader dies, one
    # of the waiting workers takes over on its next poll.
    while not stop.is_set():
        if leader.is_leader(name) or leader.try_acquire(name, ttl_seconds):
            break
        stop.wait(min(max(interval, 0.5), 5.0))
    else:
        return

    heartbeat_stop = threading.Event()

    def _heartbeat() -> None:
        while not heartbeat_stop.wait(max(0.5, ttl_seconds / 3.0)):
            if not leader.renew(name):
                log.warning("leader '%s' izgubio je lease tijekom rada", name)
                break

    heartbeat = threading.Thread(target=_heartbeat, name=f"leader-hb-{name}", daemon=True)
    heartbeat.start()
    try:
        while not stop.is_set():
            if not leader.is_leader(name) and not leader.try_acquire(name, ttl_seconds):
                break
            try:
                callback()
            except Exception:
                log.exception("leader '%s' callback greška", name)
            if stop.is_set() or not leader.is_leader(name):
                break
            stop.wait(interval)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=1.0)
        leader.release(name)
