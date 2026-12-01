"""Provjera sintakse JS datoteka (opcionalno, treba tree_sitter + tree_sitter_javascript)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

try:
    from tree_sitter import Language, Parser
    import tree_sitter_javascript as js
except ImportError:
    print("check_js: preskačem (pip install tree_sitter tree_sitter_javascript)")
    sys.exit(0)

parser = Parser(Language(js.language()))
files = [ROOT / "static/app.js", ROOT / "static/i18n.js"]
files += sorted((ROOT / "extension").rglob("*.js"))
files += sorted((ROOT / "extension-firefox").rglob("*.js"))
failed = []
for path in files:
    root = parser.parse(path.read_bytes()).root_node
    errors = [n for n in root.children if n.has_error]
    if errors:
        failed.append((path.relative_to(ROOT), errors[0].start_point[0] + 1))

if failed:
    for path, line in failed:
        print(f"check_js: {path} — sintaksna greška oko retka {line}")
    sys.exit(1)
print(f"check_js: {len(files)} JS datoteka, 0 grešaka")
