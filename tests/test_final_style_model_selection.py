"""Contract tests for cross-model final-style rewriting.

Covers the three facts the card asks for: a configured rewrite model really is
used, an unavailable model falls back to the main model without losing the
answer, and the user's style preferences reach the presentation call.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from adapters.her_v2 import HERv2Adapter
from adapters.her_v2_provider import (
    HashiStageProvider,
    _ConfiguredFinalStyleRenderer,
)
from orchestrator import final_style_policy
from orchestrator.her_v2.config import HERv2Config
from orchestrator.her_v2.models import Stage
from orchestrator.her_v2.presentation import FinalStyleRequest
from orchestrator.her_v2.prompts import render_final_style_system_prompt


def _config(engine: str = "deepseek-api") -> HERv2Config:
    return HERv2Config.from_mapping(
        {
            "profiles": {
                name: {"engine": engine, "model": f"{engine.split('-')[0]}/{name}"}
                for name in (
                    "lightweight",
                    "triage",
                    "premium",
                    "reviewer",
                    "orchestrator",
                )
            }
        }
    )


def _settings(**kwargs) -> final_style_policy.FinalStyleSettings:
    return final_style_policy.FinalStyleSettings(enabled=True, **kwargs)


def _adapter_stub() -> SimpleNamespace:
    return SimpleNamespace(
        logger=logging.getLogger("test-final-style"),
        _backend_manager=lambda: None,
        _final_style_provider_option=lambda choice: None,
    )


def test_follow_main_uses_the_immediate_response_profile():
    config = _config()
    expected = config.profile_for(Stage.IMMEDIATE_RESPONSE)

    resolved = HERv2Adapter._final_style_profile(_adapter_stub(), config, _settings())

    assert (resolved.engine, resolved.model) == (expected.engine, expected.model)


def test_a_configured_rewrite_model_is_really_selected():
    config = _config()
    settings = _settings(
        model=final_style_policy.FinalStyleModel(
            mode="fixed",
            engine="deepseek-api",
            model="deepseek/premium",
        )
    )

    resolved = HERv2Adapter._final_style_profile(_adapter_stub(), config, settings)

    assert resolved.model == "deepseek/premium"
    assert resolved.model != config.profile_for(Stage.IMMEDIATE_RESPONSE).model


def test_a_removed_rewrite_model_falls_back_to_the_main_model(caplog):
    config = _config()
    settings = _settings(
        model=final_style_policy.FinalStyleModel(
            mode="fixed", engine="deepseek-api", model="deepseek/gone"
        )
    )

    with caplog.at_level(logging.WARNING):
        resolved = HERv2Adapter._final_style_profile(_adapter_stub(), config, settings)

    assert resolved.model == config.profile_for(Stage.IMMEDIATE_RESPONSE).model
    assert "deepseek-api:deepseek/gone" in caplog.text


def _request(*, preferences: tuple[str, ...] = ()) -> FinalStyleRequest:
    return FinalStyleRequest(
        event_id="turn-1:final-style",
        turn_id="turn-1",
        draft_text="Main model draft with a lot of process detail.",
        current_request="What changed?",
        style_preferences=preferences,
    )


@pytest.mark.asyncio
async def test_renderer_injects_the_user_preferences_into_the_request():
    captured: dict[str, object] = {}

    class Provider:
        async def package_final_style(self, profile, *, request, request_id):
            captured["profile"] = profile
            captured["request"] = request
            return json.dumps({"decision": "rewrite", "text": "Rewritten briefly."})

    profile = _config().profile_for(Stage.IMMEDIATE_RESPONSE)
    renderer = _ConfiguredFinalStyleRenderer(
        provider=Provider(),
        profile=profile,
        source=SimpleNamespace(usable=False, guidance=""),
        request_id="request-1",
        logger=logging.getLogger("test-final-style"),
        preferences=("Length: keep the answer to a few short sentences.",),
    )

    result = await renderer.render(_request())

    assert result.decision == "rewrite"
    assert result.text == "Rewritten briefly."
    sent = captured["request"]
    assert sent.style_preferences == (
        "Length: keep the answer to a few short sentences.",
    )
    assert captured["profile"] is profile


@pytest.mark.asyncio
async def test_renderer_keeps_the_draft_when_the_style_model_fails():
    class Provider:
        async def package_final_style(self, profile, *, request, request_id):
            raise RuntimeError("style provider is down")

    renderer = _ConfiguredFinalStyleRenderer(
        provider=Provider(),
        profile=_config().profile_for(Stage.IMMEDIATE_RESPONSE),
        source=SimpleNamespace(usable=False, guidance=""),
        request_id="request-2",
        logger=logging.getLogger("test-final-style"),
    )

    result = await renderer.render(_request())

    assert result.decision == "keep"
    assert result.text == _request().draft_text
    assert result.fallback is True
    assert result.error_type == "RuntimeError"


@pytest.mark.asyncio
async def test_provider_payload_carries_the_preferences_and_the_system_prompt():
    captured: dict[str, str] = {}

    class Provider:
        async def _package_persona_text(
            self,
            profile,
            *,
            prompt,
            system_prompt,
            request_id,
            **kwargs,
        ):
            captured["prompt"] = prompt
            captured["system"] = system_prompt
            return json.dumps({"decision": "keep"})

    await HashiStageProvider.package_final_style(
        Provider(),
        _config().profile_for(Stage.IMMEDIATE_RESPONSE),
        request=_request(preferences=("Report the outcome only.",)),
        request_id="request-3",
    )

    payload = json.loads(captured["prompt"].split("\n", 1)[1])
    assert payload["user_style_preferences"] == ["Report the outcome only."]
    assert payload["main_model_draft"] == _request().draft_text
    assert "user's style preferences" in captured["system"]
    assert "Never change facts" in captured["system"]


def test_style_facing_prompt_asset_is_the_one_rendered():
    text = render_final_style_system_prompt()

    assert "presentation-only" in text
    assert "user's style preferences come first" in text
    assert '"decision":"keep"' in text
# HASHI-Fingerprint: hfp_3b9826c6278b4fd09e07f5c991de265e

def test_a_disabled_provider_falls_back_instead_of_using_the_routing_slot(caplog):
    """The saved Provider is disabled; the main model must do the check.

    The routing slots still name the same model, which is exactly why the
    catalogue's availability has to be checked before they are used.
    """

    config = _config()
    choice = final_style_policy.FinalStyleModel(
        mode="fixed",
        engine="deepseek-api",
        model="deepseek/premium",
        provider_id="relay",
    )
    stub = SimpleNamespace(
        logger=logging.getLogger("test-final-style"),
        _backend_manager=lambda: None,
        _final_style_provider_option=lambda selected: {
            "provider_id": "relay",
            "engine": "deepseek-api",
            "models": ["deepseek/premium"],
            "available": False,
            "reason": "no key",
        },
    )

    with caplog.at_level(logging.WARNING):
        resolved = HERv2Adapter._final_style_profile(
            stub, config, _settings(model=choice)
        )

    assert resolved.model == config.profile_for(Stage.IMMEDIATE_RESPONSE).model
    assert "deepseek-api:deepseek/premium" in caplog.text
    assert "no key" in caplog.text


def _compat_slot_config() -> HERv2Config:
    """A config whose routing slots still name the removed Provider's model.

    ``compat`` stands for the slot the instance keeps for a Provider that was
    deleted: same adapter, same model, no Provider id.
    """

    from orchestrator.her_v2.config import DEFAULT_STAGE_ROLES, ProviderProfile

    profiles = {
        name: ProviderProfile(
            name=name, engine="openai-compatible-api", model="main-draft-model"
        )
        for name in ("lightweight", "triage", "premium", "reviewer")
    }
    profiles["compat"] = ProviderProfile(
        name="compat", engine="openai-compatible-api", model="qwen3-32b"
    )
    return HERv2Config(profiles=profiles, stage_roles=dict(DEFAULT_STAGE_ROLES))


def _catalogue_manager(*provider_names: str):
    """A manager whose catalogue is built by the real configuration code."""

    from orchestrator.flexible_backend_manager import FlexibleBackendManager
    from orchestrator.her_v2.v3_config import (
        HERv3ModelTarget,
        build_v3_provider_options,
    )

    profiles = {
        name: {"engine": "openai-compatible-api", "models": ["qwen3-32b"]}
        for name in provider_names
    }
    options = build_v3_provider_options(
        [], profiles, HERv3ModelTarget(provider_names[0], "qwen3-32b")
    )
    manager = SimpleNamespace(get_her_v3_provider_options=lambda: options)
    for method in ("_her_v3_provider_option_by_id", "_her_v3_provider_option"):
        setattr(
            manager,
            method,
            getattr(FlexibleBackendManager, method).__get__(manager),
        )
    return manager


def _real_adapter_stub(manager):
    stub = SimpleNamespace(
        logger=logging.getLogger("test-final-style"),
        _backend_manager=lambda: manager,
    )
    stub._final_style_provider_option = (
        HERv2Adapter._final_style_provider_option.__get__(stub)
    )
    return stub


def test_a_removed_provider_never_borrows_another_providers_routing_slot(caplog):
    """relay_cloud is gone; vllm_lan runs the same model on the same adapter.

    The main model performs the check.  Falling through to the anonymous
    ``compat`` slot would send the rewrite, and its bill, to vllm_lan.
    """

    config = _compat_slot_config()
    choice = final_style_policy.FinalStyleModel(
        mode="fixed",
        engine="openai-compatible-api",
        model="qwen3-32b",
        provider_id="relay_cloud",
    )

    with caplog.at_level(logging.WARNING):
        resolved = HERv2Adapter._final_style_profile(
            _real_adapter_stub(_catalogue_manager("vllm_lan")),
            config,
            _settings(model=choice),
        )

    assert resolved.model == "main-draft-model"
    assert resolved.provider_id is None
    assert "no longer configured" in caplog.text


def test_an_identified_choice_still_resolves_exactly_when_the_provider_is_there():
    config = _compat_slot_config()
    choice = final_style_policy.FinalStyleModel(
        mode="fixed",
        engine="openai-compatible-api",
        model="qwen3-32b",
        provider_id="relay_cloud",
    )

    resolved = HERv2Adapter._final_style_profile(
        _real_adapter_stub(_catalogue_manager("vllm_lan", "relay_cloud")),
        config,
        _settings(model=choice),
    )

    assert resolved.model == "qwen3-32b"
    assert resolved.provider_id == "relay_cloud"


def test_a_legacy_engine_only_choice_keeps_the_routing_slot_fallback():
    """No Provider catalogue at all: an engine-only selection still works."""

    from orchestrator.flexible_backend_manager import FlexibleBackendManager

    config = _compat_slot_config()
    choice = final_style_policy.FinalStyleModel(
        mode="fixed", engine="openai-compatible-api", model="qwen3-32b"
    )
    manager = SimpleNamespace(get_her_v3_provider_options=lambda: [])
    for method in ("_her_v3_provider_option_by_id", "_her_v3_provider_option"):
        setattr(
            manager,
            method,
            getattr(FlexibleBackendManager, method).__get__(manager),
        )

    resolved = HERv2Adapter._final_style_profile(
        _real_adapter_stub(manager), config, _settings(model=choice)
    )

    assert resolved.name == "compat"
    assert resolved.model == "qwen3-32b"


def test_a_model_outside_the_routing_slots_resolves_from_the_provider_catalogue():
    config = _config()
    choice = final_style_policy.FinalStyleModel(
        mode="fixed", engine="deepseek-api", model="deepseek/extra-model"
    )
    stub = SimpleNamespace(
        logger=logging.getLogger("test-final-style"),
        _backend_manager=lambda: None,
        _final_style_provider_option=lambda selected: {
            "provider_id": "primary",
            "engine": "deepseek-api",
            "models": ["deepseek/extra-model"],
            "available": True,
        },
    )

    resolved = HERv2Adapter._final_style_profile(
        stub, config, _settings(model=choice)
    )

    assert resolved.model == "deepseek/extra-model"
    assert resolved.provider_id == "primary"
