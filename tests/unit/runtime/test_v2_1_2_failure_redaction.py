"""Secrets in exception messages must not reach durable evidence or traces (2.1.2)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pyworkflowkit.authoring import RegisteredWorkload, TaskDefinition, WorkflowDefinition
from pyworkflowkit.executors import Executor, InlineExecutor
from pyworkflowkit.executors.subprocess import SubprocessCommand, SubprocessExecutor
from pyworkflowkit.executors.thread import ThreadExecutor
from pyworkflowkit.persistence import SQLiteMetadataStore
from pyworkflowkit.runtime import OpenTelemetryBridge, WorkflowRuntime
from pyworkflowkit.states import WorkflowRunStatus

SECRET = "hunter2secret"
MESSAGE = f"cannot connect to postgresql://app:{SECRET}@db/prod (password={SECRET})"


def _leak() -> None:
    raise ConnectionError(MESSAGE)


def _run(executor: Executor, path: Path, workload: object) -> str:
    with SQLiteMetadataStore(path, wal=False) as store:
        result = WorkflowRuntime(executor=executor, metadata=store).run(
            WorkflowDefinition(name="leak", tasks=(TaskDefinition(key="task", workload=workload),))
        )
    assert result.status is WorkflowRunStatus.FAILED
    assert result.failure is not None
    return repr(result.failure)


@pytest.mark.parametrize("executor_type", [InlineExecutor, ThreadExecutor])
def test_exception_secrets_are_redacted_before_persistence(
    tmp_path: Path, executor_type: type[InlineExecutor] | type[ThreadExecutor]
) -> None:
    executor = executor_type({"leak": _leak})
    key = executor.descriptor.executor_id
    failure = _run(executor, tmp_path / "db.sqlite3", RegisteredWorkload("leak", executor_key=key))

    assert "cannot connect to postgresql://app:[REDACTED]@db/prod" in failure
    assert SECRET not in failure
    assert SECRET.encode() not in (tmp_path / "db.sqlite3").read_bytes()


def test_subprocess_stderr_is_redacted_before_persistence(tmp_path: Path) -> None:
    script = f"import sys; sys.stderr.write({MESSAGE!r}); sys.exit(3)"
    failure = _run(
        SubprocessExecutor(),
        tmp_path / "db.sqlite3",
        SubprocessCommand((sys.executable, "-c", script)),
    )
    assert "[REDACTED]" in failure
    assert SECRET.encode() not in (tmp_path / "db.sqlite3").read_bytes()


def test_open_telemetry_exception_events_are_redacted() -> None:
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    bridge = OpenTelemetryBridge(tracer)
    with tracer.start_as_current_span("span"):
        try:
            _leak()
        except ConnectionError as exc:
            bridge.record_exception(exc)

    (span,) = exporter.get_finished_spans()
    assert SECRET not in span.to_json()
    assert "[REDACTED]" in span.to_json()
    assert dict(span.events[0].attributes or {})["exception.type"] == "ConnectionError"
