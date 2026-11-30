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
* The live countdown is a property of the host, not of one Agent: the record
  lives outside any single Agent runtime, so a cancel issued from another
  Agent of the same instance still refers to the same countdown.  Windows'
  ``/a`` aborts whatever shut down the machine last, so HASHI only sends it
  when its own record proves the countdown it is cancelling is HASHI's.
* The whole argument list is validated before anything is scheduled: zero
  arguments (default buffer) or exactly one recognised argument, never a
  valid first argument followed by leftovers.
* Failures carry the real reason (Windows exit code plus its own message).  An
  unknown outcome is reported as unknown, never as done.
* State and OS calls happen under one lock; receipts are delivered after it is
  released, so a slow Telegram send can never delay a cancel out of its window.
"""

from __future__ import annotations

import asyncio
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from orchestrator import ui_language
from orchestrator.command_registry import RuntimeCommand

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

# One host, one countdown: every Agent of this instance shares this record, so a
# cancel from any of them refers to the same scheduled action.
_HOST_STATE: dict[str, Any] = {}
_HOST_LOCK: asyncio.Lock | None = None


def _platform() -> str:
    """The host platform, isolated so a test can stand in for another OS."""

    return sys.platform


def _monotonic() -> float:
    return time.monotonic()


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


def _pending() -> dict[str, Any] | None:
    pending = _HOST_STATE.get("pending")
    return pending if isinstance(pending, dict) else None


def _set_pending(record: dict[str, Any]) -> None:
    _HOST_STATE["pending"] = record


def _clear_pending() -> None:
    _HOST_STATE.pop("pending", None)


def _reset_host_state() -> None:
    """Drop the host record; tests use it so one case cannot leak into another."""

    global _HOST_LOCK
    _HOST_STATE.clear()
    if _HOST_LOCK is not None and not _HOST_LOCK.locked():
        # A lock is bound to the loop that first made it wait; tests run one
        # loop per case, so an idle lock is released with the record.
        _HOST_LOCK = None


def _live_pending(now: float) -> dict[str, Any] | None:
    pending = _pending()
    if pending and float(pending.get("deadline", 0.0)) > now:
        return pending
    if pending:
        # The countdown we recorded has already elapsed; it is not ours any more.
        _clear_pending()
    return None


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


async def _schedule_on_host(
    action: str,
    seconds: int,
    command: str,
    now: float,
    delivery_id: str,
) -> tuple[str, dict[str, Any]]:
    """Schedule the OS countdown; the caller already holds the host lock."""

    when = (datetime.now().astimezone() + timedelta(seconds=seconds)).strftime("%H:%M:%S")
    argv = _build_argv(action, seconds)
    try:
        code, detail = await asyncio.to_thread(_invoke_shutdown, argv)
    except FileNotFoundError:
        text = _tr("pcpower.error.exe_missing", path=argv[0])
        return text, _rejected("pc_power_shutdown_exe_missing", text)
    except subprocess.TimeoutExpired:
        text = _tr(
            "pcpower.error.timeout",
            seconds=int(INVOKE_TIMEOUT_SECONDS),
            command=command,
        )
        return text, _rejected("pc_power_outcome_unknown", text)
    except OSError as exc:
        text = _tr("pcpower.error.invoke_failed", command=command, code="n/a", detail=str(exc))
        return text, _rejected("pc_power_invoke_failed", text)

    if code == 0:
        _set_pending(
            {
                "action": action,
                "seconds": int(seconds),
                "deadline": now + float(seconds),
                "effective_at": when,
                "request_id": delivery_id,
            }
        )
        ack_key = "pcpower.reboot.ack" if action == ACTION_REBOOT else "pcpower.shutdown.ack"
        text = _tr(ack_key, seconds=int(seconds), when=when, command=command)
        return text, {
            "ok": True,
            "action": action,
            "command": command,
            "seconds": int(seconds),
            "effective_at": when,
            "cancel_command": f"/{command} cancel",
            "message": text,
        }

    if code == ERROR_SHUTDOWN_IS_SCHEDULED or _already_scheduled_hint(detail):
        text = _tr("pcpower.error.external_scheduled", detail=detail or str(code))
        return text, _rejected("pc_power_already_scheduled_externally", text)

    if code == ERROR_ACCESS_DENIED or _permission_hint(detail):
        text = _tr("pcpower.error.permission", command=command, detail=detail or str(code))
        return text, _rejected("pc_power_permission_required", text)

    text = _tr("pcpower.error.invoke_failed", command=command, code=code, detail=detail or "")
    return text, _rejected("pc_power_failed", text)


async def _schedule(
    runtime: Any,
    update: Any,
    action: str,
    seconds: int,
    delivery_id: str,
) -> dict[str, Any]:
    command = _command_for(action)
    async with _lock():
        now = _monotonic()
        live = _live_pending(now)
        if live is not None:
            remaining = max(1, math.ceil(float(live["deadline"]) - now))
            text = _tr(
                "pcpower.already_pending",
                action=_action_label(str(live["action"])),
                remaining=remaining,
                when=str(live.get("effective_at") or ""),
                command=_command_for(str(live["action"])),
            )
            result = {
                **_rejected("pc_power_already_scheduled", text),
                "remaining_seconds": remaining,
            }
        else:
            text, result = await _schedule_on_host(action, seconds, command, now, delivery_id)
    # The lock is released before delivery: a slow Telegram send must never
    # hold a cancel out of its countdown window.
    await _reply(runtime, update, text, delivery_id)
    return result


async def _cancel_on_host(
    pending: dict[str, Any],
    command: str,
) -> tuple[str, dict[str, Any]]:
    """Abort HASHI's own countdown; the caller already holds the host lock."""

    pending_action = str(pending.get("action") or "")
    try:
        code, detail = await asyncio.to_thread(_invoke_shutdown, _build_cancel_argv())
    except FileNotFoundError:
        text = _tr("pcpower.error.exe_missing", path=_shutdown_exe())
        return text, _rejected("pc_power_shutdown_exe_missing", text)
    except subprocess.TimeoutExpired:
        text = _tr(
            "pcpower.error.timeout",
            seconds=int(INVOKE_TIMEOUT_SECONDS),
            command=command,
        )
        return text, _rejected("pc_power_outcome_unknown", text)
    except OSError as exc:
        text = _tr("pcpower.error.invoke_failed", command=command, code="n/a", detail=str(exc))
        return text, _rejected("pc_power_invoke_failed", text)

    if code == 0:
        _clear_pending()
        text = _tr("pcpower.cancel.ok", action=_action_label(pending_action))
        return text, {
            "ok": True,
            "action": pending_action,
            "cancelled": True,
            "message": text,
        }

    if code == ERROR_SHUTDOWN_IN_PROGRESS or _nothing_in_progress_hint(detail):
        # Windows no longer has it either; forget the stale record and say so.
        _clear_pending()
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


async def _cancel(
    runtime: Any,
    update: Any,
    action: str,
    delivery_id: str,
) -> dict[str, Any]:
    command = _command_for(action)
    async with _lock():
        live = _live_pending(_monotonic())
        if live is None:
            # Windows' ``/a`` aborts whatever countdown exists on the machine,
            # including one HASHI refused to schedule or never created.  Without
            # our own live record there is nothing we can prove is ours, so we
            # do not touch the system at all.
            text = _tr("pcpower.cancel.none")
            result = {
                "ok": True,
                "action": action,
                "cancelled": False,
                "message": text,
            }
        else:
            text, result = await _cancel_on_host(live, command)
    await _reply(runtime, update, text, delivery_id)
    return result


async def _status(
    runtime: Any,
    update: Any,
    action: str,
    delivery_id: str,
) -> dict[str, Any]:
    now = _monotonic()
    async with _lock():
        pending = _live_pending(now)
        if pending is None:
            text = _tr("pcpower.status.idle")
            result: dict[str, Any] = {"ok": True, "pending": False, "message": text}
        else:
            remaining = max(1, math.ceil(float(pending["deadline"]) - now))
            text = _tr(
                "pcpower.status.pending",
                action=_action_label(str(pending["action"])),
                remaining=remaining,
                when=str(pending.get("effective_at") or ""),
                command=_command_for(str(pending["action"])),
            )
            result = {
                "ok": True,
                "pending": True,
                "action": str(pending["action"]),
                "remaining_seconds": remaining,
                "message": text,
            }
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
