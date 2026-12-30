# Business Lead Intelligence Platform — Operations & Deployment Runbook

## 1. Local Startup (Docker Compose)

```bash
cd python
cp .env.example .env
# Edit .env with strong credentials for non-local environments
docker compose up --build -d
docker compose exec api alembic upgrade head
```

Health checks:
- `GET http://localhost:8000/health` (liveness)
- `GET http://localhost:8000/health/db` (database readiness)
- `GET http://localhost:8000/docs` (OpenAPI documentation)
- Dashboard views: `/dashboard`, `/leads`, `/raw`, `/scraping`

## 1b. Seed Default Industry Profiles & Scoring Rules (P11)

Global (`workspace_id = NULL`) active `IndustryProfile` rows with explainable
classification rules (Google Maps category → profile) and transparent 0–100
scoring-factor weights are provisioned by an **idempotent seed command**. Run it
once after the initial migration (and again any time you change the defaults). It
is safe to execute repeatedly — existing profiles are updated in place, never
duplicated, and existing raw observations / business records are preserved.

```bash
# inside the api container (console script registered by pyproject.toml)
docker compose exec api leadpulse-seed

# equivalent, no install step required
docker compose exec api python -m app.seeding.seed_profiles
```

The command:
1. Seeds/refreshes all default profiles and their rules.
2. Reprocesses existing businesses that lack an industry assignment and generates
   their current lead scores (workspace-scoped, per-business failure isolation).

If you already have raw businesses but the Qualified Leads view is empty, run the
seed command above to classify them and populate scores.

## 2. Running Celery Workers

```bash
celery -A app.workers.celery_app worker --loglevel=info -Q scraping
```

Playwright browser scraping is bundled in the API image (see §2b). For a host install:
```bash
pip install ".[scraping]"
python -m playwright install --with-deps chromium
```

## 2b. Browser Mode (Playwright Chromium) Setup

Both advertised modes are supported by the API image: **Fast Mode (HTTPX)** needs no
browser, **Browser Mode (Playwright)** needs Chromium plus its system libraries.

The `Dockerfile` provisions Browser Mode in three steps, and the build itself fails if
any of them is wrong:

```dockerfile
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright   # shared by build and runtime
RUN pip install ".[scraping]"                 # installs the pinned Playwright package
RUN python -m playwright install --with-deps chromium   # matching browser + OS libs
RUN python ./scripts/browser_selfcheck.py     # real launch + render, or build fails
```

Version compatibility is guaranteed by construction: Playwright downloads the exact
Chromium revision its own version expects (`playwright==1.66.1` → Chromium r1260 /
Chrome for Testing 161.0.8219.4). Never install a browser from a different Playwright
version, and never pre-bake browsers from an unrelated base image.

Container-specific launch flags are applied automatically by
`app/scraping/browser.py` — the API image runs as root and Docker gives `/dev/shm`
only 64 MB, so Chromium needs `--no-sandbox` and `--disable-dev-shm-usage`. These are
**not** hardcoded at the call sites; they are decided per environment:

| Setting (env) | Default | Effect |
|---|---|---|
| `BROWSER_HEADLESS` | `true` | Headless launches (required in containers) |
| `BROWSER_NO_SANDBOX` | unset = auto | Auto-enables `--no-sandbox` when running as root or inside a container; set `false` only if you run Chromium as an unprivileged user with user namespaces enabled |
| `BROWSER_DISABLE_DEV_SHM` | `true` | Adds `--disable-dev-shm-usage`; leave on unless you mount a large `/dev/shm` |
| `BROWSER_EXECUTABLE_PATH` | unset | Point at a system Chromium instead of the Playwright-managed build |
| `BROWSER_LAUNCH_TIMEOUT_MS` | `60000` | Launch timeout |

### Smoke tests

```bash
# Build + verify both modes end to end (uses throwaway containers; compose/volumes untouched)
cd python && ./scripts/docker_scrape_smoke.sh

# Already-built image, verification only
SKIP_BUILD=1 ./scripts/docker_scrape_smoke.sh

# Inside a running stack
docker compose exec api python scripts/browser_selfcheck.py     # launch + render, no network
docker compose exec api python scripts/scrape_mode_smoke.py     # Fast + Browser, live Google
```

`browser_selfcheck.py` exits non-zero unless Chromium actually starts **and** renders a
page (`set_content` + title + locator + `page.evaluate`), so it cannot pass on imports
alone. `scrape_mode_smoke.py` distinguishes `OK / EMPTY / BLOCKED / FAIL` and only
returns non-zero for a genuine code/runtime failure — a host with no internet egress
reports `BLOCKED`, not a false failure.

### Troubleshooting

| Error cause (shown in the message) | Symptom | Fix |
|---|---|---|
| `playwright_not_installed` | `No module named 'playwright'` | Image was built without the extra: rebuild with `docker compose build --no-cache api`; locally `pip install ".[scraping]"` |
| `browser_not_installed` | `Executable doesn't exist at /ms-playwright/chromium-<rev>/…` | `docker compose exec api python -m playwright install --with-deps chromium`, or rebuild. A `PLAYWRIGHT_BROWSERS_PATH` mismatch between build and runtime causes this too |
| `missing_os_libraries` | `error while loading shared libraries: libnss3.so` | Rebuild (the image uses `--with-deps`); on a host: `python -m playwright install-deps chromium` |
| `sandbox_denied` | `Running as root without --no-sandbox is not supported` | Keep `BROWSER_NO_SANDBOX` unset (auto-detect), or set it to `true` explicitly |
| `browser_crashed` | tab/process crashes, `Target page … has been closed`, SIGBUS/SIGSEGV | Keep `BROWSER_DISABLE_DEV_SHM=true`, and/or run the container with `--shm-size=1g`; raise its memory limit |
| `launch_timeout` | launch hangs | Increase `BROWSER_LAUNCH_TIMEOUT_MS`; check CPU/memory limits on the worker container |

If Google changes the Maps DOM you will see `EMPTY` (browser launched, zero results)
rather than an error — that is a parser issue, not a browser provisioning issue.

### Image size note

Browser Mode adds roughly 500 MB (Chromium + headless shell + ffmpeg + libraries). If a
deployment only ever uses Fast Mode, build that image from a target that omits the
browser layer — but do **not** remove `pip install ".[scraping]"`, since both modes are
advertised platform features.

## 3. Backup & Recovery (Never Delete Volumes in Production)

```bash
# Logical backup
pg_dump -Fc -U postgres lead_intelligence > lead_intelligence_$(date +%F).dump

# Restore into a target database
pg_restore -d lead_intelligence_restore lead_intelligence_YYYY-MM-DD.dump
```

## 4. Raw Data Retention & Legal Erasure

- By default, `raw_observations` are retained **indefinitely** (`data_retention_policies.retain_days = NULL`).
- The database trigger `trg_raw_observations_immutable_payload` blocks accidental `UPDATE` of `raw_observations.raw_payload`.
- For legally required erasure, follow the workspace-scoped hard-delete or anonymization workflow documented in `docs/business-lead-intelligence-database-architecture.md` §7.

## 5. Production Deployment Requirements

- Replace default signing secret derivation in `app/auth/security.py` with a strong env-injected `SECRET_KEY`.
- Terminate TLS at a reverse proxy (Caddy/Nginx/Cloud LB) and run behind strict CORS/CSRF/rate-limit rules.
- Set `LOG_JSON=true`, `APP_ENV=production`, `APP_DEBUG=false`.
- Run live PostgreSQL 18, Redis, and Celery integration tests before marking any release production-ready.
