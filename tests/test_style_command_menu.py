"""Behavioural coverage for the upgraded /style menu (Telegram + Workbench)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import final_style_policy
from orchestrator.command_interaction_bridge import _resolve
from orchestrator.command_interactions import command_menu_presentation
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime


class _StyleHost:
    """The small runtime surface the /style command actually uses."""

    def __init__(self, tmp_path: Path, options: list[dict] | None = None) -> None:
        self.workspace_dir = tmp_path / "workspace"
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.config = SimpleNamespace(extra={})
        self.backend_manager = SimpleNamespace(
            get_her_v3_provider_options=lambda: options
            if options is not None
            else [
                {
                    "provider_id": "primary",
                    "engine": "deepseek-api",
                    "label": "DeepSeek",
                    "models": ["deepseek-chat", "deepseek-reasoner"],
                    "available": True,
                },
                {
                    "provider_id": "backup",
                    "engine": "openrouter-api",
                    "label": "OpenRouter",
                    "models": ["openai/gpt-x"],
                    "available": True,
                },
                {
                    "provider_id": "locked",
                    "engine": "other-api",
                    "label": "Other",
                    "models": ["m"],
                    "available": False,
                    "reason": "no key",
                },
            ]
        )
        self.replies: list[dict] = []

    def _is_authorized_user(self, user_id) -> bool:
        return True

    async def _reply_text(self, update, text, **kwargs):
        self.replies.append({"text": text, **kwargs})
        return SimpleNamespace(message_id=len(self.replies))

    # The command implementation, unchanged, bound onto this host.
    _style_settings = FlexibleAgentRuntime._style_settings
    _style_model_options = FlexibleAgentRuntime._style_model_options
    _style_option_matches = staticmethod(FlexibleAgentRuntime._style_option_matches)
    _style_model_label = FlexibleAgentRuntime._style_model_label
    _style_preset_label = staticmethod(FlexibleAgentRuntime._style_preset_label)
    _style_prompt_summary = FlexibleAgentRuntime._style_prompt_summary
    _style_keyboard = FlexibleAgentRuntime._style_keyboard
    _style_menu_text = FlexibleAgentRuntime._style_menu_text
    _style_models_text = FlexibleAgentRuntime._style_models_text
    _style_models_keyboard = FlexibleAgentRuntime._style_models_keyboard
    _reply_style_menu = FlexibleAgentRuntime._reply_style_menu
    _reply_style_models = FlexibleAgentRuntime._reply_style_models
    _style_select_model = FlexibleAgentRuntime._style_select_model
    cmd_style = FlexibleAgentRuntime.cmd_style
    callback_style = FlexibleAgentRuntime.callback_style


def _update(*args: str):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=7),
        effective_message=SimpleNamespace(),
        effective_chat=SimpleNamespace(id=7),
        _args=list(args),
    )


async def _run(host: _StyleHost, *args: str) -> str:
    update = _update(*args)
    await host.cmd_style(update, SimpleNamespace(args=list(args)))
    return host.replies[-1]["text"]


def _buttons(host: _StyleHost):
    return [
        button
        for row in host._style_keyboard().inline_keyboard
        for button in row
    ]


def _callbacks(host: _StyleHost) -> list[str]:
    return [button.callback_data for button in _buttons(host)]


def test_menu_lists_configured_models_dynamically(tmp_path):
    host = _StyleHost(tmp_path)

    text = host._style_models_text()
    callbacks = [
        button.callback_data
        for row in host._style_models_keyboard().inline_keyboard
        for button in row
    ]

    assert "DeepSeek · deepseek-chat" in text
    assert "OpenRouter · openai/gpt-x" in text
    # A Provider without a key is not offered as a working choice.
    assert "other-api" not in text
    assert "style:pick:1" in callbacks
    assert "style:pick:3" in callbacks
    assert "style:model:follow" in callbacks


@pytest.mark.asyncio
async def test_switch_on_off_persists_and_shows_in_the_card(tmp_path):
    host = _StyleHost(tmp_path)

    text = await _run(host, "on")

    assert final_style_policy.get_enabled(host) is True
    assert "ON" in text
    assert "style:toggle:off" in _callbacks(host)


@pytest.mark.asyncio
async def test_picking_a_model_by_index_persists_exactly_that_model(tmp_path):
    host = _StyleHost(tmp_path)

    await _run(host, "model", "2")

    settings = final_style_policy.read_settings(host)
    assert settings.model.is_fixed
    assert settings.model.engine == "deepseek-api"
    assert settings.model.model == "deepseek-reasoner"
    assert settings.model.provider_id == "primary"
    assert "deepseek-api:deepseek-reasoner" in host.replies[-1]["text"]


@pytest.mark.asyncio
async def test_picking_a_model_by_name_and_returning_to_follow_main(tmp_path):
    host = _StyleHost(tmp_path)

    await _run(host, "model", "openrouter-api:openai/gpt-x")
    assert final_style_policy.read_settings(host).model.model == "openai/gpt-x"

    await _run(host, "model", "follow")
    assert final_style_policy.read_settings(host).model.mode == "follow_main"


@pytest.mark.asyncio
async def test_unknown_model_is_reported_and_the_list_is_shown(tmp_path):
    host = _StyleHost(tmp_path)

    await _run(host, "model", "no-such-model")

    assert "No configured HERV3 model matches" in host.replies[-2]["text"]
    assert "DeepSeek · deepseek-chat" in host.replies[-1]["text"]


@pytest.mark.asyncio
async def test_presets_are_saved_and_reject_unknown_values(tmp_path):
    host = _StyleHost(tmp_path)

    await _run(host, "length", "concise")
    await _run(host, "detail", "full")
    settings = final_style_policy.read_settings(host)
    assert (settings.length, settings.detail) == ("concise", "full")

    text = await _run(host, "length", "verbose")
    assert "Usage" in text
    assert final_style_policy.read_settings(host).length == "concise"


@pytest.mark.asyncio
async def test_custom_instruction_keeps_its_own_words_and_case(tmp_path):
    host = _StyleHost(tmp_path)

    await _run(host, "prompt", "Only 3 sentences.", "Call", "me", "Boss.")

    settings = final_style_policy.read_settings(host)
    assert settings.custom_prompt == "Only 3 sentences. Call me Boss."

    shown = await _run(host, "prompt")
    assert "Only 3 sentences. Call me Boss." in shown

    await _run(host, "prompt", "clear")
    assert final_style_policy.read_settings(host).custom_prompt == ""


@pytest.mark.asyncio
async def test_reset_clears_preferences_but_keeps_the_switch(tmp_path):
    host = _StyleHost(tmp_path)
    await _run(host, "on")
    await _run(host, "model", "1")
    await _run(host, "length", "detailed")
    await _run(host, "prompt", "Be brief.")

    await _run(host, "reset")

    settings = final_style_policy.read_settings(host)
    assert settings.enabled is True
    assert settings.model.mode == "follow_main"
    assert settings.length == ""
    assert settings.custom_prompt == ""


class _Query:
    def __init__(self, data: str) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=7)
        self.answers: list[dict] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, **kwargs):
        self.answers.append({"text": text, **kwargs})

    async def edit_message_text(self, text, **kwargs):
        self.edits.append({"text": text, **kwargs})


@pytest.mark.asyncio
async def test_button_callbacks_apply_the_same_changes_as_the_command(tmp_path):
    host = _StyleHost(tmp_path)

    query = _Query("style:toggle:on")
    await host.callback_style(SimpleNamespace(callback_query=query), None)
    assert final_style_policy.get_enabled(host) is True
    rendered = [
        button.callback_data
        for row in query.edits[0]["reply_markup"].inline_keyboard
        for button in row
    ]
    assert "style:toggle:off" in rendered

    pick = _Query("style:pick:2")
    await host.callback_style(SimpleNamespace(callback_query=pick), None)
    assert final_style_policy.read_settings(host).model.model == "deepseek-reasoner"

    length = _Query("style:length:concise")
    await host.callback_style(SimpleNamespace(callback_query=length), None)
    assert final_style_policy.read_settings(host).length == "concise"

    view = _Query("style:models:list")
    await host.callback_style(SimpleNamespace(callback_query=view), None)
    assert "DeepSeek · deepseek-chat" in view.edits[-1]["text"]


@pytest.mark.asyncio
async def test_stale_model_button_refreshes_instead_of_choosing_silently(tmp_path):
    host = _StyleHost(tmp_path)

    query = _Query("style:pick:9")
    await host.callback_style(SimpleNamespace(callback_query=query), None)

    assert final_style_policy.read_settings(host).model.mode == "follow_main"
    assert "changed" in (query.answers[0]["text"] or "")


def test_workbench_action_resolves_to_the_same_handler(tmp_path):
    host = _StyleHost(tmp_path)

    resolved = _resolve(host, "style:pick:1")

    assert resolved is not None
    assert resolved[3] == "callback_style"


def test_workbench_projection_turns_the_menu_buttons_into_actions(tmp_path):
    host = _StyleHost(tmp_path)
    rows = [
        [
            {"text": button.text, "button_id": button.callback_data, "disabled": False}
            for button in row
        ]
        for row in host._style_keyboard().inline_keyboard
    ]

    presentation = command_menu_presentation(
        host._style_menu_text(),
        "telegram-html",
        {"menu_id": "menu-1", "rows": rows},
    )

    actions = [
        block
        for block in presentation["content_blocks"]
        if block.get("type") == "action"
    ]
    assert len(actions) == sum(len(row) for row in rows)
    assert any(block["action_id"] == "style:models:list" for block in actions)
# HASHI-Fingerprint: hfp_a00a16c1dbfe47bd85eb32e3789f5dae
