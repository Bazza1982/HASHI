import asyncio
import base64
import hashlib
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from adapters import deepseek_api
from adapters.deepseek_api import DeepSeekAdapter
from adapters.her_v2_provider import _EvidenceRecordingToolRegistry
from adapters.deepseek_tool_protocol import (
    DeepSeekToolMarkupStreamGate,
    inspect_deepseek_text_tool_calls,
)
from adapters.openrouter_api import (
    _APIResult,
    _backend_failure_response,
    _provider_http_failure_diagnostics,
    _tool_call_forensic_details,
    _verified_read_effect_fact,
)
from adapters.stream_events import (
    KIND_COMMENTARY,
    KIND_SHELL_EXEC,
    KIND_TEXT_DELTA,
    KIND_THINKING,
    KIND_TOOL_END,
    StreamEvent,
)
from orchestrator.enterprise import IdentityService, PolicyEvaluator
from orchestrator.her_v2.models import Effort, Stage, StageRequest
from orchestrator.multimodal_contract import (
    MultimodalContractError,
    canonical_request_content,
)
from tools.registry import ToolRegistry, ToolResult


class _DummyToolRegistry:
    max_loops = 2

    def __init__(self):
        self.calls = []
        self.policy_denials = []

    def get_tool_definitions(self, tiers=None):
        if tiers == []:
            return []
        return [
            {
                "type": "function",
                "function": {
                    "name": "file_list",
                    "description": "List files.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            }
        ]

    async def execute(self, tool_name, arguments, tool_call_id=""):
        self.calls.append((tool_name, arguments, tool_call_id))
        return ToolResult(tool_call_id=tool_call_id, output="tool output")

    async def record_policy_denial(
        self,
        tool_name,
        arguments,
        tool_call_id,
        *,
        output,
        decision,
    ):
        self.policy_denials.append(
            (tool_name, arguments, tool_call_id, decision)
        )
        return ToolResult(
            tool_call_id=tool_call_id,
            output=output,
            is_error=True,
            details={"control_disposition": decision},
        )


def _adapter(tmp_path, *, global_config=None, model="deepseek-v4-pro"):
    cfg = SimpleNamespace(
        name="ying",
        engine="deepseek-api",
        model=model,
        workspace_dir=tmp_path,
        system_md=None,
        extra={},
    )
    adapter = DeepSeekAdapter(cfg, global_config or SimpleNamespace(), api_key="test-key")
    adapter.tool_registry = _DummyToolRegistry()
    return adapter


@pytest.mark.asyncio
async def test_deepseek_rejects_terminal_response_while_run_question_is_pending(
    tmp_path,
):
    adapter = _adapter(tmp_path)

    class QuestionGuardRegistry(_DummyToolRegistry):
        def __init__(self):
            super().__init__()
            self.waits = 0

        async def wait_before_terminal_response(self):
            self.waits += 1
            if self.waits > 1:
                return None
            return {
                "type": "hashi.run_question.resolution",
                "questions": [
                    {
                        "question_id": "que-1",
                        "state": "consumed",
                        "answer": {
                            "option_id": "yes",
                            "text": "",
                            "author": "authenticated_user",
                            "grants_permissions": False,
                        },
                    }
                ],
            }

    registry = QuestionGuardRegistry()
    adapter.tool_registry = registry
    adapter._call_api_once = AsyncMock(
        side_effect=[
            _APIResult("premature", None, "stop", 10, 2),
            _APIResult("answered result", None, "stop", 10, 2),
        ]
    )

    response = await adapter.generate_response("Choose first", "request-question")

    assert response.is_success is True
    assert response.text == "answered result"
    assert registry.waits == 2
    assert adapter._call_api_once.call_count == 2
    second_payload = adapter._call_api_once.call_args_list[1].args[0]
    resolution_messages = [
        message
        for message in second_payload["messages"]
        if "HASHI_RUN_QUESTION_RESOLUTION" in str(message.get("content") or "")
    ]
    assert len(resolution_messages) == 1
    assert resolution_messages[0]["role"] == "user"
    assert "authenticated_user" in resolution_messages[0]["content"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("receipt_completed", False),
        ("receipt_status", "failed"),
        ("kind", "write"),
        ("tool_name", "other_tool"),
        ("evidence_ref", "tool:other:sha256:" + "a" * 64),
        ("revision", "sha256:not-a-digest"),
        ("invocation_tool_name", "shell"),
        ("invocation_tool_name", "verification_run"),
        ("result_tool_call_id", "different-call"),
    ],
)
def test_verified_read_effect_requires_every_typed_receipt_field(field, value):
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
    invocation_tool_name = "file_read"
    result_tool_call_id = "call-read"
    if field == "invocation_tool_name":
        invocation_tool_name = value
        details["effect_receipt"]["tool_name"] = value
    elif field == "result_tool_call_id":
        result_tool_call_id = value
    elif field in {"receipt_completed", "receipt_status"}:
        details[field] = value
    else:
        details["effect_receipt"][field] = value

    fact = _verified_read_effect_fact(
        tool_name=invocation_tool_name,
        tool_call_id="call-read",
        result=ToolResult(
            tool_call_id=result_tool_call_id,
            output="observed",
            details=details,
        ),
    )

    assert fact["executed"] is True
    assert fact["verified_read"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    ["deepseek-flash", "deepseek-v4-flash-vision-exp"],
)
async def test_deepseek_vision_model_receives_native_image_content(tmp_path, model):
    image = tmp_path / "vision.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nvision")
    payload = image.read_bytes()
    content = canonical_request_content(
        [
            {"type": "text", "item_index": 1, "text": "Inspect it."},
            {
                "type": "media",
                "item_index": 2,
                "attachment_id": "attachment-vision",
                "modality": "image",
                "kind": "photo",
                "mime_type": "image/png",
                "filename": image.name,
                "caption": "",
                "local_ref": str(image),
                "size_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "transport": {"message_id": 2},
            },
        ]
    )
    adapter = _adapter(tmp_path, model=model)
    adapter._call_api_once = AsyncMock(
        return_value=_APIResult("seen", None, "stop", 10, 2)
    )

    response = await adapter.generate_response(
        "Inspect it.", "request-deepseek-vision", request_content=content
    )

    assert response.is_success is True
    outbound = adapter._call_api_once.call_args.args[0]
    user_content = outbound["messages"][1]["content"]
    assert [part["type"] for part in user_content] == ["text", "image_url"]
    assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    tool_names = {
        item["function"]["name"] for item in outbound.get("tools", [])
    }
    assert tool_names.isdisjoint({"media_read", "vision_inspect"})


@pytest.mark.asyncio
async def test_deepseek_receives_recent_live_frames_as_labeled_structured_images(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter._call_api_once = AsyncMock(
        return_value=_APIResult("seen", None, "stop", 10, 2)
    )
    frames = (
        {
            "data_url": "data:image/jpeg;base64,/9j/wAAICAAQABD/2Q==",
            "frame_sequence": 4,
            "captured_at": "2026-10-17T06:20:00+11:00",
        },
        {
            "data_url": "data:image/jpeg;base64,/9j/wAAICAAQABD/2Q==",
            "frame_sequence": 9,
            "captured_at": "2026-10-17T06:20:05+11:00",
        },
    )

    response = await adapter.generate_response(
        "What am I holding?", "request-live-vision", transient_images=frames
    )

    assert response.is_success is True
    outbound = adapter._call_api_once.call_args.args[0]
    user_content = outbound["messages"][1]["content"]
    assert [part["type"] for part in user_content] == [
        "text",
        "text",
        "image_url",
        "text",
        "image_url",
    ]
    assert "recent live camera frame 1/2" in user_content[1]["text"].lower()
    assert user_content[-1]["image_url"]["url"].startswith(
        "data:image/jpeg;base64,"
    )


def _init_org(tmp_path, org_id: str = "ORG-001") -> None:
    identity = IdentityService.from_path(tmp_path / "state" / "enterprise.sqlite")
    identity.create_organization(org_id=org_id, name="Acme")


def _enterprise_global_config(tmp_path):
    return SimpleNamespace(
        deployment_profile="enterprise",
        organization_id="ORG-001",
        bridge_home=tmp_path,
    )


def test_deepseek_reasoning_helper_supports_old_api_result_shape():
    class OldAPIResult:
        def __init__(self, text, tool_calls, finish_reason):
            self.text = text
            self.tool_calls = tool_calls
            self.finish_reason = finish_reason

    result = deepseek_api._with_reasoning_content(
        OldAPIResult(text="", tool_calls=[], finish_reason="tool_calls"),
        "legacy-safe reasoning",
    )

    assert result.reasoning_content == "legacy-safe reasoning"


def test_deepseek_cache_helper_supports_old_api_result_shape():
    class OldAPIResult:
        pass

    result = deepseek_api._with_deepseek_cache_usage(
        OldAPIResult(),
        {
            "prompt_cache_hit_tokens": 123,
            "prompt_cache_miss_tokens": "45",
        },
    )

    assert result.prompt_cache_hit_tokens == 123
    assert result.prompt_cache_miss_tokens == 45


@pytest.mark.asyncio
async def test_deepseek_non_stream_captures_prompt_cache_usage(tmp_path):
    adapter = _adapter(tmp_path)

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {"content": "done"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 7,
                    "prompt_cache_hit_tokens": 80,
                    "prompt_cache_miss_tokens": 20,
                },
            }

    adapter.client = SimpleNamespace(post=AsyncMock(return_value=_Response()))

    result = await adapter._call_api_once({}, {}, None)

    assert result.prompt_tokens == 100
    assert result.prompt_cache_hit_tokens == 80
    assert result.prompt_cache_miss_tokens == 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice_fields", "expected_source"),
    [({}, "missing"), ({"finish_reason": None}, "provider_null")],
)
async def test_deepseek_non_stream_preserves_missing_finish_reason(
    tmp_path,
    choice_fields,
    expected_source,
):
    adapter = _adapter(tmp_path)

    class _Response:
        headers = {"x-request-id": "wire-response-1"}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "id": "completion-1",
                "choices": [
                    {
                        "message": {"content": "possibly complete"},
                        **choice_fields,
                    }
                ],
            }

    adapter.client = SimpleNamespace(post=AsyncMock(return_value=_Response()))

    result = await adapter._call_api_once({}, {}, None)

    assert result.finish_reason is None
    assert result.raw_finish_reason is None
    assert result.finish_reason_present is ("finish_reason" in choice_fields)
    assert result.finish_reason_source == expected_source
    assert result.provider_response_id == "completion-1"
    assert result.transport_complete is True


@pytest.mark.asyncio
async def test_deepseek_stream_done_does_not_fabricate_missing_finish_reason(tmp_path):
    adapter = _adapter(tmp_path)

    class _StreamResponse:
        headers = {"x-request-id": "wire-stream-1"}

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"id":"completion-stream-1","choices":[{"delta":{"content":"done"}}]}'
            yield "data: [DONE]"

    class _StreamContext:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())

    result = await adapter._stream_api_once({}, {}, None)

    assert result.text == "done"
    assert result.finish_reason is None
    assert result.finish_reason_present is False
    assert result.finish_reason_source == "missing"
    assert result.transport_complete is True
    assert result.stream_done is True
    assert result.stream_eof is False


@pytest.mark.asyncio
async def test_her_v2_stream_guard_ignores_heartbeats_and_returns_typed_timeout(
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter.set_her_v2_stream_inactivity_timeout(0.02)
    stream_calls = 0

    class _StreamResponse:
        headers = {"x-request-id": "wire-silent-1"}

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            while True:
                await asyncio.sleep(0.005)
                yield ": keep-alive"

    class _StreamContext:
        async def __aenter__(self):
            nonlocal stream_calls
            stream_calls += 1
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())

    async def capture(_event):
        return None

    response = await asyncio.wait_for(
        adapter.generate_response(
            "answer",
            "req-silent-stream",
            on_stream_event=capture,
        ),
        timeout=1.0,
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_RESPONSE_START_TIMEOUT"
    assert response.error_retryable is True
    assert response.stream_metadata["provider_transport_retry_count"] == 0
    assert response.stream_metadata["provider_stream_inactivity"] == {
        "timeout_s": 0.02,
        "meaningful_response_started": False,
        "clock_scope": "provider_stream_read_wait_only",
    }
    assert stream_calls == 1


@pytest.mark.asyncio
async def test_her_v2_stream_guard_resets_on_meaningful_output_not_total_duration(
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    # Keep a generous scheduler margin on Windows while still making the
    # aggregate stream duration exceed one inactivity window.
    adapter.set_her_v2_stream_inactivity_timeout(0.25)

    class _StreamResponse:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            await asyncio.sleep(0.15)
            yield 'data: {"choices":[{"delta":{"content":"a"}}]}'
            await asyncio.sleep(0.15)
            yield 'data: {"choices":[{"delta":{"content":"b"},"finish_reason":"stop"}]}'
            await asyncio.sleep(0.15)
            yield "data: [DONE]"

    class _StreamContext:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())

    result = await asyncio.wait_for(
        adapter._stream_api_once({}, {}, None),
        timeout=2.0,
    )

    assert result.text == "ab"
    assert result.finish_reason == "stop"
    assert result.stream_done is True


@pytest.mark.asyncio
async def test_her_v2_stream_guard_distinguishes_idle_after_output(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter.set_her_v2_stream_inactivity_timeout(0.02)

    class _StreamResponse:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"partial"}}]}'
            while True:
                await asyncio.sleep(0.005)
                yield ": keep-alive"

    class _StreamContext:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())

    async def capture(_event):
        return None

    response = await asyncio.wait_for(
        adapter.generate_response(
            "answer",
            "req-idle-stream",
            on_stream_event=capture,
        ),
        timeout=1.0,
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_STREAM_IDLE_TIMEOUT"
    assert response.stream_metadata["provider_activity_observed"] is True
    assert response.stream_metadata["provider_stream_inactivity"][
        "meaningful_response_started"
    ] is True


@pytest.mark.asyncio
async def test_her_v2_stream_guard_does_not_count_foreground_tool_execution(
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter.set_her_v2_stream_inactivity_timeout(0.02)
    stream_number = 0

    class _StreamResponse:
        def __init__(self, lines):
            self.lines = lines

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            for line in self.lines:
                yield line

    class _StreamContext:
        def __init__(self, lines):
            self.lines = lines

        async def __aenter__(self):
            return _StreamResponse(self.lines)

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    first_call = [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        '"id":"call-slow","type":"function","function":{"name":'
        '"file_list","arguments":"{\\"path\\":\\"/tmp\\"}"}}]},'
        '"finish_reason":"tool_calls"}]}',
        "data: [DONE]",
    ]
    second_call = [
        'data: {"choices":[{"delta":{"content":"finished"},'
        '"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]

    def stream(*_args, **_kwargs):
        nonlocal stream_number
        stream_number += 1
        return _StreamContext(first_call if stream_number == 1 else second_call)

    adapter.client = SimpleNamespace(stream=stream)
    original_execute = adapter.tool_registry.execute

    async def slow_execute(*args, **kwargs):
        await asyncio.sleep(0.04)
        return await original_execute(*args, **kwargs)

    adapter.tool_registry.execute = slow_execute

    async def capture(_event):
        return None

    response = await asyncio.wait_for(
        adapter.generate_response(
            "inspect",
            "req-slow-tool",
            on_stream_event=capture,
        ),
        timeout=1.0,
    )

    assert response.is_success is True
    assert response.text == "finished"
    assert response.tool_call_count == 1
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/tmp"}, "call-slow")
    ]


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (400, "PROVIDER_BAD_REQUEST", False),
        (401, "PROVIDER_AUTHENTICATION_FAILED", False),
        (403, "PROVIDER_PERMISSION_DENIED", False),
        (408, "PROVIDER_REQUEST_TIMEOUT", True),
        (429, "PROVIDER_RATE_LIMITED", True),
        (500, "PROVIDER_SERVER_ERROR", True),
        (503, "PROVIDER_SERVER_ERROR", True),
    ],
)
def test_openai_compatible_http_failures_are_typed(status, code, retryable):
    request = httpx.Request("POST", "https://provider.invalid/v1/chat")
    response = httpx.Response(
        status,
        request=request,
        headers={"x-request-id": "provider-123", "retry-after": "2"},
    )
    error = httpx.HTTPStatusError(
        f"HTTP {status}", request=request, response=response
    )

    result = _backend_failure_response(error, duration_ms=12.5)

    assert result.is_success is False
    assert result.error_code == code
    assert result.error_retryable is retryable
    assert result.http_status == status
    assert result.provider_request_id == "provider-123"
    assert result.retry_after_s == 2.0


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (
            503,
            {"error": {"message": "Selected model is at capacity."}},
        ),
        (
            503,
            {"error": {"code": "model_at_capacity", "message": "busy"}},
        ),
        (
            529,
            {"error": {"type": "overloaded_error", "message": "overloaded"}},
        ),
    ],
)
def test_openai_compatible_capacity_failures_share_the_typed_recovery_code(
    status,
    payload,
):
    request = httpx.Request("POST", "https://provider.invalid/v1/chat")
    response = httpx.Response(
        status,
        request=request,
        json=payload,
        headers={"retry-after": "75"},
    )
    error = httpx.HTTPStatusError(
        f"HTTP {status}", request=request, response=response
    )

    result = _backend_failure_response(error, duration_ms=1)

    assert result.error_code == "PROVIDER_CAPACITY_UNAVAILABLE"
    assert result.error_retryable is True
    assert result.retry_after_s == 75.0


def test_openai_compatible_connection_and_stream_failures_are_typed():
    request = httpx.Request("POST", "https://provider.invalid/v1/chat")

    connection = _backend_failure_response(
        httpx.ConnectError("connection reset", request=request),
        duration_ms=1,
    )
    incomplete = _backend_failure_response(
        httpx.RemoteProtocolError("peer closed stream"),
        duration_ms=2,
    )
    timeout = _backend_failure_response(
        httpx.ReadTimeout("provider silent", request=request),
        duration_ms=3,
    )
    invalid_url = _backend_failure_response(
        httpx.InvalidURL("invalid provider URL"),
        duration_ms=4,
    )
    tls = _backend_failure_response(
        httpx.ConnectError("TLS certificate verification failed", request=request),
        duration_ms=5,
    )

    assert connection.error_code == "PROVIDER_CONNECTION_FAILED"
    assert connection.error_retryable is True
    assert connection.stream_metadata["provider_http_failure"]["request"][
        "url"
    ] == str(request.url)
    assert incomplete.error_code == "PROVIDER_INCOMPLETE_STREAM"
    assert incomplete.error_retryable is True
    assert "request" not in incomplete.stream_metadata["provider_http_failure"]
    assert timeout.error_code == "PROVIDER_REQUEST_TIMEOUT"
    assert timeout.error_retryable is True
    assert invalid_url.error_code == "PROVIDER_CONFIGURATION_ERROR"
    assert invalid_url.error_retryable is False
    assert tls.error_code == "PROVIDER_TLS_ERROR"
    assert tls.error_retryable is False


@pytest.mark.asyncio
async def test_streaming_http_error_reads_unloaded_body_before_status_failure(
    tmp_path,
):
    body = "参数错误：reasoning_content 缺失".encode("utf-8")

    class _ErrorStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield body[:17]
            yield body[17:]

    async def handler(request):
        return httpx.Response(
            400,
            headers={
                "content-length": str(len(body)),
                "x-ds-trace-id": "trace-body-175",
            },
            stream=_ErrorStream(),
            request=request,
        )

    adapter = _adapter(tmp_path)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter.client = client

    async def capture(_event):
        return None

    response = await adapter.generate_response(
        "inspect", "req-unloaded-400", on_stream_event=capture
    )
    await client.aclose()

    assert response.is_success is False
    assert response.error_code == "PROVIDER_BAD_REQUEST"
    evidence = response.stream_metadata["provider_http_failure"]["response"]
    assert evidence["body"] == body.decode("utf-8")
    assert evidence["body_bytes"] == len(body)
    assert evidence["declared_body_bytes"] == len(body)
    assert evidence["body_state"] == "complete"
    assert evidence["headers"]["x-ds-trace-id"] == "trace-body-175"
    wire_path = (
        tmp_path / "logs" / "provider_protocol_forensics" / "provider-wire.jsonl"
    )
    wire_bytes = wire_path.read_bytes()
    assert b"test-key" not in wire_bytes
    wire_records = [
        json.loads(line)
        for line in wire_bytes.decode("utf-8").splitlines()
    ]
    assert [item["event"] for item in wire_records] == [
        "request_prepared",
        "request_failed",
    ]
    assert (
        wire_records[0]["payload"]["headers"]["Authorization"]
        == "[REDACTED]"
    )
    assert (
        wire_records[1]["payload"]["http"]["response"]["body"]
        == body.decode("utf-8")
    )


def test_unread_response_is_not_reported_as_empty_body():
    request = httpx.Request("POST", "https://provider.invalid/v1/chat")
    response = httpx.Response(
        400,
        headers={"content-length": "175"},
        stream=httpx.ByteStream(b"provider diagnostic"),
        request=request,
    )
    error = httpx.HTTPStatusError(
        "HTTP 400", request=request, response=response
    )

    evidence = _provider_http_failure_diagnostics(error)["response"]

    assert evidence["body_state"] == "not_read"
    assert "body" not in evidence
    assert evidence["headers"]["content-length"] == "175"


@pytest.mark.asyncio
async def test_provider_stops_before_http_when_wire_evidence_cannot_persist(
    tmp_path,
):
    blocked_workspace = tmp_path / "blocked-workspace"
    blocked_workspace.write_text("not a directory", encoding="utf-8")
    adapter = _adapter(blocked_workspace)
    adapter._call_api_once = AsyncMock(return_value=_APIResult("done", None, "stop"))

    response = await adapter.generate_response("inspect", "req-audit-blocked")

    assert response.is_success is False
    assert response.error_code == "AUDIT_PERSISTENCE_FAILURE"
    assert adapter._call_api_once.await_count == 0


def test_stable_provider_capacity_code_is_typed_but_generic_400_is_not():
    request = httpx.Request("POST", "https://provider.invalid/v1/chat")
    capacity_response = httpx.Response(
        400,
        request=request,
        json={"error": {"code": "context_length_exceeded", "message": "large"}},
    )
    capacity_error = httpx.HTTPStatusError(
        "HTTP 400",
        request=request,
        response=capacity_response,
    )
    generic_response = httpx.Response(
        400,
        request=request,
        json={"error": {"message": "maximum context length was exceeded"}},
    )
    generic_error = httpx.HTTPStatusError(
        "HTTP 400",
        request=request,
        response=generic_response,
    )

    assert _backend_failure_response(
        capacity_error,
        duration_ms=1,
    ).error_code == "CONTEXT_CAPACITY_REJECTED"
    assert _backend_failure_response(
        generic_error,
        duration_ms=1,
    ).error_code == "PROVIDER_BAD_REQUEST"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_accepts", [True, False])
async def test_declared_capacity_defers_uncertain_estimate_to_provider(
    tmp_path, provider_accepts
):
    adapter = _adapter(tmp_path)
    adapter.tool_registry = None
    adapter.config._hashi_runtime = SimpleNamespace(
        global_config=SimpleNamespace(
            her_providers={
                "providers": {
                    "deepseek": {
                        "engine": "deepseek-api",
                        "model_capabilities": {
                            "deepseek-v4-pro": {
                                "context_window_tokens": 1000,
                                "response_headroom_tokens": 100,
                            }
                        },
                    }
                }
            }
        ),
        backend_manager=None,
    )
    if provider_accepts:
        adapter._call_api_once = AsyncMock(return_value=_APIResult("done", None, "stop"))
    else:
        request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
        rejected = httpx.Response(
            400, request=request,
            json={"error": {"code": "context_length_exceeded", "message": "large"}},
        )
        adapter._call_api_once = AsyncMock(
            side_effect=httpx.HTTPStatusError("HTTP 400", request=request, response=rejected)
        )

    response = await adapter.generate_response("long " * 2500, "req-capacity-local")

    assert adapter._call_api_once.await_count == 1
    if provider_accepts:
        assert response.is_success is True
        assert response.text == "done"
    else:
        assert response.is_success is False
        assert response.error_code == "CONTEXT_CAPACITY_REJECTED"


@pytest.mark.parametrize(
    ("configured", "thinking", "effort"),
    [
        ("high", "enabled", "high"),
        ("medium", "enabled", "high"),
        ("xhigh", "enabled", "max"),
        ("max", "enabled", "max"),
        ("off", "disabled", None),
    ],
)
def test_deepseek_v4_payload_maps_provider_reasoning(configured, thinking, effort, tmp_path):
    adapter = _adapter(tmp_path)
    adapter.tool_registry = None
    adapter.config.extra = {"provider_reasoning": configured}

    payload = adapter._build_payload([{"role": "user", "content": "hello"}])

    assert payload["thinking"] == {"type": thinking}
    assert payload.get("reasoning_effort") == effort


@pytest.mark.parametrize(
    ("dialect", "calls_tag", "invoke_tag", "parameter_tag"),
    [
        (
            "v3.2",
            "｜DSML｜function_calls",
            "｜DSML｜invoke",
            "｜DSML｜parameter",
        ),
        ("v4", "｜DSML｜tool_calls", "｜DSML｜invoke", "｜DSML｜parameter"),
        ("v4.1", "｜DSML｜ calls", "｜DSML｜ invoke", "｜DSML｜ parameter"),
    ],
)
def test_official_deepseek_dsml_dialects_parse_to_one_bounded_tool_call(
    tmp_path,
    dialect,
    calls_tag,
    invoke_tag,
    parameter_tag,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    tools = adapter._build_payload([{"role": "user", "content": "inspect"}])[
        "tools"
    ]
    text = (
        f"<{calls_tag}>\n"
        f'<{invoke_tag} name="file_list">\n'
        f'<{parameter_tag} name="path" string="true">/tmp'
        f"</{parameter_tag}>\n"
        f"</{invoke_tag}>\n"
        f"</{calls_tag}>"
    )

    inspected = inspect_deepseek_text_tool_calls(
        text,
        tools,
        response_id=f"response-{dialect}",
    )

    assert inspected.status == "recovered"
    assert inspected.dialect == dialect
    assert len(inspected.tool_calls) == 1
    call = inspected.tool_calls[0]
    assert call["id"].startswith("call_dsml_")
    assert call["function"] == {
        "name": "file_list",
        "arguments": '{"path":"/tmp"}',
    }


@pytest.mark.parametrize(
    "text",
    [
        (
            "<｜DSML｜ calls>"
            '<｜DSML｜ invoke name="unknown_tool">'
            "</｜DSML｜ invoke>"
            "</｜DSML｜ calls>"
        ),
        (
            "<｜DSML｜ calls>"
            '<｜DSML｜ invoke name="file_list">'
            '<｜DSML｜ parameter name="path" string="false">42'
            "</｜DSML｜ parameter>"
            "</｜DSML｜ invoke>"
            "</｜DSML｜ calls>"
        ),
        "<\uff5cDSML\uff5c malformed>",
    ],
)
def test_invalid_dsml_requires_repair(tmp_path, text):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    tools = adapter._build_payload([{"role": "user", "content": "inspect"}])[
        "tools"
    ]

    inspected = inspect_deepseek_text_tool_calls(
        text,
        tools,
        response_id="response-invalid",
    )

    assert inspected.status == "repair_required"
    assert inspected.tool_calls == ()


@pytest.mark.parametrize(
    "example",
    [
        (
            "Example only:\n```xml\n"
            "<｜DSML｜ calls></｜DSML｜ calls>\n"
            "```"
        ),
        (
            "Example only:\n```xml\n"
            '<antml:function_calls><antml:invoke name="file_list">'
            "</antml:invoke></antml:function_calls>\n"
            "```"
        ),
    ],
)
def test_code_fenced_tool_markup_example_is_not_treated_as_tool_intent(
    tmp_path,
    example,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    tools = adapter._build_payload([{"role": "user", "content": "explain"}])[
        "tools"
    ]

    inspected = inspect_deepseek_text_tool_calls(
        example,
        tools,
        response_id="response-example",
    )

    assert inspected.status == "none"


@pytest.mark.parametrize(
    ("envelope", "expected_dialect"),
    [
        (
            (
                '<antml:function_calls><antml:invoke name="file_list">'
                '<antml:parameter name="path">/tmp</antml:parameter>'
                "</antml:invoke></antml:function_calls>"
            ),
            "antml-degraded",
        ),
        (
            (
                "<｜DSML｜ calls>"
                '<｜DSML｜ invoke name="file_list">'
                '<｜DSML｜ parameter name="path" string="true">/tmp'
                "</｜DSML｜ parameter>"
                "</｜DSML｜ invoke>"
                "</｜DSML｜ calls>"
            ),
            "v4.1",
        ),
    ],
)
def test_commentary_prefixed_text_tool_intent_requires_native_repair(
    tmp_path,
    envelope,
    expected_dialect,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    tools = adapter._build_payload([{"role": "user", "content": "inspect"}])[
        "tools"
    ]

    inspected = inspect_deepseek_text_tool_calls(
        "正在检查目录，马上回来。\n\n" + envelope,
        tools,
        response_id="response-prefixed-tool-intent",
    )

    assert inspected.status == "repair_required"
    assert inspected.dialect == expected_dialect
    assert inspected.issue == "text_before_tool_call_envelope"
    assert inspected.candidate_tool_name == "file_list"
    assert inspected.tool_calls == ()




def test_text_tool_repair_retains_the_full_large_rejected_response(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    envelope = (
        "<｜DSML｜ calls>"
        '<｜DSML｜ invoke name="file_list">'
        '<｜DSML｜ parameter name="path" string="true">/tmp'
        "</｜DSML｜ parameter>"
        "</｜DSML｜ invoke>"
        "</｜DSML｜ calls>"
    )
    raw_text = ("progress evidence " * 2_000) + "\n" + envelope
    payload = adapter._build_payload(
        [{"role": "user", "content": "Inspect the directory."}]
    )
    result = adapter._apply_text_tool_compatibility(
        _APIResult(
            raw_text,
            None,
            "stop",
            provider_response_id="response-long-text-tool",
        ),
        payload,
        actual_model="deepseek-flash",
        system_fingerprint="",
    )

    assert len(raw_text) > 16 * 1024
    assert result.provider_compatibility["status"] == "repair_required"
    assert result.tool_calls[0]["function"]["arguments"] == (
        "HASHI rejected DeepSeek textual tool intent:\n" + raw_text
    )
def test_stream_gate_delivers_commentary_and_blocks_following_antml():
    gate = DeepSeekToolMarkupStreamGate(enabled=True)

    visible = [
        gate.feed("正在检查目录，马上回来。\n\n"),
        gate.feed("<ant"),
        gate.feed("ml:function_calls>"),
        gate.feed('<antml:invoke name="file_list">'),
    ]

    assert "".join(visible) == "正在检查目录，马上回来。\n\n"
    assert gate.blocked is True
    assert gate.finish() == ""


def test_stream_gate_preserves_code_fenced_tool_markup_example():
    gate = DeepSeekToolMarkupStreamGate(enabled=True)
    chunks = [
        "Example only:\n```xml\n",
        "<ant",
        "ml:function_calls>",
        "</antml:function_calls>\n```",
    ]

    visible = "".join(gate.feed(chunk) for chunk in chunks) + gate.finish()

    assert visible == "".join(chunks)
    assert gate.blocked is False


def test_incomplete_streamed_dsml_prefix_is_held_and_requires_repair(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    tools = adapter._build_payload([{"role": "user", "content": "inspect"}])[
        "tools"
    ]
    incomplete = "<｜DSML｜ calls>"
    gate = DeepSeekToolMarkupStreamGate(enabled=True)

    assert gate.feed(incomplete) == ""
    assert gate.finish() == ""
    assert gate.blocked is True

    inspected = inspect_deepseek_text_tool_calls(
        incomplete,
        tools,
        response_id="response-incomplete",
    )
    assert inspected.status == "repair_required"
    assert inspected.issue == "unexpected_opening_tag"


@pytest.mark.asyncio
async def test_tool_cleanup_details_are_forwarded_in_the_tool_end_event(tmp_path):
    adapter = _adapter(tmp_path)

    async def execute_with_cleanup(tool_name, arguments, tool_call_id=""):
        del tool_name, arguments
        return ToolResult(
            tool_call_id=tool_call_id,
            output="tool output",
            details={
                "foreground_cleanup": {
                    "status": "normal_completion",
                    "process_reaped": True,
                }
            },
        )

    adapter.tool_registry.execute = execute_with_cleanup
    events = []

    async def capture(event):
        events.append(event)

    await adapter._run_tool_calls(
        [
            {
                "id": "call_cleanup",
                "type": "function",
                "function": {
                    "name": "file_list",
                    "arguments": '{"path":"/tmp"}',
                },
            }
        ],
        [],
        capture,
    )

    completed = next(event for event in events if event.kind == KIND_TOOL_END)
    assert completed.metadata["tool_result_details"]["foreground_cleanup"] == {
        "status": "normal_completion",
        "process_reaped": True,
    }


@pytest.mark.asyncio
async def test_tool_activity_emits_one_typed_start_with_structured_command(tmp_path):
    adapter = _adapter(tmp_path)
    events = []

    async def capture(event):
        events.append(event)

    await adapter._run_tool_calls(
        [
            {
                "id": "call_check",
                "type": "function",
                "function": {
                    "name": "bash",
                    "arguments": '{"command":"pytest -q tests/test_example.py"}',
                },
            }
        ],
        [],
        capture,
    )

    assert [event.kind for event in events] == [KIND_SHELL_EXEC, KIND_TOOL_END]
    assert events[0].metadata["command"] == "pytest -q tests/test_example.py"
    assert events[1].metadata["is_error"] is False


@pytest.mark.asyncio
async def test_cancelled_tool_forwards_cleanup_before_propagating_cancellation(
    tmp_path,
):
    adapter = _adapter(tmp_path)

    async def cancel_after_cleanup(tool_name, arguments, tool_call_id=""):
        del tool_name, arguments, tool_call_id
        cancellation = asyncio.CancelledError()
        cancellation.hashi_tool_details = {
            "foreground_cleanup": {
                "status": "terminated",
                "process_reaped": True,
            }
        }
        raise cancellation

    adapter.tool_registry.execute = cancel_after_cleanup
    events = []

    async def capture(event):
        events.append(event)

    with pytest.raises(asyncio.CancelledError):
        await adapter._run_tool_calls(
            [
                {
                    "id": "call_cancelled_cleanup",
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": '{"command":"sleep 30"}',
                    },
                }
            ],
            [],
            capture,
        )

    completed = next(event for event in events if event.kind == KIND_TOOL_END)
    assert completed.metadata["tool_result_details"]["foreground_cleanup"] == {
        "status": "terminated",
        "process_reaped": True,
    }


@pytest.mark.asyncio
async def test_deepseek_tool_screenshot_is_native_image_not_base64_text(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    encoded = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
        "/x8AAusB9Y9Wl0sAAAAASUVORK5CYII="
    )

    async def execute_screenshot(tool_name, arguments, tool_call_id=""):
        del tool_name, arguments
        return ToolResult(
            tool_call_id=tool_call_id,
            output="Windows screenshot OK",
            content=[
                {"type": "text", "text": "Windows screenshot OK"},
                {"type": "image", "mimeType": "image/png", "data": encoded},
            ],
        )

    adapter.tool_registry.execute = execute_screenshot
    messages = []
    await adapter._run_tool_calls(
        [{"id": "call_screenshot", "type": "function",
          "function": {"name": "windows_screenshot", "arguments": "{}"}}],
        messages,
        on_stream_event=None,
    )

    assert [message["role"] for message in messages] == ["tool"]
    assert messages[0]["tool_call_id"] == "call_screenshot"
    assert messages[0]["content"][0]["text"] == "Windows screenshot OK"
    assert messages[0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64," + encoded},
    }
    deepseek_api._validate_deepseek_payload({"messages": messages})


def test_deepseek_completed_tool_image_replay_keeps_native_shape(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    native = [
        {"type": "text", "text": "Previous screenshot"},
        {"type": "image_url", "image_url": {
            "url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Wl0sAAAAASUVORK5CYII=",
        }},
    ]
    replayed = adapter._tool_result_messages(
        tool_name="windows_screenshot",
        tool_call_id="call-previous-image",
        output=native,
        content=None,
    )
    assert replayed == [{"role": "tool", "tool_call_id": "call-previous-image",
                         "content": native}]
    assert replayed[0]["content"] is not native
    deepseek_api._validate_deepseek_payload({"messages": replayed})


def test_deepseek_payload_requires_structured_image_content():
    data_url = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
        "/x8AAusB9Y9Wl0sAAAAASUVORK5CYII="
    )
    deepseek_api._validate_deepseek_payload({
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "Inspect it."},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]},
            {"role": "tool", "tool_call_id": "call-image", "content": [
                {"type": "text", "text": "An actual Tool image follows."},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]},
            # Identical bytes in text are *not* media. Even valid Base64 can
            # be source code, pytest output, or a user's technical question.
            {"role": "tool", "tool_call_id": "call-text",
             "content": "pytest example: " + data_url},
            {"role": "assistant", "content": "example: " + data_url},
        ],
    })

    with pytest.raises(MultimodalContractError) as exc_info:
        deepseek_api._validate_deepseek_payload({
            "messages": [{"role": "assistant", "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
            ]}],
        })
    assert exc_info.value.code == "INVALID_MULTIMODAL_CONTENT"


def test_deepseek_payload_accepts_reported_screenshot_byte_size():
    reported_size = 2_821_918
    payload = b"\x89PNG\r\n\x1a\n" + b"\0" * (reported_size - 8)
    data_url = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")

    deepseek_api._validate_deepseek_payload(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect it."},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ]
        }
    )

    assert len(data_url) > reported_size


def test_deepseek_payload_enforces_actual_serialized_body_limit(monkeypatch):
    monkeypatch.setattr(deepseek_api, "DEEPSEEK_MAX_REQUEST_BODY_BYTES", 128)

    with pytest.raises(MultimodalContractError) as exc_info:
        deepseek_api._validate_deepseek_payload(
            {"messages": [{"role": "user", "content": "x" * 256}]}
        )

    assert exc_info.value.code == "MEDIA_LIMIT_EXCEEDED"


@pytest.mark.asyncio
async def test_deepseek_tool_batch_preserves_native_tool_image_order(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    encoded = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
        "/x8AAusB9Y9Wl0sAAAAASUVORK5CYII="
    )

    async def execute(tool_name, arguments, tool_call_id=""):
        del arguments
        if tool_name == "windows_screenshot":
            return ToolResult(
                tool_call_id=tool_call_id, output="captured",
                content=[{"type": "image", "mimeType": "image/png", "data": encoded}],
            )
        return ToolResult(tool_call_id=tool_call_id, output="listed")

    adapter.tool_registry.execute = execute
    messages = []
    await adapter._run_tool_calls(
        [
            {"id": "call_screenshot", "type": "function",
             "function": {"name": "windows_screenshot", "arguments": "{}"}},
            {"id": "call_list", "type": "function",
             "function": {"name": "file_list", "arguments": "{}"}},
        ],
        messages,
        on_stream_event=None,
    )

    assert [message["role"] for message in messages] == ["tool", "tool"]
    assert [message["tool_call_id"] for message in messages] == [
        "call_screenshot", "call_list",
    ]
    assert messages[0]["content"][-1]["type"] == "image_url"
    assert messages[1]["content"] == "listed"


@pytest.mark.asyncio
async def test_deepseek_tool_loop_preserves_reasoning_content_non_stream(monkeypatch, tmp_path):
    adapter = _adapter(tmp_path)
    seen_messages = []
    checkpoints = []
    adapter.set_provider_context_observer(checkpoints.append)
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path": "/tmp"}'},
        }
    ]

    async def fake_call(payload, headers, on_stream_event):
        seen_messages.append(payload["messages"])
        if len(seen_messages) == 1:
            return _APIResult(
                text="",
                tool_calls=tool_calls,
                finish_reason="tool_calls",
                reasoning_content="Need to inspect the directory.",
                prompt_tokens=10,
                completion_tokens=4,
                thinking_tokens=3,
                prompt_cache_hit_tokens=6,
                prompt_cache_miss_tokens=4,
        )
        assistant_msg = payload["messages"][2]
        assert assistant_msg["reasoning_content"] == "Need to inspect the directory."
        assert assistant_msg["content"] == ""
        return _APIResult(
            text="done",
            tool_calls=None,
            finish_reason="stop",
            prompt_tokens=20,
            completion_tokens=5,
            thinking_tokens=2,
            prompt_cache_hit_tokens=15,
            prompt_cache_miss_tokens=5,
        )

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("check files", "req-test")

    assert response.is_success is True
    assert response.text == "done"
    assert response.tool_call_count == 1
    assert response.tool_loop_count == 1
    assert [item["boundary"] for item in checkpoints] == [
        "completed_tool_batch",
        "completed_provider_response",
    ]
    tool_boundary = checkpoints[0]
    checkpoint_assistant = next(
        item
        for item in tool_boundary["messages"]
        if item.get("role") == "assistant"
    )
    assert (
        checkpoint_assistant["reasoning_content"]
        == "Need to inspect the directory."
    )
    assert any(item.get("role") == "tool" for item in tool_boundary["messages"])
    assert tool_boundary["reasoning"][0]["content"] == (
        "Need to inspect the directory."
    )
    provider_calls = response.stream_metadata["meter"]["provider_calls"]
    usage_fields = {
        "input",
        "output",
        "thinking",
        "token_source",
        "thinking_in_output",
        "cost_usd",
        "prompt_cache_hit_tokens",
        "prompt_cache_miss_tokens",
    }
    assert [
        {
            key: value
            for key, value in call.items()
            if key in usage_fields
        }
        for call in provider_calls
    ] == [
        {
            "input": 10,
            "output": 4,
            "thinking": 3,
            "token_source": "provider",
            "thinking_in_output": True,
            "cost_usd": None,
            "prompt_cache_hit_tokens": 6,
            "prompt_cache_miss_tokens": 4,
        },
        {
            "input": 20,
            "output": 5,
            "thinking": 2,
            "token_source": "provider",
            "thinking_in_output": True,
            "cost_usd": None,
            "prompt_cache_hit_tokens": 15,
            "prompt_cache_miss_tokens": 5,
        },
    ]
    assert all(
        isinstance(call["provider_call_latency_ms"], float)
        and call["provider_call_latency_ms"] >= 0
        for call in provider_calls
    )
    assert [call["status"] for call in provider_calls] == [
        "completed",
        "completed",
    ]
    assert len({call["provider_request_id"] for call in provider_calls}) == 2


@pytest.mark.asyncio
async def test_provider_context_observer_never_checkpoints_partial_reasoning(
    monkeypatch, tmp_path
):
    adapter = _adapter(tmp_path)
    checkpoints = []
    started = asyncio.Event()
    release = asyncio.Event()
    adapter.set_provider_context_observer(checkpoints.append)

    async def incomplete_call(payload, headers, on_stream_event):
        del payload, headers, on_stream_event
        started.set()
        await release.wait()
        raise AssertionError("cancelled call must not complete")

    monkeypatch.setattr(adapter, "_call_api_once", incomplete_call)
    task = asyncio.create_task(
        adapter.generate_response("inspect safely", "req-partial-reasoning")
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert checkpoints == []


@pytest.mark.asyncio
async def test_deepseek_v41_dsml_tool_call_is_recovered_once_and_audited(tmp_path):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    leaked_call = (
        "<｜DSML｜ calls>\n"
        '<｜DSML｜ invoke name="file_list">\n'
        '<｜DSML｜ parameter name="path" string="true">/tmp'
        "</｜DSML｜ parameter>\n"
        "</｜DSML｜ invoke>\n"
        "</｜DSML｜ calls>"
    )

    class _Response:
        headers = {}

        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    responses = [
        _Response(
            {
                "id": "deepseek-v41-leak",
                "model": "deepseek-flash",
                "system_fingerprint": "fp-v41",
                "choices": [
                    {
                        "message": {
                            "content": leaked_call,
                            "reasoning_content": "I need to inspect the directory.",
                        },
                        "finish_reason": "stop",
                    }
                ],
            }
        ),
        _Response(
            {
                "id": "deepseek-v41-final",
                "model": "deepseek-flash",
                "system_fingerprint": "fp-v41",
                "choices": [
                    {
                        "message": {"content": "done"},
                        "finish_reason": "stop",
                    }
                ],
            }
        ),
    ]
    adapter.client = SimpleNamespace(post=AsyncMock(side_effect=responses))
    observed = []
    adapter.set_provider_call_observer(observed.append)

    response = await adapter.generate_response("inspect", "req-v41-dsml")

    assert response.is_success is True
    assert response.text == "done"
    assert response.tool_call_count == 1
    recovered = adapter.tool_registry.calls[0]
    assert recovered[:2] == ("file_list", {"path": "/tmp"})
    assert recovered[2].startswith("call_dsml_")
    assert len(recovered[2]) == len("call_dsml_") + 24
    second_payload = adapter.client.post.call_args_list[1].kwargs["json"]
    assistant = second_payload["messages"][2]
    assert assistant["content"] == ""
    assert assistant["reasoning_content"] == "I need to inspect the directory."
    assert leaked_call not in repr(second_payload["messages"])
    assert observed[0]["raw_finish_reason"] == "stop"
    assert observed[0]["decision"] == "execute_tools"
    assert observed[0]["decision_reason"] == "deepseek_dsml_recovered"
    assert observed[0]["provider_compatibility"] == {
        "actual_model": "deepseek-flash",
        "dialect": "v4.1",
        "status": "recovered",
        "system_fingerprint": "fp-v41",
        "text_length": len(leaked_call),
        "text_sha256": hashlib.sha256(leaked_call.encode("utf-8")).hexdigest(),
        "tool_call_count": 1,
        "transport": "dsml_text",
    }


@pytest.mark.asyncio
async def test_degraded_v32_tool_intent_requires_native_repair_before_execution(
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    degraded = (
        '<function_calls><invoke name="file_list">'
        '<parameter name="path" string="true">/tmp</parameter>'
        "</invoke></function_calls>"
    )
    repaired_call = {
        "id": "call-native-repair",
        "type": "function",
        "function": {"name": "file_list", "arguments": '{"path":"/tmp"}'},
    }

    class _Response:
        headers = {}

        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    responses = [
        _Response(
            {
                "id": "deepseek-degraded",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "message": {"content": degraded},
                        "finish_reason": "stop",
                    }
                ],
            }
        ),
        _Response(
            {
                "id": "deepseek-native-repair",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [repaired_call],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
        ),
        _Response(
            {
                "id": "deepseek-final",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "message": {"content": "done"},
                        "finish_reason": "stop",
                    }
                ],
            }
        ),
    ]
    adapter.client = SimpleNamespace(post=AsyncMock(side_effect=responses))

    response = await adapter.generate_response("inspect", "req-degraded-dsml")

    assert response.is_success is True
    assert response.text == "done"
    assert response.tool_call_count == 1
    assert response.stream_metadata["provider_tool_repair_count"] == 1
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/tmp"}, "call-native-repair")
    ]
    repair_payload = adapter.client.post.call_args_list[1].kwargs["json"]
    assert any(
        "native tool_calls channel" in message.get("content", "")
        for message in repair_payload["messages"]
        if message.get("role") == "system"
    )
    rejected_record = next(
        json.loads(message["content"])
        for message in repair_payload["messages"]
        if message.get("role") == "assistant"
        and "hashi_rejected_tool_call_batch" in message.get("content", "")
    )
    rejected_arguments = rejected_record["hashi_rejected_tool_call_batch"][0][
        "function"
    ]["arguments"]
    assert rejected_arguments.startswith(
        "HASHI rejected DeepSeek textual tool intent:\n"
    )
    assert degraded in rejected_arguments


@pytest.mark.asyncio
async def test_commentary_prefixed_antml_is_repaired_before_tool_execution(
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    commentary = "正在检查目录，马上回来。"
    leaked_call = (
        commentary
        + "\n\n"
        + '<antml:function_calls><antml:invoke name="file_list">'
        + '<antml:parameter name="path">/tmp</antml:parameter>'
        + "</antml:invoke></antml:function_calls>"
    )
    repaired_call = {
        "id": "call-native-antml-repair",
        "type": "function",
        "function": {"name": "file_list", "arguments": '{"path":"/tmp"}'},
    }

    class _StreamResponse:
        headers = {}

        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            choice = self._payload["choices"][0]
            message = choice["message"]
            delta = {"content": message.get("content", "")}
            if message.get("tool_calls"):
                delta["tool_calls"] = [
                    {"index": index, **tool_call}
                    for index, tool_call in enumerate(message["tool_calls"])
                ]
            yield "data: " + json.dumps(
                {
                    "id": self._payload["id"],
                    "model": self._payload["model"],
                    "choices": [
                        {
                            "delta": delta,
                            "finish_reason": choice["finish_reason"],
                        }
                    ],
                },
                ensure_ascii=False,
            )
            yield "data: [DONE]"

    class _StreamContext:
        def __init__(self, payload):
            self._response = _StreamResponse(payload)

        async def __aenter__(self):
            return self._response

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class _Client:
        def __init__(self, payloads):
            self._payloads = iter(payloads)

        def stream(self, *args, **kwargs):
            return _StreamContext(next(self._payloads))

    responses = [
        {
            "id": "deepseek-antml-leak",
            "model": "deepseek-flash",
            "choices": [
                {
                    "message": {"content": leaked_call},
                    "finish_reason": "stop",
                }
            ],
        },
        {
            "id": "deepseek-antml-native-repair",
            "model": "deepseek-flash",
            "choices": [
                {
                    "message": {
                        "content": commentary,
                        "tool_calls": [repaired_call],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
        {
            "id": "deepseek-antml-final",
            "model": "deepseek-flash",
            "choices": [
                {
                    "message": {"content": "检查完成。"},
                    "finish_reason": "stop",
                }
            ],
        },
    ]
    adapter.client = _Client(responses)
    events = []

    async def capture(event):
        events.append(event)

    response = await adapter.generate_response(
        "inspect",
        "req-commentary-antml-repair",
        on_stream_event=capture,
    )

    assert response.is_success is True
    assert response.text == "检查完成。"
    assert response.tool_call_count == 1
    assert response.stream_metadata["provider_tool_repair_count"] == 1
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/tmp"}, "call-native-antml-repair")
    ]
    commentary_events = [event for event in events if event.kind == KIND_COMMENTARY]
    assert [event.summary for event in commentary_events] == [commentary]
    assert all("<antml:" not in event.summary for event in commentary_events)


@pytest.mark.asyncio
async def test_degraded_tool_intent_cannot_be_repaired_by_plain_success_text(
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    degraded = (
        '<function_calls><invoke name="file_list">'
        '<parameter name="path" string="true">/tmp</parameter>'
        "</invoke></function_calls>"
    )

    class _Response:
        headers = {}

        def __init__(self, response_id, content):
            self._response_id = response_id
            self._content = content

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "id": self._response_id,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "message": {"content": self._content},
                        "finish_reason": "stop",
                    }
                ],
            }

    adapter.client = SimpleNamespace(
        post=AsyncMock(
            side_effect=[
                _Response("deepseek-degraded", degraded),
                _Response("deepseek-plain-1", '{"path":"/tmp"}'),
                _Response("deepseek-plain-2", "Done."),
                _Response("deepseek-plain-3", "Finished."),
            ]
        )
    )

    response = await adapter.generate_response("inspect", "req-degraded-plain")

    assert response.is_success is False
    assert response.error_code == "PROVIDER_INVALID_TOOL_CALLS"
    assert response.text == ""
    assert response.tool_call_count == 0
    assert response.stream_metadata["provider_tool_repair_count"] == 3
    assert adapter.client.post.await_count == 4
    assert adapter.tool_registry.calls == []


@pytest.mark.asyncio
async def test_streamed_v41_dsml_is_recovered_without_streaming_control_text(
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    leaked_call = (
        "<｜DSML｜ calls>\n"
        '<｜DSML｜ invoke name="file_list">\n'
        '<｜DSML｜ parameter name="path" string="true">/tmp'
        "</｜DSML｜ parameter>\n"
        "</｜DSML｜ invoke>\n"
        "</｜DSML｜ calls>"
    )
    chunks = [leaked_call[:1], leaked_call[1:12], leaked_call[12:47], leaked_call[47:]]

    class _StreamResponse:
        headers = {"x-request-id": "stream-wire-v41"}

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            for index, chunk in enumerate(chunks):
                choice = {"delta": {"content": chunk}}
                if index == len(chunks) - 1:
                    choice["finish_reason"] = "stop"
                yield "data: " + json.dumps(
                    {
                        "id": "stream-v41",
                        "model": "deepseek-flash",
                        "system_fingerprint": "fp-stream-v41",
                        "choices": [choice],
                    },
                    ensure_ascii=False,
                )
            yield "data: [DONE]"

    class _StreamContext:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())
    events = []

    async def capture(event):
        events.append(event)

    payload = adapter._build_payload(
        [{"role": "user", "content": "inspect"}],
        use_streaming=True,
    )
    result = await adapter._stream_api_once(payload, {}, capture)

    assert result.text == ""
    assert result.finish_reason == "tool_calls"
    assert result.raw_finish_reason == "stop"
    assert len(result.tool_calls) == 1
    assert result.provider_compatibility["dialect"] == "v4.1"
    assert result.provider_compatibility["status"] == "recovered"
    assert not any(event.kind == KIND_TEXT_DELTA for event in events)


@pytest.mark.asyncio
async def test_explicit_stop_with_tool_calls_is_audited_conflict_without_side_effect(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    observed = []
    adapter.set_provider_call_observer(observed.append)
    tool_calls = [
        {
            "id": "call_conflict",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path": "/tmp"}',
            },
        }
    ]
    provider_calls = 0

    async def fake_call(payload, headers, on_stream_event):
        nonlocal provider_calls
        provider_calls += 1
        return _APIResult(
            text="I am stopping now.",
            tool_calls=tool_calls,
            finish_reason="stop",
        )

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-stop-conflict")

    assert response.is_success is False
    assert response.error_code == "PROVIDER_FINISH_REASON_CONFLICT"
    assert response.error_retryable is False
    assert response.text == "I am stopping now."
    assert response.tool_call_count == 0
    assert adapter.tool_registry.calls == []
    assert provider_calls == 1
    assert observed[0]["raw_finish_reason"] == "stop"
    assert observed[0]["finish_reason_source"] == "provider"
    assert observed[0]["decision"] == "protocol_conflict"
    assert observed[0]["decision_reason"] == "stop_with_tool_calls"
    assert observed[0]["tool_calls"] == [
        {
            "id": "call_conflict",
            "name": "file_list",
            "complete": True,
            "arguments_state": "valid_object",
        }
    ]


@pytest.mark.asyncio
async def test_explicit_stop_without_usable_output_is_typed_empty_response(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    observed = []
    adapter.set_provider_call_observer(observed.append)

    async def fake_call(payload, headers, on_stream_event):
        return _APIResult(
            text="",
            tool_calls=None,
            finish_reason="stop",
            completion_tokens=1,
            provider_response_id="response-empty",
        )

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("answer", "req-empty-stop")

    assert response.is_success is False
    assert response.error_code == "PROVIDER_EMPTY_RESPONSE"
    assert response.error_retryable is True
    assert response.provider_request_id == "response-empty"
    assert observed[0]["decision"] == "reject_empty_response"
    assert observed[0]["decision_reason"] == "stop_without_usable_output"


@pytest.mark.asyncio
async def test_missing_finish_reason_is_unknown_failure_not_natural_stop(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    observed = []
    adapter.set_provider_call_observer(observed.append)

    async def fake_call(payload, headers, on_stream_event):
        return _APIResult(
            text="answer without a terminal field",
            tool_calls=None,
            finish_reason=None,
            finish_reason_present=False,
            raw_finish_reason=None,
            finish_reason_source="missing",
        )

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("answer", "req-missing-finish")

    assert response.is_success is False
    assert response.error_code == "PROVIDER_MISSING_FINISH_REASON"
    assert response.error_retryable is False
    assert response.stop_reason == "missing_finish_reason"
    assert observed[0]["raw_finish_reason_present"] is False
    assert observed[0]["raw_finish_reason"] is None
    assert observed[0]["normalized_finish_reason"] == "missing_finish_reason"
    assert observed[0]["decision"] == "reject_missing_finish_reason"


@pytest.mark.asyncio
async def test_truncation_never_executes_accumulated_tool_calls(monkeypatch, tmp_path):
    adapter = _adapter(tmp_path)
    tool_calls = [
        {
            "id": "call_truncated",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path": "/tmp"}',
            },
        }
    ]

    async def fake_call(payload, headers, on_stream_event):
        return _APIResult("partial", tool_calls, "length")

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-length")

    assert response.is_success is False
    assert response.error_code == "PROVIDER_OUTPUT_TRUNCATED"
    assert response.stop_reason == "length"
    assert response.tool_call_count == 0
    assert adapter.tool_registry.calls == []


@pytest.mark.asyncio
async def test_incomplete_tool_arguments_repair_in_place_before_any_side_effect(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    observed = []
    adapter.set_provider_call_observer(observed.append)
    incomplete = [
        {
            "id": "call_partial",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path":',
            },
        }
    ]

    repaired = [
        {
            "id": "call_partial",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path":"/tmp"}',
            },
        }
    ]
    replies = iter(
        [
            _APIResult(
                "",
                incomplete,
                "tool_calls",
                provider_response_id="provider-bad-1",
            ),
            _APIResult(
                "",
                repaired,
                "tool_calls",
                provider_response_id="provider-repaired-1",
            ),
            _APIResult(
                "done",
                None,
                "stop",
                provider_response_id="provider-final-1",
            ),
        ]
    )
    payloads = []

    async def fake_call(payload, headers, on_stream_event):
        payloads.append(payload)
        return next(replies)

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-partial-tool")

    assert response.is_success is True
    assert response.text == "done"
    assert response.tool_call_count == 1
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/tmp"}, "call_partial")
    ]
    assert len(payloads) == 3
    assert any(
        "repair request 1/3" in message.get("content", "")
        for message in payloads[1]["messages"]
        if message.get("role") == "system"
    )
    assert observed[0]["decision"] == "reject_invalid_tool_calls"
    assert observed[0]["tool_calls"][0]["complete"] is False
    assert observed[0]["tool_calls"][0]["arguments_state"] == "invalid_json"
    assert observed[0]["tool_call_repair"]["next_request"] == "1/3"
    forensic_path = response.stream_metadata["provider_protocol_forensic_path"]
    records = [
        json.loads(line)
        for line in Path(forensic_path).read_text(encoding="utf-8").splitlines()
    ]
    assert records[0]["tool_calls"][0]["parser_input"] == '{"path":'
    assert records[0]["tool_calls"][0]["parser_error"]["type"] == "JSONDecodeError"
    assert records[0]["raw_provider"]["transport"] == "test_double"


@pytest.mark.asyncio
async def test_invalid_tool_repair_preserves_deepseek_reasoning_content(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    bad = [
        {
            "id": "call-bad",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":'},
        }
    ]
    payloads = []

    async def fake_call(payload, headers, on_stream_event):
        payloads.append(payload)
        if len(payloads) == 1:
            return _APIResult(
                "",
                bad,
                "tool_calls",
                reasoning_content="Provider-visible repair reasoning.",
            )
        assistant = [
            message
            for message in payload["messages"]
            if message.get("role") == "assistant"
        ][-1]
        assert (
            assistant["reasoning_content"]
            == "Provider-visible repair reasoning."
        )
        return _APIResult("done", None, "stop")

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-reasoning-repair")

    assert response.is_success is True
    assert len(payloads) == 2
    assert adapter.tool_registry.calls == []


@pytest.mark.asyncio
async def test_recovery_categories_share_one_three_request_budget(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRIES = 3
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    bad = [
        {
            "id": "call-bad",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":'},
        }
    ]
    request = httpx.Request(
        "POST", "https://api.deepseek.com/v1/chat/completions"
    )
    responses = iter(
        [
            _APIResult("", bad, "tool_calls"),
            httpx.HTTPStatusError(
                "HTTP 429",
                request=request,
                response=httpx.Response(429, request=request),
            ),
            _APIResult("", bad, "tool_calls"),
            _APIResult("done", None, "stop"),
        ]
    )
    payloads = []

    async def fake_call(payload, headers, on_stream_event):
        payloads.append(payload)
        value = next(responses)
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-shared-budget")

    assert response.is_success is True
    assert len(payloads) == 4
    assert response.stream_metadata["provider_transport_retry_count"] == 1
    assert response.stream_metadata["provider_tool_repair_count"] == 2
    repair_prompts = [
        message["content"]
        for payload in payloads
        for message in payload["messages"]
        if message.get("role") == "system"
        and "tool-call repair request" in message.get("content", "")
    ]
    assert any("repair request 1/3" in prompt for prompt in repair_prompts)
    assert any("repair request 3/3" in prompt for prompt in repair_prompts)
    assert not any("repair request 2/3" in prompt for prompt in repair_prompts)
    assert adapter.tool_registry.calls == []


@pytest.mark.asyncio
async def test_invalid_tool_arguments_succeed_on_third_repair_without_replay(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    first_tool = [
        {
            "id": "call_first",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path":"/first"}',
            },
        }
    ]
    bad_tool = [
        {
            "id": "call_second",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":'},
        }
    ]
    repaired_tool = [
        {
            "id": "call_second",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path":"/second"}',
            },
        }
    ]
    replies = iter(
        [
            _APIResult("", first_tool, "tool_calls", provider_response_id="p-1"),
            _APIResult("", bad_tool, "tool_calls", provider_response_id="p-bad-0"),
            _APIResult("", bad_tool, "tool_calls", provider_response_id="p-bad-1"),
            _APIResult("", bad_tool, "tool_calls", provider_response_id="p-bad-2"),
            _APIResult("", repaired_tool, "tool_calls", provider_response_id="p-good-3"),
            _APIResult("complete", None, "stop", provider_response_id="p-final"),
        ]
    )
    payloads = []

    async def fake_call(payload, headers, on_stream_event):
        payloads.append(payload)
        return next(replies)

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-third-repair")

    assert response.is_success is True
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/first"}, "call_first"),
        ("file_list", {"path": "/second"}, "call_second"),
    ]
    repair_prompts = [
        message["content"]
        for payload in payloads
        for message in payload["messages"]
        if message.get("role") == "system"
        and "tool-call repair request" in message.get("content", "")
    ]
    assert any("repair request 1/3" in prompt for prompt in repair_prompts)
    assert any("repair request 2/3" in prompt for prompt in repair_prompts)
    assert any("repair request 3/3" in prompt for prompt in repair_prompts)
    assert all("call_first" in prompt for prompt in repair_prompts)


@pytest.mark.asyncio
async def test_invalid_tool_arguments_exhaust_three_repairs_with_precise_error(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    import os
    import time
    forensic_root = tmp_path / 'logs' / 'provider_protocol_forensics'
    forensic_root.mkdir(parents=True)
    expired = forensic_root / 'invalid-tool-calls-expired.jsonl'
    expired.write_text('old private evidence\n')
    os.utime(expired, (time.time() - 8 * 86400,) * 2)
    unrelated = forensic_root / 'unrelated.jsonl'
    unrelated.write_text('keep\n')
    bad_tool = [
        {
            "id": "call_broken",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":'},
        }
    ]
    provider_ids = iter(["bad-initial", "bad-repair-1", "bad-repair-2", "bad-repair-3"])
    call_count = 0

    async def fake_call(payload, headers, on_stream_event):
        nonlocal call_count
        call_count += 1
        return _APIResult(
            "",
            bad_tool,
            "tool_calls",
            provider_response_id=next(provider_ids),
        )

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-exhaust-repair")

    assert call_count == 4
    assert response.is_success is False
    assert response.error_code == "PROVIDER_INVALID_TOOL_CALLS"
    assert response.error_retryable is False
    assert adapter.tool_registry.calls == []
    assert "file_list" in response.error
    assert "3 repair attempts" in response.error
    assert "bad-repair-3" in response.error
    forensic_path = Path(
        response.stream_metadata["provider_protocol_forensic_path"]
    )
    assert str(forensic_path) in response.error
    if os.name == 'nt':
        import subprocess
        acl = subprocess.run(['icacls.exe', str(forensic_path)], capture_output=True, text=True, check=True)
        assert '(I)' not in acl.stdout, 'private protocol evidence must not inherit readers'
    else:
        assert forensic_path.stat().st_mode & 0o777 == 0o600
    assert expired.read_text() == 'old private evidence\n'
    assert unrelated.read_text() == 'keep\n'
    records = [
        json.loads(line)
        for line in forensic_path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 4
    assert [row["repair"]["next_request"] for row in records] == [
        "1/3",
        "2/3",
        "3/3",
        None,
    ]
    assert records[-1]["repair"]["status"] == "exhausted"


@pytest.mark.asyncio
async def test_invalid_mixed_tool_batch_executes_only_the_repaired_batch(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    initial = [
        {
            "id": "call_valid",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path":"/valid"}',
            },
        },
        {
            "id": "call_bad",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":'},
        },
    ]
    repaired = [
        initial[0],
        {
            "id": "call_bad",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path":"/repaired"}',
            },
        },
    ]
    replies = iter(
        [
            _APIResult("", initial, "tool_calls"),
            _APIResult("", repaired, "tool_calls"),
            _APIResult("done", None, "stop"),
        ]
    )

    async def fake_call(payload, headers, on_stream_event):
        return next(replies)

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-mixed-repair")

    assert response.is_success is True
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/valid"}, "call_valid"),
        ("file_list", {"path": "/repaired"}, "call_bad"),
    ]


def test_tool_forensic_evidence_distinguishes_provider_json_from_assembly_damage():
    tool_calls = [
        {
            "id": "call-1",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":}'},
        }
    ]
    raw_fragments = [
        {
            "arrival": 1,
            "index": 0,
            "arguments_fragment": '{"path":',
        },
        {
            "arrival": 2,
            "index": 0,
            "arguments_fragment": '"/tmp"}',
        },
    ]

    detail = _tool_call_forensic_details(
        tool_calls,
        argument_fragments=raw_fragments,
    )[0]

    assert detail["provider_arguments_from_fragments"] == '{"path":"/tmp"}'
    assert detail["parser_input"] == '{"path":}'
    assert detail["assembly_matches_provider_fragments"] is False
    assert detail["attribution"] == "hashi_assembly_mismatch"


@pytest.mark.asyncio
async def test_streamed_tool_repair_preserves_every_sse_fragment(tmp_path):
    adapter = _adapter(tmp_path)
    streams = iter(
        [
            [
                'data: {"id":"bad-stream","choices":[{"delta":{"tool_calls":['
                '{"index":0,"id":"call-stream","type":"function","function":'
                '{"name":"file_list","arguments":"{\\"path\\":"}}]},'
                '"finish_reason":null}]}',
                'data: {"id":"bad-stream","choices":[{"delta":{"tool_calls":['
                '{"index":0,"function":{"arguments":"}"}}]},'
                '"finish_reason":"tool_calls"}]}',
                "data: [DONE]",
            ],
            [
                'data: {"id":"good-stream","choices":[{"delta":{"tool_calls":['
                '{"index":0,"id":"call-stream","type":"function","function":'
                '{"name":"file_list","arguments":"{\\"path\\":\\"/tmp\\"}"}}]},'
                '"finish_reason":"tool_calls"}]}',
                "data: [DONE]",
            ],
            [
                'data: {"id":"final-stream","choices":[{"delta":{"content":"done"},'
                '"finish_reason":"stop"}]}',
                "data: [DONE]",
            ],
        ]
    )

    class _StreamResponse:
        headers = {"x-request-id": "wire-stream"}

        def __init__(self, lines):
            self.lines = lines

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            for line in self.lines:
                yield line

    class _StreamContext:
        def __init__(self, lines):
            self.response = _StreamResponse(lines)

        async def __aenter__(self):
            return self.response

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(
        stream=lambda *args, **kwargs: _StreamContext(next(streams))
    )

    async def capture(_event):
        return None

    response = await adapter.generate_response(
        "inspect",
        "req-stream-repair",
        on_stream_event=capture,
    )

    assert response.is_success is True
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/tmp"}, "call-stream")
    ]
    records = [
        json.loads(line)
        for line in Path(
            response.stream_metadata["provider_protocol_forensic_path"]
        ).read_text(encoding="utf-8").splitlines()
    ]
    raw = records[0]["raw_provider"]
    assert len(raw["sse_events"]) == 3
    assert [
        fragment["arguments_fragment"]
        for fragment in raw["tool_call_fragments"]
    ] == ['{"path":', "}"]
    assert records[0]["tool_calls"][0]["parser_input"] == '{"path":}'
    assert records[0]["tool_calls"][0]["attribution"] == "provider_invalid_json"


@pytest.mark.asyncio
async def test_model_text_claiming_stop_does_not_override_valid_tool_signal(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    tool_calls = [
        {
            "id": "call_structured",
            "type": "function",
            "function": {
                "name": "file_list",
                "arguments": '{"path": "/tmp"}',
            },
        }
    ]
    replies = iter(
        [
            _APIResult("I must stop.", tool_calls, "tool_calls"),
            _APIResult("finished", None, "stop"),
        ]
    )

    async def fake_call(payload, headers, on_stream_event):
        return next(replies)

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-structured-wins")

    assert response.is_success is True
    assert response.text == "finished"
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/tmp"}, "call_structured")
    ]


@pytest.mark.asyncio
async def test_openrouter_tool_execution_blocks_shell_policy(tmp_path):
    _init_org(tmp_path)
    policy = PolicyEvaluator.from_path(tmp_path / "state" / "enterprise.sqlite", org_id="ORG-001")
    policy.add_rule(action="shell.execute", resource="shell:bash", effect="deny")
    adapter = _adapter(tmp_path, global_config=_enterprise_global_config(tmp_path))
    messages = []
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "rm -rf /tmp/example"}'},
        }
    ]

    await adapter._run_tool_calls(tool_calls, messages, on_stream_event=None)

    assert adapter.tool_registry.calls == []
    assert adapter.tool_registry.policy_denials == [
        ("bash", {"command": "rm -rf /tmp/example"}, "call_1", "deny")
    ]
    assert messages == [
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "Error: tool call blocked by enterprise policy: bash",
        }
    ]


@pytest.mark.asyncio
async def test_openrouter_tool_execution_blocks_file_write_approval_required(tmp_path):
    _init_org(tmp_path)
    policy = PolicyEvaluator.from_path(tmp_path / "state" / "enterprise.sqlite", org_id="ORG-001")
    policy.add_rule(action="file.write", resource="file:/tmp/report.md", effect="approval_required")
    adapter = _adapter(tmp_path, global_config=_enterprise_global_config(tmp_path))
    messages = []
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "file_write", "arguments": '{"path": "/tmp/report.md", "content": "x"}'},
        }
    ]

    await adapter._run_tool_calls(tool_calls, messages, on_stream_event=None)

    assert adapter.tool_registry.calls == []
    assert adapter.tool_registry.policy_denials == [
        (
            "file_write",
            {"path": "/tmp/report.md", "content": "x"},
            "call_1",
            "approval_required",
        )
    ]
    assert messages[0]["content"] == "Error: tool call requires approval by enterprise policy: file_write"


@pytest.mark.asyncio
async def test_deepseek_ignores_retired_tool_loop_ceiling(monkeypatch, tmp_path):
    adapter = _adapter(tmp_path)
    adapter.tool_registry.max_loops = 1
    seen_payloads = []
    def tool_calls(index):
        return [
            {
                "id": f"call_{index}",
                "type": "function",
                "function": {
                    "name": "file_list",
                    "arguments": '{"path": "/tmp"}',
                },
            }
        ]

    async def fake_call(payload, headers, on_stream_event):
        seen_payloads.append(payload)
        assert "tools" in payload
        if len(seen_payloads) <= 2:
            return _APIResult(
                text="",
                tool_calls=tool_calls(len(seen_payloads)),
                finish_reason="tool_calls",
            )
        return _APIResult(text="final answer", tool_calls=None, finish_reason="stop")

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("check files", "req-test")

    assert response.is_success is True
    assert response.text == "final answer"
    assert response.tool_call_count == 2
    assert response.tool_loop_count == 2
    assert len(seen_payloads) == 3


@pytest.mark.asyncio
async def test_deepseek_tool_loop_preserves_reasoning_content_stream(monkeypatch, tmp_path):
    adapter = _adapter(tmp_path)
    seen_messages = []
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path": "/tmp"}'},
        }
    ]

    async def fake_stream(payload, headers, on_stream_event):
        seen_messages.append(payload["messages"])
        if len(seen_messages) == 1:
            return _APIResult(
                text="",
                tool_calls=tool_calls,
                finish_reason="tool_calls",
                reasoning_content="Streaming reasoning chunk.",
            )
        assistant_msg = payload["messages"][2]
        assert assistant_msg["reasoning_content"] == "Streaming reasoning chunk."
        return _APIResult(text="done", tool_calls=None, finish_reason="stop")

    async def on_stream_event(_event):
        return None

    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    response = await adapter.generate_response(
        "check files",
        "req-test",
        on_stream_event=on_stream_event,
    )

    assert response.is_success is True
    assert response.text == "done"
    assert response.tool_call_count == 1
    assert response.tool_loop_count == 1


@pytest.mark.asyncio
async def test_deepseek_retries_only_the_unfinished_call_after_completed_tool_loop(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    seen_messages = []
    observed_provider_calls = []
    adapter.set_provider_call_observer(observed_provider_calls.append)
    observed = tmp_path / "observed.txt"
    observed.write_text("tool output", encoding="utf-8")
    base_registry = ToolRegistry(
        allowed_tools=["file_read"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        audit_context={"request_id": "req-transport-retry"},
    )
    evidence_registry = _EvidenceRecordingToolRegistry(
        base_registry,
        StageRequest(
            turn_id="turn-read-continuation",
            request_ref="req-transport-retry",
            stage=Stage.EXECUTION,
            role="primary",
            attempt=1,
            goal="Inspect the observed file.",
            classification=None,
            effort=Effort.HIGH,
            allow_tools=True,
        ),
        model="deepseek-test",
    )
    adapter.tool_registry = evidence_registry
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "file_read", "arguments": '{"path": "observed.txt"}'},
        }
    ]

    async def fake_stream(payload, headers, on_stream_event):
        seen_messages.append(repr(payload["messages"]))
        if len(seen_messages) == 1:
            return _APIResult("", tool_calls, "tool_calls")
        if len(seen_messages) == 2:
            await on_stream_event(
                StreamEvent(kind=KIND_THINKING, summary="finishing safely")
            )
            raise httpx.RemoteProtocolError("peer closed the final stream")
        return _APIResult("done", None, "stop")

    events = []

    async def capture(event):
        events.append(event.kind)

    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    response = await adapter.generate_response(
        "check files",
        "req-transport-retry",
        on_stream_event=capture,
    )

    assert response.is_success is True
    assert response.text == "done"
    assert len(seen_messages) == 3
    assert seen_messages[1] == seen_messages[2]
    assert len(evidence_registry.receipts) == 1
    receipt = evidence_registry.receipts[0]
    assert receipt.tool_name == "file_read"
    assert receipt.tool_call_id == "call_1"
    assert receipt.completed is True
    assert receipt.status.value.casefold() == "success"
    assert events.count(KIND_THINKING) == 1
    assert response.stream_metadata["provider_transport_retry_count"] == 1
    provider_calls = response.stream_metadata["meter"]["provider_calls"]
    assert provider_calls == observed_provider_calls
    assert [call["status"] for call in provider_calls] == [
        "completed",
        "failed_without_receipt",
        "completed",
    ]
    assert [call["retry_count"] for call in provider_calls] == [0, 0, 1]
    assert provider_calls[1]["decision"] == "retry_verified_read_only_continuation"
    assert provider_calls[1]["effect_recovery"] == {
        "executed_tool_count": 1,
        "verified_read_count": 1,
        "unsafe_or_unverified_count": 0,
        "safe_current_call_continuation": True,
        "tools_replayed": False,
        "discarded_partial_draft": False,
    }
    assert provider_calls[-1]["recovery_kind"] == "verified_read_only_continuation"
    assert len({call["provider_request_id"] for call in provider_calls}) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('proof', ['valid', 'missing', 'changed-output', 'pending', 'foreign-tool'])
async def test_current_call_checkpoint_continues_without_repeating_a_real_write(monkeypatch, tmp_path, proof):
    from orchestrator.her_v2.audit import DurableAuditLog
    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    registry = ToolRegistry(['file_write'], tmp_path, tmp_path, {}, audit_context={'request_id':'req-write-checkpoint'})
    evidence = _EvidenceRecordingToolRegistry(registry, StageRequest(turn_id='turn-write', request_ref='req-write-checkpoint',
        invocation_id='invocation-write', stage=Stage.EXECUTION, role='primary', attempt=1,
        goal='Write one canary', classification=None, effort=Effort.HIGH, allow_tools=True),
        audit_log=DurableAuditLog(tmp_path/'recovery.jsonl', tmp_path/'fallback.jsonl'))
    adapter.tool_registry = evidence
    actual_execute = registry.execute
    writes = []
    async def execute_once(name, arguments, tool_call_id='', **kwargs):
        writes.append(tool_call_id)
        return await actual_execute(name, arguments, tool_call_id, **kwargs)
    monkeypatch.setattr(registry, 'execute', execute_once)
    actual_evidence_execute = evidence.execute
    async def execute_with_proof(name, arguments, tool_call_id='', **kwargs):
        result = await actual_evidence_execute(name, arguments, tool_call_id, **kwargs)
        if proof == 'missing':
            result.details.pop('continuation_checkpoint', None)
        elif proof == 'changed-output':
            result.output += ' altered after checkpoint'
        elif proof == 'pending':
            result.details['receipt_completed'] = False
        elif proof == 'foreign-tool':
            result.details['continuation_checkpoint']['tool_name'] = 'other-tool'
        return result
    monkeypatch.setattr(evidence, 'execute', execute_with_proof)
    seen = []
    async def provider(payload, headers, callback):
        seen.append(json.dumps(payload['messages'], sort_keys=True))
        if len(seen) == 1:
            return _APIResult('', [{'id':'write-once', 'type':'function', 'function':{'name':'file_write',
                'arguments':json.dumps({'path':'checkpoint.txt','content':'saved exactly once'})}}], 'tool_calls')
        if len(seen) == 2:
            raise httpx.ReadError('') from ConnectionResetError(10054, 'connection reset')
        return _APIResult('saved', None, 'stop')
    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response('Write once', 'req-write-checkpoint', on_stream_event=lambda event: asyncio.sleep(0))
    if proof == 'valid':
        assert response.is_success, response.error
        assert seen[1] == seen[2], 'Only the unfinished model request is repeated'
        assert response.stream_metadata['provider_transport_retry_count'] == 1
    else:
        assert not response.is_success
        assert len(seen) == 2, 'Unproven or mismatched results prohibit automatic continuation'
        assert response.error_code == 'PROVIDER_CONNECTION_FAILED'
    assert writes == ['write-once']
    assert (tmp_path/'checkpoint.txt').read_text(encoding='utf-8') == 'saved exactly once'
    rows = [json.loads(line) for line in (tmp_path/'recovery.jsonl').read_text(encoding='utf-8').splitlines()]
    completed = [row for row in rows if row.get('event') == 'tool_receipt' and row.get('payload',{}).get('receipt',{}).get('completed')]
    assert len(completed) == 1
    assert completed[0]['payload']['operation_id'] == 'invocation-write:attempt:1:tool:write-once'


@pytest.mark.asyncio
@pytest.mark.parametrize('proof', ['valid', 'missing'])
async def test_dns_failure_resumes_same_turn_without_repeating_completed_read_and_write(
    monkeypatch, tmp_path, proof
):
    """A3: a DNS-before-send failure on a later provider call uses the 6-attempt
    budget, resumes the same turn, and never replays the completed read/write;
    an unproven write makes the recovery fail honestly instead of replaying it."""
    from orchestrator.her_v2.audit import DurableAuditLog

    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0  # no real sleep in test
    registry = ToolRegistry(
        ['file_read', 'file_write'],
        tmp_path,
        tmp_path,
        {},
        audit_context={'request_id': 'req-dns-recovery'},
    )
    evidence = _EvidenceRecordingToolRegistry(
        registry,
        StageRequest(
            turn_id='turn-dns',
            request_ref='req-dns-recovery',
            invocation_id='invocation-dns',
            stage=Stage.EXECUTION,
            role='primary',
            attempt=1,
            goal='Read the canary then write once.',
            classification=None,
            effort=Effort.HIGH,
            allow_tools=True,
        ),
        audit_log=DurableAuditLog(
            tmp_path / 'dns-recovery.jsonl', tmp_path / 'dns-fallback.jsonl'
        ),
    )
    adapter.tool_registry = evidence
    (tmp_path / 'canary.txt').write_text('read me', encoding='utf-8')

    actual_execute = registry.execute
    executions = []

    async def execute_once(name, arguments, tool_call_id='', **kwargs):
        executions.append((name, tool_call_id))
        return await actual_execute(name, arguments, tool_call_id, **kwargs)

    monkeypatch.setattr(registry, 'execute', execute_once)
    actual_evidence_execute = evidence.execute

    async def execute_with_proof(name, arguments, tool_call_id='', **kwargs):
        result = await actual_evidence_execute(name, arguments, tool_call_id, **kwargs)
        if proof == 'missing' and name == 'file_write':
            result.details.pop('continuation_checkpoint', None)
        return result

    monkeypatch.setattr(evidence, 'execute', execute_with_proof)

    seen = []
    observed_provider_calls = []
    adapter.set_provider_call_observer(observed_provider_calls.append)

    async def provider(payload, headers, callback):
        seen.append(json.dumps(payload['messages'], sort_keys=True))
        if len(seen) == 1:
            return _APIResult(
                '',
                [
                    {
                        'id': 'read-1',
                        'type': 'function',
                        'function': {
                            'name': 'file_read',
                            'arguments': json.dumps({'path': 'canary.txt'}),
                        },
                    },
                    {
                        'id': 'write-1',
                        'type': 'function',
                        'function': {
                            'name': 'file_write',
                            'arguments': json.dumps(
                                {'path': 'dns-write.txt', 'content': 'exactly once'}
                            ),
                        },
                    },
                ],
                'tool_calls',
            )
        if len(seen) == 2:
            error = httpx.ConnectError('name resolution failed')
            error.__cause__ = socket.gaierror(-2, 'Name or service not known')
            raise error
        return _APIResult('resumed', None, 'stop')

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-dns-recovery',
        on_stream_event=lambda event: asyncio.sleep(0),
    )

    # Neither the completed read nor the completed write is ever re-executed.
    assert executions == [('file_read', 'read-1'), ('file_write', 'write-1')]
    assert (tmp_path / 'dns-write.txt').read_text(encoding='utf-8') == 'exactly once'

    if proof == 'valid':
        assert response.is_success, response.error
        assert response.text == 'resumed'
        # Only the unfinished model request is repeated after the DNS outage.
        assert seen[1] == seen[2]
        assert response.stream_metadata['provider_transport_retry_count'] == 1
        assert response.stream_metadata['provider_local_recovery_limit'] == 3
        provider_calls = response.stream_metadata['meter']['provider_calls']
        assert provider_calls == observed_provider_calls
        assert [call['status'] for call in provider_calls] == [
            'completed',
            'failed_without_receipt',
            'completed',
        ]
        dns_call = provider_calls[1]
        assert dns_call['decision'] == 'retry_current_call_checkpoint'
        assert [call['retry_count'] for call in provider_calls] == [0, 0, 1]
        assert dns_call['effect_recovery'] == {
            'executed_tool_count': 2,
            'verified_read_count': 1,
            'unsafe_or_unverified_count': 1,
            'safe_current_call_continuation': True,
            'completed_checkpoint_count': 2,
            'continuation_scope': 'current_provider_call',
            'tools_replayed': False,
            'discarded_partial_draft': False,
        }
        assert provider_calls[-1]['recovery_kind'] == 'current_call_checkpoint'
    else:
        # A write whose checkpoint is absent must not be replayed on a DNS retry.
        assert not response.is_success
        assert len(seen) == 2
        assert response.error_code == 'PROVIDER_CONNECTION_FAILED'
        assert response.stream_metadata['provider_transport_retry_count'] == 0

    # The durable audit log holds exactly the completed read + write receipts.
    rows = [
        json.loads(line)
        for line in (tmp_path / 'dns-recovery.jsonl').read_text(encoding='utf-8').splitlines()
    ]
    completed = [
        row
        for row in rows
        if row.get('event') == 'tool_receipt'
        and row.get('payload', {}).get('receipt', {}).get('completed')
    ]
    assert len(completed) == 2
    operation_ids = {row['payload']['operation_id'] for row in completed}
    assert operation_ids == {
        'invocation-dns:attempt:1:tool:read-1',
        'invocation-dns:attempt:1:tool:write-1',
    }


@pytest.mark.asyncio
async def test_dns_failure_four_consecutive_then_success_keeps_single_write_budget(
    monkeypatch, tmp_path
):
    """A3: four consecutive DNS-before-send failures use the wide DNS retry
    window; the fifth submission succeeds; the completed write executes exactly
    once and the transport retry count matches the four failed attempts."""
    from orchestrator.her_v2.audit import DurableAuditLog

    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0  # no real sleep in test
    registry = ToolRegistry(
        ['file_read', 'file_write'],
        tmp_path,
        tmp_path,
        {},
        audit_context={'request_id': 'req-dns-four'},
    )
    evidence = _EvidenceRecordingToolRegistry(
        registry,
        StageRequest(
            turn_id='turn-dns-four',
            request_ref='req-dns-four',
            invocation_id='invocation-dns-four',
            stage=Stage.EXECUTION,
            role='primary',
            attempt=1,
            goal='Read the canary then write exactly once.',
            classification=None,
            effort=Effort.HIGH,
            allow_tools=True,
        ),
        audit_log=DurableAuditLog(
            tmp_path / 'dns-four.jsonl', tmp_path / 'dns-four-fallback.jsonl'
        ),
    )
    adapter.tool_registry = evidence
    (tmp_path / 'canary.txt').write_text('read me', encoding='utf-8')

    executions = []
    actual_execute = registry.execute

    async def execute_once(name, arguments, tool_call_id='', **kwargs):
        executions.append((name, tool_call_id))
        return await actual_execute(name, arguments, tool_call_id, **kwargs)

    monkeypatch.setattr(registry, 'execute', execute_once)

    seen = []
    observed_provider_calls = []
    adapter.set_provider_call_observer(observed_provider_calls.append)

    async def provider(payload, headers, callback):
        seen.append(json.dumps(payload['messages'], sort_keys=True))
        if len(seen) == 1:
            return _APIResult(
                '',
                [
                    {
                        'id': 'read-1',
                        'type': 'function',
                        'function': {
                            'name': 'file_read',
                            'arguments': json.dumps({'path': 'canary.txt'}),
                        },
                    },
                    {
                        'id': 'write-1',
                        'type': 'function',
                        'function': {
                            'name': 'file_write',
                            'arguments': json.dumps(
                                {'path': 'dns-four.txt', 'content': 'exactly once'}
                            ),
                        },
                    },
                ],
                'tool_calls',
            )
        if len(seen) in (2, 3, 4, 5):
            error = httpx.ConnectError('name resolution failed')
            error.__cause__ = socket.gaierror(-2, 'Name or service not known')
            raise error
        return _APIResult('resumed', None, 'stop')

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-dns-four',
        on_stream_event=lambda event: asyncio.sleep(0),
    )

    assert response.is_success, response.error
    assert response.text == 'resumed'
    assert executions == [('file_read', 'read-1'), ('file_write', 'write-1')]
    assert (tmp_path / 'dns-four.txt').read_text(encoding='utf-8') == 'exactly once'

    # Four failed submissions, then success on the fifth.
    assert response.stream_metadata['provider_transport_retry_count'] == 4
    assert response.stream_metadata['provider_local_recovery_limit'] == 3
    provider_calls = response.stream_metadata['meter']['provider_calls']
    assert provider_calls == observed_provider_calls
    assert [call['status'] for call in provider_calls] == [
        'completed',
        'failed_without_receipt',
        'failed_without_receipt',
        'failed_without_receipt',
        'failed_without_receipt',
        'completed',
    ]
    assert [call['retry_count'] for call in provider_calls] == [0, 0, 1, 2, 3, 4]
    # The completed write is never replayed across the four failed attempts.
    assert all(
        call['effect_recovery']['tools_replayed'] is False
        for call in provider_calls
        if 'effect_recovery' in call and call['effect_recovery']
    )


_PRESEND_CONNECT_EVENTS = [
    {'event': 'connection.connect_tcp.started', 'elapsed_ms': 2.049},
    {'event': 'connection.connect_tcp.failed', 'elapsed_ms': 21033.843},
]


def _presend_connect_error(
    *,
    phase='connection.connect_tcp.failed',
    events=None,
    message='All connection attempts failed',
):
    """Build the exact ConnectError shape recorded in the 2026-11-30 incident.

    The bounded phase trace comes from the real ``_trace_provider_request``
    hook in production; here it is attached directly so the shape matches the
    persisted evidence (``phase = connection.connect_tcp.failed``).
    """
    request = httpx.Request('POST', 'https://api.deepseek.com/v1/chat/completions')
    if phase is not None:
        request.extensions['hashi_network_trace'] = {
            'phase': phase,
            'events': _PRESEND_CONNECT_EVENTS if events is None else events,
            'evidence_limited': False,
        }
    return httpx.ConnectError(message, request=request)


def _read_then_write_tool_calls(write_path='tcp-write.txt'):
    return [
        {
            'id': 'read-1',
            'type': 'function',
            'function': {'name': 'file_read', 'arguments': json.dumps({'path': 'canary.txt'})},
        },
        {
            'id': 'write-1',
            'type': 'function',
            'function': {
                'name': 'file_write',
                'arguments': json.dumps({'path': write_path, 'content': 'exactly once'}),
            },
        },
    ]


@pytest.mark.asyncio
async def test_tcp_connect_phase_trace_is_the_only_proof_of_a_pre_send_failure():
    """Only a ConnectError whose own phase trace stops at the TCP handshake
    inherits the wider pre-send window; TLS, sending and non-ConnectError
    failures keep the default budget."""
    from adapters.openrouter_api import (
        _is_presend_failure_before_send,
        _is_tcp_connect_failure_before_send,
        _provider_call_transport_retry_limit,
        _trace_provider_request,
    )

    async def connect_tcp_only(request):
        trace = request.extensions['trace']
        await trace('connection.connect_tcp.started', {'host': 'provider.invalid'})
        await trace('connection.connect_tcp.failed', {})
        raise httpx.ConnectError('All connection attempts failed', request=request)

    async def after_tcp(request):
        trace = request.extensions['trace']
        await trace('connection.connect_tcp.started', {'host': 'provider.invalid'})
        await trace('connection.connect_tcp.complete', {})
        await trace('connection.start_tls.started', {})
        await trace('connection.start_tls.failed', {})
        raise httpx.ConnectError('tls handshake failed', request=request)

    adapter = SimpleNamespace(
        TRANSIENT_PROVIDER_CALL_RETRIES=3,
        TRANSIENT_PROVIDER_CALL_DNS_RETRIES=6,
    )

    async def capture(transport):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(transport),
            event_hooks={'request': [_trace_provider_request]},
        ) as client:
            with pytest.raises(httpx.ConnectError) as raised:
                await client.post('https://provider.invalid', json={})
        return raised.value

    genuine = await capture(connect_tcp_only)
    assert genuine.request.extensions['hashi_network_trace']['phase'] == (
        'connection.connect_tcp.failed'
    )
    assert _is_tcp_connect_failure_before_send(genuine) is True
    assert _provider_call_transport_retry_limit(adapter, genuine) == 6

    tls_failed = await capture(after_tcp)
    assert _is_tcp_connect_failure_before_send(tls_failed) is False
    assert _provider_call_transport_retry_limit(adapter, tls_failed) == 3

    # Same phase, but retained events prove request bytes already moved.
    stale_phase = _presend_connect_error(
        events=[
            {'event': 'connection.connect_tcp.started', 'elapsed_ms': 1.0},
            {'event': 'http11.send_request_headers.started', 'elapsed_ms': 2.0},
            {'event': 'connection.connect_tcp.failed', 'elapsed_ms': 3.0},
        ]
    )
    assert _is_tcp_connect_failure_before_send(stale_phase) is False
    assert _provider_call_transport_retry_limit(adapter, stale_phase) == 3

    # No trace at all: the stage is unknown, so the default budget applies.
    unknown_stage = _presend_connect_error(phase=None)
    assert _is_tcp_connect_failure_before_send(unknown_stage) is False
    assert _provider_call_transport_retry_limit(adapter, unknown_stage) == 3

    # A read failure is not a pre-send failure even on the same phase trace.
    read_error = httpx.ReadError('', request=unknown_stage.request)
    assert _is_presend_failure_before_send(read_error) is False
    assert _provider_call_transport_retry_limit(adapter, read_error) == 3

    # A TLS-classified ConnectError never qualifies, even with the TCP phase.
    tls_token = _presend_connect_error(message='SSL certificate verify failed')
    assert _is_tcp_connect_failure_before_send(tls_token) is False

    # DNS-before-send keeps its existing window (regression guard).
    dns_error = httpx.ConnectError('name resolution failed')
    dns_error.__cause__ = socket.gaierror(-2, 'Name or service not known')
    assert _is_presend_failure_before_send(dns_error) is True
    assert _provider_call_transport_retry_limit(adapter, dns_error) == 6


@pytest.mark.asyncio
async def test_tcp_connect_failure_before_send_resumes_turn_with_wide_window(
    monkeypatch, tmp_path
):
    """Four consecutive pre-send TCP connect failures (the 2026-11-30 shape)
    must survive a short broadband outage: the turn resumes, the completed read
    and write are never replayed, and the retry count exceeds the default
    three-attempt budget."""
    from orchestrator.her_v2.audit import DurableAuditLog

    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    registry = ToolRegistry(
        ['file_read', 'file_write'],
        tmp_path,
        tmp_path,
        {},
        audit_context={'request_id': 'req-tcp-four'},
    )
    evidence = _EvidenceRecordingToolRegistry(
        registry,
        StageRequest(
            turn_id='turn-tcp-four',
            request_ref='req-tcp-four',
            invocation_id='invocation-tcp-four',
            stage=Stage.EXECUTION,
            role='primary',
            attempt=1,
            goal='Read the canary then write exactly once.',
            classification=None,
            effort=Effort.HIGH,
            allow_tools=True,
        ),
        audit_log=DurableAuditLog(
            tmp_path / 'tcp-four.jsonl', tmp_path / 'tcp-four-fallback.jsonl'
        ),
    )
    adapter.tool_registry = evidence
    (tmp_path / 'canary.txt').write_text('read me', encoding='utf-8')

    executions = []
    actual_execute = registry.execute

    async def execute_once(name, arguments, tool_call_id='', **kwargs):
        executions.append((name, tool_call_id))
        return await actual_execute(name, arguments, tool_call_id, **kwargs)

    monkeypatch.setattr(registry, 'execute', execute_once)

    seen = []

    async def provider(payload, headers, callback, **_kwargs):
        seen.append(json.dumps(payload['messages'], sort_keys=True))
        if len(seen) == 1:
            return _APIResult('', _read_then_write_tool_calls(), 'tool_calls')
        if len(seen) in (2, 3, 4, 5):
            raise _presend_connect_error()
        return _APIResult('resumed', None, 'stop')

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-four',
        on_stream_event=lambda event: asyncio.sleep(0),
    )

    assert response.is_success, response.error
    assert response.text == 'resumed'
    assert executions == [('file_read', 'read-1'), ('file_write', 'write-1')]
    assert (tmp_path / 'tcp-write.txt').read_text(encoding='utf-8') == 'exactly once'
    # Only the unfinished model request is repeated after the outage.
    assert seen[1] == seen[2] == seen[3] == seen[4]
    assert response.stream_metadata['provider_transport_retry_count'] == 4
    # The default repair-limited budget is still three; the wide pre-send
    # window is what allowed the fourth retry.
    assert response.stream_metadata['provider_local_recovery_limit'] == 3
    provider_calls = response.stream_metadata['meter']['provider_calls']
    assert [call['retry_count'] for call in provider_calls] == [0, 0, 1, 2, 3, 4]
    assert all(
        call['effect_recovery']['tools_replayed'] is False
        for call in provider_calls
        if 'effect_recovery' in call and call['effect_recovery']
    )


async def _tcp_retry_turn(monkeypatch, tmp_path, *, request_id, delay_s=0.0):
    """Build the HERV3 turn shape (checkpointed read+write) used by the
    pre-send retry tests; returns (adapter, registry, executions)."""
    from orchestrator.her_v2.audit import DurableAuditLog

    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = delay_s
    registry = ToolRegistry(
        ['file_read', 'file_write'],
        tmp_path,
        tmp_path,
        {},
        audit_context={'request_id': request_id},
    )
    evidence = _EvidenceRecordingToolRegistry(
        registry,
        StageRequest(
            turn_id=f'turn-{request_id}',
            request_ref=request_id,
            invocation_id=f'invocation-{request_id}',
            stage=Stage.EXECUTION,
            role='primary',
            attempt=1,
            goal='Read the canary then write exactly once.',
            classification=None,
            effort=Effort.HIGH,
            allow_tools=True,
        ),
        audit_log=DurableAuditLog(
            tmp_path / f'{request_id}.jsonl', tmp_path / f'{request_id}-fallback.jsonl'
        ),
    )
    adapter.tool_registry = evidence
    (tmp_path / 'canary.txt').write_text('read me', encoding='utf-8')

    executions = []
    actual_execute = registry.execute

    async def execute_once(name, arguments, tool_call_id='', **kwargs):
        executions.append((name, tool_call_id))
        return await actual_execute(name, arguments, tool_call_id, **kwargs)

    monkeypatch.setattr(registry, 'execute', execute_once)
    return adapter, registry, executions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'error_factory',
    [
        pytest.param(lambda: _presend_connect_error(phase=None), id='stage-unknown'),
        pytest.param(
            lambda: _presend_connect_error(phase='connection.start_tls.failed'),
            id='after-tcp',
        ),
        pytest.param(
            lambda: httpx.RemoteProtocolError('peer closed after request body'),
            id='request-may-have-been-sent',
        ),
    ],
)
async def test_unproven_transport_failures_keep_the_default_retry_budget(
    monkeypatch, tmp_path, error_factory
):
    """The same turn that survives four proven pre-send failures must stop
    after the ordinary three-attempt budget when the stage is not proven."""
    adapter, _registry, executions = await _tcp_retry_turn(
        monkeypatch, tmp_path, request_id='req-tcp-default'
    )
    seen = []

    async def provider(payload, headers, callback):
        seen.append(json.dumps(payload['messages'], sort_keys=True))
        if len(seen) == 1:
            return _APIResult(
                '', _read_then_write_tool_calls('tcp-default.txt'), 'tool_calls'
            )
        raise error_factory()

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-default',
        on_stream_event=lambda event: asyncio.sleep(0),
    )

    assert not response.is_success
    assert response.stream_metadata['provider_transport_retry_count'] == 3
    assert response.stream_metadata['provider_local_recovery_limit'] == 3
    assert executions == [('file_read', 'read-1'), ('file_write', 'write-1')]


@pytest.mark.asyncio
async def test_unproven_tool_effects_still_block_the_wide_presend_window(
    monkeypatch, tmp_path
):
    """The wider window never overrides the existing effect-proof invariant.

    A turn whose completed Tools carry no checkpoint or verified-read receipt
    cannot be resubmitted at all, even when the TCP phase trace proves the
    request never left the host.  This is the deliberate boundary of the
    minimal fix: only the retry budget is widened, never the safety gate.
    """
    adapter = _adapter(tmp_path)  # _DummyToolRegistry: no receipts/checkpoints
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    seen = []

    async def provider(payload, headers, callback):
        seen.append(json.dumps(payload['messages'], sort_keys=True))
        if len(seen) == 1:
            return _APIResult('', _read_then_write_tool_calls('tcp-blocked.txt'), 'tool_calls')
        raise _presend_connect_error()

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-blocked',
        on_stream_event=lambda event: asyncio.sleep(0),
    )

    assert not response.is_success
    assert response.stream_metadata['provider_transport_retry_count'] == 0
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_tcp_connect_retry_backoff_stops_immediately_on_cancel(monkeypatch, tmp_path):
    """A cancel signal during the widened pre-send backoff must stop at once,
    without another provider submission or a full backoff sleep."""
    adapter, _registry, _executions = await _tcp_retry_turn(
        monkeypatch, tmp_path, request_id='req-tcp-cancel', delay_s=30.0
    )
    seen = []

    async def provider(payload, headers, callback):
        seen.append(json.dumps(payload['messages'], sort_keys=True))
        if len(seen) == 1:
            return _APIResult('', _read_then_write_tool_calls('tcp-cancel.txt'), 'tool_calls')
        raise _presend_connect_error()

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    task = asyncio.create_task(
        adapter.generate_response(
            'Read then write once', 'req-tcp-cancel',
            on_stream_event=lambda event: asyncio.sleep(0),
        )
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    while len(seen) < 2 and loop.time() < deadline:
        await asyncio.sleep(0.01)
    assert len(seen) == 2
    await asyncio.sleep(0.05)  # let the failing attempt enter its backoff

    cancelled_at = loop.time()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert loop.time() - cancelled_at < 5.0
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_presend_tcp_window_bounds_connect_attempts_and_backoff(
    monkeypatch, tmp_path
):
    """The widened pre-send window is wall-clock bounded.

    Replaying the 2026-11-30 shape - a 21 s TCP connect per attempt - the
    path must stop near the 90 s budget instead of stacking six retries plus
    backoff into minutes, and every retried connect is capped to whatever the
    window has left.  The retry *count* allowed by the card is unchanged; only
    the attempts after the budget runs out never happen.
    """
    import adapters.openrouter_api as api

    adapter, _registry, _executions = await _tcp_retry_turn(
        monkeypatch, tmp_path, request_id='req-tcp-window', delay_s=1.0
    )
    adapter.TRANSIENT_PROVIDER_CALL_PRESEND_TCP_WINDOW_S = 90.0

    clock = {'now': 1000.0}
    monkeypatch.setattr(api, '_presend_monotonic', lambda: clock['now'])
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        clock['now'] += float(seconds)
        await real_sleep(0)

    monkeypatch.setattr(api.asyncio, 'sleep', fake_sleep)

    seen = []
    connect_caps = []

    async def provider(payload, headers, callback, *, presend_connect_deadline=None):
        seen.append(len(seen) + 1)
        if len(seen) == 1:
            return _APIResult(
                '', _read_then_write_tool_calls('tcp-window.txt'), 'tool_calls'
            )
        cap = api._presend_connect_timeout_s(
            presend_connect_deadline, float(adapter.PROCESS_TIMEOUT_SEC)
        )
        connect_caps.append(cap)
        clock['now'] += 21.0 if cap is None else min(21.0, float(cap))
        raise _presend_connect_error()

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-window',
        on_stream_event=lambda event: real_sleep(0),
    )

    assert not response.is_success
    # Six retries are allowed by count; the clock stops this at four.
    assert response.stream_metadata['provider_transport_retry_count'] == 4
    assert len(seen) == 6
    # First failure at t+21; the window then bounds connects plus backoff.
    assert clock['now'] - 1000.0 <= 21.0 + 90.0 + 1.0
    # The first failure carries no cap; every retried connect does, and each
    # one is strictly inside the remaining budget.
    assert connect_caps[0] is None
    assert all(0.0 < cap <= 90.0 for cap in connect_caps[1:])
    assert min(connect_caps[1:]) < 21.0


@pytest.mark.asyncio
async def test_presend_tcp_window_still_resumes_within_the_budget(
    monkeypatch, tmp_path
):
    """A short outage that fits the window still resumes the same turn."""
    import adapters.openrouter_api as api

    adapter, _registry, executions = await _tcp_retry_turn(
        monkeypatch, tmp_path, request_id='req-tcp-window-resume', delay_s=1.0
    )
    adapter.TRANSIENT_PROVIDER_CALL_PRESEND_TCP_WINDOW_S = 90.0

    clock = {'now': 5000.0}
    monkeypatch.setattr(api, '_presend_monotonic', lambda: clock['now'])
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        clock['now'] += float(seconds)
        await real_sleep(0)

    monkeypatch.setattr(api.asyncio, 'sleep', fake_sleep)

    seen = []

    async def provider(payload, headers, callback, *, presend_connect_deadline=None):
        seen.append(len(seen) + 1)
        if len(seen) == 1:
            return _APIResult(
                '',
                _read_then_write_tool_calls('tcp-window-resume.txt'),
                'tool_calls',
            )
        if len(seen) <= 3:
            cap = api._presend_connect_timeout_s(
                presend_connect_deadline, float(adapter.PROCESS_TIMEOUT_SEC)
            )
            clock['now'] += 21.0 if cap is None else min(21.0, float(cap))
            raise _presend_connect_error()
        return _APIResult('resumed', None, 'stop')

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-window-resume',
        on_stream_event=lambda event: real_sleep(0),
    )

    assert response.is_success, response.error
    assert response.text == 'resumed'
    assert executions == [('file_read', 'read-1'), ('file_write', 'write-1')]
    assert (tmp_path / 'tcp-window-resume.txt').read_text(encoding='utf-8') == (
        'exactly once'
    )
    assert response.stream_metadata['provider_transport_retry_count'] == 2
    assert clock['now'] - 5000.0 < 90.0


@pytest.mark.asyncio
async def test_presend_connect_cap_reaches_the_httpx_request(tmp_path, monkeypatch):
    """The capped connect timeout is the one httpx actually receives, and the
    read/write phases keep the ordinary timeout."""
    import adapters.openrouter_api as api

    adapter = _adapter(tmp_path)
    observed = {}

    async def handler(request):
        observed.update(dict(request.extensions.get('timeout') or {}))
        return httpx.Response(
            200,
            json={
                'id': 'resp-1',
                'choices': [
                    {
                        'message': {'role': 'assistant', 'content': 'ok'},
                        'finish_reason': 'stop',
                    }
                ],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
            },
            request=request,
        )

    clock = {'now': 1000.0}
    monkeypatch.setattr(api, '_presend_monotonic', lambda: clock['now'])

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await adapter._call_api_once(
            {}, {}, None, presend_connect_deadline=clock['now'] + 7.5
        )
    finally:
        await adapter.client.aclose()

    assert result.text == 'ok'
    assert observed['connect'] == pytest.approx(7.5)
    # A connection that succeeds keeps the ordinary response timeout.
    assert observed['read'] == pytest.approx(float(adapter.PROCESS_TIMEOUT_SEC))
    assert observed['write'] == pytest.approx(float(adapter.PROCESS_TIMEOUT_SEC))

    # The cap also bites below the client-wide default...
    observed.clear()
    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await adapter._call_api_once(
            {}, {}, None, presend_connect_deadline=clock['now'] + 0.5
        )
        observed_capped = dict(observed)
        observed.clear()
        # ...and a later call that carries no deadline goes back to the
        # client-wide default: the cap is never retained on the adapter.
        await adapter._call_api_once({}, {}, None)
    finally:
        await adapter.client.aclose()

    assert observed_capped['connect'] == pytest.approx(0.5)
    assert observed['connect'] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_presend_connect_timeout_does_not_reopen_an_unbounded_attempt(
    monkeypatch, tmp_path
):
    """A capped connect attempt that times out must end the episode.

    ``httpx.ConnectTimeout`` is not a ``ConnectError``; before the fix it
    dropped the window and re-entered the ordinary budget, sending a further
    request with the full 1800 s connect timeout.
    """
    import adapters.openrouter_api as api

    adapter, _registry, _executions = await _tcp_retry_turn(
        monkeypatch, tmp_path, request_id='req-tcp-timeout', delay_s=1.0
    )
    adapter.TRANSIENT_PROVIDER_CALL_PRESEND_TCP_WINDOW_S = 90.0

    clock = {'now': 1000.0}
    monkeypatch.setattr(api, '_presend_monotonic', lambda: clock['now'])
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        clock['now'] += float(seconds)
        await real_sleep(0)

    monkeypatch.setattr(api.asyncio, 'sleep', fake_sleep)

    seen = []
    caps = []

    async def provider(payload, headers, callback, *, presend_connect_deadline=None):
        seen.append(len(seen) + 1)
        if len(seen) == 1:
            return _APIResult(
                '', _read_then_write_tool_calls('tcp-timeout.txt'), 'tool_calls'
            )
        cap = api._presend_connect_timeout_s(
            presend_connect_deadline, float(adapter.PROCESS_TIMEOUT_SEC)
        )
        caps.append(cap)
        if cap is None:
            # The 2026-11-30 shape: the first proven failure arrives after 21 s.
            clock['now'] += 21.0
            raise _presend_connect_error()
        # The capped connect waits out its whole allowance, then times out -
        # which lands exactly on the window deadline.
        clock['now'] += float(cap)
        raise httpx.ConnectTimeout(
            'connect timed out', request=httpx.Request('POST', 'https://x/')
        )

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-timeout',
        on_stream_event=lambda event: real_sleep(0),
    )

    assert not response.is_success
    # The window, not the retry count, ends the episode: the ConnectTimeout on
    # the deadline produces no further submission, and no attempt is ever made
    # with an uncapped connect timeout after the window opens.
    assert len(seen) == 3
    assert caps[0] is None
    assert caps[1] == pytest.approx(89.0, abs=1.5)
    assert clock['now'] - 1000.0 <= 21.0 + 90.0 + 1.5


@pytest.mark.asyncio
async def test_presend_window_is_rechecked_before_the_request_is_submitted(
    monkeypatch, tmp_path
):
    """A backoff that wakes up past the deadline must not submit again."""
    import adapters.openrouter_api as api

    adapter, _registry, _executions = await _tcp_retry_turn(
        monkeypatch, tmp_path, request_id='req-tcp-late', delay_s=1.0
    )
    adapter.TRANSIENT_PROVIDER_CALL_PRESEND_TCP_WINDOW_S = 5.0

    clock = {'now': 2000.0}
    monkeypatch.setattr(api, '_presend_monotonic', lambda: clock['now'])
    real_sleep = asyncio.sleep

    async def slow_sleep(seconds):
        # The event loop wakes up far later than asked.
        clock['now'] += 30.0
        await real_sleep(0)

    monkeypatch.setattr(api.asyncio, 'sleep', slow_sleep)

    seen = []

    async def provider(payload, headers, callback, **_kwargs):
        seen.append(len(seen) + 1)
        if len(seen) == 1:
            return _APIResult(
                '', _read_then_write_tool_calls('tcp-late.txt'), 'tool_calls'
            )
        raise _presend_connect_error()

    monkeypatch.setattr(adapter, '_stream_api_once', provider)
    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-late',
        on_stream_event=lambda event: real_sleep(0),
    )

    assert not response.is_success
    # Two submissions only: the retry after the late wake-up never happens.
    assert len(seen) == 2
    assert response.stream_metadata['provider_transport_retry_count'] == 1


@pytest.mark.asyncio
async def test_presend_window_never_leaks_into_the_next_request(
    monkeypatch, tmp_path
):
    """The connect cap lives only in the pending attempt.

    A widened episode that ends without submitting (here: cancelled during the
    backoff) must leave the adapter exactly as it found it, so the next, wholly
    unrelated request still gets the ordinary client-wide connect timeout
    instead of inheriting what was left of a dead window.
    """
    import adapters.openrouter_api as api

    adapter, _registry, _executions = await _tcp_retry_turn(
        monkeypatch, tmp_path, request_id='req-tcp-leak', delay_s=0.0
    )
    seen = []

    async def provider(payload, headers, callback, **_kwargs):
        seen.append(len(seen) + 1)
        if len(seen) == 1:
            return _APIResult(
                '', _read_then_write_tool_calls('tcp-leak.txt'), 'tool_calls'
            )
        raise _presend_connect_error()

    monkeypatch.setattr(adapter, '_stream_api_once', provider)

    def before_provider_call():
        # Preparation for the retried attempt fails before it is submitted.
        if len(seen) >= 2:
            raise RuntimeError('request preparation failed')

    response = await adapter.generate_response(
        'Read then write once', 'req-tcp-leak',
        on_stream_event=lambda event: asyncio.sleep(0),
        before_provider_call=before_provider_call,
    )
    assert not response.is_success

    # Nothing about the abandoned window survives on the adapter...
    assert not hasattr(adapter, '_presend_connect_timeout_s')
    # ...so a fresh, unrelated request gets the ordinary connect timeout.
    observed = {}

    async def handler(request):
        observed.update(dict(request.extensions.get('timeout') or {}))
        return httpx.Response(
            200,
            json={
                'id': 'resp-after-window',
                'choices': [
                    {
                        'message': {'role': 'assistant', 'content': 'ok'},
                        'finish_reason': 'stop',
                    }
                ],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
            },
            request=request,
        )

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await adapter._call_api_once({}, {}, None)
    finally:
        await adapter.client.aclose()

    assert result.text == 'ok'
    assert observed['connect'] == pytest.approx(5.0)
    assert observed['connect'] != pytest.approx(
        float(adapter.TRANSIENT_PROVIDER_CALL_PRESEND_TCP_WINDOW_S)
    )


def test_presend_window_helpers_stay_inert_without_a_deadline(monkeypatch):
    """Outside a proven TCP episode nothing is capped."""
    import adapters.openrouter_api as api

    assert api._presend_window_remaining(None) is None
    assert api._presend_connect_timeout_s(None, 1800.0) is None

    monkeypatch.setattr(api, '_presend_monotonic', lambda: 100.0)
    # The cap never exceeds the ordinary request timeout.
    assert api._presend_connect_timeout_s(100.0 + 5000.0, 1800.0) == 1800.0
    assert api._presend_connect_timeout_s(100.0 + 4.0, 1800.0) == 4.0


@pytest.mark.asyncio
async def test_network_failure_records_actual_phase_and_sanitised_cause_chain(tmp_path):
    from adapters.openrouter_api import _trace_provider_request, _trace_provider_response
    async def transport(request):
        trace = request.extensions['trace']
        await trace('connection.connect_tcp.started', {})
        await trace('connection.connect_tcp.failed', {})
        try:
            raise ConnectionResetError(10054, 'connection reset')
        except ConnectionResetError as cause:
            raise httpx.ReadError('', request=request) from cause
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport),
            event_hooks={'request':[_trace_provider_request], 'response':[_trace_provider_response]}) as client:
        with pytest.raises(httpx.ReadError) as raised:
            await client.post('https://provider.invalid', headers={'Authorization':'Bearer secret-canary'}, json={})
    failure = _backend_failure_response(raised.value, duration_ms=1)
    assert failure.error, 'A blank transport exception still needs a meaningful public failure'
    detail = failure.stream_metadata['provider_http_failure']
    assert [row['type'] for row in detail['exception_chain']] == ['ReadError', 'ConnectionResetError']
    assert detail['exception_chain'][1]['errno'] == 10054
    assert detail['network_trace']['phase'] == 'connection.connect_tcp.failed'
    assert len(detail['network_trace']['events']) == 2
    assert detail['network_trace']['events'][1]['elapsed_ms'] >= 0
    assert 'secret-canary' not in json.dumps(detail)


@pytest.mark.asyncio
async def test_deepseek_discards_internal_partial_draft_only_after_verified_reads(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    seen_messages = []
    tool_calls = [{
        "id": "call_read",
        "type": "function",
        "function": {"name": "file_list", "arguments": '{"path": "."}'},
    }]

    async def execute_verified_read(tool_name, arguments, tool_call_id=""):
        adapter.tool_registry.calls.append((tool_name, arguments, tool_call_id))
        digest = hashlib.sha256(b"tool output").hexdigest()
        return ToolResult(
            tool_call_id=tool_call_id,
            output="tool output",
            details={
                "receipt_completed": True,
                "receipt_status": "success",
                "effect_receipt": {
                    "kind": "read",
                    "tool_name": tool_name,
                    "evidence_ref": f"tool:{tool_call_id}:sha256:{digest}",
                    "revision": f"sha256:{digest}",
                },
            },
        )

    async def fake_stream(payload, headers, on_stream_event):
        seen_messages.append(repr(payload["messages"]))
        if len(seen_messages) == 1:
            return _APIResult("", tool_calls, "tool_calls")
        if len(seen_messages) == 2:
            await on_stream_event(StreamEvent(kind=KIND_TEXT_DELTA, summary="draft"))
            raise httpx.RemoteProtocolError("peer closed after internal draft")
        return _APIResult("complete answer", None, "stop")

    monkeypatch.setattr(adapter.tool_registry, "execute", execute_verified_read)
    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    response = await adapter.generate_response(
        "inspect files",
        "req-read-partial-continuation",
        on_stream_event=lambda _event: asyncio.sleep(0),
    )

    assert response.is_success is True
    assert response.text == "complete answer"
    assert len(seen_messages) == 3
    assert seen_messages[1] == seen_messages[2]
    assert len(adapter.tool_registry.calls) == 1
    failed_call = response.stream_metadata["meter"]["provider_calls"][1]
    assert failed_call["decision"] == "retry_verified_read_only_continuation"
    assert failed_call["effect_recovery"]["discarded_partial_draft"] is True
    assert failed_call["effect_recovery"]["tools_replayed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "effect_receipt"),
    [
        (
            "file_write",
            {"path": "state.txt", "content": "changed"},
            {
                "kind": "write",
                "tool_name": "file_write",
                "evidence_ref": f"tool:call_effect:sha256:{'a' * 64}",
                "revision": f"sha256:{'a' * 64}",
                "readback": True,
            },
        ),
        ("shell", {"command": "git status --short"}, None),
        ("background_job_start", {"command": "work"}, None),
    ],
)
async def test_deepseek_never_continues_after_write_unknown_or_background_effect(
    monkeypatch,
    tmp_path,
    tool_name,
    arguments,
    effect_receipt,
):
    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    calls = 0
    tool_calls = [{
        "id": "call_effect",
        "type": "function",
        "function": {"name": tool_name, "arguments": json.dumps(arguments)},
    }]

    async def execute_effect(name, received, tool_call_id=""):
        adapter.tool_registry.calls.append((name, received, tool_call_id))
        return ToolResult(
            tool_call_id=tool_call_id,
            output="effect completed",
            details={
                "receipt_completed": True,
                "receipt_status": "success",
                **({"effect_receipt": effect_receipt} if effect_receipt else {}),
            },
        )

    async def fake_stream(payload, headers, on_stream_event):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _APIResult("", tool_calls, "tool_calls")
        raise httpx.RemoteProtocolError("peer closed after tool result")

    monkeypatch.setattr(adapter.tool_registry, "execute", execute_effect)
    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    response = await adapter.generate_response(
        "perform task",
        f"req-block-{tool_name}",
        on_stream_event=lambda _event: asyncio.sleep(0),
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_INCOMPLETE_STREAM"
    assert calls == 2
    assert len(adapter.tool_registry.calls) == 1
    failed_call = response.stream_metadata["meter"]["provider_calls"][-1]
    assert failed_call["decision"] == "return_provider_failure"
    assert failed_call["effect_recovery"]["safe_current_call_continuation"] is False
    assert failed_call["effect_recovery"]["unsafe_or_unverified_count"] == 1


@pytest.mark.asyncio
async def test_deepseek_does_not_retry_after_partial_answer_text(monkeypatch, tmp_path):
    adapter = _adapter(tmp_path)
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    calls = 0

    async def fake_stream(payload, headers, on_stream_event):
        nonlocal calls
        calls += 1
        await on_stream_event(StreamEvent(kind=KIND_TEXT_DELTA, summary="partial"))
        raise httpx.RemoteProtocolError("peer closed after answer text")

    async def capture(_event):
        return None

    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    response = await adapter.generate_response(
        "answer",
        "req-partial-text",
        on_stream_event=capture,
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_INCOMPLETE_STREAM"
    assert response.stream_metadata["provider_transport_retry_count"] == 0
    assert calls == 1


@pytest.mark.asyncio
async def test_deepseek_stream_waits_for_reasoning_capture_before_returning(tmp_path):
    adapter = _adapter(tmp_path)

    class _StreamResponse:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"reasoning_content":"reason first"}}]}'
            yield (
                'data: {"choices":[{"delta":{"content":"result text"},'
                '"finish_reason":"stop"}],"usage":{"prompt_tokens":2,'
                '"completion_tokens":3,"prompt_cache_hit_tokens":1,'
                '"prompt_cache_miss_tokens":1}}'
            )
            yield "data: [DONE]"

    class _StreamContext:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())
    events = []

    async def capture(event):
        await asyncio.sleep(0.01)
        events.append((event.kind, event.raw_delta or event.summary))

    result = await adapter._stream_api_once({}, {}, capture)

    assert result.text == "result text"
    assert result.reasoning_content == "reason first"
    assert result.prompt_cache_hit_tokens == 1
    assert result.prompt_cache_miss_tokens == 1
    assert events == [
        ("thinking", "reason first"),
        ("text_delta", "result text"),
    ]


@pytest.mark.asyncio
async def test_interrupted_stream_audits_partial_protocol_before_return(tmp_path):
    adapter = _adapter(tmp_path)
    observed = []
    adapter.set_provider_call_observer(observed.append)

    class _StreamResponse:
        headers = {"x-request-id": "wire-partial-1"}

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield (
                'data: {"id":"completion-partial-1","choices":['
                '{"delta":{"content":"partial"},"finish_reason":null}]}'
            )
            raise httpx.RemoteProtocolError("wire ended")

    class _StreamContext:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())

    async def capture(_event):
        return None

    response = await adapter.generate_response(
        "answer",
        "req-partial-protocol",
        on_stream_event=capture,
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_INCOMPLETE_STREAM"
    assert len(observed) == 1
    assert observed[0]["status"] == "failed_after_partial_response"
    assert observed[0]["provider_response_id"] == "completion-partial-1"
    assert observed[0]["transport_request_id"] == "wire-partial-1"
    assert observed[0]["raw_finish_reason_present"] is False
    assert observed[0]["finish_reason_source"] == "provider_null"
    assert observed[0]["text_length"] == 7
    assert observed[0]["transport_complete"] is False
    assert observed[0]["stream_truncated"] is True
    assert observed[0]["decision"] == "return_provider_failure"


@pytest.mark.asyncio
async def test_cancelled_stream_audits_observed_tool_fragment_without_execution(
    tmp_path,
):
    adapter = _adapter(tmp_path)
    observed = []
    adapter.set_provider_call_observer(observed.append)

    class _StreamResponse:
        headers = {"x-request-id": "wire-cancelled-1"}

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield (
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
                '"id":"call-cancelled","type":"function","function":'
                '{"name":"file_list","arguments":"{\\"path\\":"}}]}}]}'
            )
            raise asyncio.CancelledError

    class _StreamContext:
        async def __aenter__(self):
            return _StreamResponse()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    adapter.client = SimpleNamespace(stream=lambda *args, **kwargs: _StreamContext())

    async def capture(_event):
        return None

    with pytest.raises(asyncio.CancelledError):
        await adapter.generate_response(
            "inspect",
            "req-cancelled-protocol",
            on_stream_event=capture,
        )

    assert adapter.tool_registry.calls == []
    assert len(observed) == 1
    assert observed[0]["status"] == "cancelled"
    assert observed[0]["decision"] == "cancel"
    assert observed[0]["transport_state"] == "cancelled"
    assert observed[0]["tool_calls"][0]["id"] == "call-cancelled"
    assert observed[0]["tool_calls"][0]["complete"] is False


def _typed_stream_inactivity_timeout(*, meaningful_response_started: bool):
    from adapters.openrouter_api import _ProviderStreamInactivityGuard

    guard = _ProviderStreamInactivityGuard(timeout_s=300.0)
    guard.meaningful_response_started = bool(meaningful_response_started)
    # Deterministic: the guard has already consumed its read-wait budget, so
    # the real detector raises its typed timeout without waiting for 300s.
    guard.waited_without_meaningful_s = guard.timeout_s
    return guard._timeout_error(SimpleNamespace())


def _checkpoint_evidence_registry(tmp_path, *, request_id: str, invocation_id: str, tools):
    from orchestrator.her_v2.audit import DurableAuditLog

    base = ToolRegistry(
        list(tools),
        tmp_path,
        tmp_path,
        {},
        audit_context={"request_id": request_id},
    )
    return _EvidenceRecordingToolRegistry(
        base,
        StageRequest(
            turn_id=f"turn-{invocation_id}",
            request_ref=request_id,
            invocation_id=invocation_id,
            stage=Stage.EXECUTION,
            role="primary",
            attempt=1,
            goal="Exercise the bounded stream-timeout continuation.",
            classification=None,
            effort=Effort.HIGH,
            allow_tools=True,
        ),
        audit_log=DurableAuditLog(
            tmp_path / "recovery.jsonl", tmp_path / "fallback.jsonl"
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meaningful_response_started",
    [True, False],
    ids=["stream-idle", "response-start"],
)
async def test_herv3_stream_inactivity_timeout_continues_from_completed_checkpoints(
    monkeypatch, tmp_path, meaningful_response_started
):
    from orchestrator.flexible_backend_registry import public_backend_engine

    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    observed_calls = []
    adapter.set_provider_call_observer(observed_calls.append)
    evidence = _checkpoint_evidence_registry(
        tmp_path,
        request_id="req-stream-checkpoint",
        invocation_id="invocation-stream",
        tools=["file_read", "file_write"],
    )
    adapter.tool_registry = evidence
    executed = []
    real_execute = evidence.execute

    async def execute_with_receipts(tool_name, arguments, tool_call_id=""):
        executed.append(tool_name)
        if tool_name == "file_read":
            digest = hashlib.sha256(b"tool output").hexdigest()
            return ToolResult(
                tool_call_id=tool_call_id,
                output="tool output",
                details={
                    "receipt_completed": True,
                    "receipt_status": "success",
                    "effect_receipt": {
                        "kind": "read",
                        "tool_name": tool_name,
                        "evidence_ref": f"tool:{tool_call_id}:sha256:{digest}",
                        "revision": f"sha256:{digest}",
                    },
                },
            )
        return await real_execute(tool_name, arguments, tool_call_id)

    monkeypatch.setattr(evidence, "execute", execute_with_receipts)
    seen = []
    timeout = _typed_stream_inactivity_timeout(
        meaningful_response_started=meaningful_response_started
    )
    assert timeout.hashi_error_code == (
        "PROVIDER_STREAM_IDLE_TIMEOUT"
        if meaningful_response_started
        else "PROVIDER_RESPONSE_START_TIMEOUT"
    )
    tool_calls = [
        {
            "id": "call-read",
            "type": "function",
            "function": {
                "name": "file_read",
                "arguments": json.dumps({"path": "observed.txt"}),
            },
        },
        {
            "id": "call-write",
            "type": "function",
            "function": {
                "name": "file_write",
                "arguments": json.dumps(
                    {"path": "checkpoint.txt", "content": "saved exactly once"}
                ),
            },
        },
    ]

    async def fake_stream(payload, headers, on_stream_event):
        seen.append(json.dumps(payload["messages"], sort_keys=True, default=str))
        if len(seen) == 1:
            return _APIResult("", tool_calls, "tool_calls")
        if len(seen) == 2:
            await on_stream_event(
                StreamEvent(kind=KIND_THINKING, summary="incomplete internal draft")
            )
            raise timeout
        return _APIResult("continued final answer", None, "stop")

    async def capture(_event):
        return None

    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    response = await adapter.generate_response(
        "inspect and save once",
        "req-stream-checkpoint",
        on_stream_event=capture,
    )

    assert response.is_success is True, response.error
    assert response.text == "continued final answer"
    assert len(seen) == 3
    assert seen[1] == seen[2], "the continuation reuses the assembled messages"
    assert "incomplete internal draft" not in seen[2]
    assert "call-read" in seen[2] and "call-write" in seen[2]
    assert executed == ["file_read", "file_write"]
    assert (tmp_path / "checkpoint.txt").read_text(
        encoding="utf-8"
    ) == "saved exactly once"
    assert response.stream_metadata["provider_transport_retry_count"] == 1
    assert response.stream_metadata["provider_local_recovery_count"] == 1
    assert response.stream_metadata["provider_local_recovery_limit"] == 3
    calls = response.stream_metadata["meter"]["provider_calls"]
    assert calls == observed_calls
    assert [call["retry_count"] for call in calls] == [0, 0, 1]
    failed_call = calls[1]
    assert failed_call["decision"] == "retry_current_call_checkpoint"
    assert failed_call["effect_recovery"]["safe_current_call_continuation"] is True
    assert failed_call["effect_recovery"]["tools_replayed"] is False
    assert failed_call["effect_recovery"]["completed_checkpoint_count"] == 1
    assert calls[2]["recovery_kind"] == "current_call_checkpoint"
    assert public_backend_engine("her-v2") == "her-v3"
    assert "her-v2" not in json.dumps(failed_call, default=str)


@pytest.mark.asyncio
async def test_herv3_stream_inactivity_continuation_stops_at_the_shared_budget(
    monkeypatch, tmp_path
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    observed_calls = []
    adapter.set_provider_call_observer(observed_calls.append)
    evidence = _checkpoint_evidence_registry(
        tmp_path,
        request_id="req-stream-exhaustion",
        invocation_id="invocation-exhaustion",
        tools=["file_write"],
    )
    adapter.tool_registry = evidence
    executed = []
    real_execute = evidence.execute

    async def execute_once(tool_name, arguments, tool_call_id=""):
        executed.append(tool_name)
        return await real_execute(tool_name, arguments, tool_call_id)

    monkeypatch.setattr(evidence, "execute", execute_once)
    seen = []
    tool_calls = [
        {
            "id": "call-write-once",
            "type": "function",
            "function": {
                "name": "file_write",
                "arguments": json.dumps(
                    {"path": "once.txt", "content": "saved once"}
                ),
            },
        }
    ]

    async def fake_stream(payload, headers, on_stream_event):
        seen.append(json.dumps(payload["messages"], sort_keys=True, default=str))
        if len(seen) == 1:
            return _APIResult("", tool_calls, "tool_calls")
        await on_stream_event(StreamEvent(kind=KIND_THINKING, summary="still idle"))
        raise _typed_stream_inactivity_timeout(meaningful_response_started=True)

    async def capture(_event):
        return None

    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    response = await adapter.generate_response(
        "save once",
        "req-stream-exhaustion",
        on_stream_event=capture,
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_STREAM_IDLE_TIMEOUT"
    assert len(seen) == 5
    assert len(set(seen[1:])) == 1
    assert executed == ["file_write"]
    assert (tmp_path / "once.txt").read_text(encoding="utf-8") == "saved once"
    metadata = response.stream_metadata
    assert metadata["provider_transport_retry_count"] == 3
    assert metadata["provider_local_recovery_count"] == 3
    assert metadata["provider_local_recovery_limit"] == 3
    assert metadata["provider_local_recovery_exhausted"] is True
    assert response.error_retryable is False
    calls = metadata["meter"]["provider_calls"]
    assert calls == observed_calls
    assert [call["decision"] for call in calls[1:]] == [
        "retry_current_call_checkpoint",
        "retry_current_call_checkpoint",
        "retry_current_call_checkpoint",
        "return_provider_failure",
    ]
    assert calls[-1]["effect_recovery"]["tools_replayed"] is False
    assert calls[-1]["effect_recovery"]["safe_current_call_continuation"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "proof", ["missing", "changed-output", "pending", "foreign-tool"]
)
async def test_herv3_stream_inactivity_requires_complete_checkpoint_evidence(
    monkeypatch, tmp_path, proof
):
    from orchestrator.her_v2.audit import DurableAuditLog

    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    registry = ToolRegistry(
        ["file_write"],
        tmp_path,
        tmp_path,
        {},
        audit_context={"request_id": "req-stream-proof"},
    )
    evidence = _EvidenceRecordingToolRegistry(
        registry,
        StageRequest(
            turn_id="turn-proof",
            request_ref="req-stream-proof",
            invocation_id="invocation-proof",
            stage=Stage.EXECUTION,
            role="primary",
            attempt=1,
            goal="Write one canary.",
            classification=None,
            effort=Effort.HIGH,
            allow_tools=True,
        ),
        audit_log=DurableAuditLog(
            tmp_path / "recovery.jsonl", tmp_path / "fallback.jsonl"
        ),
    )
    adapter.tool_registry = evidence
    actual_execute = registry.execute
    writes = []

    async def execute_once(name, arguments, tool_call_id="", **kwargs):
        writes.append(tool_call_id)
        return await actual_execute(name, arguments, tool_call_id, **kwargs)

    monkeypatch.setattr(registry, "execute", execute_once)
    actual_evidence_execute = evidence.execute

    async def execute_with_proof(name, arguments, tool_call_id="", **kwargs):
        result = await actual_evidence_execute(name, arguments, tool_call_id, **kwargs)
        if proof == "missing":
            result.details.pop("continuation_checkpoint", None)
        elif proof == "changed-output":
            result.output += " altered after checkpoint"
        elif proof == "pending":
            result.details["receipt_completed"] = False
        elif proof == "foreign-tool":
            result.details["continuation_checkpoint"]["tool_name"] = "other-tool"
        return result

    monkeypatch.setattr(evidence, "execute", execute_with_proof)
    seen = []

    async def provider(payload, headers, callback):
        seen.append(json.dumps(payload["messages"], sort_keys=True, default=str))
        if len(seen) == 1:
            return _APIResult(
                "",
                [
                    {
                        "id": "write-once",
                        "type": "function",
                        "function": {
                            "name": "file_write",
                            "arguments": json.dumps(
                                {
                                    "path": "checkpoint.txt",
                                    "content": "saved exactly once",
                                }
                            ),
                        },
                    }
                ],
                "tool_calls",
            )
        raise _typed_stream_inactivity_timeout(meaningful_response_started=True)

    monkeypatch.setattr(adapter, "_stream_api_once", provider)

    async def capture(_event):
        return None

    response = await adapter.generate_response(
        "Write once", "req-stream-proof", on_stream_event=capture
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_STREAM_IDLE_TIMEOUT"
    assert len(seen) == 2, (
        "unproven or mismatched results prohibit automatic continuation"
    )
    assert response.stream_metadata["provider_transport_retry_count"] == 0
    assert response.stream_metadata["provider_local_recovery_count"] == 0
    assert writes == ["write-once"]
    failed_call = response.stream_metadata["meter"]["provider_calls"][-1]
    assert failed_call["decision"] == "return_provider_failure"
    assert failed_call["effect_recovery"]["safe_current_call_continuation"] is False


@pytest.mark.asyncio
async def test_herv3_stream_inactivity_does_not_retry_after_partial_answer_text(
    monkeypatch, tmp_path
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    calls = 0

    async def fake_stream(payload, headers, on_stream_event):
        nonlocal calls
        calls += 1
        await on_stream_event(StreamEvent(kind=KIND_TEXT_DELTA, summary="partial"))
        raise _typed_stream_inactivity_timeout(meaningful_response_started=True)

    monkeypatch.setattr(adapter, "_stream_api_once", fake_stream)

    async def capture(_event):
        return None

    response = await adapter.generate_response(
        "answer",
        "req-partial-timeout",
        on_stream_event=capture,
    )

    assert response.is_success is False
    assert response.error_code == "PROVIDER_STREAM_IDLE_TIMEOUT"
    assert response.stream_metadata["provider_transport_retry_count"] == 0
    assert calls == 1


@pytest.mark.asyncio
async def test_empty_response_after_completed_tool_steps_retries_only_that_step(
    monkeypatch,
    tmp_path,
):
    """A long Tool loop must not die on one unusable final completion.

    DeepSeek Flash can return 6 thinking tokens, empty text, no Tool call and
    finish_reason="stop" after dozens of completed Tool steps. That step has no
    new Tool call, so the adapter resends exactly that step; no historical Tool
    may run twice.
    """

    adapter = _adapter(tmp_path, model="deepseek-flash")
    observed = []
    adapter.set_provider_call_observer(observed.append)
    first_tool = [
        {
            "id": "call_first",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":"/first"}'},
        }
    ]
    second_tool = [
        {
            "id": "call_second",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":"/second"}'},
        }
    ]
    replies = iter(
        [
            _APIResult("", first_tool, "tool_calls", provider_response_id="p-step-1"),
            _APIResult("", second_tool, "tool_calls", provider_response_id="p-step-2"),
            _APIResult(
                "",
                None,
                "stop",
                completion_tokens=6,
                thinking_tokens=6,
                provider_response_id="p-empty",
            ),
            _APIResult("done", None, "stop", provider_response_id="p-final"),
        ]
    )
    payloads = []

    async def fake_call(payload, headers, on_stream_event):
        payloads.append(payload)
        return next(replies)

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-empty-recovery")

    assert response.is_success is True
    assert response.text == "done"
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/first"}, "call_first"),
        ("file_list", {"path": "/second"}, "call_second"),
    ]
    assert len(payloads) == 4
    # The recovered step is the identical conversation state: every earlier
    # Tool result is already in the history and nothing was appended for the
    # unusable completion, so no Tool can be replayed.
    assert payloads[2]["messages"] == payloads[3]["messages"]
    provider_calls = response.stream_metadata["meter"]["provider_calls"]
    assert len(provider_calls) == 4
    assert provider_calls[2]["decision"] == "reject_empty_response"
    assert provider_calls[2]["recovery_kind"] == "none"
    assert provider_calls[3]["recovery_kind"] == "empty_response_retry"
    assert response.stream_metadata["provider_local_recovery_count"] == 1
    assert response.stream_metadata["provider_tool_repair_count"] == 0
    assert "provider_local_recovery_exhausted" not in response.stream_metadata


@pytest.mark.asyncio
async def test_empty_response_recovery_is_bounded_and_reports_exhaustion(
    monkeypatch,
    tmp_path,
):
    adapter = _adapter(tmp_path, model="deepseek-flash")
    first_tool = [
        {
            "id": "call_first",
            "type": "function",
            "function": {"name": "file_list", "arguments": '{"path":"/first"}'},
        }
    ]
    empty = lambda name: _APIResult(  # noqa: E731 - compact fixture
        "",
        None,
        "stop",
        completion_tokens=6,
        thinking_tokens=6,
        provider_response_id=name,
    )
    replies = iter(
        [
            _APIResult("", first_tool, "tool_calls", provider_response_id="p-step-1"),
            empty("p-empty-1"),
            empty("p-empty-2"),
            empty("p-empty-3"),
        ]
    )
    payloads = []

    async def fake_call(payload, headers, on_stream_event):
        payloads.append(payload)
        return next(replies)

    monkeypatch.setattr(adapter, "_call_api_once", fake_call)

    response = await adapter.generate_response("inspect", "req-empty-exhausted")

    assert response.is_success is False
    assert response.error_code == "PROVIDER_EMPTY_RESPONSE"
    assert adapter.tool_registry.calls == [
        ("file_list", {"path": "/first"}, "call_first")
    ]
    assert len(payloads) == 4
    assert payloads[1]["messages"] == payloads[2]["messages"]
    assert payloads[2]["messages"] == payloads[3]["messages"]
    assert response.stream_metadata["provider_local_recovery_count"] == 2
    assert response.stream_metadata["provider_empty_response_recovery_count"] == 2
    assert response.stream_metadata["provider_local_recovery_exhausted"] is True
    protocol = response.stream_metadata["provider_protocol"]
    assert protocol["decision"] == "reject_empty_response"
    assert protocol["empty_response_recovery_attempts"] == 2
    assert protocol["empty_response_recovery_limit"] == 2
    assert response.provider_request_id == "p-empty-3"
    # The outer stage still refuses to replay a turn whose earlier steps had
    # side effects; the bounded local recovery above is the only safe retry.
    assert response.error_retryable is True
    assert response.side_effects_possible is True
# HASHI-Fingerprint: hfp_9ddcf188413f48ae81bb6000ab818d3e
