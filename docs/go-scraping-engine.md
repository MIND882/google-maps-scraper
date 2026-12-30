# Go Scraping Engine Integration (P15)

Status: **implemented, gated, and *partially* verified — see §10** · Branch: `arena/051a01bb-google-maps-scraper` · Date: 2026-12-30
Evidence base: `docs/go-engine-audit.md`. Owner constraints honoured: the Go sources are untouched, no
new infrastructure, Celery/PostgreSQL/`/monitor` stay authoritative.

## 1. Decision: subprocess, not queue, not rewrite

The Python platform keeps ownership of everything the product depends on — job rows, durable events,
incremental ingestion, hash/identity dedup, classification, provenance — and delegates exactly one
thing to the Go binary: *asking Google for places*. `app/scraping/goengine/` is a driver around
`google-maps-scraper` in one-shot mode; `SCRAPE_ENGINE` selects which engine a job uses.

Rejected alternatives, with reasons:

| Alternative | Why not |
|---|---|
| Adopt the River/Postgres runner (`-dsn -produce/-consume`) | No streaming output, needs the Go project's own migrations in our database, and duplicates Celery's queue (audit §3) |
| Rewrite the Python scrapers to match Go field-for-field | The value is the engine, not a second implementation of the same crawl; and the payload differences (audit §4) are in the engine's favour |
| Import the Go code behind an HTTP sidecar | New service, new auth, new failure modes; a subprocess with a file-based protocol needs none of that |
| Treat the Go engine as the only path | Removes the fallback that keeps scraping working when the binary is stale, and the Python ports carry the 429/consent classification the Go engine does not have |

## 2. Module map

```
app/scraping/goengine/
  command.py   spec -> argv          (pure; no I/O — fully unit-testable)
  binary.py    resolve/probe the binary, cached, TTL'd; resolve_engine() -> go|python
  protocol.py  result lines, log lines, classification, stats deltas
  errors.py    GoEngineError hierarchy: Unavailable/RateLimited/Timeout/Cancelled/Crashed/Attention
  runner.py    spawn, tail results, drain logs, batch, cancel, reap the process group
app/workers/scrape_tasks.py  engine dispatch, streaming ingestion, monitoring events
```

`command.py` is pure on purpose: the argv surface is the safety-critical contract (see §3) and it is
the part a reviewer can read in one screen.

## 3. Command contract (`command.build_command`)

Emitted:

```
google-maps-scraper -json \
  -results <file> -input <file> \
  -exit-on-inactivity <N>s \
  -c <go_engine_concurrency> -lang <locale> -depth <depth> \
  [-geo "lat,lon" -zoom N] [-fast-mode] [-radius M] \
  [-grid-bbox a,b,c,d -grid-cell km] [-email] [-extra-reviews]
```

Refused — `GoEngineConfigError`, never silently dropped, because each of these either writes
outside the job's sandbox, talks to a database the worker doesn't own, or blocks:

`-dsn` `-web` `-proxies` `-produce` `-consume`, and any key in `GO_ENGINE_EXTRA_ARGS` that starts
with them.

Invariants that tests pin:

* **`-results` is a file path, never stdout** (audit §5.1). Data and diagnostics get separate
  channels: NDJSON to the file, logs on the pipe.
* **Every keyword goes through `sanitize_keyword`** before it is joined with `#!#`, and the input
  line is `<keyword>#!#<job id>`. A keyword containing the delimiter cannot forge another job's id
  (`build_input_line("evil#!#injected", "job-9") == "evil injected#!#job-9"`).
* **`scroll_depth()` floors `max_depth=1` to `go_engine_depth_floor` (default 10).** Parity with
  Python must not *reduce* what a job collects: Python paginates, Go scrolls, and depth 1 means one
  screen.
* **`-fast-mode` requires `-geo`**, and a grid sweep is mutually exclusive with fast mode — exactly
  the constraint the engine itself enforces, checked before spawning rather than after.

## 4. Data plane: tail the file, never trust a line

`_ResultsTailer` follows `-results` incrementally (it is appended to while the engine runs). Each
line:

1. `parse_entry_line` — a line is *data* only if it parses as JSON **and** carries an identity:
   `title`, `place_id`, or `data_id`. Everything else (log noise, banners, partial writes) counts as
   `malformed_lines` and is dropped. This mirrors `parsers/place_parser.py`'s acceptance rule, so a
   junk line can never create an unlinkable observation.
2. `entry_to_place_entry` — validated into the *existing* `PlaceEntry` schema, with `input_id` and
   `search_query` backfilled from our job id and the requested keyword (grid cells carry
   `{queryID}-{uuid}`, not our id).
3. `to_raw_payload()` → `IngestionService.ingest_batch(...)` in chunks of `go_engine_batch_size`,
   called **as results land**, so `observations_saved` / `businesses_collected` events and the
   dashboard progress are live rather than end-of-job.

Because both parsers discard what they cannot read, **a Go log rewording cannot break ingestion** —
the worst case is a shorter `reason` string. That is the property the audit's §5.2 finding forced.

## 5. Diagnostics plane: the log is the only symptom of throttling

From audit §2: the engine has no 429 handling and `jshttp.go` never even fills `StatusCode`, so the
NDJSON carries no trace of a refusal. The driver therefore classifies log text:

`classify_record()` returns a kind **only** for what can be *proven* from the line —
`rate_limited` (`429`, `too many requests`, `retry-after`, `HTTP 429/503/504`), `blocked`
(`sorry`/`unusual traffic`/`captcha`), `consent` (consent wall) — and `None` otherwise.
`_ENGINE_ATTENTION_KINDS` gates it, so an unrelated Go error line cannot masquerade as a Google
refusal (it once could, turning a crash into a fake throttle report).

`scrape_mode_smoke.py::_describe` output is reused for the human-readable evidence string, so
`("HTTP 429",)` style evidence appears in events exactly as the Python engine reports it.

## 6. Failure semantics (the part that matters most)

| Outcome | Detection | What the driver does | Falls back to Python? |
|---|---|---|---|
| Success | exit 0, ≥1 entry | stats `ok` | n/a |
| Nothing collected | exit 0, 0 entries | stats `empty`, job completes with 0 | **No** — nothing failed |
| **Rate limited / blocked / consent wall** | log classification | SIGTERM the group, **keep and persist the partial results**, raise `GoEngineRateLimited`/`GoEngineAttention` | **Never.** Retrying the same query through another transport immediately after Google said no is rate-limit avoidance, not resilience |
| Timeout | wall-clock `go_engine_timeout_seconds` | terminate group (SIGTERM → grace → SIGKILL), keep partials, raise `GoEngineTimeout` | No (job fails; operator decides) |
| Cancelled (user cancelled the job) | `should_cancel()` poll | terminate group, keep and persist partials, raise `GoEngineCancelled` | No |
| Crash (non-zero exit, no refusal in the logs) | exit code + stderr tail | `GoEngineCrashed`, **then** Python may retry | Only when `GO_ENGINE_FALLBACK_TO_PYTHON=true` |

Every path persists what was already scraped (`collected_before_failure` is recorded on the job row,
a partial `businesses_collected` event is emitted, and `job_failed` carries `engine`, `cause` and the
last log lines). A failure never silently discards work — the audit shows the engine streams
results continuously, so throwing them away would be a pure loss.

## 7. Process hygiene

`engine_env()` sets `DISABLE_TELEMETRY=1` (the engine reports to PostHog otherwise) and only overrides
`PLAYWRIGHT_BROWSERS_PATH` / `PLAYWRIGHT_DRIVER_PATH` when configured — the image's own browser tree
stays in charge by default.

`terminate_engine()` kills the **process group** (`start_new_session=True` at spawn, `os.killpg` on
teardown): playwright-go launches Chromium children, and killing only the parent would leak browsers
until the box swaps. Verified with the emulator's `child` mode, which deliberately spawns a
`sleep 120` grandchild and then hangs; after the timeout the grandchild is gone from `ps`, and the
work directory is removed on every path including crashes and cancellation.

## 8. Cancellation, which Python did not have

`_cancellation_checker(job_meta, interval=settings.go_engine_cancel_poll_seconds)` returns the
`should_cancel` predicate, polling the job row at ≥15 s (default). Deliberately much slower than the
results poll: cancellation granularity of a few seconds is not worth steady DB traffic under
`worker_prefetch_multiplier=1`, and the interval is configurable for operators who want it tighter.
A poll error is logged once per run, never per tick, and never aborts a scrape.

This also closes the pre-P15 gap in the *Python* path: cancellation was not observable there at all
(audit §4).

## 9. Monitoring

New event type `engine_reported` (13 total; `event_type` has no CHECK constraint, so **no
migration**) carries the run summary: `engine`, `binary`, `version`, `transport`, `search_shape`,
`exit_code`, `duration_ms`, `entries`, `places_found`, `log_lines`, `malformed_lines`,
`error_lines`, `throttled_lines`, `attention`, `timed_out`, `cancelled`, `status`, `reason`,
`wall_ms`, plus `fallback` when the job was handed to Python.

One event per engine run (deduped by `{job}:engine_reported`), level `info`/`warn`/`error` by
outcome — a run that fell back is a `warn`, not an `error`, because the job did not fail.

* `GET /api/v1/monitor/engine` — availability (`_engine_state`, live probe, cached) plus today's
  runs grouped by status: `runs_today`, `runs_by_status`, `throttled`, `cancelled`, `timeouts`,
  `crashed`, `fallbacks`, `last_run` (same wire form as the SSE frames).
* `/api/v1/monitor/summary` gained `engine` (availability only, so the 5-second poll costs no extra
  queries; a probe that throws is reported, never a 500).
* `/monitor` gained the engine card: which engine is running, its version and path, a header chip
  that turns amber when Go is configured but Python is actually being used, and the run counters.
  Run aggregates refresh on a 15-second tick and immediately on an `engine_reported` frame.

## 10. Configuration

| Variable | Default | Notes |
|---|---|---|
| `SCRAPE_ENGINE` | `auto` | `auto` → Go when the binary probes OK, else Python; `go` → hard requirement; `python` → never touch Go |
| `GO_ENGINE_BINARY` | `google-maps-scraper` | absolute path, or looked up on PATH |
| `GO_ENGINE_CONCURRENCY` | `1` | passed as `-c`; each unit is another Chromium crawl of Google |
| `GO_ENGINE_TIMEOUT_SECONDS` | `900` | wall-clock kill switch (`ge=5`) |
| `GO_ENGINE_GRACE_SECONDS` | `20` | SIGTERM→SIGKILL window for the process group |
| `GO_ENGINE_INACTIVITY_SECONDS` | `180` | `-exit-on-inactivity`; 0 disables |
| `GO_ENGINE_DEPTH_FLOOR` | `10` | see §3 |
| `GO_ENGINE_BATCH_SIZE` | `25` | rows per `ingest_batch` call |
| `GO_ENGINE_POLL_SECONDS` | `0.5` | results/log tail poll interval |
| `GO_ENGINE_CANCEL_POLL_SECONDS` | `15` | §8 |
| `GO_ENGINE_BROWSER_POOL_SIZE`, `GO_ENGINE_PAGES_PER_BROWSER`, `GO_ENGINE_DISABLE_PAGE_REUSE` | `0`, `1`, `false` | engine-side reuse tuning |
| `GO_ENGINE_BROWSERS_PATH`, `GO_ENGINE_DRIVER_PATH` | empty | empty = inherit the image (audit §5.6 explains the skew) |
| `GO_ENGINE_PROBE_TTL_SECONDS`, `GO_ENGINE_PROBE_TIMEOUT_SECONDS` | `300`, `15` | availability cache; `force=True` bypasses it |
| `GO_ENGINE_FALLBACK_TO_PYTHON` | `true` | **crashes only** — §6 |
| `GO_ENGINE_EXTRA_ARGS` | empty | allowlisted: refused for the dangerous flags in §3 |
| `DISABLE_TELEMETRY` | set by driver + image | belt and braces |

## 11. Deployment

* `python/scripts/build_go_engine.sh` stages the binary into `python/docker/engine/` using a local
  Go toolchain **or** `docker build --target builder` + `docker cp`, writes a
  `.provenance` stamp (git sha, version, playwright-go pin, sha256), and offers `--browsers`
  (extracts `/opt/browsers` from the root Dockerfile's `playwright-deps` stage) and `--check`.
* `python/Dockerfile` has an **optional** engine layer: it copies `docker/engine/`, installs the
  binary when present, and prints which case it is in. An image built without the engine is a
  valid deployment — that is what keeps `SCRAPE_ENGINE=auto` honest.
* `python/scripts/go_engine_preflight.py` answers "can this host run `SCRAPE_ENGINE=go`?" and
  distinguishes absent (10) / present-but-unrunnable (11) / browser-or-telemetry concern (12) —
  `--image` mode never fails a build, `--strict` is for CI where Go is required.
* `python/docker-compose.yml` passes the §10 knobs through to the service that runs the worker.
* `python/.dockerignore` excludes caches, tests and results files while explicitly keeping
  `docker/engine/` (a test asserts this, because an over-broad ignore rule produces an image that
  builds fine and cannot scrape).

## 12. Explicit verification boundary — what is proven here and what is not

Proven in this sandbox, by tests that run:

* argv construction, refusal of dangerous flags, keyword/delimiter injection, depth floor, geo/grid
  constraints (`tests/test_go_engine_command.py`, 17 tests);
* protocol parsing against a **verbatim** Go-shaped payload including PascalCase reviews, both
  longitude spellings, images/about/menu/reservations; noise rejection; classification evidence
  strings (`tests/test_go_engine_protocol.py`, 16 tests);
* real subprocess behaviour: streaming counts, batch caps, `DISABLE_TELEMETRY` reaching the child,
  malformed counting, 429/consent/crash/partial outcomes, wall-clock timeout reaping a
  **grandchild** process, cancellation keeping entries, workdir cleanup, probe caching
  (`tests/test_go_engine_runner.py`, 15 tests);
* worker wiring: per-batch ingestion, payload provenance, event vocabulary, no email re-crawl when
  the engine already extracted emails, rate limit ⇒ job failed with **no** Python retry, partials
  persisted before the raise, crash ⇒ Python fallback with a `fallback: true` event, `auto` with no
  binary ⇒ Python (`tests/test_go_engine_tasks.py`, 10 tests);
* monitor API + `/monitor` page behaviour, driven by executing the page's real JavaScript in Node
  (`tests/test_monitor_api.py`, `tests/test_monitor_ui.py`);
* deployment artefact consistency (`tests/test_go_engine_preflight.py`, 24 tests).

**Not proven, and not claimed:**

1. **The Go binary was never compiled or executed here.** No Go toolchain exists in this sandbox,
   `go.dev`/`dl.google.com`/`github.com` (module proxy) are unreachable, and Docker/Podman are
   absent. `build_go_engine.sh` was validated for its *decision paths* (no toolchain ⇒ exit 2 with
   instructions), not for a successful build.
2. **"Go succeeds where Python gets 429" is unverified.** There is no egress to Google from this
   environment, so no cross-engine comparison against a live 429 was possible. The emulator proves
   the driver *handles* a 429 correctly; it does not prove the engine avoids them. Treat the engine
   as a payload-breadth and throughput win whose throttle behaviour must be measured in staging.
3. The engine's own field coverage (About/amenities/credit cards/extended reviews) is asserted only
   against a hand-built fixture from the audit, not against live Google output.
4. No image was built: `docker build` is unavailable here. The Dockerfile layer is reviewed, not
   executed.
5. Nothing ran against a real PostgreSQL: like the rest of this suite, these tests are DB-less by
   design (`tests/test_migration_metadata.py` and the scripted-session style).

Minimum real-host verification before enabling `SCRAPE_ENGINE=go` in production:

```bash
python/scripts/build_go_engine.sh --check                 # staged? version string?
python/scripts/go_engine_preflight.py --binary "$(...)"    # runnable? telemetry off? browsers?
cd python && .venv/bin/python ./scripts/docker_scrape_smoke.sh   # one real keyword, NDJSON in results
# then, for each outcome: watch `/monitor` (engine card) and `docker logs -f <api>` for
# go_engine_reported / go_engine_attention; compare raw_observations counts and
# duplicate_rate against a Python run of the same keyword.
```

A single keyword end-to-end on a real host, with the Python and Go counts compared, remains the
gate the maintainers own; nothing in this phase should be read as having replaced it.
