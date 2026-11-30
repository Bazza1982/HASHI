"""Stage 1 command-retirement guard.

Pins the outcome of the 2026-11-28 command audit: the 22 retired commands and
their compatibility shells stay gone, the Telegram menu fits under Telegram's
hard 100-item limit, and the two protected mechanisms named in the card
(HERV3 automatic context compaction and local Whisper transcription) stay
intact.
"""

from __future__ import annotations

import pytest

from orchestrator.command_registry import runtime_command_map
from orchestrator.command_specs import COMMAND_SPECS
from orchestrator.runtime_command_binding import (
    BOT_COMMAND_BINDINGS,
    COMMAND_BINDINGS,
    TELEGRAM_BOT_COMMAND_MENU_LIMIT,
    fit_telegram_bot_commands,
    get_flexible_bot_commands,
)

RETIRED_COMMANDS = (
    # 1. stopped compatibility shells
    "stream",
    "rebuild",
    "core",
    "preview",
    "audit",
    "brain",
    "wrap",
    "wrapper",
    # 2. spelling-tolerance aliases
    "usercomputer",
    "worzone",
    # 3. retired features
    "fresh",
    "usage",
    "token",
    "compact",
    "focus",
    "logo",
    "whisper",
    "active",
    "cos",
    "reset",
    "retry",
    "ticket",
    # 4. retired in Wave 1, re-checked here
    "xaiauth",
    "anatta",
)

RETAINED_COMMANDS = (
    "help",
    "start",
    "status",
    "config",
    "hcc",
    "exp",
    "notepad",
    "fyi",
    "usecomputer",
    "transfer",
    "fork",
    "wipe",
    "clear",
    "standby",
    "safety",
    "loop",
    "superloop",
    "metre",
    "mode",
    "queue",
    "timeout",
    "cron",
    "heartbeat",
    "sleep",
    "hibernate",
    "wol",
    "wa_on",
    "wa_off",
    "wa_send",
    "whatsapp",
)


def test_retired_commands_are_absent_from_specs_bindings_and_registry():
    spec_names = {spec.name for spec in COMMAND_SPECS}
    binding_names = {binding.name for binding in COMMAND_BINDINGS}
    bot_names = {binding.name for binding in BOT_COMMAND_BINDINGS}
    dynamic_names = set(runtime_command_map())

    for name in RETIRED_COMMANDS:
        assert name not in spec_names, f"/{name} still has a command spec"
        assert name not in binding_names, f"/{name} still has a handler binding"
        assert name not in bot_names, f"/{name} still advertises itself in the menu"
        assert name not in dynamic_names, f"/{name} still registers a runtime command"


def test_retained_commands_stay_registered():
    spec_names = {spec.name for spec in COMMAND_SPECS}
    dynamic_names = set(runtime_command_map())
    registered = spec_names | dynamic_names

    for name in RETAINED_COMMANDS:
        assert name in registered, f"/{name} must stay registered"


def test_retired_handlers_are_gone_from_the_runtime():
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    for method in (
        "cmd_stream",
        "cmd_preview",
        "cmd_retired_agent_mode",
        "callback_retired_agent_mode",
        "cmd_herv2",
        "cmd_cos",
        "cmd_fresh",
        "cmd_usage",
        "cmd_token",
        "cmd_logo",
        "cmd_whisper",
        "cmd_active",
        "cmd_ticket",
        "cmd_focus",
        "cmd_reset",
        "cmd_retry",
        "cmd_usercomputer",
    ):
        assert not hasattr(FlexibleAgentRuntime, method), f"{method} should be deleted"


@pytest.mark.parametrize("locale", ("en", "zh-CN", "zh-TW"))
@pytest.mark.parametrize("wol_available", (False, True), ids=("no-wol", "wol"))
def test_telegram_menu_fits_the_100_limit_and_keeps_start(
    monkeypatch, tmp_path, locale, wol_available
):
    """Every supported configuration must fit Telegram's limit and keep /start."""
    from types import SimpleNamespace

    from orchestrator import runtime_command_binding

    monkeypatch.setattr(
        runtime_command_binding, "private_wol_available", lambda *_: wol_available
    )
    runtime = SimpleNamespace(
        name="menu-probe",
        global_config=SimpleNamespace(project_root=tmp_path, instance_id="HASHI7"),
    )

    commands = get_flexible_bot_commands(runtime, locale=locale)
    fitted = fit_telegram_bot_commands(commands)
    names = [command.command for command in fitted]

    assert TELEGRAM_BOT_COMMAND_MENU_LIMIT == 100
    # Card acceptance: at most 100 entries in every supported configuration.
    assert len(commands) <= TELEGRAM_BOT_COMMAND_MENU_LIMIT
    assert len(fitted) == len(commands), "no silent truncation while under the limit"
    assert len(set(names)) == len(names), "menu entries must stay unique"
    # Card acceptance: /start stays advertised whatever the configuration is.
    assert "start" in names
    assert ("wol" in names) is wol_available
    assert "fresh" not in names


def test_menu_overflow_trims_the_tail_and_never_drops_start():
    """A future overflow must cost the least important entry, never /start."""
    from telegram import BotCommand

    commands = [
        BotCommand("alpha", "a"),
        BotCommand("beta", "b"),
        BotCommand("start", "s"),
    ]

    # One slot is reserved for /start; the tail entry is the one that goes.
    assert [c.command for c in fit_telegram_bot_commands(commands, limit=2)] == [
        "alpha",
        "start",
    ]
    assert [c.command for c in fit_telegram_bot_commands(commands, limit=1)] == ["start"]


def test_herv3_automatic_compaction_engine_is_untouched():
    from orchestrator import context_compaction

    for attribute in (
        "DEFAULT_MANUAL_COMPACTION_MIN_TOKENS",
        "ContextCompactionCoordinator",
        "cancel_runtime_compaction",
        "compact_status_text",
        "load_policy",
    ):
        assert hasattr(context_compaction, attribute), attribute


def test_local_whisper_transcription_engine_is_untouched():
    from orchestrator import voice_transcriber

    assert voice_transcriber.DEFAULT_MODEL_SIZE
    transcriber = voice_transcriber.get_transcriber()
    assert transcriber.model_size == voice_transcriber.DEFAULT_MODEL_SIZE


@pytest.mark.parametrize("name", ["compact", "rebuild"])
def test_manual_command_modules_are_removed(name):
    import importlib

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(f"orchestrator.commands.{name}")
# HASHI-Fingerprint: hfp_ee264284b1e84f32bb7f51561b071eb7
