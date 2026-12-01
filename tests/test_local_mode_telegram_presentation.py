"""LOCAL MODE Agents must not address a Telegram bot they were never given.

``yun``/``yun_1`` run in LOCAL MODE (Workbench + WhatsApp only) and carry the
``WORKBENCH_ONLY_NO_TOKEN`` sentinel, so every Telegram call they make can only
answer ``InvalidToken``. HERV3 progress narration used to try anyway and filled
the Worker log on every turn.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace as NS

import pytest

from adapters.stream_events import (
    DELIVERY_USER_COMMENTARY,
    KIND_COMMENTARY,
    StreamEvent,
)
from orchestrator.runtime_pipeline import wrap_her_persona_stream
from orchestrator.telegram_transport import LOCAL_MODE_TOKEN, telegram_configured


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def warnings(self) -> list[str]:
        return [
            record.getMessage()
            for record in self.records
            if record.levelno >= logging.WARNING
        ]


class _Bot:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def send_message(self, **kwargs):
        self.texts.append(str(kwargs.get("text") or ""))
        return NS(message_id=1)

    async def edit_message_text(self, **kwargs):
        return NS(message_id=1)


def _runtime(tmp_path, token: str):
    bot = _Bot()
    sent: list[str] = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append(str(text))
        return NS(message_id=7)

    async def send_long_message(chat_id, text, **kwargs):
        sent.append(str(text))
        return NS(message_id=8)

    runtime = NS(
        name="yun_1",
        token=token,
        logger=logging.getLogger(f"test.local-mode.{token[:4]}"),
        workspace_dir=tmp_path,
        config=NS(active_backend="her-v2"),
        app=NS(bot=bot),
        _commentary=True,
        _verbose=False,
        _think=False,
    )
    runtime._send_text = _send_text
    runtime.send_long_message = send_long_message
    return runtime, sent, bot


def _item():
    return NS(
        request_id="local-mode-request",
        chat_id=123,
        owner_id="user:1",
        session_surface="telegram",
        silent=False,
        deliver_to_telegram=True,
    )


def _commentary():
    return StreamEvent(
        kind=KIND_COMMENTARY,
        summary="Found the cause: the retry budget was per attempt.",
        event_id="local-mode:commentary:1",
        delivery_class=DELIVERY_USER_COMMENTARY,
        origin="her_v2",
        provenance="stage_authored_persona",
    )


@pytest.mark.asyncio
async def test_local_mode_agent_progress_history_never_reaches_telegram(tmp_path):
    runtime, sent, bot = _runtime(tmp_path, LOCAL_MODE_TOKEN)
    handler = _CaptureHandler()
    runtime.logger.addHandler(handler)
    runtime.logger.setLevel(logging.DEBUG)
    try:
        callback = wrap_her_persona_stream(
            runtime,
            _item(),
            None,
            backend_name="her-v2",
            backend=NS(effort="low"),
            delivery_requested=True,
            delivery_blocked=False,
            activity_store=None,
        )
        assert callback.her_message_router.delivery_requested is False
        assert await callback(_commentary()) is False
    finally:
        runtime.logger.removeHandler(handler)

    assert sent == [] and bot.texts == []
    assert handler.warnings() == []


@pytest.mark.asyncio
async def test_configured_agent_keeps_herv3_progress_delivery(tmp_path):
    """Only the missing bot is silenced; a real token keeps its own path."""

    runtime, sent, bot = _runtime(tmp_path, "123456:real-bot-token")
    callback = wrap_her_persona_stream(
        runtime,
        _item(),
        None,
        backend_name="her-v2",
        backend=NS(effort="low"),
        delivery_requested=True,
        delivery_blocked=False,
        activity_store=None,
    )

    assert callback.her_message_router.delivery_requested is True
    assert await callback(_commentary()) is True
    assert len(sent) == 1 and "Found the cause" in sent[0]
    assert bot.texts == []


def test_telegram_configured_reads_the_agent_credential_not_its_health():
    assert telegram_configured(NS(token=LOCAL_MODE_TOKEN)) is False
    assert telegram_configured(NS(token="")) is False
    # A real token whose ingress dropped is still configured: keep reporting.
    assert telegram_configured(NS(token="123456:real-bot-token")) is True
    # A partial runtime without a credential attribute keeps legacy behaviour
    # rather than silently dropping delivery.
    assert telegram_configured(NS()) is True
# HASHI-Fingerprint: hfp_2ca115eb519a4b37a39048233ffbfeef
