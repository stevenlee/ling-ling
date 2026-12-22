from datetime import datetime, timedelta
from pathlib import Path


from watchers.maintenance_scheduler import (
    MaintenanceResult,
    global_busy_state,
    MaintenanceScheduler,
    MaintenanceTask,
)


class FakeLLM:
    pass


def make_scheduler(tmp_path, task):
    return MaintenanceScheduler(
        Path(tmp_path),
        FakeLLM(),
        rag=None,
        tasks=[task],
        state_file=tmp_path / "maintenance_state.json",
        poll_seconds=1,
        enabled=True,
    )


def test_daily_task_runs_once_per_day(tmp_path):
    calls = []

    def action():
        calls.append("run")
        return MaintenanceResult("succeeded", "ok")

    task = MaintenanceTask(name="daily", action=action, daily=True, idle_required=False)
    scheduler = make_scheduler(tmp_path, task)
    now = datetime(2026, 5, 24, 10, 0)

    assert scheduler.run_due_once(now) == ["daily"]
    assert scheduler.run_due_once(now + timedelta(hours=1)) == []
    assert scheduler.run_due_once(now + timedelta(days=1)) == ["daily"]
    assert calls == ["run", "run"]


def test_task_respects_hour_window(tmp_path):
    calls = []

    def action():
        calls.append("run")
        return MaintenanceResult("succeeded", "ok")

    task = MaintenanceTask(
        name="windowed",
        action=action,
        daily=True,
        idle_required=False,
        window_start_hour=1,
        window_end_hour=5,
    )
    scheduler = make_scheduler(tmp_path, task)

    assert scheduler.run_due_once(datetime(2026, 5, 24, 0, 59)) == []
    assert scheduler.run_due_once(datetime(2026, 5, 24, 1, 0)) == ["windowed"]
    assert calls == ["run"]


def test_scheduler_persists_state_across_instances(tmp_path):
    calls = []

    def action():
        calls.append("run")
        return MaintenanceResult("succeeded", "ok")

    task = MaintenanceTask(name="daily", action=action, daily=True, idle_required=False)
    now = datetime(2026, 5, 24, 10, 0)

    scheduler = make_scheduler(tmp_path, task)
    assert scheduler.run_due_once(now) == ["daily"]

    scheduler2 = make_scheduler(tmp_path, task)
    assert scheduler2.run_due_once(now + timedelta(hours=2)) == []
    assert calls == ["run"]


class MockTraceStore:
    def __init__(self):
        self.pruned = False
        self.stale_reaped = False

    def prune_old(self):
        self.pruned = True

    def reap_stale_runs(self, max_age_hours: float = 24.0) -> int:
        self.stale_reaped = True
        return 0


class MockLLMForDefaultTasks:
    def __init__(self, trace_store=None):
        self.trace_store = trace_store


def test_default_tasks_registration(tmp_path):
    llm = MockLLMForDefaultTasks()
    scheduler = MaintenanceScheduler(
        project_root=Path(tmp_path),
        llm=llm,
        rag=None,
        state_file=tmp_path / "maintenance_state.json",
        enabled=False,
    )
    task_names = [t.name for t in scheduler.tasks]
    assert "trace_prune_daily" in task_names

    prune_task = next(t for t in scheduler.tasks if t.name == "trace_prune_daily")
    assert prune_task.daily is True
    assert prune_task.idle_required is False

    result1 = prune_task.action()
    assert result1.status == "skipped"

    store = MockTraceStore()
    llm.trace_store = store
    result2 = prune_task.action()
    assert result2.status == "succeeded"
    assert store.pruned is True


def test_echo_canary_task_registered(tmp_path):
    # F1 defense 5 monitoring is scheduled (weekly, idle-gated). Action not
    # invoked here — it scans the real vault; its logic is covered in
    # test_echo_canary.py.
    scheduler = MaintenanceScheduler(
        project_root=Path(tmp_path),
        llm=MockLLMForDefaultTasks(),
        rag=None,
        state_file=tmp_path / "maintenance_state.json",
        enabled=False,
    )
    names = [t.name for t in scheduler.tasks]
    assert "echo_canary_weekly" in names
    t = next(t for t in scheduler.tasks if t.name == "echo_canary_weekly")
    assert t.interval_seconds == 7 * 86400 and t.idle_required is True


def test_self_assessment_task_registered(tmp_path):
    # Metacognition M1: weekly, idle-gated, read-only. Action not invoked here
    # (covered in test_self_assessment.py).
    scheduler = MaintenanceScheduler(
        project_root=Path(tmp_path),
        llm=MockLLMForDefaultTasks(),
        rag=None,
        state_file=tmp_path / "maintenance_state.json",
        enabled=False,
    )
    names = [t.name for t in scheduler.tasks]
    assert "self_assessment_weekly" in names
    t = next(t for t in scheduler.tasks if t.name == "self_assessment_weekly")
    assert t.interval_seconds == 7 * 86400 and t.idle_required is True


def test_autotune_task_registered(tmp_path):
    # Metacognition M4: weekly, idle-gated. Action no-ops unless AUTOTUNE_ENABLED
    # (covered in test_autotune.py).
    scheduler = MaintenanceScheduler(
        project_root=Path(tmp_path),
        llm=MockLLMForDefaultTasks(),
        rag=None,
        state_file=tmp_path / "maintenance_state.json",
        enabled=False,
    )
    names = [t.name for t in scheduler.tasks]
    assert "autotune_weekly" in names
    t = next(t for t in scheduler.tasks if t.name == "autotune_weekly")
    assert t.interval_seconds == 7 * 86400 and t.idle_required is True


def test_full_insight_date_part_supports_old_and_new_filenames():
    old_path = Path("🎐full-insight-20260529-213000.md")
    new_path = Path("[20260530-101119][Siddhartha][full-insight].md")

    assert MaintenanceScheduler._full_insight_date_part(old_path) == "20260529"
    assert MaintenanceScheduler._full_insight_date_part(new_path) == "20260530"
    assert (
        MaintenanceScheduler._full_insight_date_part(Path("[20260530][Vault][insight-recency].md"))
        is None
    )


# ── R7-E: busy-lock acquisition must not stomp a concurrent owner ──────


def _result_action(calls):
    def action():
        calls.append(1)
        return MaintenanceResult(status="succeeded", summary="ok")

    return action


def test_idle_task_skips_when_owner_already_busy(tmp_path):
    calls = []
    task = MaintenanceTask(name="idle_t", action=_result_action(calls), idle_required=True)
    scheduler = make_scheduler(tmp_path, task)
    assert global_busy_state.try_set_busy() is True  # a user/other owner holds busy
    try:
        scheduler._run_task(task, datetime(2026, 6, 13, 3, 0))
        assert calls == []  # task did not run
        assert global_busy_state.is_busy() is True  # owner's lock untouched
    finally:
        global_busy_state.set_busy(False)


def test_non_idle_task_runs_but_does_not_release_foreign_lock(tmp_path):
    calls = []
    task = MaintenanceTask(name="bench", action=_result_action(calls), idle_required=False)
    scheduler = make_scheduler(tmp_path, task)
    assert global_busy_state.try_set_busy() is True
    try:
        scheduler._run_task(task, datetime(2026, 6, 13, 3, 0))
        assert calls == [1]  # non-idle task ran anyway
        assert global_busy_state.is_busy() is True  # but did NOT clear the owner's lock
    finally:
        global_busy_state.set_busy(False)


def test_task_acquires_and_releases_when_idle(tmp_path):
    calls = []
    task = MaintenanceTask(name="idle_t", action=_result_action(calls), idle_required=True)
    scheduler = make_scheduler(tmp_path, task)
    assert global_busy_state.is_busy() is False
    scheduler._run_task(task, datetime(2026, 6, 13, 3, 0))
    assert calls == [1]
    assert global_busy_state.is_busy() is False  # acquired then released


def test_failed_result_is_failed_in_trace_and_state_and_releases_lock(tmp_path):
    import sqlite3

    from services.trace_store import TraceStore

    store = TraceStore(tmp_path / "trace.sqlite")

    class LLM:
        def trace_run(self, **kwargs):
            return store.run(**kwargs)

    task = MaintenanceTask(
        name="evidence_traceback_daily",
        daily=True,
        action=lambda: MaintenanceResult("failed", "1 incomplete claim(s); report saved"),
    )
    scheduler = MaintenanceScheduler(
        tmp_path,
        LLM(),
        rag=None,
        tasks=[task],
        state_file=tmp_path / "state.json",
        enabled=True,
    )
    now = datetime(2026, 10, 29, 3)
    assert not global_busy_state.is_busy()
    assert scheduler.run_due_once(now) == [task.name]
    assert not global_busy_state.is_busy()
    assert scheduler.state[task.name]["last_status"] == "failed"
    assert "report saved" in scheduler.state[task.name]["last_summary"]
    with sqlite3.connect(store.db_path) as conn:
        status, error = conn.execute("SELECT status, error FROM runs").fetchone()
    assert status == "failed" and "incomplete" in error
    # Daily failures remain bounded; they are eligible again tomorrow.
    assert scheduler.run_due_once(now + timedelta(hours=1)) == []
    assert scheduler.run_due_once(now + timedelta(days=1)) == [task.name]


def test_tag_optimizer_defers_a_note_that_stayed_untagged(tmp_path, monkeypatch):
    import os

    pages, notes = tmp_path / "pages", tmp_path / "Notes"
    pages.mkdir()
    notes.mkdir()
    stuck = pages / "Stuck.md"
    stuck.write_text("Body only.\n", encoding="utf-8")
    monkeypatch.setattr("core.config.PAGES_DIR", pages)
    monkeypatch.setattr("core.config.NOTES_DIR", notes)
    calls = []

    class Optimizer:
        def __init__(self, llm):
            pass

        def generate_and_optimize(self, filepath):
            calls.append(filepath.name)
            return False

    monkeypatch.setattr("services.tag_optimizer.TagOptimizer", Optimizer)
    clock = [1000.0]
    monkeypatch.setattr("watchers.maintenance_scheduler.time.monotonic", lambda: clock[0])
    scheduler = MaintenanceScheduler(
        tmp_path, FakeLLM(), rag=None, state_file=tmp_path / "state.json", enabled=True
    )
    action = next(t for t in scheduler.tasks if t.name == "tag_optimizer_hourly").action

    assert action().summary == "Auto-tagged 0 unprocessed notes."
    assert "Deferred 1" in action().summary
    assert calls == ["Stuck.md"]

    # Editing the note, or waiting a day, makes it eligible again.
    os.utime(stuck, (1, 1))
    action()
    assert len(calls) == 2
    clock[0] += 24 * 3600
    action()
    assert len(calls) == 3
