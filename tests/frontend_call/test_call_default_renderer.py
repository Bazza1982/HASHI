"""Contract tests for the /call default tool-free renderer (PIT ruling A)."""

from __future__ import annotations

import io
import pathlib
from types import SimpleNamespace

import pytest

from orchestrator.frontend_live_voice.protocol import LiveVoiceError
from orchestrator.frontend_live_voice.worker_actions import (
    _explicit_call_renderer,
    invoke_phone_judgment,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _state(**phone):
    return {"phone_config": phone} if phone else {}


def _text(exc):
    return str(exc) + " " + str(getattr(exc, "message", "") or "")


def test_explicit_renderer_is_read_from_every_supported_shape():
    assert _explicit_call_renderer(_state()) == ""
    assert _explicit_call_renderer(_state(renderer="compute-b")) == "compute-b"
    assert (
        _explicit_call_renderer(_state(renderer={"provider_id": "compute-b"}))
        == "compute-b"
    )
    assert (
        _explicit_call_renderer({"phone_config_json": '{"renderer": "compute-b"}'})
        == "compute-b"
    )
    assert _explicit_call_renderer({"phone_config_json": "not json"}) == ""
    assert _explicit_call_renderer({"phone_config": {"renderer": 7}}) == ""


def _runtime(engine: str, renderer):
    calls: list[str] = []

    def factory(provider: str = ""):
        calls.append(provider)
        return renderer

    manager = SimpleNamespace(
        current_backend=SimpleNamespace(
            config=SimpleNamespace(engine=engine, model="m"),
            _v2_config=None,
        ),
        config=SimpleNamespace(active_backend=engine),
        get_her_v3_target=lambda: None,
        tool_free_call_renderer=factory,
        _engine_supports_tool_free=lambda name: False,
    )
    return SimpleNamespace(backend_manager=manager), calls


@pytest.mark.asyncio
async def test_a_pinned_renderer_is_honoured_and_fails_loudly_when_unusable():
    runtime, calls = _runtime("codex-cli", None)

    with pytest.raises(LiveVoiceError) as exc_info:
        await invoke_phone_judgment(runtime, _state(renderer="compute-b"))

    assert calls == ["compute-b"]
    assert exc_info.value.code == "live_call_model_unconfigured"
    assert exc_info.value.status == 503
    assert "phone settings" in _text(exc_info.value)


@pytest.mark.asyncio
async def test_without_a_pin_the_instance_default_is_used():
    runtime, calls = _runtime("codex-cli", None)

    with pytest.raises(LiveVoiceError) as exc_info:
        await invoke_phone_judgment(runtime, {})

    assert calls == [""]
    assert exc_info.value.code == "live_call_model_unconfigured"


@pytest.mark.asyncio
async def test_shadow_stays_readable_unsupported():
    runtime, calls = _runtime("shadow", None)

    with pytest.raises(LiveVoiceError) as exc_info:
        await invoke_phone_judgment(runtime, _state(renderer="compute-b"))

    assert calls == []
    assert exc_info.value.code == "call_shadow_backend_unsupported"
    assert "shadow" in _text(exc_info.value).lower()


def test_manager_exposes_the_named_renderer_and_keeps_the_old_alias():
    source = io.open(
        REPO_ROOT / "orchestrator/flexible_backend_manager.py", encoding="utf-8"
    ).read()
    assert 'def tool_free_call_renderer(self, provider: str = "")' in source
    assert "create_instance_tool_free_backend = tool_free_call_renderer" in source
    assert "for row in (() if provider else self.config.allowed_backends)" in source


def test_the_worker_passes_the_pin_before_the_instance_default():
    source = io.open(
        REPO_ROOT / "orchestrator/frontend_live_voice/worker_actions.py",
        encoding="utf-8",
    ).read()
    pinned = source.index("resolved = fallback_factory(explicit_renderer)")
    default = source.index("resolved = fallback_factory()")
    assert pinned < default
