# Go Scraping Engine — Source Audit

Status: **complete (read-only audit; no Go sources modified)** · Branch: `arena/051a01bb-google-maps-scraper` · Date: 2026-12-30
Scope: `main.go`, `gmaps/`, `scraper/`, `runner/`, `httpext/`, `events/`, `internal/`, `third_party/scrapemate/`,
root `Dockerfile`, `Makefile`.

This is the evidence base for `go-scraping-engine.md`. Every row below was read out of the
checked-in Go sources, not inferred from the upstream README.

## 1. How a job actually runs

| Concern | Finding (file → behaviour) | Consequence for the Python driver |
|---|---|---|
| Entry point | `main.go` parses flags, then either the interactive TUI (`-web`), the River/Postgres runner (`-dsn -produce/-consume`), or a one-shot local scrape | The driver must avoid `-web` and `-dsn`: one-shot mode is the only shape that terminates on its own |
| Search | `gmaps/search.go`: `GET https://www.google.com/maps/search/{url.PathEscape(query)}?hl={lang}`, or `/maps/place/@{lat},{lon},{zoom}z` when geo is given. `MaxRetries = 3`, `ProcessOnFetchError = true`, `UseInResults = false` | The engine retries *internally*; a second retry layer in Python would multiply load on Google. Rejected |
| Pagination | No cursor/token API. Discovery is scroll-driven: `div[role=feed] div[jsaction]>a` is collected while the feed scrolls, deduplicated in-process with FNV-64 hashes of the place URLs | Result volume is a function of `-depth`, not of a page count. Python's `-depth`-equivalent must never be *lowered* by the port, hence the depth floor |
| Extraction | `gmaps/*`: the place payload is read from `window.APP_INITIALIZATION_STATE`, element `[3]`, then `[6][5]`, after stripping the `)]}'` anti-JSON prefix; ~40 fields; polled every 200 ms; exactly one `page.Reload()` on a miss | The field set is whatever the page happens to expose — hence `PlaceEntry` tolerates both `longtitude` (upstream typo, kept for compatibility) and `longitude` |
| Fast mode | `-fast-mode` builds a single `tbm=map&authuser=0&pb=<template>` request and indexes the protobuf-ish array positionally (business `[14]`, id `0`, title `11`, categories `13`, site `[7][0]`, rating `[4][7]`, review count `[4][8]`, address `[2]`, lat `[9][2]`, lon `[9][3]`, phone `[178][0][0]`, claim status `[34][4][4]`, tz `[30]`, data_id `[10]`) | Positional indices are brittle by construction, and *this is not the same request the Python fast path builds* — the two engines' "fast mode" returns different result sets |
| Transports | jshttp/playwright-go (Chromium), nethttp, and "stealth" = `Noooste/azuretls-client` TLS+header spoofing with no JS execution | Three different failure signatures from one binary; classification must not assume browser-only |
| Grid sweep | `-grid-bbox minLat,minLon,maxLat,maxLon` + `-grid-cell` km: the bbox is split into cells, each cell is a separate search; cell job ids are `{queryID}-{uuid}` | One keyword can be dozens of Google requests; the dashboard must know a run was a grid (see `search_shape`) |
| Reuse knobs | browser pool reuse 200 jobs, `-pages-per-browser`, `-browser-pool-size`, `-c` concurrency, leveldb response cache, `-exit-on-inactivity` | The driver passes these through only when configured; `-exit-on-inactivity` is the only dead-run guard the engine offers natively |
| Output | `scraper/jsonwriter`: **NDJSON, one place per line**, written to `-results` — which **defaults to stdout** | The driver must pass a file path and tail it; sharing stdout between data and logs would corrupt both |
| Input format | one line per job, split on `#!#` into `(query, custom ID)`; the custom ID is echoed back as `input_id` in the result | This is the join key between a Python job and a Go result line — the driver writes its own job id there |
| Lifecycle | SIGINT/SIGTERM → context cancel → `runner.Close()`; `.gz` output is transparently compressed; `PLAYWRIGHT_INSTALL_ONLY=1` installs browsers and exits | Graceful termination is supported, so SIGTERM-then-SIGKILL of the process group is safe for grandchildren |
| Telemetry | `runner.Telemetry()` posts to PostHog (`phc_CHYBGEd1eJZzDE7ZWhyiSFuXa9KMLRnaYN47aoIAY2A`) unless `DISABLE_TELEMETRY=1` | Non-negotiable for a fleet: the driver sets `DISABLE_TELEMETRY=1` in the child env, and the image sets it too |

## 2. The 429 question — the audit's most important negative result

`grep -rn "429\|TooManyRequests\|Retry-After\|ratelimit" gmaps/ scraper/ runner/ httpext/ third_party/`
returns **no non-test matches for throttle handling**. Specifically:

* `scraper/jshttp.go:163-167` builds the failure value as `ans = &Response{Error: ...}` and
  **never assigns `StatusCode`** — so even when Google answers 429, the structured result carries
  no status code.
* `third_party/scrapemate/scrapemate.go:382-388` cancels the whole scrape when a returned id does
  not match the requested one, i.e. a challenge/redirect page silently ends the job rather than
  surfacing as an error.
* There is no `Retry-After` reader anywhere in the tree.
* The only "throttle" in the repository is `ratelimit/`, which is *our* PostgreSQL-backed
  **login** rate limiter — unrelated to Google's.

**Conclusion:** the Go engine cannot report a rate limit through its data plane. The only symptom
available to a caller is its **log output**. That single finding dictates the architecture in
`go-scraping-engine.md` §4 (tail results for data, parse logs for diagnosis) and §6 (throttling is
detected from log text, and a detected 429 is never retried through the other engine).

## 3. River/Postgres runner — inspected and rejected

`runner/runner.go` implements a River job queue against PostgreSQL with `-produce` / `-consume`.
It was rejected as the integration point because:

* it has **no streaming output** — results land in a table only when a job finishes, so the
  platform's incremental ingestion and `observations_saved` events would regress;
* it requires the Go project's own `migrations/`, which would put a second, conflicting schema in
  the same PostgreSQL we already own (P2/P3 migrations are authoritative here);
* it adds a queue in front of Celery, which already owns queueing, retry policy, and heartbeats;
* monitoring/provenance columns (`source_job_id`, `scrape_job_metadata_id`) exist on our side and
  would have to be duplicated.

The one-shot subprocess mode gives the same scraping capability with none of that coupling.

## 4. Python port vs Go engine — real differences found

| Aspect | Go engine | Python ports (`app/scraping/`) |
|---|---|---|
| Fast-mode request | full `pb=` template with scroll markers | `search_fast.py:20-35` omits `!2m3!1f0!2f0!3f0` and ten `!12m22` markers → **different result set**, not a faster equivalent |
| Pagination | feed scroll until `-depth` | `search_browser.py:189-202` scrolls and paginates |
| Fields collected | About/amenities, credit cards, extended review fields, images, owner info, reservations, menu | narrower `PlaceEntry` core fields |
| Throttle handling | none (see §2) | explicit 429/503/504 + consent/CAPTCHA classification via `diagnostics.classify_page`, raising `GoogleRateLimitedError` with `cause="rate_limited"` |
| Persistence | writes CSV/JSON/NDJSON to disk | streams into `IngestionService` → `raw_observations` with hash/identity/dedup pipeline |
| Cancellation | process signals | **none existed** before P15: a running Python scrape could not be interrupted |
| Events | none | `emit_event` → durable `scrape_job_events` + `/monitor` |

Two of these rows are the reason the engine is *additive*: platform behaviour the product depends
on (classification, provenance, events) lives in Python, and the payload breadth is the reason it
is worth running at all.

## 5. Compatibility landmines recorded for the integration

1. **`-results` defaults to stdout.** A driver that omits the flag mixes NDJSON with logs.
2. **`Banner()` writes to stderr** (and other library logs to stdout): stdout is *not* a clean
   stream in either direction → separate file for data, tolerant parser for logs.
3. **Untagged Go struct fields serialise PascalCase.** `gmaps.Review` leaves
   `Name/ProfilePicture/Rating/Description/Images/When` untagged, so review JSON arrives as
   `{"Name":...}` while places arrive as `{"title":...}`. Silent field loss otherwise.
4. **`longtitude` typo is load-bearing** in the place payload; both spellings must be accepted.
5. **No cursor**: raising result counts means raising `-depth`, i.e. more scrolling, i.e. more
   wall-clock and more exposure per request.
6. **Chromium skew**: the binary pins `playwright-go v0.6100.0` (Chromium `120.0.6099.28`), while
   `python/Dockerfile` installs the current Playwright pin's headless shell. One browser tree
   cannot serve both drivers.
7. **Grid ids** (`{queryID}-{uuid}`) are not the caller's job id, so `input_id` cannot be used as
   the join key on a grid sweep without care — the driver backfills provenance from its own job id.
8. **`-exit-on-inactivity`** is a duration string (`45s`), and a bad value is a startup error, not a
   runtime one.
