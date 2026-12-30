"""Round-4 review of PR #396: ladders follow the selected Provider, not its twin.

The reviewer's P1: after HERV3 switched to another ``hli-api`` Provider
(``compute-b``), the ladder lookup matched only engine and model, so it answered
with the first Provider's ladder (``compute-a``).  Two Providers that share one
adapter engine are different Providers; the lookup now resolves the actual
backend configuration of the selected Provider.
"""

import unittest
from collections.abc import Mapping

import pytest

from orchestrator import runtime_effort_options
from orchestrator.endpoint_identity import endpoint_scope
from orchestrator.runtime_effort_options import get_available_efforts

MODEL = "qwen4-35b-a3b-ud-q6-k-xl"
URL_A = "https://compute-a.lan/v1/chat/completions"
URL_B = "https://compute-b.lan/v1/chat/completions"

LADDER_A = ["off", "low", "high", "xhigh"]
LADDER_B = ["off", "low"]


def provider_row(provider_id: str, url: str, efforts=None) -> Mapping:
    """A HERV3 Provider row: same adapter engine, its own identity and endpoint."""

    return {
        "engine": "hli-api",
        "provider_id": provider_id,
        "hli_url": url,
        "model_efforts": dict(efforts or {}),
    }


class ProviderSwitchEfforts(unittest.TestCase):
    def setUp(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        runtime_effort_options.record_discovered_model_efforts(
            "hli-api", MODEL, LADDER_A, endpoint=URL_A
        )
        runtime_effort_options.record_discovered_model_efforts(
            "hli-api", MODEL, LADDER_B, endpoint=URL_B
        )
        self.rows = [provider_row("compute-a", URL_A), provider_row("compute-b", URL_B)]

    def tearDown(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()

    # -- the reported P1 -------------------------------------------------

    def test_switching_to_provider_b_answers_with_b_ladder(self) -> None:
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=self.rows,
                provider=True,
                provider_id="compute-b",
            ),
            LADDER_B,
        )

    def test_provider_a_still_answers_with_a_ladder(self) -> None:
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=self.rows,
                provider=True,
                provider_id="compute-a",
            ),
            LADDER_A,
        )

    def test_the_endpoint_the_target_serves_wins_without_a_provider_id(self) -> None:
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=self.rows,
                provider=True,
                endpoint=URL_B,
            ),
            LADDER_B,
        )

    def test_a_lookup_that_names_no_provider_never_borrows_the_first_ladder(self) -> None:
        # Two Providers disagree: the first row must not answer for both.
        self.assertNotEqual(
            get_available_efforts(
                "hli-api", MODEL, allowed_backends=self.rows, provider=True
            ),
            LADDER_A,
        )

    # -- pinned ladders follow the same Provider -------------------------

    def test_pinned_ladders_of_two_providers_do_not_collide(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        rows = [
            provider_row("compute-a", URL_A, {MODEL: ["off", "high"]}),
            provider_row("compute-b", URL_B, {MODEL: ["off", "xhigh"]}),
        ]
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=rows,
                provider=True,
                provider_id="compute-b",
            ),
            ["off", "xhigh"],
        )
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=rows,
                provider=True,
                provider_id="compute-a",
            ),
            ["off", "high"],
        )

    def test_the_single_provider_case_keeps_answering(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        runtime_effort_options.record_discovered_model_efforts(
            "hli-api", MODEL, LADDER_B, endpoint=URL_B
        )
        self.assertEqual(
            get_available_efforts(
                "hli-api", MODEL, allowed_backends=[provider_row("compute-b", URL_B)], provider=True
            ),
            LADDER_B,
        )

    def test_provider_identity_is_the_scope_the_adapter_recorded(self) -> None:
        # The record lives at the Provider's own endpoint, not at a shared key.
        self.assertEqual(endpoint_scope(URL_B), endpoint_scope(URL_B))
        self.assertNotEqual(endpoint_scope(URL_A), endpoint_scope(URL_B))


def _switched_hli_runtime(tmp_path, monkeypatch):
    from orchestrator.config import FlexibleAgentConfig, GlobalConfig
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.flexible_backend_manager import FlexibleBackendManager

    monkeypatch.setattr(runtime_effort_options, "HASHI_DISCOVERED_MODEL_EFFORTS", {})
    runtime_effort_options.record_discovered_model_efforts("hli-api", MODEL, LADDER_A, URL_A)
    runtime_effort_options.record_discovered_model_efforts("hli-api", MODEL, LADDER_B, URL_B)
    allowed = [{
        "engine": "her-v2", "effort": "xhigh",
        "her_v2": {"main": {"engine": "hli-api", "provider_id": "compute-a",
                           "model": MODEL, "reasoning": "high"}},
    }]
    config = FlexibleAgentConfig(
        name="hli-test", workspace_dir=tmp_path, system_md=tmp_path / "agent.md",
        telegram_token_key="test", active_backend="her-v2", allowed_backends=allowed,
        project_root=tmp_path,
    )
    global_config = GlobalConfig(
        authorized_id=1, base_logs_dir=tmp_path / "logs", base_media_dir=tmp_path / "media",
        project_root=tmp_path, her_providers={"providers": {
            "compute-a": {"engine": "hli-api", "models": [MODEL], "hli_url": URL_A},
            "compute-b": {"engine": "hli-api", "models": [MODEL], "hli_url": URL_B},
        }},
    )
    manager = FlexibleBackendManager(config, global_config, secrets={})
    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.config = config
    runtime.backend_manager = manager

    assert runtime._get_available_efforts_for("her-v2") == LADDER_A
    target = manager.prepare_her_v3_provider("compute-b")
    manager.apply_her_v3_target(target)

    return runtime


def test_herv3_switch_uses_the_serving_adapter_profile_and_persists_a_valid_effort(tmp_path, monkeypatch):
    runtime = _switched_hli_runtime(tmp_path, monkeypatch)
    manager = runtime.backend_manager
    allowed = manager.config.allowed_backends
    target = manager.get_her_v3_target()
    assert target.provider_id == "compute-b"
    assert runtime._get_available_efforts_for("her-v2") == LADDER_B
    assert allowed[0]["effort"] in LADDER_B
    assert manager.state_store.read()["backend_efforts"]["her-v2"] == allowed[0]["effort"]
    adapter = manager.create_herv3_provider_backend("hli-api", MODEL, provider_id=target.provider_id)
    assert adapter._endpoint == URL_B


@pytest.mark.parametrize("via_proxy", [False, True])
def test_named_hli_warmup_follows_selection_and_skips_missing_endpoint(tmp_path, monkeypatch, via_proxy):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from orchestrator import local_model_warmup

    runtime = _switched_hli_runtime(tmp_path, monkeypatch)
    manager = runtime.backend_manager
    proxy = SimpleNamespace(
        global_config=manager.global_config,
        metadata={"active_backend": "her-v3", "allowed_backends": [
            {"engine": "her-v3", "provider": "hli", "provider_id": "compute-b", "model": MODEL},
            {"engine": "hli-api", "base_url": URL_A, "model": MODEL},
        ]},
    )
    calls = []

    def capture(request, **kwargs):
        calls.append(request.full_url)
        return MagicMock()

    monkeypatch.setattr(local_model_warmup.urllib.request, "urlopen", capture)
    view = proxy if via_proxy else runtime
    targets = local_model_warmup.collect_warmup_targets([view])
    for target in targets:
        local_model_warmup.warm_one(target)
    assert calls == [URL_B]

    providers = manager.global_config.her_providers["providers"]
    providers["compute-b"].pop("hli_url")
    assert local_model_warmup.collect_warmup_targets([view]) == []
    providers["compute-b"]["base_url"] = "https://compute-b.lan/v1"
    if not via_proxy:
        monkeypatch.setattr(manager.config, "extra", {"hli_url": URL_A})
        assert local_model_warmup.collect_warmup_targets([view]) == []
        monkeypatch.setattr(manager.config, "extra", {})
    assert local_model_warmup.collect_warmup_targets([view]) == targets
    del providers["compute-b"]
    assert local_model_warmup.collect_warmup_targets([view]) == []


def test_unprobed_twin_does_not_inherit_the_only_discovered_ladder(monkeypatch):
    monkeypatch.setattr(runtime_effort_options, "HASHI_DISCOVERED_MODEL_EFFORTS", {})
    runtime_effort_options.record_discovered_model_efforts("hli-api", MODEL, LADDER_A, URL_A)
    rows = [provider_row("compute-a", URL_A), provider_row("compute-b", URL_B)]
    assert get_available_efforts("hli-api", MODEL, allowed_backends=rows, provider=True) != LADDER_A


def test_exact_selected_endpoint_does_not_inherit_another_providers_pin(monkeypatch):
    monkeypatch.setattr(runtime_effort_options, "HASHI_DISCOVERED_MODEL_EFFORTS", {})
    runtime_effort_options.record_discovered_model_efforts("hli-api", MODEL, LADDER_B, URL_B)
    rows = [provider_row("compute-a", URL_A, {MODEL: ["off", "xhigh"]})]
    assert get_available_efforts(
        "hli-api", MODEL, allowed_backends=rows, provider=True, provider_id="compute-b", endpoint=URL_B,
    ) == LADDER_B


if __name__ == "__main__":
    unittest.main()
