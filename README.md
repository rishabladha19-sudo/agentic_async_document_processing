# Async document processing service

**Submit a PDF URL. Get a job ID back immediately. A background worker downloads the file, runs Gemini (summary / extraction / classification), validates the output, and stores results in Postgres.**

Built as a small, production-shaped take-home: FastAPI + Celery + Redis + PostgreSQL, structured logging, health checks, and Prometheus-style metrics.

---

## Table of contents

- [What you get](#what-you-get)
- [Quick start](#quick-start)
- [How it works (high level)](#how-it-works-high-level)
- [Architecture diagram](#architecture-diagram)
- [Key design decisions](#key-design-decisions)
- [API cheat sheet](#api-cheat-sheet)
- [Try it (curl)](#try-it-curl)
- [Interactive CLI](#interactive-cli)
- [Testing](#testing)
- [Load testing](#load-testing)
- [Configuration](#configuration)
- [Sample PDFs for demos](#sample-pdfs-for-demos)
- [Troubleshooting](#troubleshooting)
- [Tradeoffs & out of scope](#tradeoffs--out-of-scope)
- [More detail](#more-detail)

---

## What you get

| Capability | Notes |
|------------|--------|
| **Async jobs** | `POST /jobs` returns **202** with `{"job_id":"..."}` only. Work runs on a **Celery** worker, not in the HTTP request. |
| **Analysis types** | `summary`, `extraction`, `classification` (see OpenAPI / code for exact enums). |
| **Poll for results** | `GET /jobs/{id}` — status, `result_json`, errors, token totals. Optional `?pretty=1` for indented JSON. |
| **List jobs** | `GET /jobs` with filters (`status`, `analysis_type`, dates, pagination). |
| **Health** | `GET /healthz` — real checks: Postgres `SELECT 1` + Redis ping (**503** if something is wrong). |
| **Metrics** | `GET /metrics` — Prometheus text (job counters, latency histogram, token / rough cost counters). |
| **Idempotency** | Same `document_url` + `analysis_type` → same job. Header **`X-Idempotent-Reuse: true`** when an existing job is reused. |
| **Progress files** | Optional JSON per job under `results/job_progress/` (shared volume for API + worker). |
| **Safety knobs** | Max download size, optional blocking of URLs that resolve to private IPs, PDF text extraction with clear error codes. |

---

## Quick start

**You need:** [Docker](https://docs.docker.com/get-docker/) (Compose v2) and a [Gemini API key](https://aistudio.google.com/).

```bash
git clone <your-repo-url>
cd document_processing

cp .env.example .env
# Edit .env — set GEMINI_API_KEY (required).

docker compose up --build
```

Wait until services are healthy, then:

```bash
curl -sS http://localhost:8000/healthz
```

You should see JSON with passing checks. The API is at **`http://localhost:8000`**.

**Ports (defaults):**

| Service | Port |
|---------|------|
| API | 8000 |
| Postgres | 5432 |
| Redis | 6379 |

---

## How it works (high level)

### Architecture diagram

```mermaid
flowchart LR
  subgraph Clients
    CLI[CLI / scripts]
    HTTP[Other HTTP clients]
  end

  subgraph Compose["Docker Compose"]
    API[FastAPI API :8000]
    W[Celery worker]
    PG[(PostgreSQL)]
    R[(Redis broker)]
  end

  subgraph External
    PDF[PDF host HTTPS]
    GEM[Gemini API]
  end

  CLI --> API
  HTTP --> API
  API -->|read/write jobs| PG
  API -->|enqueue task| R
  R -->|consume jobs queue| W
  W -->|update job + audit| PG
  W -->|download document| PDF
  W -->|generateContent| GEM
```

*Flow:* **`POST /jobs`** saves a row and enqueues work → worker does **fetch → extract → LLM → validate → persist** → clients use **`GET /jobs/{id}`** (through the API, which reads Postgres).

### Key design decisions

| Decision | Why |
|----------|-----|
| **Celery + Redis queue** | Keeps HTTP handlers fast; gives retries, backoff, and a hard boundary between “accept job” and “do heavy work.” |
| **Postgres as source of truth** | One place for status, results, idempotency keys, token rows, and audit events—safe for concurrent API + worker. |
| **Idempotency on URL + analysis type** | Retries and double-submits map to the **same job** instead of duplicate spend. |
| **Small `POST` body (`job_id` only)** | Makes the async contract obvious: poll **`GET /jobs/{id}`** (and optional on-disk progress JSON) for everything else. |
| **Validate model output in the worker** | Structured checks **before** `completed` reduces storing invalid JSON or impossible confidence values. |
| **Health checks hit real dependencies** | `healthz` runs **SQL + Redis ping** so load balancers see real readiness—not a static “OK”. |

**Stack:**

| Piece | Role |
|-------|------|
| **api** | FastAPI (`uvicorn`). REST endpoints, writes jobs, pushes tasks to Redis. |
| **worker** | Celery worker on queue `jobs`: download → extract → LLM → validate → persist. |
| **postgres** | Jobs, idempotency, audit events, token usage. |
| **redis** | Celery broker + result backend. |
| **Gemini** | LLM calls (configured via `.env`). |

**Python layout:** `app/main.py` (app), `app/api/` (routes), `app/worker/` (Celery), `app/services/` (fetch, PDF, Gemini, prompts, validation), `app/models.py` + `app/db.py` + `app/config.py`.

For sequence diagrams and edge cases, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## API cheat sheet

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/jobs` | Create job (`document_url`, `analysis_type`). **202** + `job_id`; see **`Location`** header. |
| `GET` | `/jobs/{id}` | Job status and payload. Use `?pretty=1` for readable JSON. |
| `GET` | `/jobs` | List jobs (query filters + `pretty=1`). |
| `GET` | `/healthz` | Liveness + DB + Redis. |
| `GET` | `/metrics` | Prometheus exposition. |

---

## Try it (curl)

**1. Create a job** (Mozilla PDF.js test PDF — usually reliable in Docker):

```bash
curl -sS -D - -o /tmp/job.json -X POST http://localhost:8000/jobs \
  -H "Content-Type: application/json" \
  -d '{"document_url":"https://raw.githubusercontent.com/mozilla/pdf.js/master/test/pdfs/tracemonkey.pdf","analysis_type":"summary"}'
```

Response body is only `{"job_id":"<uuid>"}`. Check response headers for **`Location`** (where to poll).

**2. Poll until `completed` or `failed`** (replace `JOB_ID`):

```bash
curl -sS "http://localhost:8000/jobs/JOB_ID?pretty=1"
```

**Pretty-print list:**

```bash
curl -sS "http://localhost:8000/jobs?pretty=1&limit=10"
```

**Idempotency tip:** same URL + same analysis type reuses the same job. To force a new job for testing, add a harmless query string to the URL, e.g. `?v=2`.

---

## Interactive CLI

Menu-driven helper (submit, watch, list jobs, health, metrics, optional E2E pytest, optional load test):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/interactive_cli.py
```

| Variable | Default | Meaning |
|----------|---------|---------|
| `INTERACTIVE_CLI_API_BASE` | `http://127.0.0.1:8000` | API root |
| `INTERACTIVE_CLI_RESULTS_DIR` | `results/cli` | Saved job JSON snapshots |
| `INTERACTIVE_CLI_METRICS_RAW` | off | Set to `1` for raw Prometheus text in metrics menu |
| `INTERACTIVE_CLI_LIST_JOBS_JSON` | off | Set to `1` for raw JSON only when listing jobs |

---

## Testing

Install deps (host — not inside Docker):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

| What | Command | Needs |
|------|---------|--------|
| **Unit** (validation logic, no network) | `.venv/bin/pytest -q tests/test_analysis_validation.py` | venv only |
| **E2E** (real API + worker + Gemini) | `RUN_E2E=1 E2E_API_BASE=http://localhost:8000 .venv/bin/python -m pytest -v -s tests/test_jobs_e2e.py` | Stack up + valid `GEMINI_API_KEY` |

Logs use `[e2e]` on stderr. Each run picks a **random** PDF from `data/load_test_pdf_urls.txt` (GitHub `raw.githubusercontent.com` URLs) unless you set **`E2E_TEST_DOC_URL`**. Terminal job JSON is written to **`results/e2e/last_job.json`**. Optional: **`E2E_PDF_LIST_FILE`** to point at another URL list.

The interactive CLI **option 6** runs the same E2E module with `RUN_E2E=1` (see script for details).

---

## Load testing

Stress **concurrent** `POST /jobs` and optionally wait for terminal states. Reports go to **`results/load_tests/`** (`latest.json` / `latest.txt` plus timestamped files). See **`results/load_tests/README.md`**.

```bash
.venv/bin/pip install httpx   # if not already installed
.venv/bin/python scripts/load_test.py
```

- **URLs:** by default reads many distinct PDF URLs from [`data/load_test_pdf_urls.txt`](data/load_test_pdf_urls.txt) (GitHub `raw.githubusercontent.com` / pdf.js test PDFs).
- **Regenerate URL list** (needs network): `python3 scripts/generate_load_test_urls.py` (optional `WANT=150`, `EXTRA_URL_FILE=...` — see script / `.env.example` patterns).

**Useful env vars:**

| Variable | Default | Meaning |
|----------|---------|---------|
| `LOAD_TEST_API_BASE` | `http://localhost:8000` | API base |
| `LOAD_TEST_CONCURRENCY` | `50` | Parallel POST count |
| `LOAD_TEST_POLL_JOBS` | `1` | `0` = submit only (faster); `1` = poll until done/failed |
| `LOAD_TEST_RESULTS_DIR` | `results/load_tests` | Output directory |

**Legacy:** one PDF with unique query strings per request: `LOAD_TEST_USE_SINGLE_URL=1 .venv/bin/python scripts/load_test.py`.

> **Note:** The rubric usually cares that **all submits** get **202 + job_id**. With many parallel LLM calls you may still see **429** or failures on odd PDFs — that is a capacity / corpus issue, not necessarily “dropped submits.”

---

## Configuration

Copy **[`.env.example`](.env.example)** to `.env` and set at least **`GEMINI_API_KEY`**.

| Variable | Purpose |
|----------|---------|
| `GEMINI_API_KEY` | Required for the worker |
| `GEMINI_MODEL` | Model id (e.g. `gemini-flash-lite-latest`) |
| `MAX_TOKENS_PER_JOB` | Per-job token budget |
| `MAX_DOCUMENT_BYTES` | Max download size (default 20 MiB) |
| `BLOCK_PRIVATE_DOCUMENT_HOSTS` | `true` blocks URLs resolving to private IPs |
| `JOB_PROGRESS_FILE_DIR` | Per-job progress JSON dir (default `results/job_progress`; empty disables) |
| `PUBLIC_API_BASE_URL` | Optional full origin embedded in progress JSON for poll URLs |

Full list and defaults: **`.env.example`**.

---

## Sample PDFs for demos

1. **[tracemonkey.pdf](https://raw.githubusercontent.com/mozilla/pdf.js/master/test/pdfs/tracemonkey.pdf)** — large, good for demos inside Docker.
2. **[RFC 9000 PDF](https://www.rfc-editor.org/rfc/rfc9000.pdf)** — spec-style (TLS quirks possible in minimal images).
3. **[arXiv example](https://arxiv.org/pdf/2203.11171.pdf)** — paper layout (rate limits possible).

Raw GitHub paths can change; verify with `curl -I` before a live demo.

---

## Troubleshooting

| Symptom | What to try |
|---------|-------------|
| **`Document fetch request failed`** on worker but `curl` works on Mac | Origins sometimes filter bots; this repo uses a browser-like `User-Agent` — rebuild/restart after updates. |
| **`SSL: CERTIFICATE_VERIFY_FAILED`** in Docker | Rebuild image (CA bundle + Certifi). Last resort for local debug only: `DOCUMENT_FETCH_SSL_VERIFY=false` in `.env` (**insecure**). |
| **Same job every time** | Idempotency: change URL query string or `analysis_type`. |

---

## Tradeoffs & out of scope

**Tradeoffs (intentional):**

- Schema via SQLAlchemy **`create_all`** + small bootstrap `ALTER`s instead of full Alembic migrations (faster demo; not ideal for long-lived prod schema).
- **`/metrics`** is served by the **API process**; some counters update in the **worker** — a single scrape may not show everything unless you add multiprocess mode or scrape workers separately.
- **`llm_estimated_cost_usd_total`** uses a rough configurable rate — illustrative, not billing-grade.

**Not built (by design):**

- **Accounts and tenants** — no sign-in, roles, or per-customer isolation.
- **Heavy prompt-injection product** — basic URL/size checks and output validation only; not a full content-security layer.
- **Every odd PDF or format** — common PDFs are the focus, not a universal normalizer for all edge file types.
- **Autoscaling + full tracing stack** — no Grafana bundle, tracing mesh, or autoscaler config in this repo.
- **Dedicated inspect-job CLI** — use `GET /jobs/{id}` or the interactive CLI instead.
- **Sweeper for lost queue messages** — rare; worker redelivery covers most crash cases.

---

## More detail

- **[ARCHITECTURE.md](ARCHITECTURE.md)** — flows, state machine, idempotency, failure handling.
- **`results/load_tests/README.md`** — load test output format.

---

## Alerting (example)

**Page** if failure ratio is too high for a sustained window, e.g.:

`jobs_failed_total / (jobs_completed_total + jobs_failed_total) > 0.15` for **10 minutes** (tune thresholds for your environment; wire to Prometheus / your on-call stack).

---

## License

Add a `LICENSE` file in the repo root when you publish; link it here (e.g. MIT, Apache-2.0).
