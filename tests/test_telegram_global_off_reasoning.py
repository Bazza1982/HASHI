"""Instance-wide ``/telegram off`` also covers a Run with no frozen route.

A thinking or commentary flush, and the synthesized network-auto-resume turn,
reach Telegram without a delivery route of their own.  The mirror check used to
answer ``True`` for that shape before reading any switch, so
``/telegram off global`` still leaked reasoning and commentary to Telegram.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from orchestrator import runtime_delivery, telegram_actor_scope
from orchestrator.connector_delivery_preferences import (
    set_connector_preference,
    set_instance_preference,
)
from orchestrator.frontend_delivery import (
    RUN_DELIVERY_ROUTE_METADATA_KEY,
    freeze_run_delivery_route,
    telegram_mirror_allowed_for_run,
)

OWNER = "user:8299708872"
CHAT_ID = 8299708872
QUIET = NS(info=lambda *_a, **_k: None, warning=lambda *_a, **_k: None)

_CONFIG = """
{
  "global": {"authorized_id": 8299708872},
  "agents": [
    {"name": "fixture-agent", "workspace_dir": "workspaces/fixture",
     "type": "flex", "is_active": true}
  ]
}
"""


class _Bot:
    def __init__(self):
        self.messages: list[dict] = []
        self._next_message_id = 100

    async def send_message(self, **kwargs):
        self.messages.append(kwargs)
        self._next_message_id += 1
        return NS(message_id=self._next_message_id)

    async def send_chat_action(self, **_kwargs):
        return None


def _runtime(tmp_path: Path) -> NS:
    config_path = tmp_path / "agents.json"
    config_path.write_text(_CONFIG, encoding="utf-8")
    runtime = NS(
        name="fixture-agent",
        app=NS(bot=_Bot()),
        config=NS(active_backend="codex-cli", telegram_token_key="fixture", extra={}),
        global_config=NS(
            bridge_home=tmp_path,
            config_path=str(config_path),
            authorized_id=CHAT_ID,
            instance_id="TELEGRAM_GLOBAL_OFF_REASONING",
            project_root=tmp_path,
        ),
        logger=QUIET,
        telegram_logger=QUIET,
        telegram_connected=True,
        session_dir=tmp_path,
        workspace_dir=tmp_path,
        token="token-fixture-agent",
        _notify_enabled=False,
    )
    runtime._request_meta_by_id = {}
    return runtime


async def _flush(runtime: NS, request_id: str, purpose: str, text: str) -> None:
    await runtime_delivery.send_long_message(
        runtime, chat_id=CHAT_ID, text=text, request_id=request_id, purpose=purpose,
    )


@pytest.mark.asyncio
async def test_reasoning_and_commentary_stop_at_the_instance_switch(tmp_path):
    """The reported leak: a route-less turn still mirrored reasoning."""

    runtime = _runtime(tmp_path)
    # A recovery turn is queued with the failed turn's metadata and no route.
    runtime._request_meta_by_id = {
        "req-recovery": {"request_id": "req-recovery", "owner_id": OWNER}
    }

    await _flush(runtime, "req-recovery", "think", "plan before")
    await _flush(runtime, "req-recovery", "task_commentary", "commentary before")
    assert len(runtime.app.bot.messages) == 2

    set_instance_preference(tmp_path, "telegram", "mirror", False)
    await _flush(runtime, "req-recovery", "think", "plan while off")
    await _flush(runtime, "req-recovery", "task_commentary", "commentary while off")
    assert len(runtime.app.bot.messages) == 2

    set_instance_preference(tmp_path, "telegram", "mirror", True)
    await _flush(runtime, "req-recovery", "think", "plan after")
    assert len(runtime.app.bot.messages) == 3

    # A network auto-resume notice takes the same route-less, request-less shape.
    set_instance_preference(tmp_path, "telegram", "mirror", False)
    await runtime_delivery.send_long_message(
        runtime, chat_id=CHAT_ID, text="network restored", purpose="network-auto-resume",
    )
    assert len(runtime.app.bot.messages) == 3


@pytest.mark.asyncio
async def test_a_route_less_run_obeys_the_owner_switch(tmp_path):
    runtime = _runtime(tmp_path)
    runtime._request_meta_by_id = {
        "req-owner": {"request_id": "req-owner", "owner_id": OWNER}
    }

    assert telegram_mirror_allowed_for_run(runtime, "req-owner") is True

    set_connector_preference(tmp_path, OWNER, "telegram", "mirror", False)
    assert telegram_mirror_allowed_for_run(runtime, "req-owner") is False
    # Another owner's default is untouched by this owner's switch.
    assert telegram_mirror_allowed_for_run(runtime, "req-owner", owner_id="user:7") is True


@pytest.mark.asyncio
async def test_a_run_that_lost_its_owner_is_judged_by_the_resolved_owner(tmp_path):
    """The transport must check the owner it resolved, not the optional field."""

    runtime = _runtime(tmp_path)
    route = freeze_run_delivery_route(
        message_source_id="api",
        session_surface="workbench",
        session_channel_key="default",
        chat_id=CHAT_ID,
        telegram_requested=True,
    )
    # The Run kept its route but lost its owner: only the Telegram actor knows it.
    runtime._request_meta_by_id = {
        "req-actor": {
            "request_id": "req-actor",
            "request_metadata": {RUN_DELIVERY_ROUTE_METADATA_KEY: route},
        }
    }
    set_connector_preference(tmp_path, OWNER, "telegram", "mirror", False)

    actor = telegram_actor_scope.TelegramActorScope(
        runtime=runtime, user_id=CHAT_ID, owner_id=OWNER, is_primary=True, is_global=False,
    )
    token = telegram_actor_scope._current_actor.set(actor)
    try:
        await _flush(runtime, "req-actor", "think", "plan while the owner is off")
        assert runtime.app.bot.messages == []

        set_connector_preference(tmp_path, OWNER, "telegram", "mirror", True)
        await _flush(runtime, "req-actor", "think", "plan once the owner is back")
        assert len(runtime.app.bot.messages) == 1
    finally:
        telegram_actor_scope._current_actor.reset(token)
