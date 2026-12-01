# Universal Importer

**Bilo koja tablica (PDF / Excel / CSV / TSV) → AI → bilo koji cilj.**

Aplikacija je domain-agnostična: ne pretpostavlja da su podaci o studentima, narudžbama ili inventaru. AI čita stupce, zaključuje odnose iz samih podataka i mapira ih na ciljnu shemu koju dobije iz API-ja, Google Sheetsa, otvorene web stranice ili lokalnog Windows programa.

Tok: **upload → AI profiliranje → mapiranje → pregled/odobrenje → upis → izvještaj + audit trag**.

---

## 1. Pokretanje

```bat
run.bat
```

Otvori `http://127.0.0.1:5000`. Ručno:

```bash
pip install -r requirements.txt
python app.py
```

Docker (poslužitelj):

```bash
docker compose up --build
# UI_HOST=0.0.0.0, port 5000:5000, baza u imenovanom volumeu
```

Korisne environment varijable:

| Varijabla | Značenje |
|---|---|
| `UI_HOST` / `UI_PORT` | vezivanje servera (Docker: `0.0.0.0`) |
| `UI_SECRET_KEY` | ključ za enkripciju tajni (inače `data/.secret_key`); obavezan u produkciji |
| `UI_SECRET_BACKEND` | `fernet` (trajan, zadano kad postoji ključ) ili `dpapi` (samo za proces, Windows) |
| `UI_AUTH_ENABLED` | **zadano `1`** (prijava uključena); `0` samo za lokalni demo/test |
| `UI_ADMIN_USER` / `UI_ADMIN_PASSWORD` | početni admin (inače se lozinka ispiše u konzolu) |
| `UI_INCOMING_SECRET` | HMAC tajna za `/api/incoming`; bez nje je ulazni webhook u produkciji odbijen |
| `UI_INCOMING_ALLOW_UNSIGNED=1` | izričito dopuštanje nepotpisanog webhooka (samo za razvoj) |
| `UI_INCOMING_TOLERANCE` | dopuštena vremenska razlika HMAC zahtjeva u sekundama (default 300) |
| `UI_GOOGLE_CLIENT_ID` / `UI_GOOGLE_CLIENT_SECRET` / `UI_GOOGLE_REDIRECT_URI` | Google OAuth klijent za refresh-token tok Sheets konektora |
| `UI_GOOGLE_TOKEN_URL` | opcionalni token endpoint (default `https://oauth2.googleapis.com/token`) |
| `UI_STRICT_SECURITY=1` | `wsgi.py` odbija start ako nedostaje neki sigurnosni preduvjet |
| `DATABASE_URL` / `UI_DATABASE_URL` | opcionalni Postgres (`postgresql://...`); bez njega je SQLite |
| `UI_JOB_WORKERS` / `UI_THREADS` / `UI_LEADER_TTL` | radnici reda, HTTP threadovi, TTL DB lease-a |
| `UI_JOB_TIMEOUT_SECONDS` | zadani rok izvršavanja posla (900 s, 1–86400); može se preglasiti u `/execute` |
| `UI_LOG_LEVEL` | razina strukturiranog logiranja |
| `UI_WEBHOOK_DB` | opcionalna zasebna SQLite baza za webhookove (bez njega koristi se `DATABASE_URL`, tj. ista baza kao poslovi i audit) |
| `UI_NOTIFY_CHANNELS`, `UI_SMTP_*`, `UI_SLACK_*`, `UI_TEAMS_WEBHOOK_URL` | obavijesti o završetku/greškama posla |
| `UI_OIDC_ENABLED`, `UI_OIDC_*` | SSO (discovery, JWKS, client ID/secret, audience, scopes) |
| `UI_BACKUP_DIR` | direktorij za backup/restore |
| `UI_CLAMAV_HOST` / `UI_CLAMAV_PORT` / `UI_CLAMAV_TIMEOUT` | opcionalni antivirusni sken uploadova |
| `UI_PRICE_TABLE` | cjenik za procjenu troška AI modela |
| `UI_DESKTOP_AGENT_TOKEN` / `UI_DESKTOP_AGENT_ALLOW_REMOTE` | token i (ne preporučeno) dopuštanje udaljenog agenta |

**API ključ nije potreban.** Ugrađeni **DocumentAI 1.0** čita dokument, profilira stupce i formatira retke bez interneta. Proizvodi identičan JSON ugovor kao i pravi model.

### Pravi besplatni neuralni model (opcionalno)

Gumb s imenom modela u zaglavlju (`AI: DocumentAI ⚙`):

| Provider | Besplatni model | Ključ |
|---|---|---|
| Google Gemini | `gemini-2.0-flash` | https://aistudio.google.com/apikey |
| OpenRouter | `meta-llama/llama-3.3-70b-instruct:free` | https://openrouter.ai/keys |
| Groq | `llama-3.3-70b-versatile` | https://console.groq.com/keys |
| OpenAI-compatible | vlastiti endpoint + model | kod providera |
| Ollama (lokalno) | `llama3.1` na `http://127.0.0.1:11434` | nema ključa |

Ključ se sprema enkriptirano u lokalnu bazu (Windows DPAPI, ili Fernet s `UI_SECRET_KEY`), frontend vidi samo `****posljednja4`. Prazno polje zadržava postojeći ključ, a `clear_key: true` ga briše. Ako model ne odgovori ili vrati neispravan JSON, aplikacija ga popravlja i zatim automatski prelazi na DocumentAI. Env varijable `AI_API_KEY`, `AI_MODEL`, `AI_API_ENDPOINT` služe kao zamjena, ali postavke u UI-ju imaju prioritet.

Gumb **Provjeri sustav** i `/api/ai/health` pokazuju koji je model dostupan; `/api/ai/ask` odgovara na pitanja o uvozu (zašto je red preskočen, mapiranje, sigurnost) i predlaže akcije. Visoka sigurnost može se automatski odobriti (`auto_approve_threshold`).

---

## 2. Izvori

`.pdf`, `.xlsx`, `.xlsm`, `.csv`, `.tsv`, `.txt`. PDF se čita izravno (`pypdf`), s generičkim otkrivanjem zaglavlja i stupaca — ne ovisi o konkretnom dokumentu. Ako zaglavlje nije prepoznato, stupci se imenuju `Stupac 1`, `Stupac 2`, ...

AI automatski:
- prepoznaje tipove stupaca (broj, datum, kategorija, ID, URL, ...),
- otkriva odnose broj → kategorija i izvodi pravila transformacije,
- normalizira decimalne zareze/točke, datume, valute i postotke prema ciljnoj shemi,
- označava duplikate, testne retke (samo ako su u uputama navedeni), praznine i nejasnoće.

---

## 3. Ciljevi i kanali upisa

| Kanal (`driver`) | Kamo upisuje | Što AI dobiva kao shemu |
|---|---|---|
| `demo_form` | ugrađena demo forma na `/demo/target-form` | ogledna shema (naziv, kategorija, količina, cijena, status) |
| `api` | REST endpoint (URL + Bearer token) | tvoja `target_schema` JSON polja |
| `webhook` | isti API kanal s drugačijom namjerom | tvoja shema |
| `google_sheets` | Google Sheets tablica (dodaj retke ili novi dokument) | zaglavlje tablice uživo ili ručna shema |
| `browser_extension` | bilo koja otvorena web stranica / Google Sheets u tabu | polja koja skenira ekstenzija |
| `desktop_agent` | otvoreni prozor lokalnog ERP-a, računovodstva ili druge aplikacije | UI kontrole koje skenira Windows UI Automation |

Pravila korisnika i dodatne upute uvijek imaju prednost nad AI pretpostavkama.

### 3.1 Google Sheets

1. Odaberi cilj **Google Sheets**.
2. U polje **Google Sheets URL ili ID** zalijepi cijeli link ili samo ID iz `/spreadsheets/d/...`.
3. U polje **Google credentials** zalijepi JSON servisnog računa (sa scopeom `https://www.googleapis.com/auth/spreadsheets`), kratkotrajni `ya29.` token — **ili** `oauth` / `oauth:<user_id>` za trajni OAuth račun. Ostaje enkriptiran u bazi.
4. Za trajni priključak postavi `UI_GOOGLE_CLIENT_ID`, `UI_GOOGLE_CLIENT_SECRET` i `UI_GOOGLE_REDIRECT_URI`, pa otvori `/api/integrations/google/oauth/start`. Nakon Google prijave, refresh token se sprema enkriptirano, a aplikacija sama obnavlja pristupni token (`/api/integrations/google/oauth/status`, `.../disconnect`). Token se nikad ne vraća klijentu.
5. *Učitaj zaglavlje* → AI dobiva stvarna imena stupaca; ili ručno uredi ciljnu shemu.
6. Odaberi **Dodaj retke**, **Ažuriraj po ključu (upsert)** ili **Stvori novu tablicu** i pokreni uvoz. Kod upserta navedi ključno polje (npr. `naziv`); isto polje možeš dati i u *Ključ za idempotnost*.

Sheets konektor također ima `read_rows`, `upsert_rows`, `clear_range` i `delete_spreadsheet` (`services/google_sheets.py`, 25/25 lokalnih provjera).

Za servisni račun instaliran je `cryptography>=42` (RS256 JWT se lokalno potpisuje). Token se nikad ne šalje klijentu.

### 3.2 Browser ekstenzija (Chrome / Edge i Firefox)

| Browser | Folder | Manifest | API |
|---|---|---|---|
| Chrome / Edge | `extension/` | MV3 `service_worker` | `chrome.*` + `sendResponse` |
| Firefox | `extension-firefox/` | MV3 event page | `browser.*` + Promise |

- Chrome/Edge: `chrome://extensions` → *Developer mode* → *Load unpacked* → `extension/`.
- Firefox: `about:debugging#/runtime/this-firefox` → *Load Temporary Add-on* → `extension-firefox/manifest.json`.

Tok: otvori ciljnu stranicu → ikona ekstenzije → **Dobi token** → **Skeniraj polja** → **Pošalji shemu** (AI zna cilj) → upiši **Job ID** → **AI mapiraj stranicu** → **Pokreni upis redaka**.

Skeniraju se `input`, `select`, `textarea`, `contenteditable`, `role=textbox` i tablične ćelije (`role=gridcell` / `cell`, što pokriva i Google Sheets u pregledniku). Popunjavanje okida `input`/`change` događaje da SPA frameworki registriraju promjenu. Ekstenzija nema API ključ — samo kratkotrajni token (12 h).

### 3.3 Desktop Agent (lokalni program na računalu)

Agent je zaseban lokalni proces koji koristi **Windows UI Automation**:

```bash
pip install -r requirements.txt
python desktop_agent/agent.py
```

Sluša samo na `http://127.0.0.1:8765`. Ako želiš token:

```bat
set UI_DESKTOP_AGENT_TOKEN=moj-tajni-token
python desktop_agent/agent.py
```

U aplikaciji:

1. Cilj → **Lokalni Desktop Agent**. Provjeri URL agenata i pokreni *Testiraj vezu*.
2. *Popis prozora* → odaberi ciljni prozor (npr. ERP) upisivanjem naslova ili `hwnd` broja.
3. *Skeniraj kontrole* → AI dobiva stvarna polja, tipove, opcije i selectore; shema se sprema na server.
4. Pokreni AI mapiranje, odobri retke i *Pokreni upis*. Agent upisuje red po red u otvoreni prozor, opcionalno klikne gumb *Spremi*.

Backend drži token i šalje agentu samo odobrene, već mapirane retke. Agent ne izlazi na internet. Ako ciljna aplikacija ne izlaže UI Automation kontrole, agent će javiti jasnu grešku — nema "pogodi iz screenshot-a".

Agent ima i profile, način *draft* vs *submit_each*, pauzu/nastavak i screenshot dokaz. Kontrole iz UI-ja: *Status agenta*, *Pauziraj*, *Nastavi*, *Screenshot* (`/ocr` namjerno vraća 501 — nema OCR-a).

Instalacija na Windowsu: `desktop_agent\install.bat` (idempotentno, pravi venv) i `desktop_agent\run-agent.bat`.

---

## 3.4 Ulazni konektori i automatizacija

Gumb **Ulazni konektori** (dolje desno) ili API:

| Endpoint | Namjena |
|---|---|
| `POST /api/ingest/email` | IMAP privitci → novi posao (`services/email_ingest.py`) |
| `POST /api/ingest/test-email` | provjera IMAP veze |
| `POST /api/ingest/cloud` | URL, Google Drive, Dropbox, S3 → novi posao (`services/cloud_ingest.py`) |
| `POST /api/incoming` | webhook: sirovi JSON retkovi → novi posao |
| `POST /api/upload/stream` | velike datoteke: XLSX/CSV/PDF u batchovima (`batch_size`), novi posao |
| `GET/POST /api/watch/config`, `POST /api/watch/start|stop` | nadzirana mapa, automatski uvoz novih datoteka |
| `GET/POST /api/schedules`, `DELETE /api/schedules/<id>` | rasporedi (cron/interval) za ponovni ingest |

Sve tajne (lozinke, tokeni) ostaju enkriptirane u bazi. Cloud URL-ovi prolaze SSRF provjeru (`services/security.py`: samo `http/https`, blokirani loopback/private/IP-link-local). Watch i rasporedi pokreću se u pozadinskoj niti pokrenutoj pri `python app.py`.

Za vrlo velike datoteke (100k+ redaka) dostupan je `services/streaming_import.py`: `iter_xlsx_rows`, `iter_csv_rows`, `iter_pdf_rows`, `iter_table_rows`, `stream_to_sqlite`, `estimate_row_count` — openpyxl u `read_only` modu i batch transakcije, bez učitavanja cijele datoteke u memoriju.

---

## 4. AI ugovor (jedini izlaz modela)

```json
{
  "column_mapping": [
    { "excel_column": "string", "target_field": "string|null",
      "action": "fill|skip|transform", "reason": "string" }
  ],
  "records": [
    { "source_row": 1, "matched_target_id": "string|null",
      "skip_row": false, "already_exists": false,
      "fields_to_fill": { "target_field": "value" },
      "skipped_fields": ["string"],
      "confidence": "high|medium|low",
      "needs_review": false,
      "anomaly_warning": "string|null",
      "reason": "string" }
  ],
  "global_notes": ["string"]
}
```

Jedini prompt: `prompts/universal_mapper_prompt.txt`. Flask i Laravel čitaju istu datoteku. Svaki odgovor prolazi strogu validaciju prije upisa u bazu.

---

## 5. Pregled, izvještaj, idempotnost i sigurnost

- Ništa se ne upisuje dok ne odobriš retke. Filteri, masovne akcije, ručni override, `retry-failed`.
- Statistika: ukupno / odobreno / upisano / greška / za provjeru / preskočeno.
- Print-ready izvještaj: `/report/<job_id>` (gumb *Ispiši / PDF*), CSV izvoz s razlozima i audit log.
- **Idempotnost:** *Ključ za idempotnost* (zarezom odvojena polja; ili `dedupe_key` JSON u API-ju) sprječava dvostruki upis istog retka. Isto se koristi za Sheets upsert.
- **Dry-run:** `GET /api/jobs/<id>/dry-run` ili gumb *Simulacija upisa* pokazuje broj upisa, ažuriranja i duplikata bez pisanja u cilj. Upload prihvaća i form polje `dry_run=1`.
- **Undo:** `POST /api/jobs/<id>/undo` vraća cilj i retke na stanje prije upisa. Svaki driver sada ima eksplicitni ugovor (`GET /api/undo/contracts`, `GET /api/jobs/<id>/undo-plan`): `automatic` (demo forma, Sheets), `conditional` (API uz `target_config.undo_endpoint`), `manual` (ekstenzija/konektori) ili `none` (Desktop Agent). Odgovor vraća `method`, `level` i `contract_supported`, a ne tišu poruku.
- **Prekid i timeout:** `POST /api/jobs/<id>/cancel` kooperativno prekida upis na sljedećem retku i prekida povezane redne poslove; `GET /api/jobs/<id>/control` daje zastavicu, rok i `deadline_at`; `timeout_seconds` u `POST /api/jobs/<id>/execute` (ili `UI_JOB_TIMEOUT_SECONDS`) označava istek kao `failed` s `stop_reason=timeout`. Watchdog u scheduleru čisti napuštene `running` poslove (ne i ekstenzijske koji čekaju rezultate), a `POST /api/maintenance/timeout-sweep` pokreće čišćenje ručno. Prekid ekstenzijskog posla označava preostale retke kao preskočene, a kasniji `/api/v1/extension/.../result` vraća 409. Već upisani retci ostaju u cilju — koristi undo ako je dostupan.
- **Replay i diff:** `POST /api/jobs/<id>/replay` kopira retke i postavke u novi posao; `GET /api/jobs/<id>/diff` prikazuje izvor → AI prijedlog → konačno stanje + greške.
- **Validacija:** po cilju u `target_config.validation` (JSON). `fields` (tip, min/max, regex, enum, required) i `cross_rules` (`if`/`then`, severity, message). Endpointi `GET/POST /api/targets/<id>/validation`. Pravila se primjenjuju u `apply_plan` prije upisa.
- **AI memorija mapiranja:** uspješna mapiranja pamte se po cilju (`GET/DELETE /api/mapping-memory`) i nude se AI-ju kao smjernice.
- **Audit lanac:** svaki zapis ima `prev_hash`/`hash` (SHA-256 kanonskog JSON-a). `GET /api/audit/verify?job_id=<id>` provjerava nepromjenjivost.
- **Poslužiteljski red poslova:** `services/job_queue.py` zadržava poslove u bazi i obrađuje ih daemon radnicima (`UI_JOB_WORKERS`). Tipovi: `analyze`, `execute`, `email`, `cloud`, `watch`, `dry_run`, `noop`. Red sada bilježi `cancel_requested`/`timeout_seconds`; pokrenuti posao dobiva zastavicu i završava kao `cancelled`, a istek kao `failed`. Endpointi: `POST /api/queue`, `GET /api/queue`, `GET /api/queue/<id>`, `POST /api/queue/<id>/cancel|retry`.
- **Stranični dohvat:** `GET /api/jobs/<id>?rows=0` daje samo metapodatke, a `GET /api/jobs/<id>/rows?offset=&limit=&filter=&search=&ids_only=1` stranice redaka. UI automatski uključuje server paging za uvoze iznad 2.000 redaka; manji uvozi koriste virtualizirani pregled (200 odjednom, *Učitaj još 200* / *Prikaži sve*). Odabir "označi sve" uvijek vrijedi za cijeli filtrirani skup.
- **Učenje iz ispravki:** svaka ručna izmjena polja (`set_field`) bilježi se u memoriju mapiranja po cilju i audit događaj `mapping_learned_from_correction`; AI je zatim koristi pri idućem mapiranju.
- **Recepti:** `GET/POST /api/recipes`, `GET/DELETE /api/recipes/<id>`, `POST /api/recipes/<id>/apply` — mapiranje se sprema s potpisom zaglavlja i upozorava ako se izvor promijenio.
- **Pretraga i nadzor:** `GET /api/search?q=` pretražuje poslove, retke i recepte; `GET /api/dashboard` daje statusima, modelima i aktivnosti po danu. UI ima tamni prikaz i HR/EN prijevod (`static/i18n.js`).
- **Sukobi pri upsertu:** `services/conflict.py` definira pravila po polju (`overwrite`/`keep`/`newer`/`merge`); postavljaju se u `write_mode` i `conflict_rules` konfiguracije cilja.
- Tajne (AI ključ, Google credentials, token agenta) enkriptirane su u bazi i nikad se ne vraćaju frontendu.
- **Prijava i uloge:** `UI_AUTH_ENABLED=1` traži session cookie za API upise; `/api/login`, `/api/logout`, `/api/me`, `/api/users`. Endpointi ekstenzija ostaju izuzeti i koriste kratkotrajni token.
- **CSRF:** za prijavljene korisnike API upisi zahtijevaju `X-CSRF-Token` iz `/api/csrf`; token se veže uz session.
- Ograničenje brzine: 120 API upisa / 60 s po IP-u i putanji.
- Browser ekstenzija koristi kratkotrajni token (12 h); Desktop Agent je vezan na loopback i opcionalni `X-Agent-Token`.
- Postgres: postavi `DATABASE_URL=postgresql://...` i instaliraj `psycopg[binary]` (`services/db_backend.py`); bez toga radi SQLite.

---

## 6. Struktura

```
universal-importer/
├── app.py                          # Flask backend, baza, sve rute
├── requirements.txt
├── run.bat
├── prompts/universal_mapper_prompt.txt
├── services/
│   ├── ai_service.py               # provideri, fallback, popravak JSON-a, chat, health
│   ├── document_ai.py              # ugrađeni profiler dokumenata
│   ├── pdf_import.py               # generički PDF tablicni parser
│   ├── streaming_import.py         # batch/low-memory parser za 100k+ redaka
│   ├── validation.py               # pravila polja i cross-rule
│   ├── crypto.py                   # DPAPI/Fernet enkripcija tajni
│   ├── security.py                 # SSRF, rate limit, audit hash
│   ├── google_sheets.py            # OAuth/service account + Sheets API
│   ├── email_ingest.py             # IMAP privitci
│   ├── cloud_ingest.py             # URL/Drive/Dropbox/S3
│   ├── watch_service.py            # nadzirana mapa
│   ├── job_queue.py                # pozadinski red poslova s prekidom/rokom
│   ├── driver_undo.py              # eksplicitni undo ugovor po driveru
│   ├── leader.py                   # DB lease za više radnika/instanci
│   ├── db_backend.py               # SQLite / Postgres adapter
│   ├── desktop_agent.py            # klijent prema lokalnom agentu
│   ├── auth_provider.py / mfa.py / tenants.py  # OIDC PKCE/JWKS, TOTP, tenanti
│   ├── inbound_auth.py / google_oauth.py       # HMAC webhook, PKCE + refresh token
│   ├── security.py / malware_scan.py / pii.py  # SSRF, skeniranje, rate limit, audit, PII
│   ├── validation.py               # pravila polja i cross-rule
│   ├── conflict.py                 # politike sukoba kod upserta
│   ├── integration_connectors.py   # registry izvora i ciljeva
│   ├── outbound_webhook.py         # pretplate, isporuke, retry
│   ├── observability.py            # metrike, telemetrija, health, logiranje
│   ├── backup.py / restore.py      # backup i obnova baze
│   ├── ai_eval.py / cost_tracker.py # offline eval i trošak modela
│   ├── prompt_registry.py          # verzionirani prompti
│   └── notifications.py            # e-mail / Slack / Teams obavijesti
├── desktop_agent/                  # Windows UI Automation agent + install.bat/run-agent.bat
├── templates/                      # index, report, demo forma
├── static/                         # app.js, i18n.js, styles.css, report.css
├── extension/                      # Chrome / Edge MV3
├── extension-firefox/              # Firefox MV3
├── cli/uimport.py                  # terminalni klijent
├── migrations/, alembic.ini        # SQL shema i migracije
├── .github/workflows/              # CI, release, dependabot
├── wsgi.py                         # Waitress/Gunicorn ulazna točka
├── Dockerfile, docker-compose.yml  # kontejnersko pokretanje
└── laravel/                        # produkcijska Laravel skica
```

---

## 7. Brzi test (bez ključa)

Za lokalni demo pokreni server s `UI_AUTH_ENABLED=0` (ili se prijavi s korisnikom/lozinkom ispisanom u konzoli — prijava je od sada zadano uključena).

1. `run.bat` → **Učitaj primjer** (inventar: 5 redaka, uključuje duplikat).
2. Cilj: **Demo web forma**, predložak **Univerzalni predložak**.
3. **Pokreni AI mapiranje** → pregledaj odluke i razloge.
4. **Odobri odabrane** → **Potvrdi i kreni na upis** → **Pokreni upis**.
5. Otvori `/demo/target-form` u drugom tabu; zatim `/report/<job_id>` i *Preuzmi CSV*.

Za provjeru univerzalnosti ubaci bilo koji XLSX/PDF s potpuno drugačijim stupcima — nema hardkodiranih imena polja u mapiranju.

Testovi:

```bash
python -m pytest -q          # 268 integracijska i jedinična testa
python tests/check_ui_ids.py          # JS id-evi postoje u HTML-u
python tests/check_extension_ids.py   # obje ekstenzije
python tests/check_js.py              # opcionalno: sintaksa svih JS datoteka
python -m py_compile app.py wsgi.py
```

Obavezna završna provjera: ne-studentski XLSX/PDF → AI mapiranje → Google Sheets, web stranica preko ekstenzije ili Desktop Agent. Studentski primjeri su samo regresija.

---

## 8. Produkcijska proširenja (15 točaka)

| # | Proširenje | Gdje je |
|---|---|---|
| 1 | Stranični dohvat redaka i virtualizacija | `/api/jobs/<id>?rows=0`, `/api/jobs/<id>/rows?offset=&limit=&filter=&search=&ids_only=1`; UI prebacuje na server paging iznad 2.000 redaka |
| 2 | WSGI poslužitelj | `wsgi.py` (Waitress, fallback Flask), `python wsgi.py`, `UI_HOST`/`UI_PORT` |
| 3 | Migracije i backup/obnova | `alembic.ini`, `migrations/versions/0001_initial.py` + `0002_job_control.py`, `/api/backup`, `/api/backups`, `/api/restore`, `UI_BACKUP_DIR` |
| 4 | SSO / MFA / tenanti | `/api/auth/oidc/start|callback`, `/api/mfa/setup|enable|verify`, `/api/tenants`, `/api/users`; scope na poslove, retke, pretragu i nadzornu ploču, fail-closed |
| 5 | Sigurnosni rubovi | prijava zadano uključena, HMAC `/api/incoming` s replay zaštitom, SSRF provjera, ClamAV sken, rate limit, CSRF, PII tagovi/retencija/brisanje, audit hash lanac v3 s popravkom |
| 6 | AI eval i trošak | `/api/ai/eval` (offline mappers), `/api/ai/prompts`, `/api/ai/usage`, `services/cost_tracker.py`, `UI_PRICE_TABLE` |
| 7 | Učenje iz ispravki | `set_field` → `learn_field_override` + audit `mapping_learned_from_correction`; `/api/mapping-memory` |
| 8 | Upsert i razrješavanje sukoba | `services/conflict.py`, `dedupe_key`, Sheets `upsert`, `write_mode`/`conflict_rules` u cilju |
| 9 | UX builder | drag & drop mapiranje, *Zalijepi iz Excela*, uređivač pravila, tamni prikaz, HR/EN |
| 10 | Recepti | `/api/recipes` CRUD + `/api/recipes/<id>/apply`, upozorenje na promjenu zaglavlja |
| 11 | Pretraga, nadzor, tama, lokalizacija | `/api/search`, `/api/dashboard`, `static/i18n.js`, CSS `[data-theme="dark"]` |
| 12 | Više konektora | `/api/connectors/fetch|write`, e-mail, cloud, watch, rasporedi, ekstenzija, Desktop Agent |
| 13 | Webhooki i CLI | `/api/webhooks`, `/api/webhooks/deliveries` (retry 429/5xx), `cli/uimport.py` |
| 14 | Observabilnost i obavijesti | `/api/health`, `/api/metrics`, `/api/telemetry`, strukturirani logovi, SMTP/Slack/Teams |
| 15 | CI/CD i kvaliteta | `.github/workflows/ci.yml`, `release.yml`, `dependabot.yml`, Playwright spec, load-test, `SBOM.md` |

---

## 9. API pregled (skupno)

- **Korisnici i sigurnost:** `/api/csrf`, `/api/login`, `/api/logout`, `/api/me`, `/api/users`, `/api/auth/oidc/*`, `/api/mfa/*`, `/api/tenants`, `/api/privacy/tags`, `/api/privacy/erase`, `/api/audit/verify`, `/api/incoming` (HMAC)
- **AI:** `/api/ai/models`, `/api/ai/settings`, `/api/ai/health`, `/api/ai/ask`, `/api/ai/prompts`, `/api/ai/eval`, `/api/ai/usage`
- **Poslovi:** `/api/upload`, `/api/upload/stream`, `/api/jobs`, `/api/jobs/<id>`, `/api/jobs/<id>/rows`, `/api/jobs/<id>/analyze`, `/api/jobs/<id>/apply-plan`, `/api/jobs/<id>/mapping`, `/api/jobs/<id>/rows/bulk`, `/api/jobs/<id>/execute`, `/api/jobs/<id>/control`, `/api/jobs/<id>/cancel`, `/api/jobs/<id>/dry-run`, `/api/undo/contracts`, `/api/jobs/<id>/undo-plan`, `/api/jobs/<id>/undo`, `/api/jobs/<id>/replay`, `/api/jobs/<id>/retry-failed`, `/api/jobs/<id>/diff`, `/api/jobs/<id>/export`, `/report/<id>`, `/api/report/<id>`
- **Ciljevi i pravila:** `/api/config`, `/api/targets`, `/api/targets/<id>/test`, `/api/targets/<id>/google-header`, `/api/targets/<id>/desktop/*`, `/api/targets/<id>/validation`, `/api/mapping-memory`
- **Ingest i automatizacija:** `/api/ingest/email`, `/api/ingest/test-email`, `/api/ingest/cloud`, `/api/incoming`, `/api/watch/config|start|stop`, `/api/schedules`, `/api/queue`, `/api/queue/<id>/cancel|retry`
- **Konektori i integracije:** `/api/connectors`, `/api/connectors/fetch|write`, `/api/webhooks`, `/api/webhooks/deliveries`, `/api/extension/token`, `/api/v1/extension/*`, `/api/integrations/google/oauth/start|callback|status|disconnect`
- **Operacije:** `/api/health`, `/api/metrics`, `/api/telemetry`, `/api/maintenance/timeout-sweep`, `/api/backup`, `/api/backups`, `/api/restore`, `/api/search`, `/api/dashboard`, `/api/recipes`
- **Demonstracija i dodaci:** `/demo/target-form`, `/api/demo/form-state`, `/api/demo/reset`, `/extension/<file>`, `/extension-firefox/<file>`

---

## 10. Provjereno i ograničenja

**Provjereno u razvoju:** 268 test (uključuje prekid prije/i tijekom upisa, prekid ekstenzijskog posla, timeout, watchdog, queue cancel/retry, undo ugovore, webhookove na istoj bazi kao aplikacija i izbor trajnog Fernet ključa umjesto procesnog DPAPI-ja), ID provjere za UI i obje ekstenzije, sintaksa svih JS datoteka, `py_compile`, AI ugovor s ugrađenim `DocumentAI` (100 % kvaliteta na testnom uzorku), UI E2E u stvarnom pregledniku bez konzolnih grešaka (upload → AI mapiranje → tamni prikaz/HR-EN → nadzorna ploča → paste → uređivač pravila → recepti → drag/klik mapiranje → odobrenje → suhi pokretanje → upis 5/5 → audit → izvještaj), HMAC i tenant izolacija, Google OAuth/PKCE tok s lažnim token endpointom, Desktop Agent testovi (19), validacija (9), sigurnost (23+), ingest (5), AI proširenja (8), napredne značajke (8).

**Ograničenja okruženja u kojem je razvoj završen:**

- Nema besplatnog neuralnog API ključa ni lokalnog Ollame → Gemini/OpenRouter/Groq adapteri su strukturalno provjereni (fallback na DocumentAI), ali nisu pozvani uživo.
- Google OAuth tok je provjeren s lažnim token endpointom i PKCE/state provjerama; stvarni Google consent ekran i refresh token nisu isprobani bez pravog OAuth klijenta.
- Prijava je sada zadano uključena → za stari demo tok bez prijave pokreni s `UI_AUTH_ENABLED=0`; u produkciji ostavi `1` i postavi `UI_SECRET_KEY`, `UI_INCOMING_SECRET`, `UI_STRICT_SECURITY=1`.
- Nema Node.js, Docker ni Chrome/Firefox binarnih datoteka → Playwright spec, Docker build i stvarno izvođenje ekstenzija nisu pokrenuti ovdje; CI korake preskaču ako alati nisu dostupni.
- Nema stvarne Windows ERP aplikacije s UI Automation kontrolama → Desktop Agent je testiran s lažnim agentom, ne s pravim prozorom; `/ocr` namjerno vraća 501.
- Waitress, Alembic i SQLAlchemy nisu globalno instalirani → `python wsgi.py` koristi Flask fallback dok se ne instalira `requirements.txt`.
- Webhook pretplate i isporuke sada koriste istu bazu kao aplikacija (`DATABASE_URL`); `UI_WEBHOOK_DB` i dalje prisiljava zasebnu SQLite datoteku za legacy/test izolaciju. Kad postoji `UI_SECRET_KEY` ili `data/.secret_key`, tajne se enkriptiraju Fernetom i preživljavaju restart; DPAPI se koristi samo bez trajnog ključa (ili eksplicitno preko `UI_SECRET_BACKEND=dpapi`).
- Obnova baze zahtijeva zaustavljanje Flask poslužitelja i radnika; za postojeće baze preferiraj `alembic stamp head`.
- Audit lanac je verzije 3; `rehash_audit_chain()` popravlja lanac nakon usporednih upisa.
- Projekt nije u git repozitoriju — sve promjene su nekomenitirane i nepushene.
- Skills dostupni samo uz prijavu nisu instalirani: `code-reviewer`, `codex-grade-coding`, `truth-first`, `security-first`, `lobster-debugging`, `java-best-practice-checker`, `env-doctor`, `pr-description-writer`, `skill-security-vendor-pack`, `git-commit-writer`.
