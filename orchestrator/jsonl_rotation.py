"""Bounded size rotation for workspace audit JSONL files."""

from __future__ import annotations

import os
from pathlib import Path

from orchestrator.log_controls import (
    workspace_audit_backups,
    workspace_audit_max_bytes,
)


def _backup_path(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}")


def rotate_if_needed(
    path: Path,
    incoming_bytes: int,
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
) -> bool:
    """Rotate ``path`` to ``.1``..``.N`` when the next append exceeds the cap."""

    target = Path(path)
    limit = max(1, int(workspace_audit_max_bytes() if max_bytes is None else max_bytes))
    backups = max(0, int(workspace_audit_backups() if backup_count is None else backup_count))
    try:
        size = target.stat().st_size
    except OSError:
        return False
    if not size or size + incoming_bytes <= limit:
        return False
    if backups <= 0:
        target.unlink(missing_ok=True)
        return True
    _backup_path(target, backups).unlink(missing_ok=True)
    for index in range(backups - 1, 0, -1):
        older = _backup_path(target, index)
        if older.exists():
            os.replace(older, _backup_path(target, index + 1))
    os.replace(target, _backup_path(target, 1))
    return True


def append_jsonl_line(
    path: Path,
    line: str,
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
) -> Path:
    """Append one JSONL line, rotating by size first (callers hold any lock)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = line.rstrip("\n") + "\n"
    rotate_if_needed(
        target,
        len(payload.encode("utf-8")),
        max_bytes=max_bytes,
        backup_count=backup_count,
    )
    with target.open("a", encoding="utf-8") as handle:
        handle.write(payload)
    return target
