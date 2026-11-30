import asyncio
import hashlib
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, constants
from telegram.error import RetryAfter

from orchestrator import runtime_delivery
from orchestrator.telegram_delivery_state import telegram_bot_fingerprint


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_rate_limit_recovery_failure_keeps_connector_meaning_and_wait(monkeypatch, locale):
    from orchestrator import ui_language
    from orchestrator.telegram_delivery_errors import TelegramRateLimitRecoveryError

    runtime = SimpleNamespace(config=SimpleNamespace(active_backend="codex-cli"))
    item = SimpleNamespace(chat_id=123, owner_id="123")
    monkeypatch.setattr(ui_language, "preferred_locale", lambda *a, **k: locale)
    failure = TelegramRateLimitRecoveryError(retry_after_s=5)
    fields = runtime_delivery.runtime_exception_fields(runtime, item, failure)
    public = fields["public_failure"]
    assert fields["error_retryable"] is False
    assert fields["retry_after_s"] == 5
    assert public["retry_action"] == "inspect_failure"
    assert public["error_code"] == failure.code
    assert public["text"].startswith(
        "⚠️ " + ui_language.tr("error.telegram_delivery_header", locale=locale)
    )
    assert "5" in public["text"] and failure.code in public["text"]
    assert ui_language.tr(
        "error.backend_header", locale=locale, backend="codex-cli"
    ) not in public["text"]


class _Logger:
    def __init__(self):
        self.messages = []

    def info(self, message):
        self.messages.append(("info", message))

    def warning(self, message):
        self.messages.append(("warning", message))


class _Bot:
    def __init__(self, *, error=None):
        self.messages = []
        self.media = []
        self.actions = []
        self.error = error
        self._next_message_id = 100

    async def send_message(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.messages.append(kwargs)
        self._next_message_id += 1
        return SimpleNamespace(message_id=self._next_message_id)

    async def _send_media(self, media_type, **kwargs):
        if self.error is not None:
            raise self.error
        field = {
            "photo": "photo",
            "video": "video",
            "audio": "audio",
            "voice": "voice",
            "document": "document",
        }[media_type]
        handle = kwargs.pop(field)
        self.media.append(
            {
                "type": media_type,
                "filename": Path(handle.name).name,
                "payload": handle.read(),
                **kwargs,
            }
        )
        self._next_message_id += 1
        return SimpleNamespace(message_id=self._next_message_id)

    async def send_photo(self, **kwargs):
        return await self._send_media("photo", **kwargs)

    async def send_video(self, **kwargs):
        return await self._send_media("video", **kwargs)

    async def send_audio(self, **kwargs):
        return await self._send_media("audio", **kwargs)

    async def send_voice(self, **kwargs):
        return await self._send_media("voice", **kwargs)

    async def send_document(self, **kwargs):
        return await self._send_media("document", **kwargs)

    async def send_chat_action(self, **kwargs):
        self.actions.append(kwargs)


def _runtime(tmp_path: Path, *, connected: bool = True, bot_error=None):
    bot = _Bot(error=bot_error)
    return SimpleNamespace(
        app=SimpleNamespace(bot=bot),
        config=SimpleNamespace(
            active_backend="codex-cli",
            telegram_token_key="test-agent",
            extra={"agent_lifecycle_id": "a" * 32},
        ),
        global_config=SimpleNamespace(project_root=tmp_path, instance_id="HASHI1"),
        logger=_Logger(),
        name="test-agent",
        token="token-test-agent",
        session_dir=tmp_path,
        telegram_connected=connected,
        telegram_logger=_Logger(),
        workspace_dir=tmp_path,
        _notify_enabled=False,
    )


def test_telegram_inline_keyboard_round_trips_through_standard_actions(tmp_path):
    runtime = _runtime(tmp_path)
    context = runtime_delivery.telegram_presentation_context(
        text="<b>Choose</b>",
        content_format="telegram-html",
        presentation_channel="command",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Continue", callback_data="example:continue"
                    ),
                    InlineKeyboardButton("Read", url="https://example.org"),
                ]
            ]
        ),
    )
    blocks = context["frontend_presentation"]["content_blocks"]
    assert blocks[0] == {"type": "text", "text": "Choose", "format": "plain"}
    assert [block["type"] for block in blocks[1:]] == ["action", "action"]
    event = {
        "content_blocks": blocks,
    }

    rendered = runtime_delivery.telegram_reply_markup_for_event(runtime, event)

    assert rendered is not None
    assert [button.text for button in rendered.inline_keyboard[0]] == [
        "Continue",
        "Read",
    ]
    assert rendered.inline_keyboard[0][0].callback_data == "example:continue"
    assert rendered.inline_keyboard[0][1].url == "https://example.org"


@pytest.mark.asyncio
async def test_managed_short_send_projects_buttons_and_records_acceptance(
    tmp_path, monkeypatch
):
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    runtime = _runtime(tmp_path)
    runtime.global_config.authorized_id = 7

    async def accepted_without_transport_id(**kwargs):
        runtime.app.bot.messages.append(kwargs)
        return SimpleNamespace()

    async def not_blocked(*_args, **_kwargs):
        return False

    runtime.app.bot.send_message = accepted_without_transport_id
    monkeypatch.setattr(
        "orchestrator.flexible_agent_runtime.apply_disable_notification_default",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "orchestrator.flexible_agent_runtime.telegram_delivery_failover.handle_blocked_send",
        not_blocked,
    )
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Continue", callback_data="example:continue")]]
    )

    result = await FlexibleAgentRuntime._send_text(
        runtime,
        7,
        "<b>Choose</b>",
        parse_mode="HTML",
        reply_markup=markup,
        _request_id="req-short-button",
        _purpose="command-result",
    )

    assert result is not None
    assert len(runtime.app.bot.messages) == 1
    sent = runtime.app.bot.messages[0]
    assert sent["text"] == "<b>Choose</b>"
    assert sent["reply_markup"] is not markup
    assert sent["reply_markup"].inline_keyboard[0][0].callback_data == (
        "example:continue"
    )
    session = runtime.session_store.resolve_primary_session(
        owner_id="user:7", agent_id="test-agent"
    )
    event = next(
        item
        for item in runtime.session_store.events(
            session["session_id"], owner_id="user:7"
        )
        if item["kind"] == "frontend.message.recorded"
    )
    from orchestrator.frontend_dispatch import project_claimed_frontend_event

    projected = project_claimed_frontend_event(
        runtime.session_store,
        event,
        session_id=session["session_id"],
        owner_id="user:7",
    )
    assert any(block["type"] == "action" for block in projected["content_blocks"])
    receipts = runtime.session_store.frontend_delivery_receipts(
        session_id=session["session_id"],
        owner_id="user:7",
        event_id=event["event_id"],
    )
    assert receipts[0]["status"] == "accepted"
    assert receipts[0]["proof"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_telegram", [False, True])
async def test_short_run_message_respects_current_mirror_setting(tmp_path, primary_telegram):
    from orchestrator.connector_delivery_preferences import set_connector_preference
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.frontend_delivery import freeze_run_delivery_route

    runtime = _runtime(tmp_path)
    runtime.global_config.authorized_id = 7
    runtime.global_config.bridge_home = tmp_path
    route = freeze_run_delivery_route(
        message_source_id="telegram" if primary_telegram else "api",
        session_surface="telegram" if primary_telegram else "workbench",
        session_channel_key="default",
        chat_id=7,
        telegram_requested=True,
    )
    runtime._request_meta_by_id = {
        "req-short": {
            "request_id": "req-short",
            "owner_id": "user:7",
            "request_metadata": {"owner_id": "user:7", "_run_delivery_route": route},
        }
    }
    set_connector_preference(tmp_path, "user:7", "telegram", "mirror", False)

    result = await FlexibleAgentRuntime._send_text(
        runtime, 7, "progress", _request_id="req-short", _purpose="commentary"
    )

    assert bool(result) is primary_telegram
    assert len(runtime.app.bot.messages) == int(primary_telegram)


@pytest.mark.asyncio
@pytest.mark.parametrize("disable_during_synthesis", [False, True])
async def test_voice_mirror_stops_without_false_failure(tmp_path, monkeypatch, disable_during_synthesis):
    from unittest.mock import AsyncMock
    from orchestrator.connector_delivery_preferences import set_connector_preference
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.frontend_delivery import freeze_run_delivery_route
    from orchestrator import ui_language

    runtime = _runtime(tmp_path)
    runtime.global_config.authorized_id = 7
    runtime.global_config.bridge_home = tmp_path
    route = freeze_run_delivery_route(message_source_id="api", session_surface="workbench",
                                      session_channel_key="default", chat_id=7, telegram_requested=True)
    runtime._request_meta_by_id = {"req-voice": {"request_id": "req-voice", "owner_id": "user:7",
        "request_metadata": {"owner_id": "user:7", "_run_delivery_route": route}}}
    set_connector_preference(tmp_path, "user:7", "telegram", "mirror", disable_during_synthesis)
    async def synthesize(*_args, **_kwargs):
        set_connector_preference(tmp_path, "user:7", "telegram", "mirror", False)
        return SimpleNamespace()
    runtime.voice_manager = SimpleNamespace(synthesize_reply=AsyncMock(side_effect=synthesize))
    errors = []
    runtime._mark_error = errors.append
    monkeypatch.setattr(ui_language, "preferred_locale", lambda *_args: "en")

    result = await FlexibleAgentRuntime._send_voice_reply_result(runtime, 7, "voice", "req-voice")
    assert result.code == "telegram_mirror_disabled"
    assert not errors and not runtime.app.bot.media
    assert runtime.voice_manager.synthesize_reply.await_count == int(disable_during_synthesis)


@pytest.mark.asyncio
async def test_send_long_message_skips_when_telegram_disconnected(tmp_path):
    runtime = _runtime(tmp_path, connected=False)

    elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="hello",
        request_id="req-1",
    )

    assert (elapsed, chunks) == (0.0, 0)
    assert runtime.app.bot.messages == []
    assert "Telegram disconnected" in runtime.logger.messages[0][1]


@pytest.mark.asyncio
async def test_telegram_adapter_persists_endpoint_receipt_for_canonical_event(
    tmp_path, monkeypatch
):
    from orchestrator.frontend_connector_registry import endpoint_id_for
    from orchestrator.session_store import SessionStore

    store = SessionStore(
        tmp_path / "state" / "sessions.sqlite3",
        instance_id="HASHI1",
    )
    owner = "user:7"
    session = store.ensure_default_session(owner_id=owner, agent_id="test-agent")
    message = store.append_presentation_message(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="test-agent",
        role="assistant",
        text="meter card",
        source="meter-cost",
        idempotency_key="meter:req-receipt",
        presentation_channel="meter",
    )
    runtime = _runtime(tmp_path)
    runtime.session_store = store
    audit_records = []
    runtime.canonical_audit = SimpleNamespace(
        record=lambda *args, **kwargs: audit_records.append((args, kwargs))
    )

    async def send_message(**kwargs):
        runtime.app.bot.messages.append(kwargs)
        return SimpleNamespace(message_id=9876)

    async def no_wait(*_args, **_kwargs):
        return None

    async def not_blocked(*_args, **_kwargs):
        return False

    runtime.app.bot.send_message = send_message
    monkeypatch.setattr(runtime_delivery.runtime_delivery_order, "wait_for_turn", no_wait)
    monkeypatch.setattr(
        runtime_delivery.telegram_delivery_failover,
        "handle_blocked_send",
        not_blocked,
    )

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=99,
        text="meter card",
        request_id="req-meter",
        purpose="meter-cost",
        frontend_event_id=message["delivery_event_id"],
        frontend_session_id=session["session_id"],
        frontend_owner_id=owner,
    )

    receipts = store.frontend_delivery_receipts(
        session_id=session["session_id"],
        owner_id=owner,
        event_id=message["delivery_event_id"],
    )
    assert chunks == 1
    assert len(receipts) == 1
    assert receipts[0]["endpoint_id"] == endpoint_id_for(
        "telegram",
        ingress_transport="telegram",
        channel_key="99",
    )
    assert receipts[0]["status"] == "delivered"
    assert receipts[0]["proof"]["type"] == "telegram-api-accepted"
    assert receipts[0]["endpoint_id"] != "99"
    assert receipts[0]["proof"]["value"] != "99"
    assert "chat_id" not in receipts[0]
    audit_payload = audit_records[0][0][1]
    assert audit_payload["connector_id"] == "telegram"
    assert audit_payload["endpoint_id"] == receipts[0]["endpoint_id"]
    assert audit_payload["content_sha256"] == hashlib.sha256(
        b"meter card"
    ).hexdigest()
    assert "chat_id" not in audit_payload
    assert "text" not in audit_payload
    assert "meter card" not in str(audit_records)
    reference = store.resolve_frontend_transport_reference(
        session_id=session["session_id"],
        owner_id=owner,
        connector_id="telegram",
        endpoint_id=receipts[0]["endpoint_id"],
        transport_message_id="9876",
    )
    assert reference == {
        "event_id": message["delivery_event_id"],
        "message_id": message["message_id"],
        "role": "assistant",
        "text": "meter card",
        "created_at": message["created_at"],
    }


@pytest.mark.asyncio
async def test_canonical_background_reply_uses_outbox_and_does_not_double_send(
    tmp_path, monkeypatch
):
    from orchestrator.frontend_delivery import freeze_run_delivery_route
    from orchestrator.session_store import SessionStore

    store = SessionStore(
        tmp_path / "state" / "sessions.sqlite3",
        instance_id="HASHI1",
    )
    owner = "user:7"
    session = store.ensure_default_session(owner_id=owner, agent_id="test-agent")
    route = freeze_run_delivery_route(
        message_source_id="telegram",
        session_surface="telegram",
        session_channel_key="7",
        chat_id=7,
        telegram_requested=False,
    )
    accepted = store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="test-agent",
        request_id="req-outbox-send",
        text="question",
        source="telegram",
        idempotency_key="outbox-send-key",
        delivery_route=route,
    )
    store.mark_request_running(accepted.request_id, worker_id="test-worker")
    store.finish_request(
        accepted.request_id,
        success=True,
        assistant_text="answer",
    )
    runtime = _runtime(tmp_path)
    runtime.session_store = store
    runtime.global_config.authorized_id = 7

    async def no_wait(*_args, **_kwargs):
        return None

    async def not_blocked(*_args, **_kwargs):
        return False

    monkeypatch.setattr(runtime_delivery.runtime_delivery_order, "wait_for_turn", no_wait)
    monkeypatch.setattr(
        runtime_delivery.telegram_delivery_failover,
        "handle_blocked_send",
        not_blocked,
    )

    first = await runtime_delivery.send_long_message(
        runtime,
        chat_id=7,
        text="answer",
        request_id=accepted.request_id,
        purpose="bg-response",
        frontend_outbox=True,
    )
    replay = await runtime_delivery.send_long_message(
        runtime,
        chat_id=7,
        text="answer",
        request_id=accepted.request_id,
        purpose="bg-response",
        frontend_outbox=True,
    )

    assert first[1] == 1
    assert replay == (0.0, 0)
    assert len(runtime.app.bot.messages) == 1
    event = next(
        item for item in store.events(session["session_id"], owner_id=owner)
        if item["kind"] == "run.completed"
    )
    receipt = store.frontend_delivery_receipts(
        session_id=session["session_id"],
        owner_id=owner,
        event_id=event["event_id"],
    )
    assert len(receipt) == 1
    assert receipt[0]["status"] == "delivered"
    with store._connection() as connection:
        state = connection.execute(
            "SELECT state FROM delivery_outbox WHERE event_id=?",
            (event["event_id"],),
        ).fetchone()[0]
    assert state == "completed"


@pytest.mark.asyncio
async def test_disabled_mirror_suppresses_persisted_outbox_after_worker_metadata_is_lost(
    tmp_path, monkeypatch
):
    from orchestrator.connector_delivery_preferences import set_connector_preference
    from orchestrator.frontend_delivery import freeze_run_delivery_route
    from orchestrator.session_store import SessionStore

    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1")
    owner = "user:7"
    session = store.ensure_default_session(owner_id=owner, agent_id="test-agent")
    route = freeze_run_delivery_route(
        message_source_id="api", session_surface="workbench",
        session_channel_key="default", chat_id=7, telegram_requested=True,
    )
    accepted = store.accept_run(
        session_id=session["session_id"], owner_id=owner, agent_id="test-agent",
        request_id="req-disabled-mirror", text="question", source="api",
        idempotency_key="disabled-mirror-key", delivery_route=route,
    )
    store.mark_request_running(accepted.request_id, worker_id="test-worker")
    store.finish_request(accepted.request_id, success=True, assistant_text="answer")
    runtime = _runtime(tmp_path)
    runtime.session_store = store
    runtime.global_config.authorized_id = 7
    runtime.global_config.bridge_home = tmp_path
    set_connector_preference(tmp_path, owner, "telegram", "mirror", False)

    async def no_wait(*_args, **_kwargs):
        return None

    async def not_blocked(*_args, **_kwargs):
        return False

    monkeypatch.setattr(runtime_delivery.runtime_delivery_order, "wait_for_turn", no_wait)
    monkeypatch.setattr(runtime_delivery.telegram_delivery_failover, "handle_blocked_send", not_blocked)

    result = await runtime_delivery.send_long_message(
        runtime, chat_id=7, text="answer", request_id=accepted.request_id,
        purpose="response", frontend_outbox=True,
    )
    assert result[1] == 0
    assert runtime.app.bot.messages == []
    event = next(
        entry for entry in store.events(session["session_id"], owner_id=owner)
        if entry["kind"] == "run.completed"
    )
    receipts = store.frontend_delivery_receipts(
        session_id=session["session_id"], owner_id=owner, event_id=event["event_id"]
    )
    assert [receipt["status"] for receipt in receipts] == ["skipped"]
    with store._connection() as connection:
        row = connection.execute(
            "SELECT state FROM connector_delivery_tasks WHERE event_id=? AND connector_id='telegram'",
            (event["event_id"],),
        ).fetchone()
    assert row[0] == "suppressed"


@pytest.mark.asyncio
async def test_canonical_transport_exception_is_unknown_and_never_replayed(
    tmp_path, monkeypatch
):
    from orchestrator.frontend_delivery import freeze_run_delivery_route
    from orchestrator.session_store import SessionStore

    store = SessionStore(
        tmp_path / "state" / "sessions.sqlite3",
        instance_id="HASHI1",
    )
    owner = "user:7"
    session = store.ensure_default_session(owner_id=owner, agent_id="test-agent")
    route = freeze_run_delivery_route(
        message_source_id="telegram",
        session_surface="telegram",
        session_channel_key="7",
        chat_id=7,
        telegram_requested=False,
    )
    accepted = store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="test-agent",
        request_id="req-outcome-unknown",
        text="question",
        source="telegram",
        idempotency_key="outcome-unknown-key",
        delivery_route=route,
    )
    store.mark_request_running(accepted.request_id, worker_id="test-worker")
    store.finish_request(
        accepted.request_id,
        success=True,
        assistant_text="answer",
    )
    runtime = _runtime(tmp_path)
    runtime.session_store = store
    runtime.global_config.authorized_id = 7
    attempts = []

    async def uncertain_send(**kwargs):
        attempts.append(kwargs)
        raise RuntimeError("connection lost after write")

    async def no_wait(*_args, **_kwargs):
        return None

    async def not_blocked(*_args, **_kwargs):
        return False

    runtime.app.bot.send_message = uncertain_send
    monkeypatch.setattr(runtime_delivery.runtime_delivery_order, "wait_for_turn", no_wait)
    monkeypatch.setattr(
        runtime_delivery.telegram_delivery_failover,
        "handle_blocked_send",
        not_blocked,
    )

    with pytest.raises(RuntimeError, match="connection lost"):
        await runtime_delivery.send_long_message(
            runtime,
            chat_id=7,
            text="answer",
            request_id=accepted.request_id,
            purpose="bg-response",
            frontend_outbox=True,
        )

    assert len(attempts) == 1
    event = next(
        item
        for item in store.events(session["session_id"], owner_id=owner)
        if item["kind"] == "run.completed"
    )
    with store._connection() as connection:
        task = connection.execute(
            "SELECT state, attempt_count FROM connector_delivery_tasks WHERE event_id=?",
            (event["event_id"],),
        ).fetchone()
    assert (task["state"], task["attempt_count"]) == ("unknown", 1)

    replay = await runtime_delivery.send_long_message(
        runtime,
        chat_id=7,
        text="answer",
        request_id=accepted.request_id,
        purpose="bg-response",
        frontend_outbox=True,
    )
    assert replay == (0.0, 0)
    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_canonical_telegram_delivery_ignores_untrusted_text_copy(
    tmp_path, monkeypatch
):
    from orchestrator.frontend_delivery import freeze_run_delivery_route
    from orchestrator.session_store import SessionStore

    store = SessionStore(
        tmp_path / "state" / "sessions.sqlite3",
        instance_id="HASHI1",
    )
    owner = "user:7"
    session = store.ensure_default_session(owner_id=owner, agent_id="test-agent")
    accepted = store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="test-agent",
        request_id="req-canonical-content",
        text="question",
        source="telegram",
        idempotency_key="canonical-content-key",
        delivery_route=freeze_run_delivery_route(
            message_source_id="telegram",
            session_surface="telegram",
            session_channel_key="7",
            chat_id=7,
            telegram_requested=False,
        ),
    )
    store.mark_request_running(accepted.request_id, worker_id="test-worker")
    store.finish_request(
        accepted.request_id,
        success=True,
        assistant_text="**canonical answer**",
    )
    runtime = _runtime(tmp_path)
    runtime.session_store = store
    runtime.global_config.authorized_id = 7

    async def no_wait(*_args, **_kwargs):
        return None

    async def not_blocked(*_args, **_kwargs):
        return False

    monkeypatch.setattr(runtime_delivery.runtime_delivery_order, "wait_for_turn", no_wait)
    monkeypatch.setattr(
        runtime_delivery.telegram_delivery_failover,
        "handle_blocked_send",
        not_blocked,
    )

    await runtime_delivery.send_long_message(
        runtime,
        chat_id=7,
        text="untrusted callback copy",
        request_id=accepted.request_id,
        purpose="bg-response",
        frontend_outbox=True,
    )

    assert len(runtime.app.bot.messages) == 1
    assert runtime.app.bot.messages[0]["text"] == "<b>canonical answer</b>"


@pytest.mark.asyncio
async def test_canonical_telegram_delivery_sends_ordered_media_once(
    tmp_path, monkeypatch
):
    from orchestrator.frontend_delivery import freeze_run_delivery_route
    from orchestrator.session_store import SessionStore

    store = SessionStore(
        tmp_path / "state" / "sessions.sqlite3",
        instance_id="HASHI1",
    )
    owner = "user:7"
    session = store.ensure_default_session(owner_id=owner, agent_id="test-agent")
    accepted = store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="test-agent",
        request_id="req-canonical-media",
        text="question",
        source="telegram",
        idempotency_key="canonical-media-key",
        delivery_route=freeze_run_delivery_route(
            message_source_id="telegram",
            session_surface="telegram",
            session_channel_key="7",
            chat_id=7,
            telegram_requested=False,
        ),
    )
    store.mark_request_running(accepted.request_id, worker_id="test-worker")
    payload = b"canonical report bytes"
    digest = hashlib.sha256(payload).hexdigest()
    staged = store.stage_attachment(
        session_id=session["session_id"],
        owner_id=owner,
        filename="report.txt",
        media_type="text/plain",
        size_bytes=len(payload),
        sha256=digest,
        idempotency_key="stage-canonical-media",
    )
    store.upload_attachment_bytes(
        session_id=session["session_id"],
        owner_id=owner,
        attachment_id=staged["attachment_id"],
        payload=payload,
    )
    store.commit_attachment(
        session_id=session["session_id"],
        owner_id=owner,
        attachment_id=staged["attachment_id"],
    )
    store.bind_run_output_attachments(
        request_id=accepted.request_id,
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="test-agent",
        idempotency_key="bind-canonical-media",
        request_digest=digest,
        attachments=[
            {
                "attachment_id": staged["attachment_id"],
                "caption": "the report",
            }
        ],
    )
    store.finish_request(
        accepted.request_id,
        success=True,
        assistant_text="canonical answer",
    )
    runtime = _runtime(tmp_path)
    runtime.session_store = store
    runtime.global_config.authorized_id = 7

    async def no_wait(*_args, **_kwargs):
        return None

    async def not_blocked(*_args, **_kwargs):
        return False

    monkeypatch.setattr(runtime_delivery.runtime_delivery_order, "wait_for_turn", no_wait)
    monkeypatch.setattr(
        runtime_delivery.telegram_delivery_failover,
        "handle_blocked_send",
        not_blocked,
    )

    first = await runtime_delivery.send_long_message(
        runtime,
        chat_id=7,
        text="untrusted callback copy",
        request_id=accepted.request_id,
        purpose="response",
        frontend_outbox=True,
    )
    replay = await runtime_delivery.send_long_message(
        runtime,
        chat_id=7,
        text="untrusted callback copy",
        request_id=accepted.request_id,
        purpose="response",
        frontend_outbox=True,
    )

    assert first[1] == 2
    assert replay == (0.0, 0)
    assert [item["text"] for item in runtime.app.bot.messages] == [
        "canonical answer"
    ]
    assert runtime.app.bot.media == [
        {
            "type": "document",
            # Telegram names a download after the handle unless the canonical
            # name is carried through; the user saw report.txt, not att_<id>.
            "filename": "report.txt",
            "payload": payload,
            "chat_id": 7,
            "caption": "the report",
            "disable_notification": True,
            "read_timeout": 30,
            "write_timeout": 30,
            "connect_timeout": 15,
        }
    ]
    event = next(
        item
        for item in store.events(session["session_id"], owner_id=owner)
        if item["kind"] == "run.completed"
    )
    receipts = store.frontend_delivery_receipts(
        session_id=session["session_id"],
        owner_id=owner,
        event_id=event["event_id"],
    )
    assert [receipt["status"] for receipt in receipts] == ["delivered"]


@pytest.mark.asyncio
async def test_send_long_message_sends_html_by_default(tmp_path):
    runtime = _runtime(tmp_path)

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="**hello**",
        request_id="req-2",
    )

    assert chunks == 1
    assert runtime.app.bot.messages == [
        {
            "chat_id": 123,
            "text": "<b>hello</b>",
            "parse_mode": constants.ParseMode.HTML,
            "disable_notification": True,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_telegram", [False, True])
async def test_disabling_mirror_stops_remaining_chunks_but_keeps_telegram_primary(
    tmp_path, primary_telegram
):
    from orchestrator.connector_delivery_preferences import set_connector_preference
    from orchestrator.frontend_delivery import freeze_run_delivery_route

    runtime = _runtime(tmp_path)
    runtime.global_config.bridge_home = tmp_path
    route = freeze_run_delivery_route(
        message_source_id="telegram" if primary_telegram else "api",
        session_surface="telegram" if primary_telegram else "workbench",
        session_channel_key="default",
        chat_id=123,
        telegram_requested=True,
    )
    runtime._request_meta_by_id = {
        "req-mirror": {
            "request_id": "req-mirror",
            "owner_id": "user:42",
            "source": "telegram" if primary_telegram else "api",
            "request_metadata": {"owner_id": "user:42", "_run_delivery_route": route},
        }
    }
    send = runtime.app.bot.send_message

    async def disable_after_first(**kwargs):
        result = await send(**kwargs)
        if len(runtime.app.bot.messages) == 1:
            set_connector_preference(tmp_path, "user:42", "telegram", "mirror", False)
        return result

    runtime.app.bot.send_message = disable_after_first
    _elapsed, count = await runtime_delivery.send_long_message(
        runtime, chat_id=123, text="a" * 9000,
        request_id="req-mirror", purpose="response",
    )
    expected = 3 if primary_telegram else 1
    assert count == expected
    assert len(runtime.app.bot.messages) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial", "change", "expected"), [
    (True, "off", 1),
    (False, "none", 3),
    (False, "on_then_off", 1),
    (False, "other_owner", 3),
    (True, "corrupt", 1),
])
async def test_owner_turning_off_stops_an_always_on_agents_current_mirror(
    tmp_path, initial, change, expected
):
    from orchestrator.connector_delivery_preferences import (
        get_connector_preference_snapshot, set_connector_preference,
    )
    from orchestrator.frontend_delivery import freeze_run_delivery_route

    runtime = _runtime(tmp_path)
    runtime.global_config.bridge_home = tmp_path
    runtime.global_config.config_path = tmp_path / "agents.json"
    runtime.global_config.config_path.write_text(json.dumps({"agents": [{
        "name": "test-agent", "telegram_mirror_policy": "always_on",
    }]}), encoding="utf-8")
    set_connector_preference(tmp_path, "user:42", "telegram", "mirror", initial)
    snapshot = get_connector_preference_snapshot(
        tmp_path, "user:42", "telegram", "mirror", default=True
    )
    route = freeze_run_delivery_route(message_source_id="api", session_surface="workbench",
        session_channel_key="default", chat_id=123, telegram_requested=True)
    runtime._request_meta_by_id = {"req-always": {
        "request_id": "req-always", "owner_id": "user:42", "source": "api",
        "request_metadata": {"owner_id": "user:42", "_run_delivery_route": route,
                             "_telegram_owner_mirror_at_admission": snapshot},
    }}
    send = runtime.app.bot.send_message

    async def change_after_first(**kwargs):
        result = await send(**kwargs)
        if len(runtime.app.bot.messages) == 1:
            if change == "on_then_off":
                set_connector_preference(tmp_path, "user:42", "telegram", "mirror", True)
            if change in {"off", "on_then_off"}:
                set_connector_preference(tmp_path, "user:42", "telegram", "mirror", False)
            if change == "other_owner":
                set_connector_preference(tmp_path, "user:99", "telegram", "mirror", False)
            if change == "corrupt":
                (tmp_path / "state" / "frontend_delivery_preferences.json").write_text(
                    "{unreadable", encoding="utf-8"
                )
        return result

    runtime.app.bot.send_message = change_after_first
    _elapsed, count = await runtime_delivery.send_long_message(
        runtime, chat_id=123, text="a" * 9000, request_id="req-always", purpose="response"
    )
    assert count == expected


@pytest.mark.asyncio
async def test_send_long_message_preserves_pre_rendered_html(tmp_path):
    runtime = _runtime(tmp_path)

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="⚠️ <b>UNFINISHED WORK</b>\n<code>/compact</code>",
        request_id="req-html-card",
        parse_mode="HTML",
    )

    assert chunks == 1
    assert runtime.app.bot.messages == [
        {
            "chat_id": 123,
            "text": "⚠️ <b>UNFINISHED WORK</b>\n<code>/compact</code>",
            "parse_mode": constants.ParseMode.HTML,
            "disable_notification": True,
        }
    ]


@pytest.mark.asyncio
async def test_send_long_message_elapsed_uses_monotonic_clock(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    ticks = iter((100.0, 100.25))
    monkeypatch.setattr(runtime_delivery, "monotonic", lambda: next(ticks))

    elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="hello",
        request_id="req-monotonic",
    )

    assert chunks == 1
    assert elapsed == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_send_long_message_respects_notify_on(tmp_path):
    runtime = _runtime(tmp_path)
    runtime._notify_enabled = True

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="hello",
        request_id="req-2b",
    )

    assert chunks == 1
    assert runtime.app.bot.messages[0]["disable_notification"] is False


@pytest.mark.asyncio
async def test_legacy_notification_signature_cannot_block_final_delivery(
    tmp_path, monkeypatch
):
    runtime = _runtime(tmp_path)
    monkeypatch.setattr(
        runtime_delivery.telegram_notifications,
        "disable_notification",
        lambda _runtime: True,
    )

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="final answer",
        request_id="req-legacy-notify",
        purpose="response",
    )

    assert chunks == 1
    assert runtime.app.bot.messages[0]["text"] == "final answer"
    assert runtime.app.bot.messages[0]["disable_notification"] is True
    assert any("compatibility fallback" in text for _level, text in runtime.telegram_logger.messages)


@pytest.mark.asyncio
async def test_notification_policy_exception_cannot_block_final_delivery(
    tmp_path, monkeypatch
):
    runtime = _runtime(tmp_path)

    def broken_policy(*_args, **_kwargs):
        raise RuntimeError("policy broke")

    monkeypatch.setattr(
        runtime_delivery.telegram_notifications,
        "disable_notification",
        broken_policy,
    )

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="still delivered",
        request_id="req-broken-notify",
        purpose="response",
    )

    assert chunks == 1
    assert runtime.app.bot.messages[0]["text"] == "still delivered"
    assert runtime.app.bot.messages[0]["disable_notification"] is False
    assert any("sending audibly" in text for _level, text in runtime.telegram_logger.messages)


@pytest.mark.asyncio
async def test_quiet_mode_silences_interim_but_not_final_or_error(tmp_path):
    runtime = _runtime(tmp_path)
    runtime._notify_mode = "quiet"

    await runtime_delivery.send_long_message(
        runtime, chat_id=123, text="working", request_id="req-q1", purpose="task_commentary"
    )
    await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="starting",
        request_id="req-q1b",
        purpose="task_acknowledgement",
    )
    await runtime_delivery.send_long_message(
        runtime, chat_id=123, text="done", request_id="req-q2", purpose="response"
    )
    await runtime_delivery.send_long_message(
        runtime, chat_id=123, text="failure", request_id="req-q3", purpose="error"
    )
    await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="compaction problem",
        request_id="req-q4",
        purpose="context-compaction-warning",
    )
    await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="background complete",
        request_id="req-q5",
        purpose="bg-response",
    )
    await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="command complete",
        request_id="req-q6",
        purpose="command",
    )

    assert [message["disable_notification"] for message in runtime.app.bot.messages] == [
        True,
        True,
        False,
        False,
        False,
        False,
        False,
    ]


@pytest.mark.asyncio
async def test_quiet_mode_only_notifies_last_final_chunk(tmp_path):
    runtime = _runtime(tmp_path)
    runtime._notify_mode = "quiet"

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text=("line of final output\n" * 500),
        request_id="req-long-final",
        purpose="response",
    )

    assert chunks > 1
    notifications = [message["disable_notification"] for message in runtime.app.bot.messages]
    assert notifications[:-1] == [True] * (len(notifications) - 1)
    assert notifications[-1] is False


@pytest.mark.asyncio
async def test_send_long_message_error_uses_plain_summary(tmp_path):
    runtime = _runtime(tmp_path)

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="x" * 3000,
        request_id="req-err",
        purpose="error",
    )

    assert chunks == 1
    message = runtime.app.bot.messages[0]
    assert message["chat_id"] == 123
    assert message["disable_notification"] is True
    assert "parse_mode" not in message
    assert "Backend error (codex-cli)" in message["text"]
    assert "Diagnostic log (local):" in message["text"]
    assert "search the log for HASHI request ID req-err" in message["text"]
    assert "/verbose off" not in message["text"]
    assert "... (truncated) ..." in message["text"]


@pytest.mark.asyncio
async def test_telegram_uses_owner_public_backend_and_recovery_text(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.config.active_backend = 'her-v2'
    context = {'backend':'her-v3', 'error_code':'PROVIDER_CONNECTION_FAILED', 'error_retryable':True,
        'side_effects_possible':True, 'effect_reconciliation':{'confirmed_write_count':9, 'no_change_count':2,
        'unverified_action_count':23, 'evidence_limited':False}}
    public = runtime_delivery.build_public_failure('her-v2', 'connection interrupted', locale='en', error_context=context)
    await runtime_delivery.send_long_message(runtime, chat_id=123, text='connection interrupted', request_id='req-owner',
        purpose='error', error_context={**context, 'public_failure':public})
    text = runtime.app.bot.messages[0]['text']
    assert public['text'] in text
    assert '(her-v3)' in text
    assert '(her-v2)' not in text
    assert 'retry the request' not in text.lower()
    assert public['retry_action'] == 'verify_results'


def test_format_backend_error_for_user_adds_upgrade_action_for_version_gated_model():
    raw = (
        '{"type":"error","status":400,"error":{"type":"invalid_request_error",'
        '"message":"The \'gpt-5.6-sol\' model requires a newer version of Codex. '
        'Please upgrade to the latest app or CLI and try again."}}'
    )

    text = runtime_delivery.format_backend_error_for_user("codex-cli", raw)

    assert "Error details: The 'gpt-5.6-sol' model requires a newer version of Codex." in text
    assert "Action: this model is not supported by the installed Codex." in text
    assert "Raw error:" in text


def test_busy_codex_thread_action_names_the_other_writer_and_the_way_out():
    raw = (
        "thread 01a21edf-633f-75a0-ac5f-5de195a84022 "
        "already has an active writer"
    )

    text = runtime_delivery.format_backend_error_for_user(
        "codex-cli",
        raw,
        locale="en",
        error_context={
            "error_code": "CODEX_THREAD_WRITER_BUSY",
            "error_retryable": False,
        },
    )

    assert raw in text
    assert "another Codex process" in text
    assert "Close the client or session holding this thread" in text
    assert "/new" in text
    # A non-retryable local condition must not invite a plain retry.
    assert "temporary failure" not in text


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("zh-CN", "另一个 Codex 进程占用"),
        ("zh-TW", "另一個 Codex 程序佔用"),
    ],
)
def test_busy_codex_thread_action_is_localized(locale, expected):
    text = runtime_delivery.format_backend_error_for_user(
        "codex-cli",
        "thread 01a21edf-633f-75a0-ac5f-5de195a84022 already has an active writer",
        locale=locale,
        error_context={
            "error_code": "CODEX_THREAD_WRITER_BUSY",
            "error_retryable": False,
        },
    )

    assert expected in text
    assert "/new" in text


def test_busy_codex_thread_public_failure_asks_for_inspection_not_retry():
    public = runtime_delivery.build_public_failure(
        "codex-cli",
        "thread 01a21edf-633f-75a0-ac5f-5de195a84022 already has an active writer",
        locale="en",
        error_context={
            "error_code": "CODEX_THREAD_WRITER_BUSY",
            "error_retryable": False,
        },
    )

    assert public["retry_action"] == "inspect_failure"
    assert "/new" in public["text"]


def test_backend_error_reports_confirmed_and_unverified_effects_separately():
    text = runtime_delivery.format_backend_error_for_user(
        "codex-cli",
        "process ended without a final event",
        locale="en",
        error_context={
            "side_effects_possible": True,
            "effect_reconciliation": {
                "confirmed_read_count": 1,
                "confirmed_write_count": 1,
                "unverified_action_count": 2,
            },
        },
    )

    assert "1 read-only tool result" in text
    assert "1 file write" in text
    assert "2 other action" in text
    assert "Do not retry blindly" in text


@pytest.mark.asyncio
async def test_send_long_message_formats_backend_failure_once(tmp_path):
    runtime = _runtime(tmp_path)
    raw = (
        '{"type":"error","status":400,"error":{"type":"invalid_request_error",'
        '"message":"The \'gpt-5.6-sol\' model requires a newer version of Codex. '
        'Please upgrade to the latest app or CLI and try again."}}'
    )

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text=raw,
        request_id="req-version",
        purpose="error",
    )

    assert chunks == 1
    message = runtime.app.bot.messages[0]["text"]
    assert message.count("Error details:") == 1
    assert "Action: this model is not supported by the installed Codex." in message
    assert "Raw error:" in message


@pytest.mark.asyncio
async def test_backend_error_exposes_actionable_typed_context_in_chinese(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.global_config.ui_language = "zh-CN"

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="[PROVIDER_BAD_REQUEST] The provider rejected the request as invalid.",
        request_id="req-sunny-0003",
        purpose="error",
        error_context={
            "error_code": "PROVIDER_BAD_REQUEST",
            "error_retryable": False,
            "http_status": 400,
            "provider_request_id": "provider-abc",
            "side_effects_possible": True,
        },
    )

    assert chunks == 1
    message = runtime.app.bot.messages[0]["text"]
    assert "错误详情：[PROVIDER_BAD_REQUEST]" in message
    assert "HTTP 状态：400" in message
    assert "服务提供方请求编号：provider-abc" in message
    assert "任务可能已部分执行" in message
    assert "原样重试通常无法解决问题" in message
    assert "诊断日志：" in message
    assert "HASHI 请求编号 req-sunny-0003" in message
    assert "准确错误" not in message
    assert "/verbose off" not in message


@pytest.mark.asyncio
async def test_send_long_message_skips_retry_after_without_raising(tmp_path):
    runtime = _runtime(tmp_path, bot_error=RetryAfter(timedelta(seconds=123)))

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="hello",
        request_id="req-flood",
    )

    assert chunks == 0
    assert runtime.app.bot.messages == []
    assert any("Telegram flood control" in message for _level, message in runtime.telegram_logger.messages)


@pytest.mark.asyncio
async def test_send_long_message_resumes_immediately_after_retry_wait(tmp_path):
    runtime = _runtime(tmp_path)
    state_path = tmp_path / "state" / "telegram_delivery_health.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "version": 2,
                "agents": {
                    "test-agent": {
                        "owner": {
                            "instance_id": "HASHI1",
                            "agent_lifecycle_id": "a" * 32,
                            "telegram_bot_fingerprint": telegram_bot_fingerprint(
                                "token-test-agent"
                            ),
                        },
                        "token_key": "telegram:test-agent",
                        "status": "blocked",
                        "blocked_until": "2000-01-01T00:00:00+00:00",
                        "retry_after_s": 5,
                        "incident_id": "tg-test-agent-expired",
                        "per_chat": {},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    _elapsed, chunks = await runtime_delivery.send_long_message(
        runtime,
        chat_id=123,
        text="normal business is back",
        request_id="req-after-wait",
        purpose="response",
    )

    assert chunks == 1
    assert runtime.app.bot.messages[0]["text"] == "normal business is back"
    record = json.loads(state_path.read_text(encoding="utf-8"))["agents"]["test-agent"]
    assert record["status"] == "healthy"
    assert not (tmp_path / "undelivered" / "req-after-wait.md").exists()


@pytest.mark.asyncio
async def test_typing_loop_sends_action_until_stopped(tmp_path):
    runtime = _runtime(tmp_path)
    stop_event = asyncio.Event()
    task = asyncio.create_task(runtime_delivery.typing_loop(runtime, 123, stop_event))
    await asyncio.sleep(0)
    stop_event.set()
    await task

    assert runtime.app.bot.actions == [
        {"chat_id": 123, "action": constants.ChatAction.TYPING}
    ]


def test_public_failure_reports_scoped_recovery_and_retried_outcome():
    context = {
        "backend": "her-v3",
        "error_code": "PROVIDER_SERVER_ERROR",
        "error_retryable": False,
        "side_effects_possible": True,
        "same_target_retries": 3,
        "interaction_recovery_used": 3,
        "interaction_recovery_limit": 3,
        "turn_recovery_total": 7,
        "fallback": {
            "disposition": "blocked",
            "reason": "budget_exhausted",
            "target": "",
        },
    }
    public = runtime_delivery.build_public_failure(
        "her-v2", "provider failed", locale="en", error_context=context
    )
    text = public["text"]
    assert "Retried 3 times, but the request still failed." in text
    assert "3 of 3 used in this interaction" in text
    assert "Turn-wide cumulative recovery actions: 7." in text
    assert "7/3" not in text
    assert (
        "Fallback was not attempted. First reason: the extra-call budget is exhausted."
        in text
    )
    assert "(her-v3)" in text
    assert "(her-v2)" not in text


def test_public_failure_retried_sentence_follows_the_interface_language():
    context = {
        "backend": "her-v3",
        "error_code": "PROVIDER_STREAM_IDLE_TIMEOUT",
        "error_retryable": False,
        "side_effects_possible": True,
        "same_target_retries": 3,
    }
    chinese = runtime_delivery.build_public_failure(
        "her-v3", "provider failed", locale="zh-CN", error_context=context
    )
    assert "已重试 3 次，仍然失败。" in chinese["text"]
    english = runtime_delivery.build_public_failure(
        "her-v3", "provider failed", locale="en", error_context=context
    )
    assert "Retried 3 times, but the request still failed." in english["text"]


def test_public_failure_reports_fallback_success_without_claiming_replay():
    context = {
        "backend": "her-v3",
        "error_code": "PROVIDER_SERVER_ERROR",
        "error_retryable": False,
        "side_effects_possible": True,
        "same_target_retries": 3,
        "fallback": {
            "disposition": "attempted-success",
            "target": "openrouter-api/deepseek/deepseek-v4-flash",
            "reason": "",
        },
        "fallback_primary_failure": {
            "provider": "deepseek-api",
            "model": "deepseek-v4-flash",
            "code": "PROVIDER_SERVER_ERROR",
        },
    }
    public = runtime_delivery.build_public_failure(
        "her-v3", "provider failed", locale="en", error_context=context
    )
    text = public["text"]
    assert (
        "Primary failure: deepseek-api / deepseek-v4-flash (PROVIDER_SERVER_ERROR)."
        in text
    )
    assert (
        "Execution continued on openrouter-api/deepseek/deepseek-v4-flash "
        "without repeating completed actions." in text
    )


def test_public_failure_reports_both_failures_and_exhausted_fallback_budget():
    context = {
        "backend": "her-v3",
        "error_code": "PROVIDER_STREAM_IDLE_TIMEOUT",
        "error_retryable": False,
        "side_effects_possible": True,
        "fallback": {
            "disposition": "attempted-failed",
            "target": "codex-cli",
            "reason": "",
        },
        "fallback_primary_failure": {
            "provider": "deepseek-api",
            "model": "deepseek-v4-flash",
            "code": "PROVIDER_STREAM_IDLE_TIMEOUT",
        },
    }
    public = runtime_delivery.build_public_failure(
        "her-v3", "provider failed", locale="en", error_context=context
    )
    text = public["text"]
    assert "Primary failure: deepseek-api / deepseek-v4-flash" in text
    assert "Fallback to codex-cli was also attempted and failed." in text


def test_backend_failure_fields_expose_scoped_counters_without_a_ratio():
    from orchestrator.runtime_pipeline import backend_failure_fields

    response = SimpleNamespace(
        error_code="PROVIDER_SERVER_ERROR",
        error_retryable=False,
        http_status=503,
        provider_request_id="",
        retry_after_s=None,
        tool_call_count=14,
        side_effects_possible=True,
        stream_metadata={
            "provider_transport_retry_count": 3,
            "provider_local_recovery_count": 3,
            "provider_local_recovery_limit": 3,
            "provider_local_recovery_exhausted": True,
            "provider_turn_recovery_total": 7,
            "provider_fallback": {
                "disposition": "blocked",
                "reason": "privacy_blocked",
                "target": "",
            },
        },
    )
    fields = backend_failure_fields(response)
    assert fields["same_target_retries"] == 3
    assert fields["interaction_recovery_used"] == 3
    assert fields["interaction_recovery_limit"] == 3
    assert fields["turn_recovery_total"] == 7
    assert fields["recovery_exhausted"] is True
    assert fields["fallback"]["reason"] == "privacy_blocked"
    assert fields["fallback"]["disposition"] == "blocked"
# HASHI-Fingerprint: hfp_3d5f6cf908f7453aad0e12387e87ea19
