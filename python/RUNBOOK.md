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

## 2c. Live Scraping Monitor (P14) — Deploy & Verify

Durable job events, derived progress and worker heartbeats, exposed as snapshot endpoints plus a
resumable SSE stream, and rendered at `/monitor`. It needs **no new infrastructure**: PostgreSQL
(already required), the existing Celery worker, and the existing API process. Nothing changes
Fast Mode, Browser Mode or any existing table.

### Deploy

```bash
cd python
docker compose up --build -d
docker compose exec api alembic upgrade head        # applies 0003_scrape_job_monitoring
docker compose exec api alembic current             # expect 0003_scrape_job_monitoring (head)
```

Optional settings (all already defaulted in `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `MONITOR_ENABLED` | `true` | `false` makes every monitor endpoint answer 503 |
| `MONITOR_SSE_POLL_SECONDS` | `1.0` | how often a stream reads for new rows |
| `MONITOR_SSE_BATCH_SIZE` | `200` | rows per read; also caps a snapshot's event tail |
| `MONITOR_SSE_MAX_SECONDS` | `900` | per-stream window; the browser re-tickets and resumes |
| `MONITOR_SSE_KEEPALIVE_POLLS` | `5` | idle polls between `: keep-alive` comment frames |
| `MONITOR_STREAM_TICKET_TTL_SECONDS` | `300` | lifetime of the EventSource read credential |
| `MONITOR_WORKER_STALE_SECONDS` | `90` | a worker with no heartbeat this long is stale (DB clock) |
| `MONITOR_EVENT_RETENTION_DAYS` | `14` | pruning target for the append-only event table |

Start a worker (the API image ships Celery and Chromium):

```bash
docker compose exec -d api celery -A app.workers.celery_app worker --loglevel=info \
  -Q scraping --concurrency=2
docker compose exec api celery -A app.workers.celery_app inspect ping   # worker reachable
```

### Verify without a scraping job (structure)

Open **http://localhost:8000/monitor** and log in. Then, with a real access token:

```bash
WS=<your workspace uuid>
TOK=<access token from the browser's localStorage key lp_access_token>

curl -s -H "Authorization: Bearer $TOK" "http://localhost:8000/api/v1/monitor/summary?workspace_id=$WS"
curl -s -H "Authorization: Bearer $TOK" "http://localhost:8000/api/v1/monitor/jobs?workspace_id=$WS" | head -c 400
curl -s -H "Authorization: Bearer $TOK" "http://localhost:8000/api/v1/monitor/workers?workspace_id=$WS"
```

Unauthenticated calls must return 401, a non-member 403, and a malformed ticket 401:

```bash
curl -s -o /dev/null -w "%{http_code}\n" "http://localhost:8000/api/v1/monitor/events?workspace_id=$WS"
curl -s "http://localhost:8000/api/v1/monitor/events?workspace_id=$WS&ticket=garbage"
```

### Verify the stream, including replay

```bash
TICKET=$(curl -s -X POST -H "Authorization: Bearer $TOK" \
  "http://localhost:8000/api/v1/monitor/ticket?workspace_id=$WS" | python -c "import sys,json;print(json.load(sys.stdin)['ticket'])")

# 1. live tail (Ctrl-C to stop)
curl -N -H "Authorization: Bearer $TOK" \
  "http://localhost:8000/api/v1/monitor/events?workspace_id=$WS"

# 2. same stream through a ticket, as the browser does
curl -N "http://localhost:8000/api/v1/monitor/events?workspace_id=$WS&ticket=$TICKET"

# 3. replay from a cursor via the protocol header: must start strictly AFTER seq 5
curl -N -H "Authorization: Bearer $TOK" -H "Last-Event-ID: 5" \
  "http://localhost:8000/api/v1/monitor/events?workspace_id=$WS"
```

Acceptance for (3): no `id:` line ≤ 5 appears, and the first frame carries the next persisted
cursor. Repeating the request must yield the identical sequence — that is the reconnect contract
the dashboard depends on.

### Verify with a real job (this is L4 — required before claiming live monitoring works)

```bash
# workspace_id is part of the JSON body for POST /scrape (no query parameter)
curl -s -X POST "http://localhost:8000/api/v1/scrape" \
  -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" \
  -d '{"workspace_id":"'"$WS"'","keyword":"dentist mumbai","fast_mode":true,"max_depth":1}'   | python -c "import sys,json;d=json.load(sys.stdin);print('job', d['id'], d['status'])"
```

Watch `http://localhost:8000/monitor` and confirm **all** of these:

1. The queued job appears with a status badge, and a running single-keyword job shows a
   **moving indeterminate bar with its reason** — not a percentage.
2. `Active queries` and `Businesses collected` rise as the worker progresses.
3. The activity feed shows timestamped `task_received` → `request_started` →
   `request_completed` → `observations_saved` → `businesses_collected` → `job_completed`.
4. A worker card turns online within one poll and reports started/finished counters.
5. **Refresh the page mid-job**: counters and feed reconstruct identically (they come from
   PostgreSQL, not from browser state), with no duplicated feed rows.
6. **Restart the API container mid-job** (`docker compose restart api`): the stream reconnects,
   resumes from the last cursor, and shows no gap or repeat.
7. Submit two jobs at once: both appear, each with its own progress, and the single feed carries
   events for both (job ids are shown per row).
8. Fail a job deliberately (e.g. an unreachable site with `extract_email` or a bad keyword) and
   confirm `query_failed` / `job_failed` reach the feed at error level and `Failed queries` rises.
9. Kill the worker (`docker compose exec api pkill -f "celery -A"`) and confirm the card turns
   offline/stale after `MONITOR_WORKER_STALE_SECONDS` using the **database** clock.
10. Finally: `SELECT count(*) FROM scrape_job_events WHERE workspace_id = '<ws>';` should match the
    feed length ceiling, and pruning is governed by `MONITOR_EVENT_RETENTION_DAYS`.

### Status

L1 (event store, progress derivation, heartbeats), L2 (endpoints + SSE) and L3 (`/monitor`) are
implemented and covered by automated tests — 53 API tests and 35 UI tests, the UI ones executing
the page's real JavaScript in Node. **None of it has been observed against a live PostgreSQL
scraping job**: the development sandbox has no PostgreSQL server and no Docker. Steps 1–10 above
are the outstanding verification, and "live monitoring works" should not be considered claimed
until they pass on a real host.

## 2d. Go Scraping Engine (P15) — Deploy & Verify

The platform can ask Google for places two ways: the Python ports (`app/scraping/`, the default)
or the repository's Go binary as a subprocess. `SCRAPE_ENGINE=auto` — the shipped default — uses the
Go engine only when a binary is present **and** answers `-version`, so nothing about the current
deployment changes until you stage one. Design, semantics and the honest verification boundary are
in `docs/go-scraping-engine.md`; the source findings that shaped it are in `docs/go-engine-audit.md`.

### Deploy

The image builds fine without the engine (the layer branches on the file). To include it:

```bash
# from the repository root — needs Go >= 1.26 or Docker, not both
python/scripts/build_go_engine.sh                 # local go build, else docker build --target builder
python/scripts/build_go_engine.sh --check         # what is staged, and its version string
python/scripts/build_go_engine.sh --browsers      # also extract the engine's own Chromium tree
cd python && docker compose build && docker compose up -d
docker compose exec api python ./scripts/go_engine_preflight.py   # can this host run it?
```

Then decide the mode and restart:

```bash
# in .env / compose environment
SCRAPE_ENGINE=auto          # Go if the probe succeeds, Python otherwise (safe)
SCRAPE_ENGINE=go            # require Go: a missing binary fails the job instead of hiding it
GO_ENGINE_CONCURRENCY=1     # each unit is another Chromium crawl of Google; this is the 429 lever
GO_ENGINE_FALLBACK_TO_PYTHON=true   # crashes only — a detected 429 NEVER retries elsewhere
docker compose up -d && docker compose exec -d api celery -A app.workers.celery_app \
  worker --loglevel=info -Q scraping --concurrency=2
```

`GET /api/v1/monitor/engine` reports availability plus today's runs by outcome, and `/monitor`
shows it in the engine card (the header chip turns amber when Go is configured but Python is
actually running — that mismatch is the failure mode most likely to go unnoticed).

### Verify with a real job (required before trusting it)

Nothing in the automated suite proves the Go binary works: this repository's CI sandbox has no Go
toolchain and no egress to Google, so the binary was never compiled or run there. Verification is a
host-with-network task:

```bash
WS=<workspace id>
curl -s -H "Authorization: Bearer $TOK" \
  "http://localhost:8000/api/v1/monitor/engine?workspace_id=$WS" | python -m json.tool
# submit one keyword, then watch:
docker logs -f "$(docker compose ps -q api)" 2>&1 | grep -E "go_engine|engine_reported"
```

Check, in order:

1. `state.available` is `true` and `state.version` is the version you built.
2. After the job: one `engine_reported` event per run with `status="ok"`, a plausible
   `duration_ms`, and `exit_code=0`.
3. `runs_today` rises and `businesses_collected` on the job matches
   `SELECT count(*) FROM raw_observations WHERE source_job_id = '<job id>'`.
4. `search_shape` says `keyword` for a plain search and `grid` for a bbox sweep — a grid run is
   many Google requests and you want to see that before it happens at 3am.
5. Compare the same keyword through `SCRAPE_ENGINE=python`: if the Go run collects fewer places,
   raise `GO_ENGINE_DEPTH_FLOOR`; if Google starts answering 429, lower `GO_ENGINE_CONCURRENCY` —
   do **not** "fix" it by adding retries.

### Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `go engine reported unavailable` | binary missing or `GO_ENGINE_BINARY` wrong | `build_go_engine.sh --check`, then `go_engine_preflight.py`; or set `SCRAPE_ENGINE=python` |
| `engine exited … no output captured` | wrong architecture / missing shared libraries | run the binary by hand once; the image is `python:3.12-slim` (Debian trixie era) |
| Browser Mode fails, HTTP modes work | Chromium tree is the Python Playwright build, not the engine's pinned `120.0.6099.28` | stage a separate tree with `--browsers` and set `GO_ENGINE_BROWSERS_PATH` |
| `rate_limited` runs in the engine card | Google is throttling | lower `GO_ENGINE_CONCURRENCY`, space out submissions; partial results are already persisted, and the job is failed rather than retried elsewhere on purpose |
| `engine_crashed` + fallback events | engine binary is stale vs the site | acceptable short term; the Python ports are slower but classified |
| Telemetry requests leave the host | you ran the binary by hand without the env var | always `DISABLE_TELEMETRY=1` (the driver sets it; the image sets it; manual runs do not) |

### Status

Implemented and gated: 88 tests across `tests/test_go_engine_{command,protocol,runner,tasks,preflight}.py`,
the emulator (`tests/support/fake_go_engine.py`) exercising every failure mode as a real
subprocess, plus monitor API/UI coverage. **Not verified:** a compiled binary, a live Google run, or
a cross-engine 429 comparison — see §12 of `docs/go-scraping-engine.md`.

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
