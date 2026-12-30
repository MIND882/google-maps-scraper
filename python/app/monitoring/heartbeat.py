"""Celery worker liveness without a beat process (P13, requirement 3).

Two constraints make the obvious approaches wrong here:

* this project configures **no ``beat_schedule``**, so a periodic heartbeat task would never
  run without adding a new service (forbidden: "no unnecessary infrastructure");
* ``worker_max_tasks_per_child=50`` recycles worker processes, and an in-process registry
  would be destroyed on every recycle — so liveness must be readable from PostgreSQL.

Therefore heartbeats are written from Celery signals (``worker_ready`` / ``task_prerun`` /
``task_postrun`` / ``worker_shutting_down``): any task execution refreshes the row, so a
busy worker is proven alive by real work rather than by a timer. Liveness is then evaluated
against the **database clock**, so a restarted API process cannot disagree with reality.

Every write is wrapped so that a monitoring problem can never stop a worker.
"""

import os
import socket
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.monitoring import (
    WORKER_STATE_DRAINING,
    WORKER_STATE_RUNNING,
    WORKER_STATE_STOPPED,
    ScrapeWorkerHeartbeat,
)

logger = get_logger("monitoring.heartbeat")

DEFAULT_STALE_SECONDS = 90


def current_worker_id() -> str:
    """Celery's own worker id (normally ``celery@hostname``), else the same shape.

    Stable across a process recycle, so a restarting worker updates its row instead of
    leaving ghost rows behind.
    """
    try:
        from celery import current_app

        hostname = getattr(getattr(current_app, "_state", None), "hostname", None)
        if hostname and hostname != "None":
            return str(hostname)
    except Exception:  # noqa: BLE001 - monitoring never breaks the worker
        pass
    return f"celery@{socket.gethostname()}"


def worker_identity() -> dict[str, Any]:
    worker_id = current_worker_id()
    hostname = worker_id.split("@", 1)[1] if "@" in worker_id else socket.gethostname()
    return {
        "worker_id": worker_id,
        "hostname": hostname or socket.gethostname(),
        "pid": os.getpid(),
    }


def upsert_statement(values: dict[str, Any], *, bump_started: bool, bump_finished: bool) -> Any:
    """INSERT ... ON CONFLICT (worker_id) DO UPDATE, with counters as SQL expressions.

    Kept separate so the compiled SQL is unit-testable without a database.
    """
    table = ScrapeWorkerHeartbeat.__table__
    update: dict[str, Any] = {
        "last_seen_at": text("now()"),
        "state": values["state"],
        "hostname": values["hostname"],
        "pid": values["pid"],
    }
    for key in ("pool", "concurrency", "queue", "last_task_type"):
        if values.get(key) is not None:
            update[key] = values[key]
    if bump_started:
        update["tasks_started"] = table.c.tasks_started + 1
    if bump_finished:
        update["tasks_finished"] = table.c.tasks_finished + 1
    if values["state"] == WORKER_STATE_STOPPED:
        update["finished_at"] = text("now()")

    insert_stmt = pg_insert(ScrapeWorkerHeartbeat).values(**values)
    return insert_stmt.on_conflict_do_update(index_elements=["worker_id"], set_=update)


def touch(
    *,
    state: str = WORKER_STATE_RUNNING,
    task_name: str | None = None,
    bump_started: bool = False,
    bump_finished: bool = False,
    session_factory: Any = None,
) -> bool:
    """Record worker liveness. Best-effort: never raises into Celery."""
    try:
        identity = worker_identity()
        values = {
            **identity,
            "state": state,
            "pool": None,
            "concurrency": None,
            "queue": "scraping",
            "last_task_type": task_name,
        }
        if session_factory is None:
            from app.core.db import get_session_factory

            session_factory = get_session_factory()
    except Exception as exc:  # noqa: BLE001
        logger.warning("monitoring_heartbeat_unavailable", error=str(exc)[:200])
        return False

    session: Session | None = None
    try:
        session = session_factory()
        session.execute(
            upsert_statement(values, bump_started=bump_started, bump_finished=bump_finished)
        )
        session.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("monitoring_heartbeat_dropped", error=str(exc)[:200])
        try:
            if session is not None:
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


@dataclass(frozen=True)
class WorkerStatus:
    """One worker, classified against the database clock."""

    worker_id: str
    hostname: str
    state: str
    pid: int | None
    queue: str | None
    concurrency: int | None
    tasks_started: int
    tasks_finished: int
    last_task_type: str | None
    last_seen_at: str | None
    age_seconds: float | None
    live: bool
    label: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def list_workers_statement(stale_seconds: int = DEFAULT_STALE_SECONDS, limit: int = 50) -> Any:
    """The liveness query, as a builder so its SQL can be asserted without a database.

    ``live`` is computed by PostgreSQL against its own clock, so every API process agrees
    and a restart cannot resurrect a dead worker from stale Python-side state.
    """
    stale = max(5, int(stale_seconds))  # int() also rejects non-numeric injection
    live_expr = ScrapeWorkerHeartbeat.last_seen_at > (func.now() - _interval(stale))
    age_expr = func.now() - ScrapeWorkerHeartbeat.last_seen_at
    return (
        select(ScrapeWorkerHeartbeat, age_expr.label("age"), live_expr.label("live"))
        .order_by(ScrapeWorkerHeartbeat.last_seen_at.desc())
        .limit(max(1, min(int(limit), 200)))
    )


def list_workers(
    session: Session, *, stale_seconds: int = DEFAULT_STALE_SECONDS, limit: int = 50
) -> list[WorkerStatus]:
    """Read worker rows; ``live`` is computed by PostgreSQL, not by Python's clock."""
    rows = session.execute(list_workers_statement(stale_seconds=stale_seconds, limit=limit)).all()
    result: list[WorkerStatus] = []
    for row in rows:
        worker, age_value, live = row[0], row[1], bool(row[2])
        seconds = _age_seconds(age_value)
        result.append(
            WorkerStatus(
                worker_id=worker.worker_id,
                hostname=worker.hostname,
                state=worker.state,
                pid=worker.pid,
                queue=worker.queue,
                concurrency=worker.concurrency,
                tasks_started=worker.tasks_started,
                tasks_finished=worker.tasks_finished,
                last_task_type=worker.last_task_type,
                last_seen_at=worker.last_seen_at.isoformat() if worker.last_seen_at else None,
                age_seconds=seconds,
                live=live and worker.state != WORKER_STATE_STOPPED,
                label=_label(
                    worker,
                    live=live,
                    seconds=seconds,
                    stopped=worker.state == WORKER_STATE_STOPPED,
                ),
            )
        )
    return result


def _interval(seconds: int) -> Any:
    """An ``interval 'N seconds'`` SQL literal (value is int-controlled, not user input)."""
    return text(f"interval '{int(seconds)} seconds'")


def _age_seconds(age: Any) -> float | None:
    """Convert a DB ``interval`` value to seconds, tolerating driver differences."""
    if age is None:
        return None
    total = getattr(age, "total_seconds", None)
    if callable(total):
        try:
            return float(total())
        except Exception:  # noqa: BLE001
            return None
    try:
        return float(age)
    except (TypeError, ValueError):
        return None


def _label(
    worker: ScrapeWorkerHeartbeat, *, live: bool, seconds: float | None, stopped: bool
) -> str:
    if stopped:
        return "stopped"
    if live:
        return "online"
    if seconds is None:
        return "stale"
    return f"stale ({int(seconds)}s since last task)"


def register_signals() -> None:
    """Connect Celery hooks. Safe to call twice; never raises."""
    try:
        from celery import signals
    except Exception as exc:  # noqa: BLE001 - celery is a hard dep, but stay safe
        logger.warning("monitoring_signals_unavailable", error=str(exc)[:200])
        return

    @signals.worker_ready.connect
    def _on_ready(sender: Any = None, **_: Any) -> None:  # noqa: ANN001
        touch(state=WORKER_STATE_RUNNING)

    @signals.task_prerun.connect
    def _on_prerun(task_id: str | None = None, task: Any = None, **_: Any) -> None:
        touch(state=WORKER_STATE_RUNNING, task_name=getattr(task, "name", None), bump_started=True)

    @signals.task_postrun.connect
    def _on_postrun(task_id: str | None = None, task: Any = None, **_: Any) -> None:
        touch(state=WORKER_STATE_RUNNING, task_name=getattr(task, "name", None), bump_finished=True)

    @signals.worker_shutting_down.connect
    def _on_shutdown(sender: Any = None, **_: Any) -> None:  # noqa: ANN001
        touch(state=WORKER_STATE_DRAINING)

    @signals.worker_process_shutdown.connect
    def _on_process_shutdown(sender: Any = None, **_: Any) -> None:  # noqa: ANN001
        touch(state=WORKER_STATE_STOPPED)


__all__ = [
    "DEFAULT_STALE_SECONDS",
    "WORKER_STATE_DRAINING",
    "WORKER_STATE_RUNNING",
    "WORKER_STATE_STOPPED",
    "WorkerStatus",
    "current_worker_id",
    "list_workers",
    "register_signals",
    "touch",
    "upsert_statement",
    "worker_identity",
]
