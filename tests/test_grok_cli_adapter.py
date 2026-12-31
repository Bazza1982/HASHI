from __future__ import annotations

import json
import os
import sys
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.grok_cli import GrokCLIAdapter
from adapters.stream_events import KIND_FILE_EDIT, KIND_FILE_READ, KIND_SHELL_EXEC, KIND_TEXT_DELTA, KIND_THINKING


def _agent_config(tmp_path: Path):
    return SimpleNamespace(
        name="test",
        model="grok-4.5",
        workspace_dir=tmp_path,
        system_md=None,
        extra={},
        resolve_access_root=lambda: tmp_path,
    )


def _write_fake_grok(tmp_path: Path, *, fail_version: bool = False) -> Path:
    script = tmp_path / ("grok.py" if os.name == "nt" else "grok")
    version_block = (
        "if '--version' in sys.argv:\n"
        "    print('grok 0.1.0')\n"
        "    raise SystemExit(0)\n"
        if not fail_version
        else "if '--version' in sys.argv:\n"
        "    print('not logged in', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
    )
    script.write_text(
        f"""#!{sys.executable}
import json
from pathlib import Path
import sys
import time

{version_block}

prompt_arg = next((arg for arg in sys.argv if arg.startswith('--single=')), '')
prompt = prompt_arg.split('=', 1)[1] if prompt_arg else ''
if '--prompt-file' in sys.argv:
    prompt = Path(sys.argv[sys.argv.index('--prompt-file') + 1]).read_text(encoding='utf-8')
if 'stall' in prompt:
    time.sleep(20)
    raise SystemExit(0)
if 'fail' in prompt:
    print('grok failed', file=sys.stderr)
    raise SystemExit(7)
if 'empty-retry-ok' in prompt:
    if 'previous Grok CLI response ended without any answer text' in prompt:
        print(json.dumps({{"type": "session", "session_id": "sess-retry", "summary": "started"}}), flush=True)
        print(json.dumps({{"type": "text", "data": "Retry"}}), flush=True)
        print(json.dumps({{"type": "end", "sessionId": "sess-retry", "stopReason": "EndTurn"}}), flush=True)
        raise SystemExit(0)
    print(json.dumps({{"type": "session", "session_id": "sess-empty", "summary": "started"}}), flush=True)
    print(json.dumps({{"type": "thought", "data": "thinking only"}}), flush=True)
    print(json.dumps({{"type": "end", "sessionId": "sess-empty", "stopReason": "EndTurn"}}), flush=True)
    raise SystemExit(0)
if 'empty' in prompt:
    if 'side-effect' in prompt:
        print(json.dumps({{"type": "session", "session_id": "sess-side-effect", "summary": "started"}}), flush=True)
        print(json.dumps({{"type": "thought", "data": "thinking only"}}), flush=True)
        print(json.dumps({{"type": "tool_start", "name": "shell"}}), flush=True)
        print(json.dumps({{"type": "end", "sessionId": "sess-side-effect", "stopReason": "EndTurn"}}), flush=True)
        raise SystemExit(0)
    print(json.dumps({{"type": "session", "session_id": "sess-empty", "summary": "started"}}), flush=True)
    print(json.dumps({{"type": "thought", "data": "thinking only"}}), flush=True)
    print(json.dumps({{"type": "end", "sessionId": "sess-empty", "stopReason": "EndTurn"}}), flush=True)
    raise SystemExit(0)
if 'tool-events' in prompt:
    print(json.dumps({{"type": "session", "session_id": "sess-tool", "summary": "started"}}), flush=True)
    print(json.dumps({{"type": "tool_call", "name": "Read", "path": "README.md"}}), flush=True)
    print(json.dumps({{"type": "tool_call", "name": "Shell", "command": "mkdir -p demo"}}), flush=True)
    print(json.dumps({{"type": "tool_call", "name": "Write", "path": "demo/file.txt"}}), flush=True)
    print(json.dumps({{"type": "text", "data": "done"}}), flush=True)
    print(json.dumps({{"type": "end", "sessionId": "sess-tool", "stopReason": "EndTurn"}}), flush=True)
    raise SystemExit(0)
if 'large-event' in prompt:
    print(json.dumps({{"type": "text", "data": "x" * (2 * 1024 * 1024)}}), flush=True)
    print(json.dumps({{"type": "end", "sessionId": "sess-large", "stopReason": "EndTurn"}}), flush=True)
    raise SystemExit(0)

print(json.dumps({{"type": "session", "session_id": "sess-123", "summary": "started"}}), flush=True)
print(json.dumps({{"type": "thought", "data": "thinking"}}), flush=True)
print(json.dumps({{"type": "text", "data": "Hel"}}), flush=True)
print(json.dumps({{"sessionUpdate": "agent_message_chunk", "content": {{"text": "lo"}}}}), flush=True)
print(json.dumps({{"type": "end", "sessionId": "sess-123", "stopReason": "EndTurn"}}), flush=True)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    if os.name == "nt":
        wrapper = tmp_path / "grok.cmd"
        wrapper.write_text(
            f'@echo off\n"{sys.executable}" "{script}" %*\n',
            encoding="utf-8",
        )
        return wrapper
    return script


@pytest.mark.asyncio
async def test_grok_initialize_checks_cli_version(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    assert await adapter.initialize() is True


@pytest.mark.asyncio
async def test_grok_initialize_fails_when_cli_version_fails(tmp_path):
    fake_grok = _write_fake_grok(tmp_path, fail_version=True)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    assert await adapter.initialize() is False


@pytest.mark.asyncio
async def test_grok_enforces_idle_timeout_and_logs_effective_policy(tmp_path, caplog):
    fake_grok = _write_fake_grok(tmp_path)
    cfg = _agent_config(tmp_path)
    cfg.extra = {"idle_timeout_sec": 1, "hard_timeout_sec": 30}
    adapter = GrokCLIAdapter(cfg, SimpleNamespace(grok_cmd=str(fake_grok)))

    with caplog.at_level(logging.ERROR):
        response = await adapter.generate_response("stall", "req-grok-idle")

    assert response.is_success is False
    assert "idle for 1s" in response.error
    assert "kind=idle" in caplog.text
    assert "idle_timeout_s=1" in caplog.text
    assert "hard_timeout" not in caplog.text
    assert "last_output_age_s=" in caplog.text
    assert "total_runtime_s=" in caplog.text


def test_grok_build_cmd_defaults_to_execution_ready_flags(tmp_path):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))

    cmd = adapter._build_cmd("do work")

    assert adapter.effort == "medium"
    assert cmd[cmd.index("--reasoning-effort") + 1] == "medium"
    assert "--permission-mode" in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "bypassPermissions"
    assert "--always-approve" in cmd
    assert "--check" not in cmd
    assert "-p" not in cmd
    assert "--single=do work" in cmd


def test_grok_build_cmd_binds_leading_hyphen_prompt_as_option_value(tmp_path):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))
    prompt = "--- CURRENT USER REQUEST — AUTHORITATIVE ---\nRun the scheduled task."

    cmd = adapter._build_cmd(prompt)

    assert "-p" not in cmd
    assert cmd[-1] == f"--single={prompt}"


def test_grok_build_cmd_can_enable_check_explicitly(tmp_path):
    cfg = _agent_config(tmp_path)
    cfg.extra = {
        "grok_check": True,
    }
    adapter = GrokCLIAdapter(cfg, SimpleNamespace(grok_cmd="grok"))

    cmd = adapter._build_cmd("do work")

    assert "--check" in cmd


def test_grok_build_cmd_allows_agent_overrides(tmp_path):
    cfg = _agent_config(tmp_path)
    cfg.extra = {
        "grok_permission_mode": "default",
        "grok_always_approve": False,
        "grok_check": False,
        "grok_tools": "Read,Write",
        "grok_deny": "Shell(*)",
    }
    adapter = GrokCLIAdapter(cfg, SimpleNamespace(grok_cmd="grok"))

    cmd = adapter._build_cmd("do work")

    assert cmd[cmd.index("--permission-mode") + 1] == "default"
    assert "--always-approve" not in cmd
    assert "--check" not in cmd
    assert cmd[cmd.index("--tools") + 1] == "Read,Write"
    assert cmd[cmd.index("--deny") + 1] == "Shell(*)"


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("low", "low"),
        ("high", "high"),
        ("xhigh", "medium"),
    ],
)
def test_grok_build_cmd_validates_reasoning_effort(tmp_path, configured, expected):
    cfg = _agent_config(tmp_path)
    cfg.extra = {"effort": configured}
    adapter = GrokCLIAdapter(cfg, SimpleNamespace(grok_cmd="grok"))

    cmd = adapter._build_cmd("do work")

    assert adapter.effort == expected
    assert cmd[cmd.index("--reasoning-effort") + 1] == expected


def test_grok_build_cmd_uses_runtime_effort_change(tmp_path):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))
    adapter.effort = "low"

    cmd = adapter._build_cmd("do work")

    assert cmd[cmd.index("--reasoning-effort") + 1] == "low"


@pytest.mark.asyncio
async def test_grok_streaming_json_reconstructs_final_answer_and_emits_deltas(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))
    adapter.set_session_mode(True)
    events = []

    async def collect(event):
        events.append(event)

    response = await adapter.generate_response(
        "say hello",
        "req-grok",
        is_retry=False,
        silent=False,
        on_stream_event=collect,
    )

    assert response.is_success is True
    assert response.text == "Hello"
    assert response.stream_metadata == {"grok_text_delta_count": 2, "grok_action_event_count": 0}
    assert response.tool_call_count == 0
    assert adapter._session_id == "sess-123"
    text_events = [event for event in events if event.kind == KIND_TEXT_DELTA]
    assert [event.summary for event in text_events] == ["Hel", "lo"]
    thinking_events = [event for event in events if event.kind == KIND_THINKING]
    assert [event.summary for event in thinking_events] == ["thinking"]


@pytest.mark.asyncio
async def test_grok_long_prompt_uses_full_cross_platform_file_transport(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))
    prompt = ("x" * (adapter.MAX_PROMPT_ARG_CHARS + 1)) + " tool-events"

    response = await adapter.generate_response(prompt, "req-grok-long")

    assert response.is_success is True
    assert response.text == "done"
    assert not list(tmp_path.glob(".grok_prompt_*.txt"))


@pytest.mark.asyncio
async def test_grok_streaming_json_accepts_event_larger_than_asyncio_reader_limit(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    response = await adapter.generate_response(
        "emit a large-event",
        "req-grok-large-event",
        on_stream_event=None,
    )

    assert response.is_success is True
    assert len(response.text) == 2 * 1024 * 1024
    assert response.text == "x" * (2 * 1024 * 1024)


def test_grok_resume_is_used_only_in_explicit_session_mode(tmp_path):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))
    adapter._session_id = "sess-existing"

    flex_cmd = adapter._build_cmd("hello")
    assert "--resume" not in flex_cmd

    adapter.set_session_mode(True)
    adapter._session_id = "sess-existing"
    fixed_cmd = adapter._build_cmd("hello")
    assert fixed_cmd[fixed_cmd.index("--resume") + 1] == "sess-existing"

    adapter.set_session_mode(False)
    assert adapter._session_id is None


@pytest.mark.asyncio
async def test_grok_tool_events_map_to_hashi_stream_events_and_counts(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))
    events = []

    async def collect(event):
        events.append(event)

    response = await adapter.generate_response(
        "please emit tool-events",
        "req-grok-tools",
        is_retry=False,
        silent=False,
        on_stream_event=collect,
    )

    assert response.is_success is True
    assert response.text == "done"
    assert response.tool_call_count == 3
    assert response.stream_metadata["grok_action_event_count"] == 3
    by_kind = [event.kind for event in events]
    assert KIND_FILE_READ in by_kind
    assert KIND_SHELL_EXEC in by_kind
    assert KIND_FILE_EDIT in by_kind


@pytest.mark.asyncio
async def test_grok_nonzero_exit_preserves_partial_text_and_error(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    response = await adapter.generate_response(
        "please fail",
        "req-grok-fail",
        is_retry=False,
        silent=False,
        on_stream_event=None,
    )

    assert response.is_success is False
    assert "grok failed" in response.error


@pytest.mark.asyncio
async def test_grok_zero_exit_empty_answer_is_failure_with_diagnostic(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    response = await adapter.generate_response(
        "please empty",
        "req-grok-empty",
        is_retry=False,
        silent=False,
        on_stream_event=None,
    )

    assert response.is_success is False
    assert response.text == ""
    assert "Grok CLI returned no answer text after one retry" in response.error
    assert "empty_answer_pattern=thought_end_no_text" in response.error
    assert "stop_reason=EndTurn" in response.error
    assert response.stream_metadata["grok_empty_answer_retry_attempted"] is True
    assert response.stream_metadata["grok_empty_answer_retry_succeeded"] is False


@pytest.mark.asyncio
async def test_grok_empty_thought_end_retries_once_and_succeeds(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    response = await adapter.generate_response(
        "please empty-retry-ok",
        "req-grok-empty-retry",
        is_retry=False,
        silent=False,
        on_stream_event=None,
    )

    assert response.is_success is True
    assert response.text == "Retry"
    assert response.stream_metadata["grok_empty_answer_retry_attempted"] is True
    assert response.stream_metadata["grok_empty_answer_retry_succeeded"] is True
    assert response.stream_metadata["grok_empty_answer_pattern"] == "thought_end_no_text"


@pytest.mark.asyncio
async def test_grok_empty_answer_skips_retry_when_is_retry_true(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    response = await adapter.generate_response(
        "please empty",
        "req-grok-empty-no-retry",
        is_retry=True,
        silent=False,
        on_stream_event=None,
    )

    assert response.is_success is False
    assert response.text == ""
    assert "after one retry" not in response.error
    assert response.stream_metadata["grok_empty_answer_pattern"] == "thought_end_no_text"
    assert "grok_empty_answer_retry_attempted" not in response.stream_metadata


@pytest.mark.asyncio
async def test_grok_empty_answer_does_not_retry_after_side_effect_events(tmp_path):
    fake_grok = _write_fake_grok(tmp_path)
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd=str(fake_grok)))

    response = await adapter.generate_response(
        "please empty side-effect",
        "req-grok-empty-side-effect",
        is_retry=False,
        silent=False,
        on_stream_event=None,
    )

    assert response.is_success is False
    assert response.text == ""
    assert "after one retry" not in response.error
    assert response.stream_metadata["grok_empty_answer_pattern"] == "side_effect_events_no_text"
    assert "grok_empty_answer_retry_attempted" not in response.stream_metadata


def test_grok_thought_event_passes_the_exact_provider_delta(tmp_path):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))
    thought = "滑块位移幅度很小，近景特写难以辨识。我将如实说明这一局限，并附上五帧宽"

    event = adapter._stream_event_from_grok_event({"type": "thought", "data": thought})

    assert event.kind == KIND_THINKING
    assert event.raw_delta == thought
    assert event.summary == thought[:300]


@pytest.mark.parametrize("payload", [{"type": "thought", "data": ""}, {"type": "thinking"}])
def test_grok_empty_thought_event_emits_nothing_instead_of_a_placeholder(tmp_path, payload):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))

    assert adapter._stream_event_from_grok_event(payload) is None


def test_grok_blank_thought_keeps_its_paragraph_break(tmp_path):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))

    event = adapter._stream_event_from_grok_event({"type": "thought", "data": "\n\n"})

    assert event.kind == KIND_THINKING
    assert event.raw_delta == "\n\n"


def test_grok_build_cmd_does_not_wait_for_background_work(tmp_path):
    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))

    cmd = adapter._build_cmd("do work")

    assert "--no-wait-for-background" in cmd


@pytest.mark.asyncio
@pytest.mark.parametrize("etype", ["thought", "thinking", "reasoning"])
async def test_grok_thought_body_is_found_in_content_and_nested_data(tmp_path, etype):
    """A thought body is read field by field; an unusable summary cannot hide it."""

    adapter = GrokCLIAdapter(_agent_config(tmp_path), SimpleNamespace(grok_cmd="grok"))
    events = []

    async def collect(event):
        events.append(event)

    lines = [
        {"type": etype, "content": "from content"},
        {"type": etype, "data": [{"text": "A"}, {"data": "B"}, "C"]},
        {"type": etype, "summary": 42, "data": "ok"},
    ]
    for line in lines:
        await adapter._handle_stream_json_line(json.dumps(line), collect, [])

    assert [event.raw_delta for event in events] == ["from content", "ABC", "ok"]