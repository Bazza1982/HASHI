"""Filler words follow the caller's spoken language, not just the UI locale."""

import pytest

import orchestrator.frontend_call.service as service_module
from orchestrator.frontend_call.contract import detect_filler_locale
from test_call_contract import wav
from test_call_service import finish_task, setup


def test_detect_filler_locale_follows_the_transcript_script():
    assert detect_filler_locale("Hmm, how do I put this…", "ja") == "en"
    assert detect_filler_locale("请讲。", "en") == "zh-CN"
    assert detect_filler_locale("請講。", "en") == "zh-CN"
    # A Traditional Chinese interface keeps zh-TW for Chinese transcripts.
    assert detect_filler_locale("請講。", "zh-TW") == "zh-TW"
    assert detect_filler_locale("はい、どうぞ。", "en") == "ja"
    # Mixed Japanese and Chinese still reads as Japanese filler territory.
    assert detect_filler_locale("こんにちは、你好。", "en") == "ja"


def test_detect_filler_locale_falls_back_to_the_call_locale():
    # Unsupported or undecidable transcripts keep the Workbench UI language.
    # An unsupported UI locale itself normalizes to the English default.
    assert detect_filler_locale("안녕하세요", "ko", stt_language="ko") == "en"
    assert detect_filler_locale("مرحبا", "zh-CN") == "zh-CN"
    assert detect_filler_locale("Привет", "zh-TW") == "zh-TW"
    assert detect_filler_locale("café résumé", "ja") == "ja"
    assert detect_filler_locale("12345", "zh-CN") == "zh-CN"
    assert detect_filler_locale("   ", "zh-TW") == "zh-TW"
    assert detect_filler_locale("", None) == "en"


def test_detect_filler_locale_prefers_the_stt_language_hint():
    assert detect_filler_locale("hello", "ja", stt_language="en-US") == "en"
    assert detect_filler_locale("hello", "ja", stt_language="en-GB") == "en"
    assert detect_filler_locale("hello", "en", stt_language="ja") == "ja"
    assert detect_filler_locale("はい", "en", stt_language="jpn") == "ja"
    assert detect_filler_locale("你好", "en", stt_language="zh") == "zh-CN"
    assert detect_filler_locale("請講", "en", stt_language="zh-Hant") == "zh-TW"
    # An unknown hint never wins over the transcript's own script evidence.
    assert detect_filler_locale("はい", "en", stt_language="ko") == "ja"
    # Whisper reports full language names, not codes.
    assert detect_filler_locale("Hello", "zh-CN", stt_language="english") == "en"
    assert detect_filler_locale("你好", "en", stt_language="chinese") == "zh-CN"
    assert detect_filler_locale("你好", "en", stt_language="Mandarin") == "zh-CN"
    assert detect_filler_locale("你好", "en", stt_language="cantonese") == "zh-TW"


async def _start_locale(tmp_path, locale):
    service, ports, adapters, base, _clock = setup(tmp_path)

    async def opening(*_args):
        return "您好，请讲。"

    ports.opening = opening
    info = await service.invoke("owner", {**base, "operation": "context"})
    binding = {
        **base,
        "call_id": "call-1",
        "generation": info["generation"],
    }
    await service.invoke(
        "owner",
        {
            **base,
            "operation": "start",
            "call_id": "call-1",
            "generation": info["generation"],
            "revision": info["revision"],
            "allow_cloud": False,
            "locale": locale,
        },
    )
    call = service.calls["call-1"]
    await call.task
    if call.speech_task:
        await call.speech_task
    return service, ports, adapters, binding


async def _submit_turn(service, adapters, binding, text, turn_id, sequence, *, language=None):
    adapters.text = text
    adapters.stt_language = language
    await service.invoke(
        "owner",
        {
            **binding,
            "operation": "turn",
            "turn_id": turn_id,
            "sequence": sequence,
            "audio_b64": wav(),
        },
    )
    await finish_task(service)
    # The turn response is accepted before STT finishes; the authoritative
    # state is the snapshot that follows the turn task.
    return await service.invoke("owner", {**binding, "operation": "snapshot"})


@pytest.mark.asyncio
async def test_turn_switching_language_switches_filler_words_per_turn(tmp_path):
    service, _ports, adapters, binding = await _start_locale(tmp_path, "en")
    try:
        first = await _submit_turn(
            service, adapters, binding, "请讲。", "turn-1", 1
        )
        assert first["turn"]["filler_locale"] == "zh-CN"
        assert first["filler_locale"] == "zh-CN"
        chinese = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 7}
        )
        assert chinese["text"] == "嗯，我想想……"
        assert chinese["filler_locale"] == "zh-CN"

        second = await _submit_turn(
            service, adapters, binding, "Yes, please go on.", "turn-2", 2
        )
        assert second["turn"]["filler_locale"] == "en"
        english = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 7}
        )
        assert english["text"] == "Oh…"
        assert english["filler_locale"] == "en"

        third = await _submit_turn(
            service, adapters, binding, "はい、どうぞ。", "turn-3", 3
        )
        assert third["turn"]["filler_locale"] == "ja"
        japanese = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 7}
        )
        assert japanese["text"] == "そうですねぇ……"
        assert japanese["filler_locale"] == "ja"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_stt_language_hint_wins_and_undecidable_turns_keep_the_call_locale(
    tmp_path,
):
    service, _ports, adapters, binding = await _start_locale(tmp_path, "zh-CN")
    try:
        # A decisive hint switches language even when the text looks neutral.
        await _submit_turn(
            service, adapters, binding, "Hello there.", "turn-1", 1, language="ja"
        )
        japanese = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 7}
        )
        assert japanese["text"] == "そうですねぇ……"

        # Korean, digits and whitespace stay on the Workbench UI language.
        await _submit_turn(
            service, adapters, binding, "안녕하세요", "turn-2", 2, language="ko"
        )
        fallback = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 7}
        )
        assert fallback["text"] == "嗯，我想想……"
        assert fallback["filler_locale"] == "zh-CN"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_whisper_full_language_name_selects_the_matching_locale(
    tmp_path,
):
    # Regression (PIT-12): Whisper answers with full language names, so a
    # "japanese" hint must reach the "ja" filler locale, not fall through to
    # the CJK script evidence of the zh-CN default.
    service, _ports, adapters, binding = await _start_locale(tmp_path, "zh-CN")
    try:
        await _submit_turn(
            service, adapters, binding, "東京", "turn-1", 1, language="japanese"
        )
        snapshot = await service.invoke(
            "owner", {**binding, "operation": "snapshot"}
        )
        assert snapshot["turn"]["filler_locale"] == "ja"
        japanese = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 7}
        )
        assert japanese["text"] == "そうですねぇ……"
        assert japanese["filler_locale"] == "ja"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_same_slot_never_shares_audio_across_languages(tmp_path):
    service, _ports, adapters, binding = await _start_locale(tmp_path, "en")
    try:
        await _submit_turn(service, adapters, binding, "Hello.", "turn-1", 1)
        first = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 3}
        )
        assert first["filler_locale"] == "en"
        first_asset = first["content_b64"]

        await _submit_turn(service, adapters, binding, "请讲。", "turn-2", 2)
        second = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 3}
        )
        assert second["filler_locale"] == "zh-CN"
        # Both locales hold the same slot under separate cache keys.
        assert set(service.calls["call-1"].filler_cache) >= {
            ("en", 3),
            ("zh-CN", 3),
        }

        # The current turn keeps its own language; switching back follows STT.
        again = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 3}
        )
        assert again["text"] == second["text"]
        assert again["filler_locale"] == "zh-CN"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_filler_cache_is_keyed_by_locale_and_slot(tmp_path):
    service, _ports, adapters, binding = await _start_locale(tmp_path, "en")
    try:
        call = service.calls["call-1"]
        await _submit_turn(service, adapters, binding, "Hello.", "turn-1", 1)
        await service.invoke("owner", {**binding, "operation": "filler", "slot": 1})
        assert call.filler_cache == {("en", 1): call.filler_cache[("en", 1)]}
        assert set(call.filler_routes) == {("en", 1)}

        await _submit_turn(service, adapters, binding, "请讲。", "turn-2", 2)
        await service.invoke("owner", {**binding, "operation": "filler", "slot": 1})
        assert set(call.filler_cache) == {("en", 1), ("zh-CN", 1)}

        # A fresh turn without STT evidence keeps the call locale again.
        call.turn_filler_locale = None
        await service.invoke("owner", {**binding, "operation": "filler", "slot": 1})
        assert set(call.filler_cache) == {("en", 1), ("zh-CN", 1)}
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_filler_preparation_routes_tts_in_the_effective_locale(tmp_path):
    # The TTS route must receive the turn's language, not just the UI locale,
    # and the route receipt handed to the client must report that language.
    service, _ports, adapters, binding = await _start_locale(tmp_path, "en")
    seen = {}
    original = service_module.CallService._synthesize_tts

    async def recorder(self, call, text, *, request_id, segment=None,
                       source_language=None):
        seen["source_language"] = source_language
        return await original(self, call, text, request_id=request_id,
                              segment=segment, source_language=source_language)

    service_module.CallService._synthesize_tts = recorder
    try:
        await _submit_turn(service, adapters, binding, "请讲。", "turn-1", 1)
        result = await service.invoke(
            "owner", {**binding, "operation": "filler", "slot": 0}
        )
        assert seen["source_language"] == "zh-CN"
        assert result["filler_locale"] == "zh-CN"
    finally:
        service_module.CallService._synthesize_tts = original
        await service.close()


@pytest.mark.asyncio
async def test_filler_preparation_reports_the_effective_locale(tmp_path):
    service, _ports, adapters, binding = await _start_locale(tmp_path, "en")
    events = []
    original = service_module.emit

    def spy(event, **facts):
        if event.startswith("filler_prepare"):
            events.append((event, facts.get("locale")))
        return original(event, **facts)

    service_module.emit = spy
    try:
        await _submit_turn(service, adapters, binding, "请讲。", "turn-1", 1)
        await service.invoke("owner", {**binding, "operation": "filler", "slot": 0})
        assert ("filler_prepare_started", "zh-CN") in events
        assert ("filler_prepare_completed", "zh-CN") in events
    finally:
        service_module.emit = original
        await service.close()