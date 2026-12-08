from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import time
import types
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, RetryAfter

from adapters.codex_cli import CodexCLIAdapter
from adapters.hashi_mcp import current_hashi_mcp_invocation
from adapters.stream_events import (
    DELIVERY_CONTROL,
    DELIVERY_FINAL,
    DELIVERY_TECHNICAL,
    DELIVERY_USER_COMMENTARY,
    KIND_ACKNOWLEDGEMENT,
    KIND_ANSWER_PREVIEW,
    KIND_COMMENTARY,
    KIND_INITIAL_RESOLUTION,
    KIND_PROGRESS,
    KIND_REVIEW,
    KIND_TEXT_DELTA,
    KIND_THINKING,
    StreamEvent,
)
from orchestrator import (
    runtime_cross_session,
    runtime_debug_reporting,
    runtime_pipeline,
    runtime_retry,
    runtime_session,
    telegram_stream_policy,
    ui_language,
)
from orchestrator import telegram_delivery_failover as failover
from orchestrator.canonical_audit import (
    CanonicalAuditConfigurationError,
    CanonicalAuditStore,
)
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.flexible_backend_manager import FlexibleBackendManager
from orchestrator.session_store import SessionStore
from tools.tool_audit import record_tool_action
from tools.registry import ToolRegistry


class _Logger:
    def __init__(self):
        self.messages = []

    def info(self, message, *args):
        self.messages.append(message % args if args else message)

    def warning(self, message, *args):
        self.messages.append(message % args if args else message)

    def error(self, message, *args):
        self.messages.append(message % args if args else message)

    def debug(self, message, *args):
        self.messages.append(message % args if args else message)


class _ContextAssembler:
    def build_prompt_payload(
        self, prompt, backend, *, extra_sections, inject_memory, incremental,
        pcm_profile="cloud",
    ):
        section_text = "\n".join(
            f"{section[0]}: {section[1]}" for section in extra_sections
        )
        return {
            "final_prompt": f"{prompt}\n{backend}\n{section_text}",
            "audit": {
                "sections": [
                    {"key": section[0], "chars": len(section[1])}
                    for section in extra_sections
                ]
            },
        }


class _BackendManager:
    def __init__(self, response=None, delay_s: float = 0.0):
        self.agent_mode = "flex"
        self.current_backend = SimpleNamespace(
            _session_id=None,
            capabilities=SimpleNamespace(
                supports_thinking_stream=True,
                supports_progress_stream=True,
                supports_tool_stream=True,
                supports_answer_stream=True,
            ),
        )
        self.response = response or SimpleNamespace(is_success=True, text="ok")
        self.delay_s = delay_s
        self.calls = []

    async def generate_response(
        self,
        final_prompt,
        request_id,
        *,
        is_retry,
        silent,
        on_stream_event,
        request_content=None,
    ):
        import asyncio

        self.calls.append(
            {
                "final_prompt": final_prompt,
                "request_id": request_id,
                "is_retry": is_retry,
                "silent": silent,
                "on_stream_event": on_stream_event,
                "request_content": request_content,
            }
        )
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return self.response


class _MemoryStore:
    def __init__(self):
        self.turns = []
        self.exchanges = []
        self.completed_exchanges = []

    def record_turn(self, role, source, text):
        self.turns.append((role, source, text))
        return len(self.turns)

    def record_completed_exchange(self, user_text, assistant_text, source, **kwargs):
        self.completed_exchanges.append(
            (user_text, assistant_text, source, dict(kwargs))
        )
        return len(self.completed_exchanges)

    def record_exchange(self, user_text, assistant_text, source):
        self.exchanges.append((user_text, assistant_text, source))


class _HandoffBuilder:
    def __init__(self):
        self.transcript = []
        self.refreshed = False

    def append_transcript(self, role, text, source=None, *, metadata=None):
        self.transcript.append((role, text, source))

    def refresh_recent_context(self):
        self.refreshed = True


class _ProjectChatLogger:
    def __init__(self):
        self.exchanges = []

    def log_exchange(self, prompt, visible_text, source):
        self.exchanges.append((prompt, visible_text, source))


class _Bot:
    def __init__(self, *, edit_error=None, send_error=None):
        self.sent = []
        self.edits = []
        self.edit_attempts = []
        self.deleted = []
        self.edit_error = edit_error
        self.send_error = send_error

    async def send_message(self, **kwargs):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=77)

    async def edit_message_text(self, **kwargs):
        self.edit_attempts.append(kwargs)
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append(kwargs)

    async def delete_message(self, **kwargs):
        self.deleted.append(kwargs)


def _item(**overrides):
    payload = {
        "request_id": "req-1",
        "chat_id": 123,
        "source": "text",
        "summary": "Test",
        "prompt": "Hello",
        "silent": False,
        "created_at": (datetime.now() - timedelta(seconds=3)).isoformat(),
        "skip_memory_injection": False,
        "deliver_to_telegram": True,
        "is_retry": False,
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def _runtime():
    runtime = SimpleNamespace()
    runtime.config = SimpleNamespace(
        active_backend="codex-cli",
        extra={
            "telegram_stream_enabled": True,
            "agent_lifecycle_id": "a" * 32,
        },
    )
    runtime.name = "zelda"
    runtime.config.telegram_token_key = runtime.name
    runtime.token = "token-zelda"
    runtime.global_config = SimpleNamespace(
        project_root=Path(tempfile.mkdtemp(prefix="hashi-pipeline-test-")),
        instance_id="HASHI1",
        authorized_id=123,
    )
    runtime.global_config.bridge_home = runtime.global_config.project_root
    runtime.workspace_dir = (
        runtime.global_config.project_root / "workspaces" / runtime.name
    )
    runtime.workspace_dir.mkdir(parents=True, exist_ok=True)
    runtime.session_id_dt = "session-1"
    runtime.logger = _Logger()
    runtime.telegram_logger = _Logger()
    runtime.error_logger = _Logger()
    runtime.telegram_connected = True
    runtime._notify_enabled = False
    runtime.last_prompt = None
    runtime.current_request_meta = None
    runtime.is_generating = False
    runtime.maintenance_events = []
    runtime._mark_activity = lambda: setattr(runtime, "activity_marked", True)
    runtime._mark_error = lambda error: setattr(runtime, "last_error", error)
    runtime._log_maintenance = lambda item, event, **fields: (
        runtime.maintenance_events.append((event, fields))
    )
    runtime._safe_excerpt = lambda text, limit: text[:limit]
    runtime.success_marked = False
    runtime.transcripts = []
    runtime.listener_payloads = []
    runtime._consume_session_primer = lambda item: f"primer\n{item.prompt}"
    runtime._workzone_prompt_section = lambda: [("Workzone", "/tmp/work")]

    async def _build_pre_turn_context_sections(item, prompt, *, is_bridge_request):
        return [("Anatta", "Observe only" if is_bridge_request else "Guide")]

    runtime._build_pre_turn_context_sections = _build_pre_turn_context_sections
    runtime.backend_manager = _BackendManager()
    runtime.context_assembler = _ContextAssembler()
    runtime._last_prompt_audit = {}
    runtime._thinking_chars_this_req = 99
    runtime._last_full_prompt_tokens = 0
    runtime._last_prompt_audit = {
        "sections": [{"key": "Workzone", "chars": 8, "tokens_est": 2, "item_count": 1}],
        "budget_applied": True,
        "budget_limit_tokens": 64_000,
        "budget_unit": "estimated_tokens",
        "budget_provenance": "hashi_pcm_non_her_64k_tokens_v1",
        "budget_unresolved": False,
        "context_tokens_before_budget": 65_000,
        "final_prompt_tokens_before_budget": 65_100,
        "final_prompt_tokens_after_budget": 63_000,
        "history_requested": 8,
        "history_included": 7,
        "history_omitted": [{"sequence": 1}],
        "history_capsule": {"present": True, "item_count": 1},
        "context_fingerprint": "fp",
    }
    runtime._thinking_chars_this_req = 12
    runtime.get_current_model = lambda: "gpt-test"
    runtime.memory_store = _MemoryStore()
    runtime.handoff_builder = _HandoffBuilder()
    runtime.project_chat_logger = _ProjectChatLogger()
    runtime.app = SimpleNamespace(bot=_Bot())
    runtime.get_typing_placeholder = lambda: ("typing", None)
    runtime.get_progress_placeholder = lambda: ("working", None)
    runtime._verbose = False
    runtime._think = False
    runtime._think_buffer = []
    runtime._openrouter_think_chunk = ""
    runtime._last_openrouter_think_snippet = None
    runtime.stream_callbacks = []
    runtime.escalating_loops = []
    runtime.streaming_loops = []

    async def _typing_loop(chat_id, stop_typing, *, request_id=None):
        await stop_typing.wait()

    runtime.typing_loop = _typing_loop

    async def _escalating_placeholder_loop(
        chat_id, placeholder, request_id, stop_typing, *, backend
    ):
        runtime.escalating_loops.append(request_id)
        await stop_typing.wait()

    runtime._escalating_placeholder_loop = _escalating_placeholder_loop

    async def _streaming_display_loop(
        chat_id,
        placeholder,
        request_id,
        stop_typing,
        stream_queue,
        *,
        backend,
        display_state=None,
    ):
        runtime.streaming_loops.append(
            (request_id, stream_queue is not None, display_state is not None)
        )
        await stop_typing.wait()

    runtime._streaming_display_loop = _streaming_display_loop

    async def _thinking_flush_loop(chat_id, stop_typing, **_kwargs):
        await stop_typing.wait()

    runtime._thinking_flush_loop = _thinking_flush_loop

    def _make_stream_callback(**kwargs):
        runtime.stream_callbacks.append(kwargs)
        return ("stream", kwargs)

    runtime._make_stream_callback = _make_stream_callback
    runtime.post_turn_calls = []
    runtime._schedule_post_turn_observers = (
        lambda item, user_text, assistant_text, is_bridge_request: (
            runtime.post_turn_calls.append(
                (user_text, assistant_text, is_bridge_request)
            )
        )
    )
    runtime._strip_transfer_accept_prefix = lambda item, text: text.removeprefix(
        "ACCEPTED:"
    )
    runtime._mark_success = lambda: setattr(runtime, "success_marked", True)
    runtime._should_buffer_during_transfer = lambda request_id: False
    runtime._record_suppressed_transfer_result = lambda item, **fields: setattr(
        runtime, "suppressed", fields
    )
    runtime._should_retry_codex_scheduler_failure = lambda item, error: False
    runtime._schedule_codex_scheduler_retry = lambda item: setattr(
        runtime, "retry_scheduled", True
    )

    async def _send_long_message(**kwargs):
        runtime.sent_message = kwargs
        return 0.25, 1

    runtime.send_long_message = _send_long_message
    runtime.voice_replies = []

    async def _send_voice_reply(chat_id, text, request_id):
        runtime.voice_replies.append((chat_id, text, request_id))
        return True

    runtime._send_voice_reply = _send_voice_reply
    runtime.hchat_routes = []

    async def _hchat_route_reply(item, text):
        runtime.hchat_routes.append((item.request_id, text))

    runtime._hchat_route_reply = _hchat_route_reply

    async def _apply_memory_plus_to_visible_text(item, text):
        return text

    runtime._apply_memory_plus_to_visible_text = _apply_memory_plus_to_visible_text
    runtime._append_core_transcript = lambda item, **fields: runtime.transcripts.append(
        fields
    )

    async def _notify_request_listeners(request_id, payload):
        runtime.listener_payloads.append(payload)

    runtime._notify_request_listeners = _notify_request_listeners
    return runtime


def _set_stream_policy(runtime, **values):
    for name, enabled in values.items():
        telegram_stream_policy.set_policy_value(runtime, name, enabled)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["codex-cli", "her-v2"])
@pytest.mark.parametrize("trusted_call", [True, False])
async def test_call_feedback_keeps_local_activity_without_telegram_progress(backend, trusted_call):
    from orchestrator.message_context import (
        MESSAGE_CONTEXT_METADATA_KEY, build_message_context_snapshot,
    )
    from orchestrator.request_activity import RequestActivityStore

    runtime = _runtime()
    runtime.config.active_backend = backend
    runtime._verbose = runtime._think = True
    runtime._commentary = True
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start("req-1")
    sent = []
    async def flush_thinking(*args, **kwargs):
        pass
    runtime._flush_thinking = flush_thinking
    async def send_text(*args, **kwargs):
        sent.append((args, kwargs))
    runtime._send_text = send_text
    item = _item(source="session-api", session_surface="session-api")
    snapshot = build_message_context_snapshot(runtime, source=item.source,
        chat_id=item.chat_id, prompt=item.prompt,
        metadata={"call_media": {"version": 2, "call_id": "call-1",
            "turn_id": "turn-1", "mode": "voice"}})
    item.request_metadata = (
        {MESSAGE_CONTEXT_METADATA_KEY: snapshot} if trusted_call
        else {"call_media": {"version": 2, "call_id": "call-1", "turn_id": "turn-1", "mode": "voice"}}
    )
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime, item, )
    try:
        if not trusted_call:
            assert feedback.placeholder is not None
            assert feedback.typing_task is not None
            return
        assert feedback.placeholder is None
        assert feedback.typing_task is None and feedback.escalation_task is None
        assert feedback.think_flush_task is None and feedback.preference_event is None
        await feedback.on_stream_event(StreamEvent(kind=KIND_COMMENTARY,
            summary="Progress stays on the calling frontend.", event_id="req-1:c:1",
            delivery_class=DELIVERY_USER_COMMENTARY, origin="her_v2", phase="execution"))
        assert any(event.get("summary") == "Progress stays on the calling frontend."
                   for event in runtime.request_activity.poll("req-1")["events"])
        assert item.deliver_to_telegram is True  # Final delivery policy is unchanged.
    finally:
        await runtime_pipeline.cleanup_interactive_feedback(runtime, item,
            stop_typing=feedback.stop_typing, typing_task=feedback.typing_task,
            escalation_task=feedback.escalation_task,
            think_flush_task=feedback.think_flush_task, placeholder=feedback.placeholder,
            verbose_display_state=feedback.verbose_display_state,
            preference_event=feedback.preference_event)
    assert not sent and not runtime.app.bot.sent and not runtime.app.bot.edits and not runtime.app.bot.deleted


def test_begin_queue_item_records_processing_metadata():
    runtime = _runtime()
    item = _item(source="bridge:api")
    item.request_mode = "call"

    start = runtime_pipeline.begin_queue_item(runtime, item)

    assert start.is_bridge_request is True
    assert start.queue_wait_s >= 0
    assert runtime.last_prompt is item
    assert runtime.current_request_meta["request_id"] == "req-1"
    assert runtime.current_request_meta["source"] == "bridge:api"
    assert runtime.current_request_meta["request_mode"] == "call"
    assert runtime.current_request_meta["verbose_at_start"] is False
    assert runtime.current_request_meta["silent"] is False
    assert runtime.current_request_meta["deliver_to_telegram"] is True
    assert runtime.current_request_meta["habit_learning_eligible"] is True
    assert runtime.is_generating is True
    assert runtime.maintenance_events[0][0] == "processing"


def test_begin_queue_item_resolves_locale_from_prefixed_session_owner():
    runtime = _runtime()
    ui_language.set_preferred_locale(runtime, "zh-CN", actor_id=123)
    item = _item(owner_id="user:123")

    runtime_pipeline.begin_queue_item(runtime, item)

    assert runtime.current_request_meta["ui_locale_at_start"] == "zh-CN"


@pytest.mark.asyncio
async def test_canonical_audit_correlates_complete_foreground_request_chain(tmp_path):
    runtime = _runtime()
    runtime.canonical_audit = CanonicalAuditStore(
        tmp_path,
        instance_id="HASHI2",
        agent_id="zelda",
    )
    item = _item(request_id="req-audit")

    start = runtime_pipeline.begin_queue_item(runtime, item)
    turn = await runtime_pipeline.build_turn_prompt(
        runtime,
        item,
        is_bridge_request=start.is_bridge_request,
    )
    response = SimpleNamespace(
        is_success=True,
        text="provider raw answer",
        error="",
    )
    runtime_pipeline.log_backend_finished(
        runtime,
        item,
        response,
        backend_elapsed_s=0.25,
        final_prompt=turn.final_prompt,
    )
    runtime_pipeline.persist_success_memory(
        runtime,
        item,
        response,
        visible_text="delivered answer",
        is_bridge_request=False,
        session_reset_source="startup",
    )

    events = runtime.canonical_audit.read_events(
        {
            "allow_raw_audit": True,
            "actor": "test-auditor",
            "purpose": "verify request correlation",
        }
    )
    event_types = [event["event_type"] for event in events]
    assert event_types == [
        "request_received",
        "provider_request",
        "provider_response",
        "provider_reasoning",
        "chat_exchange",
    ]
    assert {event["request_id"] for event in events} == {"req-audit"}
    assert events[-1]["payload"]["assistant_provider_text"] == "provider raw answer"
    assert events[-1]["payload"]["assistant_delivered_text"] == "delivered answer"


@pytest.mark.asyncio
async def test_reasoning_stream_audit_batches_without_copying_raw_delta(
    monkeypatch,
):
    # Keep content batching independent of host speed. Deadline scheduling is
    # verified separately with a single event below.
    monkeypatch.setattr(runtime_pipeline, "CANONICAL_STREAM_BATCH_MAX_AGE_S", 3_600.0)

    class BatchStore:
        def __init__(self):
            self.commits: list[list[dict]] = []

        def record_many(self, records):
            self.commits.append([dict(record) for record in records])

    store = BatchStore()
    runtime = SimpleNamespace(canonical_audit=store, error_logger=_Logger())
    batch = runtime_pipeline._CanonicalStreamAuditBatch(runtime, "req-reasoning")

    for index in range(100):
        batch.capture(
            StreamEvent(
                kind=KIND_THINKING,
                summary="",
                raw_delta=f"delta-{index}",
                event_id=f"provider-{index}",
                origin="deepseek",
                provenance="provider_returned",
            )
        )

    assert store.commits == []
    batch.flush(reason="test_boundary")

    assert len(store.commits) == 1
    records = store.commits[0]
    assert len(records) == 101
    stream_records = [
        record for record in records if record["event_type"] == "provider_stream_event"
    ]
    reasoning_records = [
        record for record in records if record["event_type"] == "provider_reasoning"
    ]
    assert [record["payload"]["raw_delta"] for record in stream_records] == [
        f"delta-{index}" for index in range(100)
    ]
    assert len(reasoning_records) == 1
    reasoning_payload = reasoning_records[0]["payload"]
    assert "raw_delta" not in reasoning_payload
    assert reasoning_payload["chunk_count"] == 100
    assert reasoning_payload["raw_delta_char_count"] == sum(
        len(f"delta-{index}") for index in range(100)
    )
    assert reasoning_payload["stream_batch_ref"] == {
        "audit_batch_id": "req-reasoning:stream-batch:1",
        "request_id": "req-reasoning",
        "first_stream_sequence": 1,
        "last_stream_sequence": 100,
        "event_kind": "thinking",
    }
    assert {record["provenance"]["audit_batch_id"] for record in records} == {
        "req-reasoning:stream-batch:1"
    }
    assert runtime._canonical_reasoning_seen == {"req-reasoning"}


def test_answer_preview_is_not_retained_in_canonical_stream_audit():
    class BatchStore:
        def __init__(self):
            self.commits: list[list[dict]] = []

        def record_many(self, records):
            self.commits.append([dict(record) for record in records])

    store = BatchStore()
    runtime = SimpleNamespace(canonical_audit=store, error_logger=_Logger())
    batch = runtime_pipeline._CanonicalStreamAuditBatch(runtime, "req-preview")

    batch.capture(
        StreamEvent(
            kind=KIND_ANSWER_PREVIEW,
            summary="partial answer",
            event_id="preview-1",
            delivery_class="answer_preview",
        )
    )
    batch.flush(reason="test_boundary")

    assert store.commits == []


@pytest.mark.asyncio
async def test_reasoning_stream_audit_flushes_on_deadline(monkeypatch):
    monkeypatch.setattr(runtime_pipeline, "CANONICAL_STREAM_BATCH_MAX_AGE_S", 0.01)

    class BatchStore:
        def __init__(self):
            self.commits: list[list[dict]] = []

        def record_many(self, records):
            self.commits.append([dict(record) for record in records])

    store = BatchStore()
    runtime = SimpleNamespace(canonical_audit=store, error_logger=_Logger())
    batch = runtime_pipeline._CanonicalStreamAuditBatch(runtime, "req-deadline")
    batch.capture(
        StreamEvent(
            kind=KIND_THINKING,
            summary="",
            raw_delta="one",
            event_id="provider-one",
            origin="deepseek",
            provenance="provider_returned",
        )
    )

    assert store.commits == []
    await asyncio.sleep(0.03)
    assert len(store.commits) == 1
    assert [item["event_type"] for item in store.commits[0]] == [
        "provider_stream_event",
        "provider_reasoning",
    ]


def test_canonical_stream_audit_failure_is_not_silently_ignored():
    class FailingStore:
        def record_many(self, _records):
            raise OSError("audit volume full")

    runtime = SimpleNamespace(canonical_audit=FailingStore(), error_logger=_Logger())
    batch = runtime_pipeline._CanonicalStreamAuditBatch(runtime, "req-audit-fail")
    event = StreamEvent(
        kind=KIND_THINKING,
        summary="",
        raw_delta="evidence",
        origin="provider",
    )
    batch.capture(event)

    with pytest.raises(OSError, match="audit volume full"):
        batch.flush(reason="provider_end")
    with pytest.raises(CanonicalAuditConfigurationError, match="audit volume full"):
        batch.capture(event)
    assert any("Canonical stream audit batch failed" in message for message in runtime.error_logger.messages)


def test_begin_queue_item_preserves_explicit_habit_ineligibility():
    runtime = _runtime()
    item = _item(habit_learning_eligible=False)

    runtime_pipeline.begin_queue_item(runtime, item)

    assert runtime.current_request_meta["habit_learning_eligible"] is False
    assert (
        runtime._request_meta_by_id[item.request_id]["habit_learning_eligible"] is False
    )


def test_begin_queue_item_preserves_explicit_scheduler_context():
    runtime = _runtime()
    scheduler_context = {
        "kind": "cron",
        "task_id": "daily-report",
        "trigger": "manual",
    }
    item = _item(scheduler_context=scheduler_context)

    runtime_pipeline.begin_queue_item(runtime, item)

    assert runtime.current_request_meta["scheduler_context"] == scheduler_context
    assert (
        runtime._request_meta_by_id[item.request_id]["scheduler_context"]
        == scheduler_context
    )
    assert runtime.current_request_meta["scheduler_context"] is not scheduler_context


def test_begin_queue_item_preserves_multimodal_request_metadata():
    metadata = {
        "batch_id": "long-1",
        "media_count": 5,
        "attachment_receipts": [{"receipt_id": f"photo-{index}"} for index in range(5)],
    }
    request_content = {
        "version": 1,
        "parts": [
            {"type": "text", "item_index": 1, "text": "Compare all."},
            {
                "type": "media",
                "item_index": 2,
                "attachment_id": "photo-1",
                "modality": "image",
                "kind": "photo",
                "mime_type": "image/jpeg",
                "filename": "one.jpg",
                "caption": "",
                "local_ref": "/tmp/one.jpg",
                "size_bytes": 5,
                "sha256": "1" * 64,
                "transport": {"message_id": 1},
            },
        ],
    }
    manifest = tuple(request_content["parts"][1:])
    runtime = _runtime()
    item = _item(
        request_metadata=metadata,
        request_content=request_content,
        attachment_manifest=manifest,
    )

    runtime_pipeline.begin_queue_item(runtime, item)

    assert runtime.current_request_meta["request_metadata"] == metadata
    assert runtime._request_meta_by_id[item.request_id]["request_metadata"] == metadata
    assert runtime.current_request_meta["request_metadata"] is not metadata
    assert runtime.current_request_meta["request_content"] == request_content
    assert runtime.current_request_meta["request_content"] is not request_content
    assert runtime.current_request_meta["attachment_manifest"] == list(manifest)
    assert runtime.current_request_meta["attachment_manifest"][0] is not manifest[0]


def test_begin_queue_item_uses_monotonic_queue_age(monkeypatch):
    runtime = _runtime()
    item = _item(queued_monotonic=40.0)
    monkeypatch.setattr(runtime_pipeline.time, "monotonic", lambda: 42.5)

    start = runtime_pipeline.begin_queue_item(runtime, item)

    assert start.queued_monotonic == 40.0
    assert start.queue_wait_s == pytest.approx(2.5)


def test_queued_elapsed_uses_monotonic_clock(monkeypatch):
    item = _item(queued_monotonic=40.0)
    monkeypatch.setattr(runtime_pipeline.time, "monotonic", lambda: 43.0)

    assert runtime_pipeline.queued_elapsed_s(item) == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_build_turn_prompt_collects_context_sections_and_updates_audit_state():
    runtime = _runtime()
    item = _item()
    runtime.current_request_meta = {}

    prompt = await runtime_pipeline.build_turn_prompt(
        runtime, item, is_bridge_request=False
    )

    assert prompt.effective_prompt == "primer\nHello"
    assert prompt.extra_sections[0][0] == "CURRENT MESSAGE CONTEXT"
    assert prompt.extra_sections[0][2]["key"] == "current_message_context"
    assert prompt.extra_sections[0][2]["protected"] is True
    assert prompt.extra_sections[1:] == [
        ("Workzone", "/tmp/work"),
        ("Anatta", "Guide"),
    ]
    assert "codex-cli" in prompt.final_prompt
    assert runtime._thinking_chars_this_req == 0
    assert runtime._last_full_prompt_tokens == len(prompt.final_prompt) // 4


@pytest.mark.asyncio
async def test_build_turn_prompt_defers_fixed_gateway_until_backend_launch(tmp_path):
    runtime = _runtime()
    runtime.global_config.project_root = Path(__file__).resolve().parents[1]
    runtime.global_config.api_host = "127.0.0.1"
    runtime.global_config.workbench_port = 18800
    runtime.global_config.central_memory = {}
    runtime.global_config.wiki_provider = {}
    runtime.global_config.codex_cmd = "codex"

    access_root = tmp_path / "access"
    workspace = access_root / "workzone"
    workspace.mkdir(parents=True)

    def resolve_service_endpoint(service, *, expected_instance=None):
        assert service == "workbench"
        assert expected_instance == runtime.global_config.instance_id
        return {
            "service": service,
            "instance_id": expected_instance,
            "base_url": "http://127.0.0.1:18800",
        }

    backend_config = SimpleNamespace(
        name="zelda",
        model="gpt-test",
        workspace_dir=workspace,
        system_md=workspace / "agent.md",
        extra={},
        resolve_access_root=lambda: access_root,
    )
    backend = CodexCLIAdapter(backend_config, runtime.global_config)
    backend.tool_registry = ToolRegistry(
        allowed_tools=["file_read"],
        access_root=access_root,
        workspace_dir=workspace,
        secrets={},
        audit_context={
            "agent_name": runtime.name,
            "global_config": runtime.global_config,
            "_kernel": SimpleNamespace(
                resolve_service_endpoint=resolve_service_endpoint
            ),
        },
    )
    backend._hashi_mcp_enabled = True
    backend._external_mcp_server_names = ()

    manager = FlexibleBackendManager.__new__(FlexibleBackendManager)
    manager.config = runtime.config
    manager.current_backend = backend
    manager.runtime = runtime
    manager.agent_mode = "fixed"
    runtime.backend_manager = manager

    observed = []

    async def fake_generate_response(prompt, request_id, **_kwargs):
        invocation = current_hashi_mcp_invocation(backend)
        assert invocation is not None
        context_path = Path(invocation["context_path"])
        command = backend._build_cmd(prompt, workspace / f"{request_id}.txt")
        observed.append((request_id, context_path, command))
        return SimpleNamespace(is_success=True, text=request_id)

    backend.generate_response = fake_generate_response

    for request_id in ("req-fixed-a", "req-fixed-b"):
        item = _item(request_id=request_id)
        runtime_pipeline.begin_queue_item(runtime, item)
        turn = await runtime_pipeline.build_turn_prompt(
            runtime,
            item,
            is_bridge_request=False,
        )

        assert current_hashi_mcp_invocation(backend) is None
        assert not list((workspace / "backend_state").glob("*-hashi-mcp-*.json"))

        response = await manager.generate_response(turn.final_prompt, request_id)

        assert response.text == request_id
        assert current_hashi_mcp_invocation(backend) is None
        assert backend._active_hashi_mcp_invocations == {}

    assert observed[0][1] != observed[1][1]
    assert all(not context_path.exists() for _, context_path, _ in observed)
    for _, _, command in observed:
        overrides = [
            command[index + 1]
            for index, value in enumerate(command[:-1])
            if value == "-c"
            and command[index + 1].startswith("mcp_servers.hashi_tools=")
        ]
        assert len(overrides) == 1


def test_begin_queue_item_marks_typed_scheduled_jobs_isolated():
    runtime = _runtime()
    item = _item(
        source="scheduler",
        scheduler_context={
            "kind": "cron",
            "task_id": "sunny-scan-gmail",
            "trigger": "scheduled",
        },
    )

    runtime_pipeline.begin_queue_item(runtime, item)

    assert (
        runtime.current_request_meta["session_scope"]
        == runtime_pipeline.SESSION_SCOPE_ISOLATED
    )


@pytest.mark.parametrize(
    "source",
    [
        "scheduler",
        "scheduler-skill",
        "background:prompt",
        "background-job-event",
        "heartbeat",
        "cron",
        "proactive",
    ],
)
def test_begin_queue_item_isolates_every_agent_activity_source(source):
    runtime = _runtime()
    item = _item(source=source)

    runtime_pipeline.begin_queue_item(runtime, item)

    assert (
        runtime.current_request_meta["session_scope"]
        == runtime_pipeline.SESSION_SCOPE_ISOLATED
    )


def test_begin_queue_item_keeps_interactive_loop_setup_in_conversation():
    runtime = _runtime()
    item = _item(source="loop_skill")

    runtime_pipeline.begin_queue_item(runtime, item)

    assert (
        runtime.current_request_meta["session_scope"]
        == runtime_pipeline.SESSION_SCOPE_PERSISTENT
    )


@pytest.mark.asyncio
async def test_scheduled_job_prompt_excludes_prior_turn_context():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    observed = {}

    class _IsolatedAssembler:
        MAX_RECENT_EXCHANGES = 10
        turns_injection_enabled = True

        def build_prompt_payload(
            self,
            prompt,
            backend,
            *,
            extra_sections,
            inject_memory,
            incremental,
            recent_exchanges=None,
            pcm_profile="cloud",
        ):
            observed["inject_memory"] = inject_memory
            observed["recent_exchanges"] = recent_exchanges
            observed["extra_sections"] = list(extra_sections)
            return {
                "final_prompt": prompt,
                "audit": {"sections": []},
            }

    runtime.context_assembler = _IsolatedAssembler()
    item = _item(
        source="scheduler",
        prompt="Run Gmail only",
        scheduler_context={
            "kind": "cron",
            "task_id": "sunny-scan-gmail",
            "trigger": "scheduled",
        },
    )
    runtime_pipeline.begin_queue_item(runtime, item)

    prompt = await runtime_pipeline.build_turn_prompt(
        runtime,
        item,
        is_bridge_request=False,
    )

    assert prompt.effective_prompt == "primer\nRun Gmail only"
    assert prompt.incremental is False
    assert observed["inject_memory"] is False
    assert observed["recent_exchanges"] == []
    assert observed["extra_sections"][0][0] == "CURRENT MESSAGE CONTEXT"
    assert observed["extra_sections"][0][2]["key"] == "current_message_context"
    assert observed["extra_sections"][1:] == [("Workzone", "/tmp/work")]


@pytest.mark.asyncio
async def test_fixed_session_backend_uses_incremental_prompt():
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = "fixed"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id="persistent-session",
        persistent_session_busy=True,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    item = _item(source="text")

    runtime_pipeline.begin_queue_item(runtime, item)
    prompt = await runtime_pipeline.build_turn_prompt(
        runtime,
        item,
        is_bridge_request=False,
    )

    assert runtime.current_request_meta["session_scope"] == "persistent"
    assert prompt.incremental is True


class _DeltaPCMAssembler:
    """Deterministic assembler double for incremental-baseline pipeline tests."""

    MAX_RECENT_EXCHANGES = 10

    def __init__(self, static_texts):
        self._static_texts = list(static_texts)
        self.calls = 0

    def build_prompt_payload(
        self,
        prompt,
        backend,
        *,
        extra_sections,
        inject_memory,
        incremental,
        pcm_profile="cloud",
    ):
        index = min(self.calls, len(self._static_texts) - 1)
        self.calls += 1
        static = self._static_texts[index]
        static_section = {
            "key": "permanent_system",
            "title": "PERMANENT SYSTEM INSTRUCTIONS",
            "text": static,
            "authority": "permanent_system",
            "rank": 900,
            "protected": True,
            "metadata": {},
            "order": 1,
        }
        current_section = {
            "key": "current_user_request",
            "title": "CURRENT USER REQUEST",
            "text": prompt,
            "authority": "current_user",
            "rank": 600,
            "protected": True,
            "metadata": {},
            "order": 2,
        }
        return {
            "final_prompt": f"{static}\n\n{prompt}",
            "envelope": {
                "version": 1,
                "sections": [
                    {
                        "key": "permanent_system",
                        "content_sha256": hashlib.sha256(
                            static.encode("utf-8")
                        ).hexdigest(),
                    },
                    {
                        "key": "current_user_request",
                        "content_sha256": hashlib.sha256(
                            prompt.encode("utf-8")
                        ).hexdigest(),
                    },
                ],
            },
            "transport_snapshot": {
                "version": 1,
                "sections": [static_section, current_section],
                "removed_section_keys": [],
            },
            "audit": {},
        }


def _promote(runtime, item, success=True):
    runtime_pipeline.promote_pcm_baseline_after_delivery(
        runtime,
        item,
        SimpleNamespace(
            response=SimpleNamespace(is_success=success),
        ),
    )


@pytest.mark.asyncio
async def test_incremental_baseline_rebuilt_after_restart_recovery():
    """A recovered persistent session records its baseline after successful delivery."""
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = "fixed"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id="recovered-session",
        persistent_session_busy=True,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    runtime.context_assembler = _DeltaPCMAssembler(["STATIC-V1", "STATIC-V1"])
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    first = await runtime_pipeline.build_turn_prompt(
        runtime, item, is_bridge_request=False
    )

    assert first.incremental is True
    assert "STATIC-V1" in first.final_prompt
    assert getattr(item, "_pending_pcm_baseline", None) is not None
    _promote(runtime, item)

    item2 = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item2)
    second = await runtime_pipeline.build_turn_prompt(
        runtime, item2, is_bridge_request=False
    )
    # The unchanged static section is not re-sent on the next turn.
    assert "STATIC-V1" not in second.final_prompt
    assert second.prompt_audit.get("pcm_incremental", {}).get("mode") in {
        "request_only",
        "delta",
    }


@pytest.mark.asyncio
async def test_failed_delivery_does_not_advance_baseline():
    """A failed turn must not mark changed sections as delivered (A→B→A safety)."""
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = "fixed"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id="persistent-session",
        persistent_session_busy=True,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    runtime.context_assembler = _DeltaPCMAssembler(
        ["STATIC-A", "STATIC-B", "STATIC-B"]
    )
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)
    _promote(runtime, item)

    item2 = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item2)
    second = await runtime_pipeline.build_turn_prompt(
        runtime, item2, is_bridge_request=False
    )
    assert "STATIC-B" in second.final_prompt
    # Delivery fails: the baseline stays at A.
    _promote(runtime, item2, success=False)

    item3 = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item3)
    third = await runtime_pipeline.build_turn_prompt(
        runtime, item3, is_bridge_request=False
    )
    # B is still treated as a change and re-sent.
    assert "STATIC-B" in third.final_prompt


@pytest.mark.asyncio
async def test_a_to_b_to_a_section_reverts_are_resent():
    """A→B→A: after B was delivered, reverting to A is a real change."""
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = "fixed"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id="persistent-session",
        persistent_session_busy=True,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    runtime.context_assembler = _DeltaPCMAssembler(
        ["STATIC-A", "STATIC-B", "STATIC-A"]
    )
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)
    _promote(runtime, item)

    item2 = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item2)
    second = await runtime_pipeline.build_turn_prompt(
        runtime, item2, is_bridge_request=False
    )
    assert "STATIC-B" in second.final_prompt
    _promote(runtime, item2)

    item3 = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item3)
    third = await runtime_pipeline.build_turn_prompt(
        runtime, item3, is_bridge_request=False
    )
    # Reverting to A after B was delivered must be sent, not skipped.
    assert "STATIC-A" in third.final_prompt
    assert "UPDATED" in third.final_prompt


@pytest.mark.asyncio
async def test_isolated_turn_does_not_pollute_persistent_baseline():
    """An isolated activity run must not overwrite the persistent baseline."""
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = "fixed"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id=None,
        persistent_session_busy=True,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    runtime.context_assembler = _DeltaPCMAssembler(
        ["STATIC-V1", "STATIC-V2", "STATIC-V2"]
    )
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)
    runtime.backend_manager.current_backend._session_id = "persistent-session"
    _promote(runtime, item)
    assert runtime._pcm_baselines["persistent-session"]["permanent_system"] == (
        hashlib.sha256(b"STATIC-V1").hexdigest()
    )

    isolated = _item(source="text", session_scope="isolated_per_run")
    runtime_pipeline.begin_queue_item(runtime, isolated)
    await runtime_pipeline.build_turn_prompt(
        runtime, isolated, is_bridge_request=False
    )
    # The isolated turn saw STATIC-V2 but must not refresh the baseline.
    assert runtime._pcm_baselines["persistent-session"]["permanent_system"] == (
        hashlib.sha256(b"STATIC-V1").hexdigest()
    )

    item2 = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item2)
    second = await runtime_pipeline.build_turn_prompt(
        runtime, item2, is_bridge_request=False
    )
    # The persistent session still receives the changed section.
    assert "STATIC-V2" in second.final_prompt
    assert "UPDATED" in second.final_prompt


@pytest.mark.asyncio
async def test_stale_pending_baseline_is_not_promoted_by_another_backend():
    """A pending snapshot from an earlier turn must never be promoted later."""
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = "fixed"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id="persistent-session",
        persistent_session_busy=True,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    runtime.context_assembler = _DeltaPCMAssembler(["STATIC-A", "STATIC-B"])
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)
    _promote(runtime, item)

    item2 = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item2)
    await runtime_pipeline.build_turn_prompt(runtime, item2, is_bridge_request=False)
    _promote(runtime, item2, success=False)  # B was not delivered

    runtime.config.active_backend = "openrouter-api"
    runtime.backend_manager.agent_mode = "flex"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id=None,
        persistent_session_busy=False,
        capabilities=SimpleNamespace(
            supports_sessions=False,
            supports_thinking_stream=True,
        ),
        config=SimpleNamespace(model="m", extra=None),
    )
    other = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, other)
    await runtime_pipeline.build_turn_prompt(runtime, other, is_bridge_request=False)
    _promote(runtime, other, success=True)

    assert runtime._pcm_baselines["persistent-session"]["permanent_system"] == (
        hashlib.sha256(b"STATIC-A").hexdigest()
    )


@pytest.mark.asyncio
async def test_pending_baseline_is_request_scoped_for_concurrent_sessions():
    """Two Sessions building concurrently must not overwrite each other's pending."""
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = "fixed"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id="session-a",
        persistent_session_busy=True,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    runtime.context_assembler = _DeltaPCMAssembler(["STATIC-A", "STATIC-B"])
    item_a = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item_a)
    await runtime_pipeline.build_turn_prompt(runtime, item_a, is_bridge_request=False)

    runtime.backend_manager.current_backend._session_id = "session-b"
    item_b = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item_b)
    await runtime_pipeline.build_turn_prompt(runtime, item_b, is_bridge_request=False)

    # Both pending snapshots survive independently on their own request items.
    assert getattr(item_a, "_pending_pcm_baseline", None) is not None
    assert getattr(item_b, "_pending_pcm_baseline", None) is not None
    assert item_a._pending_pcm_baseline[1] == "session-a"
    assert item_b._pending_pcm_baseline[1] == "session-b"

    _promote(runtime, item_a)
    assert runtime._pcm_baselines["session-a"]["permanent_system"] == hashlib.sha256(
        b"STATIC-A"
    ).hexdigest()
    assert "session-b" not in runtime._pcm_baselines

    _promote(runtime, item_b)
    assert runtime._pcm_baselines["session-b"]["permanent_system"] == hashlib.sha256(
        b"STATIC-B"
    ).hexdigest()


@pytest.mark.asyncio
async def test_local_profile_uses_capacity_derived_prompt_budget(monkeypatch):
    """Local engines take the prompt budget from the actual model capacity."""
    runtime = _runtime()
    runtime.config.active_backend = "ollama-api"
    runtime.backend_manager.agent_mode = "flex"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id=None,
        persistent_session_busy=False,
        capabilities=SimpleNamespace(
            supports_sessions=False,
            supports_thinking_stream=True,
        ),
        config=SimpleNamespace(model="small", extra=None),
    )
    observed = {}

    class _BudgetAssembler:
        MAX_RECENT_EXCHANGES = 10

        def build_prompt_payload(
            self,
            prompt,
            backend,
            *,
            extra_sections,
            inject_memory,
            incremental,
            recent_exchanges=None,
            prompt_budget_tokens=None,
            pcm_profile="cloud",
        ):
            observed["budget"] = prompt_budget_tokens
            observed["profile"] = pcm_profile
            return {"final_prompt": prompt, "audit": {"sections": []}}

    runtime.context_assembler = _BudgetAssembler()
    from orchestrator import context_compaction

    monkeypatch.setattr(
        context_compaction,
        "resolve_capacity_profile",
        lambda *args, **kwargs: SimpleNamespace(usable_input_tokens=4321),
    )
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    await runtime_pipeline.build_turn_prompt(
        runtime, item, is_bridge_request=False
    )

    assert observed == {"budget": 4321, "profile": "local"}


@pytest.mark.asyncio
async def test_local_herv3_model_tool_support_disables_retrieval_reference():
    """A chat-only HERV3 model keeps memory/HCC inline: the pipeline resolves
    the selected model's model_tool_support configuration and passes
    retrieval_capable=False to the PCM assembler."""
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.agent_mode = "flex"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id=None,
        persistent_session_busy=False,
        capabilities=SimpleNamespace(
            supports_sessions=False,
            supports_thinking_stream=True,
        ),
        config=SimpleNamespace(model="qwen-local", extra=None),
    )
    runtime.backend_manager.get_her_v3_target = lambda: SimpleNamespace(
        provider="ollama-api", model="qwen-local"
    )
    runtime.backend_manager._her_v3_provider_option = lambda engine: {
        "pcm_profile": "local",
    }
    runtime.backend_manager._select_backend_cfg = (
        lambda engine, target_model: {
            "extra": {"model_tool_support": {"qwen-local": False}}
        }
    )
    observed = {}

    class _RetrievalAssembler:
        MAX_RECENT_EXCHANGES = 10
        turns_injection_enabled = False

        def build_prompt_payload(
            self,
            prompt,
            backend,
            *,
            extra_sections,
            inject_memory,
            incremental,
            recent_exchanges=None,
            prompt_budget_tokens=None,
            pcm_profile="cloud",
            retrieval_capable=None,
        ):
            observed["profile"] = pcm_profile
            observed["retrieval_capable"] = retrieval_capable
            return {"final_prompt": prompt, "audit": {"sections": []}}

    runtime.context_assembler = _RetrievalAssembler()
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    await runtime_pipeline.build_turn_prompt(
        runtime, item, is_bridge_request=False
    )

    assert observed["profile"] == "local"
    assert observed["retrieval_capable"] is False


@pytest.mark.parametrize(
    ("model_tool_support", "expected"),
    [
        ({"deepseek-v4-pro": False}, False),
        ({"deepseek-v4-pro": True}, None),
    ],
)
@pytest.mark.asyncio
async def test_cloud_herv3_model_tool_support_sets_retrieval_capability(
    model_tool_support, expected
):
    """Cloud projection must honour the selected model's tool support too.

    HERV3 only attaches native function schemas when the Provider enables
    tools for the selected model. A Cloud-profile chat-only model therefore
    keeps the full text catalogue (retrieval_capable=False), while a
    tool-capable model leaves the assembler default untouched.
    """
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.agent_mode = "flex"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id=None,
        persistent_session_busy=False,
        capabilities=SimpleNamespace(
            supports_sessions=False,
            supports_thinking_stream=True,
        ),
        config=SimpleNamespace(model="deepseek-v4-pro", extra=None),
    )
    runtime.backend_manager.get_her_v3_target = lambda: SimpleNamespace(
        provider="deepseek-api", model="deepseek-v4-pro"
    )
    runtime.backend_manager._her_v3_provider_option = lambda engine: {}
    runtime.backend_manager._select_backend_cfg = (
        lambda engine, target_model: {
            "engine": "deepseek-api",
            "model": "deepseek-v4-pro",
            "model_tool_support": model_tool_support,
        }
    )
    observed = {}

    class _RetrievalAssembler:
        MAX_RECENT_EXCHANGES = 10
        turns_injection_enabled = False

        def build_prompt_payload(
            self,
            prompt,
            backend,
            *,
            extra_sections,
            inject_memory,
            incremental,
            recent_exchanges=None,
            prompt_budget_tokens=None,
            pcm_profile="cloud",
            retrieval_capable=None,
        ):
            observed["profile"] = pcm_profile
            observed["retrieval_capable"] = retrieval_capable
            return {"final_prompt": prompt, "audit": {"sections": []}}

    runtime.context_assembler = _RetrievalAssembler()
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)
    await runtime_pipeline.build_turn_prompt(
        runtime, item, is_bridge_request=False
    )

    assert observed["profile"] == "cloud"
    assert observed["retrieval_capable"] is expected


@pytest.mark.asyncio
async def test_build_turn_prompt_passes_backend_pcm_token_budget():
    runtime = _runtime()
    runtime.config.active_backend = "openrouter-api"
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id=None,
        config=SimpleNamespace(extra={"pcm_prompt_token_budget": 32_000}),
        capabilities=SimpleNamespace(
            supports_sessions=False,
            supports_thinking_stream=True,
        ),
    )
    observed = {}

    class _BudgetAssembler:
        MAX_RECENT_EXCHANGES = 10

        def build_prompt_payload(
            self,
            prompt,
            backend,
            *,
            extra_sections,
            inject_memory,
            incremental,
            recent_exchanges=None,
            prompt_budget_tokens,
            pcm_profile="cloud",
        ):
            observed["backend"] = backend
            observed["prompt_budget_tokens"] = prompt_budget_tokens
            observed["pcm_profile"] = pcm_profile
            return {"final_prompt": prompt, "audit": {"sections": []}}

    runtime.context_assembler = _BudgetAssembler()
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)

    await runtime_pipeline.build_turn_prompt(
        runtime,
        item,
        is_bridge_request=False,
    )

    assert observed == {
        "backend": "openrouter-api",
        "prompt_budget_tokens": 32_000,
        "pcm_profile": "cloud",
    }


@pytest.mark.asyncio
async def test_direct_small_ollama_projects_discovery_without_losing_pcm(tmp_path):
    from adapters.ollama_api import OllamaAdapter
    from orchestrator.bridge_memory import BridgeContextAssembler, BridgeMemoryStore
    from orchestrator.pcm import render_pcm_document

    runtime = _runtime()
    runtime.config.active_backend = "ollama-api"
    pcm = tmp_path / "agent.md"
    pcm.write_text(render_pcm_document(
        persona="KEEP_PERSONA", system="KEEP_SYSTEM", memory="",
    ), encoding="utf-8")
    backend = OllamaAdapter(SimpleNamespace(
        name="small", engine="ollama-api", model="small-qwen",
        workspace_dir=tmp_path, system_md=pcm,
        # This test exercises the Ollama reference projection machinery, so it
        # pins the cloud PCM profile explicitly; ollama-api otherwise defaults
        # to the local profile, which omits the text tool catalogue entirely.
        extra={"pcm_profile": "cloud", "model_capabilities": {"small-qwen": {
            "ollama_native_context": True, "context_window_tokens": 8192,
            "response_headroom_tokens": 2048, "ollama_max_input_chars": 25000,
        }}},
    ), SimpleNamespace())
    runtime.backend_manager.current_backend = backend
    discovery = "- file_read: " + ("extended discovery details " * 1200).rstrip()
    runtime.context_assembler = BridgeContextAssembler(
        BridgeMemoryStore(tmp_path), pcm,
        tool_catalog_provider=lambda: [("file_read", discovery.partition(": ")[2])],
    )
    item = _item(source="text", prompt="KEEP_CURRENT_TASK")
    runtime_pipeline.begin_queue_item(runtime, item)

    prompt = await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)

    assert "KEEP_CURRENT_TASK" in prompt.final_prompt
    assert "KEEP_SYSTEM" in prompt.final_prompt
    assert "KEEP_PERSONA" in prompt.final_prompt
    assert discovery not in prompt.final_prompt
    assert "file_read" in prompt.final_prompt
    projection = runtime._last_prompt_audit["model_reference_projection"]
    original = Path(projection["saved_reference"]).read_text(encoding="utf-8")
    assert discovery in original
    assert projection["projected_chars"] < projection["original_chars"]
    backend.config.model = "other-model"
    runtime_pipeline.begin_queue_item(runtime, item)
    other = await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)
    assert discovery in other.final_prompt
    backend.config.extra["ollama_native_context"] = True
    runtime_pipeline.begin_queue_item(runtime, item)
    legacy = await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)
    assert discovery in legacy.final_prompt


@pytest.mark.asyncio
async def test_her_fixed_backend_replaces_assembled_pcm_with_typed_transport(
    monkeypatch,
):
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.agent_mode = "fixed"
    observed = {}
    captured_bindings = []
    monkeypatch.setattr(
        runtime_session,
        "capture_backend_binding",
        lambda _runtime, *, request_id: captured_bindings.append(request_id),
    )

    class _HERAssembler:
        turns_injection_enabled = True
        saved_memory_injection_enabled = True
        MAX_RECENT_EXCHANGES = 8

        def build_prompt_payload(self, prompt, backend, **_kwargs):
            assert backend == "her-v2"
            return {
                "final_prompt": "FULL PCM MUST NOT CROSS THE BACKEND BOUNDARY",
                "transport_snapshot": {
                    "version": 1,
                    "sections": [
                        {
                            "key": "permanent_system",
                            "title": "SYSTEM",
                            "text": "policy",
                            "authority": "permanent_system",
                            "rank": 0,
                            "protected": True,
                            "metadata": {},
                            "order": 0,
                        }
                    ],
                },
                "audit": {"incremental": True, "sections": []},
                "envelope": {"version": 1, "sections": []},
            }

    class _HERBackend:
        _session_id = "her-session-existing"
        persistent_session_busy = False
        capabilities = SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        )

        def prepare_fixed_turn_input(self, **kwargs):
            observed.update(kwargs)
            return (
                "HASHI_HER_FIXED_ENVELOPE_V1\n{\"operation\":\"append_turn\"}",
                {
                    "operation": "append_turn",
                    "incremental": True,
                    "transport_chars": 70,
                },
            )

    runtime.context_assembler = _HERAssembler()
    runtime.backend_manager.current_backend = _HERBackend()
    item = _item()
    runtime_pipeline.begin_queue_item(runtime, item)

    prompt = await runtime_pipeline.build_turn_prompt(
        runtime,
        item,
        is_bridge_request=False,
    )

    assert prompt.final_prompt.startswith("HASHI_HER_FIXED_ENVELOPE_V1")
    assert "FULL PCM" not in prompt.final_prompt
    assert prompt.incremental is True
    assert observed["user_message"].endswith("Hello")
    assert "primer" in observed["user_message"]
    assert observed["request_id"] == "req-1"
    assert prompt.prompt_audit["her_fixed_backend"]["operation"] == "append_turn"
    assert captured_bindings == ["req-1"]


@pytest.mark.asyncio
async def test_agent_activity_her_preparation_opens_fresh_provider_session(
    monkeypatch,
):
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.agent_mode = "fixed"
    captured_bindings = []
    monkeypatch.setattr(
        runtime_session,
        "capture_backend_binding",
        lambda _runtime, *, request_id: captured_bindings.append(request_id),
    )

    class _HERAssembler:
        turns_injection_enabled = True
        saved_memory_injection_enabled = True
        MAX_RECENT_EXCHANGES = 8

        def build_prompt_payload(self, prompt, backend, **_kwargs):
            return {
                "final_prompt": prompt,
                "audit": {"incremental": False, "sections": []},
                "envelope": {"version": 1, "sections": []},
            }

    class _HERBackend:
        def __init__(self):
            self._session_id = "closed-conversation-provider-session"
            self.persistent_session_busy = False
            self.seen_session_ids = []
            self.capabilities = SimpleNamespace(
                supports_sessions=True,
                supports_thinking_stream=True,
            )

        def prepare_fixed_turn_input(self, **_kwargs):
            self.seen_session_ids.append(self._session_id)
            operation = "open_session" if self._session_id is None else "append_turn"
            if self._session_id is None:
                self._session_id = "activity-provider-session"
            return (
                f'HASHI_HER_FIXED_ENVELOPE_V1\n{{"operation":"{operation}"}}',
                {
                    "operation": operation,
                    "incremental": operation == "append_turn",
                    "transport_chars": 80,
                },
            )

    backend = _HERBackend()
    runtime.context_assembler = _HERAssembler()
    runtime.backend_manager.current_backend = backend
    item = _item(source="scheduler")
    runtime_pipeline.begin_queue_item(runtime, item)

    prompt = await runtime_pipeline.build_turn_prompt(
        runtime,
        item,
        is_bridge_request=False,
    )

    assert backend.seen_session_ids == [None]
    assert backend._session_id == "closed-conversation-provider-session"
    assert prompt.prompt_audit["her_fixed_backend"]["operation"] == "open_session"
    assert prompt.incremental is False
    assert captured_bindings == []
    assert item._isolated_provider_session_id == "activity-provider-session"

    generation_session_ids = []

    async def generate_response(*_args, **_kwargs):
        generation_session_ids.append(backend._session_id)
        return SimpleNamespace(is_success=True, text="done")

    runtime.backend_manager.generate_response = generate_response
    await runtime_pipeline.run_backend_generation(
        runtime,
        item,
        prompt.final_prompt,
        on_stream_event=lambda _event: None,
    )

    assert generation_session_ids == ["activity-provider-session"]
    assert backend._session_id == "closed-conversation-provider-session"


@pytest.mark.asyncio
async def test_build_turn_prompt_keeps_bare_continue_as_current_user_text():
    runtime = _runtime()
    original_item = _item(
        request_id="req-original",
        prompt="Research the topic deeply and write the requested report",
        summary="Deep research",
    )
    runtime_pipeline.begin_queue_item(runtime, original_item)
    runtime_retry.remember_interrupted_task(
        runtime,
        runtime.current_request_meta,
        backend="codex-cli",
    )

    continuation = _item(
        request_id="req-continue",
        prompt="You can continue now",
        summary="Continue",
    )
    runtime_pipeline.begin_queue_item(runtime, continuation)
    prompt = await runtime_pipeline.build_turn_prompt(
        runtime,
        continuation,
        is_bridge_request=False,
    )

    assert prompt.effective_prompt.endswith("You can continue now")
    assert original_item.prompt not in prompt.effective_prompt
    assert "resumed_interrupted_task" not in runtime.current_request_meta
    assert not hasattr(continuation, "_resumed_interrupted_task")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "flex"])
async def test_build_turn_prompt_uses_ordered_scheduler_history_without_binding(
    mode,
):
    runtime = _runtime()
    runtime.config.active_backend = "codex-cli"
    runtime.backend_manager.agent_mode = mode

    async def pre_turn(item, _prompt, *, is_bridge_request):
        return runtime_cross_session.context_section(runtime, item)

    runtime._build_pre_turn_context_sections = pre_turn
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id="primary-session",
        persistent_session_busy=False,
        capabilities=SimpleNamespace(
            supports_sessions=True,
            supports_thinking_stream=True,
        ),
    )
    runtime_retry.remember_interrupted_task(
        runtime,
        {
            "request_id": "req-stopped",
            "chat_id": 123,
            "prompt": "Older primary-session task",
            "source": "text",
            "summary": "Older task",
        },
        backend="codex-cli",
    )
    scheduler_item = _item(
        request_id="req-scheduler",
        source="scheduler",
        prompt="Run the newer scheduled task",
        summary="Cron Task [newer]",
    )
    scheduler_response = SimpleNamespace(
        is_success=True,
        stop_reason="max_iterations",
        stream_metadata={
            "completion_status": "incomplete",
            "completion_stop_reason": "max_iterations",
            "recommended_action": "continue",
            "pending_interaction": {
                "kind": "continuation",
                "token": "CONTINUE",
            },
        },
    )
    runtime_cross_session.record_turn_result(
        runtime,
        scheduler_item,
        assistant_text="Newer scheduler task is incomplete. CONTINUE.",
        response=scheduler_response,
        delivered=True,
        completion_path="foreground",
    )
    continuation = _item(
        request_id="req-continue",
        prompt="continue.",
        summary="Continue",
    )
    runtime_pipeline.begin_queue_item(runtime, continuation)

    prompt = await runtime_pipeline.build_turn_prompt(
        runtime,
        continuation,
        is_bridge_request=False,
    )

    assert prompt.effective_prompt.endswith("continue.")
    assert "Newer scheduler task is incomplete" not in prompt.effective_prompt
    assert "Newer scheduler task is incomplete" in prompt.final_prompt
    assert "Older primary-session task" not in prompt.effective_prompt
    assert runtime.current_request_meta["session_scope"] == "persistent"
    assert "resume_session_id" not in runtime.current_request_meta
    assert prompt.incremental is (mode == "fixed")


@pytest.mark.asyncio
async def test_build_turn_prompt_leaves_unrelated_request_unchanged_with_stopped_task_saved():
    runtime = _runtime()
    runtime_retry.remember_interrupted_task(
        runtime,
        {
            "request_id": "req-original",
            "chat_id": 123,
            "prompt": "Finish the original task",
            "source": "text",
            "summary": "Original",
        },
        backend="codex-cli",
    )
    item = _item(prompt="Write a new report")
    runtime_pipeline.begin_queue_item(runtime, item)

    prompt = await runtime_pipeline.build_turn_prompt(
        runtime, item, is_bridge_request=False
    )

    assert prompt.effective_prompt == "primer\nWrite a new report"
    assert "resumed_interrupted_task" not in runtime.current_request_meta


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "mode",
        "supports_sessions",
        "session_id",
        "expected_profile",
        "expected_incremental",
    ),
    [
        ("fixed", True, "cli-session", "memory_plus_session", True),
        ("flex", False, None, "memory_plus_stateless", False),
    ],
)
async def test_build_turn_prompt_routes_memory_plus_by_backend_capability(
    mode,
    supports_sessions,
    session_id,
    expected_profile,
    expected_incremental,
):
    runtime = _runtime()
    item = _item()
    runtime.current_request_meta = {}
    (runtime.workspace_dir / "state.json").write_text(
        json.dumps(
            {
                "agent_mode": mode,
                "memory_plus": {"enabled": True},
            }
        ),
        encoding="utf-8",
    )
    runtime.backend_manager.agent_mode = mode
    runtime.backend_manager.current_backend = SimpleNamespace(
        _session_id=session_id,
        capabilities=SimpleNamespace(
            supports_sessions=supports_sessions,
            supports_thinking_stream=True,
        ),
    )
    observed: dict[str, object] = {}

    async def build_sections(
        item,
        prompt,
        *,
        is_bridge_request,
        metadata,
    ):
        observed["metadata"] = metadata
        return [("Memory+ Continuity", "compact card")]

    class Assembler:
        def build_prompt_payload(
            self,
            prompt,
            backend,
            *,
            extra_sections,
            inject_memory,
            incremental,
            context_profile,
            pcm_profile="cloud",
        ):
            observed["profile"] = context_profile
            observed["incremental"] = incremental
            return {
                "final_prompt": prompt,
                "audit": {"sections": []},
            }

    runtime._build_pre_turn_context_sections = build_sections
    runtime.context_assembler = Assembler()

    await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)

    assert observed["profile"] == expected_profile
    assert observed["incremental"] is expected_incremental
    assert observed["metadata"]["supports_sessions"] is supports_sessions
    assert observed["metadata"]["incremental"] is expected_incremental


@pytest.mark.asyncio
async def test_run_backend_generation_returns_foreground_response():
    runtime = _runtime()
    item = _item()

    generation = await runtime_pipeline.run_backend_generation(
        runtime,
        item,
        "final",
        on_stream_event=None,
    )

    assert generation.detached is False
    assert generation.response.text == "ok"
    assert runtime.backend_manager.calls[0]["final_prompt"] == "final"
    assert runtime.is_generating is False


@pytest.mark.asyncio
async def test_run_backend_generation_detaches_background_task():
    runtime = _runtime()
    runtime.config.extra = {"background_mode": True, "background_detach_after": 0.01}
    runtime.backend_manager = _BackendManager(
        response=SimpleNamespace(is_success=True, text="late"), delay_s=0.05
    )
    item = _item()

    generation = await runtime_pipeline.run_backend_generation(
        runtime,
        item,
        "final",
        on_stream_event=None,
    )

    assert generation.detached is True
    assert generation.response is None
    assert generation.generation_task is not None
    assert runtime.is_generating is False
    assert (await generation.generation_task).text == "late"


@pytest.mark.asyncio
async def test_run_backend_generation_isolates_and_restores_fixed_provider_session():
    runtime = _runtime()
    runtime.config.extra = {
        "background_mode": True,
        "background_detach_after": 0.001,
    }
    backend = SimpleNamespace(
        _session_id="primary-thread",
        capabilities=SimpleNamespace(supports_sessions=True),
    )
    observed_session_ids = []

    class _FixedSessionManager:
        agent_mode = "fixed"
        current_backend = backend

        async def generate_response(self, *_args, **_kwargs):
            observed_session_ids.append(backend._session_id)
            await asyncio.sleep(0.01)
            backend._session_id = "isolated-scheduler-thread"
            return SimpleNamespace(is_success=True, text="scheduled result")

    runtime.backend_manager = _FixedSessionManager()
    item = _item(
        source="scheduler",
        scheduler_context={
            "kind": "cron",
            "task_id": "sunny-scan-gmail",
            "trigger": "scheduled",
        },
    )
    runtime_pipeline.begin_queue_item(runtime, item)

    generation = await runtime_pipeline.run_backend_generation(
        runtime,
        item,
        "scheduled prompt",
        on_stream_event=None,
    )

    assert observed_session_ids == [None]
    assert backend._session_id == "primary-thread"
    assert generation.detached is False
    assert generation.generation_task is None
    assert generation.response.text == "scheduled result"
    assert runtime.is_generating is False


@pytest.mark.asyncio
async def test_run_backend_generation_restores_provider_session_after_failure():
    runtime = _runtime()
    backend = SimpleNamespace(
        _session_id="primary-thread",
        capabilities=SimpleNamespace(supports_sessions=True),
    )

    class _FailingFixedSessionManager:
        agent_mode = "fixed"
        current_backend = backend

        async def generate_response(self, *_args, **_kwargs):
            assert backend._session_id is None
            backend._session_id = "failed-scheduler-thread"
            raise RuntimeError("provider failed")

    runtime.backend_manager = _FailingFixedSessionManager()
    item = _item(
        source="scheduler-recovery",
        scheduler_context={
            "kind": "heartbeat",
            "task_id": "health-check",
            "trigger": "recovery",
        },
    )
    runtime_pipeline.begin_queue_item(runtime, item)

    with pytest.raises(RuntimeError, match="provider failed"):
        await runtime_pipeline.run_backend_generation(
            runtime,
            item,
            "recovery prompt",
            on_stream_event=None,
        )

    assert backend._session_id == "primary-thread"
    assert runtime.is_generating is False


@pytest.mark.asyncio
async def test_run_backend_generation_restores_provider_session_after_cancellation():
    runtime = _runtime()
    backend = SimpleNamespace(
        _session_id="primary-thread",
        capabilities=SimpleNamespace(supports_sessions=True),
    )
    entered = asyncio.Event()

    class _BlockingFixedSessionManager:
        agent_mode = "fixed"
        current_backend = backend

        async def generate_response(self, *_args, **_kwargs):
            assert backend._session_id is None
            backend._session_id = "cancelled-scheduler-thread"
            entered.set()
            await asyncio.Event().wait()

    runtime.backend_manager = _BlockingFixedSessionManager()
    item = _item(
        source="scheduler",
        scheduler_context={
            "kind": "cron",
            "task_id": "daily-report",
            "trigger": "manual",
        },
    )
    runtime_pipeline.begin_queue_item(runtime, item)
    task = asyncio.create_task(
        runtime_pipeline.run_backend_generation(
            runtime,
            item,
            "manual prompt",
            on_stream_event=None,
        )
    )
    await entered.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert backend._session_id == "primary-thread"
    assert runtime.is_generating is False


@pytest.mark.asyncio
async def test_run_backend_generation_keeps_normal_fixed_provider_session():
    runtime = _runtime()
    backend = SimpleNamespace(
        _session_id="primary-thread",
        capabilities=SimpleNamespace(supports_sessions=True),
    )
    observed_session_ids = []

    class _FixedSessionManager:
        agent_mode = "fixed"
        current_backend = backend

        async def generate_response(self, *_args, **_kwargs):
            observed_session_ids.append(backend._session_id)
            backend._session_id = "primary-thread-next-turn"
            return SimpleNamespace(is_success=True, text="normal result")

    runtime.backend_manager = _FixedSessionManager()
    item = _item(source="text")
    runtime_pipeline.begin_queue_item(runtime, item)

    generation = await runtime_pipeline.run_backend_generation(
        runtime,
        item,
        "normal prompt",
        on_stream_event=None,
    )

    assert observed_session_ids == ["primary-thread"]
    assert backend._session_id == "primary-thread-next-turn"
    assert generation.response.text == "normal result"


def test_log_backend_finished_records_structured_maintenance():
    runtime = _runtime()
    item = _item()
    response = SimpleNamespace(is_success=True, text="hello", error=None)

    runtime_pipeline.log_backend_finished(
        runtime,
        item,
        response,
        backend_elapsed_s=1.234,
        final_prompt="final prompt",
    )

    assert "Backend finished req-1" in runtime.logger.messages[0]
    event, fields = runtime.maintenance_events[0]
    assert event == "backend_finished"
    assert fields["elapsed_s"] == "1.23"
    assert fields["text_len"] == 5
    assert fields["final_prompt_len"] == len("final prompt")


@pytest.mark.asyncio
async def test_cleanup_interactive_feedback_stops_typing_and_deletes_placeholder():
    runtime = _runtime()
    deleted = []
    flushed = []
    stop_typing = None

    async def _typing_task():
        await stop_typing.wait()

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(_typing_task())
    runtime._flush_thinking = lambda chat_id: flushed.append(chat_id)

    async def _delete_message(**kwargs):
        deleted.append(kwargs)

    runtime.app = SimpleNamespace(bot=SimpleNamespace(delete_message=_delete_message))
    placeholder = SimpleNamespace(message_id=99)

    await runtime_pipeline.cleanup_interactive_feedback(
        runtime,
        _item(),
        stop_typing=stop_typing,
        typing_task=typing_task,
        escalation_task=None,
        think_flush_task=None,
        placeholder=placeholder,
    )

    assert typing_task.done()
    assert deleted == [{"chat_id": 123, "message_id": 99}]
    assert flushed == []


@pytest.mark.asyncio
async def test_cleanup_interactive_feedback_can_leave_stream_owned_placeholder():
    runtime = _runtime()
    stop_typing = asyncio.Event()

    async def _typing_task():
        await stop_typing.wait()

    typing_task = asyncio.create_task(_typing_task())
    runtime._flush_thinking = lambda chat_id: None
    placeholder = SimpleNamespace(message_id=99)

    await runtime_pipeline.cleanup_interactive_feedback(
        runtime,
        _item(),
        stop_typing=stop_typing,
        typing_task=typing_task,
        escalation_task=None,
        think_flush_task=None,
        placeholder=placeholder,
        delete_placeholder=False,
    )

    assert typing_task.done()
    assert runtime.app.bot.deleted == []


@pytest.mark.asyncio
async def test_cleanup_verbose_rollover_deletes_only_active_message():
    runtime = _runtime()
    placeholder = SimpleNamespace(message_id=77)
    active_message = SimpleNamespace(message_id=78)
    display_state = runtime_pipeline.VerboseDisplayState(
        current_message=active_message,
        message_ids=[77, 78],
        rollover_count=1,
    )

    await runtime_pipeline.cleanup_interactive_feedback(
        runtime,
        _item(),
        stop_typing=None,
        typing_task=None,
        escalation_task=None,
        think_flush_task=None,
        placeholder=placeholder,
        verbose_display_state=display_state,
    )

    assert runtime.app.bot.deleted == [{"chat_id": 123, "message_id": 78}]


@pytest.mark.asyncio
async def test_cleanup_does_not_delete_live_verbose_placeholder_twice():
    runtime = _runtime()
    placeholder = SimpleNamespace(message_id=77)
    display_state = runtime_pipeline.VerboseDisplayState(
        current_message=None,
        message_ids=[77],
        deleted_message_ids={77},
    )

    await runtime_pipeline.cleanup_interactive_feedback(
        runtime,
        _item(),
        stop_typing=None,
        typing_task=None,
        escalation_task=None,
        think_flush_task=None,
        placeholder=placeholder,
        verbose_display_state=display_state,
    )

    assert runtime.app.bot.deleted == []


@pytest.mark.asyncio
async def test_cleanup_preserves_older_verbose_card_after_live_display_stopped():
    runtime = _runtime()
    placeholder = SimpleNamespace(message_id=77)
    display_state = runtime_pipeline.VerboseDisplayState(
        current_message=None,
        message_ids=[77, 78],
        ever_activated=True,
    )

    await runtime_pipeline.cleanup_interactive_feedback(
        runtime,
        _item(),
        stop_typing=None,
        typing_task=None,
        escalation_task=None,
        think_flush_task=None,
        placeholder=placeholder,
        verbose_display_state=display_state,
    )

    assert runtime.app.bot.deleted == []


@pytest.mark.asyncio
async def test_cleanup_interactive_feedback_propagates_queue_worker_cancellation():
    runtime = _runtime()
    child_started = asyncio.Event()
    child_cancelled = asyncio.Event()
    release_child = asyncio.Event()

    async def _stubborn_feedback_task():
        child_started.set()
        try:
            await release_child.wait()
        except asyncio.CancelledError:
            child_cancelled.set()
            await release_child.wait()

    escalation_task = asyncio.create_task(_stubborn_feedback_task())
    await child_started.wait()
    cleanup_task = asyncio.create_task(
        runtime_pipeline.cleanup_interactive_feedback(
            runtime,
            _item(),
            stop_typing=None,
            typing_task=None,
            escalation_task=escalation_task,
            think_flush_task=None,
            placeholder=None,
        )
    )
    await asyncio.sleep(0)

    cleanup_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cleanup_task, timeout=0.5)

    assert child_cancelled.is_set()
    release_child.set()
    await escalation_task


@pytest.mark.asyncio
async def test_cleanup_interactive_feedback_has_hard_child_deadline(monkeypatch):
    runtime = _runtime()
    release_child = asyncio.Event()

    async def _stubborn_feedback_task():
        try:
            await release_child.wait()
        except asyncio.CancelledError:
            await release_child.wait()

    monkeypatch.setattr(
        runtime_pipeline,
        "INTERACTIVE_FEEDBACK_CLEANUP_TIMEOUT_SECONDS",
        0.01,
    )
    typing_task = asyncio.create_task(_stubborn_feedback_task())

    await asyncio.wait_for(
        runtime_pipeline.cleanup_interactive_feedback(
            runtime,
            _item(),
            stop_typing=None,
            typing_task=typing_task,
            escalation_task=None,
            think_flush_task=None,
            placeholder=None,
        ),
        timeout=0.5,
    )

    assert any(
        "timed out for typing" in message
        for message in runtime.error_logger.messages
    )
    release_child.set()
    await typing_task


@pytest.mark.asyncio
async def test_setup_interactive_feedback_creates_placeholder_and_cleanup_tasks():
    runtime = _runtime()
    telegram_stream_policy.set_typing_enabled(runtime, True)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert runtime.app.bot.sent == [
        {
            "chat_id": 123,
            "text": "typing",
            "parse_mode": None,
            "disable_notification": True,
        }
    ]
    assert feedback.placeholder.message_id == 77
    assert feedback.typing_task is not None
    assert feedback.escalation_task is not None
    assert feedback.answer_preview_task is None
    assert feedback.answer_stream_state is None
    assert feedback.stream_callback is not None
    assert feedback.think_flush_task is not None
    assert feedback.preference_event is not None
    assert callable(feedback.on_stream_event)
    feedback.stop_typing.set()
    await feedback.typing_task
    await feedback.escalation_task
    await feedback.think_flush_task
    runtime_pipeline.release_display_preference_event(
        runtime,
        feedback.preference_event,
    )


@pytest.mark.asyncio
async def test_agent_activity_start_is_visible_when_typing_is_disabled():
    runtime = _runtime()
    telegram_stream_policy.set_typing_enabled(runtime, False)
    runtime.get_agent_activity_start_placeholder = lambda item: (
        f"started: {item.summary}",
        None,
    )
    item = _item(
        source="scheduler",
        summary="Cron Task [morning-report]",
        session_surface="agent-activity",
    )

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        item,
    )

    assert runtime.app.bot.sent == [
        {
            "chat_id": 123,
            "text": "started: Cron Task [morning-report]",
            "parse_mode": None,
            "disable_notification": True,
        }
    ]
    assert feedback.placeholder.message_id == 77
    assert feedback.typing_task is None
    feedback.stop_typing.set()
    await feedback.escalation_task
    await feedback.think_flush_task
    runtime_pipeline.release_display_preference_event(
        runtime,
        feedback.preference_event,
    )


@pytest.mark.asyncio
async def test_medium_her_v2_sends_each_task_acknowledgement_event_once():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    sent = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=len(sent))

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.on_stream_event is not None
    event = StreamEvent(
        kind=KIND_ACKNOWLEDGEMENT,
        summary="I will inspect the requested logs and report only the findings.",
        event_id="req-1:ack:initial",
        delivery_class=DELIVERY_USER_COMMENTARY,
        origin="her_v2",
        phase="initial",
    )
    await feedback.on_stream_event(event)
    await feedback.on_stream_event(event)

    assert len(sent) == 1
    assert sent[0][0] == 123
    assert sent[0][1].startswith("💬 ")
    assert sent[0][2]["_purpose"] == "task_acknowledgement"
    assert any(
        "acknowledgement policy" in message for message in runtime.logger.messages
    )
    assert any(
        "acknowledgement accepted by transport" in message
        for message in runtime.logger.messages
    )


@pytest.mark.asyncio
async def test_her_message_audit_preserves_exact_commentary_and_transport_status():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "max"
    exact_text = "了解しました。計画の作成を開始しますね。\n次の確認段階で報告します。"

    async def _send_text(_chat_id, _text, **_kwargs):
        return SimpleNamespace(message_id=91)

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary=exact_text,
            event_id="req-1:persona:planning:started",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="planning",
            provenance="persona_renderer",
            detail="persona_renderer_fallback=false",
        )
    )

    audit_path = runtime.workspace_dir / "backend_state" / "her_message_audit.jsonl"
    records = [
        json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [record["status"] for record in records] == [
        "generated",
        "transport_accepted",
    ]
    assert records[0]["text"] == exact_text
    assert records[0]["text_sha256"] == records[1]["text_sha256"]
    assert records[0]["provenance"] == "persona_renderer"
    assert records[0]["detail"] == "persona_renderer_fallback=false"
    if os.name != "nt":
        assert audit_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_her_short_commentary_renders_markdown_before_telegram_delivery():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"
    exact_text = (
        "记录 A/B 核对结果：**两份记录都只有 Finance 侧确认，没有 HR 审批人**。\n\n"
        "- **记录 A**：财务负责人确认数据权限，无任何 HR 人员。\n"
        "- **记录 B**：财务负责人确认 datasets 1-5；模板虽提到\"需要 HR 确认\"，"
        "但记录里没有 HR 人员出现。\n\n"
        "**结论：HR 审批人没有证据，保持清空，不瞎编。** ✅"
    )
    sent = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=92)

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary=exact_text,
            event_id="req-1:persona:execution:evidence",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_primary",
            phase="execution",
            provenance="primary_model",
        )
    )

    assert len(sent) == 1
    chat_id, delivered_text, kwargs = sent[0]
    assert chat_id == 123
    assert kwargs["parse_mode"] == "HTML"
    assert kwargs["_purpose"] == "task_commentary"
    assert delivered_text.startswith("💬 ")
    assert "<b>两份记录都只有 Finance 侧确认，没有 HR 审批人</b>" in delivered_text
    assert "- <b>记录 A</b>：" in delivered_text
    assert "- <b>记录 B</b>：" in delivered_text
    assert "<b>结论：HR 审批人没有证据，保持清空，不瞎编。</b>" in delivered_text
    assert "**" not in delivered_text

    records = [
        json.loads(line)
        for line in (
            runtime.workspace_dir / "backend_state" / "her_message_audit.jsonl"
        )
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[0]["text"] == exact_text
    assert records[0]["text_sha256"] == records[1]["text_sha256"]


@pytest.mark.asyncio
async def test_her_commentary_uses_long_sender_when_rendered_html_exceeds_limit():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"
    raw_text = "&" * 900
    short_sender_calls = []
    long_sender_calls = []

    async def _send_text(*args, **kwargs):
        short_sender_calls.append((args, kwargs))
        return SimpleNamespace(message_id=93)

    async def _send_long_message(*args, **kwargs):
        long_sender_calls.append((args, kwargs))
        return 0.25, 1

    runtime._send_text = _send_text
    runtime.send_long_message = _send_long_message
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary=raw_text,
            event_id="req-1:persona:execution:expanded-html",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_primary",
            phase="execution",
        )
    )

    assert short_sender_calls == []
    assert len(long_sender_calls) == 1
    assert long_sender_calls[0][0] == (123, f"💬 {raw_text}")
    assert long_sender_calls[0][1] == {
        "request_id": "req-1",
        "purpose": "task_commentary",
    }


@pytest.mark.asyncio
async def test_her_message_audit_does_not_report_missing_transport_receipt_as_sent():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"

    async def _send_text(_chat_id, _text, **_kwargs):
        return None

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary="Still working.",
            event_id="req-1:commentary:1",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="execution",
        )
    )

    records = [
        json.loads(line)
        for line in (
            runtime.workspace_dir / "backend_state" / "her_message_audit.jsonl"
        )
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [record["status"] for record in records] == ["generated", "not_sent"]
    assert not any(
        "task_commentary accepted by transport" in message
        for message in runtime.logger.messages
    )


@pytest.mark.asyncio
async def test_medium_her_v2_acknowledgement_composes_with_request_activity():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    sent = []
    published = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))

    runtime._send_text = _send_text
    runtime.request_activity = SimpleNamespace(
        publish_stream=lambda request_id, event: published.append(
            (request_id, event.kind)
        )
    )
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_PROGRESS,
            summary="Task started",
            event_id="req-1:technical:start",
            delivery_class=DELIVERY_TECHNICAL,
            origin="her_runtime",
            phase="initial",
        )
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="I will inspect the requested logs.",
            event_id="req-1:ack:initial",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="initial",
        )
    )

    assert published == [
        ("req-1", KIND_PROGRESS),
        ("req-1", KIND_ACKNOWLEDGEMENT),
    ]
    assert len(sent) == 1
    assert sent[0][2]["_purpose"] == "task_acknowledgement"


@pytest.mark.asyncio
async def test_non_her_request_activity_callback_does_not_recurse():
    from orchestrator.request_activity import RequestActivityStore

    runtime = _runtime()
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start("req-1")
    runtime._think = True
    runtime._commentary = True

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(deliver_to_telegram=False),
    )
    await feedback.on_stream_event(
        StreamEvent(kind=KIND_PROGRESS, summary="Task started")
    )
    await feedback.on_stream_event(StreamEvent(kind=KIND_THINKING, summary="thinking", raw_delta="actual callback delta"))
    await feedback.on_stream_event(StreamEvent(kind=KIND_COMMENTARY, summary="public checkpoint"))
    runtime._think = False
    await feedback.on_stream_event(StreamEvent(kind=KIND_THINKING, summary="off", raw_delta="disabled delta"))
    await feedback.on_stream_event(StreamEvent(kind=KIND_THINKING, summary="private", raw_delta="internal delta", delivery_class="internal"))
    events = runtime.request_activity.poll("req-1")["events"][1:]
    assert len(events) == 5  # The real callback publishes each provider event once.
    assert events[1]["presentation_enabled"] is True
    assert events[1]["raw_delta"] == "actual callback delta"
    assert events[2]["presentation_channel"] == "commentary"
    assert events[2]["presentation_enabled"] is True
    assert events[3]["presentation_enabled"] is False
    assert events[4]["presentation_enabled"] is False
    assert "raw_delta" not in events[3] and "raw_delta" not in events[4]
    assert feedback.typing_task is None


@pytest.mark.asyncio
async def test_high_her_commentary_delivers_independently_of_think_and_verbose():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"
    runtime._commentary = True
    runtime._think = False
    runtime._verbose = False
    telegram_stream_policy.set_typing_enabled(runtime, False)
    sent = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.on_stream_event is not None
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary="Sunny is still checking the verified results. ☀️",
            event_id="req-1:commentary:replan:1",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="replan",
            revision=1,
        )
    )

    assert len(sent) == 1
    assert sent[0][0] == 123
    assert sent[0][2]["_purpose"] == "task_commentary"


@pytest.mark.asyncio
async def test_pending_her_commentary_superseded_by_final_is_audited_not_sent():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "max"
    runtime._commentary = True
    sent = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=len(sent))

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary="Sunny reached a checkpoint that the final answer now replaces. ☀️",
            detail="suppressed_reason=superseded_by_final",
            event_id="req-1:commentary:final-pending",
            delivery_class="internal",
            origin="her_v2",
            phase="finalization",
            revision=3,
        )
    )

    assert sent == []
    records = [
        json.loads(line)
        for line in (
            runtime.workspace_dir / "backend_state" / "her_message_audit.jsonl"
        )
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [record["status"] for record in records] == [
        "generated",
        "superseded",
    ]
    assert records[-1]["reason"] == "superseded_by_final"


@pytest.mark.asyncio
async def test_her_commentary_off_suppresses_acknowledgement_and_progress_live():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"
    runtime._commentary = False
    telegram_stream_policy.set_typing_enabled(runtime, False)
    sent = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Sunny will inspect the request. ☀️",
            event_id="req-1:ack:initial",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="initial",
        )
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary="Sunny has a verified update. ☀️",
            event_id="req-1:commentary:replan:1",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="replan",
            revision=1,
        )
    )

    assert sent == []
    records = [
        json.loads(line)
        for line in (
            runtime.workspace_dir / "backend_state" / "her_message_audit.jsonl"
        )
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [record["status"] for record in records] == [
        "generated",
        "suppressed",
        "generated",
        "suppressed",
    ]
    assert {
        record.get("reason") for record in records if record["status"] == "suppressed"
    } == {"commentary_disabled"}


@pytest.mark.asyncio
async def test_her_router_trusts_emitted_commentary_without_rechecking_effort():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    telegram_stream_policy.set_typing_enabled(runtime, False)
    sent = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary="Sunny has a progress update. ☀️",
            event_id="req-1:commentary:replan:1",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="replan",
            revision=1,
        )
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Sunny will inspect the request. ☀️",
            event_id="req-1:ack:initial",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="initial",
        )
    )

    assert [entry[2]["_purpose"] for entry in sent] == [
        "task_commentary",
        "task_acknowledgement",
    ]


@pytest.mark.asyncio
async def test_non_deliverable_her_activity_persists_without_presentation():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"
    runtime._commentary = True
    published = []
    runtime.request_activity = SimpleNamespace(
        publish_stream=lambda request_id, event: published.append(
            (request_id, event.kind)
        )
    )

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(deliver_to_telegram=False),
    )

    assert feedback.on_stream_event is not None
    assert feedback.her_message_router is not None
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_COMMENTARY,
            summary="This stays local and is not delivered.",
            event_id="req-1:commentary:replan:1",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="replan",
            revision=1,
        )
    )
    assert published == [("req-1", KIND_COMMENTARY)]


@pytest.mark.asyncio
async def test_required_workbench_fallback_warning_accepts_activity_receipt():
    from orchestrator.request_activity import RequestActivityStore

    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start("req-1")

    async def reject_transport(*_args, **_kwargs):
        raise AssertionError("Workbench activity must own this notice")

    runtime._send_text = reject_transport
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(session_surface="workbench", deliver_to_telegram=False),
    )
    delivered = await feedback.on_stream_event(
        StreamEvent(
            kind="fallback_warning",
            summary="The image request is temporarily using a visual model.",
            event_id="req-1:visual-fallback:warning",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2:visual_fallback",
            phase="direct",
            required=True,
        )
    )

    assert delivered is True
    projected = runtime.request_activity.poll("req-1")["events"][-1]
    assert projected["event_id"] == "req-1:visual-fallback:warning"
    assert projected["presentation_channel"] == "commentary"
    assert projected["presentation_enabled"] is True


@pytest.mark.asyncio
async def test_required_her_control_is_visible_with_all_optional_channels_off():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "high"
    runtime._commentary = False
    runtime._verbose = False
    runtime._think = False
    telegram_stream_policy.set_typing_enabled(runtime, False)
    sent = []

    async def _send_text(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_PROGRESS,
            summary="HER permission required for browser control",
            event_id="req-1:control:permission:1",
            delivery_class=DELIVERY_CONTROL,
            origin="her_runtime",
            phase="execution",
            required=True,
        )
    )

    assert len(sent) == 1
    assert not sent[0][1].startswith("💬")
    assert sent[0][2]["_purpose"] == "her_control"


@pytest.mark.asyncio
async def test_setup_interactive_feedback_placeholder_retry_after_records_failover(
    tmp_path,
):
    runtime = _runtime()
    runtime.name = "kasumi"
    runtime.workspace_dir = tmp_path / "workspaces" / "kasumi"
    runtime.workspace_dir.mkdir(parents=True, exist_ok=True)
    runtime.global_config = SimpleNamespace(project_root=tmp_path, instance_id="HASHI1")
    runtime.config.telegram_token_key = "kasumi"
    runtime.telegram_connected = True
    runtime.startup_success = True
    runtime.token = "token-kasumi"
    runtime.app.bot = _Bot(send_error=RetryAfter(timedelta(seconds=60)))
    _set_stream_policy(runtime, placeholder=True)

    failover_runtime = SimpleNamespace(
        name="lin_yueru",
        workspace_dir=tmp_path / "workspaces" / "lin_yueru",
        config=SimpleNamespace(
            extra={"agent_lifecycle_id": "b" * 32},
            telegram_token_key="lin_yueru",
        ),
        global_config=SimpleNamespace(project_root=tmp_path, instance_id="HASHI1"),
        app=SimpleNamespace(bot=_Bot()),
        telegram_connected=True,
        startup_success=True,
        token="token-lin-yueru",
    )
    failover_runtime.workspace_dir.mkdir(parents=True, exist_ok=True)

    async def _failover_send_text(chat_id, text, **_kwargs):
        return await failover_runtime.app.bot.send_message(
            chat_id=chat_id, text=text
        )

    failover_runtime._send_text = _failover_send_text
    orchestrator = SimpleNamespace(runtimes=[runtime, failover_runtime], raw_config={})
    runtime.orchestrator = orchestrator
    failover_runtime.orchestrator = orchestrator

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.stop_typing is None
    assert feedback.typing_task is None

    saved = failover.load_health_state(runtime)
    record = saved["agents"]["kasumi"]
    assert record["status"] == "blocked"
    assert record["retry_after_s"] == 60
    assert failover_runtime.app.bot.sent
    assert feedback.placeholder is None
    assert feedback.answer_preview_task is None


@pytest.mark.asyncio
async def test_setup_interactive_feedback_skips_placeholder_when_delivery_blocked(
    tmp_path,
):
    runtime = _runtime()
    runtime.name = "kasumi"
    runtime.workspace_dir = tmp_path / "workspaces" / "kasumi"
    runtime.workspace_dir.mkdir(parents=True, exist_ok=True)
    runtime.global_config = SimpleNamespace(project_root=tmp_path, instance_id="HASHI1")
    runtime.config.telegram_token_key = "kasumi"
    runtime.telegram_connected = True
    runtime.startup_success = True
    runtime.token = "token-kasumi"
    runtime.app.bot = _Bot()

    failover_runtime = SimpleNamespace(
        name="lin_yueru",
        workspace_dir=tmp_path / "workspaces" / "lin_yueru",
        config=SimpleNamespace(
            extra={"agent_lifecycle_id": "b" * 32},
            telegram_token_key="lin_yueru",
        ),
        global_config=SimpleNamespace(project_root=tmp_path, instance_id="HASHI1"),
        app=SimpleNamespace(bot=_Bot()),
        telegram_connected=True,
        startup_success=True,
        token="token-lin-yueru",
    )
    failover_runtime.workspace_dir.mkdir(parents=True, exist_ok=True)
    orchestrator = SimpleNamespace(runtimes=[runtime, failover_runtime], raw_config={})
    runtime.orchestrator = orchestrator
    failover_runtime.orchestrator = orchestrator

    state_path = tmp_path / "state" / "telegram_delivery_health.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "version": 2,
                "agents": {
                    "kasumi": {
                        "owner": {
                            "instance_id": "HASHI1",
                            "agent_lifecycle_id": "a" * 32,
                            "telegram_bot_fingerprint": failover.telegram_bot_fingerprint(
                                "token-kasumi"
                            ),
                        },
                        "token_key": "telegram:kasumi",
                        "status": "blocked",
                        "blocked_until": "2030-01-01T00:00:00+10:00",
                        "retry_after_s": 60,
                        "incident_id": "tg-kasumi-test",
                        "per_chat": {},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert not runtime.app.bot.sent
    assert feedback.stop_typing is None
    assert feedback.typing_task is None
    assert feedback.placeholder is None


@pytest.mark.asyncio
async def test_typing_off_skips_typing_ui_and_uses_final_delivery_once():
    runtime = _runtime()
    runtime.config.extra = {}
    runtime._verbose = False
    runtime._think = False
    telegram_stream_policy.set_typing_enabled(runtime, False)
    sends = []

    async def _send_long_message(**kwargs):
        sends.append(kwargs)
        return 0.1, 1

    runtime.send_long_message = _send_long_message
    item = _item(prompt="user text")

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        item,
    )

    assert feedback.stop_typing is not None
    assert feedback.typing_task is None
    assert feedback.escalation_task is not None
    assert feedback.answer_preview_task is None
    assert feedback.placeholder is None
    assert feedback.stream_callback is not None
    assert feedback.think_flush_task is not None
    assert feedback.preference_event is not None
    assert callable(feedback.on_stream_event)
    assert runtime.app.bot.sent == []
    assert runtime.app.bot.edits == []

    feedback.stop_typing.set()
    await feedback.escalation_task
    await feedback.think_flush_task
    runtime_pipeline.release_display_preference_event(
        runtime,
        feedback.preference_event,
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        SimpleNamespace(text="final answer"),
        visible_text="final answer",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert len(sends) == 1
    assert sends[0]["purpose"] == "response"
    assert sends[0]["text"] == "final answer"


@pytest.mark.asyncio
async def test_typing_off_keeps_thinking_delivery_independent_without_placeholder():
    runtime = _runtime()
    runtime.config.extra = {}
    runtime._think = True
    telegram_stream_policy.set_typing_enabled(runtime, False)

    async def _flush_thinking(_chat_id, **_kwargs):
        return None

    runtime._flush_thinking = _flush_thinking

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.placeholder is None
    assert feedback.typing_task is None
    assert feedback.answer_preview_task is None
    assert feedback.think_flush_task is not None
    assert feedback.on_stream_event is not None

    await runtime_pipeline.cleanup_interactive_feedback(
        runtime,
        _item(),
        stop_typing=feedback.stop_typing,
        typing_task=feedback.typing_task,
        escalation_task=feedback.escalation_task,
        answer_preview_task=feedback.answer_preview_task,
        think_flush_task=feedback.think_flush_task,
        placeholder=feedback.placeholder,
    )


@pytest.mark.asyncio
async def test_legacy_preview_flags_do_not_create_answer_stream_state():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_final_delivery": True,
    }
    runtime.backend_manager.current_backend.capabilities.supports_answer_stream = True
    _set_stream_policy(runtime, placeholder=True, preview=True, promote=True)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.answer_stream_state is None
    assert feedback.answer_preview_task is None
    feedback.stop_typing.set()
    await feedback.typing_task


@pytest.mark.asyncio
async def test_typing_only_does_not_route_answer_deltas_or_edit_placeholder():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
        "agent_lifecycle_id": "a" * 32,
    }
    _set_stream_policy(runtime, placeholder=True, preview=True)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.stream_callback is not None
    assert callable(feedback.on_stream_event)
    assert feedback.answer_preview_task is None
    assert feedback.answer_stream_state is None
    feedback.stop_typing.set()
    await feedback.typing_task
    await feedback.escalation_task
    await feedback.think_flush_task
    runtime_pipeline.release_display_preference_event(
        runtime,
        feedback.preference_event,
    )
    assert runtime.app.bot.edits == []


@pytest.mark.asyncio
async def test_answer_preview_records_stream_state_deltas_and_edits():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
    }
    stream_state = runtime_pipeline.StreamedAnswerState(
        request_id="req-1",
        chat_id=123,
        placeholder=SimpleNamespace(message_id=77),
        buffer=[],
        started_at=datetime.now(),
    )
    event_queue = asyncio.Queue()
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        runtime_pipeline.answer_preview_loop(
            runtime,
            _item(),
            placeholder=SimpleNamespace(message_id=77),
            stop_event=stop_event,
            event_queue=event_queue,
            stream_state=stream_state,
        )
    )

    await event_queue.put(StreamEvent(kind=KIND_TEXT_DELTA, summary="Hello "))
    await event_queue.put(StreamEvent(kind=KIND_TEXT_DELTA, summary="world"))
    for _ in range(20):
        if runtime.app.bot.edits:
            break
        await asyncio.sleep(0.02)

    stop_event.set()
    await task

    assert "".join(stream_state.buffer) == "Hello world"
    assert stream_state.delta_count == 2
    assert stream_state.char_count == len("Hello world")
    assert stream_state.edit_count >= 1


@pytest.mark.asyncio
async def test_answer_preview_stops_after_per_request_edit_budget():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
        "answer_stream_max_edits": 2,
    }
    event_queue = asyncio.Queue()
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        runtime_pipeline.answer_preview_loop(
            runtime,
            _item(),
            placeholder=SimpleNamespace(message_id=77),
            stop_event=stop_event,
            event_queue=event_queue,
        )
    )

    for index, text in enumerate(("one", "two", "three"), start=1):
        await event_queue.put(StreamEvent(kind=KIND_TEXT_DELTA, summary=text))
        for _ in range(20):
            if len(runtime.app.bot.edits) >= min(index, 2):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)

    stop_event.set()
    await task

    assert len(runtime.app.bot.edits) == 2
    assert any(
        "preview budget exhausted" in message
        for message in runtime.telegram_logger.messages
    )


@pytest.mark.asyncio
async def test_answer_preview_disables_after_retry_after():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
        "agent_lifecycle_id": "a" * 32,
    }
    runtime.app.bot = _Bot(edit_error=RetryAfter(timedelta(seconds=123)))
    stream_state = runtime_pipeline.StreamedAnswerState(
        request_id="req-1",
        chat_id=123,
        placeholder=SimpleNamespace(message_id=77),
        buffer=[],
        started_at=datetime.now(),
    )
    event_queue = asyncio.Queue()
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        runtime_pipeline.answer_preview_loop(
            runtime,
            _item(),
            placeholder=SimpleNamespace(message_id=77),
            stop_event=stop_event,
            event_queue=event_queue,
            stream_state=stream_state,
        )
    )

    await event_queue.put(StreamEvent(kind=KIND_TEXT_DELTA, summary="Hello"))
    for _ in range(20):
        if stream_state.failed:
            break
        await asyncio.sleep(0.02)

    stop_event.set()
    await task

    assert runtime.app.bot.edits == []
    assert stream_state.failed is True
    assert "Flood control exceeded" in stream_state.failure_reason
    assert any(
        "Answer stream preview disabled" in message
        for message in runtime.telegram_logger.messages
    )


@pytest.mark.asyncio
async def test_answer_preview_skips_edits_when_delivery_blocked(tmp_path):
    runtime = _runtime()
    runtime.global_config = SimpleNamespace(project_root=tmp_path, instance_id="HASHI1")
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
        "agent_lifecycle_id": "a" * 32,
    }
    state_path = tmp_path / "state" / "telegram_delivery_health.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "version": 2,
                "agents": {
                    "zelda": {
                        "owner": {
                            "instance_id": "HASHI1",
                            "agent_lifecycle_id": "a" * 32,
                            "telegram_bot_fingerprint": failover.telegram_bot_fingerprint(
                                "token-zelda"
                            ),
                        },
                        "token_key": "telegram:zelda",
                        "status": "blocked",
                        "blocked_until": "2030-01-01T00:00:00+10:00",
                        "retry_after_s": 60,
                        "incident_id": "tg-zelda-test",
                        "per_chat": {},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    event_queue = asyncio.Queue()
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        runtime_pipeline.answer_preview_loop(
            runtime,
            _item(),
            placeholder=SimpleNamespace(message_id=77),
            stop_event=stop_event,
            event_queue=event_queue,
        )
    )

    await event_queue.put(StreamEvent(kind=KIND_TEXT_DELTA, summary="Hello"))
    await asyncio.sleep(0.05)

    stop_event.set()
    await task

    assert runtime.app.bot.edits == []


@pytest.mark.asyncio
async def test_answer_preview_does_not_edit_without_event_before_heartbeat():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
    }

    event_queue = asyncio.Queue()
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        runtime_pipeline.answer_preview_loop(
            runtime,
            _item(),
            placeholder=SimpleNamespace(message_id=77),
            stop_event=stop_event,
            event_queue=event_queue,
        )
    )

    for _ in range(20):
        if runtime.app.bot.edits:
            break
        await asyncio.sleep(0.02)

    stop_event.set()
    await task

    assert runtime.app.bot.edits == []


@pytest.mark.asyncio
async def test_answer_preview_shows_progress_when_text_delta_absent():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
    }

    event_queue = asyncio.Queue()
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        runtime_pipeline.answer_preview_loop(
            runtime,
            _item(),
            placeholder=SimpleNamespace(message_id=77),
            stop_event=stop_event,
            event_queue=event_queue,
        )
    )

    await event_queue.put(
        StreamEvent(kind=KIND_PROGRESS, summary="Codex started reasoning")
    )
    for _ in range(20):
        if runtime.app.bot.edits:
            break
        await asyncio.sleep(0.02)

    stop_event.set()
    await task

    assert runtime.app.bot.edits
    assert "Codex started reasoning" in runtime.app.bot.edits[-1]["text"]


@pytest.mark.asyncio
async def test_answer_preview_keeps_review_visible_after_answer_deltas_start():
    runtime = _runtime()
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_edit_interval_s": 0.01,
        "answer_stream_min_chars": 1,
    }
    event_queue = asyncio.Queue()
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        runtime_pipeline.answer_preview_loop(
            runtime,
            _item(),
            placeholder=SimpleNamespace(message_id=77),
            stop_event=stop_event,
            event_queue=event_queue,
        )
    )

    await event_queue.put(StreamEvent(kind=KIND_TEXT_DELTA, summary="Draft answer"))
    await event_queue.put(
        StreamEvent(kind=KIND_REVIEW, summary="Review final_claim r1: PASS")
    )
    for _ in range(20):
        if (
            runtime.app.bot.edits
            and "Review final_claim" in runtime.app.bot.edits[-1]["text"]
        ):
            break
        await asyncio.sleep(0.02)

    stop_event.set()
    await task

    assert "Review final_claim r1: PASS" in runtime.app.bot.edits[-1]["text"]
    assert "Draft answer" in runtime.app.bot.edits[-1]["text"]


@pytest.mark.asyncio
async def test_legacy_preview_flag_stays_inactive_without_verbose():
    runtime = _runtime()
    runtime.backend_manager.current_backend.capabilities.supports_thinking_stream = (
        False
    )
    _set_stream_policy(runtime, placeholder=True, preview=True)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.answer_preview_task is None
    assert feedback.answer_stream_state is None
    assert feedback.escalation_task is not None
    assert feedback.stream_callback is not None
    assert callable(feedback.on_stream_event)
    feedback.stop_typing.set()
    await feedback.typing_task
    await feedback.escalation_task
    await feedback.think_flush_task
    runtime_pipeline.release_display_preference_event(
        runtime,
        feedback.preference_event,
    )


@pytest.mark.asyncio
async def test_verbose_takes_precedence_over_retired_preview_flag():
    runtime = _runtime()
    runtime._verbose = True
    _set_stream_policy(runtime, placeholder=True, preview=True)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.answer_preview_task is None
    assert feedback.answer_stream_state is None
    assert feedback.escalation_task is not None
    assert runtime.stream_callbacks[0]["event_queue"] is not None
    feedback.stop_typing.set()
    await feedback.typing_task
    await feedback.escalation_task
    assert runtime.streaming_loops == [("req-1", True, True)]


@pytest.mark.asyncio
async def test_verbose_backend_without_reasoning_still_uses_progress_events():
    runtime = _runtime()
    runtime._verbose = True
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_preview": False,
    }
    runtime.backend_manager.current_backend.capabilities.supports_thinking_stream = (
        False
    )
    _set_stream_policy(runtime, placeholder=True, progress=True, preview=False)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.stream_callback[0] == "stream"
    assert runtime.stream_callbacks[0]["event_queue"] is not None
    feedback.stop_typing.set()
    await feedback.typing_task
    await feedback.escalation_task
    assert runtime.streaming_loops == [("req-1", True, True)]
    assert runtime.escalating_loops == []


@pytest.mark.asyncio
async def test_verbose_streaming_backend_uses_streaming_display():
    runtime = _runtime()
    runtime._verbose = True
    runtime.config.extra = {
        "telegram_stream_enabled": True,
        "answer_stream_preview": False,
    }
    _set_stream_policy(runtime, placeholder=True, progress=True, preview=False)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.stream_callback[0] == "stream"
    assert runtime.stream_callbacks[0]["event_queue"] is not None
    feedback.stop_typing.set()
    await feedback.typing_task
    await feedback.escalation_task
    assert runtime.streaming_loops == [("req-1", True, True)]
    assert runtime.escalating_loops == []


@pytest.mark.asyncio
async def test_verbose_alone_forces_placeholder_and_progress_stream():
    runtime = _runtime()
    runtime._verbose = True
    runtime.config.extra = {"telegram_stream_enabled": True}

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )

    assert feedback.placeholder is not None
    assert runtime.app.bot.sent
    assert feedback.stream_callback[0] == "stream"
    assert runtime.stream_callbacks[0]["event_queue"] is not None
    feedback.stop_typing.set()
    await feedback.typing_task
    await feedback.escalation_task
    assert runtime.streaming_loops == [("req-1", True, True)]


@pytest.mark.asyncio
async def test_live_verbose_and_think_changes_apply_without_replaying_hidden_events():
    runtime = _runtime()
    runtime.telegram_connected = True
    make_stream_callback = FlexibleAgentRuntime._make_stream_callback.__get__(
        runtime,
        FlexibleAgentRuntime,
    )

    def _capturing_stream_callback(**kwargs):
        runtime.stream_callbacks.append(kwargs)
        return make_stream_callback(**kwargs)

    runtime._make_stream_callback = _capturing_stream_callback
    telegram_stream_policy.set_typing_enabled(runtime, False)

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(),
    )
    stream_queue = runtime.stream_callbacks[0]["event_queue"]

    await feedback.stream_callback(
        StreamEvent(kind=KIND_PROGRESS, summary="hidden before On")
    )
    await feedback.stream_callback(
        StreamEvent(kind=KIND_THINKING, summary="hidden reasoning before On")
    )
    assert stream_queue.empty()
    assert runtime._think_buffer == []

    FlexibleAgentRuntime._set_verbose_enabled(runtime, True)
    FlexibleAgentRuntime._set_think_enabled(runtime, True)
    for _ in range(50):
        if runtime.streaming_loops:
            break
        await asyncio.sleep(0.01)
    assert len(runtime.streaming_loops) == 1

    await feedback.stream_callback(
        StreamEvent(kind=KIND_PROGRESS, summary="visible after On")
    )
    await feedback.stream_callback(
        StreamEvent(kind=KIND_THINKING, summary="R" * 160)
    )
    assert stream_queue.qsize() == 1
    assert runtime._think_buffer == ["R" * 160]

    FlexibleAgentRuntime._set_verbose_enabled(runtime, False)
    FlexibleAgentRuntime._set_think_enabled(runtime, False)
    for _ in range(50):
        if runtime.app.bot.deleted:
            break
        await asyncio.sleep(0.01)
    assert runtime.app.bot.deleted
    assert stream_queue.empty()
    assert runtime._think_buffer == []

    FlexibleAgentRuntime._set_verbose_enabled(runtime, True)
    FlexibleAgentRuntime._set_think_enabled(runtime, True)
    for _ in range(50):
        if len(runtime.streaming_loops) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(runtime.streaming_loops) == 2
    assert stream_queue.empty()
    assert runtime._think_buffer == []

    await feedback.stream_callback(
        StreamEvent(kind=KIND_PROGRESS, summary="visible after second On")
    )
    await feedback.stream_callback(
        StreamEvent(kind=KIND_THINKING, summary="N" * 160)
    )
    assert stream_queue.qsize() == 1
    assert runtime._think_buffer == ["N" * 160]

    FlexibleAgentRuntime._set_verbose_enabled(runtime, False)
    FlexibleAgentRuntime._set_think_enabled(runtime, False)
    feedback.stop_typing.set()
    await feedback.escalation_task
    await feedback.think_flush_task
    runtime_pipeline.release_display_preference_event(
        runtime,
        feedback.preference_event,
    )


@pytest.mark.asyncio
async def test_setup_interactive_feedback_creates_audit_stream_for_silent_item():
    runtime = _runtime()

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(silent=True),
    )

    assert feedback.placeholder is None
    assert feedback.stream_callback[0] == "stream"
    assert runtime.stream_callbacks == [{}]


def test_response_deliverability_uses_visible_text_after_memory_plus_strip():
    from adapters.base import BackendResponse

    control_only = BackendResponse(
        text='<memory_plus_update>{"write":false}</memory_plus_update>',
        duration_ms=1,
    )
    visible_and_control = BackendResponse(
        text=(
            "Finished successfully.\n"
            '<memory_plus_update>{"write":false}</memory_plus_update>'
        ),
        duration_ms=1,
    )

    assert control_only.has_deliverable_content is True
    assert runtime_pipeline.response_has_deliverable_content(control_only) is False
    assert runtime_pipeline.response_has_deliverable_content(visible_and_control) is True


@pytest.mark.asyncio
async def test_handle_empty_success_response_uses_tool_failure_message():
    runtime = _runtime()
    item = _item()

    await runtime_pipeline.handle_empty_success_response(runtime, item)

    assert runtime.last_error == runtime_pipeline.EMPTY_SUCCESS_TOOL_FAILURE_MESSAGE
    assert runtime.sent_message["purpose"] == "error"
    assert "tool I tried to use" in runtime.listener_payloads[0]["error"]


@pytest.mark.asyncio
async def test_shadow_inbox_handoff_settles_without_ack_or_error_bubble():
    from adapters.base import BackendResponse

    runtime = _runtime()
    item = _item()
    response = BackendResponse(
        text="", duration_ms=1, stop_reason="shadow_inbox_delivered"
    )

    assert runtime_pipeline.is_shadow_inbox_delivery(response) is True
    assert runtime_pipeline.response_has_deliverable_content(response) is False
    await runtime_pipeline.handle_shadow_inbox_delivery(runtime, item, response)

    assert runtime.success_marked is True
    assert runtime.maintenance_events[0][0] == "shadow_inbox_silent_delivery"
    assert runtime.listener_payloads == [
        {
            "request_id": "req-1",
            "success": True,
            "text": None,
            "source": "text",
            "summary": "Test",
            "shadow_inbox_delivered": True,
        }
    ]
    # No user-visible text and no empty-success error bubble.
    assert not hasattr(runtime, "last_error")
    assert not hasattr(runtime, "sent_message")


@pytest.mark.asyncio
async def test_handle_empty_success_response_buffers_transfer():
    runtime = _runtime()
    runtime._should_buffer_during_transfer = lambda request_id: True

    await runtime_pipeline.handle_empty_success_response(runtime, _item())

    assert runtime.suppressed == {
        "success": False,
        "error": runtime_pipeline.EMPTY_SUCCESS_TOOL_FAILURE_MESSAGE,
    }
    assert not hasattr(runtime, "sent_message")


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped_text", ["completed provider output", ""])
async def test_stop_during_final_wrapper_never_publishes_success(wrapped_text):
    from orchestrator import runtime_cancel

    runtime = _runtime()
    item = _item()
    entered, release = asyncio.Event(), asyncio.Event()

    async def memory_plus(_item, text):
        entered.set()
        await release.wait()
        return wrapped_text

    runtime._apply_memory_plus_to_visible_text = memory_plus
    pending = asyncio.create_task(runtime_pipeline.prepare_successful_response(
        runtime, item, SimpleNamespace(text="completed provider output"), completion_path="foreground"
    ))
    await entered.wait()
    runtime_cancel.requested_ids(runtime).add(item.request_id)
    release.set()
    result = await pending
    assert result.cancelled
    assert not runtime.success_marked
    assert runtime.transcripts == []
    assert len(runtime.listener_payloads) == 1
    assert runtime.listener_payloads[0]["interrupted"]
    assert not runtime.listener_payloads[0]["success"]


@pytest.mark.asyncio
async def test_hchat_draft_stopped_before_final_publish_returns_stop_result():
    from orchestrator import runtime_cancel

    runtime = _runtime()
    item = _item(source="bridge:hchat-draft")
    published = []

    async def _prepare_hchat_draft_success(item, *, core_raw, completion_path):
        published.append((core_raw, completion_path))
        return runtime_pipeline.SuccessfulResponse(
            display_text="draft", visible_text="draft"
        )

    runtime._prepare_hchat_draft_success = _prepare_hchat_draft_success
    runtime_cancel.requested_ids(runtime).add(item.request_id)

    result = await runtime_pipeline.prepare_successful_response(
        runtime, item, SimpleNamespace(text="draft raw"), completion_path="foreground"
    )

    assert result.cancelled
    assert result.display_text == ""
    assert not published
    assert len(runtime.listener_payloads) == 1
    assert runtime.listener_payloads[0]["interrupted"]
    assert not runtime.listener_payloads[0]["success"]


@pytest.mark.asyncio
async def test_prepare_successful_response_applies_wrapper_and_notifies_listeners():
    runtime = _runtime()
    item = _item()
    response = SimpleNamespace(text="ACCEPTED:core text")

    result = await runtime_pipeline.prepare_successful_response(
        runtime,
        item,
        response,
        completion_path="foreground",
    )

    assert result.display_text == "core text"
    assert result.visible_text == "core text"
    assert runtime.success_marked is True
    assert runtime.transcripts == [
        {
            "core_raw": "ACCEPTED:core text",
            "visible_text": "core text",
            "completion_path": "foreground",
        }
    ]
    assert runtime.listener_payloads[0]["text"] == "core text"


@pytest.mark.asyncio
async def test_prepare_successful_response_projects_one_verified_read_without_double_count():
    runtime = _runtime()
    item = _item(request_id="req-success-read")
    digest = "a" * 64
    details = {
        "receipt_completed": True,
        "receipt_status": "success",
        "effect_receipt": {
            "kind": "read",
            "tool_name": "file_read",
            "evidence_ref": f"tool:call-read:sha256:{digest}",
            "revision": f"sha256:{digest}",
        },
    }
    for _ in range(2):
        record_tool_action(
            workspace_dir=runtime.workspace_dir,
            tool_name="file_read",
            tool_call_id="call-read",
            arguments={"path": "qa-final-read.txt"},
            output="synthetic fixture",
            is_error=False,
            duration_ms=1,
            audit_context={"request_id": item.request_id},
            details=details,
        )
    response = SimpleNamespace(
        text="read complete",
        tool_call_count=1,
        side_effects_possible=False,
        stream_metadata={},
    )

    await runtime_pipeline.prepare_successful_response(
        runtime, item, response, completion_path="foreground"
    )

    payload = runtime.listener_payloads[0]
    assert payload["tool_call_count"] == 1
    assert payload["effect_reconciliation"] == {
        "confirmed_read_count": 1,
        "confirmed_write_count": 0,
        "no_change_count": 0,
        "completed_action_count": 1,
        "pending_action_count": 0,
        "observed_tool_count": 1,
        "unverified_action_count": 0,
        "completed_background_job_count": 0,
        "evidence_limited": False,
    }
    assert runtime_debug_reporting.safe_retry_evidence(payload)["status"] == "not_applicable"
    projection_path = runtime_debug_reporting.persist_terminal_diagnostic(
        runtime, item.request_id, payload
    )
    assert projection_path is not None
    projection = json.loads(projection_path.read_text(encoding="utf-8"))
    assert projection["effects"]["tool_call_count"] == 1
    assert projection["effects"]["reconciliation"] == payload["effect_reconciliation"]
    assert projection["safe_retry_evidence"]["status"] == "not_applicable"


@pytest.mark.asyncio
async def test_prepare_successful_response_projects_write_and_unknown_effects():
    runtime = _runtime()
    item = _item(request_id="req-success-effects")
    record_tool_action(
        workspace_dir=runtime.workspace_dir,
        tool_name="file_write",
        tool_call_id="call-write",
        arguments={},
        output="ok",
        is_error=False,
        duration_ms=1,
        audit_context={"request_id": item.request_id},
        details={"effect_receipt": {"kind": "write", "readback": True}},
    )
    response = SimpleNamespace(
        text="write complete",
        tool_call_count=2,
        side_effects_possible=True,
        stream_metadata={},
    )

    await runtime_pipeline.prepare_successful_response(
        runtime, item, response, completion_path="foreground"
    )

    payload = runtime.listener_payloads[0]
    assert payload["tool_call_count"] == 2
    assert payload["side_effects_possible"] is True
    assert payload["effect_reconciliation"]["confirmed_write_count"] == 1
    assert payload["effect_reconciliation"]["observed_tool_count"] == 2
    assert payload["effect_reconciliation"]["unverified_action_count"] == 1
    assert runtime_debug_reporting.safe_retry_evidence(payload)["status"] == "not_applicable"


@pytest.mark.asyncio
async def test_prepare_successful_response_presents_terminal_exchange_verbatim():
    runtime = _runtime()
    item = _item(
        source="protocol:reply",
        request_metadata={
            "system_exchange": True,
            "system_exchange_kind": "reply",
            "system_exchange_terminal": True,
            "system_exchange_terminal_text": "EXPECTED_REPLY",
        },
    )
    response = SimpleNamespace(
        text="EXPECTED_REPLY\n\nSTALE_PROVIDER_SESSION_TEXT",
        stream_metadata={"provider_activity_observed": True},
    )

    result = await runtime_pipeline.prepare_successful_response(
        runtime,
        item,
        response,
        completion_path="foreground",
    )

    assert result.display_text == "EXPECTED_REPLY"
    assert result.visible_text == "EXPECTED_REPLY"
    assert response.text == "EXPECTED_REPLY"
    assert response.stream_metadata["terminal_exchange_verbatim_enforced"] is True
    assert runtime.transcripts == [
        {
            "core_raw": "EXPECTED_REPLY",
            "visible_text": "EXPECTED_REPLY",
            "completion_path": "foreground",
        }
    ]
    assert runtime.listener_payloads[0]["text"] == "EXPECTED_REPLY"


@pytest.mark.asyncio
async def test_prepare_successful_response_does_not_trust_terminal_text_on_other_sources():
    runtime = _runtime()
    item = _item(
        source="text",
        request_metadata={
            "system_exchange": True,
            "system_exchange_kind": "reply",
            "system_exchange_terminal": True,
            "system_exchange_terminal_text": "SPOOFED_REPLY",
        },
    )
    response = SimpleNamespace(text="real provider response")

    result = await runtime_pipeline.prepare_successful_response(
        runtime,
        item,
        response,
        completion_path="foreground",
    )

    assert result.visible_text == "real provider response"
    assert response.text == "real provider response"


@pytest.mark.asyncio
async def test_prepare_successful_response_normalizes_paths_before_user_observers(
    monkeypatch,
):
    runtime = _runtime()
    item = _item()
    response = SimpleNamespace(text="Saved to `/home/tester/report.md`.")
    monkeypatch.setattr(
        runtime_pipeline,
        "normalize_user_visible_paths",
        lambda text: text.replace(
            "/home/tester/report.md", r"C:\Users\tester\report.md"
        ),
    )

    result = await runtime_pipeline.prepare_successful_response(
        runtime,
        item,
        response,
        completion_path="foreground",
    )

    expected = r"Saved to `C:\Users\tester\report.md`."
    assert result.visible_text == expected
    assert runtime.transcripts[0]["visible_text"] == expected
    assert runtime.listener_payloads[0]["text"] == expected


@pytest.mark.asyncio
async def test_prepare_successful_response_does_not_mark_hidden_only_text_successful():
    runtime = _runtime()

    async def _strip_hidden_control_content(_item, _text):
        return ""

    runtime._apply_memory_plus_to_visible_text = _strip_hidden_control_content
    response = SimpleNamespace(
        text='<memory_plus_update>{"write":false}</memory_plus_update>'
    )

    result = await runtime_pipeline.prepare_successful_response(
        runtime,
        _item(),
        response,
        completion_path="foreground",
    )

    assert result.visible_text == ""
    assert runtime.success_marked is False
    assert runtime.transcripts == []
    assert runtime.listener_payloads == []


@pytest.mark.asyncio
async def test_prepare_successful_response_delivers_tool_protocol_discussion_as_text():
    runtime = _runtime()
    item = _item(prompt="请汇报执行结果")
    report = (
        "Protocol review: inline `<｜DSML｜tool_calls><｜DSML｜invoke name=\"bash\">` "
        "and `<tool_call>` examples are documentation, not executable authority."
    )
    response = SimpleNamespace(
        text=report,
        stop_reason="end_turn",
        stream_metadata={"completion_status": "completed"},
    )

    result = await runtime_pipeline.prepare_successful_response(
        runtime,
        item,
        response,
        completion_path="foreground",
    )

    expected_visible = report
    assert result.display_text == report
    assert result.visible_text == expected_visible
    assert response.text == report
    assert response.stop_reason == "end_turn"
    assert response.stream_metadata == {"completion_status": "completed"}
    assert runtime.success_marked is True
    assert runtime.transcripts[0]["core_raw"] == report
    assert runtime.transcripts[0]["visible_text"] == expected_visible
    assert runtime.listener_payloads[0]["text"] == expected_visible
    assert runtime.logger.messages == []


def test_record_foreground_usage_audit_records_estimated_usage(monkeypatch):
    runtime = _runtime()
    item = _item(
        skill_id="debug",
        skill_usage_event_id="skill-use-1",
    )
    usage_records = []
    audit_records = []
    fake_module = types.SimpleNamespace(
        estimate_tokens=lambda text: len(text) // 2,
        record_usage=lambda *args, **kwargs: usage_records.append((args, kwargs)),
        record_audit_event=lambda *args, **kwargs: audit_records.append((args, kwargs)),
    )
    monkeypatch.setitem(sys.modules, "tools.token_tracker", fake_module)
    response = SimpleNamespace(
        is_success=True,
        text="core text",
        usage=None,
        tool_call_count=2,
        tool_loop_count=1,
        stream_metadata={
            "thinking": {
                "thinking_chars": 44,
                "thinking_event_count": 2,
                "thinking_redacted_count": 1,
                "thinking_sources": ["reasoning", "reasoning_details.encrypted"],
            },
            "meter": {
                "line_items": [
                    {
                        "request_id": "req-1:provider-call:1",
                        "parent_request_id": "req-1",
                        "phase": "execution",
                        "engine": "deepseek-api",
                        "model": "deepseek-v4-flash",
                        "input": 100,
                        "output": 10,
                        "thinking": 2,
                        "token_source": "provider",
                        "thinking_in_output": True,
                        "cost_usd": 0.0001,
                        "cost_source": "provider",
                        "prompt_cache_hit_tokens": 80,
                        "prompt_cache_miss_tokens": 20,
                        "provider_call_latency_ms": 123.456,
                    }
                ]
            },
        },
    )

    runtime_pipeline.record_foreground_usage_audit(
        runtime,
        item,
        response,
        visible_text="visible text",
        final_prompt="final prompt",
        effective_prompt="effective prompt",
        incremental=False,
    )

    assert usage_records[0][1]["input_tokens"] == len("final prompt") // 2
    assert usage_records[0][1]["output_tokens"] == len("visible text") // 2
    event = audit_records[0][0][1]
    assert event["request_id"] == "req-1"
    assert event["skill_id"] == "debug"
    assert event["skill_usage_event_id"] == "skill-use-1"
    assert event["token_source"] == "estimated"
    assert event["thinking_chars"] == 44
    assert event["thinking_event_count"] == 2
    assert event["thinking_redacted_count"] == 1
    assert event["thinking_sources"] == ["reasoning", "reasoning_details.encrypted"]
    assert event["provider_call_metrics"] == [
        {
            "request_id": "req-1:provider-call:1",
            "parent_request_id": "req-1",
            "phase": "execution",
            "engine": "deepseek-api",
            "model": "deepseek-v4-flash",
            "prompt_cache_hit_tokens": 80,
            "prompt_cache_miss_tokens": 20,
            "provider_call_latency_ms": 123.456,
        }
    ]
    assert event["section_chars"] == {"Workzone": 8}
    assert event["budget_limit_tokens"] == 64_000
    assert event["budget_unit"] == "estimated_tokens"
    assert event["budget_provenance"] == "hashi_pcm_non_her_64k_tokens_v1"
    assert event["budget_unresolved"] is False
    assert event["context_tokens_before_budget"] == 65_000
    assert event["final_prompt_tokens_before_budget"] == 65_100
    assert event["final_prompt_tokens_after_budget"] == 63_000
    assert event["history_requested"] == 8
    assert event["history_included"] == 7
    assert event["history_omitted_count"] == 1
    assert event["history_capsule"] == {"present": True, "item_count": 1}


def test_persist_success_memory_records_session_exchange_and_handoff():
    runtime = _runtime()
    session = runtime_session.initialize_runtime_sessions(runtime)
    item = _item(
        prompt="user text",
        source="text",
        session_id=session["session_id"],
        context_generation=1,
        run_id="run-test",
    )
    response = SimpleNamespace(text="core text")

    runtime_pipeline.persist_success_memory(
        runtime,
        item,
        response,
        visible_text="visible text",
        is_bridge_request=False,
        session_reset_source="session_reset",
    )

    # Ordinary turns must not enter unified Agent memory before promotion.
    assert runtime.memory_store.turns == []
    assert runtime.memory_store.exchanges == []
    assert runtime.memory_store.completed_exchanges == []
    session_memory = runtime_session.session_memory_store(runtime, item)
    assert [row["text"] for row in session_memory.get_recent_turns()] == [
        "user text",
        "visible text",
    ]
    completed = session_memory.get_completed_exchanges()
    assert len(completed) == 1
    assert completed[0]["user_text"] == "user text"
    assert completed[0]["assistant_text"] == "visible text"
    assert runtime.post_turn_calls == [("user text", "visible text", False)]
    assert runtime.handoff_builder.transcript == []
    rounds = runtime_session.session_handoff_builder(
        runtime, item=item
    ).get_recent_rounds(max_rounds=2)
    assert [(row["role"], row["text"], row["source"]) for row in rounds[-1]] == [
        ("user", "user text", "text"),
        ("assistant", "visible text", "text"),
    ]
    assert runtime.handoff_builder.refreshed is False
    assert runtime.project_chat_logger.exchanges == [
        ("user text", "visible text", "text")
    ]


def test_persist_success_memory_skips_bridge_memory_and_handoff():
    runtime = _runtime()
    item = _item(source="bridge:api")

    runtime_pipeline.persist_success_memory(
        runtime,
        item,
        SimpleNamespace(text="core"),
        visible_text="visible",
        is_bridge_request=True,
        session_reset_source="session_reset",
    )

    assert runtime.memory_store.turns == []
    assert runtime.handoff_builder.transcript == []
    assert runtime.project_chat_logger.exchanges == []


@pytest.mark.asyncio
async def test_backend_failure_delivery_exception_preserves_primary_terminal(monkeypatch):
    runtime = _runtime()
    item = _item()
    response = SimpleNamespace(
        error="Prepared input exceeds 40960 tokens",
        error_code="CONTEXT_CAPACITY_REJECTED",
        error_retryable=False, http_status=400,
        provider_request_id="capacity-primary", tool_call_count=7,
        side_effects_possible=False,
    )
    recorded = []

    async def broken_delivery(**_kwargs):
        raise BadRequest("Chat not found")

    runtime.send_long_message = broken_delivery
    monkeypatch.setattr(
        runtime_cross_session, "record_turn_result",
        lambda *args, **kwargs: recorded.append(kwargs),
    )
    await runtime_pipeline.handle_backend_error(
        runtime, item, response, queued_at=datetime.now(),
        queue_wait_s=0, backend_elapsed_s=0,
    )

    assert runtime.last_error == response.error
    assert len(runtime.listener_payloads) == 1
    terminal = runtime.listener_payloads[0]
    assert terminal["error_code"] == "CONTEXT_CAPACITY_REJECTED"
    assert terminal["provider_request_id"] == "capacity-primary"
    assert terminal["tool_call_count"] == 7
    assert terminal["error_retryable"] is False
    assert recorded[0]["error"] == response.error
    assert recorded[0]["delivered"] is False
    assert any(event[0] == "send_error_failed" for event in runtime.maintenance_events)

@pytest.mark.asyncio
async def test_handle_backend_error_notifies_and_delivers_error():
    runtime = _runtime()
    item = _item()
    response = SimpleNamespace(error="backend failed")

    await runtime_pipeline.handle_backend_error(
        runtime,
        item,
        response,
        queued_at=datetime.now() - timedelta(seconds=1),
        queue_wait_s=0.5,
        backend_elapsed_s=0.25,
    )

    assert runtime.last_error == "backend failed"
    assert runtime.listener_payloads[0]["success"] is False
    assert runtime.listener_payloads[0]["error"] == "backend failed"
    assert runtime.sent_message["purpose"] == "error"
    assert runtime.sent_message["text"] == "backend failed"
    assert runtime.maintenance_events[0][0] == "send_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "extra", "other_endpoint"),
    [
        ("openai-compatible-api",
         {"chat_completions_url": "https://relay.invalid/v1/chat/completions/"},
         "https://relay.invalid/v1/chat/completions/"),
        ("hli-api",
         {"hli_url": "https://relay.invalid/v1", "base_url": "https://other.invalid/v1"},
         "https://other.invalid/v1/chat/completions"),
        ("openai-compatible-api",
         {"base_url": "https://relay.invalid/v1"},
         "https://relay.invalid/v1"),
    ],
    ids=["explicit-trailing-slash", "hli-url-precedence", "base-url"],
)
async def test_outage_wait_probes_the_failed_adapter_request(
    monkeypatch, tmp_path, engine, extra, other_endpoint
):
    import httpx

    from adapters.registry import get_backend_class
    from orchestrator import network_auto_resume

    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.global_config.her_providers = {
        "providers": {"relay": {"engine": engine, **extra}},
    }
    runtime.backend_manager.get_her_v3_target = lambda: SimpleNamespace(
        provider=engine, provider_id="relay",
    )
    cfg = SimpleNamespace(
        name="test-provider", engine=engine, model="vision-model",
        workspace_dir=tmp_path, system_md=None, extra=extra,
    )
    adapter = get_backend_class(engine)(cfg, runtime.global_config, "test-key")
    sent_urls = []

    def offline(request):
        sent_urls.append(str(request.url))
        raise httpx.ConnectError("connection failed", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(offline)) as client:
        adapter.client = client
        with pytest.raises(httpx.ConnectError) as captured:
            await adapter._call_api_once(
                {"model": cfg.model, "messages": []}, {}, None
            )

    assert sent_urls == ["https://relay.invalid/v1/chat/completions"]
    probed, enqueued = await _run_outage_wait(
        runtime, _as_herv3_failure(captured.value), monkeypatch,
        ready=lambda url, _attempt: url == other_endpoint,
    )
    assert set(probed) == set(sent_urls)
    assert len(probed) == len(network_auto_resume.BACKOFF_MINUTES)
    assert enqueued == []


@pytest.mark.asyncio
@pytest.mark.parametrize("engine,endpoint", [
    ("openai-compatible-api", "https://relay.invalid/v1/chat/completions"),
    ("deepseek-api", "https://api.deepseek.com/v1/chat/completions"),
    ("hashi-api", "https://relay.invalid/v1/chat/completions"),
    ("ollama-api", "http://ollama.invalid/api/chat"),
])
@pytest.mark.parametrize("failure", ["early-eof", "invalid-stream-json", "invalid-response-json", "read-error"])
async def test_incomplete_adapter_response_arms_recovery_on_its_request(
    monkeypatch, tmp_path, engine, endpoint, failure
):
    import httpx

    from adapters.registry import get_backend_class
    from orchestrator import network_auto_resume

    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    cfg = SimpleNamespace(
        name="test-provider", engine=engine, model="test-model",
        workspace_dir=tmp_path, system_md=None,
        extra={"base_url": "https://relay.invalid/v1", "ollama_url": "http://ollama.invalid/api/chat"},
    )
    adapter = get_backend_class(engine)(cfg, runtime.global_config, "test-key")
    posted = []
    native_ollama = engine == "ollama-api"
    streaming = failure != "invalid-response-json"
    if native_ollama:
        chunk = '{"message":{"content":"partial answer"},"done":false}\n'
        invalid_chunk = '{invalid json}\n'
        media_type = "application/x-ndjson"
    else:
        partial = {"choices": [{"index": 0, "delta": {"content": "partial answer"},
                                "finish_reason": None}]}
        chunk = f"data: {json.dumps(partial)}\n\n"
        invalid_chunk = "data: {invalid json}\n\n"
        media_type = "text/event-stream"

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunk.encode()
            raise httpx.ReadError("connection lost after response headers")

    def respond(http_request):
        assert http_request.method == "POST"
        posted.append(str(http_request.url))
        if not streaming:
            return httpx.Response(200, content=b'{"incomplete":', headers={"content-type": "application/json"})
        if failure == "read-error":
            return httpx.Response(200, stream=BrokenStream(), headers={"content-type": media_type})
        body = chunk + (invalid_chunk if failure == "invalid-stream-json" else "")
        return httpx.Response(200, text=body, headers={"content-type": media_type})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter.client = client
        call = adapter._stream_api_once if streaming else adapter._call_api_once
        if failure == "read-error":
            expected_error = httpx.ReadError
        elif streaming or native_ollama:
            expected_error = httpx.RemoteProtocolError
        else:
            expected_error = json.JSONDecodeError
        with pytest.raises(expected_error) as caught:
            await call({"model": cfg.model, "messages": [], "stream": streaming}, {}, None)

    response = _as_herv3_failure(caught.value)
    expected_code = "PROVIDER_CONNECTION_FAILED" if failure == "read-error" else "PROVIDER_INCOMPLETE_STREAM"
    assert response.error_code == expected_code
    probed, enqueued = await _run_outage_wait(
        runtime, response, monkeypatch,
        ready=lambda url, attempt: url == endpoint and attempt == 2,
    )
    assert posted == [endpoint]
    assert probed == [endpoint, endpoint]
    assert len(enqueued) == 1
    assert enqueued[0]["source"] == network_auto_resume.RECOVERY_SOURCE
    assert enqueued[0]["request_metadata"][network_auto_resume.RECOVERY_METADATA_KEY]


def _as_herv3_failure(error):
    from adapters.her_v2_provider import _backend_response_error
    from adapters.openrouter_api import _backend_failure_response

    response = _backend_failure_response(
        error, duration_ms=1, tool_call_count=0, tool_loop_count=0,
    )
    failure = _backend_response_error(response, fallback="request failed")
    response.stream_metadata = {
        "her_v2": {"failure_chain": {"primary_failure": failure.audit_payload()}},
    }
    return response


async def _run_outage_wait(runtime, response, monkeypatch, *, ready):
    from orchestrator import network_auto_resume

    waiting = asyncio.Event()
    probed = []
    enqueued = []

    async def pause_backoff(_seconds):
        await waiting.wait()

    def probe(url):
        probed.append(url)
        return ready(url, len(probed))

    async def enqueue(*args, **kwargs):
        enqueued.append(kwargs)
        return "recovery"

    send = runtime.send_long_message

    async def send_notice(chat_id, text, **kwargs):
        return await send(chat_id=chat_id, text=text, **kwargs)

    runtime.send_long_message = send_notice
    monkeypatch.setattr(network_auto_resume, "_sleep", pause_backoff)
    monkeypatch.setattr(network_auto_resume, "_probe_target", probe)
    runtime.enqueue_api_text = enqueue
    await runtime_pipeline.handle_backend_error(
        runtime, _item(), response, queued_at=datetime.now(),
        queue_wait_s=0, backend_elapsed_s=0,
    )
    slot = network_auto_resume.current(runtime)
    assert slot is not None, "the adapter failure did not arm a recovery wait"
    waiting.set()
    await asyncio.wait_for(slot.task, timeout=5)
    return probed, enqueued


@pytest.mark.asyncio
async def test_handle_backend_error_exposes_typed_failure_metadata_to_listeners():
    runtime = _runtime()
    item = _item()
    response = SimpleNamespace(
        error="Selected model is at capacity.",
        error_code="PROVIDER_CAPACITY_UNAVAILABLE",
        error_retryable=True,
        http_status=503,
        provider_request_id="req_provider_1",
        retry_after_s=2.5,
        tool_call_count=3,
        side_effects_possible=True,
        stream_metadata={
            "her_v2": {
                "failure_chain": {
                    "primary_failure": {
                        "code": "PROVIDER_CAPACITY_UNAVAILABLE",
                        "description": "Selected model is at capacity.",
                        "side_effects_possible": True,
                        "details": {
                            "provider_http_failure": {
                                "response": {
                                    "status": 503,
                                    "body": '{"error":{"code":"capacity"}}',
                                },
                                "transport_audit_refs": [
                                    "hashi-transport:test:response"
                                ],
                            }
                        },
                    },
                    "recovery_decision": {},
                    "foreground_cleanup": {},
                }
            }
        },
    )

    await runtime_pipeline.handle_backend_error(
        runtime,
        item,
        response,
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    payload = runtime.listener_payloads[0]
    assert payload["error_code"] == "PROVIDER_CAPACITY_UNAVAILABLE"
    assert payload["error_retryable"] is True
    assert payload["http_status"] == 503
    assert payload["provider_request_id"] == "req_provider_1"
    assert payload["retry_after_s"] == 2.5
    assert payload["tool_call_count"] == 3
    assert payload["side_effects_possible"] is True
    assert payload["effect_reconciliation"]["unverified_action_count"] == 3
    assert runtime.sent_message["text"] == response.error
    context = runtime.sent_message["error_context"]
    assert {key: context[key] for key in (
        "error_code", "error_retryable", "http_status", "provider_request_id",
        "retry_after_s", "tool_call_count", "side_effects_possible", "effect_reconciliation",
    )} == {
        "error_code": "PROVIDER_CAPACITY_UNAVAILABLE",
        "error_retryable": True,
        "http_status": 503,
        "provider_request_id": "req_provider_1",
        "retry_after_s": 2.5,
        "tool_call_count": 3,
        "side_effects_possible": True,
        "effect_reconciliation": {
            "confirmed_read_count": 0,
            "confirmed_write_count": 0,
            "no_change_count": 0,
            "completed_action_count": 0,
            "pending_action_count": 0,
            "observed_tool_count": 3,
            "unverified_action_count": 3,
            "completed_background_job_count": 0,
            "evidence_limited": True,
        },
    }
    assert context["backend"] == "codex-cli"
    assert context["provider_request_ids"] == ["req_provider_1"]
    assert context["public_failure"] == payload["public_failure"]
    assert context["public_failure"]["retry_action"] == "verify_results"
    assert context["public_failure"]["effects"]["unverified_action_count"] == 3
    assert "retry the request" not in context["public_failure"]["text"].lower()
    diagnostic_log = next(
        message
        for message in runtime.error_logger.messages
        if message.startswith("Backend failure diagnostics")
    )
    assert '{\\"error\\":{\\"code\\":\\"capacity\\"}}' in diagnostic_log
    assert "hashi-transport:test:response" in diagnostic_log


@pytest.mark.asyncio
async def test_backend_error_reconciles_audited_action_even_if_adapter_count_is_zero():
    runtime = _runtime()
    item = _item()
    record_tool_action(
        workspace_dir=runtime.workspace_dir,
        tool_name="shell",
        tool_call_id="call-audited",
        arguments={},
        output="ok",
        is_error=False,
        duration_ms=1,
        audit_context={"request_id": item.request_id},
    )

    await runtime_pipeline.handle_backend_error(
        runtime,
        item,
        SimpleNamespace(
            error="provider ended",
            error_retryable=True,
            side_effects_possible=False,
            tool_call_count=0,
        ),
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert runtime.listener_payloads[0]["effect_reconciliation"]["observed_tool_count"] == 1
    assert runtime.sent_message["error_context"]["effect_reconciliation"][
        "unverified_action_count"
    ] == 1


@pytest.mark.asyncio
async def test_handle_backend_error_passes_raw_failure_to_delivery_boundary():
    runtime = _runtime()
    item = _item()
    response = SimpleNamespace(
        error=(
            '{"type":"error","status":400,"error":{"type":"invalid_request_error",'
            '"message":"The \'gpt-5.6-sol\' model requires a newer version of Codex. '
            'Please upgrade to the latest app or CLI and try again."}}'
        )
    )

    await runtime_pipeline.handle_backend_error(
        runtime,
        item,
        response,
        queued_at=datetime.now() - timedelta(seconds=1),
        queue_wait_s=0.5,
        backend_elapsed_s=0.25,
    )

    assert runtime.sent_message["text"] == response.error
    assert runtime.sent_message["purpose"] == "error"
    assert runtime.listener_payloads[0]["error"] == response.error


@pytest.mark.asyncio
async def test_handle_backend_error_delivers_exact_error_for_silent_scheduled_request():
    runtime = _runtime()
    item = _item(source="scheduler", silent=True, deliver_to_telegram=True)
    response = SimpleNamespace(error="429 Too Many Requests\nrequest_id=req_exact_123")

    await runtime_pipeline.handle_backend_error(
        runtime,
        item,
        response,
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert runtime.sent_message["text"] == response.error
    assert runtime.sent_message["purpose"] == "error"


@pytest.mark.asyncio
async def test_handle_backend_error_keeps_non_deliverable_silent_request_internal():
    runtime = _runtime()
    item = _item(source="scheduler", silent=True, deliver_to_telegram=False)

    await runtime_pipeline.handle_backend_error(
        runtime,
        item,
        SimpleNamespace(error="internal scheduled failure"),
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert not hasattr(runtime, "sent_message")
    assert any(
        "internal scheduled failure" in message
        for message in runtime.error_logger.messages
    )


@pytest.mark.asyncio
async def test_handle_backend_error_buffers_transfer_without_delivery():
    runtime = _runtime()
    runtime._should_buffer_during_transfer = lambda request_id: True
    item = _item()

    await runtime_pipeline.handle_backend_error(
        runtime,
        item,
        SimpleNamespace(error="buffer me"),
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert runtime.suppressed == {"success": False, "error": "buffer me"}
    assert not hasattr(runtime, "sent_message")
    assert any("buffer me" in message for message in runtime.error_logger.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted_call", [False, True])
async def test_handle_success_delivery_sends_response_and_routes_hchat(monkeypatch, trusted_call):
    from orchestrator.message_context import (
        MESSAGE_CONTEXT_METADATA_KEY, build_message_context_snapshot,
    )

    runtime = _runtime()
    item = _item(prompt="user text")
    call_media = {"version": 2, "call_id": "call-1", "turn_id": "turn-1", "mode": "voice"}
    # An unsealed caller hint must not suppress ordinary voice preferences.
    item.request_metadata = {"call_media": call_media}
    if trusted_call:
        item.request_metadata[MESSAGE_CONTEXT_METADATA_KEY] = build_message_context_snapshot(
            runtime, source="session-api", chat_id=item.chat_id, prompt=item.prompt,
            metadata={"call_media": call_media},
        )
    response = SimpleNamespace(text="core text")
    delivery_outcomes = []
    monkeypatch.setattr(
        runtime_session,
        "record_assistant_delivery",
        lambda current_runtime, current_item, **fields: delivery_outcomes.append(
            (current_runtime, current_item, fields)
        ),
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        response,
        visible_text="visible text",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now() - timedelta(seconds=1),
        queue_wait_s=0.2,
        backend_elapsed_s=0.3,
    )

    assert runtime.last_response["text"] == "visible text"
    assert runtime.sent_message["text"] == "visible text"
    assert runtime.voice_replies == ([] if trusted_call else [(123, "visible text", "req-1")])
    assert runtime.hchat_routes == [("req-1", "visible text")]
    assert runtime.maintenance_events[-1][0] == "send_success"
    assert delivery_outcomes == [
        (
            runtime,
            item,
            {
                "delivered": True,
                "assistant_text": "visible text",
                "transport": "telegram",
                    "completion_path": "foreground",
                    "disposition": "transport_delivered",
                    "surface": "telegram",
                    "channel_key": "123",
            },
        )
    ]


@pytest.mark.asyncio
async def test_tui_mirror_off_persists_final_and_presentations_without_telegram(
    monkeypatch,
):
    runtime = _runtime()
    item = _item(
        prompt="TUI-only projection",
        source="tui",
        deliver_to_telegram=False,
    )
    outcomes = []
    meter_tails = []
    herv2_cards = []

    async def _send_meter_cost_tail(current_item, **timing):
        meter_tails.append((current_item, timing))

    async def _send_herv2_card(current_item, **fields):
        herv2_cards.append((current_item, fields))

    runtime._send_meter_cost_tail = _send_meter_cost_tail
    runtime._send_herv2_card = _send_herv2_card
    monkeypatch.setattr(
        runtime_cross_session,
        "record_turn_result",
        lambda current_runtime, current_item, **fields: outcomes.append(fields),
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        SimpleNamespace(text="canonical response"),
        visible_text="canonical response",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert runtime.last_response["text"] == "canonical response"
    assert not hasattr(runtime, "sent_message")
    assert runtime.voice_replies == []
    assert meter_tails[0][0] is item
    assert meter_tails[0][1]["total_elapsed_s"] >= 0
    assert meter_tails[0][1]["stage_timings_s"] == {}
    assert herv2_cards == [
        (
            item,
            {
                "response": SimpleNamespace(text="canonical response"),
                "stage_timings_s": {},
            },
        )
    ]
    assert outcomes == [
        {
            "delivered": False,
            "assistant_text": "canonical response",
            "response": SimpleNamespace(text="canonical response"),
            "completion_path": "foreground",
        }
    ]


@pytest.mark.asyncio
async def test_handle_success_delivery_records_failed_transport_outcome(monkeypatch):
    runtime = _runtime()
    item = _item(prompt="user text")
    outcomes = []

    async def no_transport_receipt(**kwargs):
        return 0.0, 0

    runtime.send_long_message = no_transport_receipt
    monkeypatch.setattr(
        runtime_session,
        "record_assistant_delivery",
        lambda current_runtime, current_item, **fields: outcomes.append(fields),
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        SimpleNamespace(text="backend output"),
        visible_text="visible output",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert outcomes == [
        {
            "delivered": False,
            "assistant_text": "visible output",
            "transport": "telegram",
                "completion_path": "foreground",
                "disposition": "transport_returned_no_receipt",
                "surface": "telegram",
                "channel_key": "123",
        }
    ]


@pytest.mark.asyncio
async def test_hchat_primary_survives_failed_telegram_mirror_and_records_both(monkeypatch):
    from orchestrator.frontend_delivery import (
        RUN_DELIVERY_ROUTE_METADATA_KEY,
        freeze_run_delivery_route,
    )

    runtime = _runtime()

    async def failed_mirror(**_kwargs):
        raise RuntimeError("synthetic mirror failure")

    async def delivered_hchat(_item, _text):
        return {
            "attempted": True,
            "delivered": True,
            "surface": "hchat",
            "channel_key": "rika@HASHI2",
            "transport": "hchat",
            "disposition": "cross_instance_delivered",
        }

    runtime.send_long_message = failed_mirror
    runtime._hchat_route_reply = delivered_hchat
    item = _item(
        source="protocol:message",
        prompt="[hchat from rika@HASHI2] hello",
        request_metadata={
            RUN_DELIVERY_ROUTE_METADATA_KEY: freeze_run_delivery_route(
                message_source_id="hchat",
                session_surface="workbench",
                session_channel_key="default",
                primary_channel_key="rika@HASHI2",
                chat_id=123,
                telegram_requested=True,
            )
        },
    )
    receipts = []
    results = []
    monkeypatch.setattr(
        runtime_session,
        "record_assistant_delivery",
        lambda _runtime, _item, **fields: receipts.append(fields),
    )
    monkeypatch.setattr(
        runtime_cross_session,
        "record_turn_result",
        lambda _runtime, _item, **fields: results.append(fields),
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        SimpleNamespace(text="backend output"),
        visible_text="visible output",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert [(entry["surface"], entry["delivered"]) for entry in receipts] == [
        ("telegram", False),
        ("hchat", True),
    ]
    assert results[-1]["delivered"] is True
    assert any("preserved primary hchat route" in msg for msg in runtime.logger.messages)


@pytest.mark.asyncio
async def test_voice_origin_delivers_native_audio_and_companion_text_without_tts():
    runtime = _runtime()
    runtime.media_dir = runtime.global_config.project_root / "media"
    runtime.media_dir.mkdir(parents=True, exist_ok=True)
    runtime.session_store = SessionStore.from_global_config(runtime.global_config)
    session = runtime.session_store.create_session(
        owner_id="user:123", agent_id=runtime.name
    )
    item = _item(
        request_id="req-native-terminal",
        prompt="voice turn",
        session_id=session["session_id"],
        owner_id="user:123",
        request_metadata={"voice_origin": True},
    )
    from orchestrator.frontend_delivery import freeze_run_delivery_route

    runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id="user:123",
        agent_id=runtime.name,
        request_id=item.request_id,
        text=item.prompt,
        source="telegram",
        idempotency_key="native-terminal-run",
        delivery_route=freeze_run_delivery_route(
            message_source_id="telegram",
            session_surface="telegram",
            session_channel_key=str(item.chat_id),
            chat_id=item.chat_id,
            telegram_requested=False,
        ),
    )
    runtime.session_store.mark_request_running(
        item.request_id, worker_id="native-terminal-worker"
    )
    asset = runtime.session_store.audio_assets.create(
        b"OggS" + b"\0" * 64,
        owner_id="",
        session_id="",
        direction="output",
        mime_type="audio/ogg",
        audio_format="ogg",
        correlation={"request_id": item.request_id},
    )
    runtime.voice_manager = SimpleNamespace(
        native_policy={"reply_content": "audio_and_text"},
        ffmpeg_cmd="ffmpeg",
    )
    sent_voice = []

    async def _send_voice(**kwargs):
        sent_voice.append(kwargs)
        return SimpleNamespace(message_id=88)

    runtime.app.bot.send_voice = _send_voice
    response = SimpleNamespace(
        text="Native transcript.",
        content=(
            {
                "type": "text",
                "text": "Native transcript.",
                "provenance": "provider_audio_transcript",
            },
            {
                "type": "audio",
                "asset_id": asset["asset_id"],
                "mime_type": "audio/ogg",
                "format": "ogg",
                "sha256": asset["sha256"],
            },
        ),
        stream_metadata={},
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        response,
        visible_text="Native transcript.",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert runtime.app.bot.sent[0]["text"] == "Native transcript."
    assert len(sent_voice) == 1
    assert sent_voice[0]["chat_id"] == item.chat_id
    assert runtime.voice_replies == []
    metadata, payload = runtime.session_store.audio_asset_bytes(
        session_id=session["session_id"],
        owner_id="user:123",
        asset_id=asset["asset_id"],
    )
    assert metadata["lease_count"] == 0
    assert payload.startswith(b"OggS")


@pytest.mark.asyncio
async def test_handle_success_delivery_writes_correlated_her_v2_transport_receipt():
    runtime = _runtime()
    item = _item(request_id="req-her-v2-receipt", prompt="user text")
    receipts = []

    def record_transport_delivery_receipt(**fields):
        receipts.append(fields)
        return True

    runtime.backend_manager.current_backend.record_transport_delivery_receipt = (
        record_transport_delivery_receipt
    )
    response = SimpleNamespace(
        text="core text",
        stream_metadata={
            "her_v2": {
                "final_already_delivered": False,
                "delivery": {
                    "delivery_id": "turn-1:delivery:final",
                    "event_id": "turn-1:final",
                    "kind": "final",
                },
            }
        },
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        response,
        visible_text="visible text",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert len(receipts) == 1
    assert receipts[0]["request_id"] == item.request_id
    assert receipts[0]["delivery_id"] == "turn-1:delivery:final"
    assert receipts[0]["delivered"] is True
    assert receipts[0]["disposition"] == "transport_delivered"
    assert receipts[0]["chunk_count"] == 1


@pytest.mark.asyncio
async def test_handle_success_delivery_does_not_duplicate_resolved_direct_response():
    runtime = _runtime()
    item = _item(request_id="req-her-v2-resolved", prompt="hello")
    receipts = []

    def record_transport_delivery_receipt(**fields):
        receipts.append(fields)
        return True

    runtime.backend_manager.current_backend.record_transport_delivery_receipt = (
        record_transport_delivery_receipt
    )

    async def unexpected_send(**_kwargs):
        raise AssertionError("ordinary final transport must not duplicate resolved initial")

    runtime.send_long_message = unexpected_send
    response = SimpleNamespace(
        text="direct answer",
        stream_metadata={
            "her_v2": {
                "final_already_delivered": True,
                "delivery": {
                    "delivery_id": "turn-resolved:delivery:final",
                    "event_id": "turn-resolved:immediate",
                    "kind": "final",
                },
            }
        },
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        response,
        visible_text="direct answer",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    assert receipts[0]["delivered"] is True
    assert receipts[0]["disposition"] == "initial_resolution_delivered"
    assert receipts[0]["chunk_count"] == 0


@pytest.mark.asyncio
async def test_scheduler_delivery_persists_cross_session_receipt_after_send():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    item = _item(
        request_id="req-scheduler",
        source="scheduler",
        prompt="Run scheduled work",
        summary="Cron Task [scheduled-work]",
    )
    response = SimpleNamespace(
        text="core incomplete report",
        is_success=True,
        stop_reason="max_iterations",
        stream_metadata={
            "completion_status": "incomplete",
            "completion_stop_reason": "max_iterations",
            "recommended_action": "continue",
            "pending_interaction": {
                "kind": "continuation",
                "token": "CONTINUE",
            },
        },
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        response,
        visible_text="Visible incomplete report. CONTINUE.",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
    )

    receipt = runtime_cross_session.load_receipts(runtime)[0]
    assert receipt["delivered"] is True
    assert receipt["status"] == "incomplete"
    assert receipt["active"] is True


@pytest.mark.asyncio
async def test_her_direct_response_stream_event_is_not_sent_before_final_delivery():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    runtime._verbose = False
    runtime._think = False
    telegram_stream_policy.set_typing_enabled(runtime, False)
    item = _item(prompt="hello")
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        item,
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="complete direct answer",
            event_id="req-1:final",
            delivery_class=DELIVERY_FINAL,
            origin="her_v2",
            phase="finalization",
            required=True,
        )
    )

    assert not hasattr(runtime, "sent_message")

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        SimpleNamespace(text="complete direct answer"),
        visible_text="complete direct answer",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
        her_message_router=feedback.her_message_router,
    )

    assert runtime.sent_message["text"] == "complete direct answer"
    assert feedback.her_message_router.deferred_final is not None


@pytest.mark.asyncio
async def test_her_v2_stream_callback_returns_receipts_and_resolves_provisional_message():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    telegram_stream_policy.set_typing_enabled(runtime, False)

    async def _send_text(chat_id, text, **kwargs):
        return await runtime.app.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=kwargs.get("parse_mode"),
        )

    runtime._send_text = _send_text
    item = _item(request_id="req-her-v2-resolution", prompt="hello")
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        item,
    )

    assert feedback.on_stream_event.supports_initial_resolution is True
    accepted = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="I am checking.",
            event_id="turn-1:immediate",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="immediate",
        )
    )
    resolved = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_INITIAL_RESOLUTION,
            summary="Final direct answer.",
            event_id="turn-1:immediate:resolution",
            delivery_class="internal",
            origin="her_v2",
            phase="initial_resolution",
            resolution="final",
            target_event_id="turn-1:immediate",
            delivery_id="turn-1:delivery:final",
        )
    )

    assert accepted is True
    assert resolved is True
    assert len(runtime.app.bot.sent) == 1
    assert runtime.app.bot.edits[0]["message_id"] == 77
    assert "Final direct answer" in runtime.app.bot.edits[0]["text"]


@pytest.mark.asyncio
async def test_quiet_mode_keeps_initial_resolution_available_and_silent():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    runtime._notify_mode = "quiet"
    telegram_stream_policy.set_typing_enabled(runtime, False)

    async def _send_text(chat_id, text, **kwargs):
        return await runtime.app.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=kwargs.get("parse_mode"),
        )

    runtime._send_text = _send_text

    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(request_id="req-her-v2-quiet-resolution"),
    )

    assert feedback.on_stream_event.supports_initial_resolution is True


@pytest.mark.asyncio
async def test_required_native_audio_immediate_ignores_commentary_and_uses_quiet_delivery(
    tmp_path,
):
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = False
    runtime._notify_mode = "quiet"
    runtime.media_dir = tmp_path / "media"
    runtime.media_dir.mkdir(parents=True, exist_ok=True)
    runtime.session_store = SessionStore.from_global_config(runtime.global_config)
    session = runtime.session_store.create_session(
        owner_id="user:123", agent_id=runtime.name
    )
    runtime.voice_manager = SimpleNamespace(
        native_policy={"reply_content": "audio_and_text"},
        ffmpeg_cmd="ffmpeg",
    )
    asset = runtime.session_store.audio_assets.create(
        b"OggS" + b"\0" * 64,
        owner_id="",
        session_id="",
        direction="output",
        mime_type="audio/ogg",
        audio_format="ogg",
        correlation={"request_id": "req-native-immediate"},
    )
    sent_voice = []

    async def _send_voice(**kwargs):
        sent_voice.append(kwargs)
        return SimpleNamespace(message_id=99)

    async def _send_text(chat_id, text, **kwargs):
        runtime.sent_message = {
            "chat_id": chat_id,
            "text": text,
            **kwargs,
        }
        return SimpleNamespace(message_id=100)

    runtime.app.bot.send_voice = _send_voice
    runtime._send_text = _send_text
    telegram_stream_policy.set_typing_enabled(runtime, False)
    item = _item(
        request_id="req-native-immediate",
        session_id=session["session_id"],
        owner_id="user:123",
    )
    from orchestrator.frontend_delivery import freeze_run_delivery_route

    runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id="user:123",
        agent_id=runtime.name,
        request_id=item.request_id,
        text=item.prompt,
        source="telegram",
        idempotency_key="native-immediate-run",
        delivery_route=freeze_run_delivery_route(
            message_source_id="telegram",
            session_surface="telegram",
            session_channel_key=str(item.chat_id),
            chat_id=item.chat_id,
            telegram_requested=False,
        ),
    )
    runtime.session_store.mark_request_running(
        item.request_id, worker_id="native-immediate-worker"
    )
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        item,
    )

    accepted = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Native transcript.",
            event_id="turn-native:immediate",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
            phase="immediate",
            required=True,
            metadata={
                "content": [
                    {
                        "type": "audio",
                        "asset_id": asset["asset_id"],
                        "mime_type": "audio/ogg",
                        "format": "ogg",
                        "sha256": asset["sha256"],
                    }
                ]
            },
        )
    )

    assert accepted is True
    assert len(sent_voice) == 1
    assert runtime.app.bot.sent[0]["text"] == "Native transcript."


@pytest.mark.asyncio
async def test_her_v2_initial_resolution_accepts_mapping_receipt_and_edit_only_transport():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    telegram_stream_policy.set_typing_enabled(runtime, False)
    edits = []

    async def edit_message_text(**kwargs):
        edits.append(kwargs)

    runtime.app.bot = SimpleNamespace(edit_message_text=edit_message_text)

    async def _send_text(_chat_id, _text, **_kwargs):
        return {"ok": True, "message_id": 88}

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(request_id="req-her-v2-edit-only"),
    )

    assert feedback.on_stream_event.supports_initial_resolution is True
    accepted = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Checking.",
            event_id="turn-edit:immediate",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
        )
    )
    resolved = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_INITIAL_RESOLUTION,
            summary="Complete.",
            event_id="turn-edit:resolution",
            delivery_class="internal",
            origin="her_v2",
            resolution="final",
            target_event_id="turn-edit:immediate",
        )
    )

    assert accepted is True
    assert resolved is True
    assert edits[0]["message_id"] == 88


@pytest.mark.asyncio
async def test_her_v2_identical_commentary_resolution_is_local_idempotent_success():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    telegram_stream_policy.set_typing_enabled(runtime, False)

    async def _send_text(chat_id, text, **kwargs):
        return await runtime.app.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=kwargs.get("parse_mode"),
        )

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(request_id="req-her-v2-commentary-noop"),
    )

    accepted = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Checking.",
            event_id="turn-noop:immediate",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
        )
    )
    resolved = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_INITIAL_RESOLUTION,
            summary="Checking.",
            event_id="turn-noop:resolution",
            delivery_class="internal",
            origin="her_v2",
            resolution="commentary",
            target_event_id="turn-noop:immediate",
        )
    )

    assert accepted is True
    assert resolved is True
    assert runtime.app.bot.edit_attempts == []
    assert not any("initial resolution failed" in line for line in runtime.logger.messages)


@pytest.mark.asyncio
async def test_her_v2_message_not_modified_race_is_idempotent_success():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    runtime.app.bot = _Bot(
        edit_error=BadRequest(
            "Message is not modified: specified new message content and reply "
            "markup are exactly the same as a current content and reply markup "
            "of the message"
        )
    )
    telegram_stream_policy.set_typing_enabled(runtime, False)

    async def _send_text(chat_id, text, **kwargs):
        return await runtime.app.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=kwargs.get("parse_mode"),
        )

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(request_id="req-her-v2-commentary-race"),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Checking.",
            event_id="turn-race:immediate",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
        )
    )

    resolved = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_INITIAL_RESOLUTION,
            summary="Still checking.",
            event_id="turn-race:resolution",
            delivery_class="internal",
            origin="her_v2",
            resolution="commentary",
            target_event_id="turn-race:immediate",
        )
    )

    assert resolved is True
    assert len(runtime.app.bot.edit_attempts) == 1
    assert not any("initial resolution failed" in line for line in runtime.logger.messages)


@pytest.mark.asyncio
async def test_her_v2_unexpected_bad_request_remains_failure_with_reason():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    runtime.app.bot = _Bot(
        edit_error=BadRequest("Can't parse entities: unsupported start tag")
    )
    telegram_stream_policy.set_typing_enabled(runtime, False)

    async def _send_text(chat_id, text, **kwargs):
        return await runtime.app.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=kwargs.get("parse_mode"),
        )

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(request_id="req-her-v2-commentary-invalid"),
    )
    await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Checking.",
            event_id="turn-invalid:immediate",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
        )
    )

    resolved = await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_INITIAL_RESOLUTION,
            summary="Still checking.",
            event_id="turn-invalid:resolution",
            delivery_class="internal",
            origin="her_v2",
            resolution="commentary",
            target_event_id="turn-invalid:immediate",
        )
    )

    assert resolved is False
    assert any(
        "Can't parse entities: unsupported start tag" in line
        for line in runtime.logger.messages
    )


@pytest.mark.asyncio
async def test_her_v2_edit_only_transport_rejects_unsupported_discard_explicitly():
    runtime = _runtime()
    runtime.config.active_backend = "her-v2"
    runtime.backend_manager.current_backend.effort = "medium"
    runtime._commentary = True
    telegram_stream_policy.set_typing_enabled(runtime, False)

    async def edit_message_text(**_kwargs):
        return None

    runtime.app.bot = SimpleNamespace(edit_message_text=edit_message_text)

    async def _send_text(_chat_id, _text, **_kwargs):
        return {"accepted": True, "message_id": 89}

    runtime._send_text = _send_text
    feedback = await runtime_pipeline.setup_interactive_feedback(
        runtime,
        _item(request_id="req-her-v2-edit-only-discard"),
    )

    assert await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_ACKNOWLEDGEMENT,
            summary="Checking.",
            event_id="turn-edit-discard:immediate",
            delivery_class=DELIVERY_USER_COMMENTARY,
            origin="her_v2",
        )
    ) is True
    assert await feedback.on_stream_event(
        StreamEvent(
            kind=KIND_INITIAL_RESOLUTION,
            summary="",
            event_id="turn-edit-discard:resolution",
            delivery_class="internal",
            origin="her_v2",
            resolution="discard",
            target_event_id="turn-edit-discard:immediate",
        )
    ) is False


@pytest.mark.parametrize(
    ("receipt", "accepted"),
    [
        ({"accepted": True}, True),
        ({"ok": False, "message_id": 4}, False),
        (SimpleNamespace(accepted=True), True),
        ([101, 102], True),
        (("text", 2), True),
        (("text", 0), False),
        (None, False),
    ],
)
def test_transport_receipt_normalisation_is_shape_compatible_but_explicit(
    receipt,
    accepted,
):
    assert runtime_pipeline._transport_accepted(receipt) is accepted


@pytest.mark.asyncio
async def test_finalize_streamed_answer_promotes_placeholder_to_final_text():
    runtime = _runtime()
    item = _item()
    stream_state = runtime_pipeline.StreamedAnswerState(
        request_id=item.request_id,
        chat_id=item.chat_id,
        placeholder=SimpleNamespace(message_id=77),
        buffer=["raw ", "preview"],
        started_at=datetime.now(),
        delta_count=2,
        char_count=len("raw preview"),
        edit_count=1,
    )

    result = await runtime_pipeline.finalize_streamed_answer(
        runtime,
        item,
        stream_state=stream_state,
        final_text="wrapped final text",
    )

    assert result.final_delivered is True
    assert result.fallback_required is False
    assert stream_state.final_promoted is True
    assert runtime.app.bot.edits[-1]["text"] == "wrapped final text"
    assert not hasattr(runtime, "sent_message")


@pytest.mark.asyncio
async def test_finalize_streamed_answer_skips_promotion_when_delivery_blocked(tmp_path):
    runtime = _runtime()
    runtime.global_config = SimpleNamespace(project_root=tmp_path, instance_id="HASHI1")
    runtime.workspace_dir = tmp_path / "workspaces" / "zelda"
    runtime.workspace_dir.mkdir(parents=True, exist_ok=True)
    item = _item()
    stream_state = runtime_pipeline.StreamedAnswerState(
        request_id=item.request_id,
        chat_id=item.chat_id,
        placeholder=SimpleNamespace(message_id=77),
        buffer=["raw ", "preview"],
        started_at=datetime.now(),
        delta_count=2,
        char_count=len("raw preview"),
        edit_count=1,
    )
    state_path = tmp_path / "state" / "telegram_delivery_health.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "version": 2,
                "agents": {
                    "zelda": {
                        "owner": {
                            "instance_id": "HASHI1",
                            "agent_lifecycle_id": "a" * 32,
                            "telegram_bot_fingerprint": failover.telegram_bot_fingerprint(
                                "token-zelda"
                            ),
                        },
                        "token_key": "telegram:zelda",
                        "status": "blocked",
                        "blocked_until": "2030-01-01T00:00:00+10:00",
                        "retry_after_s": 60,
                        "incident_id": "tg-zelda-test",
                        "per_chat": {},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = await runtime_pipeline.finalize_streamed_answer(
        runtime,
        item,
        stream_state=stream_state,
        final_text="wrapped final text",
    )

    assert result.final_delivered is False
    assert result.fallback_required is False
    assert result.error == "delivery blocked"
    assert runtime.app.bot.edits == []
    assert (
        tmp_path / "workspaces" / "zelda" / "undelivered" / f"{item.request_id}.md"
    ).exists()


@pytest.mark.asyncio
async def test_finalize_streamed_answer_without_deltas_deletes_placeholder_and_falls_back():
    runtime = _runtime()
    item = _item()
    stream_state = runtime_pipeline.StreamedAnswerState(
        request_id=item.request_id,
        chat_id=item.chat_id,
        placeholder=SimpleNamespace(message_id=77),
        buffer=[],
        started_at=datetime.now(),
    )

    result = await runtime_pipeline.finalize_streamed_answer(
        runtime,
        item,
        stream_state=stream_state,
        final_text="wrapped final text",
    )

    assert result.final_delivered is False
    assert result.fallback_required is True
    assert runtime.app.bot.deleted == [{"chat_id": 123, "message_id": 77}]


@pytest.mark.asyncio
async def test_handle_success_delivery_promotes_streamed_final_after_wrapper_text():
    runtime = _runtime()
    item = _item(prompt="user text")
    meter_tails = []
    herv2_cards = []

    async def _send_meter_cost_tail(item, **timing):
        meter_tails.append((item.request_id, timing))

    async def _send_herv2_card(item, **fields):
        herv2_cards.append((item.request_id, fields))

    runtime._send_meter_cost_tail = _send_meter_cost_tail
    runtime._send_herv2_card = _send_herv2_card
    queued_monotonic = time.monotonic() - 1.0
    stream_state = runtime_pipeline.StreamedAnswerState(
        request_id=item.request_id,
        chat_id=item.chat_id,
        placeholder=SimpleNamespace(message_id=77),
        buffer=["raw backend"],
        started_at=datetime.now(),
        delta_count=1,
        char_count=len("raw backend"),
        edit_count=1,
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        SimpleNamespace(
            text="core text",
            stream_metadata={
                "her_v2": {
                    "stage_timings_s": {
                        "triage": 0.2,
                        "execution": 0.7,
                        "invalid": "not-a-number",
                    }
                }
            },
        ),
        visible_text="wrapped final text",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now() - timedelta(seconds=1),
        queue_wait_s=0.2,
        backend_elapsed_s=0.3,
        answer_stream_state=stream_state,
        queued_monotonic=queued_monotonic,
    )

    assert runtime.app.bot.edits[-1]["text"] == "wrapped final text"
    assert not hasattr(runtime, "sent_message")
    assert runtime.voice_replies == [(123, "wrapped final text", "req-1")]
    assert runtime.hchat_routes == [("req-1", "wrapped final text")]
    assert meter_tails[0][0] == "req-1"
    assert meter_tails[0][1]["total_elapsed_s"] >= 1.0
    assert meter_tails[0][1]["stage_timings_s"] == {
        "triage": 0.2,
        "execution": 0.7,
    }
    assert len(herv2_cards) == 1
    assert herv2_cards[0][0] == "req-1"
    assert herv2_cards[0][1]["stage_timings_s"] == {
        "triage": 0.2,
        "execution": 0.7,
    }


@pytest.mark.asyncio
async def test_handle_success_delivery_buffered_transfer_deletes_stream_placeholder():
    runtime = _runtime()
    runtime._should_buffer_during_transfer = lambda request_id: True
    item = _item(prompt="user text")
    stream_state = runtime_pipeline.StreamedAnswerState(
        request_id=item.request_id,
        chat_id=item.chat_id,
        placeholder=SimpleNamespace(message_id=77),
        buffer=["raw backend"],
        started_at=datetime.now(),
        delta_count=1,
        char_count=len("raw backend"),
    )

    await runtime_pipeline.handle_success_delivery(
        runtime,
        item,
        SimpleNamespace(text="core text"),
        visible_text="wrapped final text",
        is_bridge_request=False,
        session_reset_source="session_reset",
        queued_at=datetime.now(),
        queue_wait_s=0,
        backend_elapsed_s=0,
        answer_stream_state=stream_state,
    )

    assert runtime.suppressed == {"success": True, "text": "wrapped final text"}
    assert runtime.app.bot.deleted == [{"chat_id": 123, "message_id": 77}]


@pytest.mark.asyncio
async def test_scheduled_turn_carries_hcc_through_real_pcm_and_fixed_transport(tmp_path):
    """Memory isolation must not suppress the current Agent's HCC snapshot."""
    from adapters.her_v2 import HERv2Adapter
    from orchestrator.bridge_memory import BridgeContextAssembler, BridgeMemoryStore
    from orchestrator.hcc import set_hcc_enabled
    from orchestrator.her_v2.backend_session import HerBackendSessionCoordinator
    from orchestrator.pcm import render_pcm_document

    runtime = _runtime()
    runtime.workspace_dir = tmp_path
    (tmp_path / "agent.md").write_text(
        render_pcm_document(persona="P", system="S", hcc="SCHEDULED_HCC_SNAPSHOT"),
        encoding="utf-8",
    )
    set_hcc_enabled(tmp_path, True)
    runtime.context_assembler = BridgeContextAssembler(BridgeMemoryStore(tmp_path), tmp_path / "agent.md")
    runtime.config.active_backend = "her-v2"
    adapter = HERv2Adapter.__new__(HERv2Adapter)
    adapter._session_coordinator = HerBackendSessionCoordinator(tmp_path / "her")
    adapter._session_id = "hcc-pipeline-test"
    adapter._fixed_transport_audit = {}
    adapter.config = SimpleNamespace(name="zelda", workspace_dir=tmp_path, extra={})
    adapter.global_config = runtime.global_config
    runtime.backend_manager.current_backend = adapter
    runtime.backend_manager.agent_mode = "fixed"
    item = _item(source="scheduler-skill", scheduler_context={"kind": "cron", "task_id": "hcc-news", "trigger": "scheduled"})
    runtime_pipeline.begin_queue_item(runtime, item)
    prompt = await runtime_pipeline.build_turn_prompt(runtime, item, is_bridge_request=False)
    accepted = adapter._session_coordinator.accept(prompt.final_prompt)
    assert "SCHEDULED_HCC_SNAPSHOT" in accepted.materialized_prompt
    assert runtime._last_prompt_audit["hcc"]["included"] is True
    assert runtime.current_request_meta["session_scope"] == runtime_pipeline.SESSION_SCOPE_ISOLATED
# HASHI-Fingerprint: hfp_8298318001c64b128a66701312161da9

@pytest.mark.asyncio
async def test_oneway_silent_completion_settles_without_error_or_bubble():
    from adapters.base import BackendResponse

    runtime = _runtime()
    item = _item(request_metadata={"_hchat_context": {"reply_policy": "no_reply"}})
    response = BackendResponse(
        text="",
        duration_ms=1,
        is_success=False,
        error="Codex CLI completed without a final assistant message.",
        error_code="PROVIDER_EMPTY_RESPONSE",
        http_status=502,
        stream_metadata={"completion_without_content": True},
    )

    settled = runtime_pipeline.oneway_silent_completion_response(item, response)
    assert settled is not None
    assert settled.is_success is True
    assert settled.error is None
    assert settled.error_code is None
    assert settled.http_status is None
    assert (
        settled.stop_reason
        == runtime_pipeline.ONE_WAY_SILENT_COMPLETION_STOP_REASON
    )
    # The provider's own evidence stays readable for diagnostics.
    assert settled.stream_metadata["completion_without_content"] is True

    await runtime_pipeline.handle_oneway_silent_completion(runtime, item, settled)

    assert runtime.success_marked is True
    assert not hasattr(runtime, "last_error")
    assert not hasattr(runtime, "sent_message")
    assert runtime.listener_payloads == [
        {
            "request_id": "req-1",
            "success": True,
            "text": None,
            "source": "text",
            "summary": "Test",
            "oneway_silent_completion": True,
            "error_retryable": False,
            "tool_call_count": 0,
            "side_effects_possible": False,
        }
    ]


def test_oneway_silent_completion_keeps_two_way_and_real_failures_failing():
    from adapters.base import BackendResponse

    empty = BackendResponse(
        text="",
        duration_ms=1,
        is_success=False,
        error_code="PROVIDER_EMPTY_RESPONSE",
        http_status=502,
        stream_metadata={"completion_without_content": True},
    )

    # A two-way turn that answered nothing is still an empty-response failure.
    assert runtime_pipeline.oneway_silent_completion_response(_item(), empty) is None

    # A one-way notice never reclassifies a real upstream failure.
    no_reply = _item(request_metadata={"_hchat_context": {"reply_policy": "no_reply"}})
    upstream = BackendResponse(
        text="",
        duration_ms=1,
        is_success=False,
        error_code="PROVIDER_HTTP_502",
        http_status=502,
        stream_metadata={},
    )
    assert (
        runtime_pipeline.oneway_silent_completion_response(no_reply, upstream) is None
    )

    # A successful answer is never rewritten.
    delivered = BackendResponse(text="done", duration_ms=1)
    assert (
        runtime_pipeline.oneway_silent_completion_response(no_reply, delivered) is None
    )



@pytest.mark.asyncio
async def test_oneway_silent_completion_keeps_observed_tool_evidence(tmp_path):
    """A notice that ran Tools keeps its counts in the terminal diagnostics."""

    from adapters.base import BackendResponse

    runtime = _runtime()
    runtime.canonical_audit = CanonicalAuditStore(
        tmp_path,
        instance_id="HASHI1",
        agent_id="zelda",
    )
    item = _item(request_metadata={"_hchat_context": {"reply_policy": "no_reply"}})
    response = BackendResponse(
        text="",
        duration_ms=1,
        is_success=False,
        error="Codex CLI completed without a final assistant message.",
        error_code="PROVIDER_EMPTY_RESPONSE",
        # The adapter reports no upstream status for an authoritative
        # completion; only a real error event reports one.
        http_status=None,
        tool_call_count=2,
        side_effects_possible=True,
        stream_metadata={"completion_without_content": True},
    )

    runtime_pipeline.log_backend_finished(
        runtime,
        item,
        response,
        backend_elapsed_s=0.1,
        final_prompt="final prompt",
    )
    events = runtime.canonical_audit.read_events(
        {
            "allow_raw_audit": True,
            "actor": "test-auditor",
            "purpose": "verify the provider record of a silent completion",
        }
    )
    provider_records = [
        event["payload"]
        for event in events
        if event["event_type"] == "provider_response"
    ]
    assert provider_records, "the provider response must still be recorded"
    assert all(record.get("http_status") is None for record in provider_records)

    settled = runtime_pipeline.oneway_silent_completion_response(item, response)
    assert settled is not None
    assert settled.tool_call_count == 2
    assert settled.side_effects_possible is True

    await runtime_pipeline.handle_oneway_silent_completion(runtime, item, settled)

    payload = runtime.listener_payloads[-1]
    assert payload["oneway_silent_completion"] is True
    assert payload["tool_call_count"] == 2
    assert payload["side_effects_possible"] is True

    projection = runtime_debug_reporting.persist_terminal_diagnostic(
        runtime, item.request_id, payload
    )
    assert projection is not None
    saved = json.loads(projection.read_text(encoding="utf-8"))
    assert saved["terminal"]["state"] == "completed"
    assert saved["effects"]["tool_call_count"] == 2
    assert saved["effects"]["side_effects_possible"] is True
    assert saved["safe_retry_evidence"]["status"] == "not_applicable"
