"""Self-echo fallback (Layer 3): STT transcripts that are fragments of the
Agent's own speech must never reach Vision or the LLM, while real short
interruptions always pass. Covers the pure matcher, the request contract,
and the service interception path end to end."""

import asyncio
import json

import pytest

from orchestrator.frontend_call.config import CallConfig
from orchestrator.frontend_call.contract import (
    OPERATIONS,
    CallError,
    validate_body,
)
from orchestrator.frontend_call.echo_guard import (
    is_self_echo_transcript,
    normalize_transcript,
)
from orchestrator.frontend_call.service import CallService

from tests.frontend_call.test_call_contract import wav


# ---------------------------------------------------------------------------
# Pure matcher
# ---------------------------------------------------------------------------


def test_normalization_keeps_letters_and_digits_only():
    assert normalize_transcript("你好，我是 Katie！") == "你好我是katie"
    assert normalize_transcript("Hold on, please...") == "holdonplease"
    assert normalize_transcript("，。！？ 、…") == ""


def test_agent_tail_fragment_is_detected_as_self_echo():
    reference = "你好，我是 Katie，电话接通了，你说。"
    assert is_self_echo_transcript("你好我是", [reference]) is True


def test_second_real_case_fragment_is_detected_as_self_echo():
    reference = "嗨，是我，Katie。你打过来了，我听着呢。"
    assert is_self_echo_transcript("你打过来", [reference]) is True


def test_explicit_interruptions_are_never_swallowed():
    reference = "停下手中的工作之前，我想先停一停，跟你确认一下，等等也别急。"
    for word in ("停", "停下", "停止", "等等", "等一下", "别说了", "打断"):
        assert is_self_echo_transcript(word, [reference]) is False
    latin_reference = "Hold on, I can pause here; say wait before stop."
    for word in ("stop", "wait", "holdon", "pause"):
        assert is_self_echo_transcript(word, [latin_reference]) is False
    # Even when the word equals the whole reference, it must still pass.
    assert is_self_echo_transcript("停", ["停"]) is False


def test_unrelated_user_input_passes():
    reference = "你好，我是 Katie，电话接通了，你说。"
    assert is_self_echo_transcript("今天天气怎么样", [reference]) is False
    assert is_self_echo_transcript("What is the capital of France", []) is False


def test_empty_or_punctuation_only_transcript_is_not_handled_here():
    assert is_self_echo_transcript("", ["你好我是 Katie"]) is False
    assert is_self_echo_transcript("，。！", ["你好，我是 Katie"]) is False


def test_longest_common_run_ratio_threshold():
    reference = "帮我把今天的会议纪要整理成中文摘要"
    # >=4 normalized chars; 9/10 = 0.9 of the transcript covered by one run.
    assert is_self_echo_transcript("帮我把今天的会议纪要整理成中文摘", [reference]) is True
    # Only a short shared run stays below the 0.85 confidence bar.
    assert is_self_echo_transcript("整理成中文摘要然后翻译成英文", [reference]) is False


def test_reference_is_bounded_and_types_are_defensive():
    long_reference = "你好" + "我是Katie" * 500
    assert is_self_echo_transcript("我是Katie", [long_reference]) is True
    assert is_self_echo_transcript("你好我是", [None, 42, ""]) is False


def test_contract_accepts_optional_echo_guard_fields():
    body = {
        "operation": "turn",
        "client_id": "client-1",
        "agent_id": "agent-a",
        "session_id": "sess-a",
        "context_generation": 1,
        "call_id": "call-1",
        "turn_id": "turn-1",
        "sequence": 1,
        "audio_b64": wav(),
        "input_source": "barge_in",
        "echo_reference_text": "你好，我是 Katie。",
    }
    assert validate_body(body) is body
    assert "input_source" in OPERATIONS["turn"]
    with pytest.raises(CallError, match="unknown_field"):
        validate_body({**body, "unexpected_field": "x"})


# ---------------------------------------------------------------------------
# Service interception (mirrors tests/frontend_call/test_call_service.py)
# ---------------------------------------------------------------------------


def document():
    common = {
        "adapter": "openai_compatible",
        "location": "local",
        "base_url": "http://127.0.0.1:19000/v1",
        "model": "fixture-model",
    }
    return {
        "version": 1,
        "enabled": True,
        "targets": [
            {
                **common,
                "id": "ears",
                "kind": "stt",
                "credential_env": "TEST_CALL_TOKEN",
                "options": {"language": {"type": "string", "max_length": 8}},
            },
            {
                **common,
                "id": "mouth",
                "kind": "tts",
                "voices": ["warm", "clear"],
                "audio_format": "wav",
                "options": {"speed": {"type": "number", "min": 0.5, "max": 2}},
            },
            {**common, "id": "eyes", "kind": "vision"},
        ],
        "default_profile": {
            "stt": {"target_id": "ears", "options": {}},
            "tts": {"target_id": "mouth", "voice_id": "warm", "options": {}},
            "vision": None,
        },
        "profiles": {},
    }


class Ports:
    def __init__(self):
        self.accepted = []

    def validate(self, owner, binding):
        if owner != "owner":
            raise CallError("call_scope_changed", 409)

    def privacy_level(self, agent):
        return 1

    def phone_busy(self, owner):
        return False

    def frontend_subscribers(self, owner, binding):
        return ()

    def emit_frontend_event(self, owner, binding, kind, *, subscribers=(), payload=None):
        return None

    async def admit(self, owner, binding, turn, text, observation, captured_at, frames=()):
        self.accepted.append((turn, text, observation, captured_at))
        return {"run_id": "run-1", "request_id": "req-1", "message_id": "msg-1"}

    def persist_opening(self, owner, binding, text):
        return {"message_id": "opening-msg-1"}

    async def cancel(self, owner, binding, *, request_id, run_id, reason):
        return {
            "ok": True,
            "request_id": request_id,
            "run_id": run_id,
            "session_id": binding["session_id"],
            "status": "cancellation_requested",
            "terminal": False,
        }

    def result(self, *args):
        return {"terminal": True, "state": "completed", "text": "Hello."}


class Adapters:
    def __init__(self):
        self.stt = 0
        self.tts = 0
        self.text = "Please check the task."

    async def transcribe(self, *args):
        self.stt += 1
        return {"text": self.text, "segments": None, "has_speech": None}

    async def observe(self, *args):
        return "A book is visible."

    async def synthesize(self, *args):
        self.tts += 1
        return {"media_type": "audio/wav", "content_b64": wav()}


def setup(tmp_path):
    path = tmp_path / "call_profiles.json"
    path.write_text(json.dumps(document()))
    service = CallService(
        CallConfig(path),
        Ports(),
        Adapters(),
        clock=lambda: 100.0,
        poll_seconds=0.001,
    )
    base = {
        "client_id": "client-1",
        "agent_id": "agent-a",
        "session_id": "sess-a",
        "context_generation": 1,
    }
    return service, service.ports, service.adapters, base


async def start(service, base):
    info = await service.invoke("owner", {**base, "operation": "context"})
    body = {
        **base,
        "operation": "start",
        "call_id": "call-1",
        "generation": info["generation"],
        "revision": info["revision"],
        "allow_cloud": False,
    }
    await service.invoke("owner", body)
    return {**base, "call_id": "call-1", "generation": info["generation"]}


async def finish_task(service):
    await service.calls["call-1"].task


async def test_barge_in_self_echo_is_ignored_without_reaching_llm(tmp_path):
    service, ports, adapters, base = setup(tmp_path)
    binding = await start(service, base)
    adapters.text = "你好我是"
    body = {
        **binding,
        "operation": "turn",
        "turn_id": "turn-1",
        "sequence": 1,
        "audio_b64": wav(),
        "input_source": "barge_in",
        "echo_reference_text": "你好，我是 Katie，电话接通了，你说。",
    }
    try:
        await service.invoke("owner", body)
        await finish_task(service)
        final = await service.invoke("owner", {**binding, "operation": "snapshot"})
        assert final["turn"]["phase"] == "ignored"
        assert final["turn"]["ignore_reason"] == "self_echo"
        assert "text" not in final["turn"] and "run_id" not in final["turn"]
        assert ports.accepted == [] and adapters.tts == 0
        assert final["rows"] == []
    finally:
        await service.close()


async def test_previous_speech_snapshot_blocks_self_echo_without_frontend_hint(
    tmp_path,
):
    service, ports, adapters, base = setup(tmp_path)
    binding = await start(service, base)
    call = service.calls["call-1"]
    # The Agent had an announcement in flight (real string list format + active speech task)
    call.turn = {
        "turn_id": "opening",
        "sequence": 0,
        "phase": "speaking",
        "speech_segments": ["嗨，是我，Katie。你打过来了，我听着呢。"],
    }
    call.speech_delivered.add(0)
    call.speech_tasks[0] = asyncio.create_task(asyncio.sleep(10))
    adapters.text = "你打过来"
    body = {
        **binding,
        "operation": "turn",
        "turn_id": "turn-1",
        "sequence": 1,
        "audio_b64": wav(),
    }
    try:
        await service.invoke("owner", body)
        await finish_task(service)
        final = await service.invoke("owner", {**binding, "operation": "snapshot"})
        assert final["turn"]["phase"] == "ignored"
        assert final["turn"]["ignore_reason"] == "self_echo"
        assert ports.accepted == []
    finally:
        await service.close()


async def test_explicit_interruption_during_speech_is_not_swallowed(tmp_path):
    service, ports, adapters, base = setup(tmp_path)
    binding = await start(service, base)
    call = service.calls["call-1"]
    call.turn = {
        "turn_id": "opening",
        "sequence": 0,
        "phase": "speaking",
        "speech_segments": ["你好，我是 Katie，电话接通了，你说。"],
    }
    adapters.text = "停"
    body = {
        **binding,
        "operation": "turn",
        "turn_id": "turn-1",
        "sequence": 1,
        "audio_b64": wav(),
        "input_source": "barge_in",
        "echo_reference_text": "你好，我是 Katie，电话接通了，你说。",
    }
    try:
        await service.invoke("owner", body)
        await finish_task(service)
        final = await service.invoke("owner", {**binding, "operation": "snapshot"})
        assert final["turn"]["phase"] == "complete"
        assert ports.accepted == [("turn-1", "停", "", None)]
        assert adapters.tts >= 1
    finally:
        await service.close()


async def test_plain_turn_is_never_intercepted_even_with_similar_text(tmp_path):
    service, ports, adapters, base = setup(tmp_path)
    binding = await start(service, base)
    call = service.calls["call-1"]
    call.turn = {
        "turn_id": "opening",
        "sequence": 0,
        "phase": "complete",
        "speech_segments": ["你好，我是 Katie，电话接通了，你说。"],
    }
    adapters.text = "你好我是"
    body = {
        **binding,
        "operation": "turn",
        "turn_id": "turn-1",
        "sequence": 1,
        "audio_b64": wav(),
        "input_source": "normal",
        "echo_reference_text": "你好，我是 Katie，电话接通了，你说。",
    }
    try:
        await service.invoke("owner", body)
        await finish_task(service)
        final = await service.invoke("owner", {**binding, "operation": "snapshot"})
        assert final["turn"]["phase"] == "complete"
        assert final["turn"]["text"] == "你好我是"
        assert len(ports.accepted) == 1
    finally:
        await service.close()


def test_two_char_user_replies_are_not_swallowed_as_echo():
    ref = [
        "你好，不对，好的，是的，谢谢你。",
        "我们下周三开会",
        "Yesterday was Monday",
        "The meeting is next week",
    ]
    for short in ("不对", "好的", "是的", "谢谢", "下周三？", "Yes", "Next week?", "ok"):
        assert is_self_echo_transcript(short, ref) is False
    # 3+ English words matching on word boundaries ARE caught as self-echo.
    assert is_self_echo_transcript("Yesterday was Monday", ref) is True


async def test_unplayed_future_segment_does_not_block_user_barge_in(tmp_path):
    service, ports, adapters, base = setup(tmp_path)
    binding = await start(service, base)
    call = service.calls["call-1"]
    call.turn = {
        "turn_id": "turn-0",
        "sequence": 0,
        "phase": "speaking",
        "speech_segments": ["我们先看日期", "可以改到周五"],
    }
    call.speech_index = 1
    call.speech_requested_index = 0
    call.speech_delivered = {0}
    adapters.text = "改到周五"
    try:
        # Omit echo_reference_text so the backend fallback path is exercised;
        # segment 1 was prefetched (speech_index=1) but NOT delivered, so
        # "改到周五" must NOT be blocked as self_echo.
        await service.invoke(
            "owner",
            {
                **binding,
                "operation": "turn",
                "turn_id": "turn-1",
                "sequence": 1,
                "audio_b64": wav(),
                "input_source": "barge_in",
            },
        )
        await finish_task(service)
        final = await service.invoke("owner", {**binding, "operation": "snapshot"})
        assert final["turn"]["phase"] == "complete"
        assert ports.accepted == [("turn-1", "改到周五", "", None)]
    finally:
        await service.close()


async def test_concurrent_turn_does_not_overwrite_first_turn_echo_evidence(tmp_path):
    service, ports, adapters, base = setup(tmp_path)
    binding = await start(service, base)
    gate = asyncio.Event()
    orig_transcribe = adapters.transcribe
    call_count = 0

    async def gated_transcribe(target, slot, audio):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            await gate.wait()
            return {"text": "你好我是", "language": "zh"}
        return {"text": "今天天气怎么样", "language": "zh"}

    adapters.transcribe = gated_transcribe
    try:
        await service.invoke(
            "owner",
            {
                **binding,
                "operation": "turn",
                "turn_id": "turn-1",
                "sequence": 1,
                "audio_b64": wav(),
                "input_source": "barge_in",
                "echo_reference_text": "你好，我是 Katie，电话接通了，你说。",
            },
        )
        await service.invoke(
            "owner",
            {
                **binding,
                "operation": "turn",
                "turn_id": "turn-2",
                "sequence": 2,
                "audio_b64": wav(),
                "input_source": "normal",
            },
        )
        gate.set()
        await asyncio.gather(*list(service.calls["call-1"].turn_tasks.values()), return_exceptions=True)
        assert all(turn_id != "turn-1" for turn_id, *_ in ports.accepted)
        assert any(turn_id == "turn-2" for turn_id, *_ in ports.accepted)
    finally:
        adapters.transcribe = orig_transcribe
        await service.close()
