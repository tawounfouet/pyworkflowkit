"""Cancellation requested around retries and failures must close the run (2.1.2)."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pyworkflowkit.authoring import TaskDefinition, WorkflowDefinition
from pyworkflowkit.diagnostics import (
    FailureCategory,
    FailureEvidence,
    OutcomeUncertainty,
    Retryability,
)
from pyworkflowkit.executors import (
    CancellationStatus,
    InlineExecutor,
    TaskExecutionContext,
    TaskExecutionResult,
)
from pyworkflowkit.executors.subprocess import SubprocessCommand, SubprocessExecutor
from pyworkflowkit.persistence import InMemoryMetadataStore, SQLiteMetadataStore
from pyworkflowkit.policies import BackoffStrategy, RetryPolicy
from pyworkflowkit.runtime import WorkflowResult, WorkflowRuntime
from pyworkflowkit.runtime.identity import WorkflowRunId
from pyworkflowkit.states import TaskRunStatus, WorkflowRunStatus


def _failure(context: TaskExecutionContext, retryability: Retryability) -> TaskExecutionResult:
    return TaskExecutionResult(
        failure=FailureEvidence(
            error_code="PWK-TEST",
            category=FailureCategory.TRANSIENT,
            retryability=retryability,
            uncertainty=OutcomeUncertainty.KNOWN,
            correlation_id=context.correlation.correlation_id,
        )
    )


class CallbackWaiter:
    """Runs a callback instead of sleeping, as another thread would during backoff."""

    def __init__(self) -> None:
        self.callback: Callable[[], None] = lambda: None
        self.waits = 0

    def wait(self, seconds: float) -> None:
        del seconds
        self.waits += 1
        self.callback()


def _statuses(result: WorkflowResult) -> dict[str, TaskRunStatus]:
    return {outcome.task_key: outcome.status for outcome in result.task_outcomes}


def test_cancel_confirmed_during_backoff_prevents_next_attempt() -> None:
    store = InMemoryMetadataStore()
    waiter = CallbackWaiter()
    runtime = WorkflowRuntime(executor=InlineExecutor(), metadata=store, retry_waiter=waiter)
    calls: list[WorkflowRunId] = []

    def flaky(context: TaskExecutionContext) -> TaskExecutionResult:
        calls.append(context.workflow_run_id)
        return _failure(context, Retryability.RETRYABLE)

    cancellations: list[CancellationStatus] = []
    waiter.callback = lambda: cancellations.append(runtime.cancel(calls[0]).status)

    result = runtime.run(
        WorkflowDefinition(
            name="cancel-backoff",
            tasks=(
                TaskDefinition(
                    key="flaky",
                    workload=flaky,
                    retry_policy=RetryPolicy(
                        max_attempts=3,
                        backoff_strategy=BackoffStrategy.FIXED,
                        initial_delay_seconds=1,
                    ),
                ),
                TaskDefinition(key="after", workload=lambda: 1, dependencies=("flaky",)),
            ),
        )
    )

    assert cancellations == [CancellationStatus.CONFIRMED]
    assert len(calls) == 1
    assert result.status is WorkflowRunStatus.CANCELLED
    assert _statuses(result) == {
        "flaky": TaskRunStatus.CANCELLED,
        "after": TaskRunStatus.CANCELLED,
    }


@pytest.mark.parametrize(
    ("retryability", "task_status"),
    [
        (Retryability.NON_RETRYABLE, TaskRunStatus.FAILED),
        (Retryability.RETRYABLE, TaskRunStatus.CANCELLED),
    ],
)
def test_failure_after_unsupported_cancel_request_closes_run_as_cancelled(
    retryability: Retryability,
    task_status: TaskRunStatus,
) -> None:
    store = InMemoryMetadataStore()
    waiter = CallbackWaiter()
    runtime = WorkflowRuntime(executor=InlineExecutor(), metadata=store, retry_waiter=waiter)
    calls = 0

    def cancelled_then_fails(context: TaskExecutionContext) -> TaskExecutionResult:
        nonlocal calls
        calls += 1
        assert runtime.cancel(context.workflow_run_id).status is CancellationStatus.UNSUPPORTED
        return _failure(context, retryability)

    result = runtime.run(
        WorkflowDefinition(
            name="cancel-then-fail",
            tasks=(
                TaskDefinition(
                    key="task",
                    workload=cancelled_then_fails,
                    retry_policy=RetryPolicy(
                        max_attempts=3,
                        backoff_strategy=BackoffStrategy.FIXED,
                        initial_delay_seconds=1,
                    ),
                ),
                TaskDefinition(key="after", workload=lambda: 1, dependencies=("task",)),
            ),
        )
    )

    assert calls == 1
    assert waiter.waits == 0
    assert result.status is WorkflowRunStatus.CANCELLED
    assert _statuses(result) == {"task": task_status, "after": TaskRunStatus.CANCELLED}


def test_cancel_from_another_runtime_stops_the_remaining_tasks() -> None:
    store = InMemoryMetadataStore()
    runtime = WorkflowRuntime(executor=InlineExecutor(), metadata=store)
    other = WorkflowRuntime(executor=InlineExecutor(), metadata=store)
    ran: list[str] = []

    def first(context: TaskExecutionContext) -> int:
        assert other.cancel(context.workflow_run_id).status is CancellationStatus.UNCONFIRMED
        return 1

    result = runtime.run(
        WorkflowDefinition(
            name="cancel-remote",
            tasks=(
                TaskDefinition(key="first", workload=first),
                TaskDefinition(
                    key="second",
                    workload=lambda: ran.append("second"),
                    dependencies=("first",),
                ),
            ),
        )
    )

    assert ran == []
    assert result.status is WorkflowRunStatus.CANCELLED
    assert _statuses(result) == {
        "first": TaskRunStatus.SUCCEEDED,
        "second": TaskRunStatus.CANCELLED,
    }


def test_cancelling_an_active_subprocess_never_conflicts_with_the_runtime(tmp_path: Path) -> None:
    for index in range(5):
        with (
            SQLiteMetadataStore(tmp_path / f"{index}.sqlite3") as store,
            SubprocessExecutor() as executor,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            runtime = WorkflowRuntime(executor=executor, metadata=store)
            started = tmp_path / f"{index}.started"
            script = "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)"
            command = SubprocessCommand((sys.executable, "-c", script, str(started)))
            future = pool.submit(
                runtime.run,
                WorkflowDefinition(
                    name="cancel-active",
                    tasks=(TaskDefinition(key="sleep", workload=command),),
                ),
            )
            while not started.exists() and not future.done():
                time.sleep(0.005)
            (run,) = store.list_workflow_runs()

            assert runtime.cancel(run.run_id).status is CancellationStatus.CONFIRMED
            assert future.result(timeout=10).status is WorkflowRunStatus.CANCELLED
