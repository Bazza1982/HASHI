"""One real turn: model A executes, a different configured model rewrites."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from adapters.base import BackendResponse, TokenUsage
from adapters.her_v2 import HashiStageProvider, HERv2Adapter
from orchestrator.pcm import render_pcm_document
from tests.test_her_v2_adapter import (
    _FakeBackend,
    _FakeManager,
    _agent_config,
    _global_config,
)


MAIN_MODEL = "deepseek-api/flash"
STYLE_MODEL = "deepseek-api/reasoner"
REWRITTEN = "Rewritten briefly for the user."


def _profiles() -> dict[str, dict[str, str]]:
    """Flash does the work; the premium role is a second configured model."""

    profiles = {
        role: {"engine": "deepseek-api", "model": MAIN_MODEL}
        for role in ("lightweight", "triage", "premium", "orchestrator")
    }
    profiles["reviewer"] = {"engine": "deepseek-api", "model": STYLE_MODEL}
    return profiles


@pytest.mark.asyncio
async def test_a_turn_uses_the_configured_rewrite_model(tmp_path):
    calls: list[dict[str, str]] = []

    class StyleBackend(_FakeBackend):
        async def generate_response(
            self,
            prompt,
            request_id,
            is_retry=False,
            silent=False,
            on_stream_event=None,
            provider_call_limit=None,
        ):
            self.prompt = prompt
            if ":final-style:" in request_id:
                return BackendResponse(
                    text=json.dumps({"decision": "rewrite", "text": REWRITTEN}),
                    duration_ms=1,
                    usage=TokenUsage(input_tokens=10, output_tokens=5),
                )
            return BackendResponse(
                text="Main model draft with a long process description.",
                duration_ms=1,
                usage=TokenUsage(input_tokens=10, output_tokens=5),
            )

    class StyleManager(_FakeManager):
        agent_mode = "fixed"

        def _her_v3_provider_option(self, requested):
            return {
                "provider_id": "primary",
                "engine": "deepseek-api",
                "models": [MAIN_MODEL, STYLE_MODEL],
                "available": True,
            }

        def create_ephemeral_backend(
            self, selected_engine, target_model=None, provider_id=None, **kwargs
        ):
            backend = StyleBackend(self.system_md)
            calls.append(
                {
                    "engine": selected_engine,
                    "model": target_model or "",
                    "provider_id": provider_id or "",
                    "backend": backend,
                }
            )
            backend.input_capability = SimpleNamespace(
                input_modalities=frozenset({"text"}), source="test"
            )
            backend.capabilities.output_modalities = frozenset({"text"})
            self.backends.append(backend)
            return backend

    config = _agent_config(tmp_path, her_v2={"profiles": _profiles()}, effort="zero")
    config.extra["final_style"] = True
    config.system_md.write_text(
        render_pcm_document(
            persona="Address the user as Boss.",
            system="Follow HASHI policy.",
        ),
        encoding="utf-8",
    )
    state = config.workspace_dir / "state" / "final_style.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps(
            {
                "version": 2,
                "enabled": True,
                "model": {
                    "mode": "fixed",
                    "engine": "deepseek-api",
                    "model": STYLE_MODEL,
                },
                "length": "concise",
            }
        ),
        encoding="utf-8",
    )

    manager = StyleManager(config.system_md)
    provider = HashiStageProvider(backend_manager=manager, on_stream_event=None)
    config._her_v2_stage_provider = provider
    # The live runtime is where the Agent's Provider catalogue and workspace
    # both live; the adapter resolves the rewrite model through it.
    config._hashi_runtime = SimpleNamespace(
        backend_manager=manager,
        workspace_dir=config.workspace_dir,
    )
    adapter = HERv2Adapter(config, _global_config(tmp_path))

    assert await adapter.initialize()
    try:
        response = await adapter.generate_response(
            "What changed?", "request-style-model"
        )
    finally:
        await adapter.shutdown()

    assert response.is_success, response.text
    assert response.text == REWRITTEN
    models = [call["model"] for call in calls]
    assert MAIN_MODEL in models
    assert STYLE_MODEL in models
    # The rewrite call ran on the chosen model and carried the user's length
    # preference into the presentation prompt.
    style_calls = [
        call for call in calls if "FINAL STYLE INPUT" in call["backend"].prompt
    ]
    assert len(style_calls) == 1
    assert style_calls[0]["model"] == STYLE_MODEL
    assert "few short sentences" in style_calls[0]["backend"].prompt


@pytest.mark.asyncio
async def test_an_unavailable_rewrite_model_still_delivers_the_answer(tmp_path):
    calls: list[str] = []

    class StyleManager(_FakeManager):
        agent_mode = "fixed"

        def create_ephemeral_backend(
            self, selected_engine, target_model=None, provider_id=None, **kwargs
        ):
            calls.append(target_model or "")
            backend = _FakeBackend(self.system_md)
            backend.input_capability = SimpleNamespace(
                input_modalities=frozenset({"text"}), source="test"
            )
            backend.capabilities.output_modalities = frozenset({"text"})
            self.backends.append(backend)
            return backend

    config = _agent_config(tmp_path, her_v2={"profiles": _profiles()}, effort="zero")
    config.extra["final_style"] = True
    config.system_md.write_text(
        render_pcm_document(persona="Address the user as Boss.", system="Policy."),
        encoding="utf-8",
    )
    state = config.workspace_dir / "state" / "final_style.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps(
            {
                "version": 2,
                "enabled": True,
                "model": {
                    "mode": "fixed",
                    "engine": "removed-api",
                    "model": "removed/model",
                },
            }
        ),
        encoding="utf-8",
    )

    manager = StyleManager(config.system_md)
    provider = HashiStageProvider(backend_manager=manager, on_stream_event=None)
    config._her_v2_stage_provider = provider
    adapter = HERv2Adapter(config, _global_config(tmp_path))

    assert await adapter.initialize()
    try:
        response = await adapter.generate_response(
            "What changed?", "request-style-fallback"
        )
    finally:
        await adapter.shutdown()

    assert response.is_success, response.text
    # The removed model is never called; the answer still reaches the user.
    assert "removed/model" not in calls
    assert response.text
# HASHI-Fingerprint: hfp_141a8310036744d6a48c2f29b705ab4c
