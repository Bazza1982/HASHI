"""Native (Workbench) ``/help`` must answer on an instance with no owner.

The authenticated Workbench command surface drives the native handlers through a
synthetic actor. On an instance without an owner that actor is the placeholder
``0``; rejecting it turned every native ``/help`` into an empty ``messages`` list.
"""

from __future__ import annotations

from types import SimpleNamespace

import orchestrator.flexible_agent_runtime as far
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime


def _runtime(*, authorized_id: int, scoped: bool = True) -> FlexibleAgentRuntime:
    runtime = object.__new__(FlexibleAgentRuntime)
    runtime.name = "qa_grace"
    runtime.config = SimpleNamespace(extra={}, type="flex")
    runtime.global_config = SimpleNamespace(authorized_id=authorized_id)
    runtime._authorized_telegram_ids = set()
    runtime._telegram_scoped_access_enabled = scoped
    return runtime


def test_placeholder_actor_is_admitted_when_no_owner_is_configured() -> None:
    runtime = _runtime(authorized_id=0)

    from orchestrator.native_command_scope import run_native_command

    async def body() -> None:
        assert runtime._is_authorized_user(0) is True

    run_native_command(body)


def test_a_real_actor_is_not_admitted_by_the_placeholder_branch() -> None:
    runtime = _runtime(authorized_id=0)

    assert runtime._is_authorized_user(4242) is False


def test_the_placeholder_branch_needs_the_native_command_surface() -> None:
    runtime = _runtime(authorized_id=0)

    assert runtime._is_authorized_user(0) is False


def test_a_float_zero_is_never_admitted_by_the_placeholder_branch() -> None:
    from orchestrator.native_command_scope import run_native_command

    runtime = _runtime(authorized_id=0)

    async def body() -> None:
        assert runtime._is_authorized_user(0.0) is False
        assert runtime._is_authorized_user(0) is True

    run_native_command(body)


def test_a_configured_owner_keeps_the_placeholder_actor_out() -> None:
    runtime = _runtime(authorized_id=777)

    assert runtime._is_authorized_user(0) is False


def test_non_integer_actors_stay_rejected() -> None:
    runtime = _runtime(authorized_id=0)

    assert runtime._is_authorized_user(None) is False
    assert runtime._is_authorized_user(True) is False


def test_native_help_answers_instead_of_returning_no_messages(monkeypatch) -> None:
    runtime = _runtime(authorized_id=0)
    sent: list[str] = []

    monkeypatch.setattr(
        far.ui_language, "preferred_locale", lambda _runtime, _update: "en"
    )
    runtime.get_bot_commands = lambda *, locale=None: [
        SimpleNamespace(command="help", description="Show help")
    ]
    runtime._is_command_allowed = lambda command: True

    async def _reply(_update, text, **_kwargs):
        sent.append(text)

    runtime._reply_text = _reply

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=0),
        effective_chat=SimpleNamespace(id=0),
    )

    from orchestrator.native_command_scope import run_native_command

    async def body() -> None:
        await runtime.cmd_help(update, SimpleNamespace())

    run_native_command(body)

    assert sent, "/help produced no message for the authenticated native surface"
    assert "help" in sent[0].lower()
