# Scraping Job Monitoring — Architecture & Implementation Plan

Status: **approved for implementation** · Branch: `arena/051a01bb-google-maps-scraper` · Date: 2026-12-30
Owner constraint: no new infrastructure, no rewrites of working components, no changes to
`docker-compose.yml` or existing PostgreSQL data.

## 1. What already exists (inspection findings)

| Concern | Finding | Consequence |
|---|---|---|
| Queue | Celery, broker + result backend on Redis. Routes: `scrape_tasks.*` and `bulk_tasks.*` → queue `scraping`. `worker_prefetch_multiplier=1`, `worker_max_tasks_per_child=50` | Worker recycling means any *in-process* registry is destroyed every 50 tasks → monitoring state must live in PostgreSQL |
| Beat | **No `beat_schedule` is configured** | Worker liveness cannot rely on a periodic task; use Celery signals (`task_prerun`/`task_postrun`/`worker_ready`/`worker_shutting_down`) instead — no new process |
| Job state | `bulk_scrape_jobs` holds atomic denormalized counters (`total_keywords`, `queued/running/completed/failed_count`, `businesses_collected`); `scrape_job_metadata` is the child row and also the legacy single-keyword row (`parent_id IS NULL`) | Progress is already derivable from *actual* completion counts — no Celery result polling needed |
| Provenance | `raw_observations.source_job_id` + `idx_observations_source_job` (added in M2) | "Business records collected" is a real count, not an estimate |
| API | Sync `def` endpoints, `Depends(get_db)`, workspace-scoped via `get_auth_context` / `require_workspace_access`; `StreamingResponse` already used for CSV in `api/v1/leads.py` | **SSE** fits the existing architecture; WebSockets would require async DB/session redesign → rejected |
| Web UI | Server-rendered HTML strings (`app/web/routes.py::_shell`) with an `api()` fetch helper, no build step, no JS framework | Monitoring UI must be a plain HTML + `EventSource` page — consistent, zero new tooling |
| Logging | structlog, `logger.info("event_name", **fields)` | Event names stay consistent with existing log events; DB is the source of truth, logs remain for ops |
| Tests | No `conftest.py`; DB-less style — compiled-SQL assertions, fake sessions, offline `alembic --sql` | New tests follow the same style; a real-Postgres run stays a documented manual step |

## 2. Decision: SSE over WebSocket

SSE wins on every axis that matters here: one-way server→client is exactly the shape of an
event stream; auto-reconnect and **resumability are built into the protocol** (`Last-Event-ID`
maps directly onto a monotonic DB cursor); it is a plain HTTP GET so the existing auth header
pattern and the dev proxy both work unchanged; and `StreamingResponse` is already used in this
codebase. WebSockets would need connection tracking (destroyed by `worker_max_tasks_per_child`
recycles and by API restarts) and an async session story that does not exist today.

## 3. Data model (additive migration `0003`)

**`scrape_job_events`** — append-only, the durable activity stream.

* `seq BIGSERIAL PRIMARY KEY` — globally monotonic across workers; doubles as the SSE cursor
* `workspace_id UUID NOT NULL → workspaces` (tenant isolation, matching every other table)
* `job_id UUID NULL → scrape_job_metadata ON DELETE CASCADE`
* `parent_job_id UUID NULL → bulk_scrape_jobs ON DELETE CASCADE`
* `event_type TEXT NOT NULL`, `level TEXT NOT NULL DEFAULT 'info'`, `message TEXT DEFAULT ''`
* `data JSONB NOT NULL DEFAULT '{}'` — counts, durations, error text
* `dedupe_key TEXT NULL` + **partial unique index** `(job_id, event_type, dedupe_key)
  WHERE dedupe_key IS NOT NULL` → idempotent writes under Celery's at-least-once delivery
* `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
* Indexes: `(job_id, seq)`, `(parent_job_id, seq)`, `(workspace_id, created_at)`

**`scrape_worker_heartbeats`** — worker liveness without a beat process.

* `worker_id TEXT PRIMARY KEY` (`celery@host`), `hostname`, `pid`, `state`, `pool`,
  `concurrency`, `queue`, `tasks_started`, `tasks_finished`, `last_task_type`,
  `last_seen_at`, `started_at`, `finished_at`
* Staleness is computed from the **database clock** (`now() - last_seen_at`), so an API
  restart or app-process clock skew cannot report a dead worker as alive.

No table drops, renames or data rewrites. Existing rows are untouched.

## 4. Event vocabulary (requirement 5)

| `event_type` | Emitted at | Payload |
|---|---|---|
| `job_created` | API create (single + bulk) | keyword(s), mode, grid cells |
| `task_received` | child/single task entry | celery task id, attempt |
| `request_started` | before the Google Maps request | mode (fast/browser), requests planned |
| `request_completed` | after the request returns | entries parsed, duration ms |
| `observations_saved` | after `RawObservationWriter` batch | inserted / duplicate / failed |
| `businesses_collected` | same commit | observed count (authoritative per-job) |
| `query_failed` | child failure + exhausted retry | reason, attempt, next_retry_at |
| `query_requeued` | retry backoff | attempt, delay |
| `job_completed` / `job_failed` | finalization | totals, duration, status |
| `dispatch_batch` | pump claims children | claimed n, capacity, running |

## 5. Progress rule (requirement 8, no invented percentages)

`derive_progress()` returns `mode ∈ {determinate, indeterminate}`:

* **Bulk parent** — total is known (`total_keywords`): `percent = (completed + failed) / total`
  from the atomic counters. `businesses_collected` comes from the real recount.
* **Single-keyword job** — total work is *not* knowable in advance (grid fan-out is a request
  count, not a completion count, and per-cell completion is not tracked). While
  `queued/running`, `mode = indeterminate`, `percent = null`. Terminal → 100% completed or a
  failed state, never a fabricated mid-point.
* A parent whose children have not been inserted yet (`total_keywords = 0`, status `queued`)
  is **indeterminate**, not 0%.
* Percentages are always computed from persisted completion counters, never from Celery result
  states, broker queue lengths, or wall-clock estimates.

## 6. Failure isolation (monitoring must never break scraping)

`EventRecorder.record()` opens its **own** short transaction from the session factory (the
scrape path commits/rolls back on its own schedule), wraps everything in `try/except`, and on
any failure logs `monitoring_event_dropped` and returns `False`. Requirement: a broken event
write can never fail a scrape, lose a business record, or roll back an ingestion transaction.
Writes are also bounded (`message`/`data` size caps) so a pathological error string cannot
bloat the table.

## 7. API surface (`/api/v1/monitor`, all workspace-scoped)

* `GET /monitor/summary` — active jobs, per-status counts, workers online, events today
* `GET /monitor/jobs` — recent jobs with derived progress in one query (no N+1)
* `GET /monitor/jobs/{id}` — snapshot: progress + last N events + worker states (survives
  refresh; identical after an API restart)
* `GET /monitor/jobs/{id}/events?cursor=<seq>` — **SSE**; honours `Last-Event-ID`; replays
  persisted events from `seq > cursor` first, then tails with a poll interval and keep-alive
  comments; terminates with `event: done` once the job is terminal and drained
* `GET /monitor/workers` — heartbeat states, live/stale/offline classification

Reads are `SELECT`-only. The cursor is the primary key, so replay is index-only and cannot
duplicate or lose events across reconnects.

## 8. Milestones

| Step | Deliverable | Independently testable |
|---|---|---|
| **L1** | Models + migration `0003`, `app/monitoring/{events,progress,heartbeat}.py`, instrumentation in `scrape_tasks`/`bulk_tasks`, unit tests | Yes — no HTTP layer involved |
| **L2** | `app/api/v1/monitor.py` snapshot + SSE endpoints, API tests incl. resume and isolation | Yes |
| **L3** | `/monitor` UI page (`EventSource`, counters, activity feed, worker cards) | Yes |
| **L4** | Live verification against a running job in Docker + RUNBOOK | **Required before claiming "live monitoring works"** |

## 9. Explicit verification boundary

This sandbox has **no PostgreSQL, no Docker, and no egress to Google**. L1/L2 are verified by
compiled-SQL assertions, fake-session behavioural tests, offline `alembic --sql` migration
checks, and FastAPI `TestClient` streaming tests. **A real SSE stream against a real running
scrape job has NOT been verified here and will not be claimed until it is run against
`docker compose up` (L4).**
