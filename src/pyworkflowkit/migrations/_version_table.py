"""Location of the Alembic version table owned by PyWorkflowKit.

Up to 2.1.1 the PostgreSQL version table was created in the connection's default schema,
where it collided with the Alembic history of a host application. It now lives next to the
PyWorkflowKit tables. The earlier table is read once, and never modified.
"""

from __future__ import annotations

from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.engine import Connection

from pyworkflowkit.adapters.metadata.sqlalchemy.base import DB_SCHEMA

_VERSION_TABLE = "alembic_version"
_BASELINE_TABLE = "workflow_runs"


def version_table_schema(connection: Connection) -> str | None:
    return DB_SCHEMA if connection.dialect.name == "postgresql" else None


def read_revision(connection: Connection) -> str | None:
    """Return the PyWorkflowKit revision, falling back to the pre-2.1.2 location."""

    schema = version_table_schema(connection)
    if schema is None or not _uses_legacy_version_table(connection):
        return MigrationContext.configure(
            connection, opts={"version_table_schema": schema}
        ).get_current_revision()
    return MigrationContext.configure(connection).get_current_revision()


def adopt_legacy_version_table(connection: Connection) -> None:
    """Copy the revision written by earlier releases into the PyWorkflowKit schema."""

    if not _uses_legacy_version_table(connection):
        return
    revision = MigrationContext.configure(connection).get_current_revision()
    if revision is None:
        return
    target = MigrationContext.configure(
        connection, opts={"version_table_schema": version_table_schema(connection)}
    )
    target._version.create(connection)
    connection.execute(target._version.insert().values(version_num=revision))


def _uses_legacy_version_table(connection: Connection) -> bool:
    tables = set(inspect(connection).get_table_names(schema=DB_SCHEMA))
    return _BASELINE_TABLE in tables and _VERSION_TABLE not in tables


__all__ = ["adopt_legacy_version_table", "read_revision", "version_table_schema"]
