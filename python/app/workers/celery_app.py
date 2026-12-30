"""Celery application configuration (broker & backend via Redis)."""

from celery import Celery

from app.core.config import get_settings
from app.monitoring.heartbeat import register_signals

settings = get_settings()

celery_app = Celery(
    "business_lead_intelligence",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=["app.workers.scrape_tasks", "app.workers.bulk_tasks"],
)

# Worker liveness is written from Celery signals: this project has no beat_schedule, and
# workers recycle every worker_max_tasks_per_child tasks, so an in-process registry would
# be destroyed on each recycle.
register_signals()

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    # Recycle worker processes periodically to bound Playwright Chromium memory.
    worker_max_tasks_per_child=50,
    # Bulk dispatch hands out small bounded batches. Prefetching many child tasks into
    # one worker process would defeat the queue-level concurrency limits, which are
    # enforced in PostgreSQL rather than by the broker.
    worker_prefetch_multiplier=1,
    task_routes={
        "app.workers.scrape_tasks.*": {"queue": "scraping"},
        # P12 pump, child runner and finalize share the scraping queue so a single
        # worker pool (e.g. --concurrency=4) services both.
        "app.workers.bulk_tasks.*": {"queue": "scraping"},
    },
)
