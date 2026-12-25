"""Connection settings shared by the V1 and V2 SQLite stores."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

_RETRY_INTERVAL_SECONDS = 0.02


def configure_sqlite_connection(connection: Any, *, busy_timeout_ms: int, wal: bool) -> None:
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        if wal:
            _enable_wal(cursor, busy_timeout_ms=busy_timeout_ms)
    finally:
        cursor.close()


def _enable_wal(cursor: Any, *, busy_timeout_ms: int) -> None:
    """Switch to WAL, waiting for other processes that open the same new database.

    SQLite does not apply ``busy_timeout`` to every step of a journal mode change.
    """

    deadline = time.monotonic() + busy_timeout_ms / 1000
    while True:
        try:
            cursor.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(_RETRY_INTERVAL_SECONDS)


__all__ = ["configure_sqlite_connection"]
