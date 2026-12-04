# Third-party notices / obavijesti o licencama

Universal Importer je samostalni projekt. U nastavku su navedeni projekti koji su **pregledani** kao referenca i/licenca pod kojima su dostupni. U naš izvorni kod **nije kopiran izvorni kod** nijednog od njih; dodani su samo originalni scaffoldi kompatibilni s njihovim licencama.

## MIT

- **shadcn/ui** — Copyright (c) 2023 shadcn. https://github.com/shadcn-ui/ui
- **Flowbite** — Copyright (c) 2023 Bergside Inc. https://github.com/themesberg/flowbite
- **daisyUI** — Copyright (c) 2020 Pouya Saadeghi. https://github.com/saadeghi/daisyui
- **enrichable** — Copyright (c) 2026 Enrichable contributors. https://github.com/context-dot-dev/enrichable
- **PandaETL** — Copyright (c) 2024 Sinaptik GmbH; kod izvan `ee/` pod MIT Expat licencom. https://github.com/sinaptik-ai/panda-etl

> MIT dozvoljava korištenje, kopiranje i izmjenu uz zadržavanje copyright i license obavijesti. Ako ikad uključimo konkretan MIT kod, njegova se obavijest dodaje u ovu datoteku.

## Apache-2.0

- **Robot Framework** — Copyright 2008–2026 Robot Framework Foundation. https://github.com/robotframework/robotframework
- **TagUI** — Copyright (c) AI Singapore. https://github.com/aisingapore/TagUI
- **Playwright** — Copyright (c) Microsoft Corporation. https://github.com/microsoft/playwright
- **Mage AI** — Copyright 2022 Mage Technologies, Inc. https://github.com/mage-ai/mage-ai

> Apache-2.0 zahtijeva zadržavanje obavijesti, LICENSE i eventualnog NOTICE datoteke, te jasno označavanje izmijenjenih datoteka. Dodani `tests/e2e/playwright/extension.spec.js` i `tests/acceptance/importer.robot` su **originalni kod**, napisan za naš ugovor, pa ne nose tuđi copyright.

## Biblioteke koje se stvarno koriste u runtimeu

- **reportlab** — BSD-3-Clause, Copyright (c) 2000–2025 ReportLab Inc. https://github.com/reportlab/reportlab — formatirani PDF izvoz u `services/export_formats.py`.
- **pypdf** — BSD-3-Clause. https://github.com/py-pdf/pypdf — čitanje PDF-a u `services/pdf_import.py`.
- **openpyxl** — MIT. https://bitbucket.org/openpyxl/openpyxl — čitanje i izvoz XLSX datoteka.
- **pdfplumber** — MIT. https://github.com/jsvine/pdfplumber — čitanje PDF tablica s rubovima (`pdfminer.six` je MIT, `pypdfium2` je BSD-3-Clause/Apache-2.0, `defusedxml` je PSFL).

ODS se piše izravno kroz `zipfile` i XML iz standardne biblioteke. **odfpy** (`eea/odfpy`, GPL-2.0) namjerno nije dodan jer bi njegova licenca obvezivala na objavu cijelog servera pod GPL-om.

## Licence koje onemogućuju uključivanje u naš projekt

- **Automa** — AGPL-3.0 izvan `business/`, Automa Commercial License unutar `business/`. AGPL bi zahtijevao da cijeli naš server bude AGPL; `business/` je komercijalni kod.
- **Airbyte** — Elastic License 2.0 za konektore, MIT samo za protokol. ELv2 zabranjuje prodaju proizvoda koji izlaže Airbyte UI/API.
- **n8n** — Sustainable Use License (fair-code) i Enterprise License za `.ee.` datoteke. Licenca ograničava korištenje koda za izradu konkurentskog proizvoda.
- **databridge-d365** — GNU AGPL-3.0.
- **AI-Data-Utilities** — samo README s popisom alata, bez izvornog koda i bez licence.

Iz tog razloga njihov izvorni kod nije kopiran u ovaj projekt. Umjesto toga, zadržani su samo opisi, odluke i clean-room templatei (`docs/OPEN_SOURCE_COMPARISON.md`, `docs/OPEN_SOURCE_CATALOG.md`, `docs/CONNECTOR_TEMPLATES.md`).
