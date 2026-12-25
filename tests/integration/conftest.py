"""Shared fixtures of the integration tests."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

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


@pytest.fixture
def bootstrap_concurrently() -> Callable[[str, str], list[str]]:
    """Open one new database from several processes at once and return their errors."""

    return _bootstrap_concurrently
