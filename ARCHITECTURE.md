# High-Level Design (HLD): Async Document Processing Agent Service

## 1) Objective

Build a production-shaped asynchronous service that accepts document analysis jobs, processes them through an AI worker, and exposes reliable APIs for job tracking, health, and operations metrics.

This design targets the chosen stack:
- Python
- FastAPI
- Celery
- Redis
- Postgres
- Gemini API

## 2) Requirements Mapping

### Functional
- Submit jobs asynchronously via `POST /jobs` and return immediately with `job_id`.
- Support analysis types:
  - `summary`
  - `extraction`
  - `classification`
- Retrieve job status/results via `GET /jobs/{id}`.
- List and filter jobs via `GET /jobs`.
- Provide dependency-aware health via `GET /healthz`.
- Provide operational metrics via `GET /metrics`.

### Non-Functional
- Reliable async processing (no in-process background tasks).
- Idempotent submissions for duplicate requests.
- Crash resilience (jobs not lost if worker dies).
- Structured observability (logs, metrics, correlation IDs).
- Token/cost governance via per-job budget.
- Containerized, reproducible local deployment with `docker-compose`.

## 3) System context

### Architecture diagram

```mermaid
flowchart TB
  subgraph Clients
    C[HTTP clients and optional CLI]
  end

  subgraph Compose["Docker Compose (local)"]
    API[FastAPI API]
    W[Celery worker jobs queue]
    PG[(PostgreSQL)]
    R[(Redis broker and result backend)]
  end

  subgraph External
    DOC[Document URLs HTTPS]
    LLM[Gemini API]
  end

  C -->|POST GET| API
  API -->|jobs rows idempotency| PG
  API -->|enqueue| R
  R --> W
  W -->|status results tokens audit| PG
  W -->|fetch PDF or similar| DOC
  W -->|LLM calls| LLM
  API -->|GET healthz metrics| C
```

### Design decisions (why this shape)

- **Real queue, not background threads in FastAPI** — Document fetch + LLM can take tens of seconds; the API thread must return immediately after enqueue so clients get stable **202 + job_id** and the process stays responsive under load.
- **Redis + Celery** — Mature pattern for retries, visibility timeouts (via broker semantics), and separating deployable **api** vs **worker** images while sharing one codebase.
- **Postgres for job state** — Supports idempotency constraints, transactional updates, listing/filtering, and an append-only **job_events** trail without inventing a second store.
- **Idempotency key = normalized URL + analysis type** — Duplicate submits (user double-click, client retry) resolve to the same row; header **`X-Idempotent-Reuse`** signals no new queue message.
- **Validate LLM JSON in application code** — The model proposes structure; Python enforces schema version, required fields, and numeric bounds so “pretty JSON that fails business rules” becomes **`failed`** with a typed error, not silent corruption.
- **Metrics on the API process** — Simple scrape target for demos; counters/histograms that increment only in the worker are a known **process boundary** tradeoff (see README tradeoffs) unless you add multiprocess Prometheus or scrape workers separately.
- **Optional progress JSON on a shared volume** — Lets operators inspect queue-ish metadata without querying the DB; same path for API (enqueue) and worker (updates) when `./results` is bind-mounted.

## 4) Core Components

### API Service (FastAPI)
- Validates request payloads.
- Computes idempotency key from normalized submission input.
- Persists job as `queued` and enqueues Celery task.
- Serves status/list endpoints from Postgres.
- Exposes `/healthz` and `/metrics`.
- Injects and propagates correlation IDs.

### Queue + Broker (Redis)
- Buffers jobs between API and worker.
- Enables async decoupling and burst handling.
- Supports retry scheduling via Celery backoff.

### Worker Service (Celery)
- Consumes queued jobs.
- Executes analysis pipeline:
  1. fetch document
  2. extract text
  3. call Gemini
  4. parse structured output
  5. self-validate output contract
  6. persist result or failure
- Records token usage and transition events.

### Database (Postgres)
- Source of truth for job lifecycle and query APIs.
- Stores immutable audit trail for every state transition.
- Stores outputs, structured errors, and token accounting.

### LLM Provider (Gemini)
- Performs summary, extraction, and classification.
- Enforced with timeout, retry policy (transient errors), and token budget guardrails.

## 5) Data Model (High Level)

### `jobs`
- `id` (UUID, PK)
- `idempotency_key` (unique index)
- `document_url`
- `analysis_type` (`summary|extraction|classification`)
- `status` (`queued|processing|validating|completed|failed`)
- `result_json` (nullable)
- `error_code` (nullable)
- `error_message` (nullable)
- `created_at`, `updated_at`, `completed_at` (nullable)
- `correlation_id`

### `job_events` (audit trail)
- `id` (PK)
- `job_id` (FK jobs.id)
- `from_status` (nullable)
- `to_status`
- `event_type` (state_transition, retry, failure, validation_failure, etc.)
- `event_payload_json`
- `created_at`

### `token_usage`
- `id` (PK)
- `job_id` (FK jobs.id)
- `provider` (`gemini`)
- `prompt_tokens`
- `completion_tokens`
- `total_tokens`
- `estimated_cost_usd` (optional approximation)
- `created_at`

## 6) Job State Machine

```mermaid
stateDiagram-v2
[*] --> queued
queued --> processing
processing --> validating
validating --> completed
processing --> failed
validating --> failed
```

State transitions are persisted in `job_events` and logged with correlation ID.

## 7) API Contract (High Level)

### `POST /jobs`
Request:
- `document_url: string`
- `analysis_type: summary | extraction | classification`

Response:
- `202 Accepted`
- JSON body: `{ "job_id": "<uuid>" }` only (no inline status payload).
- Headers: `Location: /jobs/{id}`; `X-Idempotent-Reuse: true` when an existing job is returned.
- A **progress file** is overwritten at `JOB_PROGRESS_FILE_DIR/<job_id>.json` (default `results/job_progress/`) with queue hints, current `status`, token totals so far, and where to `GET` the authoritative result. API and worker share this path via `./results` volume in Docker Compose.

Behavior:
- If duplicate (same idempotency key), return existing job reference.

### `GET /jobs/{id}`
Response:
- Job status, metadata, result payload (if completed), error payload (if failed), token usage snapshot.

### `GET /jobs`
Filters:
- `status`
- `analysis_type`
- `date_from`
- `date_to`
- pagination (`limit`, `offset`)

### `GET /healthz`
Checks:
- Postgres connectivity query.
- Redis ping.
- Returns non-200 when dependencies are unavailable.

### `GET /metrics`
Prometheus-style metrics:
- `jobs_submitted_total`
- `jobs_completed_total`
- `jobs_failed_total`
- `job_processing_latency_seconds` (histogram)
- `job_retries_total`
- `llm_tokens_total`
- `llm_estimated_cost_usd_total`

## 8) Worker Processing Flow

```mermaid
flowchart TD
start[TaskReceived] --> load[LoadJobFromDB]
load --> markProcessing[TransitionToProcessing]
markProcessing --> fetchDoc[FetchDocumentURL]
fetchDoc --> parseDoc[ExtractTextContent]
parseDoc --> budgetCheck1[CheckTokenBudgetPreCall]
budgetCheck1 --> callLlm[CallGemini]
callLlm --> persistUsage[PersistTokenUsage]
persistUsage --> validateOutput[SchemaAndBusinessValidation]
validateOutput -->|valid| markComplete[TransitionToCompletedAndPersistResult]
validateOutput -->|invalid| markFailedValidation[TransitionToFailedWithValidationError]
fetchDoc -->|nonRetryableError| markFailedDoc[TransitionToFailedMalformedDocument]
callLlm -->|retryableError| retryFlow[RetryWithExponentialBackoff]
retryFlow --> callLlm
callLlm -->|budgetExceeded| markFailedBudget[TransitionToFailedBudgetExceeded]
```

## 9) Failure Handling Strategy

- **LLM timeout / rate limit**: retry with exponential backoff and capped attempts.
- **Malformed or unreadable document**: non-retryable failure with actionable error code/message.
- **Worker crash mid-job**: Celery re-delivers unacknowledged tasks. The worker persists `candidate_result_json` before moving to `validating`, so a crash after the LLM call can resume validation and completion without re-invoking the model. If `validating` has no candidate (legacy row), the job transitions back to `processing` and re-runs the pipeline.
- **Duplicate submission**: unique idempotency key ensures request deduplication.
- **Token budget overrun**: terminate job with explicit budget-exceeded failure.

## 10) Observability and Operations

- Structured JSON logs with fields:
  - `timestamp`
  - `level`
  - `service`
  - `job_id`
  - `correlation_id`
  - `event`
  - `error_code` (if any)
- Correlation ID propagation from API request -> queue message -> worker logs.
- Metrics scraped from API `/metrics`.
- Suggested paging condition:
  - Page when `jobs_failed_total / jobs_processed_total` exceeds 15% for 10 minutes.

## 11) Security and Safety Notes

- No hardcoded secrets; all config via environment variables.
- Restrict document fetching to safe URL schemes (`http/https`), add request timeout/size limits, and optionally block hostnames that resolve to non-public IP addresses (`BLOCK_PRIVATE_DOCUMENT_HOSTS`).
- Sanitize/validate all external inputs.
- Redact sensitive payload fragments in logs.

## 12) Deployment Topology (Local)

`docker-compose` services:
- `api` (FastAPI)
- `worker` (Celery)
- `redis`
- `postgres`

Optional add-ons later:
- dedicated metrics collector (Prometheus), dashboard (Grafana), dead-letter queue.

## 13) Key Tradeoffs

- **Redis + Celery vs DB polling queue**: faster implementation and better operational semantics under time limits.
- **Postgres over SQLite**: closer to production behavior and better concurrency, at cost of setup complexity.
- **Strict schema validation on outputs**: improves reliability but may increase failure count for borderline model outputs.

## 14) Out of scope for this version

These are **not** goals of the first cut—they would be follow-up work if this grew into a full product:

- **Logins, roles, and multi-tenant isolation** — there is no per-customer auth or data separation.
- **Strong prompt-injection defenses** — beyond sensible URL/size limits and validating model output shape, we do not implement deeper content-security or adversarial hardening.
- **Normalizing every document format** — the pipeline targets typical PDFs; exotic or broken files are out of scope for “make everything work everywhere.”
- **Autoscaling and a full observability stack** — no built-in horizontal autoscaling rules, Grafana bundles, or end-to-end distributed tracing.

## 15) Acceptance Criteria

- API endpoints work as specified.
- `POST /jobs` is asynchronous and idempotent.
- Jobs survive worker restarts and terminally settle to `completed` or `failed`.
- Audit trail exists for each status transition.
- Metrics and real dependency health checks are exposed.
- `docker-compose up` starts complete stack.
- At least one end-to-end test passes.
