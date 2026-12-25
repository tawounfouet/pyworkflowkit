"""Prune, concurrent bootstrap and Alembic isolation of the relational stores (2.1.2)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, inspect, text

from pyworkflowkit.errors import MigrationCompatibilityError
from pyworkflowkit.migrations import MIGRATION_HEAD_REVISION, current_revision, upgrade_database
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
POSTGRES_DSN = os.environ.get("PYWORKFLOWKIT_TEST_POSTGRES_DSN")
requires_postgres = pytest.mark.skipif(
    POSTGRES_DSN is None, reason="PYWORKFLOWKIT_TEST_POSTGRES_DSN is not configured"
)

BOOTSTRAP = """
import sys, time
from pyworkflowkit.persistence import PostgreSQLMetadataStore, SQLiteMetadataStore
kind, target, start = sys.argv[1:]
time.sleep(max(0.0, float(start) - time.time()))
(SQLiteMetadataStore if kind == "sqlite" else PostgreSQLMetadataStore)(target).engine.dispose()
"""


def _bootstrap_concurrently(kind: str, target: str) -> list[str]:
    start = str(datetime.now(UTC).timestamp() + 3)
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", BOOTSTRAP, kind, target, start],
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(6)
    ]
    errors = [process.communicate(timeout=60)[1] for process in processes]
    return [e for e, p in zip(errors, processes, strict=True) if p.returncode != 0]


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


def test_concurrent_first_use_of_a_sqlite_database(tmp_path: Path) -> None:
    database = tmp_path / "shared.sqlite3"
    assert _bootstrap_concurrently("sqlite", str(database)) == []
    with SQLiteMetadataStore(database) as store:
        assert store.metadata().schema_version == MIGRATION_HEAD_REVISION


@pytest.fixture
def postgres() -> Iterator[Engine]:
    assert POSTGRES_DSN is not None
    engine = create_engine(POSTGRES_DSN)
    _reset(engine)
    yield engine
    _reset(engine)
    engine.dispose()


def _reset(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS pyworkflowkit CASCADE"))
        connection.execute(text("DROP TABLE IF EXISTS public.alembic_version"))


def _set_public_revision(engine: Engine, revision: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE public.alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
        )
        connection.execute(
            text("INSERT INTO public.alembic_version VALUES (:revision)"), {"revision": revision}
        )


def _public_revisions(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        return list(connection.scalars(text("SELECT version_num FROM public.alembic_version")))


@requires_postgres
def test_postgres_store_ignores_the_host_application_alembic_table(postgres: Engine) -> None:
    _set_public_revision(postgres, "host_app_rev")

    assert current_revision(postgres) is None
    upgrade_database(postgres)

    assert current_revision(postgres) == MIGRATION_HEAD_REVISION
    assert _public_revisions(postgres) == ["host_app_rev"]
    assert "alembic_version" in inspect(postgres).get_table_names(schema="pyworkflowkit")


@requires_postgres
@pytest.mark.parametrize("legacy_revision", ["0003_retry_eligible_at", MIGRATION_HEAD_REVISION])
def test_postgres_adopts_the_version_table_written_by_earlier_releases(
    postgres: Engine, legacy_revision: str
) -> None:
    upgrade_database(postgres, legacy_revision)
    with postgres.begin() as connection:
        connection.execute(text("DROP TABLE pyworkflowkit.alembic_version"))
    _set_public_revision(postgres, legacy_revision)
    assert current_revision(postgres) == legacy_revision

    upgrade_database(postgres)
    assert current_revision(postgres) == MIGRATION_HEAD_REVISION
    upgrade_database(postgres)
    assert _public_revisions(postgres) == [legacy_revision]


@requires_postgres
def test_postgres_rejects_a_legacy_database_from_a_newer_release(postgres: Engine) -> None:
    upgrade_database(postgres)
    with postgres.begin() as connection:
        connection.execute(text("DROP TABLE pyworkflowkit.alembic_version"))
    _set_public_revision(postgres, "9999_future")
    with pytest.raises(MigrationCompatibilityError, match="9999_future"):
        upgrade_database(postgres)


@requires_postgres
def test_concurrent_first_use_of_a_postgres_database(postgres: Engine) -> None:
    assert POSTGRES_DSN is not None
    assert _bootstrap_concurrently("postgres", POSTGRES_DSN) == []
    assert current_revision(postgres) == MIGRATION_HEAD_REVISION
