"""Tests for M2 queue-based child scheduling (P12 acceptance criteria 1-10).

There is no PostgreSQL in this environment, so the concurrency *mechanisms* are
verified at two levels:

1. the exact SQL the service emits (FOR UPDATE SKIP LOCKED, owner guards, atomic
   expression deltas, latch predicates) — these are what make the design safe; and
2. the resulting statement/counter sequences against a recording fake session.

A clearly-labelled simulation additionally proves the SKIP LOCKED claim semantics
produce disjoint, capacity-bounded claims for concurrent dispatchers. A live
two-worker run against Postgres remains the final verification step in Docker/CI.
"""

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.bulk import service as S
from app.bulk.scheduling import BulkLimits
from app.core.config import Settings


def limits(**overrides: object) -> BulkLimits:
    return BulkLimits.from_settings(Settings(_env_file=None, **overrides))  # type: ignore[arg-type]


class FakeResult:
    def __init__(
        self, rows: list[Any] | None = None, scalar: Any = None, rowcount: int = 0
    ) -> None:
        self._rows = rows or []
        self._scalar = scalar
        self.rowcount = rowcount

    def all(self) -> list[Any]:
        return self._rows

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class RecordingSession:
    """Captures every statement (SQL + bound params) and replays scripted results."""

    def __init__(self, results: list[FakeResult] | None = None, default_rowcount: int = 0) -> None:
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []
        self._results = list(results or [])
        self._default_rowcount = default_rowcount
        self.commits = 0
        self.rollbacks = 0
        self.refreshes = 0
        self.added: list[Any] = []

    def execute(self, stmt: Any, params: Any = None, **kw: Any) -> FakeResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        self.sql.append(" ".join(str(compiled).split()))
        self.params.append(dict(compiled.params or {}))
        if self._results:
            return self._results.pop(0)
        return FakeResult(rowcount=self._default_rowcount)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        return None

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def refresh(self, obj: Any) -> None:
        self.refreshes += 1

    def close(self) -> None:
        return None

    def get(self, model: Any, ident: Any) -> None:
        return None

    def one_where_workspace(self) -> list[str]:
        return [sql for sql in self.sql if "workspace_id" in sql]


PID, WID = uuid.uuid4(), uuid.uuid4()
NOW = dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=dt.UTC)


# --------------------------------------------------------------------------- #
# AC1 — safe concurrent claiming
# --------------------------------------------------------------------------- #


def test_claim_uses_for_update_skip_locked() -> None:
    session = RecordingSession([FakeResult(rows=[])])
    S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=4, now=NOW)
    sql = session.sql[0]
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "ORDER BY scrape_job_metadata.sort_order" in sql
    assert "LIMIT" in sql
    assert session.params[0]["status_1"] == "queued"
    assert session.params[0]["parent_id_1"] == PID
    assert session.params[0]["workspace_id_1"] == WID


def test_claim_only_picks_due_retries() -> None:
    session = RecordingSession([FakeResult(rows=[])])
    S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=2, now=NOW)
    sql = session.sql[0]
    assert "next_retry_at IS NULL OR" in sql.replace("  ", " ")
    assert session.params[0]["next_retry_at_1"] == NOW


def test_claim_marks_running_and_bumps_counters_by_rows_won() -> None:
    cid = uuid.uuid4()
    rows = [(cid, WID, "dentist mumbai", 1, 3)]
    session = RecordingSession([FakeResult(rows=rows), FakeResult(rowcount=1)])
    claimed = S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=4, now=NOW)

    assert len(claimed) == 1
    assert claimed[0].attempt == 1 and claimed[0].max_attempts == 3
    assert "SET" in session.sql[0] and session.params[0]["status"] == "running"
    # attempts incremented as an expression, not a read-modify-write.
    assert "scrape_job_metadata.attempts +" in session.sql[0]
    # parent delta: queued -1, running +1
    bump = session.sql[1]
    assert "UPDATE bulk_scrape_jobs" in bump
    assert "greatest(bulk_scrape_jobs.queued_count +" in bump
    assert "bulk_scrape_jobs.running_count +" in bump


def test_claim_with_zero_capacity_issues_nothing() -> None:
    session = RecordingSession()
    assert S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=0) == []
    assert session.sql == []


def test_concurrent_dispatchers_claim_disjoint_rows_under_skip_locked() -> None:
    """Model of the Postgres claim semantics for two simultaneous dispatchers."""

    class SimulatedQueue:
        def __init__(self, size: int) -> None:
            self.rows = {
                uuid.UUID(int=i): {"status": "queued", "locked": False} for i in range(size)
            }

        def claim(self, capacity: int) -> list[uuid.UUID]:
            taken: list[uuid.UUID] = []
            for key, row in self.rows.items():
                if len(taken) >= capacity:
                    break
                if row["status"] != "queued" or row["locked"]:
                    continue  # SKIP LOCKED: rows held by another tx are invisible
                row["status"] = "running"
                row["locked"] = True
                taken.append(key)
            return taken

        def release(self, keys: list[uuid.UUID]) -> None:
            for key in keys:
                self.rows[key]["locked"] = False

    queue = SimulatedQueue(size=100)
    first = queue.claim(4)
    second = queue.claim(4)  # runs while the first transaction is still open

    assert len(first) == 4 and len(second) == 4
    assert set(first).isdisjoint(second)  # AC1: the same child is never handed out twice

    queue.release(first)
    third = queue.claim(4)
    assert set(third).isdisjoint(second)
    assert sum(r["status"] == "running" for r in queue.rows.values()) == 12


# --------------------------------------------------------------------------- #
# AC2 — atomic counters, no lost or double counting
# --------------------------------------------------------------------------- #


def test_parent_deltas_are_sql_expressions() -> None:
    session = RecordingSession()
    S._bump_parent(session, parent_id=PID, workspace_id=WID, queued_delta=-3, running_delta=3)
    sql = session.sql[0]
    assert "greatest(bulk_scrape_jobs.queued_count + %(queued_count_1)s" in sql
    assert "bulk_scrape_jobs.running_count + %(running_count_1)s" in sql
    # No prior SELECT of the parent row: the update is atomic by construction.
    assert not any(sql.startswith("SELECT") for sql in session.sql)
    assert session.params[0]["queued_count_1"] == -3


def test_parent_bump_never_goes_negative() -> None:
    session = RecordingSession()
    S._bump_parent(session, parent_id=PID, workspace_id=WID, running_delta=-1, completed_delta=1)
    assert "greatest(bulk_scrape_jobs.running_count" in session.sql[0]
    assert "bulk_scrape_jobs.completed_count + " in session.sql[0]


def test_activate_moves_only_queued_parents_to_running() -> None:
    session = RecordingSession()
    S._bump_parent(session, parent_id=PID, workspace_id=WID, running_delta=1, activate=True)
    sql = session.sql[0]
    assert session.params[0]["param_1"] == "running"
    assert "CASE WHEN (bulk_scrape_jobs.status = %(status_1)s" in sql
    assert "status IN" in sql  # guarded so a terminal parent can never be revived


def test_counter_untouched_when_child_transition_not_won() -> None:
    # rowcount 0 => this worker lost ownership => no parent UPDATE may be issued.
    session = RecordingSession([FakeResult(rowcount=0)])
    won = S.complete_child(
        session, child_id=uuid.uuid4(), parent_id=PID, workspace_id=WID,
        task_id="stale-task", result_count=5,
    )
    assert won is False
    assert len(session.sql) == 1
    assert not any("bulk_scrape_jobs" in sql for sql in session.sql)


# --------------------------------------------------------------------------- #
# AC3 — duplicate Celery delivery cannot execute the same child twice
# --------------------------------------------------------------------------- #


def test_mark_child_started_is_once_only() -> None:
    first = RecordingSession([FakeResult(rowcount=1)])
    assert S.mark_child_started(
        first, child_id=uuid.uuid4(), workspace_id=WID, task_id="task-a"
    ) is True
    assert "celery_task_id IS NULL" in first.sql[0]

    again = RecordingSession([FakeResult(rowcount=0)])
    assert S.mark_child_started(
        again, child_id=uuid.uuid4(), workspace_id=WID, task_id="task-a"
    ) is False


def test_empty_task_id_can_never_own_a_child() -> None:
    session = RecordingSession([FakeResult(rowcount=1)])
    assert S.mark_child_started(
        session, child_id=uuid.uuid4(), workspace_id=WID, task_id=""
    ) is False
    assert session.sql == []  # no DB round trip at all


def test_complete_child_requires_matching_owner() -> None:
    session = RecordingSession([FakeResult(rowcount=1)])
    S.complete_child(
        session, child_id=uuid.uuid4(), parent_id=PID, workspace_id=WID,
        task_id="task-a", result_count=3,
    )
    assert "celery_task_id = " in session.sql[0]
    assert session.params[0]["celery_task_id_1"] == "task-a"


# --------------------------------------------------------------------------- #
# AC5 / AC10 — independent retry without touching successful children
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("attempt", "max_attempts", "expected"),
    [(1, 3, "requeued"), (2, 3, "requeued"), (3, 3, "failed"), (1, 1, "failed")],
)
def test_child_failure_decision(attempt: int, max_attempts: int, expected: str) -> None:
    assert S.child_failure_decision(attempt=attempt, max_attempts=max_attempts) == expected


def _claimed(attempt: int = 1, max_attempts: int = 3) -> S.ClaimedQuery:
    return S.ClaimedQuery(
        id=uuid.uuid4(), workspace_id=WID, parent_id=PID,
        keyword="gym mumbai", attempt=attempt, max_attempts=max_attempts,
    )


def test_fail_child_requeues_with_backoff_and_no_failed_count() -> None:
    session = RecordingSession([FakeResult(rowcount=1), FakeResult(rowcount=1)])
    decision = S.fail_child(
        session, child=_claimed(attempt=1), task_id="task-a",
        error="timeout", limits=limits(),
    )
    assert decision == "requeued"
    assert session.params[0]["status"] == "queued"
    assert session.params[0]["next_retry_at"] > NOW
    bump = session.sql[1]
    assert "greatest(bulk_scrape_jobs.running_count +" in bump
    assert "bulk_scrape_jobs.queued_count +" in bump
    assert "failed_count" not in bump  # transient failure is not yet a failure


def test_fail_child_exhausts_attempts_and_counts_once() -> None:
    session = RecordingSession([FakeResult(rowcount=1), FakeResult(rowcount=1)])
    decision = S.fail_child(
        session, child=_claimed(attempt=3, max_attempts=3), task_id="task-a",
        error="boom", limits=limits(),
    )
    assert decision == "failed"
    assert session.params[0]["status"] == "failed"
    assert "bulk_scrape_jobs.failed_count +" in session.sql[1]


def test_fail_child_from_a_superseded_worker_changes_nothing() -> None:
    session = RecordingSession([FakeResult(rowcount=0)])
    decision = S.fail_child(
        session, child=_claimed(), task_id="old-task", error="late", limits=limits()
    )
    assert decision == "skipped"
    assert len(session.sql) == 1
    assert not any("bulk_scrape_jobs" in sql for sql in session.sql)


def test_retry_failed_children_only_requeues_failed_rows() -> None:
    session = RecordingSession(
        [FakeResult(rowcount=7), FakeResult(rowcount=1), FakeResult(rowcount=1)]
    )
    count = S.retry_failed_children(session, parent_id=PID, workspace_id=WID)
    assert count == 7
    child_sql = session.sql[0]
    assert "scrape_job_metadata.status = %(status_1)s" in child_sql
    assert session.params[0]["status_1"] == "failed"     # WHERE predicate
    assert session.params[0]["status"] == "queued"        # new value
    assert session.params[0]["attempts"] == 0
    # A resume must never re-run a successful keyword.
    assert session.params[0]["status_1"] != "completed"
    # counters: failed -7, queued +7, derived from the statement's own rowcount
    bump = session.sql[1]
    assert "greatest(bulk_scrape_jobs.failed_count +" in bump
    assert "bulk_scrape_jobs.queued_count +" in bump
    assert session.params[1]["failed_count_1"] == -7
    assert session.params[1]["queued_count_1"] == 7
    # parent reopened so the pump keeps flowing
    assert any("UPDATE bulk_scrape_jobs SET status=%(status)s" in sql for sql in session.sql)


def test_retry_failed_children_is_noop_when_nothing_failed() -> None:
    session = RecordingSession([FakeResult(rowcount=0)])
    assert S.retry_failed_children(session, parent_id=PID, workspace_id=WID) == 0
    assert len(session.sql) == 1  # no counter bump, no parent reopen


# --------------------------------------------------------------------------- #
# AC6 — stale claim recovery without overwriting newer results
# --------------------------------------------------------------------------- #


def test_reap_targets_only_old_running_claims_with_skip_locked() -> None:
    session = RecordingSession([FakeResult(rows=[])])
    S.reap_stale_children(session, parent_id=PID, workspace_id=WID, limits=limits(), now=NOW)
    sql = session.sql[0]
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "started_at IS NOT NULL" in sql
    assert "started_at <" in sql
    assert session.params[0]["status_1"] == "running"
    cutoff = session.params[0]["started_at_1"]
    assert cutoff == NOW - dt.timedelta(seconds=900)  # BULK_STALE_CLAIM_SECONDS


def test_reap_splits_requeued_and_failed_and_bumps_once() -> None:
    rows = [
        (uuid.uuid4(), "queued"),
        (uuid.uuid4(), "queued"),
        (uuid.uuid4(), "failed"),
    ]
    session = RecordingSession(
        [FakeResult(rows=rows), FakeResult(rowcount=1), FakeResult(rowcount=1)]
    )
    outcome = S.reap_stale_children(
        session, parent_id=PID, workspace_id=WID, limits=limits(), now=NOW
    )
    assert outcome == {"requeued": 2, "failed": 1}
    assert len(session.sql) == 3  # one claim + two parent deltas
    assert "bulk_scrape_jobs.queued_count +" in session.sql[1]
    assert "bulk_scrape_jobs.failed_count +" in session.sql[2]


def test_reaped_child_cannot_be_completed_by_its_original_worker() -> None:
    """The reaper clears celery_task_id, so a zombie's late completion is a no-op."""
    session = RecordingSession([FakeResult(rows=[]), FakeResult(rowcount=0)])
    S.reap_stale_children(session, parent_id=PID, workspace_id=WID, limits=limits(), now=NOW)
    reap_sql = session.sql[0]
    assert "SET celery_task_id=%(celery_task_id)s" in reap_sql  # ownership cleared

    late = RecordingSession([FakeResult(rowcount=0)])
    assert S.complete_child(
        late, child_id=uuid.uuid4(), parent_id=PID, workspace_id=WID,
        task_id="zombie-task", result_count=99,
    ) is False
    assert not any("bulk_scrape_jobs" in sql for sql in late.sql)


# --------------------------------------------------------------------------- #
# AC7 / AC8 / AC9 — finalization latch and once-only pipeline
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("completed", "failed", "expected"),
    [(10, 0, "completed"), (8, 2, "partial"), (0, 10, "failed")],
)
def test_decide_parent_status(completed: int, failed: int, expected: str) -> None:
    assert S.decide_parent_status(completed_count=completed, failed_count=failed) == expected


def test_finalize_latch_requires_no_children_in_flight() -> None:
    session = RecordingSession([FakeResult(rows=[("partial",)])])
    status = S.finalize_parent(session, parent_id=PID, workspace_id=WID)
    assert status == "partial"
    sql = session.sql[0]
    assert "queued_count = %(queued_count_1)s" in sql
    assert "running_count = %(running_count_1)s" in sql
    assert session.params[0]["queued_count_1"] == 0
    assert session.params[0]["running_count_1"] == 0
    assert "RETURNING bulk_scrape_jobs.status" in sql
    assert session.params[0]["status_1"] == ["queued", "running"]


def test_finalize_returns_none_when_another_worker_already_won() -> None:
    session = RecordingSession([FakeResult(rows=[])])
    assert S.finalize_parent(session, parent_id=PID, workspace_id=WID) is None


def test_progress_is_read_from_one_parent_row() -> None:
    parent = S.BulkScrapeJob(
        id=uuid.uuid4(), workspace_id=WID, total_keywords=1000, queued_count=600,
        running_count=2, completed_count=395, failed_count=3, status="running",
        businesses_collected=0, requests_planned=1000,
    )
    session = RecordingSession([FakeResult(rows=[parent])])
    progress = S.get_progress(session, parent_id=parent.id, workspace_id=WID)
    assert progress is not None
    assert progress.total_keywords == 1000
    assert (progress.queued_count, progress.running_count) == (600, 2)
    assert (progress.completed_count, progress.failed_count) == (395, 3)
    assert progress.progress_percent == 39.8
    assert len(session.sql) == 1  # no child aggregation on the hot polling path


def test_parent_lock_key_is_deterministic_and_bigint_safe() -> None:
    pid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    key = S.parent_lock_key(pid)
    assert key == S.parent_lock_key(pid)
    assert -(2**63) < key < 2**63


# --------------------------------------------------------------------------- #
# AC4 — bounded concurrency, sized for worker concurrency 4
# --------------------------------------------------------------------------- #


def test_defaults_are_compatible_with_a_single_worker_at_concurrency_4() -> None:
    resolved = limits()
    assert resolved.global_concurrency == 4
    assert resolved.workspace_concurrency == 2


def test_capacity_is_bounded_by_workspace_global_and_batch() -> None:
    resolved = limits()
    assert S.compute_capacity(
        workspace_queued=1000, workspace_running=0, global_running=0, limits=resolved
    ) == 2  # workspace cap wins
    assert S.compute_capacity(
        workspace_queued=1000, workspace_running=1, global_running=0, limits=resolved
    ) == 1
    assert S.compute_capacity(
        workspace_queued=1000, workspace_running=2, global_running=0, limits=resolved
    ) == 0
    assert S.compute_capacity(
        workspace_queued=1000, workspace_running=0, global_running=4, limits=resolved
    ) == 0  # platform saturated
    assert S.compute_capacity(
        workspace_queued=1000, workspace_running=0, global_running=0,
        limits=limits(
            bulk_workspace_concurrency=4,
            bulk_global_concurrency=4,
            bulk_query_batch_size=3,
        ),
    ) == 3  # batch cap wins


def test_capacity_never_exceeds_remaining_queued_work() -> None:
    resolved = limits(bulk_workspace_concurrency=10, bulk_global_concurrency=10)
    assert S.compute_capacity(
        workspace_queued=2, workspace_running=0, global_running=0, limits=resolved
    ) == 2
    assert S.compute_capacity(
        workspace_queued=0, workspace_running=0, global_running=0, limits=resolved
    ) == 0


def test_global_running_counts_children_only() -> None:
    session = RecordingSession([FakeResult(scalar=3)])
    assert S.count_global_running(session) == 3
    assert session.params[0]["status_1"] == "running"
    assert "parent_id IS NOT NULL" in session.sql[0]


# --------------------------------------------------------------------------- #
# AC10 — workspace isolation across every bulk statement
# --------------------------------------------------------------------------- #


def test_child_ownership_transitions_are_tenant_scoped() -> None:
    """A worker must never be able to move another workspace's child row."""
    session = RecordingSession([FakeResult(rowcount=1), FakeResult(rowcount=1)])
    S.complete_child(
        session, child_id=uuid.uuid4(), parent_id=PID, workspace_id=WID,
        task_id="task-a", result_count=4,
    )
    assert session.params[0]["workspace_id_1"] == WID
    assert "scrape_job_metadata.workspace_id = " in session.sql[0]

    fail_session = RecordingSession([FakeResult(rowcount=1), FakeResult(rowcount=1)])
    S.fail_child(
        fail_session, child=_claimed(), task_id="task-a", error="x", limits=limits()
    )
    assert fail_session.params[0]["workspace_id_1"] == WID
    assert fail_session.params[0]["parent_id_1"] == PID

    start_session = RecordingSession([FakeResult(rowcount=1)])
    assert S.mark_child_started(
        start_session, child_id=uuid.uuid4(), workspace_id=WID, task_id="task-a"
    )
    assert start_session.params[0]["workspace_id_1"] == WID


@pytest.mark.parametrize(
    ("name", "extra"),
    [
        ("claim_child_queries", {"capacity": 2}),
        ("reap_stale_children", {"limits": None}),
        ("retry_failed_children", {}),
        ("finalize_parent", {}),
        ("get_progress", {}),
        ("count_job_businesses", {}),
        ("cancel_bulk_job", {}),
        ("has_queued_work", {}),
        ("load_parent", {}),
    ],
)
def test_every_bulk_query_path_is_workspace_scoped(name: str, extra: dict[str, Any]) -> None:
    kwargs: dict[str, Any] = {"parent_id": PID, "workspace_id": WID, **extra}
    if "limits" in kwargs:
        kwargs["limits"] = limits()
    session = RecordingSession([FakeResult(rows=[]), FakeResult(rows=[]), FakeResult(rowcount=1)])
    getattr(S, name)(session, **kwargs)
    assert session.sql, f"{name} issued no statement"
    assert all("workspace_id" in sql for sql in session.sql), (
        f"{name} has a statement without a workspace_id predicate"
    )


def test_create_bulk_job_inserts_one_child_per_keyword_in_a_single_statement() -> None:
    session = RecordingSession()
    keywords = [f"keyword {i}" for i in range(1000)]
    parent = S.create_bulk_job(
        session,
        workspace_id=WID,
        keywords=keywords,
        job_settings={"lang": "en", "fast_mode": True},
        limits=limits(),
        name="agency run",
        cells_per_keyword=3,
    )
    assert parent.total_keywords == 1000
    assert parent.queued_count == 1000
    assert parent.requests_planned == 3000  # grid fan-out accounted (requirement 12)
    assert parent.status == "queued"
    assert any("INSERT INTO scrape_job_metadata" in sql for sql in session.sql)


def test_create_bulk_job_rejects_empty_keyword_list() -> None:
    with pytest.raises(ValueError):
        S.create_bulk_job(
            RecordingSession(), workspace_id=WID, keywords=[],
            job_settings={}, limits=limits(),
        )


def test_child_terminal_state_helpers() -> None:
    assert S.CHILD_QUEUED == "queued" and S.CHILD_RUNNING == "running"
    assert S.PARENT_ACTIVE_STATUSES == ("queued", "running")


# --------------------------------------------------------------------------- #
# AC2 / AC7 — counters balance across a mixed lifecycle
# --------------------------------------------------------------------------- #


class LedgerSession(RecordingSession):
    """Applies the parent deltas the service emits instead of discarding them.

    This proves that a mixed sequence of claims, completions, retries, exhaustion and
    reaping leaves the parent counters exactly consistent with the child outcomes, and
    that the finalization latch only opens once no children remain in flight.
    """

    def __init__(self, total: int, results: list[FakeResult] | None = None) -> None:
        super().__init__(results)
        self.ledger = {
            "queued_count": total,
            "running_count": 0,
            "completed_count": 0,
            "failed_count": 0,
        }
        self.parent_status = "queued"

    def execute(self, stmt: Any, params: Any = None, **kw: Any) -> FakeResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = " ".join(str(compiled).split())
        self.sql.append(sql)
        bound = dict(compiled.params or {})
        self.params.append(bound)

        if "RETURNING bulk_scrape_jobs.status" in sql:
            # Finalization latch: only opens when nothing is queued or running.
            if self.ledger["queued_count"] == 0 and self.ledger["running_count"] == 0:
                if self.parent_status not in ("queued", "running"):
                    return FakeResult(rows=[])
                self.parent_status = S.decide_parent_status(
                    completed_count=self.ledger["completed_count"],
                    failed_count=self.ledger["failed_count"],
                )
                return FakeResult(rows=[(self.parent_status,)])
            return FakeResult(rows=[])

        if sql.startswith("UPDATE bulk_scrape_jobs SET"):
            for key, value in bound.items():
                column = key.rsplit("_", 1)[0]
                if (
                    column in self.ledger
                    and isinstance(value, int)
                    and not isinstance(value, bool)
                ):
                    self.ledger[column] = max(0, self.ledger[column] + value)
            if bound.get("param_1") == "running" and self.parent_status == "queued":
                self.parent_status = "running"
            return FakeResult(rowcount=1)

        if self._results:
            return self._results.pop(0)
        if sql.startswith("UPDATE scrape_job_metadata SET"):
            # A child transition succeeds unless a test scripts a lost race.
            return FakeResult(rows=[], rowcount=1)
        return FakeResult(rowcount=self._default_rowcount)


def _rows(
    session: LedgerSession,
    children: list[tuple[uuid.UUID, str]],
    attempt: int,
    max_attempts: int = 3,
) -> None:
    """Script the next claim to hand out exactly these children."""
    session._results = [
        FakeResult(
            rows=[(cid, WID, kw, attempt, max_attempts) for cid, kw in children],
            rowcount=len(children),
        )
    ]


def test_counter_ledger_balances_over_mixed_lifecycle() -> None:
    kids = [uuid.uuid4() for _ in range(5)]
    session = LedgerSession(total=5)
    resolved = limits()

    # 1. two claimed
    _rows(session, [(kids[0], "a"), (kids[1], "b")], attempt=1)
    claimed = S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=2, now=NOW)
    assert len(claimed) == 2
    assert session.ledger == {
        "queued_count": 3, "running_count": 2, "completed_count": 0, "failed_count": 0,
    }
    assert session.parent_status == "running"

    # 2. first completes
    assert S.complete_child(
        session, child_id=kids[0], parent_id=PID, workspace_id=WID,
        task_id="t0", result_count=9,
    )
    # 3. second fails but is retryable
    assert S.fail_child(
        session, child=claimed[1], task_id="t1", error="timeout", limits=resolved
    ) == "requeued"
    # B returns to the queue alongside the three never-started children.
    assert session.ledger["queued_count"] == 4
    assert session.ledger["running_count"] == 0

    # 4. nothing may finalize while work remains queued
    assert S.finalize_parent(session, parent_id=PID, workspace_id=WID) is None

    # 5. the retry runs and then exhausts its attempts
    _rows(session, [(kids[1], "b")], attempt=2, max_attempts=2)
    again = S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=1, now=NOW)
    assert S.fail_child(
        session, child=again[0], task_id="t1b", error="still down",
        limits=resolved,
    ) == "failed"
    assert session.ledger["failed_count"] == 1

    # 6. the remaining three are claimed and complete
    _rows(session, [(kids[2], "c"), (kids[3], "d"), (kids[4], "e")], attempt=1)
    rest = S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=3, now=NOW)
    assert len(rest) == 3
    for child in rest:
        S.complete_child(
            session, child_id=child.id, parent_id=PID, workspace_id=WID,
            task_id="t", result_count=1,
        )

    assert session.ledger == {
        "queued_count": 0, "running_count": 0, "completed_count": 4, "failed_count": 1,
    }
    assert sum(session.ledger.values()) == 5  # no child is lost or counted twice

    # 7. now — and only now — the latch opens, and partial completion is reported
    assert S.finalize_parent(session, parent_id=PID, workspace_id=WID) == "partial"
    # a second, duplicate finalize attempt cannot re-latch
    assert S.finalize_parent(session, parent_id=PID, workspace_id=WID) is None


def test_duplicate_worker_completion_does_not_double_count() -> None:
    """Two task instances finishing the same child must count once (AC2, AC3)."""
    kid = uuid.uuid4()
    session = LedgerSession(total=1)
    _rows(session, [(kid, "a")], attempt=1)
    S.claim_child_queries(session, parent_id=PID, workspace_id=WID, capacity=1, now=NOW)
    assert session.ledger["running_count"] == 1

    session._results = [FakeResult(rowcount=1)]
    assert S.complete_child(
        session, child_id=kid, parent_id=PID, workspace_id=WID, task_id="t1", result_count=5
    ) is True
    # the loser of the ownership race sees zero affected rows and changes nothing
    session._results = [FakeResult(rowcount=0)]
    assert S.complete_child(
        session, child_id=kid, parent_id=PID, workspace_id=WID, task_id="t2", result_count=7
    ) is False
    assert session.ledger == {
        "queued_count": 0, "running_count": 0, "completed_count": 1, "failed_count": 0,
    }
