# Browser E2E tests (Playwright)

`importer.spec.js` drives the real UI in Chromium through the full flow:
load the built-in sample, run AI mapping, review/approve rows, dry-run,
execute, open the full report in a new tab, and verify the audit chain.

## One-time setup

Node.js is **not** required to run the Flask app or pytest, only to run these
browser tests. From the repository root:

```bash
npm init -y
npm install --save-dev @playwright/test
npx playwright install chromium
```

On a fresh Linux CI image you may also need `npx playwright install-deps chromium`.

## Run

Start the app first, in another terminal:

```bash
python app.py
# or: docker compose up --build
```

The default target is `http://127.0.0.1:5000`. Override it with `UI_URL`:

```bash
# Linux / macOS
UI_URL=http://127.0.0.1:5000 npx playwright test --config tests/e2e/playwright.config.js

# Windows PowerShell
$env:UI_URL = "http://127.0.0.1:5000"
npx playwright test --config tests/e2e/playwright.config.js
```

Useful variants:

```bash
npx playwright test --config tests/e2e/playwright.config.js --headed
npx playwright show-report tests/e2e/playwright-report
```

## Failure artifacts

The config enables `screenshot: 'only-on-failure'`, plus traces and video on
failure. Screenshots/traces/videos are written under
`tests/e2e/test-results/`, and the HTML report under
`tests/e2e/playwright-report/` (both are local-only outputs).

## Assumptions / selectors that may need adjustment

- The spec clicks `#btnSample`, `#btnAnalyze`, `#btnApproveAll`,
  `#btnGoExecute`, `#btnDryRun`, `#btnExecute`, `#btnVerifyAudit` and
  `#btnFullReport`, using the IDs in `templates/index.html`. If those IDs or
  the step structure change, update the spec accordingly.
- It expects the default seeded demo target (`driver=demo_form`) and a
  template to exist; the job ID is parsed from `#footerJob` (`posao #N`).
- Execution status is expected to become `completed` (true for `demo_form`).
  A `browser_extension`, `google_sheets` or `desktop_agent` target can stay in
  `running`/`awaiting_extension` state, so the status assertion would need to
  change for those drivers.
- Auth is now ON by default. This spec assumes a local demo started with
  `UI_AUTH_ENABLED=0`; otherwise add a login step (`#btnLogin`) using the
  credentials printed on first startup or set via `UI_ADMIN_USER` /
  `UI_ADMIN_PASSWORD`.
- Row-language assertions (`Odobreno`, the Croatian report heading) depend on
  the current UI locale. If the UI is translated, adjust the expected text.
- The report link has `target="_blank"`; the test captures it as a browser
  popup rather than navigating the original page.
