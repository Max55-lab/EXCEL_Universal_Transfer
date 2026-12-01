"""URL safety, rate limiting and tamper-evident audit hashing helpers.

``is_safe_target_url`` stays purely syntactic (no DNS/network access) for
backwards compatibility.  Because a public-looking DNS name can resolve to a
private address (SSRF / DNS rebinding), use ``assert_safe_url_resolved`` before
making a request to a user-controlled target; it resolves the hostname and
re-checks every returned IP with :func:`_ip_is_blocked`.

Resolution and the subsequent connection are two separate operations, so an
attacker can still change the DNS answer in between.  For high-value targets,
pin the verified IP (or re-check immediately before ``urlopen``).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import threading
import time
from collections import deque
from typing import Callable
from urllib.parse import urlsplit

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_BLOCKED_NAMES = frozenset({"localhost", "localhost.localdomain"})


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _ip_is_blocked(mapped):
        return True
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
    )


def _host_is_blocked(host: str) -> bool:
    name = host.strip("[]").rstrip(".").lower()
    if not name:
        return True
    if name in _BLOCKED_NAMES or name.endswith((".localhost", ".local", ".internal")):
        return True
    # Also catch integer-encoded IPv4 hosts such as 2130706433 (127.0.0.1).
    if name.isdigit():
        try:
            return _ip_is_blocked(ipaddress.IPv4Address(int(name)))
        except ipaddress.AddressValueError:
            pass
    try:
        return _ip_is_blocked(ipaddress.ip_address(name))
    except ValueError:
        return False


def is_safe_target_url(url: str, allow_private: bool = False) -> tuple[bool, str]:
    """Validate a target URL without contacting the network.

    Returns ``(True, "")`` when safe, otherwise ``(False, reason)``.
    ``allow_private`` explicitly permits loopback/private/link-local hosts;
    http/https scheme and the userinfo ban always apply.
    """
    if not url or not isinstance(url, str):
        return False, "URL is empty"
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        return False, "URL contains control characters"

    try:
        parts = urlsplit(url)
    except ValueError as exc:
        return False, f"Invalid URL: {exc}"

    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        return False, "Only http/https URLs are allowed"
    if parts.username is not None or parts.password is not None:
        return False, "Userinfo is not allowed in target URL"
    try:
        host = parts.hostname
    except ValueError as exc:
        return False, f"Invalid host: {exc}"
    if not host:
        return False, "URL has no host"

    if not allow_private and _host_is_blocked(host):
        return False, "Private, loopback or link-local hosts are not allowed"
    return True, ""


def safe_hostname(url: str, allow_private: bool = False) -> str:
    """Return the normalised hostname of a syntactically safe URL.

    Raises ``ValueError`` (with the same reasons as :func:`is_safe_target_url`)
    for empty, malformed, non-HTTP(S), userinfo-bearing or blocked hosts.
    Normalisation strips IPv6 brackets and a trailing DNS dot, and lowercases.
    """
    allowed, reason = is_safe_target_url(url, allow_private=allow_private)
    if not allowed:
        raise ValueError(reason or "Unsafe URL")
    try:
        host = urlsplit(url).hostname or ""
    except ValueError as exc:
        raise ValueError(f"Invalid host: {exc}") from exc
    return host.strip("[]").rstrip(".").lower()


def assert_safe_url_resolved(url: str, allow_private: bool = False) -> bool:
    """Resolve every DNS answer for ``url`` and reject unsafe addresses.

    The pure-syntax checks from :func:`is_safe_target_url` run first, then
    ``socket.getaddrinfo`` is called and *each* returned address is checked
    with :func:`_ip_is_blocked` (including IPv4-mapped IPv6 addresses).

    Returns ``True`` on success; raises ``ValueError`` with a descriptive
    message for invalid URLs, resolution failures, or a blocked address.
    ``allow_private=True`` only relaxes the IP/host checks — scheme and
    userinfo restrictions always apply.

    Note: DNS can be re-bound between this check and the caller's connect.
    Re-check or pin the verified IP for security-critical requests.
    """
    host = safe_hostname(url, allow_private=allow_private)
    try:
        port = urlsplit(url).port
    except ValueError as exc:
        raise ValueError(f"Invalid URL port: {exc}") from exc

    try:
        answers = socket.getaddrinfo(host, port)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not resolve host {host!r}: {exc}") from exc
    if not answers:
        raise ValueError(f"Could not resolve host {host!r}: no addresses returned")

    for answer in answers:
        sockaddr = answer[4] if len(answer) > 4 else None
        raw_ip = sockaddr[0] if isinstance(sockaddr, (tuple, list)) else sockaddr
        try:
            ip = ipaddress.ip_address(str(raw_ip).split("%", 1)[0])
        except ValueError as exc:
            raise ValueError(
                f"Resolver returned an invalid IP for {host!r}: {raw_ip!r}"
            ) from exc
        if not allow_private and _ip_is_blocked(ip):
            raise ValueError(
                f"Host {host!r} resolves to blocked address {ip} "
                "(private, loopback, link-local or otherwise unsafe)"
            )
    return True


class RateLimiter:
    """Thread-safe, in-memory sliding-window rate limiter.

    ``allow`` returns ``(allowed, remaining)`` where ``remaining`` is the
    number of further requests permitted in the current window after this
    call. State is per ``key`` and is not shared across processes.
    """

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_sec: int) -> tuple[bool, int]:
        if limit <= 0 or window_sec <= 0:
            return False, 0
        now = self._clock()
        cutoff = now - window_sec
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                return False, 0
            hits.append(now)
            return True, limit - len(hits)

    def reset(self, key: str | None = None) -> None:
        """Forget hits for one key, or all keys when ``key`` is None."""
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


def audit_hash(prev_hash: str, payload: dict) -> str:
    """Return a deterministic sha256 chain hash over prev_hash + canonical JSON."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    digest = prev_hash.encode("utf-8") + b"\n" + canonical.encode("utf-8")
    return hashlib.sha256(digest).hexdigest()


def verify_chain(entries: list[dict]) -> tuple[bool, str]:
    """Verify a hash chain; report the first mismatch index in the reason."""
    previous = ""
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return False, f"invalid entry at index {index}"
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return False, f"invalid payload at index {index}"
        prev_hash = entry.get("prev_hash", previous)
        if prev_hash != previous:
            return False, f"prev_hash mismatch at index {index}"
        expected = audit_hash(prev_hash, payload)
        if entry.get("hash") != expected:
            return False, f"hash mismatch at index {index}"
        previous = expected
    return True, ""
