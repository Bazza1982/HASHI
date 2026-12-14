"""A pinned /call renderer must survive config validation and reach the Worker.

The pin lived in the phone profile, but the profile allow-list rejected it and
the opening payload never carried it, so /call silently used the default
renderer. These tests drive the real opening entry and the real Worker-side
reader of the opening state.
"""

from types import SimpleNamespace

import pytest

from orchestrator.session_store import SessionStore
from orchestrator.frontend_call.config import CallConfig
from orchestrator.frontend_call.contract import CallError
from orchestrator.frontend_call.ports import HashiPorts
from orchestrator.frontend_live_voice import worker_actions

TARGETS = {
    "stt-1": {"id": "stt-1", "kind": "stt", "voices": [], "options": {}},
    "tts-1": {"id": "tts-1", "kind": "tts", "voices": ["v1"], "options": {}},
}
SLOTS = {
    "stt": {"target_id": "stt-1"},
    "tts": {"target_id": "tts-1", "voice_id": "v1"},
}


def test_a_profile_may_pin_a_renderer_provider(tmp_path):
    config = CallConfig(tmp_path / "call_config.json")
    assert (
        config.validate_profile({"renderer": "compute-b", **SLOTS}, TARGETS)["renderer"]
        == "compute-b"
    )
    assert (
        config.validate_profile(
            {"renderer": {"provider_id": "compute-b"}, **SLOTS}, TARGETS
        )["renderer"]
        == "compute-b"
    )


@pytest.mark.parametrize("value", ["two words", {"provider_id": 7}, ["compute-b"]])
def test_an_unusable_pin_is_refused(tmp_path, value):
    config = CallConfig(tmp_path / "call_config.json")
    with pytest.raises(CallError) as raised:
        config.validate_profile({"renderer": value, **SLOTS}, TARGETS)
    assert raised.value.code == "call_profile_invalid"


@pytest.mark.parametrize("value", ["", "  "])
def test_a_blank_pin_means_no_pin(tmp_path, value):
    config = CallConfig(tmp_path / "call_config.json")
    assert (
        config.validate_profile({"renderer": value, **SLOTS}, TARGETS)["renderer"] == ""
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "profile, expected_pin, expected_reader",
    [
        ({"renderer": "compute-b", **SLOTS}, "compute-b", "compute-b"),
        (dict(SLOTS), None, ""),
    ],
)
async def test_the_opening_hands_the_pin_to_the_worker(
    tmp_path, monkeypatch, profile, expected_pin, expected_reader
):
    store = SessionStore(tmp_path / "sessions.db", instance_id="TEST")
    session = store.ensure_default_session(owner_id="owner", agent_id="lily")
    captured = []

    class Runtime:
        backend_manager = SimpleNamespace(
            current_backend=SimpleNamespace(config=SimpleNamespace(engine="codex-cli"))
        )

        async def phone_action_operation(self, operation, payload):
            captured.append((operation, payload))
            return {"text": "Hello there."}

    api = SimpleNamespace(
        config_path=tmp_path / "agents.json",
        session_store=store,
        _runtime_map=lambda: {"lily": Runtime()},
        _persistent_session_v1_ready=lambda: True,
    )
    monkeypatch.setattr(
        "orchestrator.frontend_call.ports.resolve_call_spoken_context",
        lambda *args, **kwargs: {
            "instructions": "Greet warmly.",
            "recent": [],
            "time_context": "evening",
        },
    )
    ports = HashiPorts(api)
    binding = {
        "agent_id": "lily",
        "session_id": session["session_id"],
        "context_generation": session["context_generation"],
        "call_id": "call-1",
        "client_id": "client-1",
    }

    assert await ports.opening("owner", binding, profile, TARGETS) == "Hello there."

    operation, payload = captured[0]
    assert operation == "call_speak"
    state = payload["state"]
    forwarded = state.get("phone_config") or {}
    assert forwarded.get("renderer") == expected_pin
    # The Worker resolves the pin from exactly this state.
    assert worker_actions._explicit_call_renderer(state) == expected_reader


@pytest.mark.anyio
async def test_a_worker_side_failure_keeps_its_call_facts_across_ipc(
    tmp_path, monkeypatch
):
    """The opening must report the Call code and guidance, not 502/empty."""

    from orchestrator.function_worker_host import FunctionWorkerHost
    from orchestrator.function_worker_supervisor import (
        AgentRuntimeHandle,
        PhoneActionFailed,
    )
    from orchestrator.frontend_call.contract import PHONE_ACTION_ERROR_KEY

    guidance = (
        "No tool-free conversational model provider is configured for /call. "
        "Configure an API provider or a local model."
    )

    async def failing_action(runtime, operation, payload):
        raise CallError("live_call_model_unconfigured", 503, guidance)

    monkeypatch.setattr(
        "orchestrator.frontend_live_voice.worker_actions.handle_phone_action_operation",
        failing_action,
    )

    # 1. Inside the Worker: the failure becomes a structured result.
    runtime = SimpleNamespace(name="lily")
    worker = SimpleNamespace(
        runtime=runtime,
        _require_runtime=lambda: runtime,
        phase="ACTIVE",
        accepting=True,
        agent_name="lily",
    )
    result = await FunctionWorkerHost.handle_request(
        worker,
        "runtime.phone_action",
        {"operation": "call_speak", "payload": {"state": {}}},
    )
    assert result[PHONE_ACTION_ERROR_KEY]["code"] == "live_call_model_unconfigured"
    assert result[PHONE_ACTION_ERROR_KEY]["status"] == 503

    # 2. Across IPC: the supervisor unwraps it back into Call facts.
    class Route:
        async def route(self, method, params, *, timeout):
            assert method == "runtime.phone_action"
            return result

    with pytest.raises(PhoneActionFailed) as raised:
        await AgentRuntimeHandle.phone_action_operation(
            SimpleNamespace(_route=Route().route), "call_speak", {"state": {}}
        )
    assert raised.value.code == "live_call_model_unconfigured"
    assert raised.value.status == 503
    assert raised.value.message == guidance

    # 3. At the opening: those facts survive instead of call_opening_failed/502.
    store = SessionStore(tmp_path / "sessions.db", instance_id="TEST")
    session = store.ensure_default_session(owner_id="owner", agent_id="lily")
    failure = raised.value

    class Runtime:
        backend_manager = SimpleNamespace(
            current_backend=SimpleNamespace(config=SimpleNamespace(engine="codex-cli"))
        )

        async def phone_action_operation(self, operation, payload):
            raise failure

    api = SimpleNamespace(
        config_path=tmp_path / "agents.json",
        session_store=store,
        _runtime_map=lambda: {"lily": Runtime()},
        _persistent_session_v1_ready=lambda: True,
    )
    monkeypatch.setattr(
        "orchestrator.frontend_call.ports.resolve_call_spoken_context",
        lambda *args, **kwargs: {
            "instructions": "Greet warmly.",
            "recent": [],
            "time_context": "evening",
        },
    )
    binding = {
        "agent_id": "lily",
        "session_id": session["session_id"],
        "context_generation": session["context_generation"],
        "call_id": "call-1",
        "client_id": "client-1",
    }
    with pytest.raises(CallError) as failed:
        await HashiPorts(api).opening("owner", binding, {}, TARGETS)
    assert failed.value.code == "live_call_model_unconfigured"
    assert failed.value.status == 503
    assert failed.value.message == guidance
