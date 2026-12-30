"""Durable job-event writing for the live monitoring stream (P13).

Two entry points, because the callers have different transaction needs:

* :func:`emit_event` — opens its **own** short transaction. Used from Celery tasks, where
  the surrounding transaction is owned by the scrape/ingestion logic and may legitimately
  roll back after an event was already true (e.g. ``request_completed`` followed by a
  pipeline error). Monitoring must be visible regardless.
* :func:`add_event` — flushes into a session the caller already owns. Used from the API, so
  ``job_created`` commits atomically with the job row itself.

Both are **fail-safe by construction**: any exception is swallowed, logged as
``monitoring_event_dropped`` and reported as ``False``. Losing a monitoring row must never
fail a scrape, lose a business record, or poison a caller's transaction.

Idempotency: pass ``dedupe_key`` and the write becomes
``INSERT ... ON CONFLICT DO NOTHING`` against the partial unique index, so Celery's
at-least-once delivery cannot duplicate a logical event.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.monitoring import ScrapeJobEvent

logger = get_logger("monitoring.events")

MAX_MESSAGE_CHARS = 500
MAX_DATA_CHARS = 4000
MAX_DEDUPE_CHARS = 200
MAX_SCALAR_CHARS = 300


def _jsonable(value: Any) -> Any:
    """Coerce values so JSONB serialization can never raise inside a worker."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (uuid.UUID, datetime, date, Decimal)):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


def prepare_data(data: dict[str, Any] | None) -> dict[str, Any]:
    """Sanitize and size-bound the event payload."""
    if not data:
        return {}
    cleaned = {str(key): _jsonable(value) for key, value in data.items()}
    if len(str(cleaned)) <= MAX_DATA_CHARS:
        return cleaned
    # Payload too large: keep only the scalar fields the UI reads, each truncated, so a
    # pathological error string can never bloat the activity stream.
    trimmed: dict[str, Any] = {}
    for key, value in list(cleaned.items())[:20]:
        if value is None or isinstance(value, (bool, int, float)):
            trimmed[key] = value
        elif isinstance(value, str):
            trimmed[key] = value[:MAX_SCALAR_CHARS]
    return trimmed


def build_values(
    *,
    workspace_id: Any,
    event_type: str,
    job_id: Any = None,
    parent_job_id: Any = None,
    message: str = "",
    data: dict[str, Any] | None = None,
    level: str = "info",
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    """Build the column values for one event row."""
    return {
        "workspace_id": workspace_id,
        "job_id": job_id,
        "parent_job_id": parent_job_id,
        "event_type": event_type,
        "level": level if level in ("info", "warn", "error") else "info",
        "message": (message or "")[:MAX_MESSAGE_CHARS],
        "data": prepare_data(data),
        "dedupe_key": dedupe_key[:MAX_DEDUPE_CHARS] if dedupe_key else None,
    }


def statement_for(values: dict[str, Any]) -> Any:
    """INSERT with conflict-does-nothing when a dedupe key is present.

    Exposed separately so the SQL shape is unit-testable without a database.
    """
    stmt = insert(ScrapeJobEvent).values(**values)
    if values["dedupe_key"] is None:
        return stmt
    return pg_insert(ScrapeJobEvent).values(**values).on_conflict_do_nothing(
        index_elements=["job_id", "event_type", "dedupe_key"],
        index_where=text("dedupe_key IS NOT NULL"),
    )


def add_event(session: Session, **kwargs: Any) -> bool:
    """Write an event inside the caller's transaction. Never raises.

    On failure the savepoint is rolled back so the caller's transaction stays usable —
    without this, a bad event would poison the whole scrape commit.
    """
    try:
        session.execute(statement_for(build_values(**kwargs)))
        return True
    except Exception as exc:  # noqa: BLE001 - monitoring is best-effort by design
        _drop(exc, kwargs)
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def emit_event(session_factory: Any = None, **kwargs: Any) -> bool:
    """Write an event in its own committed transaction. Never raises.

    ``session_factory`` defaults to the application factory so Celery tasks (which must not
    share the caller's session) get an isolated, immediately durable write.
    """
    try:
        from app.core.db import get_session_factory

        factory = session_factory or get_session_factory()
    except Exception as exc:  # noqa: BLE001 - misconfiguration must not break a scrape
        _drop(exc, kwargs)
        return False

    session: Session | None = None
    try:
        session = factory()
        session.execute(statement_for(build_values(**kwargs)))
        session.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        _drop(exc, kwargs)
        if session is not None:
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
        return False
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass


def stream_statement(
    *,
    workspace_id: Any,
    job_id: Any = None,
    parent_job_id: Any = None,
    after_seq: int = 0,
    limit: int = 200,
) -> Any:
    """The cursor query used by both snapshot reads and the SSE tail.

    Ordered by ``seq`` (the primary key) and filtered by ``seq > cursor``: that is what makes
    a reconnect replay-exactly-once, across a page refresh or an API restart.
    """
    conditions = [ScrapeJobEvent.workspace_id == workspace_id, ScrapeJobEvent.seq > after_seq]
    if job_id is not None:
        conditions.append(ScrapeJobEvent.job_id == job_id)
    if parent_job_id is not None:
        conditions.append(ScrapeJobEvent.parent_job_id == parent_job_id)
    return (
        select(ScrapeJobEvent)
        .where(*conditions)
        .order_by(ScrapeJobEvent.seq.asc())
        .limit(max(1, min(limit, 1000)))
    )


def read_events(
    session: Session,
    *,
    workspace_id: Any,
    job_id: Any = None,
    parent_job_id: Any = None,
    after_seq: int = 0,
    limit: int = 200,
) -> list[ScrapeJobEvent]:
    """Replay persisted events after a cursor.

    Because the cursor is the primary key, reconnecting clients and restarted API
    processes get identical results — no in-memory subscriber registry is involved.
    """
    stmt = stream_statement(
        workspace_id=workspace_id, job_id=job_id, parent_job_id=parent_job_id,
        after_seq=after_seq, limit=limit,
    )
    return list(session.execute(stmt).scalars().all())


def latest_seq(
    session: Session, *, workspace_id: Any, job_id: Any = None, parent_job_id: Any = None
) -> int:
    """Highest cursor for a job, used to start a stream at "now" when no cursor is given."""
    stmt = select(func.max(ScrapeJobEvent.seq)).filter(
        ScrapeJobEvent.workspace_id == workspace_id
    )
    if job_id is not None:
        stmt = stmt.filter(ScrapeJobEvent.job_id == job_id)
    if parent_job_id is not None:
        stmt = stmt.filter(ScrapeJobEvent.parent_job_id == parent_job_id)
    value = session.execute(stmt).scalar()
    return int(value) if value else 0


def event_to_payload(event: ScrapeJobEvent) -> dict[str, Any]:
    """Wire form used by both the JSON snapshot endpoint and the SSE stream."""
    return {
        "seq": event.seq,
        "job_id": str(event.job_id) if event.job_id else None,
        "parent_job_id": str(event.parent_job_id) if event.parent_job_id else None,
        "type": event.event_type,
        "level": event.level,
        "message": event.message,
        "data": event.data or {},
        "created_at": event.created_at.isoformat() if event.created_at else None,
    }


def _drop(exc: Exception, kwargs: dict[str, Any]) -> None:
    try:
        logger.warning(
            "monitoring_event_dropped",
            event_type=kwargs.get("event_type"),
            job_id=str(kwargs.get("job_id") or ""),
            error=str(exc)[:300],
        )
    except Exception:  # noqa: BLE001 - logging must not raise either
        pass


__all__ = [
    "add_event",
    "build_values",
    "emit_event",
    "event_to_payload",
    "latest_seq",
    "prepare_data",
    "read_events",
    "statement_for",
]
