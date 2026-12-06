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

    assert telegram_dispatch_blocked(runtime, "user:555000111") is True
    assert telegram_dispatch_blocked(runtime, "") is True
    # A reply to the person's own Telegram message is not a mirror.
    assert telegram_dispatch_blocked(runtime, "telegram-user:555000111") is False

    _write_instance(tmp_path, mirror=True)
    assert telegram_dispatch_blocked(runtime, "user:555000111") is False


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
            "user:555000111": {"connectors": {"telegram": {"mirror": True}}}
        },
    )

    assert telegram_outbound_blocked(_runtime(tmp_path)) is True


def test_a_legacy_bare_id_cannot_reopen_a_switch_that_is_off(tmp_path):
    _write_preferences(
        tmp_path,
        {
            "555000111": {"connectors": {"telegram": {"mirror": True}}},
            "user:555000111": {"connectors": {"telegram": {"mirror": False}}},
            "__instance__": {"connectors": {"telegram": {"mirror": False}}},
        },
    )

    # Both spellings name the same owner, and the closed state wins.
    for owner in ("555000111", "user:555000111"):
        assert (
            connector_delivery_preferences.get_connector_preference(
                tmp_path, owner, "telegram", "mirror", default=True
            )
            is False
        )

    connector_delivery_preferences.set_connector_preference(
        tmp_path, "555000112", "telegram", "mirror", False
    )
    document = json.loads(
        (tmp_path / "state" / STATE_FILENAME).read_text(encoding="utf-8")
    )

    assert "555000111" not in document["owners"]
    assert "user:555000112" in document["owners"]
    assert (
        document["owners"]["user:555000111"]["connectors"]["telegram"]["mirror"]
        is False
    )


def test_the_closed_state_wins_whichever_spelling_is_stored_first(tmp_path):
    # Bare id first, explicit key second: whatever the file order, "off" wins.
    _write_preferences(
        tmp_path / "bare_first",
        {
            "555000111": {"connectors": {"telegram": {"mirror": False}}},
            "user:555000111": {"connectors": {"telegram": {"mirror": True}}},
        },
    )
    # Explicit key first, bare id second.
    _write_preferences(
        tmp_path / "explicit_first",
        {
            "user:555000111": {"connectors": {"telegram": {"mirror": True}}},
            "555000111": {"connectors": {"telegram": {"mirror": False}}},
        },
    )

    for root in (tmp_path / "bare_first", tmp_path / "explicit_first"):
        for owner in ("555000111", "user:555000111"):
            assert (
                connector_delivery_preferences.get_connector_preference(
                    root, owner, "telegram", "mirror", default=True
                )
                is False
            )


def test_a_legacy_flat_preference_entry_no_longer_poisons_the_document(tmp_path):
    # The old Workbench shape used to raise while parsing, so every read fell
    # back to the permissive default and the switch looked off.
    _write_preferences(tmp_path, {"555000111": {"mirror": True}})

    assert (
        connector_delivery_preferences.get_connector_preference(
            tmp_path, "user:555000111", "telegram", "mirror", default=False
        )
        is True
    )


def test_an_unreadable_document_never_silences_the_instance(tmp_path):
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / STATE_FILENAME).write_text("{not json", encoding="utf-8")

    assert telegram_outbound_blocked(_runtime(tmp_path)) is False

def _notice_kernel(root: Path, config: dict) -> NS:
    return NS(
        global_cfg=NS(project_root=root, bridge_home=root, instance_id="HASHI2"),
        function_workers=NS(_telegram_ingress={}),
        _runtime_map=lambda: {},
        _load_raw_config=lambda: config,
        secrets={"s": "source-test-token"},
    )


@pytest.mark.asyncio
async def test_the_failover_notice_obeys_the_switch_without_any_worker(
    tmp_path, monkeypatch
):
    sent: list[dict] = []

    class DirectBot:
        def __init__(self, token):
            self.token = token

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return NS(message_id=19)

    monkeypatch.setattr("telegram.Bot", DirectBot)
    from orchestrator import telegram_delivery_failover as failover

    config = {
        "global": {"instance_id": "HASHI2"},
        "agents": [
            {
                "name": "source",
                "telegram_token_key": "s",
                "agent_lifecycle_id": "1" * 32,
            }
        ],
    }
    kernel = _notice_kernel(tmp_path, config)

    _write_instance(tmp_path, mirror=True)
    on = await failover.send_runtime_notice(
        kernel,
        source_agent="source",
        operation_id="notice-on",
        notice_kind="final",
        chat_id=-42,
        thread_id=None,
        render_text=lambda name, display: "notice",
    )
    assert on["sent"] is True
    assert len(sent) == 1

    _write_instance(tmp_path, mirror=False)
    off = await failover.send_runtime_notice(
        kernel,
        source_agent="source",
        operation_id="notice-off",
        notice_kind="final",
        chat_id=-42,
        thread_id=None,
        render_text=lambda name, display: "notice",
    )

    assert off["sent"] is False
    assert off.get("reason") == "global_telegram_off"
    assert len(sent) == 1, "a worker-less notice must obey the instance switch"


class _OutboxStore:
    def __init__(self):
        self.claimed: list[dict] = []
        self.completed: list[dict] = []

    def claim_delivery_outbox(self, **kwargs):
        self.claimed.append(kwargs)
        return [{"outbox_id": "o-1", "lease_token": "l-1"}]

    def complete_delivery_outbox(self, **kwargs):
        self.completed.append(kwargs)


@pytest.mark.asyncio
async def test_a_suppressed_long_message_keeps_its_session_record(
    tmp_path, monkeypatch
):
    published: list[dict] = []
    sent: list[dict] = []

    async def capture_local_command_output(runtime, chat_id, text, **kwargs):
        return False

    async def transport(runtime, **kwargs):
        sent.append(kwargs)
        return 0.1, 1

    def publish(runtime, **kwargs):
        published.append(kwargs)
        return {
            "session_id": "session-1",
            "owner_id": "user:555000111",
            "delivery_event_id": "event-1",
        }

    monkeypatch.setattr(
        "orchestrator.admin_local_testing.capture_local_command_output",
        capture_local_command_output,
    )
    monkeypatch.setattr(runtime_delivery, "_send_long_message_transport", transport)
    from orchestrator import runtime_session

    monkeypatch.setattr(
        runtime_session, "request_metadata", lambda runtime, request_id: {}
    )
    monkeypatch.setattr(runtime_session, "publish_frontend_message", publish)

    runtime = _runtime(tmp_path)
    runtime.session_store = _OutboxStore()
    _write_instance(tmp_path, mirror=False)

    outcome: dict = {}
    result = await runtime_delivery.send_long_message(
        runtime,
        chat_id=7,
        text="daily report",
        request_id="req-1",
        purpose="explicit-notification",
        outcome=outcome,
    )

    assert result == (0.0, 0)
    assert sent == [], "nothing may leave the instance while the switch is off"
    assert [item["text"] for item in published] == ["daily report"], (
        "the text must keep its place in this instance"
    )
    assert runtime.session_store.completed == [
        {
            "outbox_id": "o-1",
            "lease_token": "l-1",
            "status": "suppressed",
            "error_code": BLOCKED_BY_GLOBAL_OFF,
        }
    ], "the Event is suppressed, never left pending for a later replay"
    assert outcome == {"status": "suppressed", "reason": BLOCKED_BY_GLOBAL_OFF}


@pytest.mark.asyncio
async def test_a_suppressed_background_notice_is_not_recorded_as_delivered():
    from orchestrator import background_jobs

    class Store:
        def __init__(self):
            self.updates: list[tuple[str, dict]] = []

        def update(self, job_id, **fields):
            self.updates.append((job_id, fields))

    class Fences:
        def current(self, agent):
            return NS(epoch=0, stopped_at=None)

    async def send_long_message(**kwargs):
        kwargs["outcome"].update(
            {"status": "suppressed", "reason": BLOCKED_BY_GLOBAL_OFF}
        )

    runtime = NS(name="momo", send_long_message=send_long_message)
    manager = object.__new__(background_jobs.BackgroundJobManager)
    manager.kernel = NS(runtimes=[runtime])
    manager.store = Store()
    manager.stop_fences = Fences()

    record = background_jobs.BackgroundJobRecord(
        job_id="job-1",
        state="succeeded",
        agent="momo",
        command={"display": "pytest"},
        origin={"chat_id": 7, "request_id": "req-1"},
        policy={},
        process={},
        logs={},
        notification={"notify_on_complete": True},
        created_at="2026-12-07T00:00:00+00:00",
        updated_at="2026-12-07T00:00:00+00:00",
    )

    await manager._notify(record)

    _job_id, fields = manager.store.updates[-1]
    notification = fields["notification"]
    assert notification["delivered"] is False
    assert notification["delivery_suppressed_reason"] == BLOCKED_BY_GLOBAL_OFF
    assert BLOCKED_BY_GLOBAL_OFF in notification["delivery_errors"]

@pytest.mark.asyncio
async def test_the_switch_is_read_after_a_fresh_bot_connects(tmp_path, monkeypatch):
    """A fresh bot that connects while Telegram goes off must not send.

    This entry delivers without a Worker, and a fresh bot's connection is
    asynchronous: the person can run /telegram off global during that handshake,
    so the instance switch is read once more after it and before the send.
    """

    sent: list[dict] = []

    class ConnectingBot:
        def __init__(self, token):
            self.token = token

        async def __aenter__(self):
            # The person switches Telegram off while the bot is connecting.
            _write_instance(tmp_path, mirror=False)
            return self

        async def __aexit__(self, *_args):
            return False

        async def send_message(self, **kwargs):
            sent.append(kwargs)
            return NS(message_id=24)

    monkeypatch.setattr("telegram.Bot", ConnectingBot)
    from orchestrator import telegram_delivery_failover as failover

    config = {
        "global": {"instance_id": "HASHI2"},
        "agents": [
            {
                "name": "source",
                "telegram_token_key": "s",
                "agent_lifecycle_id": "1" * 32,
            }
        ],
    }
    kernel = _notice_kernel(tmp_path, config)
    kernel.secrets = {"s": "source-test-token"}
    _write_instance(tmp_path, mirror=True)

    result = await failover.send_runtime_notice(
        kernel,
        source_agent="source",
        operation_id="notice-connect-switch-flip",
        notice_kind="final",
        chat_id=-42,
        thread_id=None,
        render_text=lambda name, display: "notice",
    )

    assert sent == [], (
        "a fresh bot that connected while Telegram was being switched off must "
        "read the switch again instead of sending"
    )
    assert result["sent"] is False
    assert result.get("reason") == "global_telegram_off"


@pytest.mark.asyncio
async def test_the_switch_is_read_again_before_the_fallback_candidate_sends(
    tmp_path, monkeypatch
):
    """Turning Telegram off during the first attempt must stop the fallback.

    The switch is instance-wide and this notice path delivers without any
    Worker, so the only place that can notice a mid-failover change is the read
    taken just before each candidate actually sends.
    """

    attempts: list[str] = []

    class FailoverBot:
        def __init__(self, token):
            self.token = token

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send_message(self, **kwargs):
            attempts.append(self.token)
            if self.token == "source-test-token":
                # The person runs /telegram off global while this attempt fails.
                _write_instance(tmp_path, mirror=False)
                raise RuntimeError("network gone")
            return NS(message_id=23)

    monkeypatch.setattr("telegram.Bot", FailoverBot)
    from orchestrator import telegram_delivery_failover as failover

    config = {
        "global": {"instance_id": "HASHI2"},
        "agents": [
            {
                "name": "source",
                "telegram_token_key": "s",
                "agent_lifecycle_id": "1" * 32,
            },
            {
                "name": "backup",
                "telegram_token_key": "b",
                "agent_lifecycle_id": "2" * 32,
            },
        ],
    }
    kernel = _notice_kernel(tmp_path, config)
    kernel.secrets = {"s": "source-test-token", "b": "backup-test-token"}
    _write_instance(tmp_path, mirror=True)

    result = await failover.send_runtime_notice(
        kernel,
        source_agent="source",
        operation_id="notice-switch-flip",
        notice_kind="final",
        chat_id=-42,
        thread_id=None,
        render_text=lambda name, display: "notice",
    )

    assert attempts == ["source-test-token"], (
        "the fallback candidate must read the switch again instead of reusing "
        "the value read before the first attempt"
    )
    assert result["sent"] is False
    assert result.get("reason") == "global_telegram_off"
