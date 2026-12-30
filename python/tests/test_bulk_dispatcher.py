"""Tests for the bulk Celery pump and child runner (P12 M2: AC3, AC5, AC7-AC10).

Tasks are executed eagerly with ``.apply(task_id=...)`` so a bound task receives a real
``request.id`` outside a worker, which is what the ownership guards depend on. Every
scheduling call and every service function used by the tasks is replaced with a spy, so
no broker or database is required.
"""

import uuid
from typing import Any

import pytest

from app.bulk.service import ClaimedQuery
from app.core.config import Settings
from app.workers import bulk_tasks as module
from app.workers.pipeline import PipelineCounters

WID = uuid.uuid4()
PID = uuid.uuid4()


class TaskSession:
    """Minimal Session double that records ordering-relevant calls."""

    def __init__(self, row: Any = None) -> None:
        self.row = row
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0
        self.order: list[str] = []

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        class R:
            rowcount = 1

            def all(self) -> list[Any]:
                return []

            def first(self) -> Any:
                return None

            def scalar(self) -> Any:
                return 0

            def scalar_one_or_none(self) -> Any:
                return None

        return R()

    def get(self, model: Any, ident: Any) -> Any:
        return self.row

    def add(self, obj: Any) -> None:
        return None

    def flush(self) -> None:
        return None

    def commit(self) -> None:
        self.commits += 1
        self.order.append("commit")

    def rollback(self) -> None:
        self.rollbacks += 1

    def refresh(self, obj: Any) -> None:
        return None

    def close(self) -> None:
        self.closed += 1


class Spy:
    def __init__(self, returns: Any = None) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.delayed: list[tuple[Any, ...]] = []
        self.scheduled: list[tuple[Any, Any]] = []
        self.returns = returns

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.returns

    def delay(self, *args: Any) -> None:
        self.delayed.append(args)

    def apply_async(self, args: Any = None, countdown: Any = None, **kw: Any) -> None:
        self.scheduled.append((args, countdown))


class Parent:
    def __init__(self, **kw: Any) -> None:
        self.id = PID
        self.workspace_id = WID
        self.status: str = str(kw.get("status", "running"))
        self.total_keywords = int(kw.get("total_keywords", 10))
        self.queued_count = int(kw.get("queued_count", 8))
        self.running_count = int(kw.get("running_count", 2))
        self.completed_count = int(kw.get("completed_count", 0))
        self.failed_count = int(kw.get("failed_count", 0))
        self.businesses_collected = 0
        self.requests_planned = int(kw.get("requests_planned", 10))
        self.job_settings: dict[str, Any] = dict(
            kw.get("job_settings", {"lang": "en", "fast_mode": True})
        )
        self.is_terminal = self.status in ("completed", "partial", "failed", "cancelled")
        self.progress_percent = 0.0


class ChildRow:
    def __init__(self, keyword: str = "dentist mumbai") -> None:
        self.id = uuid.uuid4()
        self.keyword = keyword
        self.workspace_id = WID


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch the pump's collaborators; each test overrides what it needs."""
    session = TaskSession(row=ChildRow())
    spies = {
        "session": session,
        "run_child": Spy(),
        "finalize_task": Spy(),
        "schedule": Spy(),
        "lock": Spy(returns=True),
        "parent": Spy(returns=Parent()),
        "reap": Spy(returns={"requeued": 0, "failed": 0}),
        "global_running": Spy(returns=0),
        "capacity": Spy(returns=2),
        "claim": Spy(returns=[]),
        "finalize": Spy(returns=None),
        "queued_work": Spy(returns=False),
    }
    monkeypatch.setattr(module, "get_session_factory", lambda: (lambda: session))
    monkeypatch.setattr(module, "schedule_dispatch", spies["schedule"])
    monkeypatch.setattr(module, "run_child_query", spies["run_child"])
    monkeypatch.setattr(module, "finalize_bulk_job", spies["finalize_task"])
    monkeypatch.setattr(module, "try_acquire_parent_lock", spies["lock"])
    monkeypatch.setattr(module, "load_parent", spies["parent"])
    monkeypatch.setattr(module, "reap_stale_children", spies["reap"])
    monkeypatch.setattr(module, "count_global_running", spies["global_running"])
    monkeypatch.setattr(module, "compute_capacity", spies["capacity"])
    monkeypatch.setattr(module, "claim_child_queries", spies["claim"])
    monkeypatch.setattr(module, "finalize_parent", spies["finalize"])
    monkeypatch.setattr(module, "has_queued_work", spies["queued_work"])
    return spies


def dispatch() -> dict[str, Any]:
    return module.dispatch_parent(str(PID), str(WID))


# --------------------------------------------------------------------------- #
# AC3 — duplicate pump delivery must not duplicate work
# --------------------------------------------------------------------------- #


def test_pump_without_advisory_lock_claims_nothing(env: dict) -> None:
    env["lock"].returns = False
    result = dispatch()
    assert result["skipped"] == "another_dispatcher"
    assert result["dispatched"] == 0
    assert env["claim"].calls == []
    assert env["run_child"].delayed == []
    assert env["session"].rollbacks == 1
    assert env["session"].closed == 1


def test_pump_skips_terminal_parent(env: dict) -> None:
    env["parent"].returns = Parent(status="completed")
    assert dispatch()["skipped"] == "terminal"
    assert env["claim"].calls == []


def test_pump_skips_cancelled_parent(env: dict) -> None:
    env["parent"].returns = Parent(status="cancelled")
    assert dispatch()["skipped"] == "cancelled"


def test_pump_ignores_missing_parent(env: dict) -> None:
    env["parent"].returns = None
    assert dispatch()["skipped"] == "not_found"


def test_pump_only_reaps_when_children_are_in_flight(env: dict) -> None:
    env["parent"].returns = Parent(running_count=0, queued_count=5)
    dispatch()
    assert env["reap"].calls == []  # nothing can be stale


def test_pump_commits_claim_before_enqueuing_children(env: dict) -> None:
    """A child task must never start before its claim is visible to other workers."""
    child = ClaimedQuery(
        id=uuid.uuid4(), workspace_id=WID, parent_id=PID,
        keyword="gym", attempt=1, max_attempts=3,
    )
    env["claim"].returns = [child]

    result = dispatch()

    assert result["dispatched"] == 1
    session: TaskSession = env["session"]
    assert session.order[:1] == ["commit"], "claim must commit before dispatch"
    assert len(env["run_child"].delayed) == 1
    pid, cid, wid, attempt, max_attempts = env["run_child"].delayed[0]
    assert (pid, cid, wid) == (str(PID), str(child.id), str(WID))
    assert (attempt, max_attempts) == (1, 3)


def test_pump_carries_capacity_limit_into_claim(env: dict) -> None:
    env["capacity"].returns = 0
    dispatch()
    assert env["claim"].calls == []  # saturated: no claim attempted at all
    assert len(env["global_running"].calls) == 1


def test_pump_reschedules_itself_while_queued_work_remains(env: dict) -> None:
    env["parent"].returns = Parent(queued_count=3)
    env["capacity"].returns = 0
    result = dispatch()
    assert result["remaining_queued"] == 3
    assert env["schedule"].calls, "pump must re-arm so queued children eventually run"
    assert env["finalize_task"].scheduled == []


def test_pump_enqueues_finalize_only_when_it_wins_the_latch(env: dict) -> None:
    env["parent"].returns = Parent(queued_count=0, running_count=0)
    env["finalize"].returns = "partial"
    env["capacity"].returns = 0
    result = dispatch()
    assert result["finalized"] == "partial"
    assert len(env["finalize_task"].scheduled) == 1
    assert env["finalize_task"].scheduled[0][0] == [str(PID), str(WID)]


def test_pump_error_does_not_strand_the_job(env: dict) -> None:
    def boom(*a: Any, **k: Any) -> bool:
        raise RuntimeError("db down")

    module.try_acquire_parent_lock = boom  # type: ignore[assignment]
    try:
        result = dispatch()
    finally:
        module.try_acquire_parent_lock = env["lock"]  # type: ignore[assignment]
    assert result["dispatched"] == 0
    assert "error" in result
    assert env["session"].rollbacks == 1
    assert env["schedule"].calls, "a failed pump must re-arm itself"


# --------------------------------------------------------------------------- #
# AC3 / AC7 — child runner
# --------------------------------------------------------------------------- #


def run_child(monkeypatch: pytest.MonkeyPatch, *, owned: bool, child: ChildRow,
              parent: Any = None, **overrides: Any) -> dict[str, Any]:
    session = TaskSession(row=child)
    spies = {
        "start": Spy(returns=owned),
        "execute": Spy(returns={"observed": 12, "inserted": 12, "duplicate": 0, "failed": 0}),
        "complete": Spy(returns=overrides.get("completed", True)),
        "fail": Spy(returns=overrides.get("decision", "requeued")),
        "finalize": Spy(returns=overrides.get("finalized")),
        "queued": Spy(returns=overrides.get("pending", False)),
        "parent": Spy(returns=parent if parent is not None else Parent(status="running")),
        "schedule": Spy(),
    }
    monkeypatch.setattr(module, "get_session_factory", lambda: (lambda: session))
    monkeypatch.setattr(module, "mark_child_started", spies["start"])
    monkeypatch.setattr(module, "load_parent", spies["parent"])
    monkeypatch.setattr(module, "execute_scrape_job", spies["execute"])
    monkeypatch.setattr(module, "complete_child", spies["complete"])
    monkeypatch.setattr(module, "fail_child", spies["fail"])
    monkeypatch.setattr(module, "finalize_parent", spies["finalize"])
    monkeypatch.setattr(module, "has_queued_work", spies["queued"])
    monkeypatch.setattr(module, "schedule_dispatch", spies["schedule"])

    result = module.run_child_query.apply(
        args=[str(PID), str(child.id), str(WID), 1, 3], task_id="task-1"
    ).get()
    return {"result": result, "session": session, **spies}


def test_duplicate_child_delivery_never_scraps(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = run_child(monkeypatch, owned=False, child=ChildRow())
    assert probe["result"]["status"] == "duplicate"
    assert probe["execute"].calls == []
    assert probe["complete"].calls == []
    assert probe["fail"].calls == []
    assert probe["session"].commits == 1


def test_child_runs_the_existing_single_keyword_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    child = ChildRow(keyword="loan agency pune")
    probe = run_child(monkeypatch, owned=True, child=child)
    assert probe["result"]["status"] == "completed"
    assert probe["result"]["result_count"] == 12

    spec, kwargs = probe["execute"].calls[0]
    assert kwargs["finalize_job_row"] is False   # the parent-owning transition wins
    assert kwargs["defer_pipeline"] is True      # P10 runs once per parent
    assert kwargs["source_job_id"] == str(child.id)
    assert kwargs["job_metadata_id"] == str(child.id)
    assert spec[0].keyword == "loan agency pune"
    assert spec[0].lang == "en" and spec[0].fast_mode is True


def test_child_inherits_parent_job_settings_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    child = ChildRow()
    parent = Parent(
        status="running",
        job_settings={"lang": "hi", "max_depth": 4, "fast_mode": False, "zoom": 12},
    )
    probe = run_child(monkeypatch, owned=True, child=child, parent=parent)
    spec, _ = probe["execute"].calls[0]
    assert spec[0].lang == "hi"
    assert spec[0].max_depth == 4
    assert spec[0].zoom == 12
    assert spec[0].fast_mode is False


def test_child_abandons_work_for_cancelled_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = run_child(
        monkeypatch, owned=True, child=ChildRow(), parent=Parent(status="cancelled")
    )
    assert probe["result"]["status"] == "abandoned"
    assert probe["execute"].calls == []


def test_child_completion_that_loses_ownership_reports_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = run_child(monkeypatch, owned=True, child=ChildRow(), completed=False)
    assert probe["result"]["status"] == "superseded"


def test_child_failure_uses_retry_path_and_wakes_pump(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("playwright exploded")

    child = ChildRow()
    session = TaskSession(row=child)
    fail = Spy(returns="requeued")
    finalize = Spy(returns=None)
    queued = Spy(returns=True)
    schedule = Spy()
    monkeypatch.setattr(module, "get_session_factory", lambda: (lambda: session))
    monkeypatch.setattr(module, "mark_child_started", Spy(returns=True))
    monkeypatch.setattr(module, "load_parent", Spy(returns=Parent(status="running")))
    monkeypatch.setattr(module, "execute_scrape_job", explode)
    monkeypatch.setattr(module, "fail_child", fail)
    monkeypatch.setattr(module, "finalize_parent", finalize)
    monkeypatch.setattr(module, "has_queued_work", queued)
    monkeypatch.setattr(module, "schedule_dispatch", schedule)

    result = module.run_child_query.apply(
        args=[str(PID), str(child.id), str(WID), 1, 3], task_id="task-1"
    ).get()

    assert result == {"child_id": str(child.id), "status": "failed", "decision": "requeued"}
    assert fail.calls and fail.calls[0][1]["error"].startswith("playwright exploded")
    assert session.rollbacks == 1
    assert schedule.calls, "a requeued child must wake the pump"


def test_final_child_failure_can_finalize_the_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    child = ChildRow()
    session = TaskSession(row=child)
    finalize = Spy(returns="failed")
    scheduled = Spy()
    monkeypatch.setattr(module, "get_session_factory", lambda: (lambda: session))
    monkeypatch.setattr(module, "mark_child_started", Spy(returns=True))
    monkeypatch.setattr(module, "load_parent", Spy(returns=Parent(status="running")))

    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("fatal")

    monkeypatch.setattr(module, "execute_scrape_job", explode)
    monkeypatch.setattr(module, "fail_child", Spy(returns="failed"))
    monkeypatch.setattr(module, "finalize_parent", finalize)
    monkeypatch.setattr(module, "has_queued_work", Spy(returns=False))
    monkeypatch.setattr(module, "schedule_dispatch", scheduled)
    finalize_task = Spy()
    monkeypatch.setattr(module, "finalize_bulk_job", finalize_task)

    result = module.run_child_query.apply(
        args=[str(PID), str(child.id), str(WID), 3, 3], task_id="task-1"
    ).get()

    assert result["status"] == "failed"
    assert result["decision"] == "failed"
    assert len(finalize_task.scheduled) == 1, "terminal parent must trigger the pipeline once"
    assert scheduled.calls == []  # no more work to pump


def test_child_completion_wakes_pump_when_more_work_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = run_child(monkeypatch, owned=True, child=ChildRow(), pending=True)
    assert probe["result"]["status"] == "completed"
    assert probe["schedule"].calls


def test_child_completion_triggers_pipeline_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = ChildRow()
    session = TaskSession(row=child)
    finalize_task = Spy()
    monkeypatch.setattr(module, "get_session_factory", lambda: (lambda: session))
    monkeypatch.setattr(module, "mark_child_started", Spy(returns=True))
    monkeypatch.setattr(module, "load_parent", Spy(returns=Parent(status="running")))
    monkeypatch.setattr(
        module, "execute_scrape_job",
        Spy(returns={"observed": 3, "inserted": 3, "duplicate": 0, "failed": 0}),
    )
    monkeypatch.setattr(module, "complete_child", Spy(returns=True))
    monkeypatch.setattr(module, "finalize_parent", Spy(returns="completed"))
    monkeypatch.setattr(module, "has_queued_work", Spy(returns=False))
    monkeypatch.setattr(module, "schedule_dispatch", Spy())
    monkeypatch.setattr(module, "finalize_bulk_job", finalize_task)

    module.run_child_query.apply(
        args=[str(PID), str(child.id), str(WID), 1, 3], task_id="task-1"
    )
    assert len(finalize_task.scheduled) == 1


# --------------------------------------------------------------------------- #
# AC8 / AC9 — finalize task drains the pipeline, bounded and idempotent
# --------------------------------------------------------------------------- #


@pytest.fixture
def finalize_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    session = TaskSession()
    spies = {
        "session": session,
        "pipeline": [],
        "count": Spy(returns=42),
        "record": Spy(),
    }
    monkeypatch.setattr(module, "get_session_factory", lambda: (lambda: session))
    monkeypatch.setattr(module, "count_job_businesses", spies["count"])
    monkeypatch.setattr(module, "set_businesses_collected", spies["record"])
    return spies


def _stub_pipeline(monkeypatch: pytest.MonkeyPatch, outputs: list[PipelineCounters]) -> list[int]:
    seen: list[int] = []

    def fake(*args: Any, **kwargs: Any) -> PipelineCounters:
        seen.append(len(seen) + 1)
        return outputs[min(len(seen) - 1, len(outputs) - 1)]

    monkeypatch.setattr(module, "process_workspace_observations", fake)
    return seen


def test_finalize_drains_until_a_pass_does_no_work(
    finalize_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _stub_pipeline(
        monkeypatch,
        [
            PipelineCounters(normalized=10, linked_existing=2, classified=10, scored=10),
            PipelineCounters(),
        ],
    )
    result = module.finalize_bulk_job(str(PID), str(WID))
    assert seen == [1, 2]  # stops as soon as the backlog is empty
    assert result["status"] == "pipeline_done"
    assert result["normalized"] == 10
    assert result["businesses_collected"] == 42
    assert finalize_env["record"].calls[0][1]["count"] == 42
    assert finalize_env["session"].commits == 1


def test_finalize_passes_are_bounded(
    finalize_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _stub_pipeline(
        monkeypatch,
        [PipelineCounters(normalized=1, linked_existing=1, classified=1, scored=1)],
    )
    monkeypatch.setattr(
        module, "get_settings",
        lambda: Settings(_env_file=None, bulk_pipeline_max_passes=3),
    )
    module.finalize_bulk_job(str(PID), str(WID))
    assert len(seen) == 3, "drain loop must be bounded so a worker is never pinned"


def test_finalize_is_idempotent_on_redelivery(
    finalize_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline(monkeypatch, [PipelineCounters()])
    module.finalize_bulk_job(str(PID), str(WID))
    module.finalize_bulk_job(str(PID), str(WID))
    counts = [call[1]["count"] for call in finalize_env["record"].calls]
    assert counts == [42, 42], "recorded as an absolute recount, never an increment"


def test_finalize_reports_errors_without_crashing_the_worker(
    finalize_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(module, "process_workspace_observations", boom)
    result = module.finalize_bulk_job(str(PID), str(WID))
    assert result["status"] == "error"
    assert finalize_env["session"].rollbacks == 1


def test_legacy_single_keyword_defaults_are_unchanged() -> None:
    """AC10: execute_scrape_job keeps today's behaviour unless bulk opts in."""
    import inspect

    from app.workers.scrape_tasks import execute_scrape_job

    params = inspect.signature(execute_scrape_job).parameters
    assert params["defer_pipeline"].default is False
    assert params["finalize_job_row"].default is True
    assert params["source_job_id"].default is None
