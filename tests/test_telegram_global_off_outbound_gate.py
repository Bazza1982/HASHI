"""Every outbound Telegram path obeys /telegram off global.

The instance switch already decides Run-level mirror delivery; these cases pin
the same decision on the paths that used to trust their own purpose label:
long-message sends, the explicit-send tools, claimed Event dispatch and the
failover runtime notice.  They also pin the owner-key normalisation that stops a
legacy bare Telegram id from re-opening the switch.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from orchestrator import connector_delivery_preferences, runtime_delivery
from orchestrator.connector_delivery_preferences import STATE_FILENAME
from orchestrator.telegram_outbound_gate import (
    BLOCKED_BY_GLOBAL_OFF,
    telegram_dispatch_blocked,
    telegram_outbound_blocked,
)
from tools import builtins


def _write_preferences(root: Path, owners: dict, *, revision: int = 3) -> None:
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / STATE_FILENAME).write_text(
        json.dumps({"schema_version": 1, "revision": revision, "owners": owners}),
        encoding="utf-8",
    )


def _write_instance(root: Path, *, mirror: bool, extra_owners: dict | None = None) -> None:
    owners = {
        "__instance__": {"connectors": {"telegram": {"mirror": mirror}}},
    }
    owners.update(extra_owners or {})
    _write_preferences(root, owners)


def _runtime(root: Path) -> NS:
    app = NS(bot=NS(messages=[]))
    return NS(
        global_config=NS(
            bridge_home=root,
            project_root=root,
            instance_id="HASHI1",
            config_path=root / "agents.json",
        ),
        app=app,
        name="test-agent",
        telegram_connected=True,
        send_long_message=lambda *args, **kwargs: None,
    )


@pytest.mark.asyncio
async def test_an_outbound_long_message_never_reaches_telegram_while_the_switch_is_off(
    tmp_path, monkeypatch
):
    sent: list[dict] = []

    async def transport(runtime, **kwargs):
        sent.append(kwargs)
        return 0.1, 1

    monkeypatch.setattr(runtime_delivery, "_send_long_message_transport", transport)
    runtime = _runtime(tmp_path)

    # Baseline: the same call delivers while the instance switch is on.
    assert telegram_outbound_blocked(runtime) is False
    await runtime_delivery.send_long_message(
        runtime, chat_id=7, text="hello", purpose="explicit-notification"
    )
    assert len(sent) == 1

    _write_instance(tmp_path, mirror=False)
    assert telegram_outbound_blocked(runtime) is True
    outcome = await runtime_delivery.send_long_message(
        runtime, chat_id=7, text="hello again", purpose="explicit-notification"
    )

    assert outcome == (0.0, 0)
    assert len(sent) == 1, "the switch must stop the send, not just report it"


@pytest.mark.asyncio
async def test_the_explicit_send_tools_report_the_global_off_block(tmp_path):
    runtime = _runtime(tmp_path)
    _write_instance(tmp_path, mirror=False)
    attachment = tmp_path / "report.txt"
    attachment.write_text("report", encoding="utf-8")

    text_result = await builtins.execute_telegram_send(
        {"text": "hello", "chat_id": 7}, {}, audit_context={"_runtime": runtime}
    )
    file_result = await builtins.execute_telegram_send_file(
        {"path": str(attachment), "chat_id": 7},
        {},
        access_root=tmp_path,
        workspace_dir=tmp_path,
        audit_context={"_runtime": runtime},
    )

    assert BLOCKED_BY_GLOBAL_OFF in text_result
    assert BLOCKED_BY_GLOBAL_OFF in file_result
    assert runtime.app.bot.messages == []


@pytest.mark.asyncio
async def test_the_same_tool_is_not_reported_as_blocked_while_the_switch_is_on(tmp_path):
    runtime = _runtime(tmp_path)
    _write_instance(tmp_path, mirror=True)

    result = await builtins.execute_telegram_send(
        {"text": "hello", "chat_id": 7},
        {},
        audit_context={"_runtime": runtime},
    )

    assert BLOCKED_BY_GLOBAL_OFF not in result


def test_a_notification_event_is_suppressed_but_a_conversation_reply_is_not(tmp_path):
    runtime = _runtime(tmp_path)
    _write_instance(tmp_path, mirror=False)

    assert telegram_dispatch_blocked(runtime, "user:7430217666") is True
    assert telegram_dispatch_blocked(runtime, "") is True
    # A reply to the person's own Telegram message is not a mirror.
    assert telegram_dispatch_blocked(runtime, "telegram-user:7430217666") is False

    _write_instance(tmp_path, mirror=True)
    assert telegram_dispatch_blocked(runtime, "user:7430217666") is False


def test_the_instance_switch_still_wins_over_an_always_on_agent(tmp_path):
    """Precondition pin: the switch is instance-wide; no Agent re-opens it.

    ``tests/test_telegram_global_mirror.py::test_global_off_overrides_always_on_and_restores_per_agent_settings``
    owns the admission-side proof; this pins the same rule at the outbound gate.
    """

    (tmp_path / "agents.json").write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "id": "momo",
                        "name": "Momo",
                        "workspace_dir": "momo",
                        "telegram_mirror_policy": "always_on",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    _write_instance(
        tmp_path,
        mirror=False,
        extra_owners={
            "user:7430217666": {"connectors": {"telegram": {"mirror": True}}}
        },
    )

    assert telegram_outbound_blocked(_runtime(tmp_path)) is True


def test_a_legacy_bare_id_cannot_reopen_a_switch_that_is_off(tmp_path):
    _write_preferences(
        tmp_path,
        {
            "7430217666": {"connectors": {"telegram": {"mirror": True}}},
            "user:7430217666": {"connectors": {"telegram": {"mirror": False}}},
            "__instance__": {"connectors": {"telegram": {"mirror": False}}},
        },
    )

    # Both spellings name the same owner, and the closed state wins.
    for owner in ("7430217666", "user:7430217666"):
        assert (
            connector_delivery_preferences.get_connector_preference(
                tmp_path, owner, "telegram", "mirror", default=True
            )
            is False
        )

    connector_delivery_preferences.set_connector_preference(
        tmp_path, "4730217666", "telegram", "mirror", False
    )
    document = json.loads(
        (tmp_path / "state" / STATE_FILENAME).read_text(encoding="utf-8")
    )

    assert "7430217666" not in document["owners"]
    assert "user:4730217666" in document["owners"]
    assert (
        document["owners"]["user:7430217666"]["connectors"]["telegram"]["mirror"]
        is False
    )


def test_the_closed_state_wins_whichever_spelling_is_stored_first(tmp_path):
    # Bare id first, explicit key second: whatever the file order, "off" wins.
    _write_preferences(
        tmp_path / "bare_first",
        {
            "7430217666": {"connectors": {"telegram": {"mirror": False}}},
            "user:7430217666": {"connectors": {"telegram": {"mirror": True}}},
        },
    )
    # Explicit key first, bare id second.
    _write_preferences(
        tmp_path / "explicit_first",
        {
            "user:7430217666": {"connectors": {"telegram": {"mirror": True}}},
            "7430217666": {"connectors": {"telegram": {"mirror": False}}},
        },
    )

    for root in (tmp_path / "bare_first", tmp_path / "explicit_first"):
        for owner in ("7430217666", "user:7430217666"):
            assert (
                connector_delivery_preferences.get_connector_preference(
                    root, owner, "telegram", "mirror", default=True
                )
                is False
            )


def test_a_legacy_flat_preference_entry_no_longer_poisons_the_document(tmp_path):
    # The old Workbench shape used to raise while parsing, so every read fell
    # back to the permissive default and the switch looked off.
    _write_preferences(tmp_path, {"7430217666": {"mirror": True}})

    assert (
        connector_delivery_preferences.get_connector_preference(
            tmp_path, "user:7430217666", "telegram", "mirror", default=False
        )
        is True
    )


def test_an_unreadable_document_never_silences_the_instance(tmp_path):
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / STATE_FILENAME).write_text("{not json", encoding="utf-8")

    assert telegram_outbound_blocked(_runtime(tmp_path)) is False
