"""Application configuration loaded from environment variables."""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for API server and Celery workers."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "business-lead-intelligence"
    app_env: str = "development"
    app_debug: bool = False
    app_host: str = "0.0.0.0"
    app_port: int = Field(default=8000, ge=1, le=65535)

    log_level: str = "INFO"
    log_json: bool = False

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/lead_intelligence"

    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    # None = preserve raw observations permanently by default.
    # Configured per-workspace policies will be implemented in later phases.
    raw_retention_days: int | None = Field(default=None, ge=1)

    # --- Browser mode (Playwright Chromium) -------------------------------------
    # headless must stay true for workers; --no-sandbox is auto-detected (root/container)
    # unless browser_no_sandbox pins it explicitly.
    browser_headless: bool = True
    browser_no_sandbox: bool | None = None
    browser_disable_dev_shm: bool = True
    browser_executable_path: str | None = None
    browser_launch_timeout_ms: int = Field(default=60_000, ge=0)
    # Present the same desktop Chrome UA that Fast Mode already sends. Set to an empty
    # string to keep Playwright's own HeadlessChrome UA.
    browser_user_agent: str | None = None
    browser_timezone_id: str | None = None
    # Consent cookie as "NAME=VALUE" (e.g. "SOCS=CAISHAgBEhJnd3Nf..."). Lets Google return
    # results instead of the consent interstitial for egress IPs in consent regions.
    browser_consent_cookie: str | None = None

    # --- Live scraping monitoring (P13) -----------------------------------------
    monitor_enabled: bool = True
    # SSE tail poll interval and a hard cap so a stream cannot hold a threadpool slot forever.
    monitor_sse_poll_seconds: float = Field(default=1.0, gt=0)
    monitor_sse_batch_size: int = Field(default=200, ge=1, le=1000)
    monitor_sse_keepalive_polls: int = Field(default=5, ge=1, le=600)
    monitor_stream_ticket_ttl_seconds: int = Field(default=300, ge=10, le=3600)
    monitor_jobs_list_limit: int = Field(default=50, ge=1, le=200)
    monitor_sse_max_seconds: int = Field(default=900, ge=1)
    # A worker with no heartbeat within this window is reported stale (DB clock).
    monitor_worker_stale_seconds: int = Field(default=90, ge=5)
    # Events are append-only; retention bounds growth. 0 disables pruning.
    monitor_event_retention_days: int = Field(default=14, ge=0)

    # --- Bulk keyword scraping (agency-scale) -----------------------------------
    # Submission limits are intentionally decoupled from execution concurrency:
    # raising the keyword ceiling never raises the number of live scrape sessions.

    # Keywords accepted per parent job (default target: 1,000).
    bulk_max_keywords_per_job: int = Field(default=1_000, ge=1)
    # Absolute ceiling, even if a workspace override asks for more (target: 5,000+).
    bulk_hard_max_keywords_per_job: int = Field(default=5_000, ge=1)
    # Per-keyword length guard (Google Maps queries longer than this are useless).
    bulk_max_keyword_length: int = Field(default=200, ge=1, le=1_000)
    # Upload guards (DoS protection while parsing pasted text / TXT / CSV files).
    bulk_max_upload_lines: int = Field(default=20_000, ge=1)
    bulk_max_upload_bytes: int = Field(default=2 * 1024 * 1024, ge=1)
    # Keywords allowed per workspace per rolling hour (uses the rate_limits table).
    bulk_keywords_per_hour_per_workspace: int = Field(default=2_000, ge=1)
    # Total HTTP/browser requests per job (keywords x grid cells, requirement 12).
    bulk_max_requests_per_job: int = Field(default=50_000, ge=1)

    # --- Execution concurrency & fairness --------------------------------------
    # Children claimed and dispatched per dispatcher iteration.
    bulk_query_batch_size: int = Field(default=20, ge=1, le=500)
    # Max child queries running at once for a single workspace.
    bulk_workspace_concurrency: int = Field(default=2, ge=1)
    # Max child queries running at once across the whole platform. Sized to a single
    # Celery worker started with --concurrency=4 so claimed work is never left waiting
    # in the broker while marked running; raise it as you add workers.
    bulk_global_concurrency: int = Field(default=4, ge=1)
    # Max parent jobs in a non-terminal state per workspace.
    bulk_max_active_jobs_per_workspace: int = Field(default=3, ge=1)
    # Delay between dispatcher self-requeues while work remains.
    bulk_dispatch_countdown_seconds: int = Field(default=5, ge=1)
    # Soft timeout applied to one child query.
    bulk_child_timeout_seconds: int = Field(default=300, ge=10)
    # Running children older than this are considered abandoned and re-queued.
    bulk_stale_claim_seconds: int = Field(default=900, ge=30)
    # Retry policy for failed child queries.
    bulk_max_attempts: int = Field(default=3, ge=1, le=10)
    bulk_retry_backoff_seconds: int = Field(default=30, ge=1)

    # P10 pipeline drain, run once per parent after all children are terminal.
    bulk_pipeline_batch_size: int = Field(default=500, ge=1)
    bulk_pipeline_max_passes: int = Field(default=20, ge=1)

    # --- Go scraping engine (P15) ------------------------------------------------
    # Which engine performs the Google Maps requests. "go" runs the repository's Go
    # binary as a subprocess per job; "python" keeps the HTTPX/Playwright ports;
    # "auto" prefers the Go engine and falls back to Python when it is not installed,
    # so a checkout without Go still scrapes exactly as before.
    scrape_engine: str = Field(default="auto", pattern="^(auto|go|python)$")
    # Name (looked up on PATH, then the image's install locations) or absolute path.
    go_engine_binary: str = "google-maps-scraper"
    # Hard wall clock for one job. The Go side has -exit-on-inactivity for stalls; this
    # is the ceiling that survives a hung browser, and it kills the whole process group.
    go_engine_timeout_seconds: int = Field(default=900, ge=5, le=14_400)
    # Grace between SIGTERM and SIGKILL for the engine's Chromium children.
    go_engine_grace_seconds: int = Field(default=20, ge=1, le=300)
    # In-process Go concurrency (-c). Cross-job concurrency stays with Celery.
    go_engine_concurrency: int = Field(default=1, ge=1, le=16)
    # -depth when the caller did not ask for a specific scroll depth.
    go_engine_depth_floor: int = Field(default=10, ge=1, le=100)
    # -exit-on-inactivity: the engine exits itself when nothing progresses for this long.
    go_engine_inactivity_seconds: int = Field(default=180, ge=0, le=3600)
    # Results per streaming batch handed to ingestion (and to the live event counters).
    go_engine_batch_size: int = Field(default=25, ge=1, le=1000)
    # How often a running Go job re-reads its own row to honour a bulk cancellation. Longer
    # than the results poll on purpose: this is the only monitoring-shaped query the engine
    # path adds to the hot loop, and it must stay negligible.
    go_engine_cancel_poll_seconds: int = Field(default=15, ge=1, le=300)
    # Tail/poll interval for the results file and the cancellation check.
    go_engine_poll_seconds: float = Field(default=0.5, gt=0, le=10)
    # Browser capacity tunables (0 = leave the Go defaults alone).
    go_engine_browser_pool_size: int = Field(default=0, ge=0, le=64)
    go_engine_pages_per_browser: int = Field(default=1, ge=0, le=32)
    go_engine_disable_page_reuse: bool = False
    # Extra CLI arguments, appended verbatim. Reserved for operational overrides;
    # -dsn/-web/-proxies are refused by the command builder.
    go_engine_extra_args: str = ""
    # Only set these to point the engine at a non-default Playwright install.
    go_engine_browsers_path: str = ""
    go_engine_driver_path: str = ""
    # Availability cache: a worker must not exec the binary for every keyword.
    go_engine_probe_ttl_seconds: int = Field(default=300, ge=0, le=86_400)
    go_engine_probe_timeout_seconds: int = Field(default=15, ge=1, le=120)
    # When the Go run fails for a non-throttling reason, fall back to the Python port
    # inside the same job attempt instead of failing it. Never on a rate limit: retrying
    # a throttled egress IP through a second engine is rate-limit avoidance.
    go_engine_fallback_to_python: bool = True

    def consent_cookie_dict(self) -> dict[str, object] | None:
        """Parse ``BROWSER_CONSENT_COOKIE`` ("NAME=VALUE") into Playwright storage state."""
        raw = (self.browser_consent_cookie or "").strip()
        if not raw or "=" not in raw:
            return None
        name, _, value = raw.partition("=")
        return {
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "httpOnly": False,
            "sameSite": "None",
        }

    @model_validator(mode="after")
    def validate_bulk_settings(self) -> "Settings":
        if self.bulk_hard_max_keywords_per_job < self.bulk_max_keywords_per_job:
            raise ValueError(
                "BULK_HARD_MAX_KEYWORDS_PER_JOB must be >= BULK_MAX_KEYWORDS_PER_JOB"
            )
        if self.bulk_global_concurrency < self.bulk_workspace_concurrency:
            raise ValueError(
                "BULK_GLOBAL_CONCURRENCY must be >= BULK_WORKSPACE_CONCURRENCY"
            )
        if self.bulk_stale_claim_seconds <= self.bulk_child_timeout_seconds:
            raise ValueError(
                "BULK_STALE_CLAIM_SECONDS must be greater than BULK_CHILD_TIMEOUT_SECONDS"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
