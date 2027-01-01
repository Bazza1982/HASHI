"""Central verbosity and log-retention policy for HASHI logs/audit.

All knobs are environment driven so an operator can restore full diagnostics
with ``HASHI_VERBOSE_LOGS=1`` without editing code or configuration files.
"""

from __future__ import annotations

import os
from typing import Final

DEFAULT_AUDIT_TEXT_LIMIT_BYTES: Final = 2 * 1024
DEFAULT_CANONICAL_AUDIT_MAX_BYTES: Final = 10 * 1024 * 1024
DEFAULT_CANONICAL_AUDIT_BACKUPS: Final = 2
DEFAULT_ARTIFACT_MAX_BYTES: Final = 512 * 1024 * 1024
DEFAULT_ARTIFACT_MAX_AGE_DAYS: Final = 14
DEFAULT_WORKSPACE_AUDIT_MAX_BYTES: Final = 10 * 1024 * 1024
DEFAULT_WORKSPACE_AUDIT_BACKUPS: Final = 2
DEFAULT_LOG_RETENTION_DAYS: Final = 14
DEFAULT_BRIDGE_LOG_MAX_BYTES: Final = 10 * 1024 * 1024
DEFAULT_BRIDGE_LOG_BACKUPS: Final = 3

_TRUTHY = {"1", "true", "yes", "on"}


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return bool(default)
    return str(raw).strip().casefold() in _TRUTHY


def env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        parsed = int(str(raw).strip())
    except (TypeError, ValueError):
        return int(default)
    return max(minimum, parsed)


def verbose_logs_enabled() -> bool:
    """Full-diagnostics switch; default off to keep routine logs small."""

    return env_flag("HASHI_VERBOSE_LOGS", False)


def audit_text_limit_bytes() -> int:
    return env_int(
        "HASHI_AUDIT_TEXT_LIMIT_BYTES",
        DEFAULT_AUDIT_TEXT_LIMIT_BYTES,
        minimum=256,
    )


def canonical_audit_max_bytes() -> int:
    return env_int(
        "HASHI_CANONICAL_AUDIT_MAX_BYTES",
        DEFAULT_CANONICAL_AUDIT_MAX_BYTES,
        minimum=1024,
    )


def canonical_audit_backups() -> int:
    return env_int(
        "HASHI_CANONICAL_AUDIT_BACKUPS",
        DEFAULT_CANONICAL_AUDIT_BACKUPS,
        minimum=0,
    )


def artifact_max_bytes() -> int:
    return env_int(
        "HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_BYTES",
        DEFAULT_ARTIFACT_MAX_BYTES,
        minimum=0,
    )


def artifact_max_age_seconds() -> int:
    return env_int(
        "HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_AGE_DAYS",
        DEFAULT_ARTIFACT_MAX_AGE_DAYS,
        minimum=0,
    ) * 24 * 60 * 60


def workspace_audit_max_bytes() -> int:
    return env_int(
        "HASHI_WORKSPACE_AUDIT_MAX_BYTES",
        DEFAULT_WORKSPACE_AUDIT_MAX_BYTES,
        minimum=1,
    )


def workspace_audit_backups() -> int:
    return env_int(
        "HASHI_WORKSPACE_AUDIT_BACKUPS",
        DEFAULT_WORKSPACE_AUDIT_BACKUPS,
        minimum=0,
    )


def log_retention_days() -> int:
    return env_int(
        "HASHI_LOG_RETENTION_DAYS",
        DEFAULT_LOG_RETENTION_DAYS,
        minimum=1,
    )


def bridge_log_max_bytes() -> int:
    return env_int(
        "HASHI_BRIDGE_LOG_MAX_BYTES",
        DEFAULT_BRIDGE_LOG_MAX_BYTES,
        minimum=1024,
    )


def bridge_log_backups() -> int:
    return env_int(
        "HASHI_BRIDGE_LOG_BACKUPS",
        DEFAULT_BRIDGE_LOG_BACKUPS,
        minimum=0,
    )
