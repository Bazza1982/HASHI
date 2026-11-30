from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from telegram import BotCommand, BotCommandScopeChat
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from orchestrator.command_registry import bind_runtime_commands, runtime_bot_commands, runtime_command_map
from orchestrator.command_specs import COMMAND_SPECS
from orchestrator.her_v2.v3_callback_contract import HER_V3_MODEL_CALLBACK_PATTERN
from orchestrator.private_wol import private_wol_available
from orchestrator.runtime_run_questions import CALLBACK_PATTERN as QUESTION_CALLBACK_PATTERN
from orchestrator.slash_command_audit import parse_slash_command_text
from orchestrator import ui_language

logger = logging.getLogger("BridgeU.RuntimeCommandBinding")


@dataclass(frozen=True)
class CommandBinding:
    name: str
    method_name: str


@dataclass(frozen=True)
class CallbackBinding:
    pattern: str
    method_name: str
    command: bool = True


@dataclass(frozen=True)
class CommandMenuSyncResult:
    attempted: int
    succeeded: int
    failures: tuple[dict[str, str], ...]

    @property
    def failure_count(self) -> int:
        return len(self.failures)


def _menu_sync_failure(exc: Exception, *, agent: str) -> dict[str, str]:
    name = type(exc).__name__.casefold()
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timedout" in name:
        code = "request_timeout"
    elif isinstance(exc, ConnectionError) or any(
        marker in name for marker in ("network", "connect", "transport")
    ):
        code = "connection_unavailable"
    else:
        code = "menu_sync_failed"
    return {"agent": agent, "code": code, "error": str(exc)}


@dataclass(frozen=True)
class BotCommandBinding:
    name: str
    description: str


# Compatibility views. Handler registration and Telegram menu metadata are
# both derived from COMMAND_SPECS; neither is an independent fact source.
COMMAND_BINDINGS: tuple[CommandBinding, ...] = tuple(
    CommandBinding(spec.name, spec.method_name) for spec in COMMAND_SPECS
)
BOT_COMMAND_BINDINGS: tuple[BotCommandBinding, ...] = tuple(
    BotCommandBinding(spec.name, spec.description)
    for spec in COMMAND_SPECS
    if spec.menu_visible
)


CALLBACK_BINDINGS: tuple[CallbackBinding, ...] = (
    # Questions use their PAO answer transaction, not command admission/new Runs.
    CallbackBinding(QUESTION_CALLBACK_PATTERN, 'callback_run_question', command=False),
    CallbackBinding(r"^ingress_confirm:", "callback_ingress_confirm", command=False),
    CallbackBinding(r"^fallback:", "callback_fallback"),
    CallbackBinding(
        r"^(model|backend|bmodel|effort|backend_menu|her_adv|her_execution|her_model|her_route|her_routes|her_reasoning|her_target)",
        "callback_model",
    ),
    CallbackBinding(
        r"^her_provider",
        "callback_model",
    ),
    CallbackBinding(
        HER_V3_MODEL_CALLBACK_PATTERN,
        "callback_model",
    ),
    CallbackBinding(r"^habit:", "callback_habit"),
    CallbackBinding(r"^dream:", "callback_dream"),
    CallbackBinding(r"^npad:", "callback_notepad"),
    CallbackBinding(r"^privacy:", "callback_privacy"),
    CallbackBinding(r"^voice:", "callback_voice"),
    CallbackBinding(r"^phone:", "callback_phone"),
    CallbackBinding(r"^translate:", "callback_translate"),
    CallbackBinding(r"^call:", "callback_call"),
    CallbackBinding(r"^safevoice:", "callback_safevoice"),
    CallbackBinding(r"^sys:", "callback_sys"),
    CallbackBinding(r"^wz:", "callback_workzone"),
    CallbackBinding(r"^startagent:", "callback_start_agent"),
    CallbackBinding(r"^agents:", "callback_agents"),
    CallbackBinding(r"^(skill|skilljob|nudgejob):", "callback_skill"),
    CallbackBinding(r"^tgl:", "callback_toggle"),
    CallbackBinding(r"^style:", "callback_style"),
    CallbackBinding(r"^group:", "callback_group"),
    CallbackBinding(r"^move:", "callback_move"),
    CallbackBinding(r"^clone:", "callback_clone"),
    CallbackBinding(r"^language:", "callback_language"),
    CallbackBinding(r"^sessions:", "callback_sessions"),
)


def _split_runtime_command_text(text: str) -> tuple[str, list[str]]:
    return parse_slash_command_text(text)


async def _dispatch_dynamic_runtime_command(runtime, update, context) -> bool:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    command_name, args = _split_runtime_command_text(getattr(message, "text", "") or "")
    if not command_name:
        return False
    setattr(context, "args", args)
    command = runtime_command_map().get(command_name)
    if command is not None:
        logger.info("Dispatching runtime command via dynamic fallback: /%s", command_name)

        async def callback(inner_update, inner_context):
            return await command.callback(runtime, inner_update, inner_context)

        handler = callback
        if hasattr(runtime, "_wrap_cmd"):
            handler = runtime._wrap_cmd(command_name, callback)
        await handler(update, context)
        return True

    logger.info("Handling unknown runtime command via fallback: /%s", command_name)
    if hasattr(runtime, "_wrap_cmd"):
        handler = runtime._wrap_cmd(command_name, None)
        await handler(update, context)
    else:
        reply = getattr(runtime, "_reply_text", None)
        if callable(reply):
            await reply(
                update,
                ui_language.tr(
                    "command.unknown",
                    command=command_name,
                    default=f"Unknown command: /{command_name}",
                ),
            )
    return True


def bind_flexible_runtime_handlers(runtime) -> None:
    runtime.app.add_error_handler(runtime.handle_telegram_error)
    for binding in COMMAND_BINDINGS:
        callback = getattr(runtime, binding.method_name)
        runtime.app.add_handler(CommandHandler(binding.name, runtime._wrap_cmd(binding.name, callback)))
    for binding in CALLBACK_BINDINGS:
        callback = getattr(runtime, binding.method_name)
        if binding.command and hasattr(runtime, "_wrap_callback"):
            callback = runtime._wrap_callback(binding.method_name, callback)
        runtime.app.add_handler(CallbackQueryHandler(callback, pattern=binding.pattern))

    bind_runtime_commands(runtime, wrap=True)

    async def dynamic_runtime_command_fallback(update, context):
        await _dispatch_dynamic_runtime_command(runtime, update, context)

    runtime.app.add_handler(MessageHandler(filters.COMMAND, dynamic_runtime_command_fallback))
    runtime.app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), runtime.handle_message))
    runtime.app.add_handler(MessageHandler(filters.PHOTO, runtime.handle_photo))
    runtime.app.add_handler(MessageHandler(filters.VOICE, runtime.handle_voice))
    runtime.app.add_handler(MessageHandler(filters.AUDIO, runtime.handle_audio))
    runtime.app.add_handler(MessageHandler(filters.Document.ALL, runtime.handle_document))
    runtime.app.add_handler(MessageHandler(filters.VIDEO, runtime.handle_video))
    runtime.app.add_handler(MessageHandler(filters.Sticker.ALL, runtime.handle_sticker))


def get_flexible_picker_commands(runtime, *, locale: str | None = None) -> list[BotCommand]:
    """Authorized client discovery; Telegram keeps its independent compact menu."""
    commands = get_flexible_bot_commands(runtime, locale=locale)
    dynamic = runtime_command_map()
    for spec in COMMAND_SPECS:
        visible = spec.menu_visible if spec.picker_visible is None else spec.picker_visible
        if visible and not spec.menu_visible and spec.name not in dynamic:
            commands.append(BotCommand(spec.name, ui_language.command_description(
                spec.name, spec.description, locale=locale,
            )))
    return commands


TELEGRAM_BOT_COMMAND_MENU_LIMIT = 100


def fit_telegram_bot_commands(
    commands: list[BotCommand],
    *,
    limit: int = TELEGRAM_BOT_COMMAND_MENU_LIMIT,
) -> list[BotCommand]:
    """Bound the Telegram setMyCommands payload without ever dropping ``/start``.

    ``/start`` is the entry point Telegram guarantees in every supported
    configuration, so overflow trims the tail of the menu while reserving a
    slot for it instead of removing it.
    """
    fitted = list(commands)
    if len(fitted) <= limit:
        return fitted
    protected = [command for command in fitted if command.command == "start"]
    room = max(limit - len(protected), 0)
    kept: list[BotCommand] = []
    for command in fitted:
        if command.command == "start":
            kept.append(command)
        elif room > 0:
            kept.append(command)
            room -= 1
    return kept


def get_flexible_bot_commands(runtime, *, locale: str | None = None) -> list[BotCommand]:
    selected = ui_language.normalize_locale(locale or ui_language.DEFAULT_LOCALE)
    commands = [
        BotCommand(
            binding.name,
            ui_language.command_description(
                binding.name,
                binding.description,
                locale=selected,
            ),
        )
        for binding in BOT_COMMAND_BINDINGS
    ]
    if private_wol_available(
        runtime.global_config.project_root,
        getattr(runtime.global_config, "instance_id", None),
    ):
        wol_spec = next(spec for spec in COMMAND_SPECS if spec.name == "wol")
        commands.append(
            BotCommand(
                wol_spec.name,
                ui_language.command_description(
                    wol_spec.name,
                    wol_spec.description,
                    locale=selected,
                ),
            )
        )
    dynamic = [
        BotCommand(
            command.command,
            ui_language.command_description(
                command.command,
                command.description,
                locale=selected,
            ),
        )
        for command in runtime_bot_commands()
    ]
    return commands + dynamic


async def register_flexible_bot_commands(runtime) -> None:
    """Register the instance default and any saved per-user command menus."""

    default_locale = ui_language.configured_default_locale(runtime)
    await runtime.app.bot.set_my_commands(
        fit_telegram_bot_commands(
            get_flexible_bot_commands(runtime, locale=default_locale)
        )
    )
    for actor_id, locale in ui_language.saved_user_locales(runtime).items():
        try:
            chat_id = int(actor_id)
            if chat_id <= 0:
                continue
            await runtime.app.bot.set_my_commands(
                fit_telegram_bot_commands(
                    get_flexible_bot_commands(runtime, locale=locale)
                ),
                scope=BotCommandScopeChat(chat_id=chat_id),
            )
        except (TypeError, ValueError):
            continue
        except Exception as exc:
            logger.warning(
                "Could not restore chat command menu for %s on %s: %s",
                actor_id,
                getattr(runtime, "name", "unknown"),
                exc,
            )


async def sync_user_command_menus(
    runtime,
    *,
    chat_id: int | str,
    locale: str,
) -> CommandMenuSyncResult:
    """Refresh one user's private-chat command menu on every live agent."""

    try:
        numeric_chat_id = int(chat_id)
    except (TypeError, ValueError):
        return CommandMenuSyncResult(0, 0, ())
    if numeric_chat_id <= 0:
        return CommandMenuSyncResult(0, 0, ())

    orchestrator = getattr(runtime, "orchestrator", None)
    candidates = list(getattr(orchestrator, "runtimes", ()) or ())
    if not candidates:
        candidates = [runtime]
    attempted = 0
    succeeded = 0
    failures: list[dict[str, str]] = []
    for candidate in candidates:
        agent_name = str(getattr(candidate, "name", "unknown"))
        remote_setter = getattr(candidate, "set_command_menu", None)
        if callable(remote_setter) and not hasattr(candidate, "app"):
            attempted += 1
            try:
                await remote_setter(chat_id=numeric_chat_id, locale=locale)
                succeeded += 1
            except Exception as exc:
                failures.append(_menu_sync_failure(exc, agent=agent_name))
                logger.warning(
                    "Could not refresh %s command menu for chat %s on %s: %s",
                    locale,
                    numeric_chat_id,
                    getattr(candidate, "name", "unknown"),
                    exc,
                )
            continue
        bot = getattr(getattr(candidate, "app", None), "bot", None)
        if bot is None or not getattr(candidate, "telegram_connected", True):
            continue
        attempted += 1
        try:
            await bot.set_my_commands(
                fit_telegram_bot_commands(
                    get_flexible_bot_commands(candidate, locale=locale)
                ),
                scope=BotCommandScopeChat(chat_id=numeric_chat_id),
            )
            succeeded += 1
        except Exception as exc:
            failures.append(_menu_sync_failure(exc, agent=agent_name))
            logger.warning(
                "Could not refresh %s command menu for chat %s on %s: %s",
                locale,
                numeric_chat_id,
                getattr(candidate, "name", "unknown"),
                exc,
            )
    return CommandMenuSyncResult(attempted, succeeded, tuple(failures))
# HASHI-Fingerprint: hfp_b4f99d39107a40cfbb522b6508344c28
