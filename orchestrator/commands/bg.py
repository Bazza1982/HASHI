from __future__ import annotations

import html
import inspect
from datetime import datetime, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from orchestrator.background_jobs import NONTERMINAL_STATES, TERMINAL_STATES
from orchestrator.background_job_policy import USER_BACKGROUND_JOB_REQUEST_SOURCE
from orchestrator.command_ui import card_title
from orchestrator.command_registry import RuntimeCallback, RuntimeCommand
from orchestrator import runtime_session, ui_language


RESERVED_SUBCOMMANDS = {"run", "status", "tail", "cancel", "list", "ls", "help", "-h", "--help"}

# The board is a dashboard, not an archive: show what is running now (bounded so
# a runaway loop of jobs cannot flood one message) and the few that just ended.
VISIBLE_RUNNING_LIMIT = 20
VISIBLE_FINISHED_LIMIT = 5

def _usage() -> str:
    return ui_language.tr("bg.usage")

BG_INSTRUCTION = """This request was sent with /bg, meaning the user explicitly authorized background-safe handling for this request only.

Keep the user's task text exact. If you need to run long OS/process work, use HASHI BackgroundJobManager rather than blocking the chat on a foreground shell command. When tool calls are available, start work with background_job_start and inspect it with background_job_status, background_job_tail, background_job_cancel, or background_job_list. If tool calls are not available but the local Workbench API is reachable, use its live background-job endpoints instead: POST /api/background-jobs, GET /api/background-jobs/{job_id}, GET /api/background-jobs/{job_id}/tail, or POST /api/background-jobs/{job_id}/cancel. Do not create a temporary standalone BackgroundJobManager just to simulate success. Start managed background jobs with success/failure notification and agent completion/failure event routing enabled when possible. Report the job id, current state, where logs can be tailed, and how the user can follow up with /bg status, /bg tail, or /bg cancel. When a later background-job-event is delivered, inspect the job status/logs and decide whether to summarize, continue the workflow, ask for confirmation, or report failure; do not restart the same job unless explicitly requested. If no long OS process is needed, proceed normally but keep the response concise and explain that no managed background job was required."""


def _is_authorized(runtime: Any, update: Any) -> bool:
    checker = getattr(runtime, "_is_authorized_user", None)
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if callable(checker):
        return bool(checker(user_id))
    global_config = getattr(runtime, "global_config", None)
    authorized_id = getattr(global_config, "authorized_id", None)
    return authorized_id is None or user_id == authorized_id


async def _send(runtime: Any, update: Any, text: str, **kwargs) -> None:
    if hasattr(runtime, "_reply_text"):
        await runtime._reply_text(update, text, parse_mode="HTML", **kwargs)
        return
    message = getattr(update, "message", None)
    if message is not None and hasattr(message, "reply_text"):
        await message.reply_text(text, parse_mode="HTML", **kwargs)
        return
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is not None and hasattr(runtime, "send_long_message"):
        await runtime.send_long_message(chat_id, text, request_id="bg-command", purpose="command")


def _message_text(update: Any) -> str:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    return str(getattr(message, "text", "") or "")


def _raw_after_bg(update: Any, args: list[str]) -> str:
    text = _message_text(update).strip()
    if text.startswith("/"):
        head, sep, tail = text.partition(" ")
        command = head.split("@", 1)[0].lower()
        if command == "/bg":
            # Typed text wins when it carries the task; a programmatic caller
            # (frontend button, test) may only have supplied parsed args.
            return (tail.strip() if sep else "") or " ".join(args).strip()
    return " ".join(args).strip()


def _split_action(update: Any, args: list[str]) -> tuple[str, str]:
    raw = _raw_after_bg(update, args)
    if not raw:
        return "dashboard", ""
    first, sep, rest = raw.partition(" ")
    sub = first.strip().lower()
    if sub in RESERVED_SUBCOMMANDS:
        if sub in {"-h", "--help"}:
            return "help", ""
        if sub == "ls":
            return "list", rest.strip()
        if sub == "run":
            return "run", rest.strip()
        return sub, rest.strip()
    return "run", raw


def _short(text: str, limit: int = 120) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 3].rstrip() + "..."


def _manager(runtime: Any) -> Any | None:
    kernel = getattr(runtime, "kernel", None) or getattr(runtime, "orchestrator", None)
    manager = getattr(kernel, "background_job_manager", None) if kernel is not None else None
    return manager or getattr(runtime, "background_job_manager", None)


async def _resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _agent_name(runtime: Any) -> str:
    """This Agent's own identity, as the job store records it."""

    name = getattr(runtime, "name", None)
    if not name:
        name = getattr(getattr(runtime, "config", None), "name", None)
    return str(name or "").strip()


def _list_kwargs(
    runtime: Any,
    *,
    limit: int,
    states: set[str] | None = None,
) -> dict[str, Any]:
    """Scope a listing to this Agent, but only when its identity is known."""

    agent = _agent_name(runtime)
    kwargs: dict[str, Any] = {"limit": limit}
    if agent:
        kwargs["agent"] = agent
    if states is not None:
        kwargs["states"] = set(states)
    return kwargs


def _owned_by(runtime: Any, record: Any) -> bool:
    """Whether this Agent may act on the record.

    One instance can host several Agents and their jobs share one store.  The
    board only shows this Agent's jobs, so an action naming somebody else's job
    id must not work either: it is reported exactly like an unknown job, which
    keeps other Agents' job ids out of reach.
    """

    agent = _agent_name(runtime)
    owner = str(getattr(record, "agent", "") or "").strip()
    if not agent or not owner:
        return True
    return owner.casefold() == agent.casefold()


def _job_line(record: Any) -> str:
    command = html.escape(_short((getattr(record, "command", {}) or {}).get("display", "")))
    state = html.escape(str(getattr(record, "state", "?")))
    job_id = html.escape(str(getattr(record, "job_id", "")))
    code = getattr(record, "returncode", None)
    suffix = f" exit={code}" if code is not None else ""
    return f"<code>{job_id}</code> · <b>{state.upper()}</b>{html.escape(suffix)} · {command}"


def _parse_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def job_duration(record: Any, *, now: datetime | None = None) -> str:
    """Render how long one job has run, or how long it took when finished."""

    created = _parse_time(getattr(record, "created_at", None))
    if created is None:
        return ""
    terminal = str(getattr(record, "state", "")) in TERMINAL_STATES
    end = _parse_time(getattr(record, "updated_at", None)) if terminal else None
    end = end or (now or datetime.now(timezone.utc))
    seconds = max(0, int((end - created).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s" if seconds else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _job_row(record: Any, *, now: datetime | None = None) -> str:
    state = str(getattr(record, "state", "?"))
    title = html.escape(_short((getattr(record, "command", {}) or {}).get("display", ""), 70))
    job_id = html.escape(str(getattr(record, "job_id", "")))
    duration = job_duration(record, now=now)
    parts = [f"<b>{html.escape(state.upper())}</b>"]
    if duration:
        parts.append(html.escape(duration))
    code = getattr(record, "returncode", None)
    if code is not None:
        parts.append(html.escape(f"exit={code}"))
    return f"<code>{job_id}</code> · {' · '.join(parts)} · {title}"


def _job_buttons(record: Any) -> list[InlineKeyboardButton]:
    job_id = str(getattr(record, "job_id", ""))
    buttons = [
        InlineKeyboardButton(ui_language.tr("bg.button.tail"), callback_data=f"bg:tail:{job_id}"),
        InlineKeyboardButton(ui_language.tr("bg.button.refresh"), callback_data=f"bg:job:{job_id}"),
    ]
    if str(getattr(record, "state", "")) not in TERMINAL_STATES:
        buttons.append(
            InlineKeyboardButton(ui_language.tr("bg.button.cancel"), callback_data=f"bg:cancel:{job_id}")
        )
    return buttons


def _dashboard(runtime: Any, records: list[Any]) -> tuple[str, InlineKeyboardMarkup | None]:
    """Render the background-job board: what is running, what just finished."""

    manager_state = ui_language.tr(
        "bg.manager.ready" if _manager(runtime) is not None else "bg.manager.unavailable"
    )
    running = [record for record in records if str(getattr(record, "state", "")) not in TERMINAL_STATES]
    finished = [record for record in records if str(getattr(record, "state", "")) in TERMINAL_STATES]
    # The caller hands over one bounded visible list, already split from the
    # store.  Text and buttons both read it, so every printed job keeps its
    # actions and no job that is never printed offers any.
    button_records = running + finished
    lines = [
        card_title("🧵", ui_language.tr("bg.card.title")),
        "",
        f"<b>{html.escape(ui_language.tr('common.current'))}</b> · {html.escape(manager_state)}",
        f"<b>{html.escape(ui_language.tr('common.scope'))}</b> · {html.escape(ui_language.tr('bg.scope.processes'))}",
        "",
        "<b>" + html.escape(ui_language.tr("bg.section.running")) + "</b>",
    ]
    if running:
        lines.extend(_job_row(record) for record in running)
    else:
        lines.append(html.escape(ui_language.tr("bg.running_none")))
    lines.extend(["", "<b>" + html.escape(ui_language.tr("bg.section.recent")) + "</b>"])
    if finished:
        lines.extend(_job_row(record) for record in finished)
    else:
        lines.append(html.escape(ui_language.tr("bg.recent_none")))
    lines.extend(
        [
            "",
            "<code>/bg &lt;task&gt;</code> · " + html.escape(ui_language.tr("bg.help.run")),
            "<code>/bg status | tail | cancel</code> · " + html.escape(ui_language.tr("bg.help.typed")),
        ]
    )
    rows = [row for row in (_job_buttons(record) for record in button_records) if row]
    body = "\n".join(lines)
    if not rows:
        return body, None
    return body, InlineKeyboardMarkup(rows)


async def _help_text(runtime: Any) -> str:
    manager_state = ui_language.tr(
        "bg.manager.ready" if _manager(runtime) is not None else "bg.manager.unavailable"
    )
    return "\n".join(
        [
            card_title("🧵", "Background jobs"),
            "",
            f"<b>{html.escape(ui_language.tr('common.current'))}</b> · <b>{html.escape(manager_state)}</b>",
            f"<b>{html.escape(ui_language.tr('common.scope'))}</b> · {html.escape(ui_language.tr('bg.scope'))}",
            "",
            ui_language.tr("bg.help.summary"),
            "",
            f"<b>{html.escape(ui_language.tr('common.use'))}</b>",
            f"<code>/bg &lt;task&gt;</code> · {html.escape(ui_language.tr('bg.help.run'))}",
            f"<code>/bg status [job_id]</code> · {html.escape(ui_language.tr('bg.help.status'))}",
            f"<code>/bg tail &lt;job_id&gt;</code> · {html.escape(ui_language.tr('bg.help.tail'))}",
            f"<code>/bg cancel &lt;job_id&gt;</code> · {html.escape(ui_language.tr('bg.help.cancel'))}",
            f"<code>/bg list</code> · {html.escape(ui_language.tr('bg.help.list'))}",
        ]
    )


async def _board_records(runtime: Any, manager: Any) -> list[Any]:
    """One bounded visible list: what runs now, then what just finished.

    Asking the store for the newest 20 rows and splitting them afterwards let a
    busy history push an older *running* job out of the window -- and because the
    buttons were taken from a different slice than the text, the last printed job
    could end up with no actions.  Both groups are queried on their own, so a
    running job is never crowded out by finished ones.
    """

    running = list(
        await _resolve(
            manager.list(
                **_list_kwargs(runtime, limit=VISIBLE_RUNNING_LIMIT, states=NONTERMINAL_STATES)
            )
        )
        or []
    )
    finished = list(
        await _resolve(
            manager.list(
                **_list_kwargs(runtime, limit=VISIBLE_FINISHED_LIMIT, states=TERMINAL_STATES)
            )
        )
        or []
    )
    # The two reads are not a transaction: a job can finish in between.  It is
    # then running in the first snapshot and finished in the second, and the
    # board would list the same task twice -- once with a Cancel button on a job
    # that already ended.  Keep one record per job, and keep the finished one
    # because it is the later read.
    finished_ids = {str(getattr(record, "job_id", "")) for record in finished}
    merged: list[Any] = []
    seen: set[str] = set()
    for record in running:
        job_id = str(getattr(record, "job_id", ""))
        if job_id in finished_ids or job_id in seen:
            continue
        seen.add(job_id)
        merged.append(record)
    for record in finished:
        job_id = str(getattr(record, "job_id", ""))
        if job_id in seen:
            continue
        seen.add(job_id)
        merged.append(record)
    return merged


async def _dashboard_for(runtime: Any, update: Any, *, query=None) -> None:
    manager = _manager(runtime)
    if manager is None:
        await _send(runtime, update, ui_language.tr("bg.manager_missing"))
        return
    records = await _board_records(runtime, manager)
    body, markup = _dashboard(runtime, records)
    if query is None:
        await _send(runtime, update, body, reply_markup=markup)
        return
    try:
        await query.edit_message_text(body, parse_mode="HTML", reply_markup=markup)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).casefold():
            raise


async def _run_task(runtime: Any, update: Any, context: Any, task_text: str) -> None:
    if not task_text:
        await _send(runtime, update, _usage())
        return
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        await _send(runtime, update, ui_language.tr("bg.error.missing_chat"))
        return
    enqueue = getattr(runtime, "enqueue_request", None)
    if not callable(enqueue):
        await _send(runtime, update, ui_language.tr("bg.error.queue_unsupported"))
        return
    from orchestrator.command_request_context import command_request_context

    binding = command_request_context(runtime, update, context, purpose="bg")
    prompt = (
        f"{BG_INSTRUCTION}\n\n"
        "--- USER TASK ---\n"
        f"{task_text}"
    )
    activity_context = {
        "kind": "background_request",
        "trigger": "user",
    }
    if getattr(runtime, "session_store", None) is not None or getattr(
        runtime,
        "workspace_dir",
        None,
    ) is not None:
        origin_session = runtime_session.current_session_for_update(runtime, update)
        activity_context["origin_session_id"] = origin_session["session_id"]
        activity_context["origin_context_generation"] = origin_session[
            "context_generation"
        ]
        activity_context["origin_message_ordinal"] = max(
            0,
            int(origin_session.get("next_message_ordinal") or 1) - 1,
        )
    request_id = await enqueue(
        binding.chat_id,
        prompt,
        USER_BACKGROUND_JOB_REQUEST_SOURCE,
        f"Background task: {_short(task_text)}",
        request_metadata={
            # Background work has its own PAO activity Session. The initiating
            # Conversation remains a frozen origin reference, not its target.
            **{key: value for key, value in binding.metadata.items()
               if key not in {"session_id", "session_context_generation"}},
            "agent_activity_context": activity_context,
        },
        idempotency_key=binding.idempotency_key,
    )
    suffix = (
        f"\n{html.escape(ui_language.tr('bg.request'))}: "
        f"<code>{html.escape(str(request_id))}</code>"
        if request_id
        else ""
    )
    await _send(
        runtime,
        update,
        f"{ui_language.tr('bg.queued')}\n"
        f"{html.escape(ui_language.tr('bg.task'))}: <code>{html.escape(_short(task_text))}</code>{suffix}\n"
        f"{ui_language.tr('bg.queued_effect')}",
    )


async def _list_jobs(runtime: Any, update: Any, _arg: str) -> None:
    manager = _manager(runtime)
    if manager is None:
        await _send(runtime, update, ui_language.tr("bg.manager_missing"))
        return
    records = await _resolve(manager.list(**_list_kwargs(runtime, limit=20)))
    if not records:
        await _send(
            runtime,
            update,
            "\n".join(
                [
                    card_title("🧵", "Background jobs"),
                    "",
                    f"<b>{html.escape(ui_language.tr('common.current'))}</b> · <code>0</code>",
                    f"<b>{html.escape(ui_language.tr('common.scope'))}</b> · {html.escape(ui_language.tr('bg.scope.processes'))}",
                    "",
                    ui_language.tr("bg.none"),
                    "",
                    ui_language.tr("bg.start_help"),
                ]
            ),
        )
        return
    active = sum(getattr(record, "state", "") not in TERMINAL_STATES for record in records)
    lines = [
        card_title("🧵", "Background jobs"),
        "",
        f"<b>{html.escape(ui_language.tr('common.current'))}</b> · "
        + ui_language.tr("bg.count", active=f"<code>{active}</code>", recent=f"<code>{len(records)}</code>"),
        f"<b>{html.escape(ui_language.tr('common.scope'))}</b> · {html.escape(ui_language.tr('bg.scope.processes'))}",
        "",
        f"<b>{html.escape(ui_language.tr('bg.jobs'))}</b>",
    ]
    lines.extend(_job_line(record) for record in records)
    await _send(runtime, update, "\n".join(lines))


async def _status(runtime: Any, update: Any, arg: str) -> None:
    manager = _manager(runtime)
    if manager is None:
        await _send(runtime, update, ui_language.tr("bg.manager_missing"))
        return
    job_id = arg.strip()
    if not job_id:
        records = await _resolve(manager.list(**_list_kwargs(runtime, limit=10)))
        running = [record for record in records if getattr(record, "state", "") not in TERMINAL_STATES]
        failed = [record for record in records if getattr(record, "state", "") in {"failed", "timeout", "start_failed"}]
        lines = [
            card_title("🧵", "Background job status"),
            "",
            f"<b>{html.escape(ui_language.tr('common.current'))}</b> · "
            + ui_language.tr("bg.active_count", count=f"<code>{len(running)}</code>"),
            f"<b>{html.escape(ui_language.tr('common.recent'))}</b> · <code>{len(records)}</code>",
            f"<b>{html.escape(ui_language.tr('common.failed_or_timed_out'))}</b> · <code>{len(failed)}</code>",
        ]
        if records:
            lines.append("")
            lines.extend(_job_line(record) for record in records[:5])
        await _send(runtime, update, "\n".join(lines))
        return
    record = await _resolve(manager.get(job_id))
    if record is None or not _owned_by(runtime, record):
        await _send(
            runtime,
            update,
            ui_language.tr("bg.not_found", job_id=html.escape(job_id)),
        )
        return
    lines = [
        card_title("🧵", "Background job"),
        "",
        f"<b>{html.escape(ui_language.tr('common.current'))}</b> · <b>{html.escape(str(record.state).upper())}</b>",
        f"<b>{html.escape(ui_language.tr('common.id'))}</b> · <code>{html.escape(record.job_id)}</code>",
        f"<b>{html.escape(ui_language.tr('common.return_code'))}</b> · <code>{html.escape(str(record.returncode))}</code>",
        f"<b>{html.escape(ui_language.tr('common.created'))}</b> · <code>{html.escape(str(record.created_at))}</code>",
        f"<b>{html.escape(ui_language.tr('common.updated'))}</b> · <code>{html.escape(str(record.updated_at))}</code>",
        f"<b>{html.escape(ui_language.tr('common.command'))}</b> · <code>{html.escape(_short(record.command.get('display', ''), 300))}</code>",
    ]
    if record.error:
        lines.append(
            f"<b>{html.escape(ui_language.tr('common.error'))}</b> · "
            f"{html.escape(str(record.error))}"
        )
    await _send(runtime, update, "\n".join(lines))


def _tail_text(job_id: str, text: str | None) -> str:
    body = html.escape((text or "")[-3500:] if text else ui_language.tr("bg.no_stdout"))
    return (
        f"{card_title('🧵', 'Background job output')}\n\n"
        f"<b>{html.escape(ui_language.tr('common.current'))}</b> · <code>{html.escape(job_id)}</code>\n"
        f"<b>{html.escape(ui_language.tr('common.view'))}</b> · {html.escape(ui_language.tr('bg.last_lines'))}\n\n"
        f"<pre>{body}</pre>"
    )


async def _tail(runtime: Any, update: Any, arg: str) -> None:
    manager = _manager(runtime)
    if manager is None:
        await _send(runtime, update, ui_language.tr("bg.manager_missing"))
        return
    parts = arg.split()
    if not parts:
        await _send(runtime, update, ui_language.tr("bg.tail_usage"))
        return
    job_id = parts[0]
    record = await _resolve(manager.get(job_id))
    if record is None or not _owned_by(runtime, record):
        await _send(runtime, update, ui_language.tr("bg.not_found", job_id=html.escape(job_id)))
        return
    try:
        text = await _resolve(manager.tail(job_id, lines=80))
    except KeyError:
        await _send(runtime, update, ui_language.tr("bg.not_found", job_id=html.escape(job_id)))
        return
    await _send(runtime, update, _tail_text(job_id, text))


async def _cancel(runtime: Any, update: Any, arg: str) -> None:
    manager = _manager(runtime)
    if manager is None:
        await _send(runtime, update, ui_language.tr("bg.manager_missing"))
        return
    job_id = arg.strip().split()[0] if arg.strip() else ""
    if not job_id:
        await _send(runtime, update, ui_language.tr("bg.cancel_usage"))
        return
    existing = await _resolve(manager.get(job_id))
    if existing is None or not _owned_by(runtime, existing):
        await _send(runtime, update, ui_language.tr("bg.not_found", job_id=html.escape(job_id)))
        return
    try:
        record = await manager.cancel(job_id)
    except KeyError:
        await _send(runtime, update, ui_language.tr("bg.not_found", job_id=html.escape(job_id)))
        return
    await _send(
        runtime,
        update,
        ui_language.tr(
            "bg.cancelled",
            job_id=html.escape(record.job_id),
            state=html.escape(record.state),
        ),
    )


def _back_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(ui_language.tr("bg.button.back"), callback_data="bg:refresh")]]
    )


async def bg_callback(runtime: Any, update: Any, _context: Any) -> None:
    """Handle the board's own buttons on Telegram and the Workbench command UI."""

    query = getattr(update, "callback_query", None)
    if query is None:
        return
    data = str(getattr(query, "data", "") or "")
    parts = data.split(":")
    answer = getattr(query, "answer", None)
    if callable(answer):
        try:
            await answer()
        except Exception:
            pass
    manager = _manager(runtime)
    if manager is None:
        await _send(runtime, update, ui_language.tr("bg.manager_missing"))
        return

    async def _edit(text: str, markup=None) -> None:
        edit = getattr(query, "edit_message_text", None)
        if not callable(edit):
            await _send(runtime, update, text, reply_markup=markup)
            return
        try:
            await edit(text, parse_mode="HTML", reply_markup=markup)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).casefold():
                raise

    if parts[:2] == ["bg", "refresh"]:
        await _dashboard_for(runtime, update, query=query)
        return
    if len(parts) == 3 and parts[1] == "tail":
        job_id = parts[2]
        record = await _resolve(manager.get(job_id))
        if record is None or not _owned_by(runtime, record):
            await _edit(ui_language.tr("bg.not_found", job_id=html.escape(job_id)), _back_markup())
            return
        try:
            text = await _resolve(manager.tail(job_id, lines=80))
        except KeyError:
            await _edit(ui_language.tr("bg.not_found", job_id=html.escape(job_id)), _back_markup())
            return
        await _edit(_tail_text(job_id, text), _back_markup())
        return
    if len(parts) == 3 and parts[1] == "job":
        job_id = parts[2]
        record = await _resolve(manager.get(job_id))
        if record is None or not _owned_by(runtime, record):
            await _edit(ui_language.tr("bg.not_found", job_id=html.escape(job_id)), _back_markup())
            return
        text = "\n".join(
            [
                card_title("🧵", "Background job"),
                "",
                _job_row(record),
                "",
                f"<b>{html.escape(ui_language.tr('common.command'))}</b> · "
                f"<code>{html.escape(_short((record.command or {}).get('display', ''), 200))}</code>",
            ]
        )
        await _edit(text, _back_markup())
        return
    if len(parts) == 3 and parts[1] == "cancel":
        job_id = parts[2]
        record = await _resolve(manager.get(job_id))
        if record is None or not _owned_by(runtime, record):
            await _edit(ui_language.tr("bg.not_found", job_id=html.escape(job_id)), _back_markup())
            return
        text = "\n".join(
            [
                card_title("🧵", ui_language.tr("bg.button.cancel")),
                "",
                _job_row(record),
                "",
                html.escape(ui_language.tr("bg.cancel_confirm")),
            ]
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        ui_language.tr("bg.button.cancel_yes"), callback_data=f"bg:cancelled:{job_id}"
                    ),
                    InlineKeyboardButton(
                        ui_language.tr("bg.button.back"), callback_data="bg:refresh"
                    ),
                ]
            ]
        )
        await _edit(text, markup)
        return
    if len(parts) == 3 and parts[1] == "cancelled":
        job_id = parts[2]
        existing = await _resolve(manager.get(job_id))
        if existing is None or not _owned_by(runtime, existing):
            await _edit(ui_language.tr("bg.not_found", job_id=html.escape(job_id)), _back_markup())
            return
        try:
            record = await manager.cancel(job_id)
        except KeyError:
            await _edit(ui_language.tr("bg.not_found", job_id=html.escape(job_id)), _back_markup())
            return
        await _edit(
            ui_language.tr(
                "bg.cancelled",
                job_id=html.escape(record.job_id),
                state=html.escape(str(record.state)),
            ),
            _back_markup(),
        )
        return
    await _dashboard_for(runtime, update, query=query)


async def bg_command(runtime: Any, update: Any, context: Any) -> None:
    if not _is_authorized(runtime, update):
        return
    args = [str(arg) for arg in (getattr(context, "args", None) or [])]
    action, rest = _split_action(update, args)
    if action == "dashboard":
        await _dashboard_for(runtime, update)
        return
    if action == "help":
        await _send(runtime, update, await _help_text(runtime))
        return
    if action == "run":
        await _run_task(runtime, update, context, rest)
        return
    if action == "list":
        await _list_jobs(runtime, update, rest)
        return
    if action == "status":
        await _status(runtime, update, rest)
        return
    if action == "tail":
        await _tail(runtime, update, rest)
        return
    if action == "cancel":
        await _cancel(runtime, update, rest)
        return
    await _send(runtime, update, _usage())


COMMANDS = [
    RuntimeCommand(
        name="bg",
        description="Run or manage background-capable agent tasks",
        callback=bg_command,
    )
]


def get_callbacks():
    return [RuntimeCallback(r"^bg:", bg_callback)]
# HASHI-Fingerprint: hfp_4a7d33e8741a48399191e27867a46e9c
