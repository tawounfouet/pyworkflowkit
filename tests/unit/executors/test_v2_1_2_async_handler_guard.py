"""Synchronous executors must never report an un-awaited coroutine as success (2.1.2)."""

from __future__ import annotations

import warnings
from collections.abc import AsyncIterator

import pytest

from pyworkflowkit.authoring import RegisteredWorkload, TaskDefinition, WorkflowDefinition
from pyworkflowkit.executors import Executor, InlineExecutor
from pyworkflowkit.executors.process import ProcessExecutor
from pyworkflowkit.executors.subprocess import SubprocessExecutor
from pyworkflowkit.executors.thread import ThreadExecutor
from pyworkflowkit.persistence import InMemoryMetadataStore
from pyworkflowkit.runtime import WorkflowRuntime
from pyworkflowkit.states import WorkflowRunStatus


async def coroutine_handler() -> str:
    raise AssertionError("must never run")


async def generator_handler() -> AsyncIterator[int]:
    yield 1


@pytest.mark.parametrize("handler", [coroutine_handler, generator_handler])
@pytest.mark.parametrize(
    ("executor_type", "error_code"),
    [
        (InlineExecutor, "PWK-ASYNC-HANDLER-UNSUPPORTED"),
        (ThreadExecutor, "PWK-ASYNC-HANDLER-UNSUPPORTED"),
        (ProcessExecutor, "PWK-ASYNC-HANDLER-UNSUPPORTED"),
        (SubprocessExecutor, "PWK-SUBPROCESS-COMMAND-CONTRACT"),
    ],
)
def test_async_handler_is_rejected_by_synchronous_executors(
    executor_type: type[Executor], error_code: str, handler: object
) -> None:
    executor = executor_type({"handler": handler})
    runtime = WorkflowRuntime(executor=executor, metadata=InMemoryMetadataStore())
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = runtime.run(
            WorkflowDefinition(
                name="async-handler",
                tasks=(
                    TaskDefinition(
                        key="task",
                        workload=RegisteredWorkload(
                            registry_key="handler", executor_key=executor.descriptor.executor_id
                        ),
                    ),
                ),
            )
        )
    if not isinstance(executor, InlineExecutor):
        executor.shutdown()  # type: ignore[attr-defined]

    assert result.status is WorkflowRunStatus.FAILED
    assert result.failure is not None
    assert result.failure.error_code == error_code
