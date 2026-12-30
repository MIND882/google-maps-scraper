"""P13 L1 tests: event store, progress derivation, worker heartbeats.

Follows the repository's DB-less style: compiled-SQL assertions for statements whose shape
is the contract, fake sessions for behaviour, and duck-typed rows for derivation. A real
Postgres run stays in the RUNBOOK (L4).
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.models.monitoring import ScrapeJobEvent, ScrapeWorkerHeartbeat
from app.monitoring import events as ev
from app.monitoring import heartbeat as hb
from app.monitoring.progress import (
    derive_child_progress,
    derive_parent_progress,
    derive_single_progress,
    determinate,
    progress_from_counts,
)

WS = uuid.uuid4()
JOB = uuid.uuid4()
PARENT = uuid.uuid4()


def sql(stmt: Any) -> str:
    """Plain compile: JSONB params cannot be literal-rendered."""
    return str(stmt.compile(dialect=postgresql.dialect()))


def sql_lit(stmt: Any) -> str:
    """Literal render, for asserting inline values such as intervals and cursors."""
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


class RecordingSession:
    """Captures statements and returns scripted results."""

    def __init__(
        self, *, fail_on_execute: bool = False, scalar: Any = None, rows: Any = ()
    ) -> None:
        self.statements: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0
        self.fail_on_execute = fail_on_execute
        self.scalar = scalar
        self.rows = list(rows)

    def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        if self.fail_on_execute:
            raise RuntimeError("database is unavailable")
        return SimpleNamespace(
            scalar=lambda: self.scalar,
            scalars=lambda: SimpleNamespace(all=lambda: self.rows),
        )

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closes += 1


def base_values(**overrides: Any) -> dict[str, Any]:
    values = {
        "workspace_id": WS,
        "job_id": JOB,
        "parent_job_id": PARENT,
        "event_type": "request_completed",
        "message": "done",
        "data": {"entries": 12},
        "level": "info",
        "dedupe_key": None,
    }
    values.update(overrides)
    return values


# --------------------------------------------------------------------------- #
# event writes
# --------------------------------------------------------------------------- #


def test_event_without_dedupe_is_a_plain_insert() -> None:
    statement = sql(ev.statement_for(ev.build_values(**base_values())))
    assert "INSERT INTO scrape_job_events" in statement
    assert "ON CONFLICT" not in statement


def test_event_with_dedupe_targets_the_partial_unique_index() -> None:
    statement = sql(ev.statement_for(ev.build_values(**base_values(dedupe_key="task-1"))))
    assert "ON CONFLICT (job_id, event_type, dedupe_key)" in statement
    assert "DO NOTHING" in statement
    # Must name the partial index predicate, or Postgres cannot match the index.
    assert "WHERE dedupe_key IS NOT NULL" in statement


def test_duplicate_delivery_writes_the_same_dedupe_key() -> None:
    """Celery is at-least-once: two deliveries must produce one conflict-safe write."""
    first = ev.build_values(**base_values(dedupe_key=JOB.hex))
    second = ev.build_values(**base_values(dedupe_key=JOB.hex))
    assert first["dedupe_key"] == second["dedupe_key"]
    first_sql, second_sql = sql(ev.statement_for(first)), sql(ev.statement_for(second))
    assert first_sql.split("VALUES")[0] == second_sql.split("VALUES")[0]


def test_non_string_payload_values_are_coerced() -> None:
    data = ev.prepare_data(
        {
            "job_id": JOB,
            "at": datetime(2026, 12, 31, 10, 30, tzinfo=UTC),
            "ratio": Decimal("1.5"),
            "nested": {"inner": [JOB, 1, None]},
        }
    )
    assert data["job_id"] == str(JOB)
    assert data["at"].startswith("2026-12-31")
    assert data["ratio"] == "1.5"
    assert data["nested"]["inner"][0] == str(JOB)


def test_message_and_dedupe_are_size_bounded() -> None:
    values = ev.build_values(**base_values(message="x" * 5000, dedupe_key="k" * 999))
    assert len(values["message"]) == ev.MAX_MESSAGE_CHARS
    assert len(values["dedupe_key"]) == ev.MAX_DEDUPE_CHARS


def test_unknown_level_falls_back_to_info() -> None:
    assert ev.build_values(**base_values(level="debug"))["level"] == "info"
    assert ev.build_values(**base_values(level="error"))["level"] == "error"


def test_oversized_payload_degrades_to_scalars() -> None:
    huge = {"blob": "y" * ev.MAX_DATA_CHARS, "kept": 3}
    prepared = ev.prepare_data(huge)
    assert prepared.get("kept") == 3
    assert "blob" not in prepared or len(str(prepared)) <= ev.MAX_DATA_CHARS


# --------------------------------------------------------------------------- #
# failure isolation: monitoring must never break a scrape
# --------------------------------------------------------------------------- #


def test_add_event_swallows_database_failure_and_rolls_back() -> None:
    session = RecordingSession(fail_on_execute=True)
    assert ev.add_event(session, **base_values()) is False
    assert session.rollbacks == 1


def test_add_event_success_does_not_commit_the_callers_transaction() -> None:
    """It participates in the caller's transaction (job_created commits with the job)."""
    session = RecordingSession()
    assert ev.add_event(session, **base_values()) is True
    assert session.commits == 0


def test_emit_event_uses_its_own_transaction_and_closes_it() -> None:
    session = RecordingSession()
    assert ev.emit_event(session_factory=lambda: session, **base_values()) is True
    assert session.commits == 1 and session.closes == 1


def test_emit_event_survives_a_broken_session_factory() -> None:
    def boom() -> Any:
        raise RuntimeError("no pool")

    assert ev.emit_event(session_factory=boom, **base_values()) is False


def test_emit_event_rolls_back_and_closes_on_execute_failure() -> None:
    session = RecordingSession(fail_on_execute=True)
    assert ev.emit_event(session_factory=lambda: session, **base_values()) is False
    assert session.rollbacks == 1 and session.closes == 1


def test_emit_event_never_raises_from_a_bad_payload() -> None:
    class Hostile:
        def __str__(self) -> str:
            raise RuntimeError("cannot stringify")

    result = ev.emit_event(
        session_factory=lambda: RecordingSession(), **base_values(data={"x": Hostile()})
    )
    assert result is False


# --------------------------------------------------------------------------- #
# cursor reads: replay, ordering, isolation
# --------------------------------------------------------------------------- #


def test_stream_statement_filters_workspace_and_cursor() -> None:
    statement = sql_lit(ev.stream_statement(workspace_id=WS, job_id=JOB, after_seq=42, limit=5))
    assert "scrape_job_events.workspace_id =" in statement
    assert "seq > 42" in statement
    assert "ORDER BY scrape_job_events.seq ASC" in statement
    assert "LIMIT 5" in statement


def test_stream_statement_can_scope_to_a_bulk_parent() -> None:
    statement = sql(ev.stream_statement(workspace_id=WS, parent_job_id=PARENT, after_seq=7))
    assert "parent_job_id =" in statement and "job_id IS NULL" not in statement


def test_stream_limit_is_clamped() -> None:
    assert "LIMIT 1000" in sql_lit(ev.stream_statement(workspace_id=WS, limit=99999))
    assert "LIMIT 1" in sql_lit(ev.stream_statement(workspace_id=WS, limit=0))


def test_read_events_returns_rows_in_cursor_order() -> None:
    rows = [SimpleNamespace(seq=n) for n in (5, 6, 7)]
    session = RecordingSession(rows=rows)
    found = ev.read_events(session, workspace_id=WS, job_id=JOB, after_seq=4)
    assert [r.seq for r in found] == [5, 6, 7]


def test_latest_seq_reads_the_max_cursor() -> None:
    session = RecordingSession(scalar=128)
    assert ev.latest_seq(session, workspace_id=WS, job_id=JOB) == 128
    assert "max(scrape_job_events.seq)" in sql(session.statements[0])



def test_event_payload_shape_is_ui_ready() -> None:
    event = SimpleNamespace(
        seq=9,
        job_id=JOB,
        parent_job_id=None,
        event_type="businesses_collected",
        level="info",
        message="12 businesses",
        data={"observed": 12},
        created_at=datetime(2026, 12, 31, tzinfo=UTC),
    )
    payload = ev.event_to_payload(event)  # type: ignore[arg-type]
    assert payload["seq"] == 9 and payload["type"] == "businesses_collected"
    assert payload["data"] == {"observed": 12}
    assert payload["created_at"].startswith("2026-12-31")


def test_events_module_holds_no_in_process_state() -> None:
    """State recovery rests on this: no subscriber registry that dies with the API process."""
    state = [
        n
        for n in dir(ev)
        if not n.startswith(("_", "MAX_", "EVENT_"))
        and n == n.lower()
        and isinstance(getattr(ev, n), (dict, list, set))
        and not callable(getattr(ev, n))
    ]
    assert state == [], f"module-level mutable state found: {state}"


# --------------------------------------------------------------------------- #
# progress derivation
# --------------------------------------------------------------------------- #


def test_percent_comes_from_completion_only() -> None:
    assert determinate(completed=40, failed=10, total=100) == (50.0, 50)
    # running/queued work must not count as progress
    progress = progress_from_counts(
        status="running", total=10, completed=1, failed=0, running=9, queued=0, collected=5
    )
    assert progress.percent == 10.0 and progress.mode == "determinate"


def test_zero_total_is_indeterminate_not_zero_percent() -> None:
    """A parent created before its children exist has no knowable denominator."""
    progress = progress_from_counts(
        status="queued", total=0, completed=0, failed=0, running=0, queued=0, collected=0
    )
    assert progress.mode == "indeterminate"
    assert progress.percent is None
    assert "total unknown" in progress.reason


def test_terminal_parent_reports_done_not_a_guess() -> None:
    progress = progress_from_counts(
        status="partial", total=10, completed=6, failed=2, running=0, queued=2, collected=40
    )
    assert progress.percent == 100.0 and progress.status == "partial"


def test_single_keyword_job_in_flight_is_indeterminate() -> None:
    job = SimpleNamespace(
        id=JOB, status="running", result_count=0, requests_planned=9, parent_id=None
    )
    progress = derive_single_progress(job)
    assert progress.mode == "indeterminate" and progress.percent is None
    assert "no observable sub-progress" in progress.reason


def test_single_keyword_job_completed_is_determinate() -> None:
    job = SimpleNamespace(
        id=JOB, status="completed", result_count=23, requests_planned=1, parent_id=None
    )
    progress = derive_single_progress(job)
    assert progress.percent == 100.0 and progress.collected == 23


def test_parent_progress_uses_counters_and_collected_total() -> None:
    parent = SimpleNamespace(
        id=PARENT,
        status="running",
        total_keywords=1000,
        completed_count=250,
        failed_count=25,
        running_count=4,
        queued_count=721,
        businesses_collected=11234,
    )
    progress = derive_parent_progress(parent)
    assert progress.percent == 27.5
    assert progress.total == 1000 and progress.collected == 11234
    assert progress.parent_job_id == str(PARENT)


def test_child_progress_reflects_attempts_and_outcome() -> None:
    child = SimpleNamespace(
        id=JOB, parent_id=PARENT, status="failed", result_count=0, requests_planned=16
    )
    progress = derive_child_progress(child)
    assert progress.mode == "determinate" and progress.percent == 100.0
    assert progress.failed == 1 and progress.requests_planned == 16


def test_progress_serialises_for_json() -> None:
    payload = derive_parent_progress(
        SimpleNamespace(
            id=PARENT,
            status="running",
            total_keywords=10,
            completed_count=3,
            failed_count=1,
            running_count=2,
            queued_count=4,
            businesses_collected=7,
        )
    ).to_dict()
    assert payload["percent"] == 40.0 and payload["kind"] == "bulk"


def test_determinate_requires_a_positive_total() -> None:
    with pytest.raises(ValueError):
        determinate(completed=1, failed=0, total=0)


# --------------------------------------------------------------------------- #
# worker heartbeats
# --------------------------------------------------------------------------- #


def test_heartbeat_upsert_updates_counters_in_sql() -> None:
    statement = sql(
        hb.upsert_statement(
            {"worker_id": "celery@w1", "hostname": "w1", "pid": 7, "state": "running",
             "pool": None, "concurrency": None, "queue": "scraping", "last_task_type": "x"},
            bump_started=True,
            bump_finished=False,
        )
    )
    assert "ON CONFLICT (worker_id) DO UPDATE" in statement
    # Counters are column arithmetic, not read-modify-write, so concurrent workers
    # cannot lose an increment.
    assert "tasks_started = (scrape_worker_heartbeats.tasks_started +" in statement
    assert "tasks_finished" not in statement.split("DO UPDATE")[1]
    assert "last_seen_at = now()" in statement


def test_stopped_heartbeat_records_finished_at() -> None:
    statement = sql(
        hb.upsert_statement(
            {"worker_id": "celery@w1", "hostname": "w1", "pid": 7, "state": "stopped",
             "pool": None, "concurrency": None, "queue": None, "last_task_type": None},
            bump_started=False,
            bump_finished=False,
        )
    )
    assert "finished_at = now()" in statement


def test_worker_identity_is_stable_and_well_formed() -> None:
    identity = hb.worker_identity()
    assert identity["worker_id"].startswith("celery@")
    assert identity["hostname"] and identity["pid"] > 0


def test_touch_isolates_failures() -> None:
    session = RecordingSession(fail_on_execute=True)
    assert hb.touch(session_factory=lambda: session) is False
    assert session.rollbacks == 1 and session.closes == 1


def test_touch_success_commits() -> None:
    session = RecordingSession()
    ok = hb.touch(session_factory=lambda: session, task_name="app.workers.x", bump_started=True)
    assert ok is True
    assert session.commits == 1


def test_liveness_is_evaluated_by_the_database_clock() -> None:
    """Requirement 7: an API restart must not re-derive staleness from process time."""
    statement = sql_lit(hb.list_workers_statement(stale_seconds=120))
    assert "now() - interval '120 seconds'" in statement
    assert "scrape_worker_heartbeats.last_seen_at >" in statement


def test_stale_seconds_is_clamped_and_int_cast() -> None:
    assert "interval '5 seconds'" in sql_lit(hb.list_workers_statement(stale_seconds=0))
    assert "interval '5 seconds'" in sql_lit(hb.list_workers_statement(stale_seconds=-100))
    # Never interpolate a non-numeric value into SQL.
    with pytest.raises((TypeError, ValueError)):
        hb.list_workers_statement(stale_seconds="90; DROP TABLE users")  # type: ignore[arg-type]


def test_models_match_expected_tables() -> None:
    assert ScrapeJobEvent.__tablename__ == "scrape_job_events"
    assert ScrapeWorkerHeartbeat.__tablename__ == "scrape_worker_heartbeats"
    index_names = {i.name for i in ScrapeJobEvent.__table__.indexes}
    assert "uq_events_dedupe" in index_names and "ix_events_job_seq" in index_names


def test_event_types_are_a_closed_vocabulary() -> None:
    from app.models.monitoring import ALL_EVENT_TYPES

    for name in (
        "job_created", "task_received", "request_started", "request_completed",
        "observations_saved", "businesses_collected", "query_failed", "job_completed",
    ):
        assert name in ALL_EVENT_TYPES, f"{name} is a required event (requirement 5)"
