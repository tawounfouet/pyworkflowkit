"""Interrupted and crashed runs must become resumable (2.1.2)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from pyworkflowkit.authoring import RegisteredWorkload, TaskDefinition, WorkflowDefinition
from pyworkflowkit.errors import InvalidRunStateForResumeError, RuntimeInvariantError
from pyworkflowkit.executors import CancellationStatus, InlineExecutor, TaskExecutionContext
from pyworkflowkit.executors.thread import ThreadExecutor
from pyworkflowkit.persistence import InMemoryMetadataStore, SQLiteMetadataStore
from pyworkflowkit.runtime import WorkflowRuntime
from pyworkflowkit.runtime.entities import WorkflowRun
from pyworkflowkit.runtime.identity import WorkflowRunId
from pyworkflowkit.states import TaskAttemptStatus, TaskRunStatus, WorkflowRunStatus


class Interrupter:
    """Second task interrupts once, then succeeds."""

    def __init__(self, exc: type[BaseException] = KeyboardInterrupt) -> None:
        self.exc = exc
        self.first_calls = 0
        self.interrupt = True

    def first(self) -> int:
        self.first_calls += 1
        return 1

    def second(self) -> int:
        if self.interrupt:
            self.interrupt = False
            raise self.exc
        return 2

    def bindings(self) -> dict[str, Callable[[], int]]:
        return {"first": self.first, "second": self.second, "third": lambda: 3}

    def workflow(self, executor: str = "inline") -> WorkflowDefinition:
        def workload(key: str) -> RegisteredWorkload:
            return RegisteredWorkload(registry_key=key, executor_key=executor)

        return WorkflowDefinition(
            name="interrupted",
            tasks=(
                TaskDefinition(key="first", workload=workload("first")),
                TaskDefinition(key="second", workload=workload("second"), dependencies=("first",)),
                TaskDefinition(key="third", workload=workload("third"), dependencies=("second",)),
            ),
        )


def _only_run(store: InMemoryMetadataStore) -> WorkflowRun:
    (run,) = store.list_workflow_runs()
    return run


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_interrupt_closes_run_as_failed_and_run_is_resumable(exc: type[BaseException]) -> None:
    store = InMemoryMetadataStore()
    work = Interrupter(exc)
    runtime = WorkflowRuntime(executor=InlineExecutor(work.bindings()), metadata=store)

    with pytest.raises(exc):
        runtime.run(work.workflow())

    run = _only_run(store)
    assert run.status is WorkflowRunStatus.FAILED
    assert run.failure is not None
    assert run.failure.error_code == "PWK-RUN-INTERRUPTED"
    assert {task.task_key: task.status for task in store.list_task_runs(run.run_id)} == {
        "first": TaskRunStatus.SUCCEEDED,
        "second": TaskRunStatus.FAILED,
        "third": TaskRunStatus.CANCELLED,
    }

    resumed = runtime.resume_run(run.run_id, work.workflow())
    assert resumed.status is WorkflowRunStatus.SUCCEEDED
    assert work.first_calls == 1


def test_interrupt_leaves_unknown_outcome_when_work_may_still_run() -> None:
    store = InMemoryMetadataStore()
    work = Interrupter()
    with ThreadExecutor(work.bindings(), max_workers=1) as executor:
        runtime = WorkflowRuntime(executor=executor, metadata=store)
        with pytest.raises(KeyboardInterrupt):
            runtime.run(work.workflow("thread"))

        run = _only_run(store)
        assert run.status is WorkflowRunStatus.UNKNOWN_OUTCOME
        with pytest.raises(InvalidRunStateForResumeError):
            runtime.resume_run(run.run_id, work.workflow("thread"))

        assert runtime.abandon_run(run.run_id) is WorkflowRunStatus.FAILED
        resumed = runtime.resume_run(run.run_id, work.workflow("thread"))
    assert resumed.status is WorkflowRunStatus.SUCCEEDED


def test_abandon_run_refuses_a_run_this_runtime_is_executing() -> None:
    store = InMemoryMetadataStore()
    runtime = WorkflowRuntime(executor=InlineExecutor(), metadata=store)

    def abandon_self(context: TaskExecutionContext) -> None:
        with pytest.raises(RuntimeInvariantError, match="still executing"):
            runtime.abandon_run(context.workflow_run_id)

    result = runtime.run(
        WorkflowDefinition(name="self", tasks=(TaskDefinition(key="task", workload=abandon_self),))
    )
    assert result.status is WorkflowRunStatus.SUCCEEDED
    assert runtime.abandon_run(result.run_id) is WorkflowRunStatus.SUCCEEDED


CRASHING_SCRIPT = textwrap.dedent(
    """
    import os, signal, sys
    from pyworkflowkit.authoring import RegisteredWorkload, TaskDefinition, WorkflowDefinition
    from pyworkflowkit.executors import InlineExecutor
    from pyworkflowkit.persistence import SQLiteMetadataStore
    from pyworkflowkit.runtime import WorkflowRuntime

    def second():
        os.kill(os.getpid(), signal.SIGKILL)

    WorkflowRuntime(
        executor=InlineExecutor({"first": lambda: 1, "second": second}),
        metadata=SQLiteMetadataStore(sys.argv[1]),
    ).run(
        WorkflowDefinition(
            name="crash",
            tasks=(
                TaskDefinition(key="first", workload=RegisteredWorkload("first")),
                TaskDefinition(
                    key="second",
                    workload=RegisteredWorkload("second"),
                    dependencies=("first",),
                ),
            ),
        )
    )
    """
)


@pytest.mark.skipif(os.name != "posix", reason="requires SIGKILL")
@pytest.mark.parametrize("cancel_first", [False, True])
def test_killed_process_run_can_be_abandoned_then_resumed(
    tmp_path: Path, cancel_first: bool
) -> None:
    database = tmp_path / "crash.sqlite3"
    crashed = subprocess.run([sys.executable, "-c", CRASHING_SCRIPT, str(database)], check=False)
    assert crashed.returncode == -signal.SIGKILL

    with SQLiteMetadataStore(database) as store:
        runtime = WorkflowRuntime(
            executor=InlineExecutor({"first": lambda: 1, "second": lambda: 2}), metadata=store
        )
        (run,) = store.list_workflow_runs()
        assert run.status is WorkflowRunStatus.RUNNING
        if cancel_first:
            assert runtime.cancel(run.run_id).status is CancellationStatus.UNCONFIRMED

        assert runtime.abandon_run(str(run.run_id)) is WorkflowRunStatus.FAILED

        second = next(t for t in store.list_task_runs(run.run_id) if t.task_key == "second")
        (attempt,) = store.list_task_attempts(second.task_run_id)
        assert attempt.status is TaskAttemptStatus.FAILED
        assert attempt.failure is not None
        assert attempt.failure.error_code == "PWK-RUN-ABANDONED"

        resumed = runtime.resume_run(
            run.run_id,
            WorkflowDefinition(
                name="crash",
                tasks=(
                    TaskDefinition(key="first", workload=RegisteredWorkload("first")),
                    TaskDefinition(
                        key="second",
                        workload=RegisteredWorkload("second"),
                        dependencies=("first",),
                    ),
                ),
            ),
        )
    outcomes = {o.task_key: (o.status, o.output) for o in resumed.task_outcomes}
    assert resumed.status is WorkflowRunStatus.SUCCEEDED
    assert outcomes["first"][0] is TaskRunStatus.REUSED
    assert outcomes["second"] == (TaskRunStatus.SUCCEEDED, 2)


class DyingStore(InMemoryMetadataStore):
    """Simulates a process death at the n-th durable write, whatever that write is."""

    def __init__(self, survive: int) -> None:
        super().__init__()
        self.left: int | None = survive

    def _tick(self) -> None:
        if self.left is None:
            return
        if self.left == 0:
            raise _Death
        self.left -= 1

    def create_workflow_run(self, *a, **k):  # type: ignore[no-untyped-def]
        self._tick()
        return super().create_workflow_run(*a, **k)

    def create_task_run(self, *a, **k):  # type: ignore[no-untyped-def]
        self._tick()
        return super().create_task_run(*a, **k)

    def append_task_attempt(self, *a, **k):  # type: ignore[no-untyped-def]
        self._tick()
        return super().append_task_attempt(*a, **k)

    def update_workflow_run(self, *a, **k):  # type: ignore[no-untyped-def]
        self._tick()
        return super().update_workflow_run(*a, **k)

    def update_task_run(self, *a, **k):  # type: ignore[no-untyped-def]
        self._tick()
        return super().update_task_run(*a, **k)

    def update_task_attempt(self, *a, **k):  # type: ignore[no-untyped-def]
        self._tick()
        return super().update_task_attempt(*a, **k)

    def set_task_output_checkpoint(self, *a, **k):  # type: ignore[no-untyped-def]
        self._tick()
        return super().set_task_output_checkpoint(*a, **k)


class _Death(Exception):
    pass


@pytest.mark.parametrize("cancel_first", [False, True])
def test_abandon_run_closes_a_run_killed_at_any_durable_write(cancel_first: bool) -> None:
    workflow = WorkflowDefinition(
        name="any-write",
        tasks=(
            TaskDefinition(key="first", workload=lambda: 1),
            TaskDefinition(key="second", workload=lambda: 2, dependencies=("first",)),
        ),
    )
    crash_points = 0
    for survive in range(1, 100):
        store = DyingStore(survive)
        try:
            WorkflowRuntime(executor=InlineExecutor(), metadata=store).run(workflow)
        except _Death:
            crash_points += 1
        else:
            break
        store.left = None
        runtime = WorkflowRuntime(executor=InlineExecutor(), metadata=store)
        run_id: WorkflowRunId = _only_run(store).run_id
        if cancel_first:
            runtime.cancel(run_id)
        status = runtime.abandon_run(run_id)
        assert store.get_workflow_run(run_id).status is status
        assert all(
            t.status.value not in {"pending", "ready", "running", "unknown_outcome"}
            for t in store.list_task_runs(run_id)
        ), survive
        if status is not WorkflowRunStatus.SUCCEEDED:
            resumed = runtime.resume_run(run_id, workflow)
            assert resumed.status is WorkflowRunStatus.SUCCEEDED
    assert crash_points > 15


def test_abandon_run_rejects_an_invalid_identifier() -> None:
    runtime = WorkflowRuntime(executor=InlineExecutor(), metadata=InMemoryMetadataStore())
    with pytest.raises(TypeError, match="WorkflowRunId"):
        runtime.abandon_run(42)  # type: ignore[arg-type]


def test_interrupt_names_the_run_when_the_store_cannot_close_it() -> None:
    store = DyingStore(100)

    def interrupted() -> None:
        store.left = 0
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as caught:
        WorkflowRuntime(executor=InlineExecutor(), metadata=store).run(
            WorkflowDefinition(
                name="no-close", tasks=(TaskDefinition(key="task", workload=interrupted),)
            )
        )
    (note,) = caught.value.__notes__
    assert str(_only_run(store).run_id) in note
    assert "abandon_run" in note


INTERRUPTED_SCRIPT = textwrap.dedent(
    """
    import pathlib, sys, time
    from pyworkflowkit.authoring import RegisteredWorkload, TaskDefinition, WorkflowDefinition
    from pyworkflowkit.executors.process import ProcessExecutor
    from pyworkflowkit.executors.subprocess import SubprocessCommand, SubprocessExecutor
    from pyworkflowkit.persistence import SQLiteMetadataStore
    from pyworkflowkit.runtime import WorkflowRuntime

    CHILD = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"

    def sleeper():
        pathlib.Path(sys.argv[2]).touch()
        time.sleep(60)

    if __name__ == "__main__":
        if sys.argv[3] == "process":
            executor = ProcessExecutor({"sleep": sleeper})
            workload = RegisteredWorkload("sleep", executor_key="process")
        else:
            executor = SubprocessExecutor()
            workload = SubprocessCommand((sys.executable, "-c", CHILD, sys.argv[2]))
        WorkflowRuntime(executor=executor, metadata=SQLiteMetadataStore(sys.argv[1])).run(
            WorkflowDefinition(name="x", tasks=(TaskDefinition(key="sleep", workload=workload),))
        )
    """
)


@pytest.mark.skipif(os.name != "posix", reason="requires SIGINT")
@pytest.mark.parametrize("kind", ["process", "subprocess"])
def test_ctrl_c_stops_the_child_and_closes_the_run(tmp_path: Path, kind: str) -> None:
    script, database, started = (tmp_path / name for name in ("run.py", "db.sqlite3", "started"))
    script.write_text(INTERRUPTED_SCRIPT)
    process = subprocess.Popen(
        [sys.executable, str(script), str(database), str(started), kind],
        stderr=subprocess.PIPE,
    )
    while not started.exists() and process.poll() is None:
        time.sleep(0.01)
    process.send_signal(signal.SIGINT)

    # Returns only once every holder of the stderr pipe, children included, is gone.
    stderr = process.communicate(timeout=30)[1]
    assert b"KeyboardInterrupt" in stderr
    with SQLiteMetadataStore(database) as store:
        (run,) = store.list_workflow_runs()
    assert run.status is WorkflowRunStatus.FAILED
    assert run.failure is not None
    assert run.failure.error_code == "PWK-RUN-INTERRUPTED"
