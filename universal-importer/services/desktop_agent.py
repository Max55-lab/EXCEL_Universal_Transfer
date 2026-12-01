"""Klijent za lokalni Desktop Agent (Windows UI Automation).

Flask backend ostaje orkestrator: agent je zaseban proces koji pokreće
korisnik na istom računalu, sluša samo na loopbacku i nikad ne izlazi na
internet. Backend prema njemu šalje samo već odobrene, mapirane retke.

Konfiguracija cilja (``target_config_json``):
    agent_url     — npr. http://127.0.0.1:8765 (zadano)
    hwnd          — ručni Windows handle (opcionalno)
    window_title  — naslov prozora ako hwnd nije zadan
    submit_label  — naziv gumba za potvrdu (opcionalno)

Klijent također podržava ``status``/``pause``/``resume``, ``screenshot``
(dokaz kao base64 PNG) i opcionalni ``profile`` za ``scan``/``fill``.

Tajna (token agenta) drži se u ``encrypted_api_key`` i šalje se samo agentu.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_AGENT_URL = "http://127.0.0.1:8765"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "127.0.0.2"}
TIMEOUT = 15


def agent_url(config: dict[str, Any] | None = None) -> str:
    """Vraća sigurnu URL adresu agenta; remote je dopušten samo eksplicitno."""
    cfg = config or {}
    raw = str(cfg.get("agent_url") or cfg.get("target_url") or DEFAULT_AGENT_URL).strip()
    if not raw:
        raw = DEFAULT_AGENT_URL
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK_HOSTS and os.environ.get("UI_DESKTOP_AGENT_ALLOW_REMOTE") != "1":
        raise ValueError(
            "Desktop Agent mora biti na lokalnom računalu (127.0.0.1/localhost). "
            "Postavi UI_DESKTOP_AGENT_ALLOW_REMOTE=1 samo za kontrolirani test."
        )
    return f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip("/")


def _request(
    config: dict[str, Any] | None,
    path: str,
    *,
    token: str = "",
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[Any, str]:
    try:
        base = agent_url(config)
    except ValueError as exc:
        return None, str(exc)

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["X-Agent-Token"] = token
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except OSError:
            body = ""
        try:
            message = str((json.loads(body).get("error") or body))[:240]
        except (ValueError, AttributeError):
            message = body[:240] or f"HTTP {exc.code}"
        return None, message
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, f"Desktop Agent nije dostupan: {exc}. Pokreni desktop_agent/agent.py."
    if not raw.strip():
        return {}, ""
    try:
        return json.loads(raw), ""
    except json.JSONDecodeError:
        return None, "Desktop Agent je vratio neispravan JSON."


def health(config: dict[str, Any] | None = None, token: str = "") -> tuple[dict[str, Any], str]:
    data, error = _request(config, "/health", token=token)
    if error:
        return {}, error
    if not isinstance(data, dict):
        return {}, "Neočekivani odgovor agenta."
    return data, ""


def windows(config: dict[str, Any] | None = None, token: str = "") -> tuple[list[dict[str, Any]], str]:
    data, error = _request(config, "/windows", token=token)
    if error:
        return [], error
    if not isinstance(data, dict) or not isinstance(data.get("windows"), list):
        return [], "Agent nije vratio popis prozora."
    return data["windows"], ""


def scan(
    config: dict[str, Any] | None = None,
    token: str = "",
    *,
    hwnd: Any = None,
    window_title: str = "",
    profile: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    cfg = dict(config or {})
    payload: dict[str, Any] = {
        "hwnd": hwnd if hwnd not in (None, "") else cfg.get("hwnd") or None,
        "window_title": window_title or cfg.get("window_title") or "",
    }
    profile_value = profile if profile is not None else cfg.get("profile")
    if isinstance(profile_value, dict):
        payload["profile"] = profile_value
    data, error = _request(config, "/scan", token=token, method="POST", payload=payload)
    if error:
        return [], error
    if not isinstance(data, dict) or not isinstance(data.get("fields"), list):
        return [], "Agent nije vratio kontrola prozora."
    fields = [f for f in data["fields"] if isinstance(f, dict)]
    return fields, ""


def fill(
    config: dict[str, Any] | None = None,
    token: str = "",
    *,
    rows: list[dict[str, Any]],
    submit: bool | None = None,
    profile: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    cfg = dict(config or {})
    profile_value = profile if profile is not None else cfg.get("profile")
    mode = str(profile_value.get("mode") or "").strip().lower() if isinstance(profile_value, dict) else ""
    submit_label = str(cfg.get("submit_label") or "")
    if isinstance(profile_value, dict):
        submit_label = str(profile_value.get("submit_label") or submit_label)
    payload: dict[str, Any] = {
        "hwnd": cfg.get("hwnd") or None,
        "window_title": cfg.get("window_title") or "",
        "submit_label": submit_label,
        "rows": rows,
    }
    # Without a mode the wire format stays the same as before (submit=False).
    # With submit_each, an omitted submit lets the agent submit every row.
    if submit is not None:
        payload["submit"] = bool(submit)
    elif mode != "submit_each":
        payload["submit"] = False
    if isinstance(profile_value, dict):
        payload["profile"] = profile_value
    data, error = _request(config, "/fill", token=token, method="POST", payload=payload)
    if error:
        return [], error
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return [], "Agent nije vratio rezultate upisa."
    return data["results"], ""


def status(config: dict[str, Any] | None = None, token: str = "") -> tuple[dict[str, Any], str]:
    data, error = _request(config, "/status", token=token)
    if error:
        return {}, error
    if not isinstance(data, dict):
        return {}, "Neočekivani odgovor agenta."
    return data, ""


def pause(config: dict[str, Any] | None = None, token: str = "") -> tuple[dict[str, Any], str]:
    data, error = _request(config, "/pause", token=token, method="POST")
    if error:
        return {}, error
    if not isinstance(data, dict):
        return {}, "Neočekivani odgovor agenta."
    return data, ""


def resume(config: dict[str, Any] | None = None, token: str = "") -> tuple[dict[str, Any], str]:
    data, error = _request(config, "/resume", token=token, method="POST")
    if error:
        return {}, error
    if not isinstance(data, dict):
        return {}, "Neočekivani odgovor agenta."
    return data, ""


def screenshot(
    config: dict[str, Any] | None = None,
    token: str = "",
    hwnd: Any = None,
) -> tuple[str | None, str]:
    """Vraća (base64 PNG, greška); bez slike je prvi element ``None``."""
    path = "/screenshot"
    if hwnd not in (None, "", 0):
        path += "?" + urllib.parse.urlencode({"hwnd": hwnd})
    data, error = _request(config, path, token=token)
    if error:
        return None, error
    if not isinstance(data, dict) or not isinstance(data.get("image"), str):
        return None, "Agent nije vratio screenshot."
    return data["image"], ""
