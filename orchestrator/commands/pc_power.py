"""Host power commands: ``/pcreboot`` and ``/pcshutdown`` (Windows only).

These are deliberately *not* ``/reboot`` or ``/restart``.  Those restart HASHI
itself (Agent Function Workers / the HASHI process); these ask the operating
system of the machine HASHI runs on to restart or power off.

Design notes:

* Windows only.  Any other platform is refused before anything is scheduled, so
  there is no substitute action and no fake success.
* The short, cancellable buffer is the operating system's own ``shutdown /t``
  countdown, aborted with ``shutdown /a`` (``/pcreboot cancel``).  Nothing in
  HASHI has to stay awake for the buffer to survive.
* One invocation produces at most one scheduled action.  While a countdown is
  live, a repeated or retried invocation never reaches the OS again, so a
  network timeout or a frontend retry cannot produce a second restart.
* The live countdown is a property of the host, not of one Agent.  Each Agent
  runs in its own Function Worker process, so the record cannot live in this
  module's memory: it is one file in the instance state directory, and every
  schedule, cancel and status check takes a cross-process lock on it before it
  decides anything.  A cancel issued from another Agent of the same instance
  therefore refers to the same countdown, and two Workers cannot each schedule
  one.  Windows' ``/a`` aborts whatever shut down the machine last, so HASHI
  only sends it when its own record proves the countdown is HASHI's.
* The recorded deadline starts when Windows *accepted* the countdown, not when
  the command arrived: a Worker that queued before the OS call must not make
  HASHI believe the window closed while Windows is still counting down.
* The window is measured with the boot-relative monotonic clock, which every
  process of this machine shares and which a wall-clock correction cannot
  move.  Wall time is kept for display only.  A record from a previous boot
  is never treated as a live countdown - and the monotonic clock alone cannot
  tell two boots apart (a record written late in the previous boot can look
  "recent" in this one), so every record also carries the boot identity it was
  written under, which is checked on every read.  That identity is only trusted
  when it comes from the kernel: the fallback estimate (``wall - monotonic``)
  moves when the clock is corrected, so it may never *disprove* a record.  When
  either side is only an estimate, the record keeps its unresolved protection
  instead of being dropped as if this boot had ended.
* A record is written *before* the OS is asked (a claim) and again once Windows
  accepted it.  That proves the state file is writable before anything is
  scheduled, and it leaves a cross-Worker marker if the Worker dies mid-call.
  The claim is re-anchored once the write returns: Windows can only be asked
  after that, so measuring the attempt from before the write would let a slow
  disk shrink the window that attempt may still be counting down.
  If Windows accepted the request but the accepted record cannot be written,
  HASHI aborts the countdown it just created inside the same locked operation:
  it never leaves a live countdown behind that it can no longer cancel.
* The whole argument list is validated before anything is scheduled: zero
  arguments (default buffer) or exactly one recognised argument, never a
  valid first argument followed by leftovers.
* Failures carry the real reason (Windows exit code plus its own message).  An
  unknown outcome is reported as unknown, never as done - and it keeps its
  record: Windows may well be counting down, so a second schedule waits until
  the whole window that attempt could still cover has passed.
* State and OS calls happen under one lock; receipts are delivered after it is
  released, so a slow Telegram send can never delay a cancel out of its window.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from orchestrator import ui_language
from orchestrator.command_registry import RuntimeCommand
from orchestrator.kernel_process import canonical_instance_home, instance_runtime_dir

try:  # Windows native runtime
    import msvcrt
except ModuleNotFoundError:  # pragma: no cover - POSIX runtimes have no msvcrt
    msvcrt = None

try:  # POSIX runtimes
    import fcntl
except ModuleNotFoundError:  # pragma: no cover - Windows native runtime has no fcntl
    fcntl = None

DEFAULT_BUFFER_SECONDS = 10
MIN_BUFFER_SECONDS = 5
MAX_BUFFER_SECONDS = 300
INVOKE_TIMEOUT_SECONDS = 15.0

CANCEL_WORDS = frozenset({"cancel", "abort", "stop"})
STATUS_WORDS = frozenset({"status", "state"})

ACTION_REBOOT = "reboot"
ACTION_SHUTDOWN = "shutdown"

# Windows error codes ``shutdown.exe`` returns through its exit status.
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
ERROR_SHUTDOWN_IN_PROGRESS = 1116
ERROR_SHUTDOWN_IS_SCHEDULED = 1190

# One host, one countdown.  The record lives in the instance state directory, so
# every Function Worker of this instance sees the same one and a cancel from any
# Agent refers to the same scheduled action.
STATE_VERSION = 3
STATE_LEGACY_VERSION = 1
STATE_MONOTONIC_VERSION = 2
STATE_CLAIM = "claim"
STATE_ACCEPTED = "accepted"
STATE_FILENAME = "host_power_countdown.json"
LOCK_FILENAME = "host_power_countdown.lock"
LOCK_WAIT_SECONDS = 20.0
LOCK_POLL_SECONDS = 0.02

# An unproven attempt (a claim, or a record from a build without a boot
# identity) covers the bounded OS call *plus* the countdown it may have
# started.  Only once all of that has passed can HASHI rule the action out and
# let the next command through; a fixed short TTL would let a 300s countdown be
# forgotten after 25s and be scheduled twice.
UNCONFIRMED_SLACK_SECONDS = 5.0
# A record whose monotonic age exceeds its own window by this much belongs to a
# previous boot (or to a clock that restarted); it is never a live countdown.
STALE_RECORD_SLACK_SECONDS = 600.0

_HOST_LOCK: asyncio.Lock | None = None


class _HostStateBusy(RuntimeError):
    """Another process kept the host power state lock past the wait budget."""


def _platform() -> str:
    """The host platform, isolated so a test can stand in for another OS."""

    return sys.platform


def _mono_clock() -> float:
    """The clock the shared countdown record is measured against.

    ``time.monotonic`` is boot-relative and shared by every process of this
    machine (``GetTickCount64`` on Windows, ``CLOCK_MONOTONIC`` elsewhere), so a
    record written by one Worker is meaningful to another - and a wall-clock
    correction can never close the cancel window early.  It restarts at boot,
    which is exactly how a record from before a reboot is recognised as stale.
    """

    return time.monotonic()


def _wall_clock() -> float:
    """Wall time, kept for display (``effective_at``) and legacy records only.

    Decisions never depend on it: it can jump, and a forward jump used to make a
    cancel look expired while Windows was still counting down.
    """

    return time.time()


_BOOT_IDENTITY: str | None = None

# The fallback identity is an estimate, not a fact: ``wall - monotonic`` moves
# whenever the clock is corrected.  Records carrying it (and records read while
# only an estimate is available) are never ruled out by comparing identities -
# a clock correction is not a reboot.
BOOT_ESTIMATE_PREFIX = "estimate:"


def _boot_identity() -> str:
    """An identifier of *this* system start, stable for every process of it.

    The monotonic clock alone cannot tell two boots apart: a record written 60s
    into the previous boot and read 90s into this one looks 30s old, so a
    countdown that ended with the reboot could be reported - and cancelled - as
    if it were running now.  Every record therefore carries the boot identity it
    was written under, and a record from another boot is never live here.
    """

    global _BOOT_IDENTITY
    if _BOOT_IDENTITY is None:
        _BOOT_IDENTITY = _read_boot_identity()
    return _BOOT_IDENTITY


def _read_boot_identity() -> str:
    if sys.platform == "win32":
        token = _windows_boot_identity()
        if token:
            return token
    else:
        try:
            token = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
        if token:
            return token
    # Last resort: the monotonic clock restarts at boot, so this value still
    # changes across a reboot - but a wall-clock correction moves it too, so it
    # is a weaker identity than the ones above and says so.  Anything that
    # carries this prefix is treated as "cannot tell two boots apart": it may
    # never make a record look stale.
    return f"{BOOT_ESTIMATE_PREFIX}{int(_wall_clock() - _mono_clock())}"


def _boot_identity_verified(token: Any) -> bool:
    """Whether ``token`` names a boot the kernel told us about.

    Only such a token can prove that a record belongs to a *different* boot.
    """

    if not isinstance(token, str) or not token.strip():
        return False
    return not token.startswith(BOOT_ESTIMATE_PREFIX)


def _boot_identity_comparable(boot_id: Any) -> bool:
    """Whether this record and this process both know their boot for real."""

    return _boot_identity_verified(boot_id) and _boot_identity_verified(_boot_identity())


def _windows_boot_identity() -> str | None:
    """The boot instant as the Windows kernel reports it, in FILETIME ticks.

    ``SystemTimeOfDayInformation`` is the boot time the kernel keeps; unlike
    ``wall - monotonic`` it is not moved by a clock correction, so it names one
    boot and only that boot.
    """

    try:
        import ctypes
        from ctypes import wintypes

        class _SystemTimeOfDayInformation(ctypes.Structure):
            _fields_ = [
                ("boot_time", ctypes.c_int64),
                ("current_time", ctypes.c_int64),
                ("time_zone_bias", ctypes.c_int64),
                ("time_zone_id", wintypes.ULONG),
                ("reserved", wintypes.ULONG),
                ("boot_time_bias", ctypes.c_ulonglong),
                ("sleep_time_bias", ctypes.c_ulonglong),
            ]

        information = _SystemTimeOfDayInformation()
        status = ctypes.WinDLL("ntdll").NtQuerySystemInformation(
            3,  # SystemTimeOfDayInformation
            ctypes.byref(information),
            ctypes.sizeof(information),
            None,
        )
    except Exception:  # pragma: no cover - an unavailable API falls back
        return None
    if status != 0 or not information.boot_time:
        return None
    return f"win-boot:{int(information.boot_time)}"


def _shutdown_exe() -> str:
    system_root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    return str(Path(system_root) / "System32" / "shutdown.exe")


def _invoke_shutdown(argv: list[str]) -> tuple[int, str]:
    """Run one ``shutdown.exe`` invocation and report its real result."""

    completed = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=INVOKE_TIMEOUT_SECONDS,
        check=False,
    )
    detail = str(completed.stderr or completed.stdout or "").strip()
    return int(completed.returncode), detail


def _build_argv(action: str, seconds: int, *, exe: str | None = None) -> list[str]:
    flag = "/r" if action == ACTION_REBOOT else "/s"
    return [
        exe or _shutdown_exe(),
        flag,
        "/f",
        "/t",
        str(int(seconds)),
        "/c",
        f"Hashi /pc{action}",
    ]


def _build_cancel_argv(*, exe: str | None = None) -> list[str]:
    return [exe or _shutdown_exe(), "/a"]


def _lock() -> asyncio.Lock:
    global _HOST_LOCK
    if _HOST_LOCK is None:
        _HOST_LOCK = asyncio.Lock()
    return _HOST_LOCK


def _state_dir() -> Path:
    """The instance-wide state directory every Function Worker shares."""

    code_root = Path(__file__).resolve().parents[2]
    return instance_runtime_dir(canonical_instance_home(code_root))


def _state_path() -> Path:
    return _state_dir() / STATE_FILENAME


def _lock_path() -> Path:
    return _state_dir() / LOCK_FILENAME


@contextmanager
def _host_state_lock() -> Iterator[None]:
    """Serialise schedule/cancel decisions across every Worker of the instance.

    The lock is a file lock, so it is held against other processes, not just
    other tasks of this one.  Waiting is bounded: a caller that cannot get in
    must not guess what the host is doing, and never reaches the OS.
    """

    if fcntl is None and msvcrt is None:  # pragma: no cover - no known runtime
        raise _HostStateBusy("host power state locking is unavailable")

    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if path.stat().st_size == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                handle.seek(0)
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise _HostStateBusy(
                        f"host power state lock not acquired within {LOCK_WAIT_SECONDS:.0f}s"
                    ) from exc
                time.sleep(LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            with suppress(OSError):
                handle.seek(0)
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                else:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


def _read_record() -> dict[str, Any] | None:
    """Read the shared record; a missing or unusable file means "no countdown"."""

    try:
        raw = _state_path().read_text(encoding="utf-8")
    except OSError:  # missing, unreadable or locked: no countdown is proven
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    if not isinstance(record.get("action"), str):
        return None
    version = record.get("version")
    if version == STATE_LEGACY_VERSION:
        # A record written before the monotonic clock existed: still usable,
        # but only the wall clock can be compared with it.
        if not isinstance(record.get("deadline"), (int, float)):
            return None
        record = {**record, "state": STATE_ACCEPTED}
        return record
    if version == STATE_MONOTONIC_VERSION:
        # Written before records carried a boot identity: its monotonic numbers
        # cannot prove which boot they belong to, so it is never called live.
        record = {**record, "unproven_boot": True}
    elif version != STATE_VERSION:
        return None
    elif not isinstance(record.get("boot_id"), str) or not record["boot_id"]:
        return None
    elif not _boot_identity_comparable(record.get("boot_id")):
        # One side knows its boot only by estimate, and a clock correction moves
        # that estimate.  Comparing them would read a corrected clock as a
        # reboot and throw away a countdown that Windows may still be running,
        # so the record keeps its unresolved protection (never called live,
        # never cancelled blind, and it still blocks a second schedule).
        record = {**record, "unproven_boot": True}
    state = record.get("state")
    if state == STATE_CLAIM:
        if not isinstance(record.get("claimed_mono"), (int, float)):
            return None
        return record
    if state != STATE_ACCEPTED:
        return None
    for key in ("scheduled_mono", "deadline_mono"):
        if not isinstance(record.get(key), (int, float)):
            return None
    if not isinstance(record.get("seconds"), (int, float)):
        return None
    return record


def _write_record(record: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _remove_record() -> None:
    with suppress(OSError):
        _state_path().unlink()


def _pending() -> dict[str, Any] | None:
    """The shared record as it stands; callers that act on it hold the lock."""

    return _read_record()


def _reset_host_state() -> None:
    """Drop the host record; tests use it so one case cannot leak into another."""

    global _HOST_LOCK
    _remove_record()
    if _HOST_LOCK is not None and not _HOST_LOCK.locked():
        # A lock is bound to the loop that first made it wait; tests run one
        # loop per case, so an idle lock is released with the record.
        _HOST_LOCK = None


def _remaining_seconds(record: dict[str, Any], now_mono: float) -> float | None:
    """Seconds left on ``record`` at ``now_mono``, or ``None`` when it is over.

    Only the monotonic clock decides.  A record whose monotonic age is negative
    was written before this boot: Windows is not counting anything down any
    more, so it must not be reported (or cancelled) as live.
    """

    if record.get("version") == STATE_LEGACY_VERSION:
        # Pre-monotonic record: the wall clock is the only evidence it carries.
        remaining = float(record["deadline"]) - _wall_clock()
        return remaining if remaining > 0 else None
    if record.get("unproven_boot"):
        # No boot identity in the record: its monotonic numbers may be from an
        # earlier boot that happens to overlap this one, so they prove nothing.
        return None
    if record.get("boot_id") != _boot_identity():
        # Written on another boot: Windows is not counting that down any more.
        return None
    started = float(record["scheduled_mono"])
    age = now_mono - started
    if age < 0:  # the machine rebooted since the record was written
        return None
    if age > float(record["seconds"]) + STALE_RECORD_SLACK_SECONDS:
        return None
    remaining = float(record["deadline_mono"]) - now_mono
    return remaining if remaining > 0 else None


def _live_pending(now_mono: float) -> dict[str, Any] | None:
    """The accepted countdown still running at ``now_mono``; caller holds the lock."""

    record = _read_record()
    if record is None or record.get("state") != STATE_ACCEPTED:
        return None
    if _remaining_seconds(record, now_mono) is not None:
        return record
    if record.get("unproven_boot"):
        # Cannot prove which boot this belongs to: never call it live, but keep
        # it so a second schedule cannot be laid on top of a possible countdown.
        return None
    # The countdown has elapsed, or it was scheduled on a boot that has ended.
    _remove_record()
    return None


def _unconfirmed_pending(now_mono: float) -> dict[str, Any] | None:
    """An attempt whose outcome HASHI cannot prove; caller holds the lock.

    Two things land here: a claim (written before Windows is asked, so a Worker
    that died mid-call - or an OS call that never answered - leaves one behind)
    and a record from a build without a boot identity.

    Neither proves a countdown is running, so nothing is cancelled on their
    strength.  Neither may be dropped early either: the attempt can still be
    counting down for its whole window, so it is kept until the bounded OS call
    plus that window has passed, and a second schedule waits until then.
    """

    record = _read_record()
    if record is None:
        return None
    unproven = bool(record.get("unproven_boot"))
    if not unproven and record.get("state") != STATE_CLAIM:
        return None
    if not unproven and record.get("boot_id") != _boot_identity():
        # A claim from an earlier boot cannot still be in flight.
        _remove_record()
        return None
    started = record.get("claimed_mono")
    if not isinstance(started, (int, float)):
        started = record.get("scheduled_mono")
    if not isinstance(started, (int, float)):
        _remove_record()
        return None
    window = float(record.get("seconds") or 0.0)
    retention = window + INVOKE_TIMEOUT_SECONDS + UNCONFIRMED_SLACK_SECONDS
    age = now_mono - float(started)
    if 0.0 <= age <= retention:
        return record
    _remove_record()
    return None


def _unconfirmed_age(record: dict[str, Any], now_mono: float) -> int:
    """How long ago the unproven attempt began, for the receipt text."""

    started = record.get("claimed_mono")
    if not isinstance(started, (int, float)):
        started = record.get("scheduled_mono")
    if not isinstance(started, (int, float)):
        return 1
    return max(1, math.ceil(now_mono - float(started)))


def _unconfirmed_window(record: dict[str, Any]) -> int:
    """The countdown window that unproven attempt asked Windows for."""

    seconds = record.get("seconds")
    return int(seconds) if isinstance(seconds, (int, float)) else 0


def _command_for(action: str) -> str:
    return "pcreboot" if action == ACTION_REBOOT else "pcshutdown"


def _action_label(action: str) -> str:
    if action == ACTION_REBOOT:
        return ui_language.tr("pcpower.action.reboot")
    return ui_language.tr("pcpower.action.shutdown")


def _tr(key: str, **values: Any) -> str:
    return ui_language.tr(key, **values)


def _invocation_identity(update: Any) -> str:
    """A stable delivery identity for *this* command invocation.

    Telegram Updates and HASHI's own Workbench/local adapters both carry an
    ``update_id`` that is unique per invocation and stable across a replay of
    the same update.  Reusing one fixed id for every command made deliveries
    with the same wording collapse into the first one, so the second command's
    receipt was never shown.
    """

    token = getattr(update, "update_id", None)
    if token is None or str(token).strip() == "":
        message = getattr(update, "message", None)
        message_id = getattr(message, "message_id", None)
        chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
        if message_id is not None and str(message_id).strip():
            token = f"message:{chat_id}:{message_id}"
    if token is None or str(token).strip() == "":
        # Nothing stable to bind to.  A fresh identity is safer than silently
        # reusing another command's delivered receipt.
        token = f"anonymous:{uuid4().hex}"
    return f"pc-power:{str(token).strip()}"


async def _reply(runtime: Any, update: Any, text: str, delivery_id: str) -> None:
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is not None and hasattr(runtime, "send_long_message"):
        await runtime.send_long_message(
            chat_id,
            text,
            request_id=delivery_id,
            purpose="command",
            publication_key=delivery_id,
        )
        return
    message = getattr(update, "message", None)
    if message is not None and hasattr(message, "reply_text"):
        await message.reply_text(text)


def _authorized(runtime: Any, update: Any) -> bool:
    """Same gate the other lifecycle commands use.

    Telegram and Workbench admission already check the actor before a handler
    runs; this is the handler's own defence so a caller that bypasses that
    layer still cannot power the host off.
    """

    checker = getattr(runtime, "_is_authorized_user", None)
    if not callable(checker):
        return True
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    try:
        return bool(checker(user_id))
    except Exception:  # pragma: no cover - a broken policy must fail closed
        return False


def _rejected(error_code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": error_code,
        "error_message": message,
        "request_outcome": "rejected",
    }


def _unknown(error_code: str, message: str) -> dict[str, Any]:
    """The request may or may not have taken effect.

    A timeout is not a refusal: Windows may have accepted the countdown right
    before it stopped answering.  Calling that "rejected" hides a live
    countdown, so an unknown outcome is its own outcome.
    """

    return {
        "ok": False,
        "error_code": error_code,
        "error_message": message,
        "request_outcome": "unknown",
    }


def _permission_hint(detail: str) -> bool:
    lowered = detail.casefold()
    return (
        "access is denied" in lowered
        or "access denied" in lowered
        or "拒绝访问" in detail
        or "拒絕存取" in detail
    )


def _already_scheduled_hint(detail: str) -> bool:
    lowered = detail.casefold()
    return "already" in lowered and "scheduled" in lowered


def _nothing_in_progress_hint(detail: str) -> bool:
    lowered = detail.casefold()
    return (
        "no shutdown was in progress" in lowered
        or "no shutdown" in lowered and "progress" in lowered
        or "没有" in detail and "关机" in detail
    )


def _schedule_on_host(
    action: str,
    seconds: int,
    command: str,
    delivery_id: str,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """Schedule the OS countdown; the caller already holds the host lock.

    Returns the receipt, the result, and the record to persist when the host
    really accepted the request (``None`` when nothing was scheduled).
    """

    argv = _build_argv(action, seconds)
    try:
        code, detail = _invoke_shutdown(argv)
    except FileNotFoundError:
        text = _tr("pcpower.error.exe_missing", path=argv[0])
        return text, _rejected("pc_power_shutdown_exe_missing", text), None
    except subprocess.TimeoutExpired:
        text = _tr(
            "pcpower.error.outcome_unknown",
            seconds=int(INVOKE_TIMEOUT_SECONDS),
            window=int(seconds),
            command=command,
        )
        return text, _unknown("pc_power_outcome_unknown", text), None
    except OSError as exc:
        text = _tr("pcpower.error.invoke_failed", command=command, code="n/a", detail=str(exc))
        return text, _rejected("pc_power_invoke_failed", text), None

    if code == 0:
        # The window Windows is counting down starts when it accepted the
        # request.  Reading the clock *before* the call would start HASHI's
        # record early and let a cancel be refused while Windows still counts.
        accepted_mono = _mono_clock()
        accepted_wall = _wall_clock()
        when = (datetime.now().astimezone() + timedelta(seconds=seconds)).strftime("%H:%M:%S")
        ack_key = "pcpower.reboot.ack" if action == ACTION_REBOOT else "pcpower.shutdown.ack"
        text = _tr(ack_key, seconds=int(seconds), when=when, command=command)
        record = {
            "version": STATE_VERSION,
            "state": STATE_ACCEPTED,
            "boot_id": _boot_identity(),
            "action": action,
            "seconds": int(seconds),
            # The monotonic deadline is the one that decides; the wall pair is
            # carried for display and for reading an older record.
            "scheduled_mono": accepted_mono,
            "deadline_mono": accepted_mono + float(seconds),
            "scheduled_wall": accepted_wall,
            "deadline_wall": accepted_wall + float(seconds),
            "effective_at": when,
            "request_id": delivery_id,
            "worker_pid": os.getpid(),
        }
        return text, {
            "ok": True,
            "action": action,
            "command": command,
            "seconds": int(seconds),
            "effective_at": when,
            "cancel_command": f"/{command} cancel",
            "message": text,
        }, record

    if code == ERROR_SHUTDOWN_IS_SCHEDULED or _already_scheduled_hint(detail):
        text = _tr("pcpower.error.external_scheduled", detail=detail or str(code))
        return text, _rejected("pc_power_already_scheduled_externally", text), None

    if code == ERROR_ACCESS_DENIED or _permission_hint(detail):
        text = _tr("pcpower.error.permission", command=command, detail=detail or str(code))
        return text, _rejected("pc_power_permission_required", text), None

    text = _tr("pcpower.error.invoke_failed", command=command, code=code, detail=detail or "")
    return text, _rejected("pc_power_failed", text), None


def _abort_unrecorded(command: str, error: OSError) -> tuple[str, dict[str, Any]]:
    """Undo a countdown Windows accepted but could not be recorded for.

    HASHI must never leave a live countdown behind that it cannot cancel (and
    that a later ``cancel`` would refuse to touch, having no proof of its own).
    So the request it just made is aborted here, inside the same locked
    operation, and the receipt states the real outcome.  The claim record stays
    on disk when the abort does not take, so status/cancel still see an
    unproven attempt instead of a clean host.
    """

    try:
        code, detail = _invoke_shutdown(_build_cancel_argv())
    except FileNotFoundError:
        code, detail = None, _tr("pcpower.error.exe_missing", path=_shutdown_exe())
    except subprocess.TimeoutExpired:
        code, detail = None, _tr(
            "pcpower.error.timeout",
            seconds=int(INVOKE_TIMEOUT_SECONDS),
            command=command,
        )
    except OSError as exc:
        code, detail = None, _tr(
            "pcpower.error.invoke_failed", command=command, code="n/a", detail=str(exc)
        )

    if code == 0:
        _remove_record()
        text = _tr(
            "pcpower.error.state_unrecorded_aborted",
            command=command,
            detail=str(error),
        )
        return text, {
            "ok": False,
            "error_code": "pc_power_state_unrecorded_aborted",
            "aborted": True,
            "request_outcome": "aborted",
            "message": text,
        }

    text = _tr(
        "pcpower.error.state_unrecorded_live",
        command=command,
        detail=str(error),
        abort=detail or str(code),
    )
    return text, {
        "ok": False,
        "error_code": "pc_power_state_unrecorded_live",
        "aborted": False,
        "request_outcome": "unknown",
        "message": text,
    }


def _schedule_with_host_lock(
    action: str,
    seconds: int,
    command: str,
    delivery_id: str,
) -> tuple[str, dict[str, Any]]:
    """Decide and schedule as one cross-process atomic step (runs in a thread)."""

    try:
        with _host_state_lock():
            now_mono = _mono_clock()
            live = _live_pending(now_mono)
            if live is not None:
                remaining = max(1, math.ceil(float(_remaining_seconds(live, now_mono) or 0.0)))
                text = _tr(
                    "pcpower.already_pending",
                    action=_action_label(str(live["action"])),
                    remaining=remaining,
                    when=str(live.get("effective_at") or ""),
                    command=_command_for(str(live["action"])),
                )
                return text, {
                    **_rejected("pc_power_already_scheduled", text),
                    "remaining_seconds": remaining,
                }

            claim = _unconfirmed_pending(now_mono)
            if claim is not None:
                # A previous attempt asked Windows and its outcome is unproven.
                # Scheduling again could put a second countdown on the host, so
                # this one waits until that attempt can no longer be running.
                text = _tr("pcpower.error.schedule_unconfirmed", command=command)
                return text, _rejected("pc_power_schedule_unconfirmed", text)

            claim = {
                "version": STATE_VERSION,
                "state": STATE_CLAIM,
                "boot_id": _boot_identity(),
                "action": action,
                "seconds": int(seconds),
                "claimed_mono": now_mono,
                "claimed_wall": _wall_clock(),
                "request_id": delivery_id,
                "worker_pid": os.getpid(),
            }
            try:
                # Proving the state file is writable *before* the OS is asked is
                # what keeps this from becoming a countdown HASHI cannot see.
                _write_record(claim)
            except OSError as exc:
                text = _tr(
                    "pcpower.error.state_unwritable",
                    command=command,
                    detail=str(exc),
                )
                return text, _rejected("pc_power_state_unwritable", text)

            # Windows is only asked once the write above returned, so the attempt
            # cannot be older than that instant.  Anchoring it before the write
            # would let a slow disk (a stalled volume, an AV scan) expire the
            # unresolved record *before* the countdown it covers could even
            # start - and the next command would lay a second one on the host.
            claim["claimed_mono"] = _mono_clock()
            claim["claimed_wall"] = _wall_clock()
            try:
                _write_record(claim)
            except OSError as exc:
                # Nothing has been asked of Windows yet, so this attempt cannot
                # be counting down: drop the marker and refuse honestly.
                _remove_record()
                text = _tr(
                    "pcpower.error.state_unwritable",
                    command=command,
                    detail=str(exc),
                )
                return text, _rejected("pc_power_state_unwritable", text)

            text, result, accepted = _schedule_on_host(action, seconds, command, delivery_id)
            if accepted is None:
                if result.get("request_outcome") == "unknown":
                    # Windows never answered, so it may have accepted the
                    # countdown.  The claim stays on disk: the next command is
                    # refused until this attempt can no longer be running,
                    # instead of laying a second countdown on the host.
                    return text, result
                # A definite refusal: drop the claim so the host does not look
                # busy because of this attempt.
                _remove_record()
                return text, result

            try:
                _write_record(accepted)
            except OSError as exc:
                # Windows took the request; only the accepted record failed.
                # Do not report "failed" over a live countdown.
                return _abort_unrecorded(command, exc)
            return text, result
    except _HostStateBusy:
        # Lock not ours: nothing was attempted, so nothing changed on the host.
        text = _tr("pcpower.error.host_busy", command=command)
        return text, _rejected("pc_power_host_busy", text)


async def _schedule(
    runtime: Any,
    update: Any,
    action: str,
    seconds: int,
    delivery_id: str,
) -> dict[str, Any]:
    command = _command_for(action)
    async with _lock():
        text, result = await asyncio.to_thread(
            _schedule_with_host_lock, action, seconds, command, delivery_id
        )
    # The lock is released before delivery: a slow Telegram send must never
    # hold a cancel out of its countdown window.
    await _reply(runtime, update, text, delivery_id)
    return result


def _cancel_on_host(
    pending: dict[str, Any],
    command: str,
) -> tuple[str, dict[str, Any]]:
    """Abort HASHI's own countdown; the caller already holds the host lock."""

    pending_action = str(pending.get("action") or "")
    try:
        code, detail = _invoke_shutdown(_build_cancel_argv())
    except FileNotFoundError:
        text = _tr("pcpower.error.exe_missing", path=_shutdown_exe())
        return text, _rejected("pc_power_shutdown_exe_missing", text)
    except subprocess.TimeoutExpired:
        text = _tr(
            "pcpower.error.timeout",
            seconds=int(INVOKE_TIMEOUT_SECONDS),
            command=command,
        )
        return text, _unknown("pc_power_outcome_unknown", text)
    except OSError as exc:
        text = _tr("pcpower.error.invoke_failed", command=command, code="n/a", detail=str(exc))
        return text, _rejected("pc_power_invoke_failed", text)

    if code == 0:
        _remove_record()
        text = _tr("pcpower.cancel.ok", action=_action_label(pending_action))
        return text, {
            "ok": True,
            "action": pending_action,
            "cancelled": True,
            "message": text,
        }

    if code == ERROR_SHUTDOWN_IN_PROGRESS or _nothing_in_progress_hint(detail):
        # Windows no longer has it either; forget the stale record and say so.
        _remove_record()
        text = _tr("pcpower.cancel.none")
        return text, {
            "ok": True,
            "action": pending_action,
            "cancelled": False,
            "message": text,
        }

    if code == ERROR_ACCESS_DENIED or _permission_hint(detail):
        text = _tr("pcpower.error.permission", command=command, detail=detail or str(code))
        return text, _rejected("pc_power_permission_required", text)

    text = _tr("pcpower.cancel.failed", detail=detail or str(code))
    return text, _rejected("pc_power_cancel_failed", text)


def _cancel_with_host_lock(action: str, command: str) -> tuple[str, dict[str, Any]]:
    """Cancel as one cross-process atomic step (runs in a thread)."""

    try:
        with _host_state_lock():
            now_mono = _mono_clock()
            live = _live_pending(now_mono)
            if live is None:
                claim = _unconfirmed_pending(now_mono)
                if claim is not None:
                    # HASHI asked Windows and never recorded the answer.  That
                    # is not proof of a countdown, so ``/a`` is not sent - it
                    # aborts whatever the machine is counting down, including
                    # someone else's.  Say exactly how uncertain this is.
                    text = _tr(
                        "pcpower.cancel.unconfirmed",
                        command=command,
                        age=_unconfirmed_age(claim, now_mono),
                    )
                    return text, {
                        "ok": False,
                        "error_code": "pc_power_state_unconfirmed",
                        "action": action,
                        "cancelled": False,
                        "request_outcome": "unknown",
                        "message": text,
                    }
                # Windows' ``/a`` aborts whatever countdown exists on the
                # machine, including one HASHI refused to schedule or never
                # created.  Without our own live record there is nothing we can
                # prove is ours, so we do not touch the system at all.
                text = _tr("pcpower.cancel.none")
                return text, {
                    "ok": True,
                    "action": action,
                    "cancelled": False,
                    "message": text,
                }
            return _cancel_on_host(live, command)
    except _HostStateBusy:
        text = _tr("pcpower.error.host_busy", command=command)
        return text, _rejected("pc_power_host_busy", text)


async def _cancel(
    runtime: Any,
    update: Any,
    action: str,
    delivery_id: str,
) -> dict[str, Any]:
    command = _command_for(action)
    async with _lock():
        text, result = await asyncio.to_thread(_cancel_with_host_lock, action, command)
    await _reply(runtime, update, text, delivery_id)
    return result


def _status_with_host_lock(action: str) -> tuple[str, dict[str, Any]]:
    """Read the shared countdown (runs in a thread, under the host lock)."""

    command = _command_for(action)
    claim: dict[str, Any] | None = None
    try:
        with _host_state_lock():
            now_mono = _mono_clock()
            pending = _live_pending(now_mono)
            if pending is None:
                claim = _unconfirmed_pending(now_mono)
    except _HostStateBusy:
        text = _tr("pcpower.error.host_busy", command=command)
        return text, _rejected("pc_power_host_busy", text)

    if pending is None:
        if claim is not None:
            text = _tr(
                "pcpower.status.unconfirmed",
                command=command,
                age=_unconfirmed_age(claim, now_mono),
                window=_unconfirmed_window(claim),
            )
            return text, {
                "ok": True,
                "pending": False,
                "confirmed": False,
                "request_outcome": "unknown",
                "message": text,
            }
        text = _tr("pcpower.status.idle")
        return text, {"ok": True, "pending": False, "message": text}
    remaining = max(1, math.ceil(float(_remaining_seconds(pending, now_mono) or 1.0)))
    text = _tr(
        "pcpower.status.pending",
        action=_action_label(str(pending["action"])),
        remaining=remaining,
        when=str(pending.get("effective_at") or ""),
        command=_command_for(str(pending["action"])),
    )
    return text, {
        "ok": True,
        "pending": True,
        "action": str(pending["action"]),
        "remaining_seconds": remaining,
        "message": text,
    }


async def _status(
    runtime: Any,
    update: Any,
    action: str,
    delivery_id: str,
) -> dict[str, Any]:
    async with _lock():
        text, result = await asyncio.to_thread(_status_with_host_lock, action)
    await _reply(runtime, update, text, delivery_id)
    return result


async def _refuse_arguments(
    runtime: Any,
    update: Any,
    command: str,
    delivery_id: str,
) -> dict[str, Any]:
    text = _tr(
        "pcpower.error.bad_arguments",
        command=command,
        min=MIN_BUFFER_SECONDS,
        max=MAX_BUFFER_SECONDS,
    )
    await _reply(runtime, update, text, delivery_id)
    return _rejected("pc_power_bad_arguments", text)


def _buffer_seconds(token: str) -> int | None:
    try:
        seconds = int(token)
    except (TypeError, ValueError):
        return None
    if MIN_BUFFER_SECONDS <= seconds <= MAX_BUFFER_SECONDS:
        return seconds
    return None


async def _handle(
    runtime: Any,
    update: Any,
    context: Any,
    action: str,
) -> dict[str, Any]:
    command = _command_for(action)
    delivery_id = _invocation_identity(update)
    raw_args = getattr(context, "args", None) or []
    args = [str(item).strip() for item in raw_args if str(item).strip()]

    if _platform() != "win32":
        text = _tr("pcpower.error.windows_only", command=command, platform=_platform())
        await _reply(runtime, update, text, delivery_id)
        return _rejected("pc_power_windows_only", text)

    if not _authorized(runtime, update):
        text = _tr("pcpower.error.unauthorized")
        await _reply(runtime, update, text, delivery_id)
        return _rejected("pc_power_unauthorized", text)

    # The whole argument list is validated first: a recognised first argument
    # followed by leftovers is still a bad command and must not reach the OS.
    if len(args) > 1:
        return await _refuse_arguments(runtime, update, command, delivery_id)

    if args:
        word = args[0].casefold()
        if word in CANCEL_WORDS:
            return await _cancel(runtime, update, action, delivery_id)
        if word in STATUS_WORDS:
            return await _status(runtime, update, action, delivery_id)
        seconds = _buffer_seconds(args[0])
        if seconds is None:
            return await _refuse_arguments(runtime, update, command, delivery_id)
    else:
        seconds = DEFAULT_BUFFER_SECONDS

    return await _schedule(runtime, update, action, seconds, delivery_id)


async def pcreboot_command(runtime: Any, update: Any, context: Any) -> dict[str, Any]:
    return await _handle(runtime, update, context, ACTION_REBOOT)


async def pcshutdown_command(runtime: Any, update: Any, context: Any) -> dict[str, Any]:
    return await _handle(runtime, update, context, ACTION_SHUTDOWN)


COMMANDS = [
    RuntimeCommand(
        name="pcreboot",
        description="Restart this PC (not the HASHI service)",
        callback=pcreboot_command,
        scope="global",
        panel_category="host",
    ),
    RuntimeCommand(
        name="pcshutdown",
        description="Shut down this PC (not the HASHI service)",
        callback=pcshutdown_command,
        scope="global",
        panel_category="host",
    ),
]
# HASHI-Fingerprint: hfp_b13662bc64444c39bfdc1d22796069cc
