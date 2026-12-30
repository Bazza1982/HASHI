"""HERV3 Provider identity: two Providers may share one inference adapter.

The allowlist and the persisted target carry the Provider id (the
``her_providers.providers`` configuration key).  ``engine`` keeps naming the
adapter only, so endpoint and credential resolution cannot collapse two
differently configured Providers into whichever was configured first.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from adapters import her_v2_provider
from adapters.her_v2_provider import HashiStageProvider
from orchestrator import runtime_execution, runtime_model_selection, ui_language
from orchestrator.config import FlexibleAgentConfig, GlobalConfig
from orchestrator.flexible_backend_manager import FlexibleBackendManager
from orchestrator.her_v2.config import HERv2Config, ProviderProfile
from orchestrator.her_v2.v3_config import (
    HERv3ModelTarget,
    apply_v3_target,
    resolve_v3_target,
)

ENGINE = "openai-compatible-api"
MODEL = "qwen3-32b"


def _manager(
    tmp_path,
    *,
    allowlist=None,
    main_provider_id=None,
    secrets=None,
    providers=None,
    auxiliary_provider_id=None,
    agent_level_engine_row=False,
) -> FlexibleBackendManager:
    workspace = tmp_path / "agent"
    workspace.mkdir()
    main: dict = {"engine": ENGINE, "model": MODEL, "reasoning": "high"}
    if main_provider_id:
        main["provider_id"] = main_provider_id
    her_v2: dict = {"main": dict(main)}
    if auxiliary_provider_id:
        her_v2["auxiliary"] = {
            "engine": ENGINE,
            "model": MODEL,
            "provider_id": auxiliary_provider_id,
        }
    if allowlist is not None:
        her_v2["v3_provider_allowlist"] = list(allowlist)
    allowed_backends: list[dict] = [
        {
            "engine": "her-v2",
            "model": "role-configured",
            "effort": "high",
            "her_v2": her_v2,
        }
    ]
    if agent_level_engine_row:
        # Records the legacy layout the reviewer reproduced: the adapter is
        # configured only on the Agent, and no instance Provider exists.
        allowed_backends.append(
            {"engine": ENGINE, "model": MODEL, "models": [MODEL]}
        )
    config = FlexibleAgentConfig(
        name="dual-provider-agent",
        workspace_dir=workspace,
        system_md=workspace / "agent.md",
        telegram_token_key="dual-provider-agent",
        active_backend="her-v2",
        allowed_backends=allowed_backends,
        project_root=workspace,
    )
    if providers is None:
        providers = {
            "vllm_lan": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "http://10.0.0.9:8000/v1",
                "api_key_secret": "her-provider-vllm-lan-key",
            },
            "relay_cloud": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "https://relay.example.net/v1",
                "api_key_secret": "her-provider-relay-cloud-key",
            },
        }
    global_config = GlobalConfig(
        authorized_id=1,
        base_logs_dir=workspace / "logs",
        base_media_dir=workspace / "media",
        project_root=workspace,
        her_providers={"providers": dict(providers)},
    )
    return FlexibleBackendManager(config, global_config, secrets=dict(secrets or {}))


def _payload(raw: dict) -> dict:
    return {
        "main": {"engine": ENGINE, "model": MODEL, "provider_id": raw["provider_id"]},
        "v3_provider_allowlist": ["vllm_lan", "relay_cloud"],
    }


@pytest.mark.asyncio
async def test_nested_empty_efforts_clear_inherited_reasoning_on_model_switch(tmp_path, monkeypatch):
    import json

    import httpx

    from adapters.her_v2 import HERv2Adapter

    other = "plain-chat"
    manager = _manager(tmp_path, main_provider_id="lab", providers={
        "lab": {
            "engine": ENGINE, "models": [MODEL, other],
            "base_url": "https://lab.invalid/v1",
            "reasoning_style": "openai_effort", "api_key_required": False,
        },
    })
    row = manager.config.allowed_backends[0]
    row["her_v2"]["provider_policies"] = [
        {"engine": ENGINE, "provider_id": "twin", "model_efforts": {MODEL: []}},
        {"engine": ENGINE, "provider_id": "lab",
         "model_efforts": {MODEL: ["high"], other: []}},
    ]
    config = manager._build_adapter_config("her-v2", row)
    config._hashi_runtime = SimpleNamespace(backend_manager=manager)
    adapter = HERv2Adapter(config, manager.global_config)
    manager.current_backend = adapter
    requests = []

    async def capture(client, request, **kwargs):
        assert request.url.host == "lab.invalid"
        body = json.loads(request.content)
        requests.append(body)
        if body.get("stream"):
            return httpx.Response(
                200, request=request, headers={"Content-Type": "text/event-stream"},
                content=(
                    b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n'
                ),
            )
        return httpx.Response(200, request=request, json={
            "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    assert await adapter.initialize()
    try:
        assert (await adapter.generate_response("Say OK", "first")).is_success
        manager.apply_her_v3_target(manager.prepare_her_v3_model(other))
        assert (await adapter.generate_response("Say OK", "second")).is_success
        # An explicit wire override still belongs to the Provider.
        manager.global_config.her_providers["providers"]["lab"]["request_options"] = {
            "reasoning_effort": "low",
        }
        assert (await adapter.generate_response("Say OK", "override")).is_success
    finally:
        await adapter.shutdown()

    assert [body["model"] for body in requests] == [MODEL, other, other]
    assert requests[0]["reasoning_effort"] == "high"
    assert "reasoning_effort" not in requests[1]
    assert "reasoning" not in requests[1]
    assert requests[2]["reasoning_effort"] == "low"


def test_same_engine_providers_resolve_to_distinct_targets(tmp_path):
    manager = _manager(tmp_path)

    lan = manager.prepare_her_v3_provider("vllm_lan")
    relay = manager.prepare_her_v3_provider("relay_cloud")

    assert lan.to_dict() != relay.to_dict()
    assert getattr(relay, "provider_id", None) == "relay_cloud"
    assert relay.provider == ENGINE
    assert relay.model == MODEL


def test_legacy_target_without_provider_id_keeps_old_payload(tmp_path):
    manager = _manager(tmp_path)

    target = manager.get_her_v3_target()

    assert target.to_dict() == {"provider": "openai-compatible", "model": MODEL}
    assert getattr(target, "provider_id", None) is None


def test_selected_provider_resolves_its_own_endpoint_and_secret(tmp_path):
    manager = _manager(
        tmp_path,
        secrets={"her-provider-relay-cloud-key": "sk-relay"},
    )

    relay_cfg = manager._instance_provider_backend_cfg(
        ENGINE, target_model=MODEL, provider_id="relay_cloud"
    )
    lan_cfg = manager._instance_provider_backend_cfg(
        ENGINE, target_model=MODEL, provider_id="vllm_lan"
    )

    assert relay_cfg["base_url"] == "https://relay.example.net/v1"
    assert lan_cfg["base_url"] == "http://10.0.0.9:8000/v1"
    assert manager._resolve_api_key(ENGINE, relay_cfg) == "sk-relay"


def test_unknown_provider_id_fails_loudly_instead_of_switching(tmp_path):
    manager = _manager(tmp_path)

    with pytest.raises(ValueError):
        manager._instance_provider_backend_cfg(
            ENGINE, target_model=MODEL, provider_id="deleted_provider"
        )


def test_allowlist_ids_allow_persisting_a_same_engine_selection(tmp_path):
    manager = _manager(
        tmp_path,
        allowlist=["vllm_lan", "relay_cloud"],
        main_provider_id="vllm_lan",
    )

    relay = manager.prepare_her_v3_provider("relay_cloud")
    manager.apply_her_v3_target(relay)

    assert manager.get_her_v3_target().provider_id == "relay_cloud"


def test_apply_v3_target_persists_provider_id_without_touching_legacy_configs():
    raw = _payload({"provider_id": "relay_cloud"})

    target = resolve_v3_target(raw)
    effective = apply_v3_target(raw, target)

    assert target.provider_id == "relay_cloud"
    assert effective["profiles"]["main"]["provider_id"] == "relay_cloud"
    assert effective["profiles"]["auxiliary"]["provider_id"] == "relay_cloud"
    assert resolve_v3_target(effective).provider_id == "relay_cloud"
    # The Provider id never replaces the adapter engine.
    assert effective["profiles"]["main"]["engine"] == ENGINE


def test_request_local_target_inherits_the_active_provider_id(tmp_path):
    manager = _manager(tmp_path)
    manager._her_v3_configuration_override = {
        "provider": "openai-compatible",
        "model": MODEL,
        "provider_id": "relay_cloud",
    }
    backend_cfg = manager.config.allowed_backends[0]

    adapter_cfg = manager._build_adapter_config(
        "her-v2",
        backend_cfg,
        target_provider=ENGINE,
        target_model=MODEL,
    )

    parsed = HERv2Config.from_mapping(adapter_cfg.extra["her_v2"])
    assert parsed.profiles["main"].provider_id == "relay_cloud"
    assert parsed.profiles["main"].engine == ENGINE


def test_stage_provider_threads_provider_id_into_backend_creation():
    provider = HashiStageProvider.__new__(HashiStageProvider)
    provider.backend_manager = Mock()
    provider.backend_manager.privacy_level = 1
    provider.backend_manager.create_ephemeral_backend = Mock(
        return_value=Mock(name="backend")
    )
    profile = ProviderProfile(
        name="main",
        engine=ENGINE,
        model=MODEL,
        options={"provider_id": "relay_cloud"},
    )

    provider._create_provider_backend(
        profile.engine,
        target_model=profile.model,
        provider_id="relay_cloud",
    )

    kwargs = provider.backend_manager.create_ephemeral_backend.call_args.kwargs
    assert kwargs["provider_id"] == "relay_cloud"


def test_target_rejects_silent_engine_mismatch():
    with pytest.raises(ValueError):
        HERv3ModelTarget("her-v2", MODEL, provider_id="relay_cloud")


def test_legacy_engine_option_is_not_persisted_as_a_provider_id(tmp_path):
    """A legacy engine-only option must not be saved as a Provider identity.

    Nothing is configured at the instance level, so the only choice is the
    Agent's own adapter.  Saving that choice must keep working, instead of
    persisting a synthetic name that later reports "Provider no longer
    configured".
    """

    manager = _manager(tmp_path, providers={}, agent_level_engine_row=True)

    options = manager.get_her_v3_provider_options()
    assert len(options) == 1
    identity = options[0]["provider_id"] or options[0]["engine"]

    target = manager.prepare_her_v3_provider(identity)
    assert getattr(target, "provider_id", None) is None

    manager.apply_her_v3_target(target)
    saved = manager.get_her_v3_target()
    assert getattr(saved, "provider_id", None) is None
    assert "provider_id" not in saved.to_dict()

    reselected = manager.prepare_her_v3_provider(identity)
    assert getattr(reselected, "provider_id", None) is None
    cfg = manager._instance_provider_backend_cfg(
        ENGINE, target_model=MODEL, provider_id=reselected.provider_id
    )
    assert cfg


def test_deleted_provider_is_not_replaced_by_a_same_engine_provider(tmp_path):
    """A stale Provider id must not fall back to another Provider's option."""

    manager = _manager(
        tmp_path,
        main_provider_id="relay_cloud",
        providers={
            "vllm_lan": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "http://10.0.0.9:8000/v1",
                "api_key_secret": "her-provider-vllm-lan-key",
            }
        },
    )
    target = manager.get_her_v3_target()

    assert manager._her_v3_provider_option_for_target(target) is None
    assert runtime_model_selection._her_v3_option_for_target(manager, target) is None
    with pytest.raises(ValueError):
        manager._validate_her_v3_target(target)
    with pytest.raises(ValueError):
        manager.prepare_her_v3_model(MODEL)
    # Read paths keep rendering so the user can see the stale choice and
    # re-select; only selection and execution refuse to proceed.
    runtime = SimpleNamespace(backend_manager=manager)
    assert "relay_cloud" in runtime_model_selection.her_v3_provider_menu_text(runtime)


def test_temporary_cross_engine_switch_clears_auxiliary_provider_id(tmp_path):
    """A temporary engine switch overwrites both lanes with the same target."""

    manager = _manager(
        tmp_path,
        main_provider_id="relay_cloud",
        auxiliary_provider_id="relay_cloud",
        providers={
            "vllm_lan": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "http://10.0.0.9:8000/v1",
                "api_key_secret": "her-provider-vllm-lan-key",
            },
            "relay_cloud": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "https://relay.example.net/v1",
                "api_key_secret": "her-provider-relay-cloud-key",
            },
            "deepseek_cloud": {
                "engine": "deepseek-api",
                "status": "stable",
                "models": ["deepseek-chat"],
                "base_url": "https://api.deepseek.com",
                "api_key_secret": "her-provider-deepseek-cloud-key",
            },
        },
    )

    adapter_cfg = manager._build_adapter_config(
        "her-v2",
        manager.config.allowed_backends[0],
        target_provider="deepseek-api",
        target_model="deepseek-chat",
    )

    parsed = HERv2Config.from_mapping(adapter_cfg.extra["her_v2"])
    for lane in ("main", "auxiliary"):
        assert parsed.profiles[lane].engine == "deepseek-api"
        assert parsed.profiles[lane].provider_id is None


def test_stage_profile_authorisation_is_exact_for_a_named_provider(tmp_path):
    """A deleted Provider must not authorise a stage on a same-engine peer."""

    manager = _manager(
        tmp_path,
        providers={
            "vllm_lan": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "http://10.0.0.9:8000/v1",
                "api_key_secret": "her-provider-vllm-lan-key",
            }
        },
    )
    stale = ProviderProfile(
        name="main",
        engine=ENGINE,
        model=MODEL,
        options={"provider_id": "relay_cloud"},
    )
    live = ProviderProfile(
        name="main",
        engine=ENGINE,
        model=MODEL,
        options={"provider_id": "vllm_lan"},
    )

    assert her_v2_provider._manager_authorises_profile(manager, stale) is False
    assert her_v2_provider._manager_authorises_profile(manager, live) is True


def test_named_provider_never_borrows_the_adapter_credential(tmp_path):
    """A named Provider resolves only its own credential slot."""

    manager = _manager(
        tmp_path,
        secrets={"openai-compatible-api_key": "generic-key"},
    )
    cfg = manager._instance_provider_backend_cfg(
        ENGINE, target_model=MODEL, provider_id="relay_cloud"
    )

    with pytest.raises(ValueError):
        manager._resolve_api_key(ENGINE, cfg)


def test_named_provider_without_a_credential_stays_keyless(tmp_path):
    """No configured credential means no credential, not the adapter's key."""

    manager = _manager(
        tmp_path,
        secrets={"openai-compatible-api_key": "generic-key"},
        providers={
            "vllm_lan": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "http://10.0.0.9:8000/v1",
            }
        },
    )
    cfg = manager._instance_provider_backend_cfg(
        ENGINE, target_model=MODEL, provider_id="vllm_lan"
    )

    assert manager._resolve_api_key(ENGINE, cfg) is None


def test_deleted_saved_provider_keeps_its_identity_after_reload(tmp_path):
    """A saved Provider removed afterwards must never be swapped silently.

    The reviewer's reproduction: /config saves ``relay_cloud``, the Provider is
    deleted, the manager reloads, and the next normal run used ``vllm_lan``
    (the configured default) while the menu showed it as the current choice.
    """

    secrets = {"her-provider-vllm-lan-key": "sk-lan"}
    manager = _manager(tmp_path, main_provider_id="vllm_lan", secrets=secrets)
    manager.apply_her_v3_target(manager.prepare_her_v3_provider("relay_cloud"))

    # The Provider is removed from the instance and from the allowlist.
    survivors = {"vllm_lan": {
        "engine": ENGINE,
        "status": "stable",
        "models": [MODEL],
        "base_url": "http://10.0.0.9:8000/v1",
        "api_key_secret": "her-provider-vllm-lan-key",
    }}
    manager.global_config.her_providers = {"providers": survivors}
    manager.config.allowed_backends[0]["her_v2"]["v3_provider_allowlist"] = [
        "vllm_lan"
    ]
    reloaded = FlexibleBackendManager(
        manager.config, manager.global_config, secrets=secrets
    )

    target = reloaded.get_her_v3_target()
    assert target.provider_id == "relay_cloud"
    assert target.provider == ENGINE
    assert target.model == MODEL

    runtime = SimpleNamespace(backend_manager=reloaded)
    menu = runtime_model_selection.her_v3_provider_menu_text(runtime)
    assert "relay_cloud" in menu
    assert (
        ui_language.tr("menu.provider.selection_expired", provider="relay_cloud")
        in menu
    )

    # The normal backend build keeps the saved identity in both lanes, so the
    # call fails with an explanation instead of running on another Provider.
    adapter_cfg = reloaded._build_adapter_config(
        "her-v2", reloaded.config.allowed_backends[0]
    )
    parsed = HERv2Config.from_mapping(adapter_cfg.extra["her_v2"])
    assert parsed.profiles["main"].provider_id == "relay_cloud"
    assert parsed.profiles["auxiliary"].provider_id == "relay_cloud"
    with pytest.raises(ValueError, match="relay_cloud"):
        reloaded.create_herv3_provider_backend(
            ENGINE, target_model=MODEL, provider_id="relay_cloud"
        )

    # Choosing a live Provider again clears the stale identity.
    reloaded.apply_her_v3_target(reloaded.prepare_her_v3_provider("vllm_lan"))
    recovered = reloaded.get_her_v3_target()
    assert recovered.provider_id == "vllm_lan"
    assert reloaded.create_herv3_provider_backend(
        ENGINE, target_model=MODEL, provider_id="vllm_lan"
    ) is not None


def test_saved_selection_keeps_its_provider_when_its_model_disappears(tmp_path):
    """An unusable saved selection never switches to another Provider."""

    manager = _manager(
        tmp_path,
        main_provider_id="vllm_lan",
        allowlist=["vllm_lan", "relay_cloud"],
    )
    manager.apply_her_v3_target(manager.prepare_her_v3_provider("relay_cloud"))

    # The Provider stays configured but stops serving the saved model.
    manager.global_config.her_providers["providers"]["relay_cloud"] = {
        "engine": ENGINE,
        "status": "stable",
        "models": ["qwen4-72b"],
        "base_url": "https://relay.example.net/v1",
        "api_key_secret": "her-provider-relay-cloud-key",
    }
    reloaded = FlexibleBackendManager(
        manager.config, manager.global_config, secrets={}
    )

    target = reloaded.get_her_v3_target()
    assert target.provider_id == "relay_cloud"
    assert target.model == MODEL
    with pytest.raises(ValueError, match="not available"):
        reloaded.prepare_her_v3_model(MODEL)


def test_authorisation_error_names_the_provider_and_the_remedy(tmp_path):
    """Every refused profile explains itself well enough to act on."""

    manager = _manager(tmp_path)
    deleted = ProviderProfile(
        name="main", engine=ENGINE, model=MODEL, options={"provider_id": "relay_gone"}
    )
    stale_model = ProviderProfile(
        name="main",
        engine=ENGINE,
        model="qwen4-72b",
        options={"provider_id": "relay_cloud"},
    )
    legacy = ProviderProfile(name="main", engine="openrouter-api", model=MODEL)

    deleted_text = her_v2_provider._provider_authorisation_error(manager, deleted)
    assert "relay_gone" in deleted_text
    assert "select a Provider again" in deleted_text

    model_text = her_v2_provider._provider_authorisation_error(manager, stale_model)
    assert "relay_cloud" in model_text
    assert "qwen4-72b" in model_text
    assert "select a Provider again" in model_text

    # A legacy engine-only profile keeps the wording it always had.
    assert "not configured" in her_v2_provider._provider_authorisation_error(
        manager, legacy
    )


@pytest.mark.anyio
async def test_deleted_saved_provider_is_named_in_the_session_failure_receipt(tmp_path):
    """A normal request must learn which Provider failed and how to recover.

    The reviewer's reproduction: save ``relay_cloud``, delete it, reload, then
    let an ordinary request run.  The Session receipt said only
    "initialize() returned false", so neither the request nor the operator
    could tell that a saved Provider had gone and that a new one must be
    chosen.  ``create_execution`` is the real admission path whose message is
    copied verbatim into the terminal failure receipt.
    """

    secrets = {"her-provider-vllm-lan-key": "sk-lan"}
    manager = _manager(tmp_path, main_provider_id="vllm_lan", secrets=secrets)
    manager.apply_her_v3_target(manager.prepare_her_v3_provider("relay_cloud"))

    manager.global_config.her_providers = {
        "providers": {
            "vllm_lan": {
                "engine": ENGINE,
                "status": "stable",
                "models": [MODEL],
                "base_url": "http://10.0.0.9:8000/v1",
                "api_key_secret": "her-provider-vllm-lan-key",
            }
        }
    }
    manager.config.allowed_backends[0]["her_v2"]["v3_provider_allowlist"] = [
        "vllm_lan"
    ]
    reloaded = FlexibleBackendManager(
        manager.config, manager.global_config, secrets=secrets
    )
    runtime = SimpleNamespace(
        config=reloaded.config,
        backend_manager=reloaded,
        context_assembler=None,
        _session_executions={},
    )
    item = SimpleNamespace(
        session_id="session-1", request_id="request-1", context_generation=None
    )

    with pytest.raises(RuntimeError) as failure:
        await runtime_execution.create_execution(
            runtime, item, runtime_execution.snapshot(runtime)
        )

    message = str(failure.value)
    assert "relay_cloud" in message
    assert "select a Provider again" in message
    assert "initialize() returned false" not in message

    # Re-selecting a live Provider must clear the stale identity and let the
    # next admission build a backend again.
    reloaded.apply_her_v3_target(reloaded.prepare_her_v3_provider("vllm_lan"))
    runtime._session_executions.clear()
    execution = await runtime_execution.create_execution(
        runtime, item, runtime_execution.snapshot(runtime)
    )
    assert execution.values["backend_manager"].current_backend is not None


# HASHI-Fingerprint: hfp_29847c8e7e4e4c1f900c43deb80b46a4
