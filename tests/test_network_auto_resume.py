"""Network-outage auto-resume: one in-memory slot, backoff, human cancels."""

from __future__ import annotations

import asyncio
import urllib.error
from types import SimpleNamespace

import pytest

from orchestrator import network_auto_resume as nar
from orchestrator import runtime_pending


class _Item:
    def __init__(
        self,
        chat_id: int = 42,
        session_id: str = "s1",
        prompt: str = "",
        session_surface: str = "workbench",
        session_channel_key: str = "window-a",
        owner_id: str = "user:123",
        request_metadata: dict | None = None,
        deliver_to_telegram: bool = False,
        context_generation: int | None = None,
    ):
        self.chat_id = chat_id
        self.context_generation = context_generation
        self.session_id = session_id
        self.prompt = prompt
        self.session_surface = session_surface
        self.session_channel_key = session_channel_key
        self.owner_id = owner_id
        self.request_metadata = request_metadata
        self.deliver_to_telegram = deliver_to_telegram


class FakeRuntime:
    def __init__(
        self,
        *,
        enabled: bool = True,
        enqueue=None,
        config_extra: dict | None = None,
        her_providers: dict | None = None,
        her_v3_provider: str | None = None,
        active_backend: str | None = None,
        session_store=None,
    ) -> None:
        self.name = "tester"
        self.global_config = SimpleNamespace(
            network_auto_resume=enabled,
            openrouter_url="https://provider.invalid/api/v1/chat/completions",
            her_providers=her_providers,
        )
        self.config = SimpleNamespace(
            extra=dict(config_extra or {}),
            active_backend=active_backend,
            allowed_backends=[],
        )
        self.backend_manager = None
        if her_v3_provider is not None:
            self.backend_manager = SimpleNamespace(
                get_her_v3_target=lambda: SimpleNamespace(
                    provider=her_v3_provider, provider_id=her_v3_provider
                )
            )
        if session_store is not None:
            self.session_store = session_store
        self.notices: list[str] = []
        # ``attempts`` records every admission call, ``injected`` only the ones
        # the runtime actually accepted.
        self.attempts: list[dict] = []
        self.injected: list[dict] = []
        self.enqueue_hook = enqueue

    async def send_long_message(self, chat_id, text, **kwargs):
        self.notices.append(text)
        return (0.0, 1)

    async def enqueue_api_text(self, text, source="api", deliver_to_telegram=True, **kw):
        entry = {
            "text": text,
            "source": source,
            "chat_id": kw.get("chat_id"),
            "deliver_to_telegram": deliver_to_telegram,
            "metadata": dict(kw.get("request_metadata") or {}),
        }
        self.attempts.append(entry)
        if self.enqueue_hook is not None:
            request_id = await self.enqueue_hook(self, entry)
        else:
            request_id = "req-auto"
        self.injected.append(entry)
        return request_id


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


def test_recovery_prompt_continues_the_session_the_failed_run_used(monkeypatch):
    """P1-1: the prompt is pinned to the failed Run's own Session."""

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    runtime = FakeRuntime()
    item = _Item(
        session_id="ses_selected",
        session_surface="workbench",
        session_channel_key="window-a",
        owner_id="user:123",
    )

    async def scenario():
        await nar.arm(runtime, item, {"error_code": "PROVIDER_CONNECTION_FAILED"})
        slot = nar.current(runtime)
        assert slot.session_id == "ses_selected"
        assert slot.session_metadata == {
            "session_id": "ses_selected",
            "session_surface": "workbench",
            "session_channel_key": "window-a",
            "owner_id": "user:123",
        }
        await asyncio.wait_for(slot.task, timeout=5)

    asyncio.run(scenario())

    metadata = runtime.injected[0]["metadata"]
    assert metadata["session_id"] == "ses_selected"
    assert metadata["session_surface"] == "workbench"
    assert metadata["session_channel_key"] == "window-a"
    assert metadata["owner_id"] == "user:123"
    assert metadata[nar.RECOVERY_METADATA_KEY] is True


def test_recovery_prompt_stops_when_the_session_is_gone(monkeypatch):
    """P1-1: no fallback to another conversation when the Session vanished."""

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])

    async def refuse(runtime, entry):
        raise _session_missing()

    runtime = FakeRuntime(enqueue=refuse)

    async def scenario():
        await nar.arm(
            runtime, _Item(session_id="ses_reset"), {"error_code": "PROVIDER_REQUEST_TIMEOUT"}
        )
        slot = nar.current(runtime)
        await asyncio.wait_for(slot.task, timeout=5)

    asyncio.run(scenario())

    assert len(runtime.attempts) == 1  # it tried the failed Session...
    assert runtime.injected == []  # ...and no conversation received the prompt
    assert len(runtime.notices) == 1  # only the "waiting" notice
    assert runtime.notices[0] == nar.ui_language.tr(
        "network_auto_resume.waiting", minutes=nar.BACKOFF_MINUTES[0]
    )
    assert nar.current(runtime) is None


def _session_missing() -> Exception:
    from orchestrator.runtime_session import SessionNotFound

    return SessionNotFound("session missing")


def test_human_message_during_in_flight_enqueue_withdraws_the_prompt(monkeypatch):
    """P1-2: the slot stays cancellable until the enqueue has finished."""

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    started = asyncio.Event()
    release = asyncio.Event()
    withdrawn: list[tuple] = []

    async def slow_enqueue(runtime, entry):
        started.set()
        await release.wait()
        return "req-late"

    async def fake_cancel_pending(runtime, request_id, session_id=None):
        withdrawn.append((request_id, session_id))
        return SimpleNamespace(ready=0, delayed=0)

    monkeypatch.setattr(runtime_pending, "cancel_pending_by_id", fake_cancel_pending)

    runtime = FakeRuntime(enqueue=slow_enqueue)

    async def scenario():
        await nar.arm(
            runtime, _Item(session_id="ses_selected"), {"error_code": "PROVIDER_CONNECTION_FAILED"}
        )
        slot = nar.current(runtime)
        task = slot.task
        await started.wait()
        # A human message arrives while the prompt is still being admitted.
        assert nar.current(runtime) is slot
        assert nar.cancel(runtime, reason="new_message") is True
        assert nar.current(runtime) is None
        release.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())

    assert withdrawn == [("req-late", "ses_selected")]


def test_failing_recovery_turn_does_not_arm_a_second_chain(monkeypatch):
    """P1-3: one outage buys at most one recovery prompt."""

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    runtime = FakeRuntime()
    item = _Item(request_metadata={nar.RECOVERY_METADATA_KEY: True})

    async def scenario():
        return await nar.arm(runtime, item, {"error_code": "PROVIDER_CONNECTION_FAILED"})

    assert asyncio.run(scenario()) is False
    assert nar.current(runtime) is None
    assert runtime.injected == []
    assert len(runtime.notices) == 1
    assert runtime.notices[0] == nar.ui_language.tr(
        "network_auto_resume.chain_stopped"
    )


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


def test_probe_makes_a_real_request_against_the_configured_target(monkeypatch):
    """P1-3: the probe exercises TLS and the HTTP layer, not just a TCP port."""

    seen: dict = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None, context=None):
        seen["url"] = request.full_url
        seen["method"] = request.get_method()
        seen["timeout"] = timeout
        return _Response()

    monkeypatch.setattr(nar.urllib.request, "urlopen", fake_urlopen)

    assert nar._probe(FakeRuntime()) is True
    assert seen["url"] == "https://provider.invalid/api/v1/chat/completions"
    assert seen["timeout"] == nar.PROBE_TIMEOUT_S


@pytest.mark.parametrize("status,reachable", [(200, True), (401, True), (404, True), (503, False)])
def test_probe_requires_an_http_answer_that_is_not_a_server_failure(
    monkeypatch, status, reachable
):
    def fake_urlopen(request, timeout=None, context=None):
        raise nar.urllib.error.HTTPError(request.full_url, status, "status", None, None)

    monkeypatch.setattr(nar.urllib.request, "urlopen", fake_urlopen)

    assert nar._probe(FakeRuntime()) is reachable


def test_probe_reports_unreachable_without_raising(monkeypatch):
    def boom(request, timeout=None, context=None):
        raise nar.urllib.error.URLError("no route to host")

    monkeypatch.setattr(nar.urllib.request, "urlopen", boom)

    assert nar._probe(FakeRuntime()) is False


def test_probe_refuses_an_unusable_target(monkeypatch):
    runtime = FakeRuntime()
    runtime.global_config.openrouter_url = "not-a-url"

    assert nar._probe(runtime) is False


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
def _open_store(tmp_path):
    from orchestrator.session_store import SessionStore

    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI")
    session = store.create_session(owner_id="user:123", agent_id="tester")
    return store, str(session["session_id"])


def test_human_override_fences_the_queued_recovery_run(monkeypatch, tmp_path):
    """P1-1: a prompt admitted after the cancel can never reach the provider.

    The Worker claims straight off the SessionQueue, so withdrawing from the
    ready queue alone loses the race.  The fence is durable: the Run ends in a
    terminal state and ``mark_request_running`` -- the claim the executor
    performs -- refuses it, so the provider is never called.
    """

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    store, session_id = _open_store(tmp_path)

    async def already_taken(*args, **kwargs):
        # The executor took the item off the queue itself: nothing is left to
        # withdraw, so only the durable fence can still stop the prompt.
        return None

    monkeypatch.setattr(runtime_pending, "take_ready_exact", already_taken)

    started = asyncio.Event()
    release = asyncio.Event()
    entries: list[dict] = []

    async def enqueue_then_wait(runtime, entry):
        entries.append(entry)
        store.accept_run(
            session_id=session_id,
            owner_id="user:123",
            agent_id="tester",
            request_id="req-late",
            text=entry["text"],
            source=entry["source"],
            idempotency_key="req-late",
        )
        started.set()
        await release.wait()
        return "req-late"

    runtime = FakeRuntime(enqueue=enqueue_then_wait, session_store=store)

    async def scenario():
        await nar.arm(
            runtime,
            _Item(session_id=session_id),
            {"error_code": "PROVIDER_CONNECTION_FAILED"},
        )
        task = nar.current(runtime).task
        await asyncio.wait_for(started.wait(), timeout=5)
        assert nar.cancel(runtime, reason="new_message") is True
        release.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())

    assert len(entries) == 1
    run = store.get_run_by_request("req-late", agent_id="tester")
    assert run["state"] == "stopped"
    # The executor's claim is refused: no attempt starts, so no provider call.
    assert store.mark_request_running("req-late", worker_id="worker-1") is None


def test_recovery_prompt_is_pinned_to_the_failed_context_generation(monkeypatch, tmp_path):
    """P2: the prompt carries the failed Run's context generation."""

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    store, session_id = _open_store(tmp_path)
    runtime = FakeRuntime(session_store=store)

    async def scenario():
        await nar.arm(
            runtime,
            _Item(session_id=session_id, context_generation=1),
            {"error_code": "PROVIDER_CONNECTION_FAILED"},
        )
        await asyncio.wait_for(nar.current(runtime).task, timeout=5)

    asyncio.run(scenario())

    assert runtime.injected[0]["metadata"]["session_context_generation"] == 1


def test_recovery_prompt_does_not_invent_a_generation(monkeypatch):
    """Without a known generation the prompt stays un-pinned, not guessed."""

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    runtime = FakeRuntime()

    async def scenario():
        await nar.arm(runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"})
        await asyncio.wait_for(nar.current(runtime).task, timeout=5)

    asyncio.run(scenario())

    assert "session_context_generation" not in runtime.injected[0]["metadata"]


def test_admission_refuses_a_prompt_from_another_context_generation(tmp_path):
    """A cleared Session stops the prompt instead of reading it as new work."""

    from orchestrator.session_store import SessionConflict

    store, session_id = _open_store(tmp_path)

    def accept(request_id: str, generation: int):
        return store.accept_run(
            session_id=session_id,
            owner_id="user:123",
            agent_id="tester",
            request_id=request_id,
            text="recovery",
            source=nar.RECOVERY_SOURCE,
            idempotency_key=request_id,
            expected_context_generation=generation,
        )

    accept("req-same", 1)
    # The Session is cleared while the timer waits: generation 1 -> 2.
    with store._lock, store._connection() as connection:
        connection.execute(
            "UPDATE sessions SET context_generation=2 WHERE session_id=?",
            (session_id,),
        )
    with pytest.raises(SessionConflict):
        accept("req-stale", 1)
    accept("req-current", 2)


def _install_target_probe(monkeypatch, answers: dict):
    seen: list[dict] = []

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None, context=None):
        if isinstance(request, str):
            url = request
        else:
            url = request.full_url
        seen.append({"url": url, "timeout": timeout, "context": context})
        if answers.get(url) is True:
            return _Response()
        raise urllib.error.URLError("unreachable")

    monkeypatch.setattr(nar.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_probe_asks_only_the_provider_that_served_the_failed_run(monkeypatch):
    """An unrelated Provider being down must not hold the wait hostage."""

    provider_url = "https://relay.invalid/api/v1"
    agent_url = "https://agent-provider.invalid/v1/chat/completions"
    default_url = "https://provider.invalid/api/v1/chat/completions"
    seen = _install_target_probe(monkeypatch, {provider_url: True})
    runtime = FakeRuntime(
        active_backend="her-v2",
        her_v3_provider="relay_cloud",
        her_providers={"providers": {"relay_cloud": {"base_url": provider_url}}},
        config_extra={"chat_completions_url": agent_url},
    )

    assert nar._probe(runtime) is True
    # Only the failed run's own Provider is asked: neither the Agent-level
    # endpoint nor the instance default can block or fake this recovery.
    assert [entry["url"] for entry in seen] == [provider_url]
    assert default_url not in [entry["url"] for entry in seen]


def test_probe_refuses_recovery_when_the_actual_provider_is_still_down(monkeypatch):
    """Another endpoint answering is not this Run's Provider recovering."""

    provider_url = "https://relay.invalid/api/v1"
    agent_url = "https://agent-provider.invalid/v1/chat/completions"
    default_url = "https://provider.invalid/api/v1/chat/completions"
    seen = _install_target_probe(
        monkeypatch, {agent_url: True, default_url: True}
    )
    runtime = FakeRuntime(
        active_backend="her-v2",
        her_v3_provider="relay_cloud",
        her_providers={"providers": {"relay_cloud": {"base_url": provider_url}}},
        config_extra={"chat_completions_url": agent_url},
    )

    assert nar._probe(runtime) is False
    assert [entry["url"] for entry in seen] == [provider_url]


def test_probe_keeps_certificate_validation_on(monkeypatch):
    """A certificate this machine rejects is not a recovered provider."""

    seen = _install_target_probe(
        monkeypatch, {"https://provider.invalid/api/v1/chat/completions": True}
    )

    assert nar._probe(FakeRuntime()) is True
    assert seen[0]["context"] is None


def test_probe_follows_the_agent_own_endpoint_and_ignores_the_default(monkeypatch):
    """A non-HERV3 Agent is only recovered by its own adapter's Provider."""

    agent_url = "https://agent-provider.invalid/v1"
    request_url = f"{agent_url}/chat/completions"
    default_url = "https://provider.invalid/api/v1/chat/completions"
    seen = _install_target_probe(monkeypatch, {request_url: True, default_url: True})
    runtime = FakeRuntime(config_extra={"base_url": agent_url}, active_backend="openai-compatible-api")

    assert nar._probe(runtime) is True
    # ``base_url`` is a server root for this adapter, which posts to
    # ``/chat/completions``; the probe asks that path, not the root.
    assert [entry["url"] for entry in seen] == [request_url]


def test_probe_resolves_a_provider_base_url_to_its_request_path(monkeypatch):
    """A Provider that only names ``base_url`` is probed where it is called."""

    provider_root = "https://relay.invalid/v1"
    request_url = f"{provider_root}/chat/completions"
    runtime = FakeRuntime(
        active_backend="her-v2",
        her_v3_provider="openai-compatible-api",
        her_providers={
            "providers": {
                "relay_cloud": {
                    "engine": "openai-compatible-api",
                    "base_url": provider_root,
                }
            }
        },
    )
    runtime.backend_manager = SimpleNamespace(
        get_her_v3_target=lambda: SimpleNamespace(
            provider="openai-compatible-api", provider_id="relay_cloud"
        )
    )

    # The root answering (docs page, auth landing) is not this Run recovering:
    # the path the turn posts to is still down.
    root_answers = _install_target_probe(monkeypatch, {provider_root: True})
    assert nar._probe(runtime) is False
    assert [entry["url"] for entry in root_answers] == [request_url]

    path_answers = _install_target_probe(monkeypatch, {request_url: True})
    assert nar._probe(runtime) is True
    assert [entry["url"] for entry in path_answers] == [request_url]


@pytest.mark.parametrize(
    "configured",
    [
        "https://relay.invalid/v1",
        "https://relay.invalid/v1/",
        "https://relay.invalid",
        "https://relay.invalid/",
        "https://relay.invalid/v1/chat/completions",
    ],
)
def test_base_url_resolution_matches_the_adapter(configured):
    """The probe asks exactly the endpoint the adapter builds from this value."""

    from adapters.openai_compatible_api import normalize_chat_completions_url

    expected = normalize_chat_completions_url(configured)
    # ``openai-compatible-api`` owns that helper; ``hli-api`` reuses it.
    assert nar._request_endpoint(configured, "openai-compatible-api", "base_url") == expected
    assert nar._request_endpoint(configured, "hli-api", "base_url") == expected


def test_engines_without_a_fixed_request_path_keep_the_configured_url():
    """Only adapters that append the completion path get a resolved probe."""

    assert (
        nar._request_endpoint("http://box.invalid:11434", "ollama", "base_url")
        == "http://box.invalid:11434"
    )
    assert (
        nar._request_endpoint(
            "https://relay.invalid/v1/chat/completions", "ollama", "chat_completions_url"
        )
        == "https://relay.invalid/v1/chat/completions"
    )


def test_arming_pins_the_provider_of_the_failed_run(monkeypatch):
    """The identity is captured when the failure is handled, not guessed later."""

    _install_sleep(monkeypatch)
    _install_probes(monkeypatch, [True])
    provider_url = "https://relay.invalid/api/v1"
    runtime = FakeRuntime(
        active_backend="her-v2",
        her_v3_provider="relay_cloud",
        her_providers={"providers": {"relay_cloud": {"base_url": provider_url}}},
        config_extra={"chat_completions_url": "https://elsewhere.invalid/v1"},
    )

    async def scenario():
        await nar.arm(runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"})
        slot = nar.current(runtime)
        assert slot is not None
        assert slot.provider == "relay_cloud"
        assert slot.probe_url == provider_url
        await asyncio.wait_for(slot.task, timeout=5)

    asyncio.run(scenario())


def test_named_provider_probe_uses_its_own_chat_completions_url(monkeypatch):
    """The Provider is called on its own endpoint, not the engine's other address."""

    provider_url = "https://relay.invalid/v1/chat/completions"
    other_url = "https://other-provider.invalid/v1/chat/completions"
    seen = _install_target_probe(monkeypatch, {provider_url: True, other_url: True})
    runtime = FakeRuntime(
        active_backend="her-v2",
        her_v3_provider="relay_cloud",
        her_providers={
            "providers": {"relay_cloud": {"chat_completions_url": provider_url}}
        },
    )
    runtime.config.allowed_backends = [
        {"engine": "openai-compatible-api", "base_url": other_url}
    ]
    runtime.backend_manager = SimpleNamespace(
        get_her_v3_target=lambda: SimpleNamespace(
            provider="openai-compatible-api", provider_id="relay_cloud"
        )
    )

    assert nar._probe(runtime) is True
    # The adapter reads ``chat_completions_url`` first; probing the same-engine
    # row instead reported a Provider recovered on somebody else's address.
    assert [entry["url"] for entry in seen] == [provider_url]


def test_waiting_probes_the_endpoint_bound_when_the_failure_happened(monkeypatch):
    """A route switch mid-wait must not move the probe onto the new Provider."""

    _install_sleep(monkeypatch)
    failed_url = "https://relay-a.invalid/v1"
    switched_url = "https://relay-b.invalid/v1"
    seen: list[str] = []
    runtime = FakeRuntime(
        active_backend="her-v2",
        her_v3_provider="relay_a",
        her_providers={"providers": {"relay_a": {"base_url": failed_url}}},
    )

    def fake_probe_target(url):
        seen.append(url)
        return url == switched_url

    monkeypatch.setattr(nar, "_probe_target", fake_probe_target)

    async def scenario():
        await nar.arm(runtime, _Item(), {"error_code": "PROVIDER_CONNECTION_FAILED"})
        slot = nar.current(runtime)
        assert slot is not None
        assert slot.probe_url == failed_url
        # The Agent is re-routed to another Provider while the timer waits.
        runtime.global_config.her_providers = {
            "providers": {
                "relay_a": {"base_url": failed_url},
                "relay_b": {"base_url": switched_url},
            }
        }
        runtime.backend_manager = SimpleNamespace(
            get_her_v3_target=lambda: SimpleNamespace(
                provider="openai-compatible-api", provider_id="relay_b"
            )
        )
        await asyncio.wait_for(slot.task, timeout=5)

    asyncio.run(scenario())

    # B answering is not A recovering: every tick asks the bound endpoint.
    assert seen and set(seen) == {failed_url}
    assert runtime.injected == []


# HASHI-Fingerprint: hfp_955659a1f58749e293ae68407b867233
# HASHI-Fingerprint: hfp_6e2c328c2c604d8489866fcce96c3e4f
