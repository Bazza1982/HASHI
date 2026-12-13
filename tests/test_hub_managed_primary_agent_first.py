import asyncio
from pathlib import Path

import pytest

from orchestrator import startup_manager as sm


@pytest.mark.parametrize(
    "value,expected",
    [("1", True), (" 1 ", True), ("0", False), ("", False), ("true", False), ("yes", False)],
)
def test_hub_managed_flag_is_read_from_the_environment(monkeypatch, value, expected):
    monkeypatch.setenv("HASHI_HUB_MANAGED", value)
    assert sm._hub_managed_startup_enabled() is expected


def test_hub_managed_flag_defaults_to_false(monkeypatch):
    monkeypatch.delenv("HASHI_HUB_MANAGED", raising=False)
    assert sm._hub_managed_startup_enabled() is False


def test_the_primary_agent_prefers_the_assistant():
    assert sm._primary_agent_name(["kqs", "assistant", "zoe"]) == "assistant"
    assert sm._primary_agent_name(["kqs", "zoe"]) == "kqs"
    assert sm._primary_agent_name([]) is None


def test_every_other_agent_is_deferred_under_hub_management(monkeypatch):
    monkeypatch.setenv("HASHI_HUB_MANAGED", "1")
    assert sm._deferred_agent_names(["assistant", "kqs", "zoe"]) == frozenset({"kqs", "zoe"})
    assert sm._deferred_agent_names(["assistant"]) == frozenset()
    assert sm._deferred_agent_names([]) == frozenset()


def test_nothing_is_deferred_outside_hub_management(monkeypatch):
    monkeypatch.delenv("HASHI_HUB_MANAGED", raising=False)
    assert sm._deferred_agent_names(["assistant", "kqs", "zoe"]) == frozenset()
    monkeypatch.setenv("HASHI_HUB_MANAGED", "0")
    assert sm._deferred_agent_names(["assistant", "kqs"]) == frozenset()


def test_a_deferred_failure_is_logged_instead_of_escaping(caplog):
    async def boom():
        raise RuntimeError("no backend for this Agent")

    async def scenario():
        task = asyncio.create_task(boom())
        await asyncio.sleep(0)
        sm._note_deferred_agent(task)

    with caplog.at_level("WARNING", logger="BridgeU.Bridge"):
        asyncio.run(scenario())
    assert "Deferred Agent startup failed" in caplog.text
    assert "RuntimeError" in caplog.text


def test_the_banner_starts_agents_through_the_deferral_wrapper():
    source = Path(sm.__file__).read_text(encoding="utf-8")
    assert 'asyncio.create_task(_start_or_defer(name), name=f"boot-{name}")' in source
    assert "if agent_name in _deferred_agents:" in source
    assert "_background_agent_starts.append(deferred)" in source
    assert "deferred.add_done_callback(_note_deferred_agent)" in source


def test_the_display_gate_matches_the_release_gate(monkeypatch):
    monkeypatch.setenv("HASHI_HUB_MANAGED", "1")
    boot = {"assistant": "online", "support": "pending"}
    assert sm._gating_boot_states(boot) == {"assistant": "online"}


def test_every_agent_gates_a_local_boot(monkeypatch):
    monkeypatch.delenv("HASHI_HUB_MANAGED", raising=False)
    boot = {"assistant": "online", "support": "pending"}
    assert sm._gating_boot_states(boot) == boot


def test_a_released_boot_keeps_its_readiness_and_phase():
    released = {
        "ready": True,
        "services_ready": True,
        "phase": "agents_ready",
        "percent": 100,
        "agent_percent": 100,
        "degraded": False,
    }
    late = {
        "ready": False,
        "services_ready": False,
        "phase": "agents_degraded",
        "percent": 80,
        "agent_percent": 80,
        "degraded": True,
        "agent_states": {"assistant": "online", "support": "online"},
    }
    merged = sm._keep_released_status(late, released)
    assert merged["services_ready"] is True
    assert merged["ready"] is True
    assert merged["phase"] == "agents_ready"
    assert merged["percent"] == 100
    assert merged["agent_states"] == {"assistant": "online", "support": "online"}


def test_a_boot_that_never_released_publishes_the_snapshot_as_is():
    late = {"ready": False, "services_ready": False, "percent": 40}
    assert sm._keep_released_status(late, {"services_ready": False}) == late


def test_the_deferred_wrapper_keeps_the_startup_task_result_contract():
    source = Path(sm.__file__).read_text(encoding="utf-8")
    assert 'return agent_name, (True, "deferred to the background")' in source
    assert "return await _start_initial_agent(agent_name)" in source
