"""Provjera id-eva popup.js prema popup.html za oba dodatka."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
failed = False
for folder in ("extension", "extension-firefox"):
    js = (ROOT / folder / "popup/popup.js").read_text(encoding="utf-8")
    html = (ROOT / folder / "popup/popup.html").read_text(encoding="utf-8")
    js_ids = set(re.findall(r"(?:getElementById\(\s*|\$\(\s*)['\"]([A-Za-z0-9_-]+)['\"]", js))
    html_ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
    missing = sorted(js_ids - html_ids)
    print(f"{folder}: JS id-eva={len(js_ids)}, HTML id-eva={len(html_ids)}, nedostaje={missing}")
    failed = failed or bool(missing)
raise SystemExit(1 if failed else 0)
