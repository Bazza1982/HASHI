"""Ollama request entries inside the widened pre-send TCP window.

HASHI #301 round 4 P1: the shared retry loop threaded the per-attempt connect
cap through a new keyword argument, but ``OllamaAdapter`` overrides
``_call_api_once`` / ``_stream_api_once`` without it.  A transient ConnectError
therefore entered the widened window and the *retry* died with
``unexpected keyword argument`` instead of recovering.

These tests drive the real Ollama entry points (MockTransport, real HTTPX
client hooks, real deadline plumbing) and assert that:

* both entries accept and apply the connect cap;
* a short outage still recovers on the same turn in both streaming modes;
* adapters that cannot carry the cap (HashiApiAdapter) keep their pre-existing
  retry budgets instead of being handed an argument they cannot accept.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import adapters.openrouter_api as api
from adapters.hashi_api import HashiApiAdapter
from adapters.ollama_api import OllamaAdapter
from adapters.openrouter_api import (
    _accepts_presend_connect_deadline,
    _provider_call_transport_retry_limit,
    _trace_provider_request,
)

CONNECT_EVENTS = [
    {"event": "connection.connect_tcp.started", "elapsed_ms": 2.049},
    {"event": "connection.connect_tcp.failed", "elapsed_ms": 21033.843},
]


class _NoToolRegistry:
    max_loops = 1

    def get_tool_definitions(self, tiers=None):
        return []

    async def execute(self, *_args, **_kwargs):  # pragma: no cover - unused
        raise AssertionError("this turn must not call tools")


def _adapter(tmp_path, *, native=False):
    extra = {"ollama_native_context": native}
    if native:
        extra["model_capabilities"] = {
            "local-qwen": {
                "context_window_tokens": 49152,
                "response_headroom_tokens": 8192,
            }
        }
    config = SimpleNamespace(
        name="local-pilot",
        engine="ollama-api",
        model="local-qwen",
        workspace_dir=tmp_path,
        system_md=None,
        extra=extra,
    )
    adapter = OllamaAdapter(config, SimpleNamespace())
    adapter.tool_registry = _NoToolRegistry()
    adapter.TRANSIENT_PROVIDER_CALL_RETRY_DELAY_S = 0
    return adapter


def _openai_completion(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
        },
    )


def _openai_stream(text: str) -> httpx.Response:
    chunk = {
        "id": "chatcmpl-stream",
        "object": "chat.completion.chunk",
        "choices": [
            {"index": 0, "delta": {"content": text}, "finish_reason": None}
        ],
    }
    done = {
        "id": "chatcmpl-stream",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    body = (
        f"data: {json.dumps(chunk)}\n\n"
        f"data: {json.dumps(done)}\n\n"
        "data: [DONE]\n\n"
    )
    return httpx.Response(
        200, text=body, headers={"content-type": "text/event-stream"}
    )


def _native_completion(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "message": {"role": "assistant", "content": text, "thinking": ""},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 12,
            "eval_count": 3,
        },
    )


async def _traced_connect_failure(request) -> None:
    """Behave like httpcore: record the TCP phases, then fail the connect."""

    trace = request.extensions["trace"]
    await trace("connection.connect_tcp.started", {"host": "local.invalid"})
    await trace("connection.connect_tcp.failed", {})
    raise httpx.ConnectError("All connection attempts failed", request=request)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_ollama_entries_accept_and_carry_the_presend_connect_cap(
    tmp_path, streaming
):
    adapter = _adapter(tmp_path, native=False)
    seen = []

    def respond(request):
        seen.append(dict(request.extensions.get("timeout") or {}))
        return _openai_stream("ok") if streaming else _openai_completion("ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter.client = client
        payload = adapter._build_payload(
            [{"role": "user", "content": "hi"}], use_streaming=streaming
        )
        deadline = api._presend_monotonic() + 30.0
        method = adapter._stream_api_once if streaming else adapter._call_api_once
        result = await method(
            payload,
            adapter._request_headers(),
            None,
            presend_connect_deadline=deadline,
        )

    assert result.text == "ok"
    assert len(seen) == 1
    process_timeout = float(adapter.PROCESS_TIMEOUT_SEC)
    # Only the connect phase is capped to what is left of the window.
    assert 0.0 < seen[0]["connect"] <= 30.0
    assert seen[0]["read"] == pytest.approx(process_timeout)
    assert seen[0]["write"] == pytest.approx(process_timeout)


@pytest.mark.asyncio
async def test_ollama_native_entry_accepts_and_carries_the_presend_connect_cap(
    tmp_path,
):
    adapter = _adapter(tmp_path, native=True)
    assert adapter._native_chat_enabled() is True
    seen = []

    def respond(request):
        seen.append(
            (request.url.path, dict(request.extensions.get("timeout") or {}))
        )
        return _native_completion("answer")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter.client = client
        payload = adapter._build_payload([{"role": "user", "content": "hi"}])
        result = await adapter._call_api_once(
            payload,
            adapter._request_headers(),
            None,
            presend_connect_deadline=api._presend_monotonic() + 12.0,
        )

    assert result.text == "answer"
    assert seen[0][0] == "/api/chat"
    assert 0.0 < seen[0][1]["connect"] <= 12.0
    assert seen[0][1]["read"] == pytest.approx(float(adapter.PROCESS_TIMEOUT_SEC))


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_ollama_short_outage_still_retries_and_resumes(
    monkeypatch, tmp_path, streaming
):
    """The round-4 P1 shape: a proven TCP connect failure must be retried by
    the real Ollama entry instead of raising a TypeError on the second call."""

    adapter = _adapter(tmp_path, native=False)
    clock = {"now": 1000.0}
    monkeypatch.setattr(api, "_presend_monotonic", lambda: clock["now"])
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        clock["now"] += float(seconds)
        await real_sleep(0)

    monkeypatch.setattr(api.asyncio, "sleep", fake_sleep)

    seen = []

    async def respond(request):
        seen.append(dict(request.extensions.get("timeout") or {}))
        if len(seen) == 1:
            await _traced_connect_failure(request)
        return _openai_stream("resumed") if streaming else _openai_completion(
            "resumed"
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
        event_hooks={"request": [_trace_provider_request]},
    ) as client:
        adapter.client = client
        responses = []

        async def on_event(event):
            responses.append(event)

        response = await adapter.generate_response(
            "say resumed",
            "req-ollama-presend",
            on_stream_event=on_event if streaming else None,
        )

    assert response.is_success, response.error
    assert "resumed" in (response.text or "")
    # One failed connect plus one successful retry, not a crash.
    assert len(seen) == 2
    # The retried attempt carries the window cap; the failed probe used the
    # client's ordinary timeout.
    assert seen[1]["connect"] > seen[0]["connect"]
    assert seen[1]["connect"] <= 90.0


def test_hashi_api_entry_keeps_its_own_retry_budget():
    """An adapter that cannot carry the cap is never handed the keyword, so it
    keeps the pre-existing budgets (DNS wide, TCP default)."""

    config = SimpleNamespace(
        name="gateway",
        engine="hashi-api",
        model="hashi",
        workspace_dir=".",
        system_md=None,
        extra={},
    )
    adapter = HashiApiAdapter(config, SimpleNamespace())

    assert _accepts_presend_connect_deadline(adapter) is False
    request = httpx.Request(
        "POST", "http://gateway.invalid/v1/chat/completions"
    )
    request.extensions["hashi_network_trace"] = {
        "phase": "connection.connect_tcp.failed",
        "events": CONNECT_EVENTS,
        "evidence_limited": False,
    }
    error = httpx.ConnectError(
        "All connection attempts failed", request=request
    )
    # TCP keeps the ordinary budget: this adapter cannot bound an attempt.
    assert _provider_call_transport_retry_limit(adapter, error) == int(
        adapter.TRANSIENT_PROVIDER_CALL_RETRIES
    )
# HASHI-Fingerprint: hfp_801e7113ecf04b888c0da307ba68ee65
