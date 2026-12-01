"""RFC 6238 TOTP and SHA-256 backup codes for optional second-factor login.

Defaults follow the common authenticator-app profile: HMAC-SHA1, 30-second
time step, six digits and a +/- one step acceptance window. No state is kept
here; the caller persists the secret and the *hashes* of backup codes, never
the plaintext codes. Helpers that return a matched step/index let the caller
reject replays within the same time step.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from urllib.parse import quote, urlencode

PERIOD_SECONDS = 30
DIGITS = 6
WINDOW = 1
ALGORITHM = "SHA1"
SECRET_BYTES = 20

_BASE32_RE = re.compile(r"^[A-Z2-7]+$")
_BACKUP_RE = re.compile(r"^[0-9A-F]{8}$")


def generate_secret(length: int = SECRET_BYTES) -> str:
    """Return a random base32 secret (no padding) suitable for authenticator apps."""
    if not isinstance(length, int) or isinstance(length, bool) or not (10 <= length <= 128):
        raise ValueError("TOTP secret length must be between 10 and 128 bytes")
    return base64.b32encode(secrets.token_bytes(length)).decode("ascii").rstrip("=")


def _secret_bytes(secret: str) -> bytes:
    if not isinstance(secret, str):
        raise ValueError("TOTP secret must be a string")
    compact = "".join(secret.split()).upper().rstrip("=")
    if not compact or _BASE32_RE.fullmatch(compact) is None:
        raise ValueError("TOTP secret must be base32 (A-Z, 2-7)")
    raw = base64.b32decode(compact + "=" * (-len(compact) % 8), casefold=False)
    if len(raw) < 10:
        raise ValueError("TOTP secret is too short")
    return raw


def _code_string(code: object, digits: int) -> str:
    if not isinstance(digits, int) or isinstance(digits, bool) or not (6 <= digits <= 10):
        raise ValueError("TOTP digits must be between 6 and 10")
    text = str(code or "").strip()
    if not text.isdigit() or len(text) != digits:
        raise ValueError(f"TOTP code must contain exactly {digits} digits")
    return text


def hotp(secret: str, counter: int, *, digits: int = DIGITS) -> int:
    """RFC 4226 HMAC-SHA1 one-time password for ``counter`` as an integer."""
    if not isinstance(counter, int) or isinstance(counter, bool) or counter < 0:
        raise ValueError("HOTP counter must be a non-negative integer")
    if not isinstance(digits, int) or isinstance(digits, bool) or not (6 <= digits <= 10):
        raise ValueError("TOTP digits must be between 6 and 10")
    digest = hmac.new(_secret_bytes(secret), counter.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return value % (10**digits)


def totp_at(secret: str, timestamp: float, *, period: int = PERIOD_SECONDS, digits: int = DIGITS) -> str:
    """TOTP value at a specific Unix timestamp (injectable for tests)."""
    if not isinstance(period, int) or isinstance(period, bool) or period <= 0:
        raise ValueError("TOTP period must be a positive integer")
    counter = int(timestamp // period)
    return f"{hotp(secret, counter, digits=digits):0{digits}d}"


def totp(
    secret: str,
    *,
    now: float | None = None,
    period: int = PERIOD_SECONDS,
    digits: int = DIGITS,
) -> str:
    """Current TOTP value; ``now`` can override the clock for tests."""
    return totp_at(secret, time.time() if now is None else float(now), period=period, digits=digits)


def totp_counter(
    secret: str,
    code: str,
    *,
    now: float | None = None,
    window: int = WINDOW,
    period: int = PERIOD_SECONDS,
    digits: int = DIGITS,
) -> int | None:
    """Return the matched time-step counter, or ``None`` when the code is invalid."""
    if not isinstance(window, int) or isinstance(window, bool) or window < 0:
        raise ValueError("TOTP window must be a non-negative integer")
    try:
        expected_code = _code_string(code, digits)
    except ValueError:
        return None
    current = time.time() if now is None else float(now)
    step = int(current // period)
    for counter in range(step - window, step + window + 1):
        if counter < 0:
            continue
        candidate = f"{hotp(secret, counter, digits=digits):0{digits}d}"
        if hmac.compare_digest(candidate, expected_code):
            return counter
    return None


def verify_totp(
    secret: str,
    code: str,
    *,
    now: float | None = None,
    window: int = WINDOW,
    period: int = PERIOD_SECONDS,
    digits: int = DIGITS,
) -> bool:
    """Constant-time TOTP check with a +/- ``window`` step tolerance."""
    return totp_counter(
        secret, code, now=now, window=window, period=period, digits=digits
    ) is not None


def provisioning_uri(
    secret: str,
    *,
    account_name: str,
    issuer_name: str = "Universal Importer",
) -> str:
    """Return an ``otpauth://`` URI for QR-code enrollment."""
    if not isinstance(account_name, str) or not account_name.strip():
        raise ValueError("account_name is required")
    if not isinstance(issuer_name, str) or not issuer_name.strip():
        raise ValueError("issuer_name is required")
    for label, value in (("account_name", account_name), ("issuer_name", issuer_name)):
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
            raise ValueError(f"{label} contains control characters")
    canonical = base64.b32encode(_secret_bytes(secret)).decode("ascii").rstrip("=")
    label = quote(issuer_name.strip(), safe="") + ":" + quote(account_name.strip(), safe="")
    query = urlencode({
        "secret": canonical,
        "issuer": issuer_name.strip(),
        "algorithm": ALGORITHM,
        "digits": DIGITS,
        "period": PERIOD_SECONDS,
    })
    return f"otpauth://totp/{label}?{query}"


# ---------------------------------------------------------------------------
# Backup codes
# ---------------------------------------------------------------------------

def generate_backup_codes(count: int = 10) -> list[str]:
    """Generate ``count`` human-friendly backup codes in ``XXXX-XXXX`` form."""
    if not isinstance(count, int) or isinstance(count, bool) or not (1 <= count <= 100):
        raise ValueError("backup code count must be between 1 and 100")
    codes: list[str] = []
    for _ in range(count):
        hex_value = secrets.token_hex(4).upper()
        codes.append(hex_value[:4] + "-" + hex_value[4:])
    return codes


def normalize_backup_code(code: str) -> str:
    """Strip separators/case and validate an 8-character hex backup code."""
    if not isinstance(code, str):
        raise ValueError("backup code must be a string")
    compact = re.sub(r"[\s-]", "", code).upper()
    if _BACKUP_RE.fullmatch(compact) is None:
        raise ValueError("invalid backup code")
    return compact


def hash_backup_code(code: str) -> str:
    """Return the sha256 hex digest to store; plaintext codes are never persisted."""
    return hashlib.sha256(normalize_backup_code(code).encode("ascii")).hexdigest()


def match_backup_code(code: str, stored_hashes: object) -> int | None:
    """Return the index of the matching stored hash, or ``None`` on failure."""
    if not isinstance(stored_hashes, (list, tuple, set)):
        raise ValueError("stored_hashes must be a list of sha256 hex digests")
    try:
        digest = hash_backup_code(code)
    except ValueError:
        return None
    matched: int | None = None
    # Compare every entry so a miss is not measurably faster than a hit.
    for index, stored in enumerate(stored_hashes):
        if isinstance(stored, str) and hmac.compare_digest(digest, stored.strip().lower()):
            matched = index
    return matched


def verify_backup_code(code: str, stored_hashes: object) -> bool:
    """True when ``code`` matches one of the stored sha256 backup-code hashes."""
    return match_backup_code(code, stored_hashes) is not None
