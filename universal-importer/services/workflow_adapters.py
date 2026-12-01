"""Clean-room adapters za vanjske workflow/konektorske formate.

Ovaj modul **ne kopira izvorni kod** navedenih projekata. Čita njihove
javne, korisnički definirane JSON/txt formate i pretvara ih u naš
domain-agnostički ugovor (rules_text, target_config, dedupe_key).

Podržani izvori:
- n8n       — workflow JSON (nodes/parameters)
- automa    — workflow JSON (blocks/data)
- airbyte   — konfiguracija source/destination/streams
- mage      — pipeline DAG JSON (blocks)
- tagui     — flow tekst
- robotframework — suite tekst

Sve je implementirano bez vanjskih ovisnosti i bez umrežavanja.
"""
from __future__ import annotations

import json
from typing import Any

SUPPORTED = ("n8n", "automa", "airbyte", "mage", "tagui", "robotframework")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    return ""


def _base(name: str) -> dict[str, Any]:
    return {
        "source": name,
        "name": "",
        "rules_text": "",
        "target_config": {},
        "dedupe_key": [],
        "warnings": [],
    }


def _n8n(payload: Any) -> dict[str, Any]:
    result = _base("n8n")
    nodes = _as_list(_as_dict(payload).get("nodes"))
    result["name"] = _text(_as_dict(payload).get("name")) or "n8n workflow"
    rules: list[str] = []
    for node in nodes:
        node = _as_dict(node)
        ntype = _text(node.get("type"))
        params = _as_dict(node.get("parameters"))
        if "set" in ntype.lower():
            assignments = params.get("assignments")
            if isinstance(assignments, dict):
                assignments = (assignments.get("assignments")
                               or assignments.get("values")
                               or assignments.get("entries"))
            for item in _as_list(assignments):
                item = _as_dict(item)
                name = _text(item.get("name") or item.get("key"))
                value = _text(item.get("value"))
                if name:
                    rules.append(f"{name} ← {value}" if value else name)
        if "httprequest" in ntype.lower() or "http" in ntype.lower():
            url = _text(params.get("url"))
            if url:
                result["target_config"].update({
                    "imported_target_url": url,
                    "imported_method": _text(params.get("method")) or "POST",
                })
            headers = _as_dict(params.get("headers"))
            custom = _as_list(headers.get("entries") or headers.get("values"))
            keep: dict[str, str] = {}
            for entry in custom:
                entry = _as_dict(entry)
                key = _text(entry.get("name") or entry.get("key"))
                if key:
                    keep[key] = _text(entry.get("value"))
            if keep:
                result["target_config"]["headers"] = keep
    result["rules_text"] = "\n".join(rules)
    if not rules:
        result["warnings"].append("Nema Set čvorova; pravila treba ručno dodati.")
    return result


def _automa(payload: Any) -> dict[str, Any]:
    result = _base("automa")
    data = _as_dict(payload)
    workflow = _as_dict(data.get("workflow") or data)
    result["name"] = _text(workflow.get("name")) or "Automa workflow"
    rules: list[str] = []
    for block in _as_list(workflow.get("blocks")):
        block = _as_dict(block)
        btype = _text(block.get("type"))
        cfg = _as_dict(block.get("data"))
        if "http" in btype.lower():
            url = _text(cfg.get("url"))
            if url:
                result["target_config"].update({
                    "imported_target_url": url,
                    "imported_method": _text(cfg.get("method")) or "POST",
                })
        if "text" in btype.lower() or "condition" in btype.lower():
            value = _text(cfg.get("content") or cfg.get("value"))
            if value:
                rules.append(value)
    result["rules_text"] = "\n".join(rules)
    if not rules:
        result["warnings"].append("Nema tekstualnih blokova; pravila treba ručno dodati.")
    return result


def _airbyte(payload: Any) -> dict[str, Any]:
    result = _base("airbyte")
    data = _as_dict(payload)
    result["name"] = _text(data.get("name")) or "Airbyte config"
    source = _as_dict(data.get("source"))
    destination = _as_dict(data.get("destination"))
    cfg: dict[str, Any] = {}
    src_cfg = _as_dict(source.get("configuration") or source.get("config"))
    dst_cfg = _as_dict(destination.get("configuration") or destination.get("config"))
    url = _text(src_cfg.get("url") or dst_cfg.get("url") or data.get("url"))
    if url:
        cfg["imported_target_url"] = url
    token = _text(dst_cfg.get("token") or dst_cfg.get("access_token"))
    if token:
        # tajne se nikad ne vraćaju u klijent
        cfg["_token_redacted"] = True
    streams = _as_list(data.get("streams") or src_cfg.get("streams"))
    names = [_text(_as_dict(s).get("name")) for s in streams]
    result["dedupe_key"] = [n for n in names if n][:5]
    result["target_config"] = cfg
    result["rules_text"] = "\n".join(f"{n} ← izvorno polje" for n in names if n)
    result["warnings"].append(
        "Airbyte konektori se ne kopiraju; mapirano je samo u generički REST ugovor."
    )
    return result


def _mage(payload: Any) -> dict[str, Any]:
    result = _base("mage")
    data = _as_dict(payload)
    result["name"] = _text(data.get("name")) or "Mage pipeline"
    rules: list[str] = []
    for block in _as_list(data.get("blocks")):
        block = _as_dict(block)
        name = _text(block.get("name"))
        btype = _text(block.get("type") or block.get("language"))
        if name:
            rules.append(f"{name} ({btype})" if btype else name)
        cfg = _as_dict(block.get("configuration") or block.get("config"))
        url = _text(cfg.get("url"))
        if url:
            result["target_config"]["imported_target_url"] = url
    result["rules_text"] = "\n".join(rules)
    result["warnings"].append("Mage DAG je mapiran u pravila; orkestracija se ne prenosi.")
    return result


def _tagui(payload: Any) -> dict[str, Any]:
    result = _base("tagui")
    text = payload if isinstance(payload, str) else _text(payload)
    rules: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        parts = line.split(None, 2)
        if len(parts) >= 3 and parts[0].lower() in ("type", "enter", "select"):
            rules.append(f"{parts[1]} ← {parts[2]}")
    result["rules_text"] = "\n".join(rules)
    result["warnings"].append("TagUI runtime nije uključen; prenesena su samo pravila polja.")
    return result


def _robot(payload: Any) -> dict[str, Any]:
    result = _base("robotframework")
    text = payload if isinstance(payload, str) else _text(payload)
    rules: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("should be equal"):
            rules.append(line)
    result["rules_text"] = "\n".join(rules)
    result["warnings"].append("Robot Framework suite je mapiran u validacijska pravila.")
    return result


_ADAPTERS = {
    "n8n": _n8n,
    "automa": _automa,
    "airbyte": _airbyte,
    "mage": _mage,
    "tagui": _tagui,
    "robotframework": _robot,
}


def normalize(source: str, payload: Any) -> dict[str, Any]:
    """Vrati naš ugovor iz vanjskog formata. Ne kopira tuđi izvorni kod."""
    key = str(source or "").strip().lower()
    if key not in _ADAPTERS:
        raise ValueError(
            f"Nepodržan izvor {source!r}. Podržano: {', '.join(SUPPORTED)}."
        )
    result = _ADAPTERS[key](payload)
    result["warnings"].insert(0, "Clean-room adapter: tuđi izvorni kod nije kopiran.")
    return result


def catalog() -> list[dict[str, Any]]:
    return [
        {"source": name, "mode": "clean-room adapter", "output": "recipe draft"}
        for name in SUPPORTED
    ]
