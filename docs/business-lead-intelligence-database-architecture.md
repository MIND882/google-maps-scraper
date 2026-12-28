# Business Lead Intelligence Platform — Database Architecture (STEP 2)

> **Status:** DRAFT — awaiting approval. **No code or migrations have been written.**
> **Date:** 2026-12-28 · **Branch:** `arena/051a01bb-google-maps-scraper`
> **Scope:** STEP 2 only (design). STEP 3+ implementation starts after approval.

---

## 1. Baseline (what exists today — from STEP 1 audit, not repeated)

| Area | Current state |
|---|---|
| Engine | PostgreSQL 18, `pgx/v5`, `rubenv/sql-migrate` (embedded `migrations/*.sql`, table `migrations`) |
| SaaS tables | `river_job` (+ River support tables), `scrape_results`, `users`, `api_keys`, `app_config`, `admin_sessions`, `provisioned_resources`, `rate_limits` |
| SaaS write path | `POST /api/v1/scrape` → River `ScrapeJobArgs` → `ScrapeWorker` → scrapemate → `scraper.CentralWriter` → `pgSave()` writes **one JSONB array row per River job** into `scrape_results(job_id, keyword, results, result_count)` |
| Legacy standalone path | `postgres/resultwriter.go` writes `results(data JSONB)`; `postgres/provider.go` uses `gmaps_jobs` (gob payloads). These tables are **not** in `migrations/` |
| Scraper output | `gmaps.Entry` (~33 fields: `PlaceID`, `DataID`, `Cid`, `Link`, `Title`, `Category/Categories`, `Address`, `CompleteAddress`, `WebSite`, `Phone`, `PlusCode`, lat/lon, `ReviewCount/Rating`, `Emails`, reviews, images, …) |
| Dedup today | In-memory `deduper` (per-run hashmap only). No persistent dedup, no identity resolution |
| Tenancy today | **None.** `users`/`api_keys` exist, but jobs/results have no owner column; `ValidateAPIKey` returns a key ID that `scrapeHandler` discards. Any valid key sees all jobs |

**Design consequence:** all new tables are *additive*. `river_job`, `scrape_results`, and every existing table stay byte-for-byte compatible. New ingestion (STEP 3) will **dual-write** alongside `scrape_results` behind a flag, so rollback is trivial.

---

## 2. Design principles

1. **Raw is immutable.** `raw_observations.raw_payload` is append-only. Enrichment/cleaning never `UPDATE` it.
2. **One business, many observations.** Multiple jobs discovering the same place produce multiple observation rows pointing at one `businesses` row.
3. **Tenant-first.** Every new table carries `workspace_id`. All reads/writes are workspace-scoped (app-level enforcement now; optional Postgres RLS as defense-in-depth later).
4. **Everything has provenance.** Every derived/enriched value records *source, method, confidence, verification status, timestamps*.
5. **History is append-only.** Verification events and score computations are never overwritten; "current" is a pointer (`is_current`), not an update.
6. **Unknown ≠ negative.** Scoring treats missing data as *unknown* (excluded from denominator), never as a failing signal (STEP 7 detail).
7. **Additive migrations only.** No `ALTER`/`DROP` on existing tables except one nullable column (`api_keys.workspace_id`). No FK constraints into River-owned tables (jobs can be deleted without orphaning observations).

---

## 3. ER diagram

```mermaid
erDiagram
    users ||--o{ workspace_members : "member of"
    workspaces ||--o{ workspace_members : "has"
    users ||--o{ api_keys : "owns"
    workspaces ||--o{ api_keys : "scoped to"
    workspaces ||--o{ businesses : "owns"
    workspaces ||--o{ raw_observations : "owns"
    workspaces ||--o{ enrichment_runs : "owns"
    workspaces ||--o{ verification_events : "owns"
    workspaces ||--o{ lead_scores : "owns"
    workspaces ||--o{ industry_profiles : "owns (NULL = global)"
    businesses ||--o{ business_identities : "identified by"
    businesses ||--o{ raw_observations : "observed as"
    businesses ||--o{ business_field_values : "has values"
    businesses ||--o{ enrichment_runs : "enriched by"
    businesses ||--o{ enrichment_records : "has"
    businesses ||--o{ verification_events : "verified by"
    businesses ||--o{ business_industry_assignments : "classified as"
    businesses ||--o{ lead_scores : "scored as"
    businesses ||--o{ lead_score_history : "scored (history)"
    enrichment_runs ||--o{ enrichment_records : "produces"
    industry_profiles ||--o{ industry_profile_rules : "defines"
    industry_profiles ||--o{ business_industry_assignments : "classifies"
    industry_profiles ||--o{ lead_scores : "scores"
    river_job ||--o{ scrape_job_metadata : "described by"
    workspaces ||--o{ scrape_job_metadata : "owns"
    businesses ||--o{ business_merges : "survivor / merged"
```

`river_job` and `scrape_results` are **existing** tables (unchanged). `scrape_job_metadata` is a sidecar so we never alter River's tables.

---

## 4. Table definitions

Conventions: `id UUID PRIMARY KEY DEFAULT gen_random_uuid()` unless noted; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`; `updated_at` maintained by app; all timestamps `TIMESTAMPTZ` (UTC). `workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE` on every tenant table.

### 4.1 Tenant / workspace ownership

**`workspaces`** — the tenant root. One workspace per customer team.
`id`, `name`, `slug` (unique), `owner_user_id → users(id)`, `status` (`active|suspended|deleted`), `settings JSONB`, `created_at`, `updated_at`, `deleted_at` (soft delete).

**`workspace_members`** — `workspace_id`, `user_id → users(id)`, `role` (`owner|admin|member|viewer`), `created_at`. PK `(workspace_id, user_id)`.

**`api_keys.workspace_id`** *(only change to an existing table)* — `UUID NULL REFERENCES workspaces(id)`. `NULL` = legacy/global key (pre-workspace behavior, backward compatible). New keys are workspace-scoped.

**`scrape_job_metadata`** — queue-agnostic sidecar supporting both the Python **Celery** backend and coexistence with existing Go **River** jobs:
`id UUID PRIMARY KEY DEFAULT gen_random_uuid()`, `workspace_id`, `api_key_id → api_keys(id) NULL`, `celery_task_id TEXT NULL` (unique when not null), `river_job_id BIGINT NULL` (logical reference, **no FK** to `river_job`, unique when not null), `keyword`, `status`, `result_count`, `created_at`.
Lets STEP 3 / P1+ attribute every scrape job and observation to a workspace without touching River tables and without requiring River in Python-only deployments.

### 4.2 Business Master

**`businesses`** — the current best view of a real-world business (mutable; updated by cleaning/enrichment, never by overwriting raw).
`id`, `workspace_id`, `canonical_name`, `normalized_name` (lowercased, punctuation-stripped — STEP 4), `primary_category`, `categories TEXT[]`, `status` (`active|merged|archived`), `street`, `city`, `state`, `postal_code`, `country`, `latitude`, `longitude`, `phone_normalized` (E.164), `website_normalized`, `place_id`, `data_id`, `cid`, `plus_code`, `review_count`, `review_rating`, `first_seen_at`, `last_seen_at`, `observation_count`, `created_at`, `updated_at`, `deleted_at`.

### 4.3 Identity & deduplication

**`business_identities`** — ledger of every external key ever seen for a business.
`id`, `workspace_id`, `business_id → businesses(id)`, `identity_type` (`place_id|data_id|cid|link|plus_code|phone_name|geo_name`), `identity_value`, `source` (`google_maps|import|manual|enrichment`), `is_primary`, `confidence`, `first_seen_at`, `last_seen_at`, `observation_count`.
Unique `(workspace_id, identity_type, identity_value)` — one external key maps to exactly one business per workspace.

**`business_merges`** — merge audit trail: `id`, `workspace_id`, `survivor_business_id`, `merged_business_id`, `reason`, `merged_by` (`system|user_id`), `created_at`. Merged businesses get `status='merged'` and are excluded from default queries; their observations/values are repointed, never deleted.

### 4.4 Raw Observations (immutable)

**`raw_observations`** — one row per scraped `gmaps.Entry`, forever.
`id`, `workspace_id`, `business_id → businesses(id) NULL` (resolved async; `NULL` = unresolved), `scrape_job_id BIGINT NULL` (logical ref to `river_job.id`), `source` (`google_maps`), `source_job_id TEXT` (`Entry.ID` / `input_id`), `search_query`, `place_id`, `data_id`, `cid`, `link`, `raw_payload JSONB NOT NULL` (full sanitized `Entry` JSON), `payload_hash TEXT NOT NULL` (SHA-256 of canonical payload), `observed_at`, `ingested_at`, `ingestion_status` (`ingested|duplicate|failed`), `error_message NULL`.
**Rule:** no `UPDATE`/`DELETE` of `raw_payload` in application code (optional PostgreSQL `BEFORE UPDATE` trigger in P1 to hard-enforce immutability).
**Duplicate payload handling:** `UNIQUE (workspace_id, payload_hash)` prevents storing identical raw payloads twice. On ingestion, use `INSERT ... ON CONFLICT (workspace_id, payload_hash) DO NOTHING`; when a conflict occurs, do **not** insert a second row with `ingestion_status='duplicate'` — instead increment the duplicate-sighting counter (`businesses.observation_count` / `last_seen_at` and job metrics) and emit a structured log/audit event so every repeat sighting is tracked without breaking the unique constraint.

**`ingestion_errors`** — failed payloads for STEP 3 error handling: `id`, `workspace_id`, `scrape_job_id NULL`, `raw_payload JSONB`, `error_type`, `error_message`, `created_at`.

### 4.5 Field provenance (conflicting values preserved)

**`business_field_values`** — every observed/derived value for every field, with provenance.
`id`, `workspace_id`, `business_id`, `field_name` (`title|phone|website|address|category|rating|…`), `field_value TEXT`, `normalized_value TEXT NULL`, `source_type` (`raw_observation|enrichment|manual`), `source_id` (observation/enrichment id), `confidence`, `is_current BOOL`, `created_at`.
Partial unique `(business_id, field_name) WHERE is_current` — exactly one current value per field; losers remain as history.

### 4.6 Enrichment & verification

**`enrichment_runs`** — one row per enrichment execution: `id`, `workspace_id`, `business_id`, `provider` (`website_crawl|email_discovery|email_verification|phone_verification|social_discovery|tech_analysis|gstin_cin`), `status` (`queued|running|completed|failed|skipped`), `started_at`, `finished_at`, `error_message`, `metadata JSONB`.

**`enrichment_records`** — append-only enriched fields: `id`, `workspace_id`, `business_id`, `run_id → enrichment_runs(id)`, `field_name`, `field_value`, `normalized_value`, `source_url`, `source_type`, `verification_status` (`unverified|verified|invalid|unknown`), `confidence`, `observed_at`, `created_at`.

**`verification_events`** — append-only verification history: `id`, `workspace_id`, `business_id`, `field_name` (`email|phone|website`), `field_value`, `method` (`smtp|pattern|lookup|http|manual`), `result` (`valid|invalid|risky|unknown`), `detail JSONB`, `verified_at`, `created_at`.

### 4.7 Industry profiles

**`industry_profiles`** — configurable per industry: `id`, `workspace_id NULL` (`NULL` = global default profile), `name`, `slug`, `description`, `is_active`, `version INT`, `created_at`, `updated_at`. Unique `(workspace_id, slug, version)` (null-safe via `COALESCE` index).
Seed profiles (STEP 6): loan/financial agencies, digital marketing agencies, SaaS/software, real estate/interiors, + `other`.

**`industry_profile_rules`** — `id`, `profile_id → industry_profiles(id)`, `rule_type` (`required_field|category_match|keyword|scoring`), `field_name`, `operator`, `value`, `weight`, `config JSONB`, `sort_order`.

**`business_industry_assignments`** — `business_id`, `profile_id`, `confidence`, `assigned_by` (`auto|manual`), `created_at`. PK `(business_id, profile_id)`.

### 4.8 Lead scoring (0–100, explainable)

**`lead_scores`** — current score pointer: `id`, `workspace_id`, `business_id`, `profile_id`, `score NUMERIC(5,2)` (0–100), `grade` (`A|B|C|D`), `rule_version`, `factors JSONB` (per-factor contribution + `unknown` flags), `is_current BOOL`, `computed_at`, `created_at`. Partial unique `(business_id, profile_id) WHERE is_current`.
**Scoring indicates prospect priority, not creditworthiness** (documented in API/UI copy).

**`lead_score_history`** — append-only: `id`, `workspace_id`, `business_id`, `profile_id`, `score`, `grade`, `factors JSONB`, `rule_version`, `computed_at`. Every recompute inserts here and flips `lead_scores.is_current`.

### 4.9 Retention

**`data_retention_policies`** — per-workspace configurability: `workspace_id`, `data_type` (`raw_observations|enrichment|verification|scores|jobs`), `retain_days INT NULL` (`NULL` = retain indefinitely), `action` (`delete|anonymize|archive`), `updated_at`. Defaults: raw observations retained indefinitely (preservation requirement); purge is a background job, never inline.

---

## 5. Identity resolution & deduplication strategy

Resolution order per incoming observation (workspace-scoped):

1. **`place_id`** exact match in `business_identities` → reuse business.
2. **`data_id`** exact match → reuse.
3. **`cid`** exact match → reuse.
4. **`link`-derived cid / `plus_code`** → reuse.
5. **Fallback (STEP 4):** `normalized_name` + `phone_normalized`, or `normalized_name` + geo proximity (<100 m haversine) + address similarity → auto-link only above a confidence threshold; otherwise create a new business and flag for review. **Never merge on name alone.**

On first sight of a key: create `businesses` + `business_identities` rows. On repeat sightings: increment counters, update `last_seen_at`, insert a new `raw_observations` row (same business, new observation — this is how "multiple jobs discover the same business" is represented). Exact payload duplicates are short-circuited by `payload_hash`.

---

## 6. Indexes & relationships (summary)

- `businesses`: partial uniques `(workspace_id, place_id|data_id|cid) WHERE … IS NOT NULL`; `GIN(categories)`; `(workspace_id, normalized_name)`; `(workspace_id, city, primary_category)`; geo `(workspace_id, latitude, longitude)`; `(workspace_id, status) WHERE deleted_at IS NULL`.
- `raw_observations`: `(workspace_id, business_id, ingested_at)`; `(workspace_id, place_id|data_id|cid)`; `(workspace_id, payload_hash)` unique; `(scrape_job_id)`; `GIN(raw_payload)` (sparingly — JSONB GIN is expensive; prefer extracted columns for filtering).
- `business_field_values`: `(business_id, field_name)`; partial unique current pointer.
- `enrichment_records` / `verification_events`: `(business_id, field_name, created_at)`.
- `lead_scores` / `lead_score_history`: `(workspace_id, score DESC)` for dashboard ranking; `(business_id, computed_at)`.
- `scrape_job_metadata`: `(workspace_id, river_job_id)`.
- All FKs `ON DELETE CASCADE` from `workspaces`/`businesses` **except** `raw_observations.scrape_job_id` (no FK — observations survive job deletion) and `business_merges` (audit survives).

---

## 7. Data retention, deletion & legal erasure strategy

| Data | Default | Deletion |
|---|---|---|
| `raw_observations` | Retain indefinitely (`retain_days = NULL`) | Per-workspace `data_retention_policies`; purge/archive runs only via background job with audit log |
| `businesses` | Soft delete (`deleted_at`) | Hard delete only via workspace erasure or approved legal deletion request |
| Enrichment / verification / scores | Retain (history) | Same as businesses |
| `scrape_results` (legacy Go SaaS) | Unchanged behavior | Unchanged (job delete still removes its row) |
| Workspace erasure | — | `DELETE workspace` cascades all tenant data; River jobs untouched |

### Legal erasure & anonymization workflow
When a legally required deletion or data-subject erasure request is received:
1. **Per-business erasure:** inside a single transaction scoped to `workspace_id`, either hard-delete the business (cascading `business_identities`, `business_field_values`, `enrichment_records`, `verification_events`, `lead_scores`, `lead_score_history`) or **anonymize** personal/contact fields in place (`email`, `phone`, `owner_name`, and targeted keys in `raw_observations.raw_payload`) while preserving non-PII aggregate metrics and audit records.
2. **Per-workspace erasure:** soft-delete immediately (`workspaces.status='deleted'`, `deleted_at=now()`) to block access, then execute cascading deletion via a background job after the configured grace period.
3. **Audit trail:** record every retention purge and legal erasure event (who, when, scope, row counts, reason — without retaining the erased PII).

---

## 8. Migration plan (for STEP 3+ — not executed yet)

All migrations follow the existing convention: `migrations/YYYYMMDDHHMMSS_<slug>.sql` with `-- +migrate Up/Down`, applied by `migrations.Run()` (`rubenv/sql-migrate`). **Additive only.**

| Phase | Migration(s) | Notes |
|---|---|---|
| M1 | `create_workspaces_and_members` | `workspaces`, `workspace_members`, `api_keys.workspace_id NULL` |
| M2 | `create_business_master_and_identity` | `businesses`, `business_identities`, `business_merges` |
| M3 | `create_raw_observations` | `raw_observations`, `ingestion_errors`, `scrape_job_metadata` |
| M4 | `create_field_provenance` | `business_field_values` |
| M5 | `create_enrichment_and_verification` | `enrichment_runs`, `enrichment_records`, `verification_events` |
| M6 | `create_industry_profiles` | `industry_profiles`, `industry_profile_rules`, `business_industry_assignments` |
| M7 | `create_lead_scoring` | `lead_scores`, `lead_score_history` |
| M8 | `create_retention_policies` | `data_retention_policies` |

**Backfill:** create a default workspace, link existing `users`/`api_keys`, then a one-time idempotent job explodes existing `scrape_results.results` JSONB arrays into `raw_observations` (deduplicated by `payload_hash`).
**Dual-write (STEP 3):** `CentralWriter.pgSave` writes `scrape_results` (existing) **and** `raw_observations` in one transaction behind a feature flag.
**Cutover:** reads move to new tables; `scrape_results` becomes legacy read-only, then archived.
**Rollback:** flip the flag off — `scrape_results` was never stopped, so zero data loss. Down migrations drop only new tables.

---

## 9. Compatibility & non-goals

- ✅ Existing SaaS flows, API contracts, River queue, admin UI: untouched.
- ✅ Standalone CLI/file/S3/LeadsDB writers: untouched (new writer is an additional `scrapemate.ResultWriter`).
- ✅ `gmaps.Entry` struct: unchanged; raw payload is its JSON serialization.
- ❌ No changes to `river_job` or River support tables. ❌ No new external dependencies. ❌ No UI/API work in this step.

---

## 10. Approved Final Decisions

1. **Tenant root:** `workspaces` table (approved).
2. **Table naming:** plain names without prefixes (`businesses`, `raw_observations`, …) (approved).
3. **Primary keys:** `UUID` (`gen_random_uuid()`) for all new tables (approved).
4. **Initial tenant isolation:** application-level `workspace_id` enforcement on every query/mutation and Celery task payload (approved).
5. **PostgreSQL RLS:** deferred as a future hardening pass (approved).
6. **Raw data retention:** indefinite by default (`retain_days = NULL`), with configurable `data_retention_policies` and legally required deletion/anonymization workflows (approved).

---

## 11. SQLAlchemy 2.0 & Alembic Compatibility

All proposed PostgreSQL types, constraints, and indexes map directly to **SQLAlchemy 2.0** (synchronous `psycopg` driver for workers/API foundation) and **Alembic**:

| PostgreSQL Feature | SQLAlchemy 2.0 / Alembic Mapping | Notes |
|---|---|---|
| `UUID PRIMARY KEY DEFAULT gen_random_uuid()` | `Mapped[uuid.UUID]`, `postgresql.UUID(as_uuid=True)`, `server_default=text("gen_random_uuid()")` | Native on PostgreSQL 18 |
| `TIMESTAMPTZ NOT NULL DEFAULT now()` | `Mapped[datetime]`, `DateTime(timezone=True)`, `server_default=func.now()` | Store and return UTC-aware datetimes |
| `JSONB` | `postgresql.JSONB` | Use sparingly with GIN; prefer extracted indexed columns |
| `TEXT[]` | `postgresql.ARRAY(Text)` | Used for `businesses.categories` |
| Partial unique indexes (`WHERE is_current`) | `Index(..., unique=True, postgresql_where=text("is_current = true"))` | Review Alembic autogenerate diffs manually |
| Expression unique index (`COALESCE(workspace_id, ...)`) | `Index("uq_profiles", text("COALESCE(workspace_id, '00000000-0000-0000-0000-000000000000'::uuid)"), "slug", "version", unique=True)` | Review Alembic autogenerate diffs manually |
| `CHECK` constraints | `CheckConstraint(..., name="ck_...")` | Explicit names simplify downgrades |
| Immutability trigger on `raw_observations.raw_payload` | Optional `op.execute(...)` in Alembic migration (P1) | Blocks accidental `UPDATE` of raw evidence |

---

## Appendix A — Proposed DDL (for review only — NOT applied)

```sql
-- +migrate Up
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE workspaces (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended','deleted')),
    settings JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ
);

CREATE TABLE workspace_members (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('owner','admin','member','viewer')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, user_id)
);

ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS workspace_id UUID REFERENCES workspaces(id) ON DELETE SET NULL;
CREATE INDEX idx_api_keys_workspace ON api_keys(workspace_id) WHERE workspace_id IS NOT NULL;

CREATE TABLE scrape_job_metadata (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    api_key_id INTEGER REFERENCES api_keys(id) ON DELETE SET NULL,
    celery_task_id TEXT,
    river_job_id BIGINT,
    keyword TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    result_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_scrape_job_metadata_celery ON scrape_job_metadata(celery_task_id) WHERE celery_task_id IS NOT NULL;
CREATE UNIQUE INDEX uq_scrape_job_metadata_river  ON scrape_job_metadata(river_job_id)   WHERE river_job_id IS NOT NULL;
CREATE INDEX idx_scrape_job_metadata_workspace ON scrape_job_metadata(workspace_id, created_at DESC);

CREATE TABLE businesses (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    canonical_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL DEFAULT '',
    primary_category TEXT,
    categories TEXT[] NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','merged','archived')),
    street TEXT, city TEXT, state TEXT, postal_code TEXT, country TEXT,
    latitude DOUBLE PRECISION, longitude DOUBLE PRECISION,
    phone_normalized TEXT, website_normalized TEXT,
    place_id TEXT, data_id TEXT, cid TEXT, plus_code TEXT,
    review_count INTEGER NOT NULL DEFAULT 0,
    review_rating DOUBLE PRECISION,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    observation_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX uq_businesses_place ON businesses(workspace_id, place_id) WHERE place_id IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX uq_businesses_data  ON businesses(workspace_id, data_id)  WHERE data_id  IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX uq_businesses_cid   ON businesses(workspace_id, cid)      WHERE cid      IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX idx_businesses_name ON businesses(workspace_id, normalized_name);
CREATE INDEX idx_businesses_geo  ON businesses(workspace_id, city, primary_category) WHERE deleted_at IS NULL;
CREATE INDEX idx_businesses_active ON businesses(workspace_id, status) WHERE deleted_at IS NULL;

CREATE TABLE business_identities (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    identity_type TEXT NOT NULL CHECK (identity_type IN ('place_id','data_id','cid','link','plus_code','phone_name','geo_name')),
    identity_value TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'google_maps',
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    observation_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE (workspace_id, identity_type, identity_value)
);

CREATE TABLE business_merges (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    survivor_business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    merged_business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    reason TEXT NOT NULL DEFAULT '',
    merged_by TEXT NOT NULL DEFAULT 'system',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE raw_observations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID REFERENCES businesses(id) ON DELETE SET NULL,
    scrape_job_id BIGINT,
    source TEXT NOT NULL DEFAULT 'google_maps',
    source_job_id TEXT NOT NULL DEFAULT '',
    search_query TEXT NOT NULL DEFAULT '',
    place_id TEXT, data_id TEXT, cid TEXT, link TEXT,
    raw_payload JSONB NOT NULL,
    payload_hash TEXT NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingestion_status TEXT NOT NULL DEFAULT 'ingested' CHECK (ingestion_status IN ('ingested','duplicate','failed')),
    error_message TEXT
);
CREATE UNIQUE INDEX uq_observations_hash ON raw_observations(workspace_id, payload_hash);
CREATE INDEX idx_observations_business ON raw_observations(workspace_id, business_id, ingested_at DESC);
CREATE INDEX idx_observations_keys ON raw_observations(workspace_id, place_id) WHERE place_id IS NOT NULL;
CREATE INDEX idx_observations_data ON raw_observations(workspace_id, data_id) WHERE data_id IS NOT NULL;
CREATE INDEX idx_observations_cid ON raw_observations(workspace_id, cid) WHERE cid IS NOT NULL;
CREATE INDEX idx_observations_job ON raw_observations(scrape_job_id) WHERE scrape_job_id IS NOT NULL;

CREATE TABLE ingestion_errors (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    scrape_job_id BIGINT,
    raw_payload JSONB,
    error_type TEXT NOT NULL DEFAULT 'unknown',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE business_field_values (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    field_name TEXT NOT NULL,
    field_value TEXT NOT NULL,
    normalized_value TEXT,
    source_type TEXT NOT NULL CHECK (source_type IN ('raw_observation','enrichment','manual')),
    source_id UUID,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    is_current BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_field_current ON business_field_values(business_id, field_name) WHERE is_current;
CREATE INDEX idx_field_values ON business_field_values(business_id, field_name, created_at DESC);

CREATE TABLE enrichment_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','completed','failed','skipped')),
    started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ,
    error_message TEXT,
    metadata JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE enrichment_records (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    run_id UUID REFERENCES enrichment_runs(id) ON DELETE SET NULL,
    field_name TEXT NOT NULL,
    field_value TEXT NOT NULL,
    normalized_value TEXT,
    source_url TEXT,
    source_type TEXT NOT NULL DEFAULT 'enrichment',
    verification_status TEXT NOT NULL DEFAULT 'unverified' CHECK (verification_status IN ('unverified','verified','invalid','unknown')),
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_enrichment_business ON enrichment_records(business_id, field_name, created_at DESC);

CREATE TABLE verification_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    field_name TEXT NOT NULL CHECK (field_name IN ('email','phone','website')),
    field_value TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'pattern',
    result TEXT NOT NULL DEFAULT 'unknown' CHECK (result IN ('valid','invalid','risky','unknown')),
    detail JSONB NOT NULL DEFAULT '{}',
    verified_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_verification_business ON verification_events(business_id, field_name, verified_at DESC);

CREATE TABLE industry_profiles (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_profiles ON industry_profiles(COALESCE(workspace_id, '00000000-0000-0000-0000-000000000000'::uuid), slug, version);

CREATE TABLE industry_profile_rules (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    profile_id UUID NOT NULL REFERENCES industry_profiles(id) ON DELETE CASCADE,
    rule_type TEXT NOT NULL CHECK (rule_type IN ('required_field','category_match','keyword','scoring')),
    field_name TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT 'exists',
    value TEXT NOT NULL DEFAULT '',
    weight DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    config JSONB NOT NULL DEFAULT '{}',
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_profile_rules ON industry_profile_rules(profile_id, sort_order);

CREATE TABLE business_industry_assignments (
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    profile_id UUID NOT NULL REFERENCES industry_profiles(id) ON DELETE CASCADE,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    assigned_by TEXT NOT NULL DEFAULT 'auto' CHECK (assigned_by IN ('auto','manual')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, profile_id)
);

CREATE TABLE lead_scores (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    profile_id UUID NOT NULL REFERENCES industry_profiles(id) ON DELETE CASCADE,
    score NUMERIC(5,2) NOT NULL CHECK (score >= 0 AND score <= 100),
    grade TEXT NOT NULL DEFAULT 'D' CHECK (grade IN ('A','B','C','D')),
    rule_version INTEGER NOT NULL DEFAULT 1,
    factors JSONB NOT NULL DEFAULT '{}',
    is_current BOOLEAN NOT NULL DEFAULT TRUE,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_scores_current ON lead_scores(business_id, profile_id) WHERE is_current;
CREATE INDEX idx_scores_rank ON lead_scores(workspace_id, score DESC) WHERE is_current;

CREATE TABLE lead_score_history (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    profile_id UUID NOT NULL REFERENCES industry_profiles(id) ON DELETE CASCADE,
    score NUMERIC(5,2) NOT NULL CHECK (score >= 0 AND score <= 100),
    grade TEXT NOT NULL DEFAULT 'D' CHECK (grade IN ('A','B','C','D')),
    factors JSONB NOT NULL DEFAULT '{}',
    rule_version INTEGER NOT NULL DEFAULT 1,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_score_history ON lead_score_history(business_id, computed_at DESC);

CREATE TABLE data_retention_policies (
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    data_type TEXT NOT NULL CHECK (data_type IN ('raw_observations','enrichment','verification','scores','jobs')),
    retain_days INTEGER,
    action TEXT NOT NULL DEFAULT 'delete' CHECK (action IN ('delete','anonymize','archive')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, data_type)
);

-- +migrate Down
DROP TABLE IF EXISTS data_retention_policies;
DROP TABLE IF EXISTS lead_score_history;
DROP TABLE IF EXISTS lead_scores;
DROP TABLE IF EXISTS business_industry_assignments;
DROP TABLE IF EXISTS industry_profile_rules;
DROP TABLE IF EXISTS industry_profiles;
DROP TABLE IF EXISTS verification_events;
DROP TABLE IF EXISTS enrichment_records;
DROP TABLE IF EXISTS enrichment_runs;
DROP TABLE IF EXISTS business_field_values;
DROP TABLE IF EXISTS ingestion_errors;
DROP TABLE IF EXISTS raw_observations;
DROP TABLE IF EXISTS business_merges;
DROP TABLE IF EXISTS business_identities;
DROP TABLE IF EXISTS businesses;
DROP TABLE IF EXISTS scrape_job_metadata;
ALTER TABLE api_keys DROP COLUMN IF EXISTS workspace_id;
DROP TABLE IF EXISTS workspace_members;
DROP TABLE IF EXISTS workspaces;
```

---

*End of STEP 2 design. Awaiting approval before any code or migration is written.*
