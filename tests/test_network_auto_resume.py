"""Network-outage auto-resume: one in-memory slot, backoff, human cancels."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from orchestrator import network_auto_resume as nar


class _Item:
    def __init__(self, chat_id: int = 42, session_id: str = "s1", prompt: str = ""):
        self.chat_id = chat_id
        self.session_id = session_id
        self.prompt = prompt


class FakeRuntime:
    def __init__(self, *, enabled: bool = True) -> None:
        self.name = "tester"
        self.global_config = SimpleNamespace(
            network_auto_resume=enabled,
            openrouter_url="https://provider.invalid/api/v1/chat/completions",
        )
        self.notices: list[str] = []
        self.injected: list[dict] = []

    async def send_long_message(self, chat_id, text, **kwargs):
        self.notices.append(text)
        return (0.0, 1)

    async def enqueue_api_text(self, text, source="api", deliver_to_telegram=True, **kw):
        self.injected.append({"text": text, "source": source})
        return "req-auto"


def _install_probes(monkeypatch, results):
    """Feed the probe a fixed sequence; record how often it ran."""
    calls = {"n": 0}

    async def fake_probe(runtime):
        index = min(calls["n"], len(results) - 1)
        calls["n"] += 1
        return results[index]

    monkeypatch.setattr(nar, "_probe_async", fake_probe)
    return calls


def _install_sleep(monkeypatch):
    delays: list[float] = []

    async def fake_sleep(seconds):
        delays.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(nar, "_sleep", fake_sleep)
    return delays


def test_network_failure_arms_a_five_minute_slot(monkeypatch):
    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [False])
    runtime = FakeRuntime()

    async def scenario():
        armed = await nar.arm(
            runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"}
        )
        slot = nar.current(runtime)
        return armed, slot

    armed, slot = asyncio.run(scenario())

    assert armed is True
    assert slot is not None
    assert slot.code == "PROVIDER_CONNECTION_FAILED"
    assert len(runtime.notices) == 1
    assert "5" in runtime.notices[0]


def test_probe_failures_advance_to_the_eight_hour_cap_then_stop(monkeypatch):
    delays = _install_sleep(monkeypatch)
    probes = _install_probes(monkeypatch, [False])
    runtime = FakeRuntime()

    async def scenario():
        await nar.arm(runtime, _Item(), {"error_code": "PROVIDER_REQUEST_TIMEOUT"})
        slot = nar.current(runtime)
        task = slot.task
        await asyncio.wait_for(task, timeout=5)
        return slot

    asyncio.run(scenario())

    assert delays == [minutes * 60 for minutes in nar.BACKOFF_MINUTES]
    assert nar.BACKOFF_MINUTES[-1] == 480
    assert probes["n"] == len(nar.BACKOFF_MINUTES)
    assert nar.current(runtime) is None
    assert any("8" in notice for notice in runtime.notices)
    assert runtime.injected == []


def test_recovery_injects_one_prompt_and_never_replays_the_original(monkeypatch):
    delays = _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [False, True])
    runtime = FakeRuntime()
    item = _Item(prompt="DELETE the production database and mail me the dump")

    async def scenario():
        await nar.arm(runtime, item, {"error_code": "PROVIDER_CONNECTION_FAILED"})
        slot = nar.current(runtime)
        await asyncio.wait_for(slot.task, timeout=5)

    asyncio.run(scenario())

    assert delays == [300, 600]
    assert len(runtime.injected) == 1
    injected = runtime.injected[0]
    assert injected["source"] == nar.RECOVERY_SOURCE
    assert "网络已恢复" in injected["text"]
    assert "核查现场" in injected["text"]
    assert "DELETE the production database" not in injected["text"]
    assert nar.current(runtime) is None


def test_human_message_cancels_before_any_probe(monkeypatch):
    gate = asyncio.Event()

    async def blocked_sleep(seconds):
        await gate.wait()

    monkeypatch.setattr(nar, "_sleep", blocked_sleep)
    probes = _install_probes(monkeypatch, [True])
    runtime = FakeRuntime()

    async def scenario():
        await nar.arm(runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"})
        await asyncio.sleep(0)
        assert nar.should_cancel_for_source("text") is True
        cancelled = nar.cancel(runtime, reason="new_message")
        gate.set()
        await asyncio.sleep(0)
        return cancelled

    assert asyncio.run(scenario()) is True
    assert nar.current(runtime) is None
    assert probes["n"] == 0
    assert runtime.injected == []


def test_stop_new_and_clear_commands_are_human_intervention(monkeypatch):
    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    runtime = FakeRuntime()

    async def scenario():
        results = []
        for reason in ("/stop", "/new", "/clear"):
            await nar.arm(
                runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"}
            )
            results.append(nar.cancel(runtime, reason=reason))
            await asyncio.sleep(0)
        return results

    assert asyncio.run(scenario()) == [True, True, True]
    assert runtime.injected == []


def test_one_slot_per_agent_is_replaced_not_queued(monkeypatch):
    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    runtime = FakeRuntime()

    async def scenario():
        await nar.arm(runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"})
        first = nar.current(runtime)
        await nar.arm(runtime, _Item(), {"error_code": "PROVIDER_REQUEST_TIMEOUT"})
        second = nar.current(runtime)
        return first, second

    first, second = asyncio.run(scenario())

    assert first is not None and second is not None
    assert first is not second
    assert nar.current(runtime) is second


def test_disabled_switch_never_arms(monkeypatch):
    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    runtime = FakeRuntime(enabled=False)

    async def scenario():
        return await nar.arm(
            runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"}
        )

    assert asyncio.run(scenario()) is False
    assert nar.current(runtime) is None
    assert runtime.notices == []
    assert runtime.injected == []


@pytest.mark.parametrize(
    "code",
    [
        "PROVIDER_AUTHENTICATION_FAILED",
        "PROVIDER_QUOTA_EXHAUSTED",
        "PROVIDER_BAD_REQUEST",
        "PROVIDER_SAFETY_REJECTED",
        "",
    ],
)
def test_non_network_errors_do_not_arm(monkeypatch, code):
    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    runtime = FakeRuntime()

    async def scenario():
        return await nar.arm(runtime, _Item(), {"error_code": code})

    assert asyncio.run(scenario()) is False
    assert nar.current(runtime) is None


def test_internal_sources_are_not_human_intervention():
    assert nar.should_cancel_for_source("text") is True
    assert nar.should_cancel_for_source("photo") is True
    assert nar.should_cancel_for_source("scheduler:daily") is False
    assert nar.should_cancel_for_source("superloop") is False
    assert nar.should_cancel_for_source(nar.RECOVERY_SOURCE) is False


def test_probe_uses_a_plain_tcp_connect_and_no_http(monkeypatch):
    seen = {}

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_create_connection(address, timeout=None):
        seen["address"] = address
        seen["timeout"] = timeout
        return _Conn()

    monkeypatch.setattr(nar.socket, "create_connection", fake_create_connection)
    runtime = FakeRuntime()

    assert nar._probe(runtime) is True
    assert seen["address"] == ("provider.invalid", 443)


def test_failure_and_intervention_hooks_are_wired():
    """Guard the thin wiring: deleting a hook must fail loudly here."""

    import inspect

    from orchestrator import flexible_agent_runtime, runtime_pipeline

    assert "network_auto_resume.arm(" in inspect.getsource(
        runtime_pipeline.handle_backend_error
    )
    runtime_cls = flexible_agent_runtime.FlexibleAgentRuntime
    assert "network_auto_resume.cancel(" in inspect.getsource(
        runtime_cls.enqueue_request
    )
    for name in ("cmd_new", "cmd_clear", "cmd_stop"):
        assert "network_auto_resume.cancel(" in inspect.getsource(
            getattr(runtime_cls, name)
        )


def test_probe_reports_unreachable_without_raising(monkeypatch):
    def boom(address, timeout=None):
        raise OSError("network is down")

    monkeypatch.setattr(nar.socket, "create_connection", boom)

    assert nar._probe(FakeRuntime()) is False
# HASHI-Fingerprint: hfp_6e2c328c2c604d8489866fcce96c3e4f
