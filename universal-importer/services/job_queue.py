"""Mali, persistentni red poslova bez vanjskog brokera.

Radnici su daemon threadovi koji iz SQLite tablice `job_queue` uzimaju
poslove i pozivaju registrirane handlere. Redis/Celery nisu potrebni za
lokalnu instalaciju; red je namjerno jednostavan, ali preživljava restart
procesa jer je stanje u bazi.

Preneseno iz EXCEL Universal Transfer v4.1/v4.3:
- atomičko preuzimanje posla (uvjetni UPDATE ... RETURNING),
- najam posla (lease) s heartbeatom i oporavkom isteklih najmova,
- tajne (tokeni, lozinke, headers) ne spremaju se u bazu, nego samo u memoriju
  procesa koji je posao dodao.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger(__name__)

Handler = Callable[[dict[str, Any]], Any]

SENSITIVE_KEYS = frozenset({
    "password", "secret", "secret_key", "access_key", "api_key", "token",
    "access_token", "refresh_token", "authorization", "credential",
    "credentials", "headers", "client_secret", "private_key", "smtp_password",
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _split_secrets(value: Any, path: tuple[Any, ...] = ()) -> tuple[Any, dict[tuple[Any, ...], Any]]:
    """Vrati sigurnu kopiju payloada i izdvojene tajne po putanji."""
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        secrets: dict[tuple[Any, ...], Any] = {}
        for key, item in value.items():
            item_path = path + (key,)
            if isinstance(item, (dict, list)):
                sub_safe, sub_secrets = _split_secrets(item, item_path)
                safe[key] = sub_safe
                secrets.update(sub_secrets)
            elif str(key).lower() in SENSITIVE_KEYS and item not in (None, ""):
                safe[key] = None
                secrets[item_path] = item
            else:
                safe[key] = item
        return safe, secrets
    if isinstance(value, list):
        safe_list: list[Any] = []
        secrets: dict[tuple[Any, ...], Any] = {}
        for index, item in enumerate(value):
            item_path = path + (str(index),)
            if isinstance(item, (dict, list)):
                sub_safe, sub_secrets = _split_secrets(item, item_path)
                safe_list.append(sub_safe)
                secrets.update(sub_secrets)
            else:
                safe_list.append(item)
        return safe_list, secrets
    return value, {}


def _restore_secrets(payload: Any, secrets: dict[tuple[Any, ...], Any]) -> None:
    """Vrati tajne u payload neposredno prije izvršavanja handlera."""
    for path, value in secrets.items():
        node = payload
        for key in path[:-1]:
            if isinstance(node, list):
                node = node[int(key)]
            else:
                node = node.setdefault(key, {})
        last = path[-1]
        if isinstance(node, list):
            node[int(last)] = value
        elif isinstance(node, dict):
            node[last] = value


class JobQueue:
    def __init__(
        self,
        db_factory: Callable[[], Any],
        handlers: dict[str, Handler] | None = None,
        workers: int = 1,
        poll_seconds: float = 0.5,
        max_attempts: int = 3,
    ) -> None:
        self._db = db_factory
        self._handlers: dict[str, Handler] = dict(handlers or {})
        self._workers = max(1, int(workers))
        self._poll = max(0.05, float(poll_seconds))
        self._max_attempts = max(1, int(max_attempts))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            self._lease_seconds = max(30, int(os.environ.get("UI_JOB_LEASE_SECONDS", "900")))
        except ValueError:
            self._lease_seconds = 900
        # Tajne žive samo u ovom procesu; nakon restarta posao ih nema.
        self._secrets: dict[int, dict[tuple[Any, ...], Any]] = {}

    def register(self, kind: str, handler: Handler) -> None:
        self._handlers[kind] = handler

    def enqueue(self, kind: str, payload: dict[str, Any] | None = None,
                job_id: int | None = None, timeout_seconds: int | None = None) -> int:
        if kind not in self._handlers:
            raise ValueError(f"Nepoznat tip posla: {kind}")
        safe_payload, secrets = _split_secrets(dict(payload or {}))
        if timeout_seconds is not None:
            safe_payload["timeout_seconds"] = timeout_seconds
        with self._db() as conn:
            cur = conn.execute(
                """INSERT INTO job_queue (kind, payload_json, job_id, status, attempts,
                                          timeout_seconds, created_at, updated_at)
                   VALUES (?, ?, ?, 'queued', 0, ?, ?, ?)""",
                (kind, json.dumps(safe_payload, ensure_ascii=False, default=str), job_id,
                 max(0, int(timeout_seconds or 0)), _now(), _now()),
            )
            item_id = int(cur.lastrowid)
        if secrets:
            self._secrets[item_id] = secrets
        return item_id

    @staticmethod
    def _as_dict(row: Any) -> dict[str, Any]:
        if row is None:
            return {}
        if hasattr(row, "keys"):
            data = {k: row[k] for k in row.keys()}
        else:
            data = dict(row)
        for key in ("payload", "result"):
            raw = data.get(f"{key}_json") or "{}"
            try:
                data[key] = json.loads(raw)
            except (ValueError, TypeError):
                data[key] = {}
        return data

    def get(self, item_id: int) -> dict[str, Any] | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM job_queue WHERE id = ?", (item_id,)).fetchone()
        return self._as_dict(row) or None

    def list(self, limit: int = 50, status: str | None = None,
             job_id: int | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM job_queue WHERE 1=1"
        args: list[Any] = []
        if status:
            query += " AND status = ?"
            args.append(status)
        if job_id:
            query += " AND job_id = ?"
            args.append(job_id)
        query += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._db() as conn:
            rows = conn.execute(query, args).fetchall()
        return [self._as_dict(r) for r in rows]

    def cancel(self, item_id: int) -> bool:
        """Označi posao za prekid.

        Posao koji se već izvršava ne prekida se nasilno (threadovi nisu
        ubijivi), nego dobiva ``cancel_requested = 1``; ``run_once()`` po
        povratku handlera bilježi status ``cancelled``. Handler iz app.py
        istovremeno provjerava zastavicu i prekida rad na sljedećem retku.
        """
        with self._db() as conn:
            cur = conn.execute(
                "UPDATE job_queue SET cancel_requested = 1, updated_at = ? "
                "WHERE id = ? AND status IN ('queued','running','failed')",
                (_now(), item_id),
            )
            if not cur.rowcount:
                return False
            conn.execute(
                """UPDATE job_queue SET status = 'cancelled', finished_at = ?, updated_at = ?,
                                        worker_id = NULL, lease_until = NULL
                   WHERE id = ? AND status IN ('queued','failed')""",
                (_now(), _now(), item_id),
            )
        if (self.get(item_id) or {}).get("status") == "cancelled":
            self._secrets.pop(item_id, None)
        return True

    def cancel_by_job(self, job_id: int) -> int:
        """Prekini sve redne poslove vezane uz import job ``job_id``."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id FROM job_queue WHERE job_id = ? AND status IN ('queued','running','failed')",
                (job_id,),
            ).fetchall()
        return sum(1 for row in rows if self.cancel(int(row["id"])))

    def retry(self, item_id: int) -> bool:
        with self._db() as conn:
            cur = conn.execute(
                """UPDATE job_queue SET status = 'queued', attempts = 0, error = NULL,
                                        cancel_requested = 0, worker_id = NULL, lease_until = NULL,
                                        updated_at = ?
                   WHERE id = ? AND status IN ('failed','cancelled')""",
                (_now(), item_id),
            )
            return cur.rowcount > 0

    def recover(self) -> int:
        """Vrati u red poslove kojima je istekao najam (npr. nakon restarta)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=self._lease_seconds)).isoformat(timespec="seconds")
        with self._db() as conn:
            cur = conn.execute(
                """UPDATE job_queue SET status = 'queued', worker_id = NULL, lease_until = NULL,
                                        error = COALESCE(error, 'Najam je istekao; posao je vraćen u red.'),
                                        updated_at = ?
                   WHERE status = 'running' AND (lease_until IS NULL OR lease_until < ?)""",
                (_now(), cutoff),
            )
            return int(cur.rowcount or 0)

    def _claim(self) -> dict[str, Any] | None:
        # Uvjetni UPDATE s RETURNING je atomičan i na SQLiteu i na Postgresu:
        # dva procesa ne mogu preuzeti isti red posla.
        for _ in range(3):
            with self._db() as conn:
                row = conn.execute(
                    """UPDATE job_queue
                          SET status = 'running', attempts = attempts + 1,
                              worker_id = ?, lease_until = ?, updated_at = ?
                        WHERE status = 'queued'
                          AND id = (SELECT id FROM job_queue WHERE status = 'queued' ORDER BY id LIMIT 1)
                        RETURNING *""",
                    (self._worker_id,
                     (datetime.now(timezone.utc) + timedelta(seconds=self._lease_seconds)).isoformat(timespec="seconds"),
                     _now()),
                ).fetchone()
            if row is None:
                return None
            data = self._as_dict(row)
            if data:
                data["claimed_at"] = data.get("updated_at") or _now()
                _restore_secrets(data.get("payload") or {}, self._secrets.get(int(data["id"]), {}))
                return data
        return None

    def _heartbeat(self, item_id: int, stop: threading.Event) -> None:
        interval = max(5.0, self._lease_seconds / 6.0)
        while not stop.wait(interval):
            until = (datetime.now(timezone.utc) + timedelta(seconds=self._lease_seconds)).isoformat(timespec="seconds")
            try:
                with self._db() as conn:
                    conn.execute(
                        """UPDATE job_queue SET lease_until = ?, updated_at = ?
                           WHERE id = ? AND status = 'running' AND worker_id = ?""",
                        (until, _now(), item_id, self._worker_id),
                    )
            except Exception as exc:  # heartbeat ne sme srušiti izvršavanje
                log.warning("job_queue heartbeat za #%s nije uspio: %s", item_id, exc)

    def run_once(self) -> bool:
        """Obrađuje najviše jedan posao. Vraća True ako je nešto obrađeno."""
        item = self._claim()
        if not item:
            return False
        item_id = int(item["id"])
        handler = self._handlers.get(str(item.get("kind")))
        stop_heartbeat = threading.Event()
        hb = threading.Thread(target=self._heartbeat, args=(item_id, stop_heartbeat),
                              name=f"jobq-hb-{item_id}", daemon=True)
        hb.start()
        try:
            try:
                if not handler:
                    raise ValueError(f"Nema handlera za tip {item.get('kind')}")
                result = handler(item.get("payload") or {})
                with self._db() as conn:
                    current = conn.execute(
                        "SELECT cancel_requested FROM job_queue WHERE id = ?", (item_id,)
                    ).fetchone()
                    cancelled = bool(current and current["cancel_requested"])
                timeout = max(0, int(item.get("timeout_seconds") or 0))
                elapsed = 0.0
                if timeout:
                    try:
                        start = datetime.fromisoformat(str(item.get("claimed_at") or ""))
                        elapsed = max(0.0, (datetime.now(timezone.utc) - start).total_seconds())
                    except (ValueError, TypeError):
                        elapsed = 0.0
                body = json.dumps(result or {}, ensure_ascii=False, default=str)
                if cancelled:
                    log.info("job_queue posao #%s prekinut zahtjevom", item_id)
                    conn_state = "cancelled"
                    error = None
                    body = json.dumps({"cancelled": True, "result": result or {}},
                                      ensure_ascii=False, default=str)
                elif timeout and elapsed > timeout:
                    log.warning("job_queue posao #%s presudio timeout (%ss)", item_id, timeout)
                    conn_state = "failed"
                    error = f"Timeout nakon {timeout}s (stvarno {elapsed:.1f}s)."
                else:
                    conn_state = "done"
                    error = None
                with self._db() as conn:
                    conn.execute(
                        """UPDATE job_queue SET status = ?, result_json = ?, error = ?,
                                                finished_at = ?, updated_at = ?,
                                                worker_id = NULL, lease_until = NULL WHERE id = ?""",
                        (conn_state, body, error, _now(), _now(), item_id),
                    )
            except Exception as exc:  # svaki posao je izoliran
                error = f"{type(exc).__name__}: {exc}"
                log.warning("job_queue posao #%s nije uspio: %s", item_id, error)
                attempts = int(item.get("attempts") or 0) + 1
                status = "queued" if attempts < self._max_attempts else "failed"
                with self._db() as conn:
                    conn.execute(
                        """UPDATE job_queue SET status = ?, attempts = ?, error = ?,
                                                worker_id = NULL, lease_until = NULL,
                                                updated_at = ? WHERE id = ?""",
                        (status, attempts, error, _now(), item_id),
                    )
        finally:
            stop_heartbeat.set()
        if (self.get(item_id) or {}).get("status") in ("done", "cancelled"):
            self._secrets.pop(item_id, None)
        return True

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.run_once()
            except Exception as exc:
                log.exception("job_queue worker greška: %s", exc)
                worked = False
            if not worked:
                self._stop.wait(self._poll)

    def start(self) -> None:
        if self._threads:
            return
        self._stop.clear()
        recovered = self.recover()
        if recovered:
            log.info("job_queue: vraćeno %s poslova s isteklim najmom", recovered)
        for index in range(self._workers):
            thread = threading.Thread(target=self._worker, name=f"jobq-{index}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._threads.clear()
