# Implementacija open-source prijedloga (provjereno 2026-12-01)

Za svaki repozitorij iz tvoje liste provjerio sam **postoji li na GitHubu**, licencu i je li uopće biblioteka koju se može ugraditi u Flask aplikaciju. Rezultati su ispod; izvorni kod tuđih projekata nije kopiran — dodane su samo naše implementacije i provjerene biblioteke instalirane putem `requirements.txt`.

## Što je stvarno implementirano

| Tvoj problem | Implementacija u našem kodu | Biblioteka / licenca |
|---|---|---|
| Nema direktnog Excel → PDF | `services/export_formats.py`, `POST /api/convert`, gumb u UI-ju | reportlab (BSD-3-Clause) |
| Nema PDF → Excel | `services/pdf_import.py` — `pdfplumber` za tablice s rubovima, `pypdf` layout kao fallback | pdfplumber (MIT), pypdf (BSD) |
| PDF tablice "primitivno" izgledaju | reportlab `Table` + `TableStyle`, zaglavlje, zebra redovi, ponovljeno zaglavlje na stranicama, hrvatski font | reportlab |
| Nema izvoza u JSON / XML / ODS | `services/export_formats.py`, `GET /api/jobs/<id>/download?format=...` | stdlib `zipfile`/`xml`/`csv`/`json` (ODS bez GPL ovisnosti) |
| Sigurnosne probe | zaglavlja u `app.py` (`nosniff`, `DENY`, CSP, Referrer-Policy, Permissions-Policy) + ZAP/Trivy konfiguracija u `tests/security/` | OWASP preporuke, ZAP (Apache-2.0), Trivy (Apache-2.0) |
| Webhook demo | već postoji potpisani `services/outbound_webhook.py` + `/api/webhooks`; ZAP i webhook.site nisu potrebni u runtimeu | naš kod |

### Novi API-ji

- `GET /api/convert/formats` — popis formata (`pdf`, `xlsx`, `ods`, `csv`, `json`, `xml`).
- `POST /api/convert` — multipart `file` + `format`; vraća pretvorenu datoteku. Ulaz prolazi kroz `scan_bytes()` i isti parser kao i uvoz.
- `GET /api/jobs/<job_id>/download?format=pdf|xlsx|ods|csv|json|xml` — izvoz obrađenog posla. Stari `GET /api/jobs/<id>/export` (CSV) ostaje nepromijenjen.

## Repozitoriji koji **postoje** (provjereno GitHub API-jem)

| Repo | Licenca | Odluka |
|---|---|---|
| eKoopmans/html2pdf.js | MIT | Nije dodan: rješavamo server-side reportlabom, bez CDN-a i bez JS ovisnosti |
| simonbengtsson/jsPDF-AutoTable | MIT | Isto — reportlab daje bolje PDF tablice i radi offline |
| foliojs/pdfkit | MIT | Node.js alat; naš backend je Python |
| dolanmiu/docx | MIT | Generiranje DOCX-a, ne treba za Excel→PDF |
| mozilla/pdf.js | Apache-2.0 | Čitanje PDF-a u browseru; mi čitamo na serveru (pdfplumber) |
| SheetJS/sheetjs | Apache-2.0 | openpyxl već pokriva XLSX u Pythonu |
| chezou/tabula-py | MIT | Zahtijeva Java + Tabula; pdfplumber je čisti Python i dovoljan |
| py-pdf/pypdf | BSD-3-Clause | **Već se koristi** u `services/pdf_import.py` |
| pandas-dev/pandas | BSD-3-Clause | Pretežak za ono što već radimo s rječnicima |
| juice-shop/juice-shop | MIT | Namjerno ranjiva aplikacija za vježbu — ne uklapa se u produkcijski runtime |
| zaproxy/zaproxy | Apache-2.0 | Dodana ZAP baseline konfiguracija (vanjski alat, ne kopira se kod) |
| microsoft/chat-copilot | MIT | Cijela aplikacija; naš AI chat već postoji u `index.html` |
| open-webui/open-webui | licenca nije SPDX-standard | Zamjenski UI, ne biblioteka — ne ugrađujemo |
| langchain-ai/langchain | MIT | Okvir za agente; naš `services/ai_service.py` već ima provider apstrakciju |
| tiangolo/fastapi | MIT | Drugi web framework — ne mijenjamo Flask |
| mkdocs/mkdocs, sphinx-doc/sphinx | BSD / NOASSERTION | Generatori dokumentacije; korisni kao alat, ne kao runtime kod |
| pytest-dev/pytest-asyncio | Apache-2.0 | Dodan nije; naši testovi su sinkroni |

## Repozitoriji koji **ne postoje** (tvoja lista ih je pogrešno navela)

Sljedeći linkovi vraćaju 404 na GitHub API-ju — to su najvjerojatnije halucinirani nazivi iz drugog modela:

`coleifer/xlsx2html`, `mholt/json2csv`, `odoo/odfpy` (stvarni repo je `eea/odfpy`, ali je GPL-2.0 pa ga ne koristimo — ODS pišemo stdlibom), `run-llama/llamaindex` (stvarni je `run-llama/llama_index`), `microsoft/SQL-Prompt`, `psql-ai/pgai` (stvarni je `timescale/pgai`), `juanplopes/ai-sql-generator`, `microsoft/ai-docs`, `microsoft/ai-test`, `microsoft/ai-backup`, `microsoft/ai-restore`, `microsoft/ai-monitoring`, `microsoft/ai-telemetry`, `microsoft/ai-audit`, `microsoft/ai-notification`, `microsoft/ai-email`, `microsoft/ai-sms`, `microsoft/ai-push`, `microsoft/ai-slack`, `microsoft/ai-discord`, `microsoft/ai-teams`, `microsoft/ai-telegram`, `microsoft/ai-whatsapp`.

Ista priča za "AI generator" repove u kategorijama 8–28: ne postoje kao Microsoftovi repozitoriji. Naša aplikacija već ima audit, backup/restore, telemetriju i notifikacije u `services/` — nema smisla dodavati nepostojeće projekte.

## Što nije implementirano i zašto

- **Ugrađivanje Open WebUI / chat-copilot** — to su cijele aplikacije s vlastitim serverom i bazom; naš chat već radi kroz `services/ai_service.py`.
- **LangChain / LlamaIndex** — dodali bismo veliki dependency bez konkretne koristi za domain-agnostičko mapiranje tablica.
- **OpenAI Schema function calling** — zahtijeva platni ključ; validacija već postoji u `services/validation.py`.
- **AI generiranje SQL-a / endpointa / testova / backupa** — nepostojeći repoi; uz to bi generiranje koda u runtimeu ugrozilo approval gate i audit.
- **Kopiranje AGPL/ELv2/fair-code koda** — licencijski nekompatibilno s našim projektom (vidi `THIRD_PARTY_NOTICES.md`).

## Pokretanje i provjera

```bash
pip install -r requirements.txt
python -m pytest -q
python app.py
```

ZAP baseline (opcionalno, zahtijeva ZAP):

```bash
python zap-baseline.py -t http://127.0.0.1:5000 -c tests/security/zap-baseline.conf
```

Trivy (opcionalno, zahtijeva Docker/Trivy):

```bash
trivy image universal-importer:latest
```
