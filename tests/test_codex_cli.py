from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.base import BackendResponse
from adapters.codex_cli import CodexCLIAdapter
from adapters.stream_events import (
    KIND_COMMENTARY,
    KIND_THINKING,
    KIND_TOOL_END,
    KIND_TOOL_START,
)
from orchestrator.multimodal_contract import canonical_request_content
from orchestrator.request_activity import RequestActivityStore
from tests.mocks.mock_adapters import SimpleGlobalConfig, SimpleTestConfig
from tools import model_capability_sources, pricing_sources


class _FakeStdout:
    def __init__(self, proc: "_HangingProc", lines: list[str]):
        self._proc = proc
        self._lines = [line.encode("utf-8") + b"\n" for line in lines]

    async def read(self, _size: int) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        await self._proc.wait()
        return b""


class _FakeStderr:
    def __init__(self, proc: "_HangingProc"):
        self._proc = proc

    async def read(self, _size: int) -> bytes:
        await self._proc.wait()
        return b""


class _BufferedStderr:
    def __init__(self, proc: "_HangingProc", text: str):
        self._proc = proc
        self._payload = text.encode("utf-8")

    async def read(self, _size: int) -> bytes:
        if self._payload:
            payload = self._payload
            self._payload = b""
            return payload
        await self._proc.wait()
        return b""


class _FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _HangingProc:
    def __init__(self, lines: list[str], pid: int = 12345):
        self.pid = pid
        self.returncode = None
        self.stdin = _FakeStdin()
        self._exit_event = asyncio.Event()
        self.stdout = _FakeStdout(self, lines)
        self.stderr = _FakeStderr(self)

    async def wait(self) -> int:
        await self._exit_event.wait()
        return int(self.returncode or 0)

    def finish(self, code: int) -> None:
        self.returncode = code
        self._exit_event.set()


class _InheritedPipeReader:
    """A pipe whose writer survives after the direct child has exited."""

    def __init__(self, lines: list[str]):
        self._lines = [line.encode("utf-8") + b"\n" for line in lines]
        self._never_closes = asyncio.Event()

    async def read(self, _size: int) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        await self._never_closes.wait()
        return b""


class _ExitedProcWithInheritedPipes:
    def __init__(self, lines: list[str], pid: int = 12345):
        self.pid = pid
        self.returncode = 0
        self.stdin = _FakeStdin()
        self.stdout = _InheritedPipeReader(lines)
        self.stderr = _InheritedPipeReader([])

    async def wait(self) -> int:
        return 0


def _build_adapter(tmp_path: Path, *, model: str = "gpt-5.4") -> CodexCLIAdapter:
    cfg = SimpleTestConfig(name="hashiko", workspace_dir=str(tmp_path))
    cfg.model = model
    global_cfg = SimpleGlobalConfig()
    global_cfg.project_root = tmp_path
    return CodexCLIAdapter(cfg, global_cfg)


@pytest.mark.asyncio
async def test_codex_adapter_delegates_steer_only_to_active_app_server(tmp_path):
    adapter = _build_adapter(tmp_path)
    assert await adapter.steer_active("new direction", request_id="req-1") is None

    calls = []

    class Bridge:
        async def steer_active(self, direction, *, request_id=""):
            calls.append((direction, request_id))
            return {"status": "accepted", "provider_turn_id": "turn-1"}

    adapter._active_app_server_bridge = Bridge()
    evidence = await adapter.steer_active(
        "new direction", request_id="req-1"
    )

    assert calls == [("new direction", "req-1")]
    assert evidence == {"status": "accepted", "provider_turn_id": "turn-1"}


@pytest.mark.asyncio
async def test_codex_normal_generate_attaches_validated_native_image_path(
    tmp_path, monkeypatch
):
    source_model = "openai/gpt-6-astra"
    evidence = pricing_sources.HttpEvidence(
        status=200,
        content_type="application/json",
        body=json.dumps(
            {
                "data": {
                    "id": source_model,
                    "canonical_slug": source_model,
                    "architecture": {
                        "input_modalities": ["file", "image", "text"],
                        "output_modalities": ["text"],
                    },
                }
            }
        ).encode("utf-8"),
        fetched_at=datetime.now(timezone.utc),
        url=f"https://openrouter.ai/api/v1/model/{source_model}",
    )
    model_capability_sources.refresh_capability_fact(
        "codex-cli",
        "gpt-6-astra",
        cache_path=tmp_path / "tmp" / "model-capability-facts-v1.json",
        fetcher=lambda _url: evidence,
    )
    adapter = _build_adapter(tmp_path, model="gpt-6-astra")
    image = tmp_path / "one.png"
    payload = b"\x89PNG\r\n\x1a\nimage"
    image.write_bytes(payload)
    content = canonical_request_content(
        [
            {"type": "text", "item_index": 1, "text": "Inspect it."},
            {
                "type": "media",
                "item_index": 2,
                "attachment_id": "attachment-1",
                "modality": "image",
                "kind": "photo",
                "mime_type": "image/png",
                "filename": image.name,
                "caption": "",
                "local_ref": str(image),
                "size_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "transport": {},
            },
        ]
    )
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "seen"},
                }
            ),
            json.dumps({"type": "turn.completed"}),
        ]
    )
    captured_command = []

    async def create_subprocess(*args, **_kwargs):
        captured_command.extend(args)
        proc.finish(0)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)

    response = await adapter.generate_response(
        "Inspect it.",
        "request-image",
        request_content=content,
        reasoning_effort="high",
    )

    assert response.is_success is True
    assert response.text == "seen"
    assert "--image" in captured_command
    assert captured_command[captured_command.index("--image") + 1] == str(
        image.resolve()
    )
    prompt_argument = captured_command[captured_command.index("--") + 1]
    assert str(image) not in prompt_argument
    assert 'model_reasoning_effort="high"' in captured_command
    assert response.stream_metadata["multimodal_routing"][0]["attachment_id"] == (
        "attachment-1"
    )
    assert response.stream_metadata["multimodal_routing"][0]["transport"] == (
        "local_path"
    )


@pytest.mark.asyncio
async def test_codex_document_keeps_established_local_file_fallback(
    tmp_path,
    monkeypatch,
):
    adapter = _build_adapter(tmp_path)
    document = tmp_path / "notes.txt"
    payload = b"verified notes"
    document.write_bytes(payload)
    content = canonical_request_content(
        [
            {"type": "text", "item_index": 1, "text": "Read the notes."},
            {
                "type": "media",
                "item_index": 2,
                "attachment_id": "attachment-document",
                "modality": "document",
                "kind": "document",
                "mime_type": "text/plain",
                "filename": document.name,
                "caption": "",
                "local_ref": str(document),
                "size_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "transport": {},
            },
        ]
    )
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "read"},
                }
            ),
            json.dumps({"type": "turn.completed"}),
        ]
    )
    captured_command = []

    async def create_subprocess(*args, **_kwargs):
        captured_command.extend(args)
        proc.finish(0)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)

    response = await adapter.generate_response(
        "Read the received document.",
        "request-document",
        request_content=content,
    )

    assert response.is_success is True
    assert "--image" not in captured_command
    assert captured_command[captured_command.index("--") + 1] == "-"
    stdin_prompt = proc.stdin.data.decode("utf-8")
    assert proc.stdin.closed is True
    assert "attachment-document" in stdin_prompt
    assert json.dumps(str(document))[1:-1] in stdin_prompt
    assert "media bytes were not sent natively" in stdin_prompt
    assert response.stream_metadata["multimodal_routing"][0]["route"] == (
        "local_fallback"
    )


class _CompletedProc:
    def __init__(self, *, pid: int = 12345, stdout: bytes = b"[]"):
        self.pid = pid
        self.returncode = 0
        self._stdout = stdout
        self.killed = False

    async def communicate(self):
        return self._stdout, b""

    def kill(self):
        self.killed = True
        self.returncode = -9


@pytest.mark.asyncio
async def test_codex_intermediate_agent_message_is_full_commentary_not_reasoning(tmp_path):
    adapter = _build_adapter(tmp_path)
    events = []

    async def collect(event):
        events.append(event)

    commentary = "Inspecting the failing test\n\n" + ("full detail " * 60)
    adapter._flush_pending_agent_message({"text": commentary}, collect)
    await asyncio.sleep(0)

    assert adapter.capabilities.supports_thinking_stream is False
    assert adapter.capabilities.supports_commentary_stream is True
    assert [event.kind for event in events] == [KIND_COMMENTARY]
    assert events[0].summary == commentary.strip()
    assert all(event.kind != KIND_THINKING for event in events)


@pytest.mark.asyncio
@pytest.mark.platform
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation only")
async def test_codex_mcp_inventory_starts_in_an_isolated_session(
    tmp_path, monkeypatch
):
    adapter = _build_adapter(tmp_path)
    proc = _CompletedProc(stdout=b'[{"name":"github"}]')
    captured_kwargs = {}

    async def create_subprocess(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)

    discovered = await adapter._discover_mcp_servers()

    assert discovered == ("github",)
    assert captured_kwargs["start_new_session"] is True
    assert captured_kwargs["cwd"] == str(adapter.effective_workdir)
    assert adapter._external_tool_processes == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone_names", [[], ["github", "local-files"]])
async def test_codex_mcp_inventory_excludes_disabled_plugin_servers(
    tmp_path, monkeypatch, standalone_names
):
    adapter = _build_adapter(tmp_path)

    async def create_subprocess(*argv, **kwargs):
        names = list(standalone_names)
        if not any(
            argv[index:index + 2] == ("--disable", "plugins")
            for index in range(len(argv) - 1)
        ):
            names.append("code-review")
        return _CompletedProc(
            stdout=json.dumps([{"name": name} for name in names]).encode()
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)
    assert await adapter._discover_mcp_servers() == tuple(sorted(standalone_names))


@pytest.mark.asyncio
async def test_codex_mcp_inventory_retries_one_timeout_without_stale_fallback(
    tmp_path, monkeypatch
):
    adapter = _build_adapter(tmp_path)

    class _TimedOutProc(_CompletedProc):
        def __init__(self):
            super().__init__()
            self.returncode = None

        async def communicate(self):
            await asyncio.Event().wait()

    first = _TimedOutProc()
    second = _CompletedProc(stdout=b'[{"name":"openaiDeveloperDocs"}]')
    pending = [first, second]
    created = []
    killed = []

    async def create_subprocess(*_args, **_kwargs):
        proc = pending.pop(0)
        created.append(proc)
        return proc

    async def force_kill(proc, **_kwargs):
        proc.kill()
        killed.append(proc)
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)
    monkeypatch.setattr(adapter, "force_kill_process_tree", force_kill)
    monkeypatch.setattr(adapter, "MCP_INVENTORY_TIMEOUT_SEC", 0.001)

    discovered = await adapter._discover_mcp_servers()

    assert discovered == ("openaiDeveloperDocs",)
    assert created == [first, second]
    assert killed == [first]
    assert adapter._external_tool_processes == set()


@pytest.mark.asyncio
async def test_codex_mcp_inventory_fails_closed_after_bounded_timeout_retries(
    tmp_path, monkeypatch
):
    adapter = _build_adapter(tmp_path)

    class _TimedOutProc(_CompletedProc):
        def __init__(self):
            super().__init__()
            self.returncode = None

        async def communicate(self):
            await asyncio.Event().wait()

    pending = [_TimedOutProc(), _TimedOutProc()]
    killed = []

    async def create_subprocess(*_args, **_kwargs):
        return pending.pop(0)

    async def force_kill(proc, **_kwargs):
        proc.kill()
        killed.append(proc)
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)
    monkeypatch.setattr(adapter, "force_kill_process_tree", force_kill)
    monkeypatch.setattr(adapter, "MCP_INVENTORY_TIMEOUT_SEC", 0.001)

    with pytest.raises(RuntimeError, match=r"timed out after 2 attempts"):
        await adapter._discover_mcp_servers()

    assert len(killed) == 2
    assert adapter._external_tool_processes == set()


@pytest.mark.asyncio
@pytest.mark.platform
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation only")
async def test_force_kill_refuses_hashi_own_process_group(
    tmp_path, monkeypatch, caplog
):
    adapter = _build_adapter(tmp_path)
    proc = _CompletedProc(pid=4242)
    proc.returncode = None
    killpg_calls = []

    monkeypatch.setattr("adapters.base.os.getpgid", lambda _pid: 9000)
    monkeypatch.setattr("adapters.base.os.getpgrp", lambda: 9000)
    monkeypatch.setattr(
        "adapters.base.os.killpg",
        lambda pgid, sig: killpg_calls.append((pgid, sig)),
    )

    killed = await adapter.force_kill_process_tree(
        proc,
        logger=adapter.logger,
        reason="gateway-hot-reload",
    )

    assert killed is True
    assert proc.killed is True
    assert killpg_calls == []
    assert "Refused unsafe killpg" in caplog.text


@pytest.mark.asyncio
async def test_codex_only_emits_agent_messages_that_are_proven_intermediate(tmp_path):
    adapter = _build_adapter(tmp_path)
    events = []

    async def collect(event):
        events.append(event)

    pending = adapter._parse_codex_event(
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "first update"}}),
        collect,
    )
    pending = adapter._parse_codex_event(
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "final answer"}}),
        collect,
        pending_agent_message=pending,
    )
    pending = adapter._parse_codex_event(
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 2}}),
        collect,
        pending_agent_message=pending,
    )
    await asyncio.sleep(0)

    assert pending is None
    assert [(event.kind, event.summary) for event in events] == [
        (KIND_COMMENTARY, "first update")
    ]


@pytest.mark.asyncio
async def test_codex_mcp_lifecycle_projects_safe_activity_without_double_count(
    tmp_path, monkeypatch
):
    adapter = _build_adapter(tmp_path)
    item = {
        "id": "mcp-call-1",
        "type": "mcp_tool_call",
        "server": "hashi_tools",
        "tool": "frontend_send_attachments",
    }
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "item.started",
                    "item": {
                        **item,
                        "arguments": {"token": "SECRET-ARGUMENT"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        **item,
                        "result": {
                            "content": "SECRET-RESULT",
                            "is_error": False,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Delivered."},
                }
            ),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 4, "output_tokens": 2},
                }
            ),
        ]
    )
    events = []

    async def collect(event):
        events.append(event)

    async def create_subprocess(*_args, **_kwargs):
        async def finish():
            await asyncio.sleep(0)
            proc.finish(0)

        asyncio.create_task(finish())
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)

    response = await adapter.generate_response(
        "deliver attachments",
        "req-mcp-count",
        on_stream_event=collect,
    )
    await asyncio.sleep(0)

    assert response.is_success is True
    assert response.tool_call_count == 1
    assert [event.kind for event in events] == [KIND_TOOL_START, KIND_TOOL_END]
    assert [event.tool_name for event in events] == [
        "frontend_send_attachments",
        "frontend_send_attachments",
    ]
    assert events[0].event_id != events[1].event_id
    assert [dict(event.metadata) for event in events] == [
        {"server": "hashi_tools", "tool": "frontend_send_attachments"},
        {
            "server": "hashi_tools",
            "tool": "frontend_send_attachments",
            "outcome": "success",
            "is_error": False,
        },
    ]
    assert "SECRET-ARGUMENT" not in repr(events)
    assert "SECRET-RESULT" not in repr(events)

    activity = RequestActivityStore()
    activity.start("req-mcp")
    for event in events:
        activity.publish_stream("req-mcp", event)
    projected = activity.poll("req-mcp")["events"][-2:]
    assert [event["kind"] for event in projected] == [
        KIND_TOOL_START,
        KIND_TOOL_END,
    ]
    assert [event["status"] for event in projected] == ["running", "completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "completion",
        "expected_summary",
        "expected_outcome",
        "expected_status",
        "expected_is_error",
    ),
    [
        (
            {"status": "failed", "error": {"message": "SECRET-FAILURE"}},
            "Failed remote_check via hashi_tools",
            "failed",
            "failed",
            True,
        ),
        (
            {"result": {"content": "SECRET-ERROR", "is_error": True}},
            "Failed remote_check via hashi_tools",
            "failed",
            "failed",
            True,
        ),
        (
            {"status": "future-provider-status", "result": "SECRET-UNKNOWN"},
            "Finished remote_check via hashi_tools (outcome unknown)",
            "unknown",
            "unknown",
            None,
        ),
    ],
)
async def test_codex_mcp_completion_projects_failed_and_unknown_without_payload(
    tmp_path,
    completion,
    expected_summary,
    expected_outcome,
    expected_status,
    expected_is_error,
):
    adapter = _build_adapter(tmp_path)
    events = []

    async def collect(event):
        events.append(event)

    item = {
        "id": "mcp-call-terminal",
        "type": "mcp_tool_call",
        "server": "hashi_tools",
        "tool": "remote_check",
    }
    adapter._parse_codex_event(
        json.dumps({"type": "item.started", "item": item}),
        collect,
    )
    adapter._parse_codex_event(
        json.dumps(
            {
                "type": "item.completed",
                "item": {**item, **completion},
            }
        ),
        collect,
    )
    await asyncio.sleep(0)

    assert [event.kind for event in events] == [KIND_TOOL_START, KIND_TOOL_END]
    assert events[-1].summary == expected_summary
    assert events[-1].metadata["outcome"] == expected_outcome
    if expected_is_error is None:
        assert "is_error" not in events[-1].metadata
    else:
        assert events[-1].metadata["is_error"] is expected_is_error
    assert "SECRET-" not in repr(events)

    activity = RequestActivityStore()
    activity.start("req-mcp-terminal")
    for event in events:
        activity.publish_stream("req-mcp-terminal", event)
    projected = activity.poll("req-mcp-terminal")["events"][-2:]
    assert [event["status"] for event in projected] == ["running", expected_status]


def test_codex_accepts_completed_turn_even_if_process_needs_forced_exit(tmp_path, monkeypatch: pytest.MonkeyPatch):
    adapter = _build_adapter(tmp_path)
    adapter.set_session_mode(True)
    adapter.POST_TURN_COMPLETION_GRACE_SEC = 0.01

    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread_123"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "final answer"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 5, "reasoning_output_tokens": 3}}),
    ]
    proc = _HangingProc(lines)
    killed_reasons: list[str] = []

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return proc

    async def _fake_force_kill_process_tree(proc_obj, logger=None, reason: str = ""):
        killed_reasons.append(reason)
        proc_obj.finish(-9)
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(adapter, "force_kill_process_tree", _fake_force_kill_process_tree)

    response = asyncio.run(adapter.generate_response("hello", "req-0001"))

    assert response.is_success is True
    assert response.text == "final answer"
    assert response.usage is not None
    assert response.usage.input_tokens == 10
    assert response.usage.thinking_tokens == 3
    assert response.usage.prompt_cache_hit_tokens == 4
    assert response.usage.prompt_cache_miss_tokens == 6
    assert adapter._session_id == "thread_123"
    assert killed_reasons == ["turn-completed-grace-expired:req-0001"]


@pytest.mark.asyncio
async def test_codex_usage_reports_only_current_turn_after_resume(
    tmp_path, monkeypatch,
):
    def completed_proc(total_input, total_cached, total_output, total_reasoning):
        proc = _HangingProc([
            json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
            json.dumps({
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "done"},
            }),
            json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": total_input,
                "cached_input_tokens": total_cached,
                "output_tokens": total_output,
                "reasoning_output_tokens": total_reasoning,
            }}),
        ])
        proc.finish(0)
        return proc

    pending = [
        completed_proc(1000, 400, 100, 20),
        completed_proc(1600, 900, 160, 35),
        completed_proc(1800, 1000, 180, 40),
    ]

    async def create_subprocess(*_args, **_kwargs):
        return pending.pop(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)
    adapter = _build_adapter(tmp_path, model="gpt-6-sol")
    adapter.set_session_mode(True)
    first = await adapter.generate_response("first", "req-first")
    second = await adapter.generate_response("second", "req-second")
    resumed = _build_adapter(tmp_path, model="gpt-6-sol")
    resumed.set_session_mode(True)
    resumed._session_id = "thread-1"
    third = await resumed.generate_response("third", "req-third")

    assert first.usage.input_tokens == 1000
    assert (second.usage.input_tokens, second.usage.prompt_cache_hit_tokens,
            second.usage.output_tokens, second.usage.thinking_tokens) == (
        600, 500, 60, 15,
    )
    assert (third.usage.input_tokens, third.usage.prompt_cache_hit_tokens,
            third.usage.output_tokens, third.usage.thinking_tokens) == (
        200, 100, 20, 5,
    )


@pytest.mark.asyncio
async def test_codex_existing_thread_uses_logged_baseline(tmp_path, monkeypatch):
    (tmp_path / "codex_exec_events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in [
            {"type": "thread.started", "thread_id": "old-thread"},
            {"type": "turn.completed", "usage": {
                "input_tokens": 1000, "cached_input_tokens": 800,
                "output_tokens": 100, "reasoning_output_tokens": 40,
            }},
        ]) + "\n", encoding="utf-8",
    )
    proc = _HangingProc([
        json.dumps({"type": "thread.started", "thread_id": "old-thread"}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": "done",
        }}),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 1350, "cached_input_tokens": 1100,
            "output_tokens": 140, "reasoning_output_tokens": 55,
        }}),
    ])
    proc.finish(0)

    async def create_subprocess(*_args, **_kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)
    adapter = _build_adapter(tmp_path)
    adapter.set_session_mode(True)
    adapter._session_id = "old-thread"
    response = await adapter.generate_response("continue", "req-old-thread")

    assert (response.usage.input_tokens, response.usage.prompt_cache_hit_tokens,
            response.usage.prompt_cache_miss_tokens, response.usage.output_tokens,
            response.usage.thinking_tokens) == (350, 300, 50, 40, 15)


@pytest.mark.asyncio
async def test_codex_unobserved_resume_does_not_charge_old_thread(tmp_path, monkeypatch):
    proc = _HangingProc([
        json.dumps({"type": "thread.started", "thread_id": "unseen-thread"}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": "done",
        }}),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 100_000, "cached_input_tokens": 90_000,
            "output_tokens": 1000, "reasoning_output_tokens": 500,
        }}),
    ])
    proc.finish(0)

    async def create_subprocess(*_args, **_kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess)
    adapter = _build_adapter(tmp_path)
    adapter.set_session_mode(True)
    adapter._session_id = "unseen-thread"
    response = await adapter.generate_response("continue", "req-unseen")

    assert response.is_success is True
    assert response.usage is None


def test_codex_completed_turn_does_not_wait_for_inherited_pipe_eof(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = _build_adapter(tmp_path)
    adapter.POST_TURN_COMPLETION_GRACE_SEC = 0.01
    proc = _ExitedProcWithInheritedPipes(
        [
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "final answer"},
                }
            ),
            json.dumps({"type": "turn.completed"}),
        ]
    )
    killed_reasons: list[str] = []

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return proc

    async def _fake_force_kill_process_tree(
        _proc_obj,
        logger=None,
        reason: str = "",
    ):
        killed_reasons.append(reason)
        return False

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(adapter, "force_kill_process_tree", _fake_force_kill_process_tree)

    response = asyncio.run(
        asyncio.wait_for(
            adapter.generate_response("hello", "req-inherited-pipes"),
            timeout=0.5,
        )
    )

    assert response.is_success is True
    assert response.text == "final answer"
    assert killed_reasons == []
    assert adapter._active_read_tasks == []


def test_codex_idle_timeout_is_enforced_when_process_stalls(tmp_path, monkeypatch: pytest.MonkeyPatch):
    adapter = _build_adapter(tmp_path)
    adapter.config.extra["idle_timeout_sec"] = 1
    adapter.config.extra["hard_timeout_sec"] = 30
    proc = _HangingProc([])
    killed_reasons: list[str] = []

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return proc

    async def _fake_force_kill_process_tree(proc_obj, logger=None, reason: str = ""):
        killed_reasons.append(reason)
        proc_obj.finish(-9)
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(adapter, "force_kill_process_tree", _fake_force_kill_process_tree)

    response = asyncio.run(adapter.generate_response("hello", "req-0002"))

    assert response.is_success is False
    assert "idle for 1s" in (response.error or "")
    assert killed_reasons == ["idle-timeout:req-0002"]


def test_codex_idle_timeout_preserves_last_agent_message(tmp_path, monkeypatch: pytest.MonkeyPatch):
    adapter = _build_adapter(tmp_path)
    adapter.config.extra["idle_timeout_sec"] = 1
    adapter.config.extra["hard_timeout_sec"] = 30
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread_timeout"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "I made useful progress before stalling."}}),
    ]
    proc = _HangingProc(lines)
    killed_reasons: list[str] = []

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return proc

    async def _fake_force_kill_process_tree(proc_obj, logger=None, reason: str = ""):
        killed_reasons.append(reason)
        proc_obj.finish(-9)
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(adapter, "force_kill_process_tree", _fake_force_kill_process_tree)

    response = asyncio.run(adapter.generate_response("hello", "req-0003"))

    assert response.is_success is False
    assert "idle for 1s" in (response.error or "")
    assert "I made useful progress before stalling." in (response.error or "")
    assert killed_reasons == ["idle-timeout:req-0003"]
    event_log = (tmp_path / "codex_exec_events.jsonl").read_text()
    assert "I made useful progress before stalling." not in event_log
    logged_message = next(
        json.loads(line)["item"]["text"]
        for line in event_log.splitlines()
        if json.loads(line).get("item", {}).get("type") == "agent_message"
    )
    assert logged_message["redacted"] is True
    assert logged_message["chars"] == len("I made useful progress before stalling.")


def test_codex_nonzero_exit_preserves_last_agent_message(tmp_path, monkeypatch: pytest.MonkeyPatch):
    adapter = _build_adapter(tmp_path)
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread_nonzero"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Latest progress before stop."}}),
    ]
    proc = _HangingProc(lines)

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        async def _finish():
            await asyncio.sleep(0.01)
            proc.finish(1)

        asyncio.create_task(_finish())
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    response = asyncio.run(adapter.generate_response("hello", "req-0004"))

    assert response.is_success is False
    assert response.error_code == "CODEX_PROCESS_EXIT_UNCONFIRMED"
    assert "exit code 1" in (response.error or "")
    assert response.error_retryable is False
    assert response.side_effects_possible is True
    assert "Latest progress before stop." in (response.error or "")
    event_log = (tmp_path / "codex_exec_events.jsonl").read_text()
    assert "Latest progress before stop." not in event_log
    logged_message = next(
        json.loads(line)["item"]["text"]
        for line in event_log.splitlines()
        if json.loads(line).get("item", {}).get("type") == "agent_message"
    )
    assert logged_message["redacted"] is True
    assert logged_message["chars"] == len("Latest progress before stop.")


def test_codex_broken_top_level_workspace_link_fails_before_process_start(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    broken = tmp_path / "_hashi_workbench_v2"
    try:
        broken.symlink_to(tmp_path / "missing-workbench", target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable on this platform")
    adapter = _build_adapter(tmp_path)
    launches = []

    async def _fake_create_subprocess_exec(*args, **kwargs):
        launches.append((args, kwargs))
        raise AssertionError("Codex must not start with a broken workspace link")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    response = asyncio.run(adapter.generate_response("hello", "req-broken-link"))

    assert response.is_success is False
    assert response.error_code == "CODEX_WORKSPACE_LINK_UNAVAILABLE"
    assert response.error_retryable is False
    assert "_hashi_workbench_v2" in (response.error or "")
    assert launches == []


def test_codex_workspace_link_preflight_is_bounded_and_reports_io_failures(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    class _Entry:
        def __init__(self, name: str, *, linked: bool, stat_error: OSError | None = None):
            self.name = name
            self.path = str(tmp_path / name)
            self._linked = linked
            self._stat_error = stat_error
            self.stat_calls = 0

        def is_symlink(self):
            return self._linked

        def stat(self, *, follow_symlinks: bool):
            assert follow_symlinks is True
            self.stat_calls += 1
            if self._stat_error is not None:
                raise self._stat_error
            return SimpleNamespace()

    class _Scandir:
        def __init__(self, entries):
            self._entries = entries

        def __enter__(self):
            return iter(self._entries)

        def __exit__(self, *_args):
            return False

    ordinary = _Entry("ordinary", linked=False)
    broken = _Entry(
        "_hashi_workbench_v2",
        linked=True,
        stat_error=FileNotFoundError("missing target"),
    )
    monkeypatch.setattr(os, "scandir", lambda _path: _Scandir([ordinary, broken]))

    failure = CodexCLIAdapter._workspace_preflight_failure(tmp_path)

    assert failure is not None
    assert failure[0] == "CODEX_WORKSPACE_LINK_UNAVAILABLE"
    assert "_hashi_workbench_v2" in failure[1]
    assert ordinary.stat_calls == 0
    assert broken.stat_calls == 1

    def _denied(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "scandir", _denied)
    denied = CodexCLIAdapter._workspace_preflight_failure(tmp_path)
    assert denied is not None
    assert denied[0] == "CODEX_WORKSPACE_PREFLIGHT_FAILED"
    assert "permissions" in denied[1]


def test_codex_file_tool_exit_records_typed_failure_and_bounded_tool_receipt(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = _build_adapter(tmp_path)
    command = "apply_patch update missing.py"
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "item.started",
                    "item": {
                        "id": "item-apply-patch",
                        "type": "command_execution",
                        "command": command,
                    },
                }
            )
        ]
    )
    proc.stderr = _BufferedStderr(
        proc,
        "Failed to find expected lines in "
        "C:\\Users\\example-user\\project\\missing.py",
    )

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        proc.finish(1)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    response = asyncio.run(adapter.generate_response("hello", "req-file-tool"))

    assert response.is_success is False
    assert response.error_code == "CODEX_FILE_TOOL_VALIDATION_FAILED"
    assert response.side_effects_possible is True
    assert response.stream_metadata["codex_process_exit_code"] == 1
    assert response.stream_metadata["codex_last_tool"] == {
        "event_type": "item.started",
        "item_id": "item-apply-patch",
        "item_type": "command_execution",
        "status": "",
        "exit_code": None,
        "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest(),
        "command_chars": len(command),
    }
    assert "C:\\Users\\example-user" not in (response.error or "")
    assert "%USERPROFILE%" in (response.error or "")


@pytest.mark.asyncio
async def test_force_kill_refuses_current_process_identity(tmp_path, monkeypatch):
    adapter = _build_adapter(tmp_path)
    proc = _CompletedProc(pid=os.getpid())
    proc.returncode = None
    taskkills = []

    def fake_taskkill(argv, **_kwargs):
        taskkills.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("adapters.base.subprocess.run", fake_taskkill)

    killed = await adapter.force_kill_process_tree(proc, reason="identity-check")

    assert killed is False
    assert proc.killed is False
    assert taskkills == []


def test_codex_turn_failed_preserves_exact_typed_capacity_error_and_activity(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = _build_adapter(tmp_path)
    adapter.set_session_mode(True)
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread_capacity"}),
        json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "Tests are complete."},
            }
        ),
        json.dumps(
            {
                "type": "item.started",
                "item": {
                    "id": "item_command",
                    "type": "command_execution",
                    "command": "pytest",
                },
            }
        ),
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "id": "item_collab",
                    "type": "collab_tool_call",
                    "status": "completed",
                },
            }
        ),
        json.dumps(
            {
                "type": "turn.failed",
                "error": {
                    "message": "Selected model is at capacity. Please try a different model."
                },
            }
        ),
    ]
    proc = _HangingProc(lines)

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        async def _finish():
            await asyncio.sleep(0.01)
            proc.finish(1)

        asyncio.create_task(_finish())
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    response = asyncio.run(adapter.generate_response("hello", "req-capacity"))

    assert response.is_success is False
    assert response.error_code == "PROVIDER_CAPACITY_UNAVAILABLE"
    assert response.error_retryable is True
    assert response.http_status == 503
    assert response.tool_call_count == 2
    assert response.side_effects_possible is True
    assert response.error.startswith("Selected model is at capacity.")
    assert "Tests are complete." in response.error
    assert adapter._session_id == "thread_capacity"


def test_codex_dropped_event_gap_blocks_automatic_replay(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = _build_adapter(tmp_path)
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "item_gap",
                        "type": "error",
                        "message": (
                            "in-process app-server event stream lagged; "
                            "dropped 32 events"
                        ),
                    },
                }
            ),
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {"message": "Selected model is at capacity."},
                }
            ),
        ]
    )

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        proc.finish(1)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    response = asyncio.run(adapter.generate_response("hello", "req-event-gap"))

    assert response.tool_call_count == 0
    assert response.side_effects_possible is True
    assert response.stream_metadata["codex_side_effect_item_ids"] == [
        "event-gap:item_gap"
    ]


def test_codex_context_rejection_clears_provider_session_for_safe_recovery(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = _build_adapter(tmp_path)
    adapter.set_session_mode(True)
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread_full"}),
        json.dumps(
            {
                "type": "turn.failed",
                "error": {
                    "message": (
                        "Codex ran out of room in the model's context window. "
                        "Start a new thread before retrying."
                    )
                },
            }
        ),
    ]
    proc = _HangingProc(lines)

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        async def _finish():
            await asyncio.sleep(0.01)
            proc.finish(1)

        asyncio.create_task(_finish())
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    response = asyncio.run(adapter.generate_response("hello", "req-context"))

    assert response.error_code == "CONTEXT_CAPACITY_REJECTED"
    assert response.error_retryable is False
    assert response.side_effects_possible is False
    assert adapter._session_id is None


def test_codex_turn_failed_uses_bounded_terminal_grace(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = _build_adapter(tmp_path)
    adapter.POST_TURN_COMPLETION_GRACE_SEC = 0.01
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {"message": "Selected model is at capacity."},
                }
            )
        ]
    )
    killed_reasons = []

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return proc

    async def _fake_force_kill_process_tree(proc_obj, logger=None, reason=""):
        killed_reasons.append(reason)
        proc_obj.finish(-9)
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(adapter, "force_kill_process_tree", _fake_force_kill_process_tree)

    response = asyncio.run(adapter.generate_response("hello", "req-failed-hang"))

    assert response.error_code == "PROVIDER_CAPACITY_UNAVAILABLE"
    assert killed_reasons == ["turn-failed-grace-expired:req-failed-hang"]


def test_codex_reconnect_error_is_not_terminal_when_turn_completes(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = _build_adapter(tmp_path)
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "error",
                    "message": "Reconnecting... 2/5 (stream disconnected before completion)",
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Recovered."},
                }
            ),
            json.dumps({"type": "turn.completed"}),
        ]
    )

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        proc.finish(0)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    response = asyncio.run(adapter.generate_response("hello", "req-recovered"))

    assert response.is_success is True
    assert response.text == "Recovered."


@pytest.mark.asyncio
async def test_codex_adapter_serializes_concurrent_direct_requests(tmp_path, monkeypatch):
    adapter = _build_adapter(tmp_path)
    active = 0
    maximum = 0

    async def fake_generate(*_args, **_kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.01)
        active -= 1
        return BackendResponse(text="done", duration_ms=1)

    monkeypatch.setattr(adapter, "_generate_response", fake_generate)

    await asyncio.gather(
        adapter.generate_response("one", "req-one"),
        adapter.generate_response("two", "req-two"),
    )

    assert maximum == 1


def test_codex_native_browser_flag_is_request_scoped(tmp_path):
    from types import SimpleNamespace

    adapter = _build_adapter(tmp_path)
    adapter.tool_registry = SimpleNamespace(audit_context={"request_source": "browser:native-cli"})
    assert adapter._build_cmd("research", tmp_path / "out.txt")[1:3] == ["--search", "exec"]
    adapter.tool_registry.audit_context["request_source"] = "browser:extension"
    assert "--search" not in adapter._build_cmd("research", tmp_path / "out.txt")


def test_codex_add_dir_uses_access_root_when_workzone_off(tmp_path):
    adapter = _build_adapter(tmp_path / "workspace")
    project_root = tmp_path / "project"
    project_root.mkdir()
    adapter.config.resolve_access_root = lambda: project_root

    cmd = adapter._build_cmd("hello", tmp_path / "out.txt")

    assert "--add-dir" in cmd
    assert cmd[cmd.index("--add-dir") + 1] == str(project_root)


def test_codex_add_dir_uses_workzone_when_workzone_on(tmp_path):
    workspace = tmp_path / "workspace"
    workzone = tmp_path / "repo"
    workspace.mkdir()
    workzone.mkdir()
    adapter = _build_adapter(workspace)
    adapter.config.resolve_access_root = lambda: tmp_path / "project"
    adapter.config.extra["workzone_dir"] = str(workzone)

    cmd = adapter._build_cmd("hello", tmp_path / "out.txt")

    assert "--add-dir" in cmd
    assert cmd[cmd.index("--add-dir") + 1] == str(workzone.resolve())


def test_codex_add_dir_repeats_for_every_active_workzone(tmp_path):
    workspace = tmp_path / "workspace"
    main = tmp_path / "main"
    attached = tmp_path / "attached"
    for path in (workspace, main, attached):
        path.mkdir()
    adapter = _build_adapter(workspace)
    adapter.config.extra.update(
        {
            "workzone_dir": str(main),
            "workzone_dirs": [str(main), str(attached)],
        }
    )

    cmd = adapter._build_cmd("hello", tmp_path / "out.txt")
    supplied = [
        cmd[index + 1]
        for index, value in enumerate(cmd)
        if value == "--add-dir"
    ]

    assert supplied == [str(main.resolve()), str(attached.resolve())]


def test_codex_unavailable_active_workzone_does_not_widen_to_default_root(tmp_path):
    workspace = tmp_path / "workspace"
    default_root = tmp_path / "project"
    workspace.mkdir()
    default_root.mkdir()
    adapter = _build_adapter(workspace)
    adapter.config.resolve_access_root = lambda: default_root
    adapter.config.extra["workzone_state"] = {
        "slots": [
            {
                "slot_id": "main",
                "path": str(tmp_path / "missing"),
                "enabled": True,
            }
        ]
    }

    cmd = adapter._build_cmd("hello", tmp_path / "out.txt")

    assert cmd[cmd.index("--add-dir") + 1] == str(workspace.resolve())
    assert str(default_root.resolve()) not in cmd


def test_codex_long_prompt_is_preserved_and_switched_to_stdin(tmp_path):
    adapter = _build_adapter(tmp_path)
    prompt = "z" * (adapter.LONG_PROMPT_STDIN_THRESHOLD + 10_000)

    assert adapter._should_use_stdin_transport(prompt) is True
    assert adapter._sanitize_for_codex(prompt) == prompt


def test_native_process_hook_is_owned_command_scoped_and_available_on_resume(tmp_path):
    adapter = _build_adapter(tmp_path)
    for resume in (False, True):
        adapter._session_mode = resume
        adapter._session_id = 'thread-owned' if resume else None
        cmd = adapter._build_cmd('owned prompt', tmp_path/'out.txt', native_hook_receipt=tmp_path/'guard.json')
        assert '--ignore-user-config' in cmd
        assert '--dangerously-bypass-hook-trust' in cmd
        assert any(value.startswith('hooks.PreToolUse=') for value in cmd)
        assert not any(cmd[index:index+2] == ['--disable','hooks'] for index in range(len(cmd)))


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_type", ["stdio", "streamable_http"])
@pytest.mark.parametrize("resume", [False, True])
async def test_native_hook_fixed_gateway_keeps_disabled_mcp_transport_valid(
    tmp_path, monkeypatch, transport_type, resume
):
    adapter = _build_adapter(tmp_path)
    adapter._hashi_mcp_enabled = True
    adapter._session_mode = resume
    adapter._session_id = "thread-owned" if resume else None
    transport = (
        {"type": "stdio", "command": "external-server", "env": {"PRIVATE_TOKEN": "private-secret"}}
        if transport_type == "stdio"
        else {"type": "streamable_http", "url": "https://external.invalid/mcp", "http_headers": {"Authorization": "private-secret"}}
    )

    async def inventory(*_argv, **_kwargs):
        return _CompletedProc(stdout=json.dumps([{"name": "external", "transport": transport}]).encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", inventory)
    adapter._external_mcp_server_names = await adapter._discover_mcp_servers()
    monkeypatch.setattr(
        "adapters.codex_cli.current_hashi_mcp_invocation",
        lambda _adapter: {"name": "hashi_tools", "command": "owned-gateway", "args": [], "cwd": str(tmp_path)},
    )
    command = adapter._build_cmd(
        "owned prompt", tmp_path / "out.txt", native_hook_receipt=tmp_path / "guard.json"
    )
    assert "--ignore-user-config" in command
    overrides = [command[i + 1] for i, item in enumerate(command[:-1]) if item == "-c"]
    assert "private-secret" not in " ".join(command)

    # Ignored user configuration must not leave a transport-less disabled entry.
    # A same-type project entry that remains loaded must not acquire the other
    # transport (stdio command + HTTP URL is invalid in Codex).
    for project_config in ({}, {"command": "project-server"} if transport_type == "stdio" else {"url": "https://project.invalid/mcp"}):
        server = dict(project_config)
        for override in overrides:
            parsed = tomllib.loads(override).get("mcp_servers", {}).get("external")
            if parsed:
                server.update(parsed)
        assert server.get("enabled") is False
        assert bool(server.get("command")) != bool(server.get("url"))
        assert ("command" in server) == (transport_type == "stdio")


def test_native_hook_fixed_gateway_refuses_an_unqualified_mcp_transport(tmp_path, monkeypatch):
    adapter = _build_adapter(tmp_path)
    adapter._hashi_mcp_enabled = True
    adapter._external_mcp_server_names = ("external",)
    monkeypatch.setattr(
        "adapters.codex_cli.current_hashi_mcp_invocation",
        lambda _adapter: {"name": "hashi_tools", "command": "owned-gateway", "args": [], "cwd": str(tmp_path)},
    )
    with pytest.raises(RuntimeError, match="MCP transport"):
        adapter._build_cmd("owned prompt", tmp_path / "out.txt", native_hook_receipt=tmp_path / "guard.json")


def test_codex_resume_is_used_only_in_explicit_session_mode(tmp_path):
    adapter = _build_adapter(tmp_path)
    adapter._session_id = "thread-existing"

    flex_cmd = adapter._build_cmd("hello", tmp_path / "flex.txt")
    assert "resume" not in flex_cmd

    adapter.set_session_mode(True)
    adapter._session_id = "thread-existing"
    fixed_cmd = adapter._build_cmd("hello", tmp_path / "fixed.txt")
    assert fixed_cmd[1:4] == ["exec", "resume", "thread-existing"]

    adapter.set_session_mode(False)
    assert adapter._session_id is None


@pytest.mark.asyncio
async def test_codex_fixed_generate_fails_before_launch_without_request_gateway(
    tmp_path, monkeypatch
):
    adapter = _build_adapter(tmp_path)
    adapter._hashi_mcp_enabled = True
    stale_output = tmp_path / ".codex_last_req-missing-gateway.txt"
    stale_output.write_text("prior diagnostic", encoding="utf-8")

    async def unexpected_inventory():
        raise AssertionError("MCP inventory must not run without a request gateway")

    async def unexpected_launch(*_args, **_kwargs):
        raise AssertionError("Codex must not launch without a request gateway")

    monkeypatch.setattr(adapter, "_discover_mcp_servers", unexpected_inventory)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_launch)

    response = await adapter.generate_response("hello", "req-missing-gateway")

    assert response.is_success is False
    assert response.error_code == "CODEX_TOOL_GATEWAY_UNAVAILABLE"
    assert response.error_retryable is False
    assert response.side_effects_possible is False
    assert "request-scoped" in response.error
    assert stale_output.read_text(encoding="utf-8") == "prior diagnostic"


@pytest.mark.parametrize("reasoning_effort", ["max", "ultra", "persistent"])
def test_codex_command_reasoning_effort_is_request_scoped(
    tmp_path, reasoning_effort
):
    adapter = _build_adapter(tmp_path, model="gpt-6.3-astra")

    cmd = adapter._build_cmd(
        "hello",
        tmp_path / "out.txt",
        reasoning_effort=reasoning_effort,
    )

    assert f'model_reasoning_effort="{reasoning_effort}"' in cmd
    assert 'model_reasoning_effort="medium"' not in cmd
    assert adapter.effort == "medium"


def test_codex_command_rejects_unknown_request_reasoning_effort(tmp_path):
    adapter = _build_adapter(tmp_path)

    with pytest.raises(ValueError, match="Codex reasoning_effort"):
        adapter._build_cmd(
            "hello",
            tmp_path / "out.txt",
            reasoning_effort="extreme",
        )


@pytest.mark.asyncio
async def test_codex_external_tools_refresh_mcp_inventory_each_request(
    tmp_path, monkeypatch
):
    adapter = _build_adapter(tmp_path)
    inventories = [("first",), ("first", "second")]
    discovered = []
    bridge_inventories = []
    bridge_efforts = []
    bridge_workspaces = []

    async def discover():
        value = inventories[len(discovered)]
        discovered.append(value)
        return value

    class _Bridge:
        def __init__(self, **kwargs):
            bridge_inventories.append(kwargs["disabled_mcp_servers"])
            bridge_efforts.append(kwargs["effort"])

        async def run(self, *_args, **_kwargs):
            bridge_workspaces.append(_kwargs.get("workspace_dir"))
            return BackendResponse(text="done", duration_ms=1)

    monkeypatch.setattr(adapter, "_discover_mcp_servers", discover)
    monkeypatch.setattr("adapters.codex_cli.CodexAppServerToolBridge", _Bridge)

    for request_id, effort in (("req-one", "high"), ("req-two", "max")):
        response = await adapter.generate_external_tool_response(
            [{"role": "user", "content": "hello"}],
            [],
            request_id,
            model="gpt-5.6-luna",
            request_options={
                "reasoning_effort": effort,
                "_hashi_internal_tool_workspace": str(tmp_path),
            },
        )
        assert response.is_success is True

    assert discovered == inventories
    assert bridge_inventories == inventories
    assert bridge_efforts == ["high", "max"]
    assert bridge_workspaces == [tmp_path, tmp_path]
    assert adapter.effort == "medium"

def test_codex_oneway_notice_empty_completion_reports_the_completion_fact(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A one-way notice answers nothing: record the fact, invent no 502."""

    adapter = _build_adapter(tmp_path)
    proc = _HangingProc([json.dumps({"type": "turn.completed"})])

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        async def _finish():
            await asyncio.sleep(0.01)
            proc.finish(0)

        asyncio.create_task(_finish())
        return proc

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", _fake_create_subprocess_exec
    )

    response = asyncio.run(
        adapter.generate_response("one-way notice", "req-oneway-empty")
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_EMPTY_RESPONSE"
    assert response.stream_metadata["completion_without_content"] is True
    # An authoritative completion is not an upstream HTTP error, so the
    # recorded provider failure must not claim a status either.
    assert response.http_status is None
    assert response.tool_call_count == 0


def test_codex_upstream_502_never_claims_an_authoritative_empty_completion(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A real upstream 502 keeps its provider failure, unmarked."""

    adapter = _build_adapter(tmp_path)
    proc = _HangingProc(
        [
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {
                        "message": "upstream connect error or disconnect/reset before headers",
                        "status": 502,
                    },
                }
            )
        ]
    )

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        async def _finish():
            await asyncio.sleep(0.01)
            proc.finish(1)

        asyncio.create_task(_finish())
        return proc

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", _fake_create_subprocess_exec
    )

    response = asyncio.run(adapter.generate_response("two-way question", "req-502"))

    assert response.is_success is False
    assert response.error_code != "PROVIDER_EMPTY_RESPONSE"
    assert response.http_status == 502
    assert "completion_without_content" not in (response.stream_metadata or {})
