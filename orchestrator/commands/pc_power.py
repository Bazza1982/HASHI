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
* Failures carry the real reason (Windows exit code plus its own message).  An
  unknown outcome is reported as unknown, never as done.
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

_STATE_ATTR = "_hashi_pc_power_state"
_LOCK_ATTR = "_hashi_pc_power_lock"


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


def _state(runtime: Any) -> dict[str, Any]:
    state = getattr(runtime, _STATE_ATTR, None)
    if not isinstance(state, dict):
        state = {}
        setattr(runtime, _STATE_ATTR, state)
    return state


def _lock(runtime: Any) -> asyncio.Lock:
    lock = getattr(runtime, _LOCK_ATTR, None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        setattr(runtime, _LOCK_ATTR, lock)
    return lock


def _pending(runtime: Any) -> dict[str, Any] | None:
    pending = _state(runtime).get("pending")
    return pending if isinstance(pending, dict) else None


def _clear_pending(runtime: Any) -> None:
    _state(runtime).pop("pending", None)


def _command_for(action: str) -> str:
    return "pcreboot" if action == ACTION_REBOOT else "pcshutdown"


def _action_label(action: str) -> str:
    if action == ACTION_REBOOT:
        return ui_language.tr("pcpower.action.reboot")
    return ui_language.tr("pcpower.action.shutdown")


def _tr(key: str, **values: Any) -> str:
    return ui_language.tr(key, **values)


async def _reply(runtime: Any, update: Any, text: str) -> None:
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is not None and hasattr(runtime, "send_long_message"):
        await runtime.send_long_message(
            chat_id, text, request_id="pc-power-command", purpose="command"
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


async def _schedule(
    runtime: Any,
    update: Any,
    action: str,
    seconds: int,
) -> dict[str, Any]:
    command = _command_for(action)
    now = _monotonic()
    async with _lock(runtime):
        pending = _pending(runtime)
        if pending and float(pending.get("deadline", 0.0)) > now:
            remaining = max(1, math.ceil(float(pending["deadline"]) - now))
            text = _tr(
                "pcpower.already_pending",
                action=_action_label(str(pending["action"])),
                remaining=remaining,
                when=str(pending.get("effective_at") or ""),
                command=_command_for(str(pending["action"])),
            )
            await _reply(runtime, update, text)
            return {
                **_rejected("pc_power_already_scheduled", text),
                "remaining_seconds": remaining,
            }
        if pending:
            # The countdown we recorded has already elapsed; it is not ours any
            # more and must not block a fresh, explicit request.
            _clear_pending(runtime)

        when = (datetime.now().astimezone() + timedelta(seconds=seconds)).strftime("%H:%M:%S")
        argv = _build_argv(action, seconds)
        try:
            code, detail = await asyncio.to_thread(_invoke_shutdown, argv)
        except FileNotFoundError:
            text = _tr("pcpower.error.exe_missing", path=argv[0])
            await _reply(runtime, update, text)
            return _rejected("pc_power_shutdown_exe_missing", text)
        except subprocess.TimeoutExpired:
            text = _tr(
                "pcpower.error.timeout",
                seconds=int(INVOKE_TIMEOUT_SECONDS),
                command=command,
            )
            await _reply(runtime, update, text)
            return _rejected("pc_power_outcome_unknown", text)
        except OSError as exc:
            text = _tr("pcpower.error.invoke_failed", command=command, code="n/a", detail=str(exc))
            await _reply(runtime, update, text)
            return _rejected("pc_power_invoke_failed", text)

        if code == 0:
            _state(runtime)["pending"] = {
                "action": action,
                "seconds": int(seconds),
                "deadline": now + float(seconds),
                "effective_at": when,
            }
            ack_key = "pcpower.reboot.ack" if action == ACTION_REBOOT else "pcpower.shutdown.ack"
            text = _tr(ack_key, seconds=int(seconds), when=when, command=command)
            await _reply(runtime, update, text)
            return {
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
            await _reply(runtime, update, text)
            return _rejected("pc_power_already_scheduled_externally", text)

        if code == ERROR_ACCESS_DENIED or _permission_hint(detail):
            text = _tr("pcpower.error.permission", command=command, detail=detail or str(code))
            await _reply(runtime, update, text)
            return _rejected("pc_power_permission_required", text)

        text = _tr("pcpower.error.invoke_failed", command=command, code=code, detail=detail or "")
        await _reply(runtime, update, text)
        return _rejected("pc_power_failed", text)


async def _cancel(runtime: Any, update: Any, action: str) -> dict[str, Any]:
    command = _command_for(action)
    async with _lock(runtime):
        pending = _pending(runtime)
        pending_action = str(pending["action"]) if pending else action
        try:
            code, detail = await asyncio.to_thread(_invoke_shutdown, _build_cancel_argv())
        except FileNotFoundError:
            text = _tr("pcpower.error.exe_missing", path=_shutdown_exe())
            await _reply(runtime, update, text)
            return _rejected("pc_power_shutdown_exe_missing", text)
        except subprocess.TimeoutExpired:
            text = _tr(
                "pcpower.error.timeout",
                seconds=int(INVOKE_TIMEOUT_SECONDS),
                command=command,
            )
            await _reply(runtime, update, text)
            return _rejected("pc_power_outcome_unknown", text)
        except OSError as exc:
            text = _tr("pcpower.error.invoke_failed", command=command, code="n/a", detail=str(exc))
            await _reply(runtime, update, text)
            return _rejected("pc_power_invoke_failed", text)

        if code == 0:
            _clear_pending(runtime)
            text = _tr("pcpower.cancel.ok", action=_action_label(pending_action))
            await _reply(runtime, update, text)
            return {
                "ok": True,
                "action": pending_action,
                "cancelled": True,
                "message": text,
            }

        if code == ERROR_SHUTDOWN_IN_PROGRESS or _nothing_in_progress_hint(detail):
            _clear_pending(runtime)
            text = _tr("pcpower.cancel.none")
            await _reply(runtime, update, text)
            return {
                "ok": True,
                "action": pending_action,
                "cancelled": False,
                "message": text,
            }

        if code == ERROR_ACCESS_DENIED or _permission_hint(detail):
            text = _tr("pcpower.error.permission", command=command, detail=detail or str(code))
            await _reply(runtime, update, text)
            return _rejected("pc_power_permission_required", text)

        text = _tr("pcpower.cancel.failed", detail=detail or str(code))
        await _reply(runtime, update, text)
        return _rejected("pc_power_cancel_failed", text)


async def _status(runtime: Any, update: Any, action: str) -> dict[str, Any]:
    command = _command_for(action)
    now = _monotonic()
    pending = _pending(runtime)
    if not pending or float(pending.get("deadline", 0.0)) <= now:
        if pending:
            _clear_pending(runtime)
        text = _tr("pcpower.status.idle")
        await _reply(runtime, update, text)
        return {"ok": True, "pending": False, "message": text}
    remaining = max(1, math.ceil(float(pending["deadline"]) - now))
    text = _tr(
        "pcpower.status.pending",
        action=_action_label(str(pending["action"])),
        remaining=remaining,
        when=str(pending.get("effective_at") or ""),
        command=_command_for(str(pending["action"])),
    )
    await _reply(runtime, update, text)
    return {
        "ok": True,
        "pending": True,
        "action": str(pending["action"]),
        "remaining_seconds": remaining,
        "message": text,
    }


async def _handle(
    runtime: Any,
    update: Any,
    context: Any,
    action: str,
) -> dict[str, Any]:
    command = _command_for(action)
    raw_args = getattr(context, "args", None) or []
    args = [str(item).strip() for item in raw_args if str(item).strip()]

    if _platform() != "win32":
        text = _tr("pcpower.error.windows_only", command=command, platform=_platform())
        await _reply(runtime, update, text)
        return _rejected("pc_power_windows_only", text)

    if not _authorized(runtime, update):
        text = _tr("pcpower.error.unauthorized")
        await _reply(runtime, update, text)
        return _rejected("pc_power_unauthorized", text)

    if args and args[0].casefold() in CANCEL_WORDS:
        return await _cancel(runtime, update, action)

    if args and args[0].casefold() in STATUS_WORDS:
        return await _status(runtime, update, action)

    seconds = DEFAULT_BUFFER_SECONDS
    if args:
        try:
            seconds = int(args[0])
        except (TypeError, ValueError):
            seconds = -1
        if not MIN_BUFFER_SECONDS <= seconds <= MAX_BUFFER_SECONDS:
            text = _tr(
                "pcpower.error.bad_arguments",
                command=command,
                min=MIN_BUFFER_SECONDS,
                max=MAX_BUFFER_SECONDS,
            )
            await _reply(runtime, update, text)
            return _rejected("pc_power_bad_arguments", text)

    return await _schedule(runtime, update, action, seconds)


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
