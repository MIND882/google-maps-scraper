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

The `Dockerfile` provisions Browser Mode in four ordered steps, and the build itself
fails if any of them is wrong:

```dockerfile
ENV PYTHONPATH=/app                     # scripts run as python ./scripts/x.py
RUN apt-get install -y --no-install-recommends libatomic1 libstdc++6  # BEFORE any playwright CLI
RUN pip install ".[scraping]"                 # installs the pinned Playwright package
COPY scripts ./scripts                  # tooling first: preflight needs no app/
RUN python ./scripts/playwright_preflight.py  # driver can start? (fails early if not)
RUN python -m playwright install --with-deps chromium   # matching browser + OS libs
COPY app ./app                          # app code BEFORE the self-check (it imports app/)
RUN python ./scripts/browser_selfcheck.py     # real launch + render, or build fails
```

**Why `COPY app ./app` must precede the self-check.** `browser_selfcheck.py` verifies the
*application's* container-safe launch helper, so it imports `app.scraping.browser`. If the
check runs before the code is copied, the build fails with
`SELF-CHECK FAIL: application package not importable (No module named 'app')` (exit code 7).
Note that `PYTHONPATH` alone cannot fix that — the files must exist in the layer first.
`python -m playwright ...` and the preflight do not import `app`, which is why they pass
even when this ordering is wrong.

**Why `libatomic1` must be installed first.** `playwright install --with-deps` is not
Python code — it execs Playwright's bundled native driver (`playwright/driver/node`),
which declares `NEEDED libatomic.so.1`. Debian's `python:*-slim` images do not ship
libatomic, so on a slim base the driver cannot start and the build dies with:

```
playwright/driver/node: error while loading shared libraries: libatomic.so.1
```

This is self-blocking: `--with-deps` needs the driver working in order to learn which
apt packages to install, so it can never repair the library the driver itself requires.
Install it with plain `apt-get` **before** the first Playwright command — which is what
the first `RUN` above does. `scripts/playwright_preflight.py` asserts this invariant at
build time (exit 4 names the missing library and the exact apt package), so a future
base-image change fails with a clear message instead of a loader error.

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
docker compose exec api python scripts/playwright_preflight.py  # driver libs OK?
docker compose exec api python scripts/browser_selfcheck.py     # launch + render, no network
docker compose exec api python scripts/scrape_mode_smoke.py     # Fast + Browser, live Google
```

`playwright_preflight.py` exits non-zero unless the bundled Node driver actually starts
(it runs `driver/node --version` and probes every `NEEDED` library), so it catches the
`libatomic.so.1` bootstrap failure before `--with-deps` can hit it.
`browser_selfcheck.py` exits non-zero unless Chromium actually starts **and** renders a
page (`set_content` + title + locator + `page.evaluate`), so it cannot pass on imports
alone. `scrape_mode_smoke.py` distinguishes `OK / EMPTY / BLOCKED / FAIL` and only
returns non-zero for a genuine code/runtime failure — a host with no internet egress
reports `BLOCKED`, not a false failure.

### Troubleshooting

| Error cause (shown in the message) | Symptom | Fix |
|---|---|---|
| *(exit 7, not a browser cause)* | `SELF-CHECK FAIL: application package not importable (No module named 'app')` during `docker build` | Build-layer ordering, not Playwright: `COPY app ./app` must precede `RUN python ./scripts/browser_selfcheck.py`, and `ENV PYTHONPATH=/app` must be set (a script run as `python ./scripts/x.py` gets the *script* dir on `sys.path`, not the project root) |
| `node_driver_unusable` | `playwright/driver/node: error while loading shared libraries: libatomic.so.1` during `docker build` | Install the bootstrap library **before** any Playwright command: `apt-get install -y --no-install-recommends libatomic1 libstdc++6` (the image does this; `--with-deps` cannot self-heal it). Verify with `python scripts/playwright_preflight.py` |
| `playwright_not_installed` | `No module named 'playwright'` | Image was built without the extra: rebuild with `docker compose build --no-cache api`; locally `pip install ".[scraping]"` |
| `browser_not_installed` | `Executable doesn't exist at /ms-playwright/chromium-<rev>/…` | `docker compose exec api python -m playwright install --with-deps chromium`, or rebuild. A `PLAYWRIGHT_BROWSERS_PATH` mismatch between build and runtime causes this too |
| `missing_os_libraries` | `error while loading shared libraries: libnss3.so` | Rebuild (the image uses `--with-deps`); on a host: `python -m playwright install-deps chromium` |
| `sandbox_denied` | `Running as root without --no-sandbox is not supported` | Keep `BROWSER_NO_SANDBOX` unset (auto-detect), or set it to `true` explicitly |
| `browser_crashed` | tab/process crashes, `Target page … has been closed`, SIGBUS/SIGSEGV | Keep `BROWSER_DISABLE_DEV_SHM=true`, and/or run the container with `--shm-size=1g`; raise its memory limit |
| `launch_timeout` | launch hangs | Increase `BROWSER_LAUNCH_TIMEOUT_MS`; check CPU/memory limits on the worker container |

If Google changes the Maps DOM you will see `EMPTY` (browser launched, zero results)
rather than an error — that is a parser issue, not a browser provisioning issue.

### When Browser Mode returns EMPTY (0 links / no place payload)

Provisioning errors raise; EMPTY means Google answered with something that is not a results
page. Since this milestone the two paths are diagnosed, not guessed:

* `scripts/scrape_mode_smoke.py` separates `OK / EMPTY / BLOCKED / FAIL`.
* `discover_place_links_detailed()` returns the captured page state (`results`, `consent`,
  `blocked`, `app_shell`, `empty_page`, `unknown`) plus HTML counts, so an empty list
  carries an explanation.
* `consent` and `blocked` raise instead of silently returning nothing.
* `scripts/browser_diagnostics.py` captures the real evidence into HTML + screenshot +
  `report.json` (HTTP status, selector battery, `APP_INITIALIZATION_STATE` shape):

```bash
docker compose exec api python scripts/browser_diagnostics.py --mode search \
  --keyword "dentist mumbai" --out /tmp/diag
docker compose exec api python scripts/browser_diagnostics.py --mode place \
  --url "https://www.google.com/maps/place/..." --out /tmp/diag
```

Run it twice: once as-is and once with `--no-context` to see the effect of sending
Playwright's default `HeadlessChrome` UA with no `Accept-Language`.

Two defects were found this way (and are covered by `tests/test_browser_extraction.py`
against representative fixtures):

1. **Race, not layout drift.** The port queried the DOM immediately after
   `wait_until="domcontentloaded"`. `/maps/search` is a client-rendered SPA, so
   `div[role=feed]` does not exist yet — zero links regardless of selectors. Fixed by
   waiting for the feed (`wait_for_selector`) before collecting.
2. **Place payload read from the wrong location.** `gmaps/place.go` looks for the `)]}'`
   string inside the *nested* arrays of `APP_INITIALIZATION_STATE[3]` at index **6** then
   **5**; the Python port scanned `APP_INITIALIZATION_STATE[3]` itself, a shape Google does
   not emit, so it always returned null. Fixed by porting the Go lookup and keeping the old
   shape as a fallback; extraction now also waits and retries like the Go job.

Also ported from the reference implementation: consent-interstitial dismissal
(`clickRejectCookiesIfRequired`) and a desktop UA + `Accept-Language` + locale context
matching what Fast Mode already sends. The result selector itself
(`div[role=feed] div[jsaction]>a`) is unchanged — it is still identical to the Go
reference, and the fixtures show it matches a rendered feed.

If `browser_diagnostics.py` reports `app_shell` after the 8 second wait, the markup
genuinely changed: the `selector_counts` block in `report.json` shows which selectors still
match, and that — not guesswork — drives the selector update.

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
