"""Provjera da svaki $('id') iz app.js postoji u index.html."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
js = (ROOT / "static/app.js").read_text(encoding="utf-8")
html = (ROOT / "templates/index.html").read_text(encoding="utf-8")
js_ids = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", js))
html_ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
# Polja koja se generiraju dinamički (ingest modal) deklarirana su kroz ingestField(...)
# ili kao id="..." u JS šablonima.
html_ids |= set(re.findall(r"ingestField\('([A-Za-z0-9_-]+)'", js))
html_ids |= set(re.findall(r'id="([A-Za-z0-9_-]+)"', js))
missing = sorted(js_ids - html_ids)
print(f"JS id-eva: {len(js_ids)}, HTML id-eva: {len(html_ids)}, nedostaje: {missing}")
raise SystemExit(1 if missing else 0)
