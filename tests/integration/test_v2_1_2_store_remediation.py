"""Prune, concurrent bootstrap and Alembic isolation of the relational stores (2.1.2)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from pyworkflowkit._sqlite import configure_sqlite_connection
from pyworkflowkit.migrations import MIGRATION_HEAD_REVISION
from pyworkflowkit.persistence import SQLiteMetadataStore
from pyworkflowkit.persistence.retention import RetentionPolicy
from pyworkflowkit.runtime.context import CorrelationContext
from pyworkflowkit.runtime.entities import TaskRun, WorkflowRun
from pyworkflowkit.runtime.identity import CorrelationId, TaskRunId, WorkflowRunId
from pyworkflowkit.states import (
    TaskRunStateMachine,
    TaskRunStatus,
    WorkflowRunStateMachine,
    WorkflowRunStatus,
)

NOW = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)


def test_prune_deletes_runs_that_never_started_an_attempt(tmp_path: Path) -> None:
    created = NOW - timedelta(days=40)
    with SQLiteMetadataStore(tmp_path / "prune.sqlite3") as store:
        run = WorkflowRun(
            run_id=WorkflowRunId("W-1"),
            workflow_name="flow",
            workflow_version="1",
            definition_fingerprint="d",
            plan_fingerprint="p",
            correlation=CorrelationContext(correlation_id=CorrelationId("C-1")),
            created_at=created,
        )
        store.create_workflow_run(run)
        task = TaskRun(
            task_run_id=TaskRunId("T-1"),
            workflow_run_id=run.run_id,
            task_key="task",
            created_at=created,
        )
        store.create_task_run(task)
        TaskRunStateMachine().transition(task, TaskRunStatus.CANCELLED, at=created)
        store.update_task_run(task, expected_status=TaskRunStatus.PENDING, transitioned_at=created)
        for source, target in (
            (WorkflowRunStatus.PENDING, WorkflowRunStatus.CANCELLATION_REQUESTED),
            (WorkflowRunStatus.CANCELLATION_REQUESTED, WorkflowRunStatus.CANCELLED),
        ):
            WorkflowRunStateMachine().transition(run, target, at=created)
            store.update_workflow_run(run, expected_status=source, transitioned_at=created)

        report = store.prune_runs(RetentionPolicy(retention_days=30), now=NOW)

        assert report.deleted_records.workflow_runs == 1
        assert report.deleted_records.task_runs == 1
        assert store.list_workflow_runs() == ()


def test_concurrent_first_use_of_a_sqlite_database(
    tmp_path: Path, bootstrap_concurrently: Callable[[str, str], list[str]]
) -> None:
    database = tmp_path / "shared.sqlite3"
    assert bootstrap_concurrently("sqlite", str(database)) == []
    with SQLiteMetadataStore(database) as store:
        assert store.metadata().schema_version == MIGRATION_HEAD_REVISION


def test_wal_activation_waits_for_a_concurrent_bootstrap() -> None:
    class Cursor:
        def __init__(self, failures: int, message: str) -> None:
            self.failures, self.message = failures, message

        def execute(self, statement: str) -> None:
            if "journal_mode" in statement and self.failures:
                self.failures -= 1
                raise sqlite3.OperationalError(self.message)

        def close(self) -> None:
            return None

    def configure(cursor: Cursor, timeout: int) -> None:
        connection = SimpleNamespace(cursor=lambda: cursor)
        configure_sqlite_connection(connection, busy_timeout_ms=timeout, wal=True)

    waited = Cursor(2, "database is locked")
    configure(waited, 5_000)
    assert waited.failures == 0

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        configure(Cursor(1, "database is locked"), 0)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        configure(Cursor(1, "disk I/O error"), 5_000)
