# Business Lead Intelligence Platform — Python Architecture & Revised Roadmap

> **Status:** DRAFT — awaiting approval. **No code, migrations, or Go files have been modified.**
> **Date:** 2026-12-28 · **Branch:** `arena/051a01bb-google-maps-scraper`
> **Reference repo:** `/home/user/google-maps-scraper` (Go, untouched, read-only reference)
> **Related doc:** `docs/business-lead-intelligence-database-architecture.md` (STEP 2 schema design — business requirements and relationships preserved)

---

## 1. Executive Summary

The final Business Lead Intelligence Platform will be **100% Python in production** with **zero Go runtime dependency**. The existing Go repository stays untouched as a behavioral reference for reproducing Google Maps scraping, API contracts, admin UX, and operational modes.

Key architectural decisions:
- **Clean Python design**, not a line-by-line Go translation.
- **Preserved frontend**: the existing HTML/HTMX templates (`web/static/templates/*`, `admin/templates/*`) and OpenAPI spec (`web/static/spec/spec.yaml`) are served from FastAPI via Jinja2 with minimal template syntax adaptation (Go `{{.Field}}` → Jinja2 `{{ field }}`) — no SPA rewrite required.
- **Clear bounded contexts**: Scraping/Ingestion, Raw Storage, Business Master, Normalization/Deduplication, Enrichment, Industry Classification, Lead Scoring, and API/Frontend are distinct Python packages with explicit interfaces.
- **Queue**: **Celery + Redis** for background scraping, email extraction, enrichment, classification, and scoring jobs.
- **Database**: **PostgreSQL 18** via **SQLAlchemy 2.0** (async `asyncpg` for FastAPI, sync `psycopg[binary]` for Celery workers & Alembic migrations).
- **Raw observations are immutable and retained permanently by default**, with opt-in `data_retention_policies` per workspace.
- **Multi-tenant from day one**: `workspaces` + `workspace_members` + `workspace_id` on every tenant-owned table and API key, with persistent cross-job deduplication.

---

## 2. Revised Python Architecture Diagram

```mermaid
flowchart TB
    subgraph Clients["Clients & Preserved Frontend"]
        UI["Preserved Web UI\n(HTMX + Jinja2 templates)"]
        ADMIN["Admin Dashboard\n(users, API keys, 2FA, jobs, workers)"]
        EXT["REST API Clients\n(X-API-Key, OpenAPI/ReDoc)"]
        CLI["Python CLI\n(batch file / grid / seed)"]
    end

    subgraph API["API & Auth Layer (FastAPI)"]
        FASTAPI["FastAPI App\n(routes, validation, OpenAPI)"]
        AUTH["Auth & Tenancy\n(Session + 2FA, API key SHA256,\nworkspace_id scoping, rate limiting)"]
    end

    subgraph Queue["Background Execution (Celery + Redis)"]
        REDIS["Redis\n(broker + result backend +\nrate-limit / locks)"]
        W_SCRAPE["Celery Worker: scraping\n(Playwright Chromium / httpx fast mode)"]
        W_EMAIL["Celery Worker: email\n(httpx + BeautifulSoup)"]
        W_INTEL["Celery Worker: intelligence\n(dedup, enrich, classify, score)"]
    end

    subgraph Core["Separated Domain Modules (python/app/)"]
        SCRAPE["scraping/\nGoogle Maps search, place,\nreviews, grid, email"]
        INGEST["ingestion/\nvalidation, NUL sanitize,\npayload_hash, raw writer"]
        NORM["normalization/\nphone, URL, address, geo,\ncanonicalization"]
        DEDUP["deduplication/\npersistent identity resolution\n& merge tracking"]
        ENRICH["enrichment/\nwebsite probe, socials,\nmetadata, verification"]
        CLASSIFY["classification/\nindustry profiles & rules"]
        SCORE["scoring/\nweighted 0–100 model,\nunknown != negative"]
    end

    subgraph Storage["PostgreSQL 18 (SQLAlchemy 2.0 + Alembic)"]
        RAW[("Raw Data Storage\nraw_observations (immutable)\ningestion_errors")]
        MASTER[("Business Master\nbusinesses, business_identities,\nbusiness_merges, business_field_values")]
        INTEL[("Intelligence Tables\nenrichment_runs/records,\nverification_events,\nindustry_profiles/rules/assignments,\nlead_scores/history")]
        TENANT[("Tenant, Auth & Ops\nusers, workspaces, workspace_members,\napi_keys, admin_sessions, app_config,\nscrape_job_metadata,\ndata_retention_policies, rate_limits")]
        COMPAT[("Compatibility Layer\nscrape_results (optional dual-write\nfor legacy API shape)")]
    end

    subgraph Optional["Optional External Integrations"]
        S3["S3 Export\n(boto3)"]
        LEADSDB["LeadsDB Sink\n(httpx)"]
    end

    UI & ADMIN & EXT --> FASTAPI
    CLI --> INGEST
    CLI --> REDIS
    FASTAPI --> AUTH --> TENANT
    FASTAPI --> REDIS
    FASTAPI --> MASTER & INTEL & RAW & COMPAT

    REDIS --> W_SCRAPE --> SCRAPE --> INGEST
    REDIS --> W_EMAIL --> SCRAPE
    REDIS --> W_INTEL --> NORM & DEDUP & ENRICH & CLASSIFY & SCORE

    INGEST --> RAW
    INGEST --> COMPAT
    NORM --> MASTER
    DEDUP --> MASTER
    ENRICH --> INTEL
    ENRICH --> MASTER
    CLASSIFY --> INTEL
    SCORE --> INTEL
    INGEST -.optional export.-> S3 & LEADSDB
```

### Separation of Concerns

| Layer | Package | Responsibility | Must NOT do |
|---|---|---|---|
| **Scraping & Ingestion** | `app/scraping/`, `app/ingestion/` | Fetch Google Maps search/place/reviews/email, sanitize JSON, compute `payload_hash`, write immutable raw observations | Never score, classify, or mutate master records directly |
| **Raw Data Storage** | `raw_observations`, `ingestion_errors` | Append-only evidence log with full payload, source job, timestamp, workspace | Never `UPDATE` `raw_payload` |
| **Business Master** | `app/models/business.py` | Canonical `businesses`, `business_identities`, `business_merges`, `business_field_values` | Never store unnormalized raw dumps as source of truth |
| **Normalization & Dedup** | `app/normalization/`, `app/deduplication/` | Standardize phones/URLs/addresses/geo; resolve PlaceID → DataID → Cid → link/plus_code → confidence-gated fallback | Never merge on name alone; never overwrite raw |
| **Enrichment** | `app/enrichment/` | Website checks, email/contact enrichment, social links, verification events with provenance | Never erase historical verification events |
| **Industry Classification** | `app/classification/` | Match businesses to global or workspace `industry_profiles` via `industry_profile_rules` | Never couple scraping code to industry rules |
| **Lead Scoring** | `app/scoring/` | Compute 0–100 score + factor breakdown; append-only `lead_score_history`; `unknown != negative` | Never hard-code weights outside profile config |
| **API & Frontend** | `app/api/`, `app/admin/`, `app/templates/` | FastAPI REST + HTMX/Jinja2 UI, workspace-scoped auth, OpenAPI docs, CSV/JSON downloads | Never run Playwright inside HTTP request handlers |

---

## 3. Go-to-Python Functionality Mapping

| Go Package / File | Existing Behavior | Python Target | Strategy / Notes |
|---|---|---|---|
| `gmaps/entry.go` | `Entry` struct (~33 fields), `MarshalJSON` emitting both `longtitude` and `longitude`, `Validate()`, `CsvHeaders()`/`CsvRow()`, `EntryFromJSON()` | `app/scraping/schemas.py`, `app/scraping/parsers/place_parser.py` | Pydantic v2 models; preserve `longitude` as canonical and accept `longtitude` alias on input |
| `gmaps/job.go` (`GmapJob`) | Playwright search page load, scroll `div[role=feed]`, extract `/maps/place/` hrefs, depth pagination, dedup | `app/scraping/jobs/search_browser.py` | Async Playwright Chromium; blocks images by default; configurable depth, lang, geo/zoom |
| `gmaps/place.go` (`PlaceJob`) | Extract `window.APP_INITIALIZATION_STATE` JSON from place page, retry logic | `app/scraping/jobs/place_browser.py` | Async Playwright + JS evaluate with retry/backoff |
| `gmaps/searchjob.go` (`SearchJob`) | Fast-mode HTTP call to `https://maps.google.com/search?tbm=map&...&pb=...`, strip first line, parse JSON, radius filter | `app/scraping/jobs/search_fast.py`, `app/scraping/parsers/search_parser.py` | `httpx` client with realistic headers/proxies; Haversine radius filter & sort |
| `gmaps/reviews.go` | Browser-session RPC fetch for extra reviews with pagination token; HTTP fallback; DOM fallback | `app/scraping/jobs/reviews.py` | Browser-context `fetch` first (inherits cookies), `httpx` fallback, DOM fallback; **high fragility risk** (see §7) |
| `gmaps/emailjob.go` | Fetch business website, extract `mailto:` links first, regex fallback | `app/scraping/jobs/email_extractor.py` | `httpx` + `beautifulsoup4` + `email-validator`/regex; normalize Google redirect URLs |
| `gmaps/multiple.go` | `ParseSearchResults()` positional JSON array parser | `app/scraping/parsers/search_parser.py` | Defensive Python helper (`safe_get(arr, *indexes, default=None)`) |
| `grid/grid.go` | Split `minLat,minLon,maxLat,maxLon` bbox into cells to bypass ~120 results limit | `app/scraping/grid.py` | Direct clean math port (`BoundingBox`, `generate_cells`, `estimate_cell_count`) |
| `deduper/` | In-memory hashmap `AddIfNotExists` | `app/deduplication/` | **Upgraded**: Redis set for intra-job fast dedup + PostgreSQL `business_identities` for persistent cross-job dedup |
| `exiter/` | Inactivity / completion monitor | Celery task timeouts, chord/callback progress counters in PostgreSQL `scrape_job_metadata` | No global in-memory monitor needed |
| `rqueue/` (`River`) | Postgres-backed job queue (`river_job`), hashids job IDs, retry promoter, `ScrapeWorker` | `app/workers/` (Celery + Redis) | Clean replacement; UUID job IDs internally (optional short hashid alias for API compatibility) |
| `scraper/centralwriter.go` | Buffers per-job results, writes JSONB array to `scrape_results` | `app/ingestion/writer.py` | Writes immutable `raw_observations` (per place, `payload_hash` unique per workspace) + optional dual-write to `scrape_results` |
| `postgres/resultwriter.go` | Legacy `results(data JSONB)` batch writer + NUL sanitization | `app/ingestion/sanitize.py`, `app/ingestion/writer.py` | Recursive `\x00` / `\u0000` JSON sanitizer before Postgres JSONB insert |
| `postgres/provider.go` | Legacy `gmaps_jobs` gob-encoded queue | **Not reproduced** | Replaced by Celery + Redis |
| `internal/jsonbsanitize/` | Strip NUL bytes from JSONB | `app/ingestion/sanitize.py` | Small pure-Python helper with unit tests |
| `api/api.go` | `GET /api/v1/health`, `POST /api/v1/scrape`, `GET /api/v1/jobs`, `GET /api/v1/jobs/{id}`, `DELETE /api/v1/jobs/{id}` | `app/api/v1/` | FastAPI routers preserving paths, status codes, and `X-API-Key` auth; adds workspace scoping |
| `api/postgres/postgres.go` | Validate SHA256 `api_keys.key_hash`, update `last_used_at` | `app/auth/api_keys.py` | SQLAlchemy query returning `(api_key_id, user_id, workspace_id)` |
| `admin/` | Session login, TOTP 2FA, backup codes, CSRF, API key CRUD, dashboard, jobs list/download/delete, workers UI | `app/admin/` | FastAPI + Jinja2 preserving existing HTML/CSS/HTMX templates; `pyotp` + `bcrypt` + `cryptography` |
| `web/` | Standalone web runner (`/` UI, `/scrape`, `/jobs`, `/download`, `/delete`, `/api/docs`, `/api/v1/jobs/*`) | `app/web/` | Merged into FastAPI app using PostgreSQL instead of SQLite |
| `ratelimit/` | Postgres `rate_limits` window counter | `app/auth/ratelimit.py` | Redis sliding-window / fixed-window limiter (with optional Postgres fallback) |
| `cryptoext/` | bcrypt, SHA256, AES-GCM encryption, backup codes, QR codes | `app/core/security.py` | `bcrypt`, `hashlib`, `cryptography` (AESGCM), `pyotp`, `qrcode` |
| `s3uploader/` | Upload result CSV/JSON to S3 | `app/integrations/s3.py` | `boto3` (optional dependency / feature flag) |
| `leadsdb/` | External LeadsDB sink (`BulkCreate`, `SourceID=DataID`) | `app/integrations/leadsdb.py` | `httpx` client (optional feature flag) |
| `runner/` (CLI) | Modes: File, Database, DatabaseProduce, Web, InstallPlaywright, AwsLambda | `app/cli.py` (Typer) | Python CLI supporting batch file/stdin, grid bbox, fast/browser mode, CSV/JSON export, API/worker start |
| `infra/` (DO/Hetzner/SSH/cloud-init) | Cloud worker provisioning & WebSocket SSH terminal | **Deferred / Out of scope for core platform** | See §7 (docker-compose horizontal Celery workers replace custom cloud provisioning) |
| `tlmt/` | Anonymous telemetry | **Intentionally omitted** | Not needed in private platform |

---

## 4. Python Project Folder Structure

New top-level directory `python/` so the Go repository at the root remains **completely untouched**.

```text
google-maps-scraper/
├── (existing Go files — UNTOUCHED, reference only)
├── docs/
│   ├── business-lead-intelligence-database-architecture.md
│   └── python-architecture-and-roadmap.md
└── python/
    ├── pyproject.toml              # dependencies, ruff, mypy, pytest config
    ├── alembic.ini                 # Alembic migration config
    ├── Dockerfile                  # FastAPI + Celery image (Playwright Chromium)
    ├── docker-compose.yml          # api, worker-scrape, worker-intel, postgres, redis
    ├── .env.example
    ├── alembic/
    │   ├── env.py
    │   └── versions/               # versioned migrations
    ├── app/
    │   ├── __init__.py
    │   ├── main.py                 # FastAPI app factory, mounts api/admin/web
    │   ├── cli.py                  # Typer CLI (batch scrape, grid, migrate, seed)
    │   ├── core/
    │   │   ├── config.py           # Pydantic Settings (env vars)
    │   │   ├── db.py               # SQLAlchemy 2.0 async & sync engines/sessions
    │   │   ├── logging.py          # structlog JSON logging
    │   │   └── security.py         # bcrypt, AES-GCM, SHA256 API keys, TOTP/2FA
    │   ├── auth/
    │   │   ├── api_keys.py         # X-API-Key dependency + workspace resolution
    │   │   ├── sessions.py         # Admin session cookie + CSRF
    │   │   ├── tenancy.py          # workspace_id context/scoping helpers
    │   │   └── ratelimit.py        # Redis rate limiter
    │   ├── models/                 # SQLAlchemy 2.0 Declarative ORM (Step 2 schema)
    │   │   ├── base.py             # UUID PK, TimestampMixin, TenantMixin
    │   │   ├── tenant.py           # User, Workspace, WorkspaceMember, APIKey, AdminSession, AppConfig, RateLimit
    │   │   ├── job.py              # ScrapeJobMetadata, ScrapeResult (compat)
    │   │   ├── raw.py              # RawObservation, IngestionError, DataRetentionPolicy
    │   │   ├── business.py         # Business, BusinessIdentity, BusinessMerge, BusinessFieldValue
    │   │   ├── enrichment.py       # EnrichmentRun, EnrichmentRecord, VerificationEvent
    │   │   ├── classification.py   # IndustryProfile, IndustryProfileRule, BusinessIndustryAssignment
    │   │   └── scoring.py          # LeadScore, LeadScoreHistory
    │   ├── scraping/
    │   │   ├── schemas.py          # PlaceEntry, Review, Address, ScrapeJobSpec
    │   │   ├── browser.py          # Playwright browser/context lifecycle & proxy config
    │   │   ├── grid.py             # BoundingBox & cell generator
    │   │   ├── jobs/
    │   │   │   ├── search_browser.py
    │   │   │   ├── place_browser.py
    │   │   │   ├── search_fast.py
    │   │   │   ├── reviews.py
    │   │   │   └── email_extractor.py
    │   │   └── parsers/
    │   │       ├── search_parser.py
    │   │       ├── place_parser.py
    │   │       └── review_parser.py
    │   ├── ingestion/
    │   │   ├── sanitize.py         # JSONB NUL byte sanitization
    │   │   ├── hashing.py          # canonical payload_hash (SHA256)
    │   │   ├── writer.py           # append-only raw_observations + optional scrape_results dual-write
    │   │   └── service.py          # orchestrates raw insert -> dispatch normalize/dedup
    │   ├── normalization/
    │   │   ├── phone.py            # phonenumbers normalization
    │   │   ├── url.py              # domain/URL canonicalization, strip UTM/Google redirects
    │   │   ├── address.py          # whitespace/case/component normalization
    │   │   └── business.py         # normalizes PlaceEntry -> candidate field values
    │   ├── deduplication/
    │   │   ├── identity.py         # priority chain: PlaceID > DataID > Cid > link/plus_code
    │   │   ├── matcher.py          # confidence-gated geo+name+address fallback (never name-only)
    │   │   ├── resolver.py         # transactional resolve-or-create + business_field_values
    │   │   └── merge.py            # auditable business_merges (survivor/merged)
    │   ├── enrichment/
    │   │   ├── base.py             # Enricher protocol
    │   │   ├── website.py          # HTTP status, title, meta, SSL, tech hints
    │   │   ├── contacts.py         # email/social discovery & validation
    │   │   └── service.py          # EnrichmentRun, EnrichmentRecord, VerificationEvent
    │   ├── classification/
    │   │   ├── rules.py            # rule evaluator (category, keyword, domain patterns)
    │   │   └── service.py          # IndustryProfile matching -> BusinessIndustryAssignment
    │   ├── scoring/
    │   │   ├── engine.py           # weighted 0–100 model, unknown != negative
    │   │   └── service.py          # updates is_current LeadScore, appends LeadScoreHistory
    │   ├── workers/
    │   │   ├── celery_app.py       # Celery config, queues (scraping, email, intel)
    │   │   ├── scrape_tasks.py     # search/place/reviews/email tasks
    │   │   └── intel_tasks.py      # normalize/dedup/enrich/classify/score tasks
    │   ├── api/v1/
    │   │   ├── health.py
    │   │   ├── scrape.py           # POST /api/v1/scrape, jobs CRUD
    │   │   ├── businesses.py       # business master, search, merge, observations
    │   │   ├── intelligence.py     # enrichment, verification, profiles, lead scores
    │   │   └── exports.py          # CSV / JSON export
    │   ├── admin/
    │   │   └── routes.py           # login, 2FA, API keys, jobs, dashboard
    │   ├── web/
    │   │   └── routes.py           # preserved web UI routes (/scrape, /jobs, /download)
    │   ├── integrations/
    │   │   ├── s3.py               # optional boto3 uploader
    │   │   └── leadsdb.py          # optional LeadsDB client
    │   ├── templates/              # adapted Jinja2 copies of web/ & admin/ templates
    │   └── static/                 # copied CSS/JS/OpenAPI spec from web/static/
    └── tests/
        ├── conftest.py
        ├── unit/
        │   ├── test_sanitize.py
        │   ├── test_grid.py
        │   ├── test_parsers.py
        │   ├── test_normalization.py
        │   ├── test_dedup_identity.py
        │   ├── test_classification.py
        │   └── test_scoring.py
        └── integration/
            ├── test_api_v1.py
            ├── test_tenancy_isolation.py
            └── test_ingestion_pipeline.py
```

---

## 5. Technology & Dependency Decisions

| Category | Choice | Rationale |
|---|---|---|
| **Runtime** | Python 3.12+ | Mature typing, `asyncio` performance, wide wheel support for Playwright & psycopg |
| **API Framework** | `fastapi` + `uvicorn[standard]` | Native Pydantic v2, async endpoints, automatic OpenAPI/ReDoc matching `spec.yaml` |
| **ORM & Migrations** | `sqlalchemy>=2.0` + `alembic` + `asyncpg` + `psycopg[binary]` | Async I/O in FastAPI; rock-solid sync driver in Celery & Alembic; clean PostgreSQL JSONB/UUID/partial-index support |
| **Validation / Config** | `pydantic>=2.7` + `pydantic-settings` | Strict typed schemas for `PlaceEntry`, API contracts, and env config |
| **Queue & Broker** | `celery[redis]` + `redis` | Separate queues (`scraping`, `email`, `intelligence`) isolate slow Playwright workers from fast DB/scoring tasks; mature retries/visibility |
| **Browser Scraping** | `playwright` (Chromium) | Official Python Playwright; matches Go's Chromium automation without Go |
| **HTTP / HTML** | `httpx` + `beautifulsoup4` + `lxml` | Async/sync HTTP client with proxy support; fast HTML parsing for email/website enrichment |
| **Normalization** | `phonenumbers` + `open-location-code` + `email-validator` | Standard phone parsing, Plus Code decoding, email syntax validation |
| **Security / Auth** | `bcrypt` + `cryptography` + `pyotp` + `qrcode` + `itsdangerous` | Direct equivalents of `cryptoext/` (AES-GCM, TOTP 2FA, backup codes, signed CSRF/session cookies) |
| **Templates / Frontend** | `jinja2` + existing HTMX | Preserves existing frontend with minimal effort |
| **CLI** | `typer` | Clean replacement for Go CLI flags & subcommands |
| **Observability** | `structlog` | Structured JSON logs with `workspace_id`, `job_id`, `task_id` correlation |
| **Optional** | `boto3` | S3 export only when enabled |
| **Testing & Lint** | `pytest`, `pytest-asyncio`, `ruff`, `mypy` | Fast unit/integration tests and strict static checks |

---

## 6. Review of Step 2 Database Architecture for Python / SQLAlchemy Compatibility

The Step 2 design (`docs/business-lead-intelligence-database-architecture.md`) maps cleanly to **SQLAlchemy 2.0 + Alembic** with **no loss of business requirements or relationships**:

| Aspect | Step 2 Design | SQLAlchemy 2.0 / Alembic Compatibility | Minor Refinement for Python-Only Deployment |
|---|---|---|---|
| **Primary keys** | `UUID DEFAULT gen_random_uuid()` | `Mapped[uuid.UUID]` with `postgresql.UUID(as_uuid=True)` and `server_default=text("gen_random_uuid()")` | Works natively on PostgreSQL 18 |
| **Timestamps** | `TIMESTAMPTZ NOT NULL DEFAULT now()` | `Mapped[datetime]` with `DateTime(timezone=True)` | All UTC-aware |
| **JSONB payloads** | `raw_observations.raw_payload`, `lead_scores.factors`, `workspaces.settings` | `postgresql.JSONB` | Use `jsonb_path_ops` GIN index only where queried |
| **Partial unique indexes** | `business_field_values` (`WHERE is_current`), `lead_scores` (`WHERE is_current`) | `Index(..., unique=True, postgresql_where=text("is_current = true"))` | Supported directly in SQLAlchemy & Alembic |
| **Immutable raw observations** | Append-only `raw_observations`, unique `(workspace_id, payload_hash)` | Enforce via repository API (insert-only, no update method) + optional Postgres trigger blocking `UPDATE` of `raw_payload` | Permanent retention by default; `data_retention_policies` drives opt-in archival/purge job |
| **Tenant isolation** | `workspace_id` on every tenant table | `TenantMixin` + mandatory `workspace_id` parameter in service/repo methods + optional Postgres RLS later | Enforce `workspace_id` via FastAPI dependency and Celery task payload |
| **Queue sidecar** | `scrape_job_metadata` (no FK to `river_job`) | **Simplified**: `scrape_job_metadata` now tracks Celery `task_id` (String/UUID) + `status`, `keyword`, `params JSONB`, `result_count` — zero River tables needed in fresh Python deployments | Keep `scrape_results` as optional compatibility table if any legacy consumer reads it |
| **Existing auth tables** | `users`, `api_keys` (with nullable `workspace_id`), `admin_sessions`, `app_config`, `rate_limits` | Created cleanly in initial Alembic migration `0001_initial_schema.py` | Make `api_keys.workspace_id NOT NULL` for new Python-only deployments |
| **SQLite note** | Web runner used SQLite | Unified on **PostgreSQL** for API, Web UI, Admin, and Workers | Eliminates dual-database divergence |

**Core tables preserved (all 16+ from Step 2):**
1. `workspaces`, `workspace_members`, `users`, `api_keys`, `admin_sessions`, `app_config`, `rate_limits`
2. `scrape_job_metadata` (+ optional `scrape_results` compat)
3. `businesses`, `business_identities`, `business_merges`, `business_field_values`
4. `raw_observations`, `ingestion_errors`, `data_retention_policies`
5. `enrichment_runs`, `enrichment_records`, `verification_events`
6. `industry_profiles`, `industry_profile_rules`, `business_industry_assignments`
7. `lead_scores`, `lead_score_history`

---

## 7. Revised Implementation Roadmap (Module-by-Module)

Each phase ends with unit/integration tests, a clean report, and an approval gate before the next phase.

| Phase | Module | Deliverables | Verification |
|---|---|---|---|
| **P0** | **Foundation & Docker** | `python/pyproject.toml`, `core/` (config, db, logging, security), `Dockerfile`, `docker-compose.yml` (api, postgres, redis) | Container boots, `/health` returns 200, pytest/ruff/mypy run |
| **P1** | **Database & Alembic** | SQLAlchemy 2.0 models (all Step 2 tables), Alembic `0001_initial_schema.py`, seed script for default workspace/admin | Migrations up/down cleanly on Postgres, constraint & partial-index tests |
| **P2** | **Ingestion & Raw Storage** | `ingestion/sanitize.py`, `hashing.py`, `writer.py`, `service.py` (immutable `raw_observations`, `ingestion_errors`, optional `scrape_results` compat) | NUL sanitize tests, idempotent `payload_hash` dedup per workspace, immutability test |
| **P3** | **Python Scraping Engine** | `scraping/schemas.py`, `grid.py`, `parsers/`, `browser.py`, `search_fast.py`, `search_browser.py`, `place_browser.py`, `reviews.py`, `email_extractor.py`, Celery `scrape_tasks.py` | Fixture-based parser tests, grid math tests, mocked email/fast-mode tests, optional live smoke test |
| **P4** | **Normalization & Persistent Dedup** | `normalization/` (phone, url, address), `deduplication/` (identity chain, confidence-gated matcher, transactional resolver, `business_merges`) | Cross-job dedup tests, PlaceID→DataID→Cid priority tests, no-name-only-merge tests |
| **P5** | **Enrichment & Verification** | `enrichment/` (website probe, contact/social extraction, `EnrichmentRun`, `EnrichmentRecord`, `VerificationEvent`) | Mocked HTTP enrichment tests, provenance & append-only verification history tests |
| **P6** | **Industry Classification** | `classification/` (`IndustryProfile`, `IndustryProfileRule`, `BusinessIndustryAssignment`), global vs workspace profile scoping | Rule evaluation & tenant-isolation tests |
| **P7** | **Lead Scoring** | `scoring/` (weighted 0–100 model, `unknown != negative`, `factors JSONB`, `lead_score_history` append-only) | Unknown-handling math tests, score history & `is_current` uniqueness tests |
| **P8** | **API, Auth & Preserved Frontend** | `auth/` (API key + workspace scoping, session + 2FA, CSRF, Redis rate limit), `api/v1/`, `admin/`, `web/`, Jinja2-adapted templates, CSV/JSON export, `cli.py` | API contract tests, workspace isolation tests, auth/2FA tests, UI smoke check |
| **P9** | **Retention, Ops & Cutover** | `data_retention_policies` archival/purge Celery beat task, optional S3/LeadsDB integrations, final Docker Compose verification, runbook | Retention policy tests, end-to-end pipeline test, no-Go-dependency check |

---

## 8. Risks, Limitations & Migration Considerations

### Scraping Capabilities That May Be Unreliable or Irreproducible
1. **Extra reviews RPC (`gmaps/reviews.go`)**: Uses an undocumented Google Maps internal endpoint with session cookies and pagination tokens. It can break whenever Google changes request parameters or anti-bot checks. Mitigation: browser-context fetch first, HTTP fallback, DOM fallback, and treat missing extra reviews as partial enrichment rather than job failure.
2. **`APP_INITIALIZATION_STATE` & positional JSON arrays (`place.go`, `multiple.go`)**: Undocumented array indexes can shift without notice. Mitigation: isolate all positional parsing in `app/scraping/parsers/` with defensive `safe_get()` helpers and fixture-based regression tests.
3. **Google Maps anti-bot / CAPTCHA / rate limiting**: Headless Chromium from datacenter IPs gets throttled or blocked. Mitigation: proxy rotation, configurable concurrency, per-worker rate limits, and separating fast-mode (`httpx`) from browser-mode (Playwright).
4. **Google Maps ~120 results-per-search cap**: Inherent platform limit. Mitigation: reproduce `grid.py` bounding-box subdivision + persistent cross-job dedup in PostgreSQL.
5. **Email extraction (`emailjob.go`)**: Many business sites are JS-rendered SPAs or block bots, so HTTP-only `httpx` + regex misses emails or captures noisy ones (e.g. `noreply@`, image filenames). Mitigation: keep it optional, validate syntax, filter obvious junk domains, and record provenance/confidence.

### Scope Deliberately Deferred
- **Cloud worker provisioning & SSH terminal (`infra/digitalocean`, `infra/hetzner`, `ssh_tofu.go`, `terminal/ws`)**: High operational/security complexity unrelated to lead intelligence. Replace with horizontal scaling via Docker Compose / Kubernetes Celery workers.
- **Anonymous telemetry (`tlmt/`)**: Omitted.
- **Legacy `gmaps_jobs` gob queue (`postgres/provider.go`)**: Replaced by Celery + Redis.

### Operational & Migration Considerations
- **Go repo untouched**: All Python work lives under `python/`. No existing Go files, migrations, or docs are altered.
- **Existing Postgres data**: If migrating from a live Go deployment, an optional one-time import script can read `scrape_results.results` JSONB arrays and feed them through `ingestion/service.py` into `raw_observations` (defaulting to an assigned workspace), leaving `scrape_results` untouched.
- **Memory & Chromium stability**: Playwright Chromium leaks memory over long runs. Mitigation: Celery `worker_max_tasks_per_child` (e.g. 25–50 tasks) to recycle worker processes cleanly — equivalent to Go `ScraperManager.maxJobs`.
- **Raw retention default**: `raw_observations` are retained **permanently by default**. Purge/archival runs **only** when a workspace explicitly configures a `data_retention_policies` row (e.g. dry-run first, archive to S3 before delete).

---

## 9. Decisions Needed Before Starting P0

1. Confirm `python/` subdirectory inside this repo (keeping Go root untouched).
2. Confirm **Celery + Redis** as the background job queue.
3. Confirm preserving existing HTML/HTMX templates via **Jinja2** adaptation (no SPA rewrite).
4. Confirm deferring cloud provisioning (`infra/`) and telemetry (`tlmt/`).
5. Confirm permanent raw retention by default with opt-in `data_retention_policies`.
