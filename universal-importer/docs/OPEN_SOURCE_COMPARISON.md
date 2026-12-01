# Usporedba Universal Importera s navedenim open-source projektima

Datum: 2026-12-01. Repozitoriji su skinuti u privremeni direktorij (`%TEMP%\opencode\compare-repos`) i pregledani: licence, struktura izvornog koda i ključni moduli. Za velike projekte (Airbyte, n8n, Mage) korišteni su službeni LICENSE/docs jer kloniranje cijele povijesti nije razumno.

## 1. Važno: licenca prije kopiranja

Tražio si da "cijeli source kod" navedenih projekata kopiram u naš projekt. To **ne mogu učiniti** za većinu njih — ne iz tehničke lijenosti, nego zato što bi to bilo kršenje licenci i uništilo naš projekt:

| Projekt | Licenca | Smije li se cijeli kod kopirati u naš projekt? |
| --- | --- | --- |
| Automa | AGPL izvan `business/`, Automa Commercial License unutar `business/` | **Ne.** AGPL bi cijeli naš server morao ostati AGPL, a `business/` je komercijalni kod. |
| Airbyte | ELv2 (konektori), MIT samo protokol | **Ne.** ELv2 zabranjuje prodaju proizvoda koji izlaže Airbyte UI/API. |
| n8n | Sustainable Use License (fair-code), Enterprise za `.ee.` | **Ne.** Licenca izričito ograničava korištenje koda za izradu konkurentskog proizvoda. |
| databridge-d365 | AGPL-3.0 | **Ne.** Isto AGPL pravilo kao kod Autome. |
| AI-Data-Utilities | samo README popis alata, bez koda | Nema što kopirati. |
| PandaETL | MIT izvan `ee/` | Da, uz zadržavanje copyright obavijesti. |
| enrichable | MIT | Da, uz obavijest. |
| shadcn/ui, Flowbite, daisyUI | MIT | Da, uz obavijest. |
| Robot Framework, TagUI, Playwright, Mage AI | Apache-2.0 | Da, uz obavijest i NOTICE. |

Osim licence, tu je i **tehnička stvarnost**: Airbyte, n8n, Mage i Playwright su cijele aplikacije s milijunima linija koda, vlastitim runtimeom (Node/TypeScript/Go/Python), bazama, queue sustavima i frontendom. "Umetnuti cijeli kod" u našu Flask aplikaciju ne bi radilo — to nisu biblioteke koje se uvoze, nego alternativni proizvodi s potpuno drugačijom arhitekturom.

## 2. Što je u tim projektima stvarno bolje od našeg koda

### Automa (browser automation, AGPL)
**Bolje:** visoko razvijen visual workflow engine (`src/workflowEngine/`), blokovima vođeno izvršavanje, sustav dodataka i marketplace, scheduling, `WorkflowState`/`WorkflowLogger` s bogatim logovanjem.
**Naše je bolje:** sigurnosni model — odobreni redak prije upisa, backend-validirani batch, fail-closed ambiguous mapping, server-side tajne, tenant izolacija i audit log. Automa je "pokreni što korisnik nacrta", mi smo "upiši samo odobreno".
**Odluka:** ne kopiramo (AGPL). Ideje o boljem `WorkflowState` već imamo u `services/job_queue.py` + `audit_logs`.

### Airbyte (ELT, ELv2)
**Bolje:** ogroman katalog konektora, deklarativni manifesti, normalizacija, incremental sync i check/read/write razdvajanje.
**Naše je bolje:** domain-agnostički ulaz (PDF/Excel/CSV/email/web) s AI mapiranjem, jedan JSON ugovor za sve kanale (API/webhook/extension/Sheets/desktop), ugrađena autentikacija, MFA, tenant izolacija i undo ugovori.
**Odluka:** ne kopiramo (ELv2 + pogrešna arhitektura). Već imamo generički `services/integration_connectors.py`.

### n8n (workflow automation, Sustainable Use)
**Bolje:** 400+ integracija, vizualni editor, triggeri, retry politike i bogato upravljanje izvršavanjem.
**Naše je bolje:** sigurnost po zadanom (`UI_AUTH_ENABLED=1`), eksplicitni approval gate, prompt contract, SSRF/no-redirect zaštita i lokalni demo bez tajni.
**Odluka:** ne kopiramo (licenca izričito ograničava konkurentsku upotrebu).

### shadcn/ui, Flowbite, daisyUI (MIT UI biblioteke)
**Bolje:** profesionalni, pristupačni komponentni sustavi, Tailwind integracija, tokeni za teme.
**Naše je bolje:** naš UI je već samodostatan (vanilla CSS/JS), bez Node build koraka, radi iz Flask šablona i ima hrvatski jezik + business logiku u istom toku.
**Odluka:** ne kopiramo cijele knjižnice — zahtijevale bi Tailwind/React build i potpuni rewrite UI-ja. Ako ikad pređemo na React, shadcn/ui (MIT) je najbolji izbor.

### Robot Framework / TagUI / Playwright (Apache-2.0)
**Bolje:** zreli browser-test i RPA alati (keyword driven, selector strategije, screenshot, trace, retry).
**Naše je bolje:** integrirani approval i undo u stvarni import, ne samo testiranje.
**Odluka:** korisno kao **opcionalni dev alat za E2E testove**, ne kao dio runtime koda. U ovom okruženju nema Node-a pa ih ne mogu pokrenuti. Ako se node instalira, Playwright je najbolji izbor za E2E test naše ekstenzije.

### PandaETL (MIT)
**Bolje:** čista dekompozicija `backend/app/processing/` za PDF/email/web/audio, plus vektorska baza i "chat with documents".
**Naše je bolje:** AI mapiranje u tablični ugovor, validacija, dedupe, dry-run i transporti do cilja — PandaETL staje na ekstrakciji.
**Odluka:** vrijedno proučiti, ali naši `pdf_import.py`, `email_ingest.py`, `document_ai.py` i `cloud_ingest.py` već pokrivaju isti opseg. Ne kopiramo.

### enrichable (MIT)
**Bolje:** Next.js data-enrichment UI s eksplicitnim koracima obogaćivanja.
**Naše je bolje:** server-side tajne, audit i višekanalni unos.
**Odluka:** nije kompatibilan stack (Next.js/TS), ne kopiramo.

### Mage AI (Apache-2.0)
**Bolje:** orkestracija data pipeline-a, DAG-ovi, SQL notebooks, scheduling.
**Naše je bolje:** fokus na siguran uvoz u ERP/API iz tablice, ne na općeniti data pipeline.
**Odluka:** ne kopiramo — prevelik i drugačiji runtime.

### databridge-d365 (AGPL)
**Bolje:** konkretan Dynamics 365 konektor s observer patternom (`observers/audit_observer.py`, `email_observer.py`).
**Naše je bolje:** neovisnost o jednom ERP-u.
**Odluka:** ne kopiramo (AGPL). Ako zatreba D365, napisat ćemo clean-room konektor na našem generičkom HTTP okviru.

## 3. Zaključak

**Nijedan od navedenih projekata nije "cijeli bolji" za naš use case.** Oni su bolji u uskim područjima (workflow editor, katalog konektora, UI komponente, browser testovi), ali su slabiji ili neprimjenjivi u onome što je za nas kritično: odobreni upis, fail-closed sigurnost, server-side tajne, audit i jedan ugovor za sve kanale.

**Isplati se testirati/posuditi ideje, ne kod:**
1. Playwright (Apache-2.0) za E2E testove ekstenzije — tek kad Node bude dostupan.
2. PandaETL (MIT) kao referenca za daljnje parserе — već imamo ekvivalent.
3. shadcn/ui (MIT) samo ako ikad pređemo na React frontend.

## 4. Što sam u međuvremenu stvarno implementirao u naš kod

- API `duplicate_strategy` (create/update/skip) + lookup/create/update/skip u `_write_to_api`, fail-closed na ambiguous match.
- No-redirect + DNS/private-IP provjera u `_write_to_api`, webhook testovima, undo i `integration_connectors.py`.
- Method-aware idempotency ključ (`_scoped_idempotency_key`).
- `retry-failed` sada zahtijeva ponovno odobrenje (V4.3 invarijanta), uz audit i cancel queue.
- Ekstenzija dobiva samo `approved` retke; rezultat prihvaćamo samo za aktivni batch.
- UI polja za API duplicate strategiju/lookup/update u `templates/index.html` i `static/app.js`.
- Novi testovi: `test_retry_failed_requires_reapproval_and_cancels_queue`, `test_extension_batch_contains_only_approved_rows`, `test_api_skip_strategy_avoids_second_write`, `test_api_ambiguous_lookup_fails_closed`.

Provjera: `python -m py_compile ...` OK; `pytest tests/test_ported_reliability.py tests/test_job_control.py tests/test_queue_stream.py -q` → **27 passed**.
