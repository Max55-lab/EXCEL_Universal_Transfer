# `uimport` CLI

Tiny stdlib-only client for a running Universal Importer instance. It uses
`urllib.request` (no `requests` dependency) and prints one JSON document per
invocation.

## Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `UI_URL` | Base URL of the app | `http://127.0.0.1:5000` |
| `UI_TOKEN` | `ui_session` cookie value when auth is enabled | unset |
| `ui_csrf` | CSRF token, sent as `X-CSRF-Token` header and `ui_csrf` cookie | unset |

`--url` overrides `UI_URL` for a single command. When `UI_AUTH_ENABLED=1`,
obtain the session cookie via `/api/login` and a CSRF token via `/api/csrf`,
then export both variables:

```powershell
$env:UI_TOKEN = "<ui_session cookie value>"
$env:ui_csrf = "<csrf_token from /api/csrf>"
python cli/uimport.py health
```

## Commands

```text
python cli/uimport.py health
python cli/uimport.py upload data.xlsx --target 1 --sheet Sheet1
python cli/uimport.py upload rows.csv --target 2 --dedupe-key '["Artikl"]' --dry-run
python cli/uimport.py analyze 42
python cli/uimport.py execute 42
python cli/uimport.py status 42
python cli/uimport.py report 42
python cli/uimport.py queue source --payload '{"kind":"rest","config":{"url":"https://api.example.test/rows"}}'
python cli/uimport.py queue noop --payload '{}'
python cli/uimport.py backup
```

* `upload` posts real multipart form data to `/api/upload`.
* `report` prefers `/api/report/<job>` if the app exposes it; otherwise it
  composes a JSON report from `/api/jobs/<job>` (no HTML scraping).
* `backup` prefers `/api/backup` if present; otherwise it assembles a JSON
  snapshot from `/api/config`, `/api/jobs` and `/api/queue`.
* Errors are JSON too: `{"error": "...", "status": 404}` and a non-zero exit
  code. Cookies and tokens are never echoed back.

## Connecting the CLI to new connectors

`queue source --payload` works once a `source` handler is registered in
`app._queue_handlers()` (see the integration notes supplied with
`services/integration_connectors.py`). The payload format is:

```json
{"kind": "sharepoint|onedrive|sftp|rest|s3_event", "config": { ... },
 "filename": "rows.csv", "target_id": 1, "template_id": 1}
```

Secrets in that payload (tokens, passwords) are handled by the server; they
should not be placed in shell history. Prefer storing connector config in an
encrypted target and referencing its id from the queued payload.
