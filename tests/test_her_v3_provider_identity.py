"""HERV3 Provider identity: two Providers may share one inference adapter.

The allowlist and the persisted target carry the Provider id (the
``her_providers.providers`` configuration key).  ``engine`` keeps naming the
adapter only, so endpoint and credential resolution cannot collapse two
differently configured Providers into whichever was configured first.
"""
from __future__ import annotations

from unittest.mock import Mock

import pytest

from adapters.her_v2_provider import HashiStageProvider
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
    tmp_path, *, allowlist=None, main_provider_id=None, secrets=None
) -> FlexibleBackendManager:
    workspace = tmp_path / "agent"
    workspace.mkdir()
    main: dict = {"engine": ENGINE, "model": MODEL, "reasoning": "high"}
    if main_provider_id:
        main["provider_id"] = main_provider_id
    her_v2: dict = {"main": dict(main)}
    if allowlist is not None:
        her_v2["v3_provider_allowlist"] = list(allowlist)
    config = FlexibleAgentConfig(
        name="dual-provider-agent",
        workspace_dir=workspace,
        system_md=workspace / "agent.md",
        telegram_token_key="dual-provider-agent",
        active_backend="her-v2",
        allowed_backends=[
            {
                "engine": "her-v2",
                "model": "role-configured",
                "effort": "high",
                "her_v2": her_v2,
            }
        ],
        project_root=workspace,
    )
    global_config = GlobalConfig(
        authorized_id=1,
        base_logs_dir=workspace / "logs",
        base_media_dir=workspace / "media",
        project_root=workspace,
        her_providers={
            "providers": {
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
        },
    )
    return FlexibleBackendManager(config, global_config, secrets=dict(secrets or {}))


def _payload(raw: dict) -> dict:
    return {
        "main": {"engine": ENGINE, "model": MODEL, "provider_id": raw["provider_id"]},
        "v3_provider_allowlist": ["vllm_lan", "relay_cloud"],
    }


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
# HASHI-Fingerprint: hfp_29847c8e7e4e4c1f900c43deb80b46a4
