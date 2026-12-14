"""Focused tests for /call backend support across all non-shadow backends."""

from __future__ import annotations

from types import SimpleNamespace
import pytest

from orchestrator.config import FlexibleAgentConfig, GlobalConfig
from orchestrator.flexible_backend_manager import FlexibleBackendManager
from orchestrator.frontend_call.contract import CallError
from orchestrator.frontend_call.ports import HashiPorts
from orchestrator.frontend_call.service import CallService
from orchestrator.frontend_live_voice import worker_actions
from orchestrator.frontend_live_voice.protocol import LiveVoiceError
from orchestrator.session_store import SessionStore


def _make_manager(
    tmp_path,
    *,
    active_backend: str,
    allowed_backends: list[dict],
    secrets: dict | None = None,
    her_providers: dict | None = None,
    privacy_level: int = 1,
    current_model: str = "test-model",
) -> FlexibleBackendManager:
    workspace = tmp_path / "agent_ws"
    workspace.mkdir(parents=True, exist_ok=True)
    agent_cfg = FlexibleAgentConfig(
        name="tester",
        type="flex",
        workspace_dir=workspace,
        system_md=workspace / "system.md",
        telegram_token_key="",
        allowed_backends=allowed_backends,
        active_backend=active_backend,
    )
    global_cfg = GlobalConfig(
        authorized_id=0,
        project_root=tmp_path,
        bridge_home=tmp_path,
        her_providers=her_providers or {},
    )
    manager = FlexibleBackendManager(
        agent_cfg,
        global_cfg,
        secrets=secrets or {},
    )
    manager.privacy_level = privacy_level
    manager.current_backend = SimpleNamespace(
        ENGINE_NAME=active_backend,
        config=SimpleNamespace(engine=active_backend, model=current_model, extra={}),
    )
    return manager


def _patch_adapter_transport(monkeypatch, adapter_cls, *, response_text: str):
    """Patch an adapter class to record isolated tool-free calls without network I/O."""
    calls: list[dict] = []

    async def fake_initialize(self):
        return True

    async def fake_generate(self, prompt, request_id, **_kwargs):
        calls.append(
            {
                "engine": self.config.engine,
                "model": self.config.model,
                "api_key": self.api_key,
                "tool_registry": getattr(self, "tool_registry", None),
                "extra": dict(getattr(self.config, "extra", None) or {}),
                "prompt": prompt,
                "request_id": request_id,
            }
        )
        return SimpleNamespace(
            is_success=True,
            text=response_text,
            usage=SimpleNamespace(input_tokens=12, output_tokens=8),
        )

    async def fake_shutdown(self):
        return None

    monkeypatch.setattr(adapter_cls, "initialize", fake_initialize)
    monkeypatch.setattr(adapter_cls, "generate_response", fake_generate)
    monkeypatch.setattr(adapter_cls, "shutdown", fake_shutdown)
    return calls


@pytest.mark.asyncio
async def test_pure_codex_cli_without_herv3_succeeds_via_her_providers_fallback(
    tmp_path, monkeypatch
):
    from adapters.openrouter_api import OpenRouterAdapter

    calls = _patch_adapter_transport(
        monkeypatch, OpenRouterAdapter, response_text="你好，我接到电话了。"
    )
    manager = _make_manager(
        tmp_path,
        active_backend="codex-cli",
        allowed_backends=[{"engine": "codex-cli", "model": "gpt-6-astra"}],
        secrets={"openrouter-api_key": "sk-or-test"},
        her_providers={
            "providers": {
                "openrouter": {
                    "engine": "openrouter-api",
                    "fast_model": "google/gemini-3.8-flash",
                    "pro_model": "deepseek/deepseek-v4-pro",
                }
            }
        },
        current_model="gpt-6-astra",
    )
    usage: list[dict] = []
    result = await worker_actions.invoke_phone_judgment(
        SimpleNamespace(backend_manager=manager),
        {
            "kind": "opening",
            "instructions": "[system] Greet the caller naturally.",
            "goal": "Answer the call.",
            "recent": [],
        },
        speech=True,
        observe_usage=usage.append,
    )
    assert result == {"text": "你好，我接到电话了。"}
    assert len(calls) == 1
    assert calls[0]["engine"] == "openrouter-api"
    assert calls[0]["model"] == "google/gemini-3.8-flash"
    assert calls[0]["tool_registry"] is None
    assert calls[0]["extra"]["tools_authorised_for_this_stage"] is False
    assert calls[0]["extra"]["external_side_effects_authorised_for_this_stage"] is False
    assert usage[0]["engine"] == "openrouter-api"
    assert usage[0]["model"] == "google/gemini-3.8-flash"
    assert usage[0]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cli_engine", ["codex-cli", "claude-cli", "antigravity-cli", "dsh-cli"]
)
async def test_pure_cli_backends_succeed_via_secrets_fallback_without_her_providers(
    tmp_path, monkeypatch, cli_engine
):
    from adapters.openrouter_api import OpenRouterAdapter

    calls = _patch_adapter_transport(
        monkeypatch,
        OpenRouterAdapter,
        response_text='{"route": "reply", "actions": []}',
    )
    manager = _make_manager(
        tmp_path,
        active_backend=cli_engine,
        allowed_backends=[{"engine": cli_engine}],
        secrets={"openrouter-api_key": "sk-or-test"},
        her_providers={},
    )
    result = await worker_actions.invoke_phone_judgment(
        SimpleNamespace(backend_manager=manager),
        {"utterance": "Hello there"},
        speech=False,
    )
    assert result == {"route": "reply", "actions": []}
    assert len(calls) == 1
    assert calls[0]["engine"] == "openrouter-api"
    assert calls[0]["model"] == "google/gemini-3.8-flash"
    assert calls[0]["tool_registry"] is None


@pytest.mark.asyncio
async def test_pure_cli_supports_openai_compatible_provider_in_her_providers(
    tmp_path, monkeypatch
):
    from adapters.openai_compatible_api import OpenAICompatibleAdapter

    calls = _patch_adapter_transport(
        monkeypatch,
        OpenAICompatibleAdapter,
        response_text="Hello from custom provider.",
    )
    manager = _make_manager(
        tmp_path,
        active_backend="codex-cli",
        allowed_backends=[{"engine": "codex-cli"}],
        secrets={"custom_compat_key": "sk-custom"},
        her_providers={
            "providers": {
                "qwen-cn": {
                    "engine": "openai-compatible-api",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "fast_model": "qwen-turbo",
                    "api_key_secret": "custom_compat_key",
                }
            }
        },
    )
    result = await worker_actions.invoke_phone_judgment(
        SimpleNamespace(backend_manager=manager),
        {
            "kind": "opening",
            "instructions": "Persona instructions",
            "goal": "Greet caller",
            "recent": [],
        },
        speech=True,
    )
    assert result == {"text": "Hello from custom provider."}
    assert len(calls) == 1
    assert calls[0]["engine"] == "openai-compatible-api"
    assert calls[0]["model"] == "qwen-turbo"


@pytest.mark.asyncio
async def test_direct_api_and_herv3_keep_exact_existing_behavior(tmp_path, monkeypatch):
    from adapters.deepseek_api import DeepSeekAdapter
    from adapters.openrouter_api import OpenRouterAdapter

    ds_calls = _patch_adapter_transport(
        monkeypatch, DeepSeekAdapter, response_text="Direct DeepSeek greeting."
    )
    or_calls = _patch_adapter_transport(
        monkeypatch, OpenRouterAdapter, response_text="OpenRouter fallback."
    )

    # Direct API backend uses its own configured model, never switching to fallback.
    direct_manager = _make_manager(
        tmp_path / "direct",
        active_backend="deepseek-api",
        allowed_backends=[{"engine": "deepseek-api", "model": "deepseek-v4-pro"}],
        secrets={"deepseek-api_key": "sk-ds", "openrouter-api_key": "sk-or"},
        current_model="deepseek-v4-pro",
    )
    res_direct = await worker_actions.invoke_phone_judgment(
        SimpleNamespace(backend_manager=direct_manager),
        {"kind": "opening", "instructions": "PCM", "goal": "Greet", "recent": []},
        speech=True,
    )
    assert res_direct == {"text": "Direct DeepSeek greeting."}
    assert len(ds_calls) == 1
    assert ds_calls[0]["model"] == "deepseek-v4-pro"
    assert len(or_calls) == 0

    # HERV3 active backend uses its configured auxiliary profile, not instance fallback.
    her_manager = _make_manager(
        tmp_path / "her",
        active_backend="her-v2",
        allowed_backends=[
            {
                "engine": "her-v2",
                "her_v2": {
                    "main": {"provider": "deepseek-api", "model": "deepseek-v4-pro"},
                    "auxiliary": {
                        "provider": "deepseek-api",
                        "model": "deepseek-flash",
                    },
                },
            },
            {"engine": "deepseek-api", "model": "deepseek-flash"},
        ],
        secrets={"deepseek-api_key": "sk-ds", "openrouter-api_key": "sk-or"},
        current_model="deepseek-v4-pro",
    )
    her_manager.current_backend._v2_config = SimpleNamespace(
        profiles={
            "auxiliary": SimpleNamespace(engine="deepseek-api", model="deepseek-flash")
        }
    )
    res_her = await worker_actions.invoke_phone_judgment(
        SimpleNamespace(backend_manager=her_manager),
        {"kind": "opening", "instructions": "PCM", "goal": "Greet", "recent": []},
        speech=True,
    )
    assert res_her == {"text": "Direct DeepSeek greeting."}
    assert len(ds_calls) == 2
    assert ds_calls[1]["model"] == "deepseek-flash"
    assert len(or_calls) == 0


@pytest.mark.asyncio
async def test_shadow_backend_explicitly_rejected_even_when_providers_exist(tmp_path):
    manager = _make_manager(
        tmp_path,
        active_backend="shadow",
        allowed_backends=[{"engine": "shadow", "model": "inbox-bridge"}],
        secrets={"openrouter-api_key": "sk-or-test"},
        her_providers={
            "providers": {
                "openrouter": {
                    "engine": "openrouter-api",
                    "fast_model": "google/gemini-3.8-flash",
                }
            }
        },
        current_model="inbox-bridge",
    )
    with pytest.raises(LiveVoiceError) as exc_info:
        await worker_actions.invoke_phone_judgment(
            SimpleNamespace(backend_manager=manager),
            {"kind": "opening", "instructions": "PCM", "goal": "Greet", "recent": []},
            speech=True,
        )
    assert exc_info.value.code == "call_shadow_backend_unsupported"
    assert exc_info.value.status == 400
    assert exc_info.value.message
    assert "shadow" in exc_info.value.message.lower()


@pytest.mark.asyncio
async def test_shadow_backend_rejected_at_call_start_and_ports(tmp_path):
    store = SessionStore(tmp_path / "sessions.db", instance_id="TEST")
    session = store.create_session(owner_id="owner", agent_id="chloe", title="Call")

    # Isolated-worker-style runtime exposes active_backend via get_runtime_metadata().
    worker_proxy = SimpleNamespace(
        get_runtime_metadata=lambda: {"active_backend": "shadow", "privacy_level": 1}
    )
    api = SimpleNamespace(
        session_store=store,
        _runtime_map=lambda: {"chloe": worker_proxy},
        _persistent_session_v1_ready=lambda: True,
        live_voice_manager=SimpleNamespace(has_foreground_call=lambda _owner: False),
    )
    ports = HashiPorts(api)

    with pytest.raises(CallError) as port_exc:
        ports.validate_call_backend("chloe")
    assert port_exc.value.code == "call_shadow_backend_unsupported"
    assert port_exc.value.status == 400
    assert "shadow" in (port_exc.value.message or "").lower()

    # CallService rejects operation="start" immediately before creating any call.
    config = SimpleNamespace(
        context=lambda _o, _a: {
            "revision": 1,
            "video_policy": {"freshness_seconds": 30},
        },
    )
    service = CallService(config, ports, SimpleNamespace())
    with pytest.raises(CallError) as svc_exc:
        await service.invoke(
            "owner",
            {
                "operation": "start",
                "client_id": "client-1",
                "agent_id": "chloe",
                "session_id": session["session_id"],
                "context_generation": session["context_generation"],
                "generation": service.generation,
                "revision": 1,
                "call_id": "call-shadow-1",
            },
        )
    assert svc_exc.value.code == "call_shadow_backend_unsupported"
    assert svc_exc.value.status == 400
    assert "shadow" in (svc_exc.value.message or "").lower()
    assert service.calls == {}


@pytest.mark.asyncio
async def test_no_tool_free_provider_configured_returns_actionable_error(
    tmp_path, monkeypatch
):
    manager = _make_manager(
        tmp_path,
        active_backend="codex-cli",
        allowed_backends=[{"engine": "codex-cli", "model": "gpt-6-astra"}],
        secrets={},
        her_providers={},
        current_model="gpt-6-astra",
    )
    with pytest.raises(LiveVoiceError) as exc_info:
        await worker_actions.invoke_phone_judgment(
            SimpleNamespace(backend_manager=manager),
            {"kind": "opening", "instructions": "PCM", "goal": "Greet", "recent": []},
            speech=True,
        )
    assert exc_info.value.code == "live_call_model_unconfigured"
    assert exc_info.value.status == 503
    assert exc_info.value.message
    assert "provider" in exc_info.value.message.lower()

    # Verify HashiPorts.opening preserves the exact code, status, and actionable message.
    store = SessionStore(tmp_path / "sessions.db", instance_id="TEST")
    session = store.create_session(owner_id="owner", agent_id="coder", title="Call")

    class Runtime:
        name = "coder"
        session_store = store
        backend_manager = manager

    api = SimpleNamespace(
        session_store=store,
        _runtime_map=lambda: {"coder": Runtime()},
        _persistent_session_v1_ready=lambda: True,
        live_voice_manager=SimpleNamespace(has_foreground_call=lambda _owner: False),
    )
    monkeypatch.setattr(
        "orchestrator.frontend_call.ports.resolve_call_spoken_context",
        lambda *_args: {
            "instructions": "effective PCM",
            "recent": [],
            "time_context": "The user is calling you now.",
        },
    )
    ports = HashiPorts(api)
    binding = {
        "agent_id": "coder",
        "session_id": session["session_id"],
        "context_generation": session["context_generation"],
        "call_id": "call-no-provider",
        "client_id": "client-1",
    }
    with pytest.raises(CallError) as open_exc:
        await ports.opening("owner", binding, {"tts": {}}, {"tts": {"model": "tts"}})
    assert open_exc.value.code == "live_call_model_unconfigured"
    assert open_exc.value.status == 503
    assert open_exc.value.message == exc_info.value.message
