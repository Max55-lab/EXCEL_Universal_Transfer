"""Versioned secret encryption helpers used by ``app.py``.

Envelope formats
----------------
``v2:<base64url>``
    Strong crypto. On Windows, DPAPI (``CryptProtectMemory``) is preferred;
    otherwise ``cryptography.fernet.Fernet`` is used. Decryption tries every
    available backend, so values written by either backend remain readable.
``v1:<base64url>``
    Demo-grade base64 of UTF-8. This is exactly the old ``app.py`` scheme
    with an explicit version prefix. It is obfuscation, **not** encryption:
    anybody with access to the database can read the secret.
``<base64url>`` (no prefix)
    Legacy value written by older ``app.py`` versions. Accepted on decrypt
    and on rotation so existing databases keep working without migration.

Security notes
--------------
* DPAPI here uses ``CRYPTPROTECTMEMORY_SAME_PROCESS``: the ciphertext is only
  decryptable inside the process that created it.  It is therefore used only
  when no persistent key source exists.  Set ``UI_SECRET_KEY`` (high entropy)
  or keep ``data/.secret_key`` to make Fernet the preferred backend so secrets
  survive restarts; ``UI_SECRET_BACKEND=dpapi|fernet`` overrides the choice.
* Fernet keys are derived from ``UI_SECRET_KEY`` (SHA-256) or stored in
  ``data/.secret_key`` with 0600 permissions where the OS supports it.
  Protect that file/env var: losing it makes ``v2`` values unrecoverable.
* If no strong backend is available, encryption silently falls back to
  ``v1`` (demo grade only). Never use ``v1`` for real credentials in
  production; use a managed secret store / vault instead.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import os
import sys
import threading
from pathlib import Path
from typing import Protocol

try:  # cryptography is optional: v1 fallback works without it.
    from cryptography.fernet import Fernet as _Fernet
except ImportError:  # pragma: no cover - depends on the environment
    _Fernet = None  # type: ignore[assignment]

V1_PREFIX = "v1:"
V2_PREFIX = "v2:"

_ROOT = Path(__file__).resolve().parent.parent
_KEY_FILE = _ROOT / "data" / ".secret_key"
_KEY_LOCK = threading.Lock()

_CRYPTPROTECTMEMORY_SAME_PROCESS = 0x00000001
_CRYPTPROTECTMEMORY_BLOCK_SIZE = 16


class _Backend(Protocol):
    name: str

    def encrypt(self, plaintext: str) -> str:
        """Return the base64-encoded ciphertext (without the ``v2:`` prefix)."""

    def decrypt(self, payload: str) -> str:
        """Return plaintext; raise on invalid/authenticated-failed payloads."""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _b64d(text: str, *, strict: bool = False) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    if strict:
        return base64.b64decode(padded, altchars=b"-_", validate=True)
    return base64.urlsafe_b64decode(padded)


class _DpapiBackend:
    """Windows DPAPI memory protection, implemented with plain ctypes."""

    name = "dpapi"

    def __init__(self) -> None:
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:  # pragma: no cover - non-Windows
            raise OSError("DPAPI is only available on Windows")
        api = win_dll("advapi32", use_last_error=True)
        self._protect = api.CryptProtectMemory
        self._unprotect = api.CryptUnprotectMemory
        for func in (self._protect, self._unprotect):
            func.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
            func.restype = ctypes.c_int

    def encrypt(self, plaintext: str) -> str:
        raw = plaintext.encode("utf-8")
        # CryptProtectMemory requires a multiple of BLOCK_SIZE bytes. Keep the
        # original length in the blob so random padding can be removed later.
        blob = len(raw).to_bytes(4, "big") + raw
        blob += os.urandom((-len(blob)) % _CRYPTPROTECTMEMORY_BLOCK_SIZE)
        buffer = ctypes.create_string_buffer(blob, len(blob))
        ok = self._protect(buffer, len(blob), _CRYPTPROTECTMEMORY_SAME_PROCESS)
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return _b64e(ctypes.string_at(buffer, len(blob)))

    def decrypt(self, payload: str) -> str:
        blob = _b64d(payload, strict=True)
        if not blob or len(blob) % _CRYPTPROTECTMEMORY_BLOCK_SIZE:
            raise ValueError("invalid DPAPI payload length")
        buffer = ctypes.create_string_buffer(blob, len(blob))
        ok = self._unprotect(buffer, len(blob), _CRYPTPROTECTMEMORY_SAME_PROCESS)
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        raw = ctypes.string_at(buffer, len(blob))
        size = int.from_bytes(raw[:4], "big")
        if size > len(raw) - 4:
            raise ValueError("corrupt DPAPI payload")
        return raw[4 : 4 + size].decode("utf-8")


def _load_or_create_fernet_key() -> bytes:
    """Get a Fernet key from the environment or a local 0600 key file."""
    env_key = os.environ.get("UI_SECRET_KEY", "").strip()
    if env_key:
        return base64.urlsafe_b64encode(hashlib.sha256(env_key.encode("utf-8")).digest())

    with _KEY_LOCK:
        if _KEY_FILE.exists():
            existing = _KEY_FILE.read_bytes().strip()
            if existing:
                return existing
        key = (_Fernet.generate_key() if _Fernet is not None else os.urandom(32))
        _KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, key)
        finally:
            os.close(fd)
        try:  # best effort; Windows chmod only toggles the read-only bit
            os.chmod(_KEY_FILE, 0o600)
        except OSError:
            pass
        return key


class _FernetBackend:
    """Authenticated encryption with a local or environment-provided key."""

    name = "fernet"

    def __init__(self) -> None:
        if _Fernet is None:  # pragma: no cover - depends on the environment
            raise RuntimeError("cryptography is not installed")
        self._fernet = _Fernet(_load_or_create_fernet_key())

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, payload: str) -> str:
        return self._fernet.decrypt(payload.encode("ascii")).decode("utf-8")


_BACKENDS: tuple[_Backend, ...] | None = None


def _persistent_key_available() -> bool:
    """True when UI_SECRET_KEY or an existing key file can decrypt after restart."""
    if os.environ.get("UI_SECRET_KEY", "").strip():
        return True
    try:
        return bool(_KEY_FILE.exists() and _KEY_FILE.read_bytes().strip())
    except OSError:
        return False


def _backends() -> tuple[_Backend, ...]:
    """Available strong backends, in encryption preference order (cached).

    A persistent Fernet key wins over process-bound DPAPI so stored credentials
    stay readable after a restart.  DPAPI remains the fallback for ephemeral
    local demos with no key file/env var.
    """
    global _BACKENDS
    if _BACKENDS is None:
        # Provjeriti prije konstrukcije Fernet backenda: njegov konstruktor
        # stvara key datoteku, što bi kasnije lažno izgledalo kao trajni ključ.
        persistent = _persistent_key_available()
        dpapi: _Backend | None = None
        fernet: _Backend | None = None
        if sys.platform == "win32":
            try:
                dpapi = _DpapiBackend()
            except Exception:  # pragma: no cover - depends on the OS
                pass
        try:
            fernet = _FernetBackend()
        except Exception:  # pragma: no cover - depends on the environment
            pass

        preference = os.environ.get("UI_SECRET_BACKEND", "").strip().lower()
        if preference not in ("dpapi", "fernet"):
            preference = "fernet" if persistent else "dpapi"

        found: list[_Backend] = []
        first, second = (fernet, dpapi) if preference == "fernet" else (dpapi, fernet)
        for backend in (first, second):
            if backend is not None:
                found.append(backend)
        _BACKENDS = tuple(found)
    return _BACKENDS


def current_scheme() -> str:
    """Return ``"v2"`` when strong crypto is available, otherwise ``"v1"``."""
    return "v2" if _backends() else "v1"


# A one-byte tag inside the base64 blob keeps ``v2:<base64>`` while making
# decryption deterministic even when both DPAPI and Fernet are available.
_BACKEND_TAGS = {"dpapi": b"D", "fernet": b"F"}
_TAG_NAMES = {b"D": "dpapi", b"F": "fernet"}


def _encode_v2(backend: _Backend, plaintext: str) -> str:
    tag = _BACKEND_TAGS.get(backend.name, b"?")
    payload = _b64d(backend.encrypt(plaintext), strict=True)
    return V2_PREFIX + _b64e(tag + payload)


def _decode_v2(payload: str) -> str:
    blob = _b64d(payload, strict=True)
    ordered = _backends()
    preferred = _TAG_NAMES.get(blob[:1])
    if preferred:
        ordered = tuple(b for b in ordered if b.name == preferred) + tuple(
            b for b in ordered if b.name != preferred
        )
    encoded = _b64e(blob[1:])
    for backend in ordered:
        try:
            return backend.decrypt(encoded)
        except Exception:
            continue
    return ""


def _v1_decode(payload: str) -> str:
    """Decode the original app.py scheme (URL-safe base64 of UTF-8)."""
    return _b64d(payload, strict=True).decode("utf-8")


def _unwrap_for_rotation(value: str) -> str | None:
    """Return the plaintext of a stored value, or None when it cannot be read."""
    text = value.strip()
    if not text:
        return ""
    if text.startswith(V1_PREFIX) or text.startswith(V2_PREFIX):
        return decrypt_secret(text) or None
    # Bare base64: legacy app.py value. Anything else is already plaintext.
    try:
        return _v1_decode(text)
    except Exception:
        return None


def encrypt_secret(value: str, *, rotate: bool = False) -> str:
    """Encrypt a secret using the current scheme.

    Args:
        value: Plaintext secret. When ``rotate`` is True, ``value`` is instead
            treated as an already-stored secret (any version) and is unwrapped
            before being re-encrypted.
        rotate: Re-wrap an existing stored value under the current scheme.
    """
    if not value:
        return ""
    plaintext = value
    if rotate:
        plaintext = _unwrap_for_rotation(value) or value

    backends = _backends()
    if backends:
        for backend in backends:
            try:
                return _encode_v2(backend, plaintext)
            except Exception:
                continue  # try the next backend, then fall back to v1
    return V1_PREFIX + _b64e(plaintext.encode("utf-8"))


def decrypt_secret(value: str) -> str:
    """Decrypt v2, v1 or legacy bare-base64 values; return "" on failure."""
    if not value:
        return ""
    text = value.strip()
    try:
        if text.startswith(V2_PREFIX):
            return _decode_v2(text[len(V2_PREFIX) :])
        if text.startswith(V1_PREFIX):
            return _v1_decode(text[len(V1_PREFIX) :])
        return _v1_decode(text)  # legacy app.py value, no prefix
    except Exception:
        return ""


def rotate_secrets(old_values: list[str]) -> list[str]:
    """Re-encrypt a list of stored secrets under the current scheme."""
    return [encrypt_secret(item, rotate=True) if item else "" for item in old_values]


def mask_secret(value: str) -> str:
    """Mask a stored secret for display: empty -> "", else "****" + last 4."""
    if not value:
        return ""
    plaintext = decrypt_secret(value) or value
    return "****" + plaintext[-4:]
