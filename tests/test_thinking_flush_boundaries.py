"""Periodic thinking flushes stop at a sentence boundary; raw deltas stay verbatim."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from adapters.stream_events import KIND_THINKING, StreamEvent
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime


def _runtime(chunk: str = "") -> SimpleNamespace:
    sent: list[dict] = []
    transcript: list[tuple] = []

    async def send_long_message(chat_id, text, **kwargs):
        sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return 0.0, 1

    runtime = SimpleNamespace(
        name="agent3",
        telegram_connected=True,
        _think=True,
        _think_buffer=[],
        _openrouter_think_chunk=chunk,
        _last_openrouter_think_snippet=None,
        telegram_logger=SimpleNamespace(warning=lambda *_args, **_kwargs: None),
        handoff_builder=SimpleNamespace(
            append_transcript=lambda kind, text, tag: transcript.append((kind, text, tag))
        ),
        send_long_message=send_long_message,
    )
    runtime.sent = sent
    runtime.transcript = transcript
    return runtime


@pytest.mark.asyncio
async def test_periodic_flush_publishes_only_the_finished_sentence():
    runtime = _runtime("滑块位移幅度很小。我将如实说明，并附上五帧宽")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert [row["text"] for row in runtime.sent] == ["💭 滑块位移幅度很小。"]
    assert runtime._openrouter_think_chunk == "我将如实说明，并附上五帧宽"

    # The next provider delta continues the buffered tail verbatim.
    runtime._openrouter_think_chunk += " stance 前景图供检查。"
    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert [row["text"] for row in runtime.sent] == [
        "💭 滑块位移幅度很小。",
        "💭 我将如实说明，并附上五帧宽 stance 前景图供检查。",
    ]
    assert runtime._openrouter_think_chunk == ""


@pytest.mark.asyncio
async def test_periodic_flush_waits_when_no_sentence_boundary_exists():
    runtime = _runtime("我将如实说明，并附上五帧宽")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert runtime.sent == []
    assert runtime._openrouter_think_chunk == "我将如实说明，并附上五帧宽"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "Read server.py next",
        "Check v1.23 before release",
        "Use 3.14 now",
        "Tag v1.0 today",
        "Open file.py now",
        "See e.g. example",
    ],
)
async def test_a_word_internal_dot_never_ends_a_sentence(text):
    runtime = _runtime(text)

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert runtime.sent == [], f"{text} must stay in one piece"
    assert runtime._openrouter_think_chunk == text


@pytest.mark.asyncio
async def test_a_trailing_dot_at_the_flush_boundary_waits_for_the_next_fragment():
    """A periodic flush can land between "server." and the "py" that follows."""

    runtime = _runtime("Done. Read server.")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert [row["text"] for row in runtime.sent] == ["💭 Done."]
    assert runtime._openrouter_think_chunk == " Read server."

    runtime._openrouter_think_chunk += "py next."
    await FlexibleAgentRuntime._flush_thinking(runtime, 123)

    assert len(runtime.sent) == 2
    assert runtime.sent[-1]["text"].endswith("Read server.py next.")
    assert sum(row["text"].count("server.py") for row in runtime.sent) == 1
    assert runtime._openrouter_think_chunk == ""


@pytest.mark.asyncio
async def test_a_decimal_split_across_flushes_stays_whole():
    runtime = _runtime("Use 3.")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert runtime.sent == []
    assert runtime._openrouter_think_chunk == "Use 3."

    runtime._openrouter_think_chunk += "14 here."
    await FlexibleAgentRuntime._flush_thinking(runtime, 123)

    assert [row["text"] for row in runtime.sent] == ["💭 Use 3.14 here."]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "Bring the notes, etc. Then continue",
        "Compare v1 vs. v2 here",
        "Ask Dr. Chen about it",
    ],
)
async def test_an_abbreviation_dot_never_ends_a_sentence(text):
    runtime = _runtime(text)

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert runtime.sent == [], f"{text} must stay in one piece"
    assert runtime._openrouter_think_chunk == text


@pytest.mark.asyncio
async def test_a_sentence_end_after_an_abbreviation_still_flushes():
    runtime = _runtime("Bring the notes, etc. Then read server.py next. Ready now")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert [row["text"] for row in runtime.sent] == [
        "💭 Bring the notes, etc. Then read server.py next."
    ]
    assert runtime._openrouter_think_chunk == " Ready now"


@pytest.mark.asyncio
async def test_a_real_sentence_end_before_a_word_internal_dot_still_flushes():
    runtime = _runtime("滑块位移很小。Read server.py next")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert [row["text"] for row in runtime.sent] == ["💭 滑块位移很小。"]
    assert runtime._openrouter_think_chunk == "Read server.py next"


@pytest.mark.asyncio
async def test_a_sentence_end_after_a_word_internal_dot_flushes_at_that_sentence():
    runtime = _runtime("Read server.py next. Then stop")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert [row["text"] for row in runtime.sent] == ["💭 Read server.py next."]
    assert runtime._openrouter_think_chunk == " Then stop"


@pytest.mark.asyncio
async def test_final_flush_still_sends_a_tail_that_ends_in_a_word_internal_dot():
    runtime = _runtime("Read server.py next")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123)

    assert [row["text"] for row in runtime.sent] == ["💭 Read server.py next"]
    assert runtime._openrouter_think_chunk == ""


@pytest.mark.asyncio
async def test_periodic_flush_has_a_safety_limit_for_an_unterminated_tail():
    runtime = _runtime("长" * 420)

    await FlexibleAgentRuntime._flush_thinking(runtime, 123, final=False)

    assert [row["text"] for row in runtime.sent] == ["💭 " + "长" * 420]
    assert runtime._openrouter_think_chunk == ""


@pytest.mark.asyncio
async def test_final_flush_sends_the_half_written_sentence():
    runtime = _runtime("未说完的半句")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123)

    assert [row["text"] for row in runtime.sent] == ["💭 未说完的半句"]
    assert runtime._openrouter_think_chunk == ""


@pytest.mark.asyncio
async def test_leading_blank_lines_are_dropped_and_blank_thinking_is_not_sent():
    runtime = _runtime("\n\n滑块位移很小。")

    await FlexibleAgentRuntime._flush_thinking(runtime, 123)

    assert [row["text"] for row in runtime.sent] == ["💭 滑块位移很小。"]

    blank = _runtime("\n\n")
    await FlexibleAgentRuntime._flush_thinking(blank, 123)

    assert blank.sent == []
    assert blank.transcript == []


@pytest.mark.asyncio
async def test_thinking_volume_counts_the_exact_delta_not_the_clipped_summary():
    runtime = SimpleNamespace(
        config=SimpleNamespace(active_backend="grok-cli"),
        logger=SimpleNamespace(debug=lambda *_args, **_kwargs: None),
        _verbose=False,
        _think=True,
        _think_buffer=[],
        _openrouter_think_chunk="",
        _last_openrouter_think_snippet=None,
        _thinking_chars_this_req=0,
    )
    callback = FlexibleAgentRuntime._make_stream_callback(runtime, None, think_buffer=[])

    await callback(
        StreamEvent(kind=KIND_THINKING, summary="x" * 300, raw_delta="y" * 420)
    )

    assert runtime._thinking_chars_this_req == 420
    assert runtime._openrouter_think_chunk == "y" * 420


@pytest.mark.asyncio
async def test_a_provider_that_really_streams_the_placeholder_is_still_counted():
    """Only the invented summary placeholder is skipped, not a real delta."""

    runtime = SimpleNamespace(
        config=SimpleNamespace(active_backend="grok-cli"),
        logger=SimpleNamespace(debug=lambda *_args, **_kwargs: None),
        _verbose=False,
        _think=True,
        _think_buffer=[],
        _openrouter_think_chunk="",
        _last_openrouter_think_snippet=None,
        _thinking_chars_this_req=0,
    )
    callback = FlexibleAgentRuntime._make_stream_callback(runtime, None, think_buffer=[])

    await callback(StreamEvent(kind=KIND_THINKING, summary="Thinking...", raw_delta="Thinking..."))

    assert runtime._thinking_chars_this_req == len("Thinking...")
