"""The clock, the ledger and the idle arithmetic behind ``/autoupdate``.

``/autoupdate 0010 0530`` names a daily window.  Inside it HASHI may perform one
upgrade on its own, and only when it can prove there is room for it:

* The window is wall-clock local time in one explicit named timezone, read the
  same way as every other scheduled job.  A window may cross midnight, and the
  boundary rule is stated once (``window_contains``) so the receipt, the
  judgement and the tests cannot disagree: the start minute is inside, the end
  minute is outside.
* "There is time" means the *scheduler's own* estimate of when its next job
  starts - never a second opinion.  ``TaskScheduler.next_start_estimate``
  returns the same deadline the run loop waits for, so a cron or heartbeat is
  not a veto, it is simply the end of the available gap.  A gap shorter than
  :data:`MIN_IDLE_SECONDS` is not enough, and busy Agents are waited out: this
  module never interrupts a turn.
* One upgrade per window.  The window instance is keyed by the local date it
  opened on, and the claim is written to durable state *before* anything is
  fetched, so a crash, a reboot or a second process can never produce a second
  attempt in the same window.
* The upgrade reuses the existing entry points (``/hashideploy`` preparation and
  ``/reboot max``); there is no second upgrade path.  Core source is only
  adopted by a Core cutover, which ``/reboot`` does not perform, so an update
  that would move Core is refused instead of being half-applied.
* A window that finds no room is not a failure and is never made up later: the
  ledger records "not executed, and why", and the next window starts clean.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

from orchestrator import checkout_lease
from orchestrator.config_json import (
    ConfigConflictError,
    ConfigDocument,
    new_config_json,
    read_config_json,
    write_config_json,
)
from orchestrator.kernel_process import canonical_instance_home, instance_runtime_dir
from orchestrator.timezone_policy import (
    UTC_TIMEZONE_NAME,
    canonical_timezone_name,
    resolve_local_wall_time,
    timezone_for_name,
)

_LOG = logging.getLogger("BridgeU.AutoUpdate")

STATE_VERSION = 1
STATE_FILENAME = "autoupdate_window.json"

#: A gap shorter than this is not an upgrade window.
MIN_IDLE_SECONDS = 15 * 60
#: How often the watcher looks at the clock.
CHECK_INTERVAL_SECONDS = 30.0
#: Read-modify-write attempts when another writer changed the ledger.
WRITE_ATTEMPTS = 4
#: Bounded git calls: a hung fetch must not hold the watcher forever.
GIT_TIMEOUT_SECONDS = 120.0

#: A full git object name; anything else is not evidence of a commit.
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
#: The reboot queue accepted the request; nothing has been adopted yet.
STATUS_REBOOT_PENDING = "reboot_pending"
#: The reboot reported success but the running version could not be verified.
STATUS_REBOOT_UNCONFIRMED = "reboot_unconfirmed"
STATUS_UP_TO_DATE = "up_to_date"
STATUS_REFUSED_CORE = "refused_core_version"
STATUS_DEPLOY_FAILED = "deploy_failed"
STATUS_REBOOT_FAILED = "reboot_failed"
STATUS_SKIPPED = "skipped"

#: ``source_agent`` of the reboot receipt this feature creates.
REBOOT_SOURCE = "autoupdate"

#: Non-terminal outcomes are reported, but the window is spent either way.
#: ``reboot_pending`` is deliberately absent: the window is spent but the
#: outcome is still open until the reboot receipt reaches a terminal state.
FINISHED_STATUSES = frozenset(
    {
        STATUS_COMPLETED,
        STATUS_REBOOT_UNCONFIRMED,
        STATUS_UP_TO_DATE,
        STATUS_REFUSED_CORE,
        STATUS_DEPLOY_FAILED,
        STATUS_REBOOT_FAILED,
        STATUS_SKIPPED,
    }
)

# Why a window did not execute (recorded, never retried inside the window).
SKIP_AGENTS_BUSY = "agents_busy"
SKIP_NO_IDLE_WINDOW = "no_idle_window"

#: The windows people actually pick, in minutes.  The Telegram keyboard
#: (:mod:`orchestrator.commands.autoupdate`) and the Workbench instance panel
#: (:mod:`orchestrator.command_scopes`) both read this one list, so the two
#: one-click surfaces cannot offer different times.
PRESET_WINDOWS: tuple[tuple[str, int, int], ...] = (
    ("night", 10, 5 * 60 + 30),
    ("standard", 2 * 60, 5 * 60),
    ("short", 3 * 60 + 30, 5 * 60),
)


# ── window arithmetic ────────────────────────────────────────────────────────


def _decimal_digits(text: str) -> bool:
    """Is ``text`` made of digits ``int`` can actually read?

    ``str.isdigit`` is true for ``²`` and other Unicode digits that ``int``
    then refuses, which would turn a typo into a ``ValueError`` instead of the
    usage hint.  ``str.isdecimal`` is true for exactly the digits ``int``
    accepts, so a full-width ``０２００`` keeps working while ``²`` does not.
    """

    return bool(text) and text.isdecimal()


def parse_hhmm(value: Any) -> int | None:
    """Parse ``HHMM`` or ``HH:MM`` (local wall clock) to a minute.

    ``0010``, ``010`` and ``00:10`` all mean 00:10; anything that is not a real
    time of day is rejected instead of being clamped into one.
    """

    text = str(value or "").strip()
    if ":" in text:
        # ``03:30`` is the shape people type by hand.  A colon means the
        # minutes are spelled out, so ``3:5`` stays invalid instead of quietly
        # becoming 00:35.
        head, _, tail = text.partition(":")
        if not (
            1 <= len(head) <= 2
            and _decimal_digits(head)
            and len(tail) == 2
            and _decimal_digits(tail)
        ):
            return None
        text = head.zfill(2) + tail
    if not _decimal_digits(text) or not 3 <= len(text) <= 4:
        return None
    hours = int(text[:-2])
    minutes = int(text[-2:])
    if hours > 23 or minutes > 59:
        return None
    return hours * 60 + minutes


def format_hhmm(minute: int) -> str:
    minute = int(minute) % (24 * 60)
    return f"{minute // 60:02d}{minute % 60:02d}"


def window_contains(start: int, end: int, minute: int) -> bool:
    """Is ``minute`` inside ``start``..``end``?

    The start minute is inside, the end minute is outside, and a window whose
    end equals its start covers nothing.  A window that crosses midnight is one
    window, not two.
    """

    start = int(start) % (24 * 60)
    end = int(end) % (24 * 60)
    minute = int(minute) % (24 * 60)
    if start == end:
        return False
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def window_instance_key(start: int, end: int, local: datetime) -> str:
    """The local date this window *opened* on.

    A crossing window seen at 00:30 belongs to the previous date, so the key is
    stable for the whole window and a second half cannot run it twice.
    """

    minute = local.hour * 60 + local.minute
    day = local.date()
    if start > end and minute < end:
        day = day - timedelta(days=1)
    return day.isoformat()


def next_window_start_epoch(
    start: int,
    now: float,
    timezone_name: str | None,
) -> float:
    """Epoch seconds of the next moment this window opens (or reopens)."""

    name = canonical_timezone_name(timezone_name)
    zone = timezone_for_name(name)
    local = datetime.fromtimestamp(float(now), tz=zone)
    wall = local.replace(tzinfo=None).replace(
        hour=start // 60, minute=start % 60, second=0, microsecond=0
    )
    candidate = resolve_local_wall_time(wall, name).timestamp()
    if candidate <= float(now):
        candidate = resolve_local_wall_time(wall + timedelta(days=1), name).timestamp()
    return candidate


def idle_gap_seconds(next_start: float | None, now: float) -> float:
    """How long the schedule is expected to stay quiet from ``now``.

    ``None`` (nothing scheduled) is unbounded, not zero: an empty schedule is
    the *best* moment to upgrade.
    """

    if next_start is None:
        return float("inf")
    return max(0.0, float(next_start) - float(now))


# ── durable ledger ───────────────────────────────────────────────────────────


def state_path(bridge_home: Path | str | None = None) -> Path:
    """The instance-wide ledger every Worker and the Core agree on."""

    if bridge_home:
        home = Path(bridge_home)
    else:
        home = canonical_instance_home(Path(__file__).resolve().parents[1])
    return instance_runtime_dir(home) / STATE_FILENAME


def load_state(path: Path | str) -> ConfigDocument | None:
    """Read the ledger; an unreadable file is *absent*, never a default window."""

    try:
        return read_config_json(path)
    except FileNotFoundError:
        return None
    except Exception as exc:  # unreadable, damaged or locked
        _LOG.warning("Autoupdate ledger unreadable: %s", exc)
        return None


def read_settings(path: Path | str) -> dict[str, Any]:
    """Normalised view of the ledger for callers that only display it."""

    document = load_state(path)
    if document is None:
        return {"enabled": False, "start": None, "end": None, "timezone": None}
    start = parse_hhmm(document.get("start"))
    end = parse_hhmm(document.get("end"))
    enabled = bool(document.get("enabled")) and start is not None and end is not None
    return {
        "enabled": enabled,
        "start": start,
        "end": end,
        "start_text": format_hhmm(start) if start is not None else "",
        "end_text": format_hhmm(end) if end is not None else "",
        "timezone": str(document.get("timezone") or "") or None,
        "last_run": dict(document.get("last_run") or {}),
        "pending": dict(document.get("pending") or {}),
        "last_window": document.get("last_window"),
        "raw": dict(document),
    }


def _mutate(path: Path | str, change: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Read-modify-write the ledger with optimistic concurrency.

    Two agents, or an agent and the watcher, can touch the ledger at once.  The
    content revision decides: a conflict re-reads and recomposes instead of
    overwriting somebody else's edit.
    """

    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError:  # the caller reports the failure where it can be explained
        pass
    last_error: Exception | None = None
    for _ in range(WRITE_ATTEMPTS):
        document = load_state(target)
        if document is None:
            # Absent, not empty: publishing is allowed only while it stays
            # absent, so two first writers cannot both win.
            document = new_config_json(target, {})
        current = dict(document)
        updated = change(dict(current))
        updated["version"] = STATE_VERSION
        try:
            write_config_json(
                target, updated, expected_revision=getattr(document, "revision", None)
            )
            return updated
        except ConfigConflictError as exc:
            last_error = exc
            continue
    assert last_error is not None
    raise last_error


def configure(
    path: Path | str,
    *,
    start: int,
    end: int,
    timezone_name: str,
    actor: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Store one enabled window.  Returns the persisted ledger."""

    stamp = datetime.now().astimezone().isoformat() if now is None else datetime.fromtimestamp(
        float(now), tz=timezone_for_name(timezone_name)
    ).isoformat()

    def _change(document: dict[str, Any]) -> dict[str, Any]:
        document.update(
            enabled=True,
            start=format_hhmm(start),
            end=format_hhmm(end),
            timezone=canonical_timezone_name(timezone_name),
            updated_at=stamp,
            updated_by=str(actor or ""),
        )
        # The window instance that has already been claimed or executed is
        # *not* reset here: saving the same window again (or turning it off and
        # on again) must not hand the same day a second upgrade.  Only a new
        # window instance, which is a new local date, may run again.
        return document

    return _mutate(path, _change)


def disable(
    path: Path | str,
    *,
    actor: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Turn the window off, keeping its definition and its last result."""

    stamp = datetime.now().astimezone().isoformat() if now is None else datetime.fromtimestamp(
        float(now)
    ).isoformat()

    def _change(document: dict[str, Any]) -> dict[str, Any]:
        document.update(
            enabled=False,
            updated_at=stamp,
            updated_by=str(actor or ""),
        )
        document.pop("pending", None)
        return document

    return _mutate(path, _change)


def _write_last_run(
    path: Path | str,
    *,
    window: str,
    status: str,
    detail: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    stamp = (
        datetime.now().astimezone().isoformat()
        if now is None
        else datetime.fromtimestamp(float(now)).astimezone().isoformat()
    )

    def _change(document: dict[str, Any]) -> dict[str, Any]:
        document["last_run"] = {
            "window": window,
            "status": status,
            "at": stamp,
            **{key: value for key, value in (detail or {}).items()},
        }
        document["last_window"] = window
        document.pop("pending", None)
        return document

    return _mutate(path, _change)


def _claim_window(
    path: Path | str,
    *,
    window: str,
    start: int,
    end: int,
    timezone_name: str,
    now: float | None = None,
) -> bool:
    """Claim this window instance and write the running record in one update.

    Eligibility and the write are decided by the same read-modify-write, so two
    callers can never both believe they own the window: one of them re-reads the
    ledger and finds the claim already there.  The judgement that led here can
    be a minute old, and another Worker may have turned the switch off or
    redefined the window in the meantime, so the same update re-reads the
    settings and abandons the claim when they no longer describe this window.
    """

    stamp = (
        datetime.now().astimezone().isoformat()
        if now is None
        else datetime.fromtimestamp(float(now)).astimezone().isoformat()
    )
    claimed = {"ok": False}

    def _change(document: dict[str, Any]) -> dict[str, Any]:
        claimed["ok"] = False
        if not document.get("enabled"):
            # Turned off after the judgement: nothing may be claimed now.
            return document
        if parse_hhmm(document.get("start")) != int(start) or parse_hhmm(
            document.get("end")
        ) != int(end):
            return document
        if canonical_timezone_name(str(document.get("timezone") or "")) != (
            canonical_timezone_name(timezone_name)
        ):
            return document
        if str(document.get("last_window") or "") == window:
            return document
        document["last_run"] = {
            "window": window,
            "status": STATUS_RUNNING,
            "at": stamp,
            "started_at": now,
        }
        document["last_window"] = window
        document.pop("pending", None)
        claimed["ok"] = True
        return document

    _mutate(path, _change)
    return bool(claimed["ok"])


def _note_pending(
    path: Path | str,
    *,
    window: str,
    reason: str,
    now: float | None = None,
) -> None:
    """Remember, once per window, why it has not executed yet."""

    stamp = (
        datetime.now().astimezone().isoformat()
        if now is None
        else datetime.fromtimestamp(float(now)).astimezone().isoformat()
    )

    def _change(document: dict[str, Any]) -> dict[str, Any]:
        pending = dict(document.get("pending") or {})
        if pending.get("window") == window:
            return document
        document["pending"] = {"window": window, "reason": reason, "at": stamp}
        return document

    try:
        _mutate(path, _change)
    except ConfigConflictError:  # pragma: no cover - retried inside _mutate
        pass


def _finalise_pending(
    path: Path | str,
    *,
    current_window: str,
    inside_window: bool,
) -> None:
    """A window that closed without running is recorded, not retried later."""

    document = load_state(path)
    if document is None:
        return
    pending = document.get("pending")
    if not isinstance(pending, Mapping):
        return
    window = str(pending.get("window") or "")
    if not window:
        return
    if inside_window and window == current_window:
        # Still the same open window: it may yet find room.
        return
    if str(document.get("last_window") or "") == window:
        # It did run after all; the claim already wrote its own record.
        def _clear(document_: dict[str, Any]) -> dict[str, Any]:
            document_.pop("pending", None)
            return document_

        _mutate(path, _clear)
        return
    _write_last_run(
        path,
        window=window,
        status=STATUS_SKIPPED,
        detail={"reason": str(pending.get("reason") or ""), "not_executed": True},
    )


# ── source inspection (read-only) ────────────────────────────────────────────


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )


def read_head(root: Path | str) -> str:
    result = _git(Path(root), "rev-parse", "HEAD")
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


#: Untracked litter is parked here, outside the checkout and never deleted:
#: a stray backup in the repository root must not stall every window.
QUARANTINE_DIRNAME = "_hashi_autoupdate_quarantine"


class QuarantineUnavailable(RuntimeError):
    """Untracked litter could not be parked outside the checkout.

    Parking is a prerequisite, not a best effort: an occupied destination, a
    directory git will not enumerate, or a destination that cannot take an
    atomic rename all leave the checkout dirty, so the run must stand down
    with a receipt instead of upgrading over it.
    """

    def __init__(self, detail: str, record: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.record = record


def _unused_name(path: Path) -> Path:
    """A sibling that does not exist yet: parking never overwrites."""

    if not path.exists():
        return path
    for index in range(1, 1000):
        candidate = path.with_name(f"{path.name}.{index}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"no free quarantine name for {path}")


def _resolves_inside(path: Path, root: Path) -> bool:
    """Follow every link: does *path* land on or beneath the checkout?

    ``Path.resolve`` follows junctions on Windows too, which is the point: a
    quarantine root that only looks external, because it is a link into the
    checkout, must not be used either.
    """

    candidate = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return candidate == base or candidate.startswith(base + os.sep)


def _move_atomically(source: Path, parked: Path) -> None:
    """Rename within one volume: a user file is never copied and then deleted."""

    os.rename(source, parked)


def _drop_empty_parking(destination: Path, target_dir: Path) -> None:
    """Leave nothing behind when not one file could be parked."""

    for base, _dirs, _files in os.walk(target_dir, topdown=False):
        try:
            Path(base).rmdir()
        except OSError:
            pass
    try:
        # Only an empty root is removed: another run's parked files stay.
        destination.rmdir()
    except OSError:
        pass


def _write_manifest(target_dir: Path, moved: list[dict[str, str]]) -> Path | None:
    """Write the mapping beside the parked tree; ``None`` if it could not be.

    A receipt must never point at a manifest that is not on disk, so the caller
    keeps every parked path in the record instead and stops the upgrade.
    """

    manifest = target_dir / "manifest.txt"
    try:
        manifest.write_text(
            "".join(f"{item['path']} -> {item['parked_at']}\n" for item in moved),
            encoding="utf-8",
        )
    except OSError as exc:
        _LOG.warning("Autoupdate quarantine manifest unavailable: %s", exc)
        return None
    return manifest


def _quarantine_record(
    target_dir: Path, manifest: Path | None, moved: list[dict[str, str]]
) -> dict[str, Any]:
    """What the receipt and the ledger say about one parked batch.

    Every parked file is listed: when the log could not be written this record
    is the only map from a moved file back to where it came from.
    """

    record: dict[str, Any] = {
        "directory": str(target_dir),
        "count": len(moved),
        "parked": list(moved),
    }
    if manifest is None:
        record["manifest_error"] = "manifest could not be written"
    else:
        record["manifest"] = str(manifest)
    return record


def quarantine_untracked(root: Path | str, home: Path | str) -> dict[str, Any] | None:
    """Park untracked litter outside the checkout; return what moved.

    ``None`` means nothing moved: the checkout is clean, it holds a *tracked*
    edit, or it holds something parking must not touch.  A tracked edit is the
    red line - it still refuses the upgrade where the release preparation
    enforces it, and this step never touches it.  Everything parked keeps its
    relative path under one timestamped directory beside the instance home,
    with a ``manifest.txt`` mapping every original path to its new one.

    Git is asked for every untracked *file* (``--untracked-files=all``) and
    for no ignored entry, so a directory holding one real stray plus an
    ignored local config is not a package deal: the stray moves and the
    ignored file stays where it is.  Paths are used exactly as git reported
    them, never stripped.  Parking is laid out as ``<stamp>/files/<original
    path>`` with ``<stamp>/manifest.txt`` beside it, so a user file that
    happens to be called ``manifest.txt`` can never be overwritten by the log.
    A directory git could not enumerate - a nested checkout - is left alone
    entirely: moving it would carry somebody else's tracked source away.

    Raises :class:`QuarantineUnavailable` when parking is impossible: the
    destination is occupied, resolves back into the checkout, cannot take an
    atomic rename, or cannot hold a complete manifest.  Sources stay exactly
    where they were unless the record of a move can be kept.
    """

    root_path = Path(root)
    if not root_path.is_dir():
        return None
    try:
        status = _git(
            root_path,
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--ignored=no",
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        _LOG.warning("Autoupdate could not read the checkout status: %s", exc)
        return None
    if status.returncode != 0 or not status.stdout.strip():
        return None
    untracked: list[str] = []
    for entry in status.stdout.split("\0"):
        if not entry:
            continue
        if not entry.startswith("?? "):
            return None  # a tracked edit: the upgrade is refused, nothing moves
        # Exactly what git reported: a name may begin with a space, and
        # stripping it would name a different - possibly tracked - file and
        # move the wrong thing out of the checkout.
        relative = entry[3:]
        if not relative:
            continue
        if relative.endswith("/"):
            # Even ``-uall`` reports one directory when git refuses to descend
            # into it - a nested checkout, whose own tracked source and
            # ``.git`` are not ours to move.  Park nothing and let the
            # dirty-checkout gate refuse this upgrade.
            _LOG.warning(
                "Autoupdate will not park a directory git could not enumerate: %s",
                relative,
            )
            return None
        untracked.append(relative)
    # The checkout has to end up clean, so the parking area must not resolve
    # back into it - not as a path, and not through a link either.  The check
    # follows links, and happens before anything is created or moved: a
    # checkout that gets "clean" by hiding its own litter would be adopted.
    home_root = Path(home).expanduser().parent / QUARANTINE_DIRNAME
    destination = next(
        (
            candidate
            for candidate in (
                home_root,
                root_path.resolve().parent / QUARANTINE_DIRNAME,
            )
            if not _resolves_inside(candidate, root_path)
        ),
        None,
    )
    if destination is None:
        raise QuarantineUnavailable(
            f"no quarantine directory outside the checkout: {home_root}"
        )
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # The quarantine root is taken by something that is not a directory:
        # nothing can be parked, so the checkout stays dirty on purpose.
        raise QuarantineUnavailable(
            f"quarantine root unavailable: {destination}: {exc}"
        ) from exc
    if _resolves_inside(destination, root_path):
        raise QuarantineUnavailable(
            f"quarantine root resolves inside the checkout: {destination}"
        )
    target_dir = destination / stamp
    attempt = 1
    while True:
        try:
            # Exclusive creation: a directory that already holds parked files
            # is never adopted, so nothing in it can be overwritten.
            target_dir.mkdir()
            break
        except FileExistsError:
            attempt += 1
            target_dir = destination / f"{stamp}_{attempt}"
        except OSError as exc:
            raise QuarantineUnavailable(
                f"quarantine directory unavailable: {target_dir}: {exc}"
            ) from exc
    if _resolves_inside(target_dir, root_path):
        raise QuarantineUnavailable(
            f"quarantine directory resolves inside the checkout: {target_dir}"
        )
    # Parked trees live under ``files/`` so that the manifest beside it can
    # never land on top of a user file that is itself called manifest.txt.
    files_root = target_dir / "files"
    moved: list[dict[str, str]] = []
    for relative in untracked:
        source = root_path / relative
        if not (source.exists() or source.is_symlink()):
            continue
        try:
            parked = _unused_name(files_root / relative)
            parked.parent.mkdir(parents=True, exist_ok=True)
            _move_atomically(source, parked)
        except OSError as exc:
            # The source is untouched: parking renames within the volume, it
            # never copies and deletes, so a destination elsewhere blocks the
            # run rather than handing back a half-moved file.
            _LOG.warning("Autoupdate could not park %s atomically: %s", relative, exc)
            if not moved:
                _drop_empty_parking(destination, target_dir)
                raise QuarantineUnavailable(
                    f"could not park {relative} atomically: {exc}"
                ) from exc
            raise QuarantineUnavailable(
                f"could not park {relative} atomically: {exc}",
                _quarantine_record(
                    target_dir, _write_manifest(target_dir, moved), moved
                ),
            ) from exc
        moved.append({"path": relative, "parked_at": str(parked)})
        _LOG.info("Autoupdate parked untracked %s -> %s", relative, parked)
    if not moved:
        # Nothing could be parked: leave no empty directory behind.
        _drop_empty_parking(destination, target_dir)
        return None
    manifest = _write_manifest(target_dir, moved)
    if manifest is None:
        # Without the map the parked files cannot be traced back, so the
        # upgrade stops here with every moved path spelled out in the receipt.
        raise QuarantineUnavailable(
            f"quarantine manifest could not be written: {target_dir}",
            _quarantine_record(target_dir, None, moved),
        )
    return _quarantine_record(target_dir, manifest, moved)


def core_source_paths() -> tuple[str, ...]:
    """The files that only a Core cutover can adopt (the protected Core list)."""

    try:
        from orchestrator.runtime_contract import CORE_SOURCE_PATHS

        return tuple(str(item) for item in CORE_SOURCE_PATHS)
    except Exception:  # pragma: no cover - manifest is part of the checkout
        return ()


def target_commit_and_core_change(
    root: Path | str,
    *,
    base_commit: str = "",
    remote: str = "origin",
    branch: str = "main",
) -> tuple[str | None, tuple[str, ...], str]:
    """Fetch, then report the target commit and any Core source it would move.

    The comparison runs between ``base_commit`` - the commit the Core process
    is actually *running*, as its own startup artifact reports it - and the
    target.  The checkout is deliberately not the base: a previous
    ``/hashideploy`` may already have prepared it to a main that moves Core
    while this Core still executes the older source, and comparing the
    checkout with the target would then report "no change" for exactly the
    case that must be refused.

    Fetching updates remote-tracking refs only; the checkout, the running
    process and the instance state are untouched.  Returns
    ``(target, core_paths_changed, reason_when_unknown)``.  An unknown or
    unprovable base is a reason, never an empty diff: a Core crossing that
    cannot be proven is a veto.
    """

    path = Path(root)
    try:
        fetched = _git(path, "fetch", remote, branch, "--quiet")
    except (OSError, subprocess.SubprocessError) as exc:
        return None, (), str(exc)
    if fetched.returncode != 0:
        detail = (fetched.stderr or fetched.stdout or "").strip().splitlines()
        return None, (), detail[0] if detail else "git fetch failed"
    resolved = _git(path, "rev-parse", f"{remote}/{branch}")
    if resolved.returncode != 0:
        return None, (), "cannot resolve the target branch"
    target = resolved.stdout.strip()
    if not target:
        return None, (), "cannot resolve the target branch"
    base = str(base_commit or "").strip().casefold()
    if not _COMMIT_RE.match(base):
        return target, (), "running_core_unverified"
    if base == target.casefold():
        return target, (), ""
    probe = _git(path, "cat-file", "-e", f"{base}^{{commit}}")
    if probe.returncode != 0:
        # The running commit is not in this history: no baseline to compare.
        return target, (), "running_core_commit_unknown"
    paths = core_source_paths()
    if not paths:
        # Without the manifest no Core crossing can be proven; refuse to guess.
        return target, (), "core source manifest unavailable"
    try:
        changed = _git(path, "diff", "--name-only", base, target, "--", *paths)
    except (OSError, subprocess.SubprocessError) as exc:
        return target, (), str(exc)
    if changed.returncode != 0:
        detail = (changed.stderr or changed.stdout or "").strip().splitlines()
        return target, (), detail[0] if detail else "git diff failed"
    moved = tuple(
        sorted({line.strip() for line in changed.stdout.splitlines() if line.strip()})
    )
    return target, moved, ""


# ── the idle question, asked of the scheduler ────────────────────────────────


def scheduler_ready_gap(kernel: Any, *, now: float) -> tuple[float, str]:
    """Return ``(gap_seconds, reason)`` for the instance's next quiet stretch.

    The estimate comes from the scheduler itself.  Without one (a Core that has
    not started its scheduler yet) nothing can be promised, so the caller is
    told so instead of being handed an optimistic number.
    """

    scheduler = getattr(kernel, "scheduler", None)
    if scheduler is None:
        return 0.0, "scheduler_unavailable"
    busy = getattr(scheduler, "any_runtime_busy", None)
    if callable(busy):
        try:
            if busy():
                return 0.0, SKIP_AGENTS_BUSY
        except Exception:  # pragma: no cover - a broken probe must fail closed
            return 0.0, SKIP_AGENTS_BUSY
    # Prefer the estimate that says whether it could be computed at all: "no
    # job scheduled" and "the schedule could not be read" must never look the
    # same, because only the first one is an unlimited gap.
    detailed = getattr(scheduler, "idle_estimate", None)
    if callable(detailed):
        try:
            next_start, reliable, reason = detailed(now=now)
        except Exception:  # pragma: no cover - a broken probe must fail closed
            return 0.0, "scheduler_unavailable"
        if not reliable:
            return 0.0, str(reason or "scheduler_unavailable")
        return idle_gap_seconds(next_start, now), ""
    estimate = getattr(scheduler, "next_start_estimate", None)
    if not callable(estimate):
        return 0.0, "scheduler_unavailable"
    try:
        next_start = estimate(now=now)
    except Exception:  # pragma: no cover - a broken probe must fail closed
        return 0.0, "scheduler_unavailable"
    return idle_gap_seconds(next_start, now), ""


def _upgrade_in_flight(kernel: Any) -> bool:
    if getattr(kernel, "is_stopping", False):
        return True
    if getattr(kernel, "_restart_request", None) is not None:
        return True
    manager = getattr(kernel, "reboot_manager", None)
    return getattr(manager, "active_operation", None) is not None


# ── the upgrade itself ───────────────────────────────────────────────────────


#: How long the checkout pin may outlive its reboot.  Long enough for a
#: cutover, short enough that a crash cannot freeze deployments forever.
CHECKOUT_PIN_TTL_SECONDS = 30 * 60


class CheckoutPinnedByOther(RuntimeError):
    """Another instance sharing this checkout is running its own upgrade."""

    def __init__(self, instance: str, commit: str) -> None:
        owner = instance or "another instance"
        super().__init__(f"an automatic upgrade in {owner} is holding this checkout")
        self.pinned_by = instance
        self.pinned_commit = commit


def _checkout_pin_file(root: Path | str) -> Path:
    """The pin belongs to the checkout, so every instance sees the same one."""

    return checkout_lease.checkout_pin_file(root)


def _pin_belongs_to(
    pin: Mapping[str, Any] | None, *, instance: str, window: str, pin_id: str
) -> bool:
    """Match the claim, including the window for legacy pins without an ID."""

    return bool(
        pin
        and instance
        and window
        and str(pin.get("instance") or "").strip().casefold() == instance.strip().casefold()
        and pin.get("window") == window
        and (pin.get("pin_id") == pin_id if pin_id else pin.get("schema") in (1, 2))
    )


def _write_checkout_pin(root: Path | str, pin: Mapping[str, Any]) -> None:
    """Publish under the caller's checkout deployment lock."""

    path = _checkout_pin_file(root)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(pin, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _hold_checkout(
    root: Path | str,
    *,
    commit: str,
    window: str,
    instance: str,
    now: float | None = None,
) -> str:
    """Pin one checked commit and return the identity needed to maintain it."""

    from orchestrator.config_json import file_write_lock

    checkout_lease.ensure_lease_dir(root)
    with file_write_lock(checkout_lease.deployment_lock_file(root)):
        moment = float(now) if now is not None else time.time()
        current = checkout_lease.live_checkout_pin(root, now=moment)
        if current is not None:
            if current.get("unreadable"):
                raise OSError("the checkout pin cannot be read")
            raise CheckoutPinnedByOther(
                str(current.get("instance") or ""), str(current.get("commit") or "")
            )
        pin_id = uuid4().hex
        _write_checkout_pin(root, {
            "schema": 3,
            "pin_id": pin_id,
            "commit": commit,
            "window": window,
            "instance": instance,
            "held_at": moment,
            "expires_at": moment + CHECKOUT_PIN_TTL_SECONDS,
        })
        return pin_id


def _extend_checkout(
    root: Path | str, *, instance: str, window: str, pin_id: str = "",
    now: float | None = None,
) -> None:
    """Renew this window's live marker without reacquiring an expired one."""

    from orchestrator.config_json import file_write_lock

    try:
        checkout_lease.ensure_lease_dir(root)
        with file_write_lock(checkout_lease.deployment_lock_file(root)):
            moment = float(now) if now is not None else time.time()
            current = checkout_lease.live_checkout_pin(root, now=moment)
            if _pin_belongs_to(current, instance=instance, window=window, pin_id=pin_id):
                current["expires_at"] = max(
                    float(current.get("expires_at") or 0.0), moment + CHECKOUT_PIN_TTL_SECONDS
                )
                _write_checkout_pin(root, current)
    except (OSError, ValueError) as exc:
        _LOG.warning("Autoupdate checkout pin could not be extended: %s", exc)


def _release_checkout(
    root: Path | str, *, instance: str, window: str, pin_id: str = ""
) -> None:
    """Only the same claimed upgrade window may release its marker."""

    from orchestrator.config_json import file_write_lock

    try:
        checkout_lease.ensure_lease_dir(root)
        with file_write_lock(checkout_lease.deployment_lock_file(root)):
            current = checkout_lease.read_checkout_pin(root)
            if _pin_belongs_to(current, instance=instance, window=window, pin_id=pin_id):
                _checkout_pin_file(root).unlink(missing_ok=True)
    except OSError as exc:
        _LOG.warning("Autoupdate checkout pin could not be released: %s", exc)


def _prepare_release(
    root: Path,
    home: Path,
    instance: str,
    *,
    expected_commit: str = "",
) -> dict[str, Any]:
    """Reuse the existing ``/hashideploy`` preparation; never activate it.

    ``expected_commit`` is the commit whose Core crossing was already checked.
    The preparation re-fetches, so it is pinned: the entry refuses to advance
    the checkout to anything else, which keeps the check and the write on the
    same commit instead of trusting whatever ``main`` is a minute later.
    """

    from tools.release_update import run_staged_source_release

    return run_staged_source_release(
        code_root=root,
        bridge_home=home,
        instance_id=instance,
        runtime_command=[sys.executable, "-B"],
        expected_commit=str(expected_commit or "") or None,
        trigger="auto:staged",
    )


def running_source_commit(kernel: Any) -> str:
    """The Functions source commit this Core is actually running, if known."""

    try:
        from orchestrator.version_info import _startup_source_commit

        return str(_startup_source_commit(kernel) or "")
    except Exception:  # a missing startup receipt is "unknown", never a guess
        return ""


#: Reboot receipt states that will not change again.
_REBOOT_TERMINAL = frozenset({"succeeded", "rejected", "failed", "unconfirmed"})
#: How long an accepted request may exist before its receipt must be visible.
REBOOT_RECEIPT_GRACE_SECONDS = 15 * 60


def reboot_receipt(
    home: Path | str,
    *,
    operation_id: str = "",
    request_key: str = "",
) -> dict[str, Any] | None:
    """Read the existing reboot receipt this upgrade is attached to."""

    from orchestrator.reboot_receipts import RebootReceipts

    try:
        store = RebootReceipts(Path(home))
        record = store.get(operation_id) if operation_id else None
        if record is None and request_key:
            record = store.by_request(REBOOT_SOURCE, request_key)
    except Exception as exc:  # unreadable store is unknown, not a success
        _LOG.warning("Autoupdate reboot receipt unavailable: %s", exc)
        return None
    return dict(record) if isinstance(record, Mapping) else None


def _operation_id(result: Mapping[str, Any]) -> str:
    """The structured id of the reboot operation, from the existing receipt."""

    operation = result.get("operation")
    if isinstance(operation, Mapping):
        value = str(operation.get("operation_id") or operation.get("id") or "")
        if value:
            return value
    record = result.get("record")
    if isinstance(record, Mapping):
        return str(record.get("id") or "")
    return ""


async def _perform(
    kernel: Any, *, window: str, now: float | None = None
) -> dict[str, Any]:
    """One upgrade attempt.  Returns the ledger detail; never raises upward."""

    config = getattr(kernel, "global_config", None)
    root = getattr(config, "project_root", None)
    home = getattr(config, "bridge_home", None)
    instance = str(getattr(config, "instance_id", "") or "")
    if not root or not home or not instance:
        return {"status": STATUS_DEPLOY_FAILED, "reason": "instance_source_unavailable"}
    root_path = Path(root)
    home_path = Path(home)
    # Git and the release tool are blocking: they run off the Core event loop.
    from_commit = await asyncio.to_thread(read_head, root_path)
    running_commit = running_source_commit(kernel)
    try:
        # The Core crossing is checked against what this process is *running*,
        # not against the checkout: a prepared checkout that already sits on a
        # newer main would otherwise look like "no change".
        target, moved_core, unknown = await asyncio.to_thread(
            target_commit_and_core_change, root_path, base_commit=running_commit
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "reason": str(exc),
        }
    if target is None:
        return {
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "reason": unknown or "target_unknown",
        }
    if unknown:
        # A Core crossing that could not be *proven* is a veto, not a pass.
        return {
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "to_commit": target,
            "reason": unknown,
            "core_check": "unproven",
        }
    if moved_core:
        # /reboot adopts Functions only; moving Core here would leave the
        # running Core and the checkout describing different versions.
        return {
            "status": STATUS_REFUSED_CORE,
            "from_commit": from_commit,
            "to_commit": target,
            "reason": "core_source_changed",
            "core_paths": list(moved_core[:5]),
            "core_path_count": len(moved_core),
        }
    if running_commit.casefold() == target.casefold():
        # The *running* source is already the target, so there is nothing to
        # adopt.  A previous upgrade that was prepared but never adopted
        # leaves the checkout at the target with an older running version:
        # that is not "up to date" and falls through to adoption below.
        return {
            "status": STATUS_UP_TO_DATE,
            "from_commit": from_commit,
            "to_commit": target,
            "running_commit": running_commit,
            "running_unconfirmed": False,
        }
    # Hold the checkout on the checked commit *before* the preparation: the
    # Kernel qualifies its candidate from whatever the checkout says when it
    # consumes the reboot request, so no other preparation may advance it in
    # between.  An unprovable pin stops the upgrade here.
    try:
        pin_id = await asyncio.to_thread(
            _hold_checkout,
            root_path,
            commit=target,
            window=window,
            instance=instance,
            now=now,
        )
    except CheckoutPinnedByOther as exc:
        # Another instance publishing from this same checkout is mid-upgrade:
        # its reboot and this one cannot both be vouchsafed for, so this one
        # stands down instead of taking the pin over.
        return {
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "to_commit": target,
            "reason": "checkout_pinned_by_other",
            "pinned_by": exc.pinned_by,
            "detail": str(exc),
        }
    except OSError as exc:
        return {
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "to_commit": target,
            "reason": "checkout_pin_unavailable",
            "detail": str(exc),
        }
    # Only now, with the checkout held by this run, is litter parked: a run
    # that stands down at the pin must never leave files moved for an upgrade
    # that did not happen.  A tracked edit refuses the upgrade further down,
    # exactly as before, and is never moved by this step.  When parking itself
    # is impossible the checkout is still dirty, so the pin goes back and the
    # run says why instead of upgrading over it.
    try:
        quarantined = await asyncio.to_thread(quarantine_untracked, root_path, home_path)
    except QuarantineUnavailable as exc:
        await asyncio.to_thread(
            _release_checkout, root_path, instance=instance, window=window, pin_id=pin_id
        )
        return {
            "checkout_pin_id": pin_id,
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "to_commit": target,
            "reason": "quarantine_unavailable",
            "detail": str(exc),
            **({"quarantine": exc.record} if exc.record else {}),
        }
    quarantine_record = {"quarantine": quarantined} if quarantined else {}
    try:
        prepared = await asyncio.to_thread(
            _prepare_release,
            root_path,
            home_path,
            instance,
            expected_commit=target,
        )
    except Exception as exc:  # ReleaseUpdateError carries the real reason
        await asyncio.to_thread(
            _release_checkout, root_path, instance=instance, window=window, pin_id=pin_id
        )
        return {
            "checkout_pin_id": pin_id,
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "to_commit": target,
            "reason": str(getattr(exc, "phase", "") or "") or "deploy_failed",
            "detail": str(exc),
            **quarantine_record,
        }
    to_commit = str(prepared.get("target_commit") or "")
    if to_commit != target:
        # The preparation must have qualified exactly the checked commit.
        await asyncio.to_thread(
            _release_checkout, root_path, instance=instance, window=window, pin_id=pin_id
        )
        return {
            "checkout_pin_id": pin_id,
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "to_commit": to_commit or target,
            "target_commit": target,
            "reason": "prepared_commit_mismatch",
            **quarantine_record,
        }
    settled = await asyncio.to_thread(read_head, root_path)
    if settled.casefold() != to_commit.casefold():
        # Even pinned, the checkout is re-read: anything that moved it anyway
        # means this reboot would qualify a commit nobody checked.
        await asyncio.to_thread(
            _release_checkout, root_path, instance=instance, window=window, pin_id=pin_id
        )
        return {
            "checkout_pin_id": pin_id,
            "status": STATUS_DEPLOY_FAILED,
            "from_commit": from_commit,
            "to_commit": settled or to_commit,
            "target_commit": target,
            "reason": "source_moved_before_reboot",
            **quarantine_record,
        }
    request = {
        "mode": "max",
        "agent_name": REBOOT_SOURCE,
        "origin": {"surface": "system"},
        "request_key": f"autoupdate:{window}",
    }
    try:
        reboot = await kernel.request_reboot(**request)
    except Exception as exc:
        await asyncio.to_thread(
            _release_checkout, root_path, instance=instance, window=window, pin_id=pin_id
        )
        return {
            "checkout_pin_id": pin_id,
            "status": STATUS_REBOOT_FAILED,
            "from_commit": from_commit,
            "to_commit": to_commit,
            "reason": "reboot_unavailable",
            "detail": str(exc),
            **quarantine_record,
        }
    if not reboot.get("accepted"):
        # Nothing will qualify a candidate, so the checkout is free again.
        await asyncio.to_thread(
            _release_checkout, root_path, instance=instance, window=window, pin_id=pin_id
        )
        return {
            "checkout_pin_id": pin_id,
            "status": STATUS_REBOOT_FAILED,
            "from_commit": from_commit,
            "to_commit": to_commit,
            "reason": str(reboot.get("reason") or "rejected"),
            **quarantine_record,
        }
    # Acceptance only queues the reboot: the Agents can still be busy, the
    # cutover can still be refused.  The receipt is settled against the real
    # operation later, never assumed here.
    return {
        "status": STATUS_REBOOT_PENDING,
        "checkout_pin_id": pin_id,
        "from_commit": from_commit,
        "to_commit": to_commit,
        "running_commit": running_commit or "",
        "adopting_prepared_checkout": target == from_commit,
        "request_key": str(request["request_key"]),
        "operation_id": _operation_id(reboot),
        "accepted_at": float(now) if now is not None else time.time(),
        "reboot_waiting": bool(reboot.get("waiting")),
        **quarantine_record,
    }


def _settle_pending_reboot_outcome(
    path: Path | str,
    *,
    home: Path,
    kernel: Any,
    now: float,
) -> dict[str, Any] | None:
    """Turn an accepted reboot into its real outcome, once it is terminal.

    Runs before anything else in a tick and does not care whether a window is
    open: after the cutover the process that accepted the request is gone, so
    the next Core is the one that can read what actually happened.
    """

    document = load_state(path)
    if document is None:
        return None
    last = dict(document.get("last_run") or {})
    if str(last.get("status") or "") != STATUS_REBOOT_PENDING:
        return None
    window = str(last.get("window") or "")
    operation_id = str(last.get("operation_id") or "")
    request_key = str(last.get("request_key") or "")
    base = {
        "from_commit": last.get("from_commit") or "",
        "to_commit": last.get("to_commit") or "",
        "request_key": request_key,
        "operation_id": operation_id,
        "accepted_at": last.get("accepted_at"),
        "checkout_pin_id": str(last.get("checkout_pin_id") or ""),
    }
    receipt = reboot_receipt(home, operation_id=operation_id, request_key=request_key)
    if receipt is None:
        try:
            accepted_at = float(last.get("accepted_at"))
        except (TypeError, ValueError):
            accepted_at = float(now)
        if float(now) - accepted_at < REBOOT_RECEIPT_GRACE_SECONDS:
            return None
        return _write_last_run(
            path,
            window=window,
            status=STATUS_REBOOT_UNCONFIRMED,
            detail={**base, "reason": "reboot_receipt_missing"},
            now=now,
        )
    status = str(receipt.get("status") or "")
    if status not in _REBOOT_TERMINAL:
        return None
    receipt_reason = str(
        receipt.get("reason") or receipt.get("outcome") or status or ""
    )
    if status != "succeeded":
        return _write_last_run(
            path,
            window=window,
            status=STATUS_REBOOT_FAILED,
            detail={**base, "reboot_status": status, "reason": receipt_reason},
            now=now,
        )
    running = running_source_commit(kernel)
    to_commit = str(base.get("to_commit") or "")
    if running and to_commit and running.casefold() == to_commit.casefold():
        return _write_last_run(
            path,
            window=window,
            status=STATUS_COMPLETED,
            detail={**base, "running_commit": running, "reboot_status": status},
            now=now,
        )
    return _write_last_run(
        path,
        window=window,
        status=STATUS_REBOOT_UNCONFIRMED,
        detail={
            **base,
            "running_commit": running,
            "reboot_status": status,
            "reason": "running_version_unverified",
        },
        now=now,
    )


async def _settle_pending_reboot(
    path: Path | str,
    *,
    home: Path,
    root: Path | None,
    instance: str,
    kernel: Any,
    now: float,
) -> dict[str, Any] | None:
    """Settle a pending reboot and release the checkout when it is over."""

    settled = _settle_pending_reboot_outcome(
        path, home=home, kernel=kernel, now=now
    )
    if settled is not None and root is not None:
        # Terminal: whatever the Kernel adopted it has already adopted, so the
        # checkout may be prepared again - by the upgrade that pinned it.
        last = settled.get("last_run") or {}
        await asyncio.to_thread(
            _release_checkout, root, instance=instance, window=str(last.get("window") or ""),
            pin_id=str(last.get("checkout_pin_id") or ""),
        )
    return settled


async def tick(kernel: Any, *, clock: Callable[[], float] = time.time) -> dict[str, Any] | None:
    """One decision.  Returns the recorded detail, or ``None`` when idle.

    Every refusal is silent: the ledger only changes when a window is claimed,
    when a window closes unused, or when a run finishes.
    """

    config = getattr(kernel, "global_config", None)
    home = getattr(config, "bridge_home", None)
    if not home:
        return None
    # The pin belongs to the checkout this instance publishes from, so the
    # maintenance below is addressed to that worktree and to this instance:
    # a pin another instance wrote is never extended or dropped from here.
    raw_root = getattr(config, "project_root", None)
    root = Path(raw_root) if raw_root else None
    instance = str(getattr(config, "instance_id", "") or "")
    path = state_path(Path(home))
    settings = read_settings(path)
    now = float(clock())
    document = load_state(path)
    last = (document or {}).get("last_run") or {}
    if not isinstance(last, Mapping):
        last = {}
    last_status = str(last.get("status") or "")
    last_window = str(last.get("window") or "")
    pin_id = str(last.get("checkout_pin_id") or "")
    pending = last_status == STATUS_REBOOT_PENDING
    if root is not None and last_window:
        if pending:
            await asyncio.to_thread(
                _extend_checkout, root, instance=instance, window=last_window,
                pin_id=pin_id, now=now,
            )
        elif last_status and last_status != STATUS_RUNNING:
            # Retry terminal cleanup if it previously lost the lock. An
            # absent ledger or a still-running claim does not prove ownership
            # of an orphan marker. Such markers age out naturally.
            await asyncio.to_thread(
                _release_checkout, root, instance=instance, window=last_window,
                pin_id=pin_id,
            )
    settled = await _settle_pending_reboot(
        path, home=Path(home), root=root, instance=instance, kernel=kernel, now=now
    )
    if pending and settled is None:
        return None
    if not settings["enabled"]:
        return settled
    start = int(settings["start"])
    end = int(settings["end"])
    timezone_name = settings["timezone"] or getattr(
        getattr(kernel, "global_config", None), "timezone", None
    ) or UTC_TIMEZONE_NAME
    zone = timezone_for_name(canonical_timezone_name(timezone_name))
    local = datetime.fromtimestamp(now, tz=zone)
    key = window_instance_key(start, end, local)
    inside = window_contains(start, end, local.hour * 60 + local.minute)
    _finalise_pending(path, current_window=key, inside_window=inside)
    if not inside:
        return None
    if str(settings.get("last_window") or "") == key:
        return None
    if _upgrade_in_flight(kernel):
        _note_pending(path, window=key, reason=SKIP_AGENTS_BUSY, now=now)
        return None
    gap, why = scheduler_ready_gap(kernel, now=now)
    if gap < MIN_IDLE_SECONDS:
        _note_pending(
            path, window=key, reason=why or SKIP_NO_IDLE_WINDOW, now=now
        )
        return None

    # Claim first: a crash after this point spends the window instead of
    # starting a second upgrade on the next tick.  Eligibility and the write
    # are one conditional update, so a second caller loses the race here - and
    # the same update re-reads the switch and the window, so an ``off`` or a
    # redefinition that landed after the judgement still wins.
    if not _claim_window(
        path,
        window=key,
        start=start,
        end=end,
        timezone_name=timezone_name,
        now=now,
    ):
        return settled
    detail = await _perform(kernel, window=key, now=now)
    recorded = _write_last_run(
        path,
        window=key,
        status=str(detail.get("status") or STATUS_DEPLOY_FAILED),
        detail=detail,
        now=clock(),
    )
    _LOG.info(
        "Autoupdate window %s finished: %s",
        key,
        recorded.get("last_run", {}).get("status"),
    )
    return detail


async def watch(kernel: Any, *, clock: Callable[[], float] = time.time) -> None:
    """Poll the clock; the ledger decides whether anything may happen."""

    while True:
        try:
            await tick(kernel, clock=clock)
        except asyncio.CancelledError:
            raise
        except Exception:  # a broken tick must not kill the watcher
            _LOG.warning("Autoupdate tick failed", exc_info=True)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
# HASHI-Fingerprint: hfp_74111d42ae004dc0bb199bab23f6ba2d
