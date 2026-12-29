"""Bounded size rotation for workspace audit JSONL files."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path

from orchestrator.log_controls import (
    workspace_audit_backups,
    workspace_audit_max_bytes,
)

_LOCK_TIMEOUT_SECONDS = 10.0


def _backup_path(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}")


@contextmanager
def _cross_process_lock(lock_path: Path):
    """Serialise appenders across processes (thread lock is caller-owned)."""

    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
                os.fsync(handle.fileno())
            handle.seek(0)
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("workspace audit lock timed out")
                    time.sleep(0.02)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def rotate_if_needed(
    path: Path,
    incoming_bytes: int,
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
) -> bool:
    """Rotate ``path`` to ``.1``..``.N`` when the next append exceeds the cap.

    A transient rename failure (Windows sharing violation while a reader or
    another appender holds the file) degrades to "keep appending" instead of
    destroying an existing backup chain or dropping the incoming record.
    """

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
        try:
            target.unlink()
        except OSError:
            return False
        return True
    try:
        highest = _backup_path(target, backups)
        if highest.exists():
            highest.unlink()
        for index in range(backups - 1, 0, -1):
            older = _backup_path(target, index)
            if older.exists():
                os.replace(older, _backup_path(target, index + 1))
        os.replace(target, _backup_path(target, 1))
    except OSError:
        return False
    return True


def append_jsonl_line(
    path: Path,
    line: str,
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
) -> Path:
    """Append one JSONL line under a cross-process lock (rotating by size)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = line.rstrip("\n") + "\n"
    lock_path = target.with_name(f".{target.name}.lock")
    with _cross_process_lock(lock_path):
        rotate_if_needed(
            target,
            len(payload.encode("utf-8")),
            max_bytes=max_bytes,
            backup_count=backup_count,
        )
        with target.open("a", encoding="utf-8") as handle:
            handle.write(payload)
    return target
