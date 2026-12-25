"""Credential redaction shared by durable evidence, telemetry and the CLI."""

from __future__ import annotations

import re
import traceback
from collections.abc import Mapping

REDACTED = "[REDACTED]"

_SENSITIVE_NAME = (
    r"(?:password|passwd|token|secret|api[_-]?key|"
    r"credential|private[_-]?key|client[_-]?secret)"
)
_BEARER_PATTERN = re.compile(r"(?i)(\b(?:authorization|token)\b\s*[:=]\s*bearer\s+)([^\s,;]+)")
_ASSIGNMENT_PATTERN = re.compile(
    rf"""(?ix)
    (
        ["']?{_SENSITIVE_NAME}["']?
        \s*[:=]\s*
    )
    (
        "(?:\\.|[^"])*"
        |
        '(?:\\.|[^'])*'
        |
        [^\s,;]+
    )
    """
)
_URI_USERINFO_PASSWORD_PATTERN = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^:@/\s]+):([^/@\s]+)@")
_URI_USERINFO_SIMPLE_PATTERN = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^:@/\s]+)@")


def redact_text(value: str) -> str:
    """Redact sensitive credentials, passwords, tokens and database userinfo from text."""
    redacted = _URI_USERINFO_PASSWORD_PATTERN.sub(
        lambda match: f"{match.group(1)}{match.group(2)}:{REDACTED}@",
        value,
    )
    redacted = _URI_USERINFO_SIMPLE_PATTERN.sub(
        lambda match: f"{match.group(1)}{REDACTED}@",
        redacted,
    )
    redacted = _BEARER_PATTERN.sub(
        lambda match: f"{match.group(1)}{REDACTED}",
        redacted,
    )
    return _ASSIGNMENT_PATTERN.sub(
        lambda match: f"{match.group(1)}{REDACTED}",
        redacted,
    )


def redact_details(details: Mapping[str, str] | None) -> dict[str, str] | None:
    """Redact a dictionary of key-value diagnostic metadata."""
    if details is None:
        return None
    return {
        key: REDACTED if re.search(_SENSITIVE_NAME, key, re.IGNORECASE) else redact_text(val)
        for key, val in details.items()
    }


def redacted_traceback(exc: BaseException) -> str:
    """Format and redact a traceback before it crosses a process boundary."""
    return redact_text("".join(traceback.format_exception(exc)))


__all__ = ["REDACTED", "redact_details", "redact_text", "redacted_traceback"]
