# Katalog navedenih GitHub projekata — ponovna provjera

Provjera ponovljena 2026-12-01.Za svaki repozitorij dohvaćeni su GitHub API metapodaci (licenca, broj zvjezdica, zadnji push, veličina) i provjerena je **točna oznaka releasea** koju si naveo.`NOASSERTION` znači da GitHub ne prepoznaje standardnu SPDX licencu — licencu treba čitati iz samog `LICENSE` datoteke (vidi donju tablicu)..

| # | Repozitorij | Navedeni release | Status releasea | Licenca (stvarna) | Zadnji push | Stars | Odluka za naš projekt |
|---|---|---|---|---|---|---|---|
| 1 | AutomaApp/automa | v1.29.12 | ✅ 2025-08-11 | AGPL (izvan `business/`) / Automa Commercial | 2026-03-02 | 21.730 | Ne kopiramo; ideje o workflow engineu već imamo u job queue + audit |
| 2 | airbytehq/airbyte | v2.0.0 | ✅ 2025-10-15 | ELv2 (MIT samo protokol) | 2026-12-01 | 22.465 | Ne kopiramo; ELv2 + 712 MB koda, drugačija arhitektura |
| 3 | n8n-io/n8n | n8n@2.49.9 | ✅ 2026-11-30 | Sustainable Use / Enterprise (`.ee.`) | 2026-12-01 | 212.704 | Ne kopiramo; licenca ograničava konkurentsku upotrebu |
| 4 | shadcn-ui/ui | shadcn@4.23.1 | ✅ 2026-11-25 | MIT | 2026-11-30 | 129.622 | Referenca za UI ako pređemo na React |
| 5 | themesberg/flowbite | — | repo aktivan | MIT | 2026-06-27 | 9.405 | Referenca, ne kopiramo (Tailwind build) |
| 6 | saadeghi/daisyui | — | repo aktivan | MIT | 2026-11-26 | 43.060 | Referenca, ne kopiramo (Tailwind plugin) |
| 7 | robotframework/robotframework | v7.5.1 | ✅ 2026-11-02 | Apache-2.0 | 2026-11-18 | 12.002 | **Dodan** acceptance test scaffold (`tests/acceptance/importer.robot`) |
| 8 | aisingapore/TagUI | v7.0.0 | ✅ 2026-11-08 | Apache-2.0 | 2026-11-08 | 6.350 | Ideje za flow; runtime zahtijeva Node/PhantomJS — nije dodan |
| 9 | microsoft/playwright | v1.65.1 | ✅ 2026-11-13 | Apache-2.0 | 2026-12-01 | 101.477 | **Dodan** E2E spec (`tests/e2e/playwright/extension.spec.js`) |
| 10 | mage-ai/mage-ai | 0.9.81 | ✅ 2026-11-18 | Apache-2.0 | 2026-11-20 | 8.850 | Ne kopiramo; 250 MB pipeline server, drugačiji runtime |
| 11 | danielrosehill/AI-Data-Utilities | — | samo README | bez licence (6 KB popis linkova) | 2026-04-23 | 2 | Nema izvornog koda za dodati |
| 12 | context-dot-dev/enrichable | — | repo aktivan | MIT | 2026-11-24 | 317 | Ne kopiramo; Next.js/TS stack |
| 13 | sinaptik-ai/panda-etl | v0.3.3 | ✅ 2024-10-29 | MIT (izvan `ee/`) | 2025-02-20 | 316 | Ideje za parsere već pokrivene našim servisima |
| 14 | YashPatel45/databridge-d365 | — | repo aktivan | AGPL-3.0 | 2026-04-12 | 1 | Ne kopiramo; clean-room D365 template u `docs/CONNECTOR_TEMPLATES.md` |

Napomena: u popisu si dva puta naveo Automa, n8n i Airbyte — duplikati su ovdje objedinjeni.

## Što je konkretno dodano u projekt

- `docs/OPEN_SOURCE_CATALOG.md` — ovaj dokument.
- `docs/THIRD_PARTY_NOTICES.md` — obavijesti o licencama i atribucija.
- `docs/CONNECTOR_TEMPLATES.md` — clean-room REST template za Dynamics 365 i druge ciljeve (bez AGPL koda).
- `tests/e2e/playwright/extension.spec.js` — Playwright E2E spec za approval-gated protokol ekstenzije (Apache-2.0 kompatibilan, originalni kod).
- `tests/acceptance/importer.robot` — Robot Framework acceptance scenariji za naš JSON ugovor (Apache-2.0 kompatibilan, originalni kod).

Ovi testovi su **scaffold**: pokreću se tek kad je installed odgovarajući runtime (Node za Playwright, `robot` za Robot Framework). U ovom okruženju Node nije dostupan, pa su samo dodani u repozitorij i statički provjereni.
