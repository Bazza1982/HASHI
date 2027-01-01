"""Bounded size rotation for workspace audit JSONL files."""

from __future__ import annotations

import os
import stat as stat_module
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from orchestrator.log_controls import (
    workspace_audit_backups,
    workspace_audit_max_bytes,
)

_LOCK_TIMEOUT_SECONDS = 10.0


def _backup_path(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}")


def _existing_backup_entries(target: Path) -> list[tuple[int, Path]]:
    """Existing numbered backups using the canonical audit strict stat rule.

    ``Path.is_file()`` turns some ``OSError`` values (for example Windows
    ``WinError 21``) into ``False``, which would hide ``.1`` and let the next
    rotation overwrite it.  Only an absent entry is skipped; any other stat or
    enumeration failure raises so the caller can restore the live file and
    degrade to appending.
    """

    prefix = target.name + "."
    entries = list(target.parent.iterdir())
    existing: list[tuple[int, Path]] = []
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        suffix = entry.name[len(prefix) :]
        if not suffix.isdigit():
            continue
        try:
            info = entry.stat()
        except FileNotFoundError:
            continue
        if not stat_module.S_ISREG(info.st_mode):
            continue
        existing.append((int(suffix), entry))
    return existing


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
    token = uuid4().hex
    rotating = target.with_name(f".{target.name}.rotating")
    try:
        # Detach the live file first.  If it cannot be moved (Windows sharing
        # violation) nothing else has been touched and the caller keeps
        # appending to the existing live file.
        os.replace(target, rotating)
    except OSError:
        return False
    # Stage every existing backup before creating or removing any backup, so
    # a failure on one segment never loses a different (evicted) segment.
    try:
        existing = _existing_backup_entries(target)
    except OSError:
        # An unreadable directory or backup stat must never look like "no
        # backups": restore the live file untouched and abandon this rotation
        # (the caller degrades to appending in place).
        try:
            os.replace(rotating, target)
        except OSError:
            pass
        return False
    existing.sort(key=lambda item: item[0])
    staged: list[tuple[int, Path, Path]] = []
    try:
        for index, original in existing:
            staged_path = original.with_name(f".{original.name}.{token}.old")
            os.replace(original, staged_path)
            staged.append((index, original, staged_path))
    except OSError:
        for _index, original, staged_path in reversed(staged):
            try:
                os.replace(staged_path, original)
            except OSError:
                pass
        try:
            os.replace(rotating, target)
        except OSError:
            pass
        return False
    placed: list[tuple[Path, Path]] = []
    try:
        for index, _original, staged_path in staged:
            if index < backups:
                destination = _backup_path(target, index + 1)
                os.replace(staged_path, destination)
                placed.append((destination, staged_path))
        newest = _backup_path(target, 1)
        os.replace(rotating, newest)
        placed.append((newest, rotating))
    except OSError:
        for destination, source in reversed(placed):
            try:
                os.replace(destination, source)
            except OSError:
                pass
        for _index, original, staged_path in reversed(staged):
            try:
                os.replace(staged_path, original)
            except OSError:
                pass
        try:
            os.replace(rotating, target)
        except OSError:
            pass
        return False
    for index, _original, staged_path in staged:
        if index >= backups:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass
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
