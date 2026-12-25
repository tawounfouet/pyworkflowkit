"""Filesystem and diagnostic security helpers for PyWorkflowKit CLI."""

from __future__ import annotations

from pathlib import Path

from pyworkflowkit.cli.exit_codes import ExitCode
from pyworkflowkit.diagnostics.redaction import (
    REDACTED,
    redact_details,
    redact_text,
    redacted_traceback,
)


class SecurityError(RuntimeError):
    """Raised when a security invariant or path boundary is violated."""

    def __init__(self, message: str, exit_code: ExitCode = ExitCode.SECURITY_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def sanitize_input_path(raw_path: str | Path) -> Path:
    """Validate and sanitize a raw input path string, preventing null-byte attacks."""
    path_str = str(raw_path)
    if "\0" in path_str:
        raise SecurityError("Path contains prohibited null-byte character.")
    return Path(path_str)


def assert_path_within_workspace(
    path: str | Path,
    workspace_root: str | Path | None = None,
) -> Path:
    """Resolve the canonical path and assert it is strictly within the allowed workspace.

    Boundary check rejects any target that escapes the root directory.
    """
    sanitized = sanitize_input_path(path)
    resolved_target = sanitized.resolve()

    root = Path(workspace_root).resolve() if workspace_root is not None else Path.cwd().resolve()

    try:
        resolved_target.relative_to(root)
    except ValueError:
        raise SecurityError(
            f"Path '{path}' resolves outside allowed workspace boundary '{root}'."
        ) from None

    return resolved_target


__all__ = [
    "REDACTED",
    "SecurityError",
    "assert_path_within_workspace",
    "redact_details",
    "redact_text",
    "redacted_traceback",
    "sanitize_input_path",
]
