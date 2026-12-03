"""``/autoupdate`` - name a daily window in which HASHI may upgrade itself.

Three usages, nothing else:

* ``/autoupdate 0010 0530`` or ``/autoupdate 02:00 05:00`` - set the window
  (local wall clock, may cross midnight: ``2330 0130``); one ``03:30-05:00``
  token is accepted too.
* ``/autoupdate`` - show the window, the timezone, when it may next run, what
  happened last time, and one-click buttons for the common windows.
* ``/autoupdate off`` - stop it.

The command only reads and writes the instance ledger; the decisions, the idle
estimate and the upgrade itself live in :mod:`orchestrator.autoupdate_window`
and run in the Core, so they belong to the instance rather than to one Agent's
Worker.

Design notes:

* Instance-wide only, and owner-only: the same gate ``/hashideploy`` uses.  A
  schedule that upgrades the whole instance is not an Agent-local setting.
* Every receipt states what was set (window, timezone, next run) and the
  boundary rule that was applied, because "inside the window" has to mean the
  same thing to the person who typed it, to the ledger and to the tests.
* Nothing here claims a result: ``/autoupdate`` reports the recorded outcome,
  including "not executed and why", and never turns an unknown into a success.
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from orchestrator import autoupdate_window as window
from orchestrator import ui_language
from orchestrator.command_registry import RuntimeCallback, RuntimeCommand
from orchestrator.command_ui import card_title, selected_label
from orchestrator.timezone_policy import (
    UTC_TIMEZONE_NAME,
    canonical_timezone_name,
    format_epoch,
    timezone_for_name,
)

_SKIP_REASON_KEYS = {
    window.SKIP_AGENTS_BUSY: "autoupdate.skip.agents_busy",
    window.SKIP_NO_IDLE_WINDOW: "autoupdate.skip.no_idle_window",
    "scheduler_unavailable": "autoupdate.skip.scheduler_unavailable",
}

_RESULT_KEYS = {
    window.STATUS_COMPLETED: "autoupdate.result.completed",
    window.STATUS_REBOOT_PENDING: "autoupdate.result.reboot_pending",
    window.STATUS_REBOOT_UNCONFIRMED: "autoupdate.result.reboot_unconfirmed",
    window.STATUS_UP_TO_DATE: "autoupdate.result.up_to_date",
    window.STATUS_REFUSED_CORE: "autoupdate.result.refused_core_version",
    window.STATUS_DEPLOY_FAILED: "autoupdate.result.deploy_failed",
    window.STATUS_REBOOT_FAILED: "autoupdate.result.reboot_failed",
    window.STATUS_SKIPPED: "autoupdate.result.skipped",
    window.STATUS_RUNNING: "autoupdate.result.running",
}

#: The one list of one-tap windows, owned by the ledger module so the Telegram
#: keyboard and the Workbench panel read the same times instead of copying them.
PRESET_WINDOWS = window.PRESET_WINDOWS


def _tr(key: str, **values: Any) -> str:
    return ui_language.tr(key, **values)


def _locale(runtime: Any, update: Any) -> str | None:
    try:
        return ui_language.preferred_locale(runtime, update)
    except Exception:  # pragma: no cover - a locale lookup must not block
        return None


def _authorized(runtime: Any, update: Any) -> bool:
    checker = getattr(runtime, "_is_authorized_user", None)
    if not callable(checker):
        return True
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    try:
        return bool(checker(user_id))
    except Exception:  # pragma: no cover - a broken policy must fail closed
        return False


async def _reply(
    runtime: Any, update: Any, text: str, *, reply_markup: Any = None
) -> None:
    if reply_markup is None:
        await runtime._reply_text(update, text, parse_mode="HTML")
        return
    await runtime._reply_text(update, text, parse_mode="HTML", reply_markup=reply_markup)


def _instance_timezone(runtime: Any) -> str:
    config = getattr(runtime, "global_config", None)
    raw = getattr(config, "timezone", None)
    return canonical_timezone_name(raw or UTC_TIMEZONE_NAME)


def _bridge_home(runtime: Any) -> str:
    return str(getattr(getattr(runtime, "global_config", None), "bridge_home", "") or "")


def _short(commit: Any) -> str:
    text = str(commit or "")
    return escape(text[:12]) if text else "—"


def _next_run_text(start: int, timezone_name: str, *, now: float | None = None) -> str:
    instant = datetime.now().timestamp() if now is None else float(now)
    upcoming = window.next_window_start_epoch(start, instant, timezone_name)
    return format_epoch(upcoming, timezone_name=timezone_name, timespec="minutes")


def _result_line(record: dict[str, Any], timezone_name: str) -> str:
    status = str(record.get("status") or "")
    template = _RESULT_KEYS.get(status)
    if template is None:
        if not record:
            return _tr("autoupdate.result.none")
        return _tr(
            "autoupdate.result.unknown_status",
            status=escape(status or "—"),
            reason=escape(str(record.get("reason") or "—")),
        )
    values = {
        "from": _short(record.get("from_commit")),
        "to": _short(record.get("to_commit")),
        "running": _short(record.get("running_commit")),
        "reason": escape(str(record.get("reason") or "—")),
        "paths": escape(", ".join(str(item) for item in record.get("core_paths") or [])),
        "count": escape(str(record.get("core_path_count") or "")),
    }
    if status == window.STATUS_UP_TO_DATE and record.get("running_unconfirmed"):
        # The checkout is current; the running version is not known.  Saying
        # "already on the latest source" without that caveat would overstate it.
        template = "autoupdate.result.up_to_date_unconfirmed"
    if status == window.STATUS_SKIPPED:
        values["reason"] = _tr(
            _SKIP_REASON_KEYS.get(str(record.get("reason") or ""), "autoupdate.skip.other")
        )
    line = _tr(template, **values)
    stamp = record.get("at")
    if isinstance(stamp, str) and stamp:
        try:
            moment = datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            moment = None
        if moment is not None:
            line += " · " + format_epoch(
                moment, timezone_name=timezone_name, timespec="minutes"
            )
    return line


def _reboot_progress_line(home: str, last_run: dict[str, Any]) -> str:
    """The live phase of the reboot this upgrade is waiting for."""

    if str(last_run.get("status") or "") != window.STATUS_REBOOT_PENDING:
        return ""
    receipt = window.reboot_receipt(
        home,
        operation_id=str(last_run.get("operation_id") or ""),
        request_key=str(last_run.get("request_key") or ""),
    )
    phase = ""
    if receipt is not None:
        phase = str(receipt.get("phase") or receipt.get("status") or "")
    return _tr("autoupdate.status.reboot_phase", phase=escape(phase or "—"))


def _status_text(
    settings: dict[str, Any], timezone_name: str, *, reboot_line: str = ""
) -> str:
    """The status card, always followed by how to set or clear a window."""

    return "\n\n".join(
        part
        for part in (
            _status_body(settings, timezone_name, reboot_line=reboot_line),
            _tr("autoupdate.usage.line"),
        )
        if part
    )


def _status_body(
    settings: dict[str, Any], timezone_name: str, *, reboot_line: str = ""
) -> str:
    if not settings["enabled"]:
        start = settings.get("start")
        text = card_title("⏸️", _tr("autoupdate.status.disabled"))
        if start is not None:
            text += "\n" + _tr(
                "autoupdate.status.kept_window",
                window_start=settings.get("start_text") or "",
                window_end=settings.get("end_text") or "",
                timezone=escape(timezone_name),
            )
        # Turning the window off does not erase what already happened: the
        # last result (and the reboot it is still waiting for) stays visible in
        # both views, not only while the window is enabled.
        last_run = dict(settings.get("last_run") or {})
        if last_run:
            text += "\n\n" + _tr(
                "autoupdate.status.last",
                result=_result_line(last_run, timezone_name),
            )
        if reboot_line:
            text += "\n" + reboot_line
        return text
    start = int(settings["start"])
    lines = [
        card_title("🕒", _tr("autoupdate.status.enabled")),
        _tr(
            "autoupdate.status.window",
            window_start=settings.get("start_text") or "",
            window_end=settings.get("end_text") or "",
            timezone=escape(timezone_name),
        ),
        _tr("autoupdate.boundary"),
        _tr("autoupdate.status.next", next=_next_run_text(start, timezone_name)),
    ]
    pending = settings.get("pending") or {}
    if pending.get("reason"):
        lines.append(
            _tr(
                "autoupdate.status.waiting",
                reason=_tr(
                    _SKIP_REASON_KEYS.get(str(pending.get("reason") or ""), "autoupdate.skip.other")
                ),
            )
        )
    lines.append("")
    lines.append(
        _tr(
            "autoupdate.status.last",
            result=_result_line(dict(settings.get("last_run") or {}), timezone_name),
        )
    )
    if reboot_line:
        lines.append(reboot_line)
    return "\n".join(lines)


def _clock(minute: int) -> str:
    text = window.format_hhmm(minute)
    return f"{text[:2]}:{text[2:]}"


def _preset_keyboard(settings: dict[str, Any]) -> InlineKeyboardMarkup:
    """One tap per common window (the saved one ticked), plus refresh and off."""

    current = (
        (settings.get("start"), settings.get("end")) if settings.get("enabled") else None
    )
    rows = [
        [
            InlineKeyboardButton(
                selected_label(f"{_clock(start)}–{_clock(end)}", current == (start, end)),
                callback_data=f"autoupdate:set:{start}:{end}",
            )
        ]
        for _name, start, end in PRESET_WINDOWS
    ]
    rows.append(
        [
            InlineKeyboardButton(
                _tr("autoupdate.button.status"), callback_data="autoupdate:status"
            ),
            InlineKeyboardButton(_tr("autoupdate.button.off"), callback_data="autoupdate:off"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _status_card(runtime: Any) -> tuple[dict[str, Any], str, InlineKeyboardMarkup] | None:
    """The status card and its buttons, or ``None`` when the state is unreadable."""

    home = _bridge_home(runtime)
    if not home:
        return None
    timezone_name = _instance_timezone(runtime)
    settings = window.read_settings(window.state_path(home))
    reboot_line = _reboot_progress_line(home, dict(settings.get("last_run") or {}))
    text = _status_text(settings, timezone_name, reboot_line=reboot_line)
    return settings, text, _preset_keyboard(settings)


async def _show_status(runtime: Any, update: Any) -> dict[str, Any]:
    card = _status_card(runtime)
    if card is None:
        await _reply(runtime, update, _tr("autoupdate.error.state_unavailable"))
        return {"ok": False, "error_code": "autoupdate_state_unavailable"}
    settings, text, keyboard = card
    await _reply(runtime, update, text, reply_markup=keyboard)
    return {"ok": True, "enabled": settings["enabled"], "message": settings}


async def _set_window(
    runtime: Any,
    update: Any,
    start: int,
    end: int,
) -> dict[str, Any]:
    home = _bridge_home(runtime)
    if not home:
        await _reply(runtime, update, _tr("autoupdate.error.state_unavailable"))
        return {"ok": False, "error_code": "autoupdate_state_unavailable"}
    timezone_name = _instance_timezone(runtime)
    actor = str(getattr(getattr(update, "effective_user", None), "id", "") or "")
    try:
        window.configure(
            window.state_path(home),
            start=start,
            end=end,
            timezone_name=timezone_name,
            actor=actor,
        )
    except Exception as exc:
        await _reply(
            runtime, update, _tr("autoupdate.error.save_failed", detail=escape(str(exc)))
        )
        return {"ok": False, "error_code": "autoupdate_save_failed"}
    text = "\n".join(
        [
            card_title("✅", _tr("autoupdate.set.title")),
            _tr(
                "autoupdate.status.window",
                window_start=window.format_hhmm(start),
                window_end=window.format_hhmm(end),
                timezone=escape(timezone_name),
            ),
            _tr("autoupdate.boundary"),
            _tr("autoupdate.status.next", next=_next_run_text(start, timezone_name)),
            "",
            _tr("autoupdate.set.next_step"),
        ]
    )
    await _reply(runtime, update, text)
    return {"ok": True, "message": text}


async def _turn_off(runtime: Any, update: Any) -> dict[str, Any]:
    home = _bridge_home(runtime)
    if not home:
        await _reply(runtime, update, _tr("autoupdate.error.state_unavailable"))
        return {"ok": False, "error_code": "autoupdate_state_unavailable"}
    actor = str(getattr(getattr(update, "effective_user", None), "id", "") or "")
    try:
        window.disable(window.state_path(home), actor=actor)
    except Exception as exc:
        await _reply(
            runtime, update, _tr("autoupdate.error.save_failed", detail=escape(str(exc)))
        )
        return {"ok": False, "error_code": "autoupdate_save_failed"}
    await _reply(runtime, update, card_title("⏸️", _tr("autoupdate.off")))
    return {"ok": True, "enabled": False}


_RANGE_SEPARATORS = ("–", "—", "-", "~")


def _expand_window_args(args: list[str]) -> list[str]:
    """Accept ``03:30-05:00`` as one token, not only as two arguments."""

    if len(args) != 1:
        return args
    for separator in _RANGE_SEPARATORS:
        if separator in args[0]:
            left, _, right = args[0].partition(separator)
            return [left.strip(), right.strip()]
    return args


async def autoupdate_command(runtime: Any, update: Any, context: Any) -> dict[str, Any]:
    if not _authorized(runtime, update):
        await _reply(runtime, update, _tr("autoupdate.denied"))
        return {"ok": False, "error_code": "autoupdate_denied"}

    raw_args = getattr(context, "args", None) or []
    args = [str(item).strip() for item in raw_args if str(item).strip()]
    lowered = [item.casefold() for item in args]

    if not args:
        return await _show_status(runtime, update)
    if lowered in (["off"], ["disable"], ["stop"]):
        return await _turn_off(runtime, update)
    window_args = _expand_window_args(args)
    if len(window_args) == 2:
        start = window.parse_hhmm(window_args[0])
        end = window.parse_hhmm(window_args[1])
        if start is None or end is None:
            await _reply(
                runtime,
                update,
                _tr("autoupdate.error.bad_time", value=escape(" ".join(window_args))),
            )
            return {"ok": False, "error_code": "autoupdate_bad_time"}
        if start == end:
            await _reply(
                runtime,
                update,
                _tr("autoupdate.error.same_time", value=window.format_hhmm(start)),
            )
            return {"ok": False, "error_code": "autoupdate_same_time"}
        return await _set_window(runtime, update, start, end)

    await _reply(runtime, update, _tr("autoupdate.usage"))
    return {"ok": False, "error_code": "autoupdate_usage"}


async def autoupdate_callback(runtime: Any, update: Any, context: Any) -> None:
    """Buttons under the card: apply a preset, turn it off, or just redraw."""

    query = getattr(update, "callback_query", None)
    if query is None:
        return
    if not _authorized(runtime, update):
        await query.answer(_tr("autoupdate.denied"), show_alert=True)
        return
    parts = str(getattr(query, "data", "") or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    home = _bridge_home(runtime)
    if not home:
        await query.answer(_tr("autoupdate.error.state_unavailable"), show_alert=True)
        return
    actor = str(getattr(getattr(update, "effective_user", None), "id", "") or "")
    try:
        if action == "set" and len(parts) == 4:
            window.configure(
                window.state_path(home),
                start=int(parts[2]),
                end=int(parts[3]),
                timezone_name=_instance_timezone(runtime),
                actor=actor,
            )
        elif action == "off":
            window.disable(window.state_path(home), actor=actor)
    except Exception as exc:
        # A button that could not be applied says so instead of redrawing as
        # if the ledger had changed.
        await query.answer(
            _tr("autoupdate.error.save_failed", detail=escape(str(exc))), show_alert=True
        )
        return
    card = _status_card(runtime)
    await query.answer()
    if card is None:  # pragma: no cover - the home check above already passed
        return
    _settings, text, keyboard = card
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    except BadRequest as exc:
        # Pressing refresh on an unchanged card asks Telegram to write the text
        # it already holds; that is the card the press wanted, not a failure.
        if "message is not modified" not in str(exc).casefold():
            raise


COMMANDS = [
    RuntimeCommand(
        name="autoupdate",
        description="Schedule one automatic upgrade inside a daily window",
        callback=autoupdate_command,
    ),
]
CALLBACKS = [
    RuntimeCallback(
        pattern=r"^autoupdate:(?:set:\d{1,4}:\d{1,4}|off|status)$",
        callback=autoupdate_callback,
    ),
]
# HASHI-Fingerprint: hfp_361737950ded435abb0531fb9f673a32
