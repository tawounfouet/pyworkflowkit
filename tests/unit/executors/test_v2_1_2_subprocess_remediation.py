"""Process-tree termination and output decoding of SubprocessExecutor (2.1.2)."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pyworkflowkit.authoring import TaskDefinition, WorkflowDefinition
from pyworkflowkit.executors import CancellationStatus
from pyworkflowkit.executors.subprocess import (
    SubprocessCommand,
    SubprocessExecutor,
    SubprocessResult,
)
from pyworkflowkit.persistence import InMemoryMetadataStore
from pyworkflowkit.policies import TimeoutPolicy
from pyworkflowkit.runtime import WorkflowRuntime
from pyworkflowkit.states import WorkflowRunStatus

posix_only = pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")

GRANDCHILD = """
import os, pathlib, sys, time
pathlib.Path(sys.argv[1] + ".tmp").write_text(str(os.getpid()))
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(60)
"""
CHILD = f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", {GRANDCHILD!r}, sys.argv[1]])
if sys.argv[2] == "stay":
    time.sleep(60)
"""


def _workflow(pid_file: Path, mode: str, timeout: float | None = None) -> WorkflowDefinition:
    command = SubprocessCommand((sys.executable, "-c", CHILD, str(pid_file), mode))
    return WorkflowDefinition(
        name="tree",
        tasks=(
            TaskDefinition(
                key="tree",
                workload=command,
                timeout_policy=TimeoutPolicy(execution_timeout=timeout),
            ),
        ),
    )


def _wait_until(condition: Callable[[], bool], seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def _is_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    return stat.exists() and stat.read_text().rpartition(")")[2].split()[0] == "Z"


@posix_only
@pytest.mark.parametrize("mode", ["stay", "leave"])
def test_timeout_kills_the_whole_process_tree(tmp_path: Path, mode: str) -> None:
    pid_file = tmp_path / "pid"
    with SubprocessExecutor() as executor:
        runtime = WorkflowRuntime(executor=executor, metadata=InMemoryMetadataStore())
        started = time.monotonic()
        result = runtime.run(_workflow(pid_file, mode, timeout=2))

    assert result.status is WorkflowRunStatus.TIMED_OUT
    assert time.monotonic() - started < 20
    assert _wait_until(lambda: _is_gone(int(pid_file.read_text())))


@posix_only
def test_cancel_kills_the_whole_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    store = InMemoryMetadataStore()
    with SubprocessExecutor() as executor, ThreadPoolExecutor(max_workers=1) as pool:
        runtime = WorkflowRuntime(executor=executor, metadata=store)
        future = pool.submit(runtime.run, _workflow(pid_file, "stay"))
        assert _wait_until(pid_file.exists)
        (run,) = store.list_workflow_runs()
        assert runtime.cancel(run.run_id).status is CancellationStatus.CONFIRMED
        assert future.result(timeout=20).status is WorkflowRunStatus.CANCELLED
    assert _wait_until(lambda: _is_gone(int(pid_file.read_text())))


def test_undecodable_output_does_not_fail_a_successful_command() -> None:
    script = "import sys; sys.stdout.buffer.write(b'PGDMP\\xff\\x00end')"
    with SubprocessExecutor() as executor:
        runtime = WorkflowRuntime(executor=executor, metadata=InMemoryMetadataStore())
        result = runtime.run(
            WorkflowDefinition(
                name="binary",
                tasks=(
                    TaskDefinition(
                        key="dump", workload=SubprocessCommand((sys.executable, "-c", script))
                    ),
                ),
            )
        )
    assert result.status is WorkflowRunStatus.SUCCEEDED
    output = result.task_outcomes[0].output
    assert isinstance(output, SubprocessResult)
    assert output.stdout == "PGDMP\ufffd\x00end"
