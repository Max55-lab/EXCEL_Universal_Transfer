"""HMAC authentication for inbound webhooks (``/api/incoming``).

A shared secret prevents anonymous job creation. The signature covers both the
timestamp and the exact raw request body, and a bounded replay cache rejects a
re-sent request even when the timestamp is still inside the tolerance window.

Wire format::

    X-UI-Timestamp: <unix seconds>
    X-UI-Signature: sha256=<hex digest>

The signed payload is ``str(timestamp).encode() + b"." + body``. Use
:func:`sign_body` on the producer side and :func:`verify_body` on the server.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import deque
from typing import Any, Mapping

DEFAULT_TOLERANCE = 300
_MAX_REPLAY_ENTRIES = 4096


class InboundAuthError(Exception):
    """Raised when a signed request is missing, stale or replayed."""


class ReplayCache:
    """Small thread-safe set of recently accepted signatures."""

    def __init__(self, max_entries: int = _MAX_REPLAY_ENTRIES) -> None:
        self._max = max(16, int(max_entries))
        self._seen: set[str] = set()
        self._order: deque[str] = deque()
        self._lock = threading.Lock()

    def check_and_add(self, digest: str) -> None:
        with self._lock:
            if digest in self._seen:
                raise InboundAuthError("Zahtjev je već primljen (ponovljeni potpis).")
            self._seen.add(digest)
            self._order.append(digest)
            while len(self._order) > self._max:
                self._seen.discard(self._order.popleft())


def sign_body(secret: str, body: bytes, timestamp: int | None = None) -> dict[str, str]:
    """Return the two headers needed to sign ``body`` with ``secret``."""
    if not isinstance(secret, str) or not secret:
        raise ValueError("Inbound secret must be a non-empty string")
    ts = int(time.time()) if timestamp is None else int(timestamp)
    digest = _digest(secret, ts, body or b"")
    return {"X-UI-Timestamp": str(ts), "X-UI-Signature": f"sha256={digest}"}


def _digest(secret: str, timestamp: int, body: bytes) -> str:
    payload = str(timestamp).encode("ascii") + b"." + (body or b"")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_body(
    secret: str,
    body: bytes,
    headers: Mapping[str, Any],
    *,
    now: float | None = None,
    tolerance: int = DEFAULT_TOLERANCE,
    replay_cache: ReplayCache | None = None,
) -> None:
    """Validate signature/timestamp; raise :class:`InboundAuthError` on failure."""
    if not isinstance(secret, str) or not secret:
        raise InboundAuthError("Inbound tajna nije konfigurirana.")
    raw_ts = str(headers.get("X-UI-Timestamp", "") or "").strip()
    raw_sig = str(headers.get("X-UI-Signature", "") or "").strip()
    if not raw_ts or not raw_sig:
        raise InboundAuthError("Nedostaju X-UI-Timestamp i X-UI-Signature zaglavlja.")
    try:
        ts = int(raw_ts)
    except ValueError as exc:
        raise InboundAuthError("Neispravan X-UI-Timestamp.") from exc
    if len(raw_ts) > 16 or ts < 0:
        raise InboundAuthError("Neispravan X-UI-Timestamp.")
    current = int(time.time()) if now is None else int(now)
    if abs(current - ts) > max(1, int(tolerance)):
        raise InboundAuthError("Zahtjev je istekao (preduga vremenska razlika).")
    if not raw_sig.startswith("sha256="):
        raise InboundAuthError("Neispravan format potpisa (očekuje se sha256=...).")
    expected = _digest(secret, ts, body or b"")
    if not hmac.compare_digest(raw_sig[7:].strip().lower(), expected):
        raise InboundAuthError("Neispravan HMAC potpis.")
    if replay_cache is not None:
        replay_cache.check_and_add(raw_sig.lower())
