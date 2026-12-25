"""Alembic environment for PyWorkflowKit metadata persistence."""

from __future__ import annotations

from alembic import context
from sqlalchemy import Engine, create_engine, pool, text
from sqlalchemy.engine import Connection

from pyworkflowkit.adapters.metadata.sqlalchemy import models as _models  # noqa: F401
from pyworkflowkit.adapters.metadata.sqlalchemy.base import DB_SCHEMA, Base
from pyworkflowkit.migrations._version_table import (
    adopt_legacy_version_table,
    version_table_schema,
)

config = context.config
target_metadata = Base.metadata


# Arbitrary constant shared by every PyWorkflowKit process bootstrapping a database.
_BOOTSTRAP_LOCK_KEY = 0x50574B4D


def _lock_bootstrap(connection: Connection) -> None:
    """Serialise concurrent first use; Alembic reads the current revision afterwards."""

    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif connection.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _BOOTSTRAP_LOCK_KEY})
        connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {DB_SCHEMA}"))
        adopt_legacy_version_table(connection)


def _configure(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_schemas=True,
        render_as_batch=connection.dialect.name == "sqlite",
        transactional_ddl=True,
        version_table_schema=version_table_schema(connection),
    )

    with context.begin_transaction():
        _lock_bootstrap(connection)
        context.run_migrations()


def run_migrations_online() -> None:
    supplied_engine = config.attributes.get("engine")
    if isinstance(supplied_engine, Engine):
        with supplied_engine.connect() as connection:
            _configure(connection)
        return

    url = config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("sqlalchemy.url is required when no Engine is supplied.")
    connectable = create_engine(url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        _configure(connection)


if context.is_offline_mode():
    raise RuntimeError("PyWorkflowKit migrations require online mode.")

run_migrations_online()
