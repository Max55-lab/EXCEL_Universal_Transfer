# HTTP load probe

`load_test.py` is a dependency-free (standard library only) probe for the
three hottest API paths. It generates a large CSV in memory and, from several
threads, exercises:

- `POST /api/upload/stream` — multipart upload of the generated CSV
- `GET /api/jobs/<id>` — job/row polling after each upload
- `GET /api/queue` — queue listing
- optionally `POST /api/queue` with a `noop` item (`--enqueue`)

It prints samples, error rate, HTTP 429 count and p50/p95/average/min/max
latency per endpoint and overall. It does **not** import pytest and does not
write any data files.

## Usage

```bash
# Show all options (no app needed)
python tests/load/load_test.py --help

# Start the app in another terminal first: python app.py
python tests/load/load_test.py --ui-url http://127.0.0.1:5000 --rows 100000 --concurrency 4
```

`UI_URL` is used as the base URL when `--ui-url` is omitted:

```bash
# Linux / macOS
UI_URL=http://127.0.0.1:5000 python tests/load/load_test.py --rows 50000 --concurrency 8

# Windows PowerShell
$env:UI_URL = "http://127.0.0.1:5000"
python tests/load/load_test.py --rows 50000 --concurrency 8
```

Common options:

| Option | Default | Meaning |
|---|---|---|
| `--ui-url` | `$UI_URL` or `http://127.0.0.1:5000` | Base URL of the running app |
| `--rows` | `100000` | Data rows per generated CSV upload |
| `--concurrency` | `4` | Worker threads released together |
| `--iterations` | `1` | Uploads per worker |
| `--polls` | `3` | `GET /api/jobs/<id>` calls per upload |
| `--batch-size` | `1000` | Streaming parser batch size |
| `--timeout` | `120` | Per-request timeout in seconds |
| `--enqueue` | off | Also POST a `noop` item to `/api/queue` |

Example output shape:

```
=== Load test results ===
endpoint                      n  errors    err%   429        p50        p95        avg      min      max
----------------------------------------------------------------------------------------------------------
ALL                          24       0    0.0%     0    120.4ms    910.2ms    310.7ms   18.1ms  905.4ms
POST /api/upload/stream       4       0    0.0%     0    810.3ms    910.2ms    850.1ms  700.2ms  910.2ms
GET /api/jobs/{id}           12       0    0.0%     0    110.2ms    210.5ms    130.4ms   18.1ms  210.5ms
GET /api/queue                8       0    0.0%     0     90.1ms    150.7ms    100.8ms   22.4ms  150.7ms
```

## Caveats

- The app rate-limits `POST` API calls to 120 requests per client IP per path
  per 60 seconds. Responses with status 429 are counted as errors and shown in
  the dedicated `429` column. Reduce `--concurrency`/`--iterations`, or raise
  the limit in `app.py` for a dedicated benchmark environment.
- Flask's `MAX_CONTENT_LENGTH` is 20 MB. The default 100k-row CSV is roughly
  3–4 MB; much larger `--rows` values will be rejected with HTTP 413 unless
  that limit is changed.
- Uploads create real jobs in the configured SQLite/Postgres database. Use a
  disposable database (or a separate app instance) for repeated runs.
- If `UI_AUTH_ENABLED=1`, this probe must be pointed at an instance where the
  required session/CSRF cookies are available; the default local setup has
  auth disabled.
- Each worker reuses one multipart body, so boundary strings are identical
  across requests; that is valid because each HTTP request is independent.
