from __future__ import annotations
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.phone_manager import PhoneManager
from orchestrator.frontend_live_voice.provider import select_provider
from orchestrator.frontend_live_voice.simulmt_provider import SimulMTProvider
from orchestrator.frontend_live_voice.manager import LiveVoiceManager
from orchestrator.frontend_live_voice.protocol import LiveVoiceError


def test_interpreter_projection_uses_direction_without_agent_context(tmp_path):
    manager = PhoneManager(tmp_path)
    manager.set_provider("hy-simulmt")
    manager.set_model("hy-simulmt-zh-en")
    result = manager.resolve_live_session(display_name="Private persona",
        pcm_payload={"secret": "PRIVATE_CONTEXT"}, recent_history=[{"text": "PRIVATE_HISTORY"}])
    assert result["public"]["mode"] == "interpretation"
    assert result["public"]["language"] == "en"
    assert result["public"]["persona_projected"] is False
    assert result["input"] == []
    assert "PRIVATE_" not in json.dumps(result)
    assert "Chinese speech into English" in result["instructions"]
    assert manager.get_state()["language"] == "en"
    assert {key for key, _ in manager.language_options()} == {"auto", "en", "zh-CN"}
    manager.set_language("zh-CN")
    assert manager.get_state()["model"] == "hy-simulmt-en-zh"
    assert manager.resolve_live_session(display_name="Interpreter")["public"]["language"] == "zh-CN"
    assert manager.style_options() == (("natural", "Natural"),)



def test_translation_does_not_claim_conversational_capabilities():
    adapter = SimulMTProvider()
    assert select_provider({"hy-simulmt": adapter}, "hy-simulmt") is adapter
    assert adapter.capabilities.proactive_opening is False
    assert adapter.capabilities.task_results is False
    assert adapter.capabilities.context_updates is False
    assert adapter.media_descriptor() == {
        "transport": "webrtc", "protocol": "openai-live-v1", "data_channel": "oai-events", "version": 1}
    fake = SimpleNamespace(_closing=False, _provider_for=lambda _: adapter)
    LiveVoiceManager._schedule_opening(fake, object())


def test_translation_sideband_accepts_subtitles_and_rejects_delegation():
    adapter = SimulMTProvider()
    event = adapter.normalize_event(json.dumps({"type": "session.output_transcript.delta",
        "event_id": "evt-1", "delta": "你好", "start_ms": 0, "end_ms": 1600}))
    assert event["type"] == "conversation.assistant.delta"
    assert event["delta"] == "你好"
    with pytest.raises(LiveVoiceError, match="live_interpretation_delegation_forbidden"):
        adapter.normalize_event(json.dumps({"type": "session.delegation.created",
            "delegation": {"id": "task-1", "target": "client"}}))
    with pytest.raises(LiveVoiceError):
        adapter.opening("say hello", "event-1")


@pytest.mark.parametrize("model,saved_language,target", [
    ("hy-simulmt-auto", "en", "auto"),
    ("hy-simulmt-en-zh", "en", "zh-CN"),
    ("hy-simulmt-zh-en", "zh-CN", "en"),
    ("hy-simulmt-en-zh", "auto", "zh-CN"),
    ("hy-simulmt-zh-en", "ja", "en"),
])
def test_interpreter_model_owns_direction_in_saved_and_frozen_selection(tmp_path, model, saved_language, target):
    manager = PhoneManager(tmp_path)
    state = dict(manager.DEFAULT_STATE, provider="hy-simulmt", model=model,
                 voice="default", language=saved_language)
    original = json.dumps(state)
    manager.state_path.write_text(original, encoding="utf-8")
    assert manager.get_state()["language"] == target
    result = manager.resolve_live_session(display_name="Interpreter", frozen_selection=state)
    assert result["model"] == model
    assert result["selection"]["language"] == result["public"]["language"] == target
    assert manager.state_path.read_text(encoding="utf-8") == original


def test_simulmt_provider_falls_back_from_auto_on_legacy_node_and_handles_plaintext_503():
    import asyncio
    from orchestrator.compute_services import ComputeServiceError

    class FakeResolved:
        snapshot = SimpleNamespace(node=object())
        def __init__(self, model_id):
            self.model_id = model_id
        def interface_url(self, proto, **_kw):
            return "http://127.0.0.1:19446/v1/live/sessions"

    class FakeCatalogue:
        def resolve(self, ref, req):
            if ref.model_id == "hy-simulmt-auto":
                raise ComputeServiceError("compute_model_not_found")
            return FakeResolved(ref.model_id)

    class FakeDirectory:
        client = SimpleNamespace(request_headers=lambda _n: {})
        async def refresh(self):
            return SimpleNamespace(errors={}, catalogue=FakeCatalogue())

    class PlainText503Response:
        status = 503
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        @property
        def content(self):
            class _Stream:
                async def iter_chunked(self, _n):
                    yield b"Service Unavailable"
            return _Stream()

    seen_models = []
    class FakeHttp:
        def post(self, url, *, json=None, **_kw):
            seen_models.append(json["session"]["model"])
            return PlainText503Response()

    adapter = SimulMTProvider(directory=FakeDirectory(), node_id="legacy", service_id="simulmt")
    with pytest.raises(LiveVoiceError, match="live_provider_unavailable"):
        asyncio.run(adapter.create(FakeHttp(), key="", sdp="v=0\r\n", model="hy-simulmt-auto", voice="default"))
    assert seen_models == ["hy-simulmt-en-zh"]

    class Ok201Response:
        status = 201
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        @property
        def content(self):
            class _Stream:
                async def iter_chunked(self, _n):
                    yield json.dumps({"session": {"id": "hy_123456"}, "transport": {"sdp": "v=0\r\n"}}).encode()
            return _Stream()

    class OkHttp:
        def post(self, url, *, json=None, **_kw):
            return Ok201Response()

    created = asyncio.run(adapter.create(OkHttp(), key="", sdp="v=0\r\n", model="hy-simulmt-auto", voice="default"))
    assert created["effective_model"] == "hy-simulmt-en-zh"
    assert created["effective_direction"] == "en-zh"
    assert created["effective_language"] == "zh-CN"


def test_merge_interpretation_paragraphs_joins_mid_sentence_and_breaks_naturally():
    from orchestrator.frontend_live_voice.manager import (
        merge_interpretation_paragraphs,
        render_interpretation_record,
    )

    segments = [
        {"role": "assistant", "start_ms": 129_000, "end_ms": 135_000, "text": "Because there is a very large number of people,"},
        {"role": "assistant", "start_ms": 138_500, "end_ms": 144_000, "text": "the demand keeps growing every year."},
        {"role": "assistant", "start_ms": 150_000, "end_ms": 154_000, "text": "Now let us look at the next topic."},
        {"role": "assistant", "start_ms": 155_000, "end_ms": 158_000, "text": "接下来我们看看中文部分的翻译，"},
        {"role": "assistant", "start_ms": 161_000, "end_ms": 164_000, "text": "这里不需要额外插空格。"},
    ]
    paragraphs = merge_interpretation_paragraphs(segments)
    assert len(paragraphs) == 3
    assert paragraphs[0]["text"] == "Because there is a very large number of people, the demand keeps growing every year."
    assert paragraphs[0]["start_ms"] == 129_000
    assert paragraphs[1]["text"] == "Now let us look at the next topic."
    assert paragraphs[2]["text"] == "接下来我们看看中文部分的翻译，这里不需要额外插空格。"

    rendered = render_interpretation_record(segments)
    assert rendered.startswith("🌐 Live translation transcript\n\n[2:09] Because there is a very large number of people, the demand keeps growing every year.")
    assert "\n\n[2:30] Now let us look at the next topic." in rendered
    assert "\n\n[2:35] 接下来我们看看中文部分的翻译，这里不需要额外插空格。" in rendered


def test_persist_call_record_projects_interpretation_paragraphs_without_agent_context(tmp_path):
    import asyncio
    import json
    from orchestrator.frontend_live_voice.manager import Fragment
    from tests.test_translate_entry import translation_call

    store, manager, binding = translation_call(tmp_path)
    # Empty session should not create a blank chat message.
    manager._persist_call_record(binding)
    with store._lock, store._connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM messages WHERE source='live-translate'").fetchone()[0] == 0

    asyncio.run(manager.append_fragment_once(binding, Fragment(
        provider_event_id="tr-1", speaker="assistant",
        text="Demand keeps", start_ms=0, end_ms=1000,
    )))
    asyncio.run(manager.append_fragment_once(binding, Fragment(
        provider_event_id="tr-2", speaker="assistant",
        text="growing every year.", start_ms=1100, end_ms=3000,
    )))
    manager._persist_call_record(binding)

    # Raw interpretation fragments must NOT leak into Agent recent_history_messages().
    history = store.recent_history_messages(
        binding.session_id,
        owner_id=binding.owner_id,
        context_generation=binding.context_generation,
    )
    assert all("Demand keeps" not in str(item.get("content") or "") for item in history)

    with store._lock, store._connection() as connection:
        rows = connection.execute(
            "SELECT source, history_eligible, content_json, message_context_json FROM messages WHERE source='live-translate'"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["source"] == "live-translate"
    assert rows[0]["history_eligible"] == 0
    # Adjacent 100ms chunks must have a space (not "Demand keepsgrowing").
    assert "Demand keeps growing every year." in rows[0]["content_json"]
    ctx = json.loads(rows[0]["message_context_json"])
    assert ctx["live_call_record"]["mode"] == "interpretation"
    assert ctx["live_call_record"]["segment_count"] == 1

    # Late fragment arriving triggers IdempotencyConflict -> update_live_call_record cleanly.
    asyncio.run(manager.append_fragment_once(binding, Fragment(
        provider_event_id="tr-3", speaker="assistant",
        text="Next paragraph after a long pause.", start_ms=16000, end_ms=19000,
    )))
    manager._persist_call_record(binding)
    with store._lock, store._connection() as connection:
        rows2 = connection.execute(
            "SELECT content_json, message_context_json FROM messages WHERE source='live-translate'"
        ).fetchall()
    assert len(rows2) == 1
    assert "Next paragraph after a long pause." in rows2[0]["content_json"]
    assert json.loads(rows2[0]["message_context_json"])["live_call_record"]["segment_count"] == 2

    # Interleaved overlapping source fragment preserves chronological 3-row order.
    interleaved = [
        {"role": "assistant", "start_ms": 0, "end_ms": 1000, "text": "First translation,"},
        {"role": "user", "start_ms": 900, "end_ms": 2200, "text": "Overlapping source"},
        {"role": "assistant", "start_ms": 1500, "end_ms": 2500, "text": "second translation."},
    ]
    from orchestrator.frontend_live_voice.manager import merge_interpretation_paragraphs
    assert [p["text"] for p in merge_interpretation_paragraphs(interleaved)] == [
        "First translation,",
        "Overlapping source",
        "second translation.",
    ]
