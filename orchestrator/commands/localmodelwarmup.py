"""Instance-wide ``/localmodelwarmup`` control for local HLI model warm-up.

Like ``/agentpresence`` this is a public RuntimeCommand discovered by the
shared command registry, so every command-capable Frontend Connector sees it
without transport-specific registration.  The switch is instance-wide on
purpose: warm-up consumes this machine's memory for every Agent, so one owner
cannot silently change it for another.
"""

from __future__ import annotations

import asyncio
from typing import Any

from orchestrator import local_model_warmup, runtime_menu_views, runtime_session, ui_language
from orchestrator.command_registry import RuntimeCommand
from orchestrator.connector_delivery_preferences import (
    INSTANCE_SCOPE_OWNER,
    get_connector_preference,
    set_connector_preference,
)


CONNECTOR_ID = "localmodelwarmup"
PREFERENCE = "enabled"


def _bridge_home(runtime: Any):
    return getattr(getattr(runtime, "global_config", None), "bridge_home", None)


def _is_authorized(runtime: Any, update: Any) -> bool:
    checker = getattr(runtime, "_is_authorized_user", None)
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if callable(checker):
        return bool(checker(user_id))
    authorized_id = getattr(
        getattr(runtime, "global_config", None), "authorized_id", None
    )
    return authorized_id is None or user_id == authorized_id


async def _send(runtime: Any, update: Any, text: str) -> None:
    if hasattr(runtime, "_reply_text"):
        await runtime._reply_text(update, text, parse_mode="HTML")
        return
    message = getattr(update, "message", None)
    if message is not None and hasattr(message, "reply_text"):
        await message.reply_text(text, parse_mode="HTML")
        return
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    if chat_id is not None and hasattr(runtime, "send_long_message"):
        await runtime.send_long_message(
            chat_id,
            text,
            request_id="localmodelwarmup-command",
            purpose="command",
        )


def _warmup_targets(runtime: Any) -> list[dict[str, str]]:
    """Distinct local HLI targets of the instance's live Agent runtimes."""

    orchestrator = getattr(runtime, "orchestrator", None)
    runtimes = list(getattr(orchestrator, "runtimes", ()) or ())
    if not runtimes:
        runtimes = [runtime]
    return local_model_warmup.collect_warmup_targets(runtimes)


def _schedule_warmup(runtime: Any) -> None:
    """Fire the warm-up in the background; the command never waits for it."""

    bridge_home = _bridge_home(runtime)
    if bridge_home is None:
        return
    targets = _warmup_targets(runtime)

    async def warm() -> None:
        try:
            await local_model_warmup.run_warmup(bridge_home, targets)
        except Exception as exc:  # warm-up must never surface as a crash
            local_model_warmup.LOGGER.warning(
                "Local model warm-up task failed safely: %s", exc
            )

    task = asyncio.create_task(warm(), name="local-model-warmup")
    background_tasks = getattr(runtime, "_background_tasks", None)
    if isinstance(background_tasks, set):
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)


async def localmodelwarmup_command(runtime: Any, update: Any, context: Any) -> None:
    if not _is_authorized(runtime, update):
        return
    bridge_home = _bridge_home(runtime)
    if bridge_home is None:
        await _send(runtime, update, ui_language.tr("menu.localmodelwarmup.unavailable"))
        return
    args = [
        str(arg).strip()
        for arg in (getattr(context, "args", None) or ())
        if str(arg).strip()
    ]
    owner_id = runtime_session.owner_id(
        runtime, str(getattr(update, "_hashi_session_owner_id", None) or "").strip() or None
    )
    enabled = get_connector_preference(
        bridge_home,
        owner_id,
        CONNECTOR_ID,
        PREFERENCE,
        default=local_model_warmup.DEFAULT_ENABLED,
    )
    notice = None
    if args:
        action = args[0].casefold()
        if len(args) == 1 and action in {"on", "off", "status"}:
            if action == "status":
                pass  # fall through to the status card below
            else:
                enabled = action == "on"
                set_connector_preference(
                    bridge_home,
                    owner_id,
                    CONNECTOR_ID,
                    PREFERENCE,
                    enabled,
                )
                if enabled:
                    _schedule_warmup(runtime)
                notice = ui_language.tr(
                    f"menu.localmodelwarmup.notice.{action}"
                )
        else:
            await _send(runtime, update, ui_language.tr("menu.localmodelwarmup.usage"))
            return

    targets = _warmup_targets(runtime)
    state = local_model_warmup.read_state(bridge_home)
    await _send(
        runtime,
        update,
        runtime_menu_views.localmodelwarmup_menu_text(
            enabled=enabled,
            targets=targets,
            last=state.get("last"),
            notice=notice,
        ),
    )


COMMANDS = [
    RuntimeCommand(
        name="localmodelwarmup",
        description="Warm local HLI models at startup (instance-wide)",
        callback=localmodelwarmup_command,
    )
]


__all__ = ["COMMANDS", "CONNECTOR_ID", "localmodelwarmup_command"]