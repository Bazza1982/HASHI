from __future__ import annotations

import asyncio
import ast
import hashlib
import inspect
import json
import logging
import multiprocessing
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.error import TimedOut

from orchestrator.function_generation import (
    CandidateProbeReceipt,
    SourceEntry,
    VerifiedFunctionGeneration,
    build_source_manifest_from_entries,
    build_source_manifest,
    verify_qualified_manifest_bytes,
)
from orchestrator.function_worker_protocol import (
    FunctionWorkerDisconnected,
    FunctionWorkerRemoteError,
    JsonConnectionPeer,
)
from orchestrator.function_worker_features import WORKER_LOG_RELAY_FEATURE
from orchestrator.function_worker_supervisor import (
    AgentRuntimeHandle,
    FunctionWorkerError,
    FunctionWorkerSupervisor,
    load_bootable_generation_cache,
    load_qualified_generation_cache,
    materialize_generation_artifact,
    persist_qualified_generation_cache,
    verify_generation_artifact,
)
from orchestrator.function_worker_host import (
    FunctionWorkerHost,
    WorkerKernelFacade,
    WorkerSchedulerFacade,
)
from orchestrator.runtime_contract import (
    current_runtime_fingerprint,
    load_runtime_policy,
)
from orchestrator.scheduler import TaskScheduler
from orchestrator.startup_manager import StartupManager

ROOT = Path(__file__).resolve().parents[1]


def test_live_worker_prepare_does_not_repeat_probe_or_bootstrap_generation_checks():
    tree = ast.parse(textwrap.dedent(inspect.getsource(FunctionWorkerHost.prepare)))
    called = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            called.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            owner = node.func.value
            if isinstance(owner, ast.Name):
                called.add(f"{owner.id}.{node.func.attr}")

    # The isolated probe owns full-closure import/contract validation.  The
    # protected parent owns one actual artifact-byte verification for the
    # generation. Repeating either in the live Host adds cost but no evidence.
    assert "verify_qualified_manifest_bytes" not in called
    assert "validate_function_contract" not in called
    assert "importlib.import_module" not in called


class _Process:
    def __init__(self, pid: int, *, alive: bool = True) -> None:
        self.pid = pid
        self.alive = alive
        self.exitcode = None if alive else 1

    def is_alive(self) -> bool:
        return self.alive


class _Generation:
    def __init__(self, marker: str = "a") -> None:
        self.manifest = SimpleNamespace(generation_id="sha256:" + marker * 64)


class _Client:
    def __init__(
        self,
        name: str,
        pid: int,
        *,
        generation: _Generation | None = None,
        alive: bool = True,
        responder=None,
    ) -> None:
        self.agent_name = name
        self.process = _Process(pid, alive=alive)
        self.generation = generation or _Generation()
        self.generation_root = Path("generation")
        self.responder = responder
        self.calls: list[str] = []

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def generation_id(self) -> str:
        return self.generation.manifest.generation_id

    async def call(self, method, params=None, **_kwargs):
        self.calls.append(method)
        if self.responder is not None:
            result = self.responder(method, params)
            if asyncio.iscoroutine(result):
                return await result
            return result
        if method == "runtime.enqueue_api_text":
            return f"request-{self.pid}"
        return {"ok": True}


class _Kernel:
    def __init__(self) -> None:
        self.runtimes: list[AgentRuntimeHandle] = []
        self._startup_tasks = {}
        self.runtime_fingerprint = SimpleNamespace(
            runtime_id="core-runtime",
            python="3.12.13",
            platform_abi="cp312",
            core_api=2,
            function_api=2,
            dependency_digest="deps",
            core_source_digest="core",
        )
        self.function_generation = {}

    def _runtime_map(self):
        return {handle.name: handle for handle in self.runtimes}


def _metadata(name: str, pid: int) -> dict:
    return {
        "name": name,
        "worker_pid": pid,
        "worker_phase": "ACTIVE",
        "worker_accepting": True,
        "startup_success": True,
        "backend_ready": True,
        "online": True,
        "telegram_connected": False,
    }


def _handle(kernel: _Kernel, client: _Client) -> AgentRuntimeHandle:
    return AgentRuntimeHandle(kernel, client, _metadata(client.agent_name, client.pid))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["bridge-transfer:trf-rpc", "bridge-fork:frk-rpc"]
)
async def test_bridge_handoff_enqueue_crosses_worker_rpc_once(source):
    calls = []

    async def enqueue_api_text(text, **kwargs):
        calls.append((text, kwargs))
        return "req-target-once"

    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.runtime = SimpleNamespace(enqueue_api_text=enqueue_api_text)
    host.phase = "ACTIVE"
    host.accepting = True

    async def emit_metadata():
        return None

    host.emit_metadata = emit_metadata

    async def responder(method, params):
        return await host.handle_request(method, params)

    kernel = _Kernel()
    client = _Client("target", 101, responder=responder)
    handle = _handle(kernel, client)

    request_id = await handle.enqueue_api_text(
        "continue transferred work",
        source=source,
        deliver_to_telegram=True,
    )

    assert request_id == "req-target-once"
    assert client.calls == ["runtime.enqueue_api_text"]
    assert calls == [
        (
            "continue transferred work",
            {
                "source": source,
                "deliver_to_telegram": True,
                "chat_id": None,
                "request_metadata": {},
                "idempotency_key": None,
            },
        )
    ]


def test_public_metadata_requires_live_worker_and_actual_telegram_ingress():
    kernel = _Kernel()
    client = _Client("alpha", 101)
    handle = _handle(kernel, client)
    handle.metadata.update(telegram_connected=True, telegram_outbound_connected=True,
        telegram_bot_fingerprint="current-bot", worker_phase="ACTIVE", worker_accepting=True)
    ingress = {"configured": True, "running": False, "connected": False,
        "bot_fingerprint": "current-bot"}
    kernel.function_workers = SimpleNamespace(telegram_ingress_snapshot=lambda _: ingress)
    metadata = handle.get_runtime_metadata()
    assert metadata["online"]
    assert metadata["telegram_outbound_connected"]
    assert not metadata["telegram_connected"]
    ingress.update(running=True, connected=True)
    assert handle.get_runtime_metadata()["telegram_connected"]
    ingress["bot_fingerprint"] = "previous-bot"
    assert not handle.get_runtime_metadata()["telegram_connected"]
    ingress["bot_fingerprint"] = "current-bot"
    handle.metadata.pop("telegram_outbound_connected")
    assert not handle.get_runtime_metadata()["telegram_connected"]  # Legacy ingress flag is not outbound evidence.
    handle.metadata["telegram_outbound_connected"] = True
    client.process.alive = False
    assert not handle.get_runtime_metadata()["online"]
    assert not handle.get_runtime_metadata()["telegram_connected"]


def test_topology_publishes_live_source_adoption_commit():
    target = "a" * 40
    kernel = _Kernel()
    kernel.runtime_fingerprint.to_dict = lambda: {}
    generation = _Generation()
    generation.receipt = SimpleNamespace(source_commit=target)
    kernel._startup_artifact = (generation, Path("generation"))
    kernel.shared_generation_id = generation.manifest.generation_id
    kernel.shared_adopted_at = "2026-10-25T00:00:00Z"
    handle = _handle(kernel, _Client("alpha", 101, generation=generation))
    kernel.runtimes = [handle]
    supervisor = FunctionWorkerSupervisor(kernel)

    kernel.kernel_pid = 202
    core_receipt = {"role": "core-host", "installation_digest": "sha256:" + "b" * 64}
    kernel.core_runtime_fingerprint = SimpleNamespace(to_dict=lambda: core_receipt)
    topology = supervisor.topology_snapshot()

    assert topology["kernel_pid"] == 202
    assert topology["core_runtime"] == core_receipt
    assert topology["shared_functions"]["source_commit"] == target
    assert topology["function_workers"][0]["source_commit"] == target


@pytest.mark.asyncio
async def test_topology_publish_is_pure_and_never_starts_connectors(monkeypatch):
    kernel = _Kernel()
    kernel.runtime_fingerprint.to_dict = lambda: {}
    kernel._load_config_bundle = lambda: pytest.fail(
        "topology publication must not refresh configuration"
    )
    handle = _handle(kernel, _Client("alpha", 101))
    handle.metadata["telegram_async_connectors"] = True
    kernel.runtimes = [handle]
    supervisor = kernel.function_workers = FunctionWorkerSupervisor(kernel)
    ingress_calls = []

    async def unexpected_ingress(*args, **kwargs):
        ingress_calls.append((args, kwargs))

    monkeypatch.setattr(supervisor, "start_telegram_ingress", unexpected_ingress)
    await supervisor.broadcast_topology()
    await supervisor.broadcast_topology()

    assert ingress_calls == []
    assert handle.client.calls == ["worker.topology"]
    assert "worker.connectors_start" not in handle.client.calls


@pytest.mark.asyncio
async def test_unchanged_topology_and_connector_activation_are_not_repeated():
    kernel = _Kernel()
    kernel.runtime_fingerprint.to_dict = lambda: {}
    client = _Client("alpha", 101)
    client.nonce = "alpha:101:test"
    handle = _handle(kernel, client)
    handle.metadata["telegram_async_connectors"] = True
    kernel.runtimes = [handle]
    supervisor = kernel.function_workers = FunctionWorkerSupervisor(kernel)

    await asyncio.gather(
        supervisor.broadcast_topology(), supervisor.broadcast_topology()
    )
    assert client.calls.count("worker.connectors_start") == 0
    supervisor.activate_worker_connectors("alpha")
    if supervisor._connector_start_tasks:
        await asyncio.gather(*supervisor._connector_start_tasks.values())
    await supervisor.broadcast_topology()

    assert client.calls.count("worker.topology") == 1
    assert client.calls.count("worker.connectors_start") == 1


@pytest.mark.asyncio
async def test_handoff_draining_suppresses_transient_topology_and_connector_work():
    kernel = _Kernel()
    kernel.runtime_fingerprint.to_dict = lambda: {}
    kernel._handoff_draining = True
    client = _Client("alpha", 101)
    client.nonce = "alpha:101:test"
    handle = _handle(kernel, client)
    handle.metadata["telegram_async_connectors"] = True
    kernel.runtimes = [handle]
    supervisor = kernel.function_workers = FunctionWorkerSupervisor(kernel)

    assert await supervisor.broadcast_topology() is True
    supervisor.activate_worker_connectors("alpha")

    assert client.calls == []
    assert supervisor.activity_snapshot()["topology_suppressed_draining"] == 1
    assert (
        supervisor.activity_snapshot()[
            "connector_activation_suppressed_draining"
        ]
        == 1
    )
    assert supervisor.activity_snapshot()["topology_worker_rpcs"] == 0
    assert supervisor.activity_snapshot()["connector_worker_rpcs"] == 0


@pytest.mark.asyncio
async def test_committed_route_starts_local_connectors_without_topology_republish():
    kernel = _Kernel()
    kernel.runtime_fingerprint.to_dict = lambda: {}
    client = _Client("alpha", 101)
    client.nonce = "alpha:101:test"
    handle = _handle(kernel, client)
    handle.metadata["telegram_async_connectors"] = True
    handle._cutover = True
    kernel.runtimes = [handle]
    supervisor = kernel.function_workers = FunctionWorkerSupervisor(kernel)

    await supervisor.broadcast_topology()
    assert client.calls == ["worker.topology"]

    handle._cutover = False
    supervisor.activate_worker_connectors("alpha")
    if supervisor._connector_start_tasks:
        await asyncio.gather(*supervisor._connector_start_tasks.values())

    assert client.calls.count("worker.topology") == 1
    assert client.calls.count("worker.connectors_start") == 1


@pytest.mark.asyncio
async def test_committed_connector_activation_owns_credential_refresh(monkeypatch):
    kernel = _Kernel()
    kernel.runtime_fingerprint.to_dict = lambda: {}
    kernel.secrets = {"alpha": "replacement-token"}
    reloads = []
    kernel._load_config_bundle = lambda: reloads.append("configuration")
    handle = _handle(kernel, _Client("alpha", 101))
    kernel.runtimes = [handle]
    supervisor = kernel.function_workers = FunctionWorkerSupervisor(kernel)
    ingress_calls = []

    async def start_ingress(name, token, *, drop_pending_updates):
        ingress_calls.append((name, token, drop_pending_updates))
        return True

    monkeypatch.setattr(supervisor, "start_telegram_ingress", start_ingress)

    await supervisor.activate_committed_connectors(
        "alpha", refresh_configuration=True
    )

    assert reloads == ["configuration"]
    assert ingress_calls == [("alpha", "replacement-token", False)]
    assert handle.client.calls == []


@pytest.mark.asyncio
async def test_saved_token_is_not_polled_by_worker_with_previous_bot_identity(
    tmp_path, monkeypatch
):
    from orchestrator.telegram_delivery_state import telegram_bot_fingerprint

    kernel = _Kernel()
    kernel.runtime_fingerprint.to_dict = lambda: {}
    kernel.secrets = {"alpha": "new-bot-token"}
    handle = _handle(kernel, _Client("alpha", 101))
    handle.metadata["telegram_bot_fingerprint"] = telegram_bot_fingerprint(
        "old-bot-token"
    )
    kernel.runtimes = [handle]
    supervisor = kernel.function_workers = FunctionWorkerSupervisor(kernel)

    async def unexpected_start(*args, **kwargs):
        pytest.fail("A new Bot must not feed updates to the previous Bot's Worker")

    monkeypatch.setattr(supervisor, "start_telegram_ingress", unexpected_start)
    await supervisor.broadcast_topology()
    assert not supervisor.telegram_ingress_running("alpha")


@pytest.mark.asyncio
async def test_core_telegram_disconnect_stops_ingress_and_worker_connector():
    kernel = _Kernel()
    kernel.global_cfg = SimpleNamespace(instance_id="TEST")
    client = _Client("zelda", 101)
    handle = _handle(kernel, client)
    kernel.runtimes = [handle]
    kernel.secrets = {"zelda": "123456:disconnect-token"}
    supervisor = FunctionWorkerSupervisor(kernel)

    stopped = []

    class FakeIngress:
        token = "123456:disconnect-token"

        async def stop(self, notify_status=False):
            stopped.append(notify_status)

    supervisor._telegram_ingress["zelda"] = FakeIngress()
    supervisor._telegram_ingress_diagnostics["zelda"] = SimpleNamespace()
    supervisor._telegram_status_failures["zelda"] = ("timeout", "poll")

    def respond(method, params):
        if method == "worker.telegram_disconnect":
            return {"ok": True, "telegram_stopped": True, "application_stopped": True}
        return {"ok": True}

    client.responder = respond

    ok, message = await supervisor.handle_worker_request(
        client, "core.telegram.disconnect", {"agent_name": "zelda", "owner_id": "user:42"}
    )

    assert ok is True
    assert message == "telegram disconnected"
    assert "worker.telegram_disconnect" in client.calls
    assert stopped == [False]
    assert "zelda" not in supervisor._telegram_ingress
    assert "zelda" not in supervisor._telegram_ingress_diagnostics
    assert "zelda" not in supervisor._telegram_status_failures
    assert "zelda" not in kernel.secrets
    assert supervisor.telegram_ingress_snapshot("zelda")["configured"] is False


@pytest.mark.asyncio
async def test_core_telegram_disconnect_requires_confirmed_worker_stop():
    kernel = _Kernel()
    kernel.global_cfg = SimpleNamespace(instance_id="TEST")
    client = _Client("zelda", 101)
    handle = _handle(kernel, client)
    kernel.runtimes = [handle]
    kernel.secrets = {"zelda": "123456:disconnect-token"}
    supervisor = FunctionWorkerSupervisor(kernel)

    # The Worker does not confirm the connector stop.
    client.responder = lambda method, params: {"ok": True}
    ok, message = await supervisor.handle_worker_request(
        client, "core.telegram.disconnect", {"agent_name": "zelda", "owner_id": "user:42"}
    )
    assert ok is False
    assert message == "telegram_disconnect_runtime_unconfirmed"

    # The kernel-side cleanup still happened; success is never fabricated.
    assert "zelda" not in kernel.secrets


@pytest.mark.asyncio
async def test_core_telegram_disconnect_reports_missing_worker():
    kernel = _Kernel()
    kernel.global_cfg = SimpleNamespace(instance_id="TEST")
    client = _Client("zelda", 101)
    kernel.runtimes = [_handle(kernel, client)]
    kernel.secrets = {"sunny": "123456:disconnect-token"}
    supervisor = FunctionWorkerSupervisor(kernel)

    ok, message = await supervisor.handle_worker_request(
        client, "core.telegram.disconnect", {"agent_name": "sunny", "owner_id": "user:42"}
    )
    # No live Worker means no live connector; the runtime side is complete by
    # construction and the kernel-side cleanup still happened.
    assert ok is True
    assert "runtime not active" in message
    assert "sunny" not in kernel.secrets


@pytest.mark.asyncio
async def test_worker_telegram_disconnect_stops_connector_and_drops_token():
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.agent_name = "lily"

    class _Bot:
        async def shutdown(self):
            pass

    class _App:
        def __init__(self):
            self.bot = _Bot()
            self.running = True
            self.stops = 0

        async def stop(self):
            self.running = False
            self.stops += 1

        async def shutdown(self):
            pass

    runtime = SimpleNamespace(
        token="123456:disconnect-token",
        app=_App(),
        telegram_connected=True,
        telegram_ingress_connected=True,
        _telegram_connector_attempts=4,
        _telegram_connector_permanent_failure=None,
        _telegram_connector_failure_token_revision="old-rev",
    )
    host.runtime = runtime
    host.connector_task = None
    host.command_menu_task = None
    host.connector_owner = True
    publications = []

    async def emit_metadata():
        publications.append("metadata")

    host.emit_metadata = emit_metadata

    result = await host.handle_request("worker.telegram_disconnect", {})

    assert result == {"ok": True, "telegram_stopped": True, "application_stopped": True}
    assert host.connector_owner is False
    assert runtime.telegram_connected is False
    assert runtime.telegram_ingress_connected is False
    assert runtime.token == "WORKBENCH_ONLY_NO_TOKEN"
    assert runtime._telegram_connector_permanent_failure == "disconnected"
    assert runtime.app.stops == 1
    assert publications == ["metadata"]


@pytest.mark.asyncio
async def test_core_telegram_disconnect_rejects_inactive_worker_and_bad_target():
    kernel = _Kernel()
    kernel.global_cfg = SimpleNamespace(instance_id="TEST")
    client = _Client("zelda", 101)
    kernel.runtimes = [_handle(kernel, client)]
    supervisor = FunctionWorkerSupervisor(kernel)

    stranger = _Client("sunny", 202)
    from orchestrator.function_worker_protocol import FunctionWorkerProtocolError

    with pytest.raises(FunctionWorkerProtocolError):
        await supervisor.handle_worker_request(
            stranger, "core.telegram.disconnect", {"agent_name": "zelda", "owner_id": "user:42"}
        )

    with pytest.raises(ValueError):
        await supervisor.handle_worker_request(
            client, "core.telegram.disconnect", {"agent_name": "  ", "owner_id": "user:42"}
        )


def _scheduler_rpc_stack(tmp_path: Path, *, worker_agent: str):
    kernel = _Kernel()
    state_path = tmp_path / "scheduler_state.json"
    kernel.scheduler = TaskScheduler(
        tasks_path=tmp_path / "tasks.json",
        state_path=state_path,
        runtimes=[],
        authorized_id=7,
    )
    supervisor = FunctionWorkerSupervisor(kernel)
    client = _Client(worker_agent, 101)
    core_connection, worker_connection = multiprocessing.Pipe(duplex=True)

    async def handle_request(method, params):
        return await supervisor.handle_worker_request(client, method, params)

    core_peer = JsonConnectionPeer(
        core_connection,
        label="scheduler-core",
        request_handler=handle_request,
    )
    worker_peer = JsonConnectionPeer(worker_connection, label="scheduler-worker")
    core_peer.start()
    worker_peer.start()
    facade = WorkerSchedulerFacade(worker_peer, worker_agent)
    return kernel.scheduler, state_path, facade, core_peer, worker_peer


@pytest.mark.asyncio
async def test_worker_scheduler_facade_creates_via_rpc_in_scheduler_owned_state(
    tmp_path,
):
    scheduler, state_path, facade, core_peer, worker_peer = _scheduler_rpc_stack(
        tmp_path,
        worker_agent="zelda",
    )
    try:
        record = await facade.schedule_delayed_message(
            agent_name="zelda",
            chat_id=42,
            prompt="follow up later",
            delay_minutes=5,
            idempotency_key="delay-request-1",
            request_metadata={"session_id": "session-1", "surface": "telegram"},
            deliver_to_telegram=False,
        )

        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        assert persisted["delayed_messages"][record["id"]] == record
        assert record["agent"] == "zelda"
        assert record["chat_id"] == 42
        assert record["prompt"] == "follow up later"
        assert record["due_at"] - record["created_at"] == 300
        assert record["request_metadata"] == {
            "session_id": "session-1",
            "surface": "telegram",
            "agent_stop_epoch": 0,
            "origin_kind": "delayed_message",
            "origin_id": record["id"],
        }
        assert record["deliver_to_telegram"] is False
        assert await scheduler.list_delayed_messages("zelda") == [record]
    finally:
        await asyncio.gather(core_peer.close(), worker_peer.close())


@pytest.mark.asyncio
async def test_worker_scheduler_rpc_rejects_cross_agent_creation_without_state_write(
    tmp_path,
):
    scheduler, state_path, facade, core_peer, worker_peer = _scheduler_rpc_stack(
        tmp_path,
        worker_agent="zelda",
    )
    try:
        with pytest.raises(
            FunctionWorkerRemoteError,
            match="Worker 'zelda' cannot access Scheduler state for Agent 'sunny'",
        ):
            await facade.schedule_delayed_message(
                agent_name="sunny",
                chat_id=42,
                prompt="must not cross the Worker boundary",
                delay_minutes=5,
            )

        assert await scheduler.list_delayed_messages("zelda") == []
        assert await scheduler.list_delayed_messages("sunny") == []
        assert not state_path.exists()
    finally:
        await asyncio.gather(core_peer.close(), worker_peer.close())


@pytest.mark.asyncio
async def test_worker_move_preflight_reads_only_cross_agent_guards(tmp_path):
    kernel = _Kernel()
    kernel.scheduler = TaskScheduler(
        tasks_path=tmp_path / "tasks.json",
        state_path=tmp_path / "scheduler_state.json",
        runtimes=[],
        authorized_id=7,
    )
    source_client = _Client("zelda", 101)
    target_client = _Client("sunny", 102)
    source = _handle(kernel, source_client)
    target = _handle(kernel, target_client)
    target.metadata.update({"is_generating": True, "queue_depth": 2})
    kernel.runtimes.extend([source, target])
    await kernel.scheduler.schedule_delayed_message(
        agent_name="sunny",
        chat_id=42,
        prompt="future work",
        delay_minutes=5,
    )
    supervisor = FunctionWorkerSupervisor(kernel)
    core_connection, worker_connection = multiprocessing.Pipe(duplex=True)

    async def handle_request(method, params):
        return await supervisor.handle_worker_request(
            source_client, method, params
        )

    core_peer = JsonConnectionPeer(
        core_connection,
        label="move-preflight-core",
        request_handler=handle_request,
    )
    worker_peer = JsonConnectionPeer(
        worker_connection,
        label="move-preflight-worker",
    )
    core_peer.start()
    worker_peer.start()
    facade = WorkerKernelFacade(
        peer=worker_peer,
        paths=SimpleNamespace(),
        global_cfg=SimpleNamespace(),
        skill_manager=SimpleNamespace(),
        agent_name="zelda",
    )
    try:
        result = await facade.agent_move_preflight("sunny")

        assert result == {
            "agent_name": "sunny",
            "busy": True,
            "delayed_count": 1,
        }
        assert set(result) == {"agent_name", "busy", "delayed_count"}
        with pytest.raises(
            FunctionWorkerRemoteError,
            match="Worker 'zelda' cannot access Scheduler state for Agent 'sunny'",
        ):
            await facade.scheduler.list_delayed_messages("sunny")
    finally:
        await asyncio.gather(core_peer.close(), worker_peer.close())


@pytest.mark.asyncio
async def test_worker_hands_move_confirmation_to_shared_manager(tmp_path):
    kernel = _Kernel()
    client = _Client("zelda", 101)
    kernel.runtimes.append(_handle(kernel, client))
    submissions = []
    kernel.agent_move_manager = SimpleNamespace(
        submit=lambda package_id, instances, requested_by=None, **kwargs: submissions.append(
            (package_id, instances, requested_by, kwargs)
        )
        or {"accepted": True, "operation": {"status": "accepted"}},
        status=lambda package_id: {"package_id": package_id, "status": "running"},
    )
    supervisor = FunctionWorkerSupervisor(kernel)
    core_connection, worker_connection = multiprocessing.Pipe(duplex=True)

    async def handle_request(method, params):
        return await supervisor.handle_worker_request(client, method, params)

    core_peer = JsonConnectionPeer(
        core_connection,
        label="move-manager-core",
        request_handler=handle_request,
    )
    worker_peer = JsonConnectionPeer(worker_connection, label="move-manager-worker")
    core_peer.start()
    worker_peer.start()
    facade = WorkerKernelFacade(
        peer=worker_peer,
        paths=SimpleNamespace(),
        global_cfg=SimpleNamespace(),
        skill_manager=SimpleNamespace(),
        agent_name="zelda",
    )
    try:
        accepted = await facade.submit_agent_move(
            "move-1", {"hashi2": {"instance_id": "HASHI2"}}
        )
        status = await facade.agent_move_status("move-1")

        assert accepted["accepted"] is True
        assert status == {"package_id": "move-1", "status": "running"}
        assert submissions == [
            (
                "move-1",
                {"hashi2": {"instance_id": "HASHI2"}},
                "zelda",
                {"origin": {}, "locale": ""},
            )
        ]
    finally:
        await asyncio.gather(core_peer.close(), worker_peer.close())


@pytest.mark.asyncio
async def test_shutdown_status_change_does_not_call_exiting_worker():
    kernel = _Kernel()
    kernel.is_stopping = True
    client = _Client("alpha", 101)
    handle = _handle(kernel, client)
    handle.metadata.update(telegram_connected=True, telegram_outbound_connected=True)
    kernel.runtimes.append(handle)
    supervisor = FunctionWorkerSupervisor(kernel)

    await supervisor.set_worker_telegram_status("alpha", False)

    assert client.calls == []
    assert handle.metadata["telegram_ingress_connected"] is False
    assert handle.metadata["telegram_connected"] is True
    assert handle.metadata["telegram_outbound_connected"] is True


def test_worker_connector_health_changes_reconcile_once_per_transition():
    kernel = _Kernel()
    client = _Client("alpha", 101)
    handle = _handle(kernel, client)
    kernel.runtimes.append(handle)
    kernel._shared_committed = True
    kernel._handoff_draining = False
    kernel._connector_activation_pending = False
    ingress = SimpleNamespace(permanent_failure_reason=None)
    kernel.function_workers = SimpleNamespace(
        _telegram_ingress={"alpha": ingress},
        telegram_ingress_snapshot=lambda _name: {
            "configured": True,
            "running": True,
            "connected": True,
        },
    )
    kernel.startup_status = {
        "services_ready": True,
        "phase": "ready",
        "agent_states": {"alpha": "local"},
        "failed_agents": 0,
        "issues": [],
    }
    startup = StartupManager(kernel, None)
    kernel.startup_manager = startup
    startup.reconcile_connector_status(publish=False)
    assert any(
        issue["code"] == "agent_telegram_unavailable"
        for issue in kernel.startup_status["issues"]
    )

    reconciliations = 0
    original_reconcile = startup.reconcile_connector_status

    def counted_reconcile(*args, **kwargs):
        nonlocal reconciliations
        reconciliations += 1
        return original_reconcile(*args, **kwargs)

    startup.reconcile_connector_status = counted_reconcile
    supervisor = FunctionWorkerSupervisor(kernel)
    supervisor.update_active_metadata(client, {
        **handle.metadata,
        "telegram_connector_permanent_failure": "invalid_token",
    })

    assert reconciliations == 1
    issue = next(
        item for item in kernel.startup_status["issues"]
        if item["code"] == "agent_telegram_unavailable"
    )
    assert issue["automatic_retry"] is False

    supervisor.update_active_metadata(client, {
        **handle.metadata,
        "queue_depth": 1,
    })
    assert reconciliations == 1

    supervisor.update_active_metadata(client, {
        **handle.metadata,
        "telegram_connector_permanent_failure": None,
        "telegram_connected": True,
        "telegram_outbound_connected": True,
    })

    assert reconciliations == 2
    assert kernel.startup_status["agent_states"]["alpha"] == "online"
    assert not any(
        issue["code"] == "agent_telegram_unavailable"
        for issue in kernel.startup_status["issues"]
    )

    supervisor.update_active_metadata(client, {
        **handle.metadata,
        "queue_depth": 2,
    })
    assert reconciliations == 2


@pytest.mark.asyncio
async def test_runtime_status_failures_are_aggregated_once(
    monkeypatch,
    caplog,
    tmp_path,
):
    def fail_status(_method, _params):
        raise ConnectionResetError("worker channel reset")

    kernel = _Kernel()
    kernel.global_cfg = SimpleNamespace(instance_id="HASHI1")
    alpha = _handle(kernel, _Client("alpha", 101, responder=fail_status))
    beta = _handle(kernel, _Client("beta", 202, responder=fail_status))
    kernel.runtimes.extend((alpha, beta))
    supervisor = FunctionWorkerSupervisor(kernel)
    from orchestrator.telegram_ingress_diagnostics import TelegramIngressDiagnostics
    for name in ("alpha", "beta"):
        diagnostic=TelegramIngressDiagnostics(bridge_home=tmp_path,instance_id="HASHI1",
            agent=name,generation_id="gen-shared",token="private-token-"+name)
        diagnostic.begin("get_updates")
        supervisor._telegram_ingress_diagnostics[name]=diagnostic
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.TELEGRAM_STATUS_WARNING_DEBOUNCE_SECONDS",
        0.0,
    )

    with caplog.at_level(logging.WARNING, logger="BridgeU.Orchestrator"):
        results=await asyncio.gather(
            supervisor.set_worker_telegram_status("alpha", False),
            supervisor.set_worker_telegram_status("beta", False),
        )
        await supervisor._telegram_status_warning_task

    messages = [
        record.message
        for record in caplog.records
        if record.name == "BridgeU.Orchestrator"
        and "Telegram status synchronisation" in record.message
    ]
    assert len(messages) == 1
    assert "2 Function Worker(s): alpha, beta" in messages[0]
    assert "Worker IPC channels (ConnectionResetError)" in messages[0]
    assert "does not itself stop an active task" in messages[0]
    assert "Diagnostic code: telegram_status_channel_disconnected" in messages[0]

    assert results==[False,False]
    for name in ("alpha","beta"):
        records=supervisor.telegram_ingress_diagnostics(name)["records"]
        assert records[-1]["stage"]=="status_propagation"
        assert records[-1]["error"]["type"]=="ConnectionResetError"
        assert records[-1]["agent"]==name
        assert "worker channel reset" not in json.dumps(records)


@pytest.mark.asyncio
async def test_core_proxy_routes_external_stop_through_worker_control_protocol():
    observed = {}

    def responder(method, params):
        observed["method"] = method
        observed["params"] = dict(params or {})
        return {"ok": True, "command": "stop"}

    kernel = _Kernel()
    handle = _handle(kernel, _Client("alpha", 101, responder=responder))

    result = await handle.execute_slash_command(
        "/stop",
        source_channel="workbench_api",
        chat_id=7,
        session_metadata={"session_surface": "workbench"},
    )

    assert result == {"ok": True, "command": "stop"}
    assert observed == {
        "method": "runtime.slash",
        "params": {
            "text": "/stop",
            "source_channel": "workbench_api",
            "chat_id": 7,
            "session_metadata": {"session_surface": "workbench"},
        },
    }


@pytest.mark.asyncio
async def test_menu_timeout_does_not_demote_telegram_worker_and_retries(
    monkeypatch,
):
    from orchestrator import function_worker_host, runtime_command_binding

    attempts = 0

    class _Bot:
        async def set_my_commands(self, *_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimedOut()
            return True

    class _App:
        def __init__(self):
            self.bot = _Bot()
            self.running = False
            self.starts = 0
            self.stops = 0

        async def initialize(self):
            pass

        async def start(self):
            self.running = True
            self.starts += 1

        async def stop(self):
            self.running = False
            self.stops += 1

        async def shutdown(self):
            pass

    monkeypatch.setattr(
        runtime_command_binding, "get_flexible_bot_commands", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        runtime_command_binding.ui_language, "configured_default_locale", lambda _r: "en"
    )
    monkeypatch.setattr(
        runtime_command_binding.ui_language, "saved_user_locales", lambda _r: {}
    )
    monkeypatch.setattr(
        function_worker_host, "MENU_SYNC_RETRY_INITIAL_SECONDS", 0.01, raising=False
    )
    app = _App()
    runtime = SimpleNamespace(
        token="test-token", app=app, telegram_connected=False
    )
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.agent_name = "lily"
    host.runtime = runtime
    host.command_menu_task = None

    assert await host._prepare_telegram_application() is True
    assert runtime.telegram_connected is True
    assert app.starts == 1 and app.stops == 0
    await asyncio.wait_for(host.command_menu_task, timeout=1)
    assert attempts == 2


@pytest.mark.asyncio
async def test_worker_republishes_runtime_metadata_after_slash_command(monkeypatch):
    observed = []

    async def execute(runtime, text, **kwargs):
        observed.append((runtime, text, kwargs))
        return {"ok": True, "command": "model", "messages": []}

    monkeypatch.setattr(
        "orchestrator.admin_local_testing.try_execute_slash_command_text",
        execute,
    )
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.runtime = SimpleNamespace()
    host.phase = "ACTIVE"
    host.accepting = True
    host.agent_name = "akane"
    publications = []

    async def emit_metadata():
        publications.append("metadata")

    host.emit_metadata = emit_metadata

    result = await host.handle_request(
        "runtime.slash",
        {
            "text": "/model",
            "source_channel": "tui",
            "session_metadata": {"ui_locale": "en"},
        },
    )

    assert result["command"] == "model"
    assert publications == ["metadata"]
    assert observed[0][1:] == (
        "/model",
        {
            "source_channel": "tui",
            "chat_id": None,
            "session_metadata": {"ui_locale": "en"},
        },
    )


@pytest.mark.asyncio
async def test_worker_refreshes_persisted_identity_and_republishes_metadata():
    runtime = SimpleNamespace(
        config=SimpleNamespace(extra={"display_name": "Old Name", "emoji": "⌛"})
    )
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.runtime = runtime
    host.phase = "ACTIVE"
    host.accepting = True
    host.agent_name = "akane"
    publications = []

    async def emit_metadata():
        publications.append("metadata")

    host.emit_metadata = emit_metadata

    result = await host.handle_request(
        "worker.identity.refresh",
        {"display_name": "Akane Moon", "emoji": "🌙"},
    )

    assert result == {"ok": True}
    assert runtime.config.extra == {"display_name": "Akane Moon", "emoji": "🌙"}
    assert publications == ["metadata"]


@pytest.mark.asyncio
async def test_worker_activation_reconciles_only_its_agent_before_accepting(
    monkeypatch,
):
    calls = []

    class _Store:
        def reconcile_incomplete_runs(
            self, *, agent_id=None, user_stopped_at=None, user_stop_request_id=None
        ):
            calls.append((agent_id, user_stopped_at, user_stop_request_id))
            return [{"request_id": "req-stale"}]

    from orchestrator import runtime_session

    monkeypatch.setattr(runtime_session, "ensure_store", lambda _runtime: _Store())
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.agent_name = "alpha"

    reconciled = await host._reconcile_interrupted_session_runs(object())

    assert calls == [("alpha", None, None)]
    assert reconciled == [{"request_id": "req-stale"}]


@pytest.mark.asyncio
async def test_worker_activation_repairs_request_named_by_user_stop_fence(
    monkeypatch,
):
    calls = []

    class _Store:
        def reconcile_incomplete_runs(
            self, *, agent_id=None, user_stopped_at=None, user_stop_request_id=None
        ):
            calls.append((agent_id, user_stopped_at, user_stop_request_id))
            return [{"request_id": "req-stopped", "state": "stopped"}]

    class _FenceStore:
        def current(self, agent_id):
            assert agent_id == "alpha"
            return SimpleNamespace(
                reason="user_stop",
                request_id="req-stopped",
                stopped_at="2026-10-14T08:22:55+00:00",
            )

    from orchestrator import agent_stop_fence, runtime_session

    monkeypatch.setattr(runtime_session, "ensure_store", lambda _runtime: _Store())
    monkeypatch.setattr(
        agent_stop_fence, "store_for_runtime", lambda _runtime: _FenceStore()
    )
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.agent_name = "alpha"

    reconciled = await host._reconcile_interrupted_session_runs(object())

    assert calls == [
        ("alpha", "2026-10-14T08:22:55+00:00", "req-stopped"),
    ]
    assert reconciled == [{"request_id": "req-stopped", "state": "stopped"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal", "native_enabled", "expected_safe_voice"),
    [
        ("desktop", True, False),
        ("session-api", False, True),
    ],
)
async def test_worker_voice_transcript_gate_respects_terminal_native_authority(
    tmp_path,
    monkeypatch,
    terminal,
    native_enabled,
    expected_safe_voice,
):
    from orchestrator import voice_transcriber

    class _Transcriber:
        async def transcribe(self, _path):
            return "confirmed transcript"

    monkeypatch.setattr(
        voice_transcriber,
        "get_transcriber",
        lambda: _Transcriber(),
    )
    audio_path = tmp_path / f"{terminal}.ogg"
    audio_path.write_bytes(b"OggS-test")
    runtime = SimpleNamespace(
        _native_voice_transcripts={},
        _safevoice_enabled=True,
        voice_manager=SimpleNamespace(
            native_audio_enabled=lambda selected: bool(
                native_enabled and selected == terminal
            )
        ),
    )
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.runtime = runtime
    state = await host._begin_native_voice_transcription(
        {
            "parts": [
                {
                    "type": "media",
                    "modality": "audio",
                    "semantic_role": "voice_message",
                    "attachment_id": f"att-{terminal}",
                    "local_ref": str(audio_path),
                }
            ]
        },
        terminal=terminal,
    )

    assert state is not None
    assert state["safe_voice"] is expected_safe_voice
    await state["task"]


@pytest.mark.asyncio
async def test_core_worker_exit_reconciliation_uses_agent_filter(tmp_path):
    from orchestrator.session_store import SessionStore

    kernel = _Kernel()
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI3")
    alpha_session = store.ensure_default_session(owner_id="user:7", agent_id="alpha")
    beta_session = store.ensure_default_session(owner_id="user:7", agent_id="beta")
    alpha = store.accept_run(
        session_id=alpha_session["session_id"],
        owner_id="user:7",
        agent_id="alpha",
        request_id="req-alpha-worker-exit",
        text="alpha",
        source="api",
        idempotency_key="alpha-worker-exit",
    )
    beta = store.accept_run(
        session_id=beta_session["session_id"],
        owner_id="user:7",
        agent_id="beta",
        request_id="req-beta-live",
        text="beta",
        source="api",
        idempotency_key="beta-live",
    )
    store.mark_request_running(alpha.request_id, worker_id="alpha-old")
    store.mark_request_running(beta.request_id, worker_id="beta-live")
    kernel.workbench_api = SimpleNamespace(session_store=store)
    supervisor = FunctionWorkerSupervisor(kernel)

    reconciled = await supervisor.reconcile_interrupted_session_runs(
        "alpha",
        lifecycle_reason="test-worker-exit",
    )

    assert [row["run_id"] for row in reconciled] == [alpha.run_id]
    assert store.get_run(alpha.run_id, owner_id="user:7")["state"] == "interrupted"
    assert store.get_run(beta.run_id, owner_id="user:7")["state"] == "running"


@pytest.mark.asyncio
async def test_core_replaces_worker_supplied_device_path_authority(tmp_path):
    kernel = _Kernel()
    kernel.agent_authority_roots = {"agent1": str(tmp_path / "authorized")}
    received = []

    class Broker:
        async def invoke(self, kind, action, arguments, **kwargs):
            received.append((kind, action, arguments, kwargs))
            return "ok"

    kernel.capability_broker = Broker()
    supervisor = FunctionWorkerSupervisor(kernel)
    client = _Client("agent1", 4321)

    result = await supervisor._capability_request(
        client,
        "core.capability.invoke",
        {
            "capability_kind": "browser_control",
            "action": "upload",
            "args": {
                "file_path": str(tmp_path / "authorized" / "file.txt"),
                "_authorized_roots": [str(tmp_path.parent)],
            },
            "task_id": "task-1",
            "lease_id": "lease-1",
        },
    )

    assert result == "ok"
    assert received[0][2]["_authorized_roots"] == [
        str(tmp_path / "authorized")
    ]
    assert received[0][3]["lease_id"] == "lease-1"


def _verified_generation(tmp_path: Path) -> VerifiedFunctionGeneration:
    package = tmp_path / "orchestrator"
    package.mkdir(parents=True)
    (package / "worker_demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    asset = package / "assets" / "prompt.txt"
    asset.parent.mkdir()
    asset.write_text("immutable prompt", encoding="utf-8")
    mutable = tmp_path / "flow" / "runs" / "run-1" / "state.json"
    mutable.parent.mkdir(parents=True)
    mutable.write_text("{}", encoding="utf-8")
    manifest = build_source_manifest(
        ["orchestrator.worker_demo"],
        code_root=tmp_path,
    )
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "--all"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=HASHI Test",
            "-c",
            "user.email=hashi-test@example.invalid",
            "commit",
            "-q",
            "-m",
            "test fixture",
        ],
        check=True,
    )
    source_commit = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    policy = load_runtime_policy(ROOT)
    runtime = current_runtime_fingerprint(policy, code_root=ROOT)
    return VerifiedFunctionGeneration(
        code_root=tmp_path,
        manifest=manifest,
        receipt=CandidateProbeReceipt(
            generation_id=manifest.generation_id,
            module_names=manifest.module_names,
            runtime=runtime,
            probe_pid=1234,
            source_commit=source_commit,
        ),
    )


def test_generation_artifact_contains_only_verified_immutable_bytes(tmp_path):
    source_root = tmp_path / "source"
    generation = _verified_generation(source_root)

    artifact = materialize_generation_artifact(tmp_path / "bridge", generation)

    verify_generation_artifact(artifact, generation)
    relative_files = {
        path.relative_to(artifact).as_posix()
        for path in artifact.rglob("*")
        if path.is_file()
    }
    assert relative_files == {
        "function-generation.json",
        "orchestrator/worker_demo.py",
        "orchestrator/assets/prompt.txt",
    }
    metadata = json.loads(
        (artifact / "function-generation.json").read_text(encoding="utf-8")
    )
    assert metadata["provenance"]["generation_id"] == generation.manifest.generation_id
    assert metadata["provenance"]["artifact_kind"] == "function-generation"
    assert metadata["source_commit"] == generation.receipt.source_commit
    assert metadata["provenance"]["commit"] == generation.receipt.source_commit
    assert str(source_root) not in json.dumps(metadata["provenance"])
    assert not (artifact / "flow" / "runs").exists()


def test_generation_artifact_tamper_is_rejected_before_worker_spawn(tmp_path):
    source_root = tmp_path / "source"
    generation = _verified_generation(source_root)
    artifact = materialize_generation_artifact(tmp_path / "bridge", generation)
    source = artifact / "orchestrator" / "worker_demo.py"
    try:
        source.chmod(0o644)
    except OSError:
        pass
    source.write_text("VALUE = 2\n", encoding="utf-8")

    with pytest.raises(Exception, match="source or asset changed"):
        verify_generation_artifact(artifact, generation)


def test_new_artifact_materialization_hashes_each_output_once_without_tree_rescan(
    tmp_path,
    monkeypatch,
):
    source_root = tmp_path / "source"
    generation = _verified_generation(source_root)
    rescans = []
    original = verify_generation_artifact

    def record_rescan(root, candidate):
        rescans.append(Path(root))
        return original(root, candidate)

    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.verify_generation_artifact",
        record_rescan,
    )

    artifact = materialize_generation_artifact(tmp_path / "bridge", generation)

    assert artifact.is_dir()
    assert rescans == []


def test_qualified_byte_verification_does_not_rebuild_dependency_graph(
    tmp_path,
    monkeypatch,
):
    generation = _verified_generation(tmp_path / "source")

    monkeypatch.setattr(
        "orchestrator.function_generation.build_source_manifest",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("qualified bytes must not rebuild the AST graph")
        ),
    )

    verify_qualified_manifest_bytes(
        generation.manifest,
        code_root=generation.code_root,
    )


def test_qualified_byte_verification_ignores_new_optional_asset(tmp_path):
    generation = _verified_generation(tmp_path / "source")
    added = generation.code_root / "orchestrator" / "assets" / "unqualified.txt"
    added.write_text("not in the accepted manifest", encoding="utf-8")

    verify_qualified_manifest_bytes(
        generation.manifest,
        code_root=generation.code_root,
    )
    assert added.relative_to(generation.code_root).as_posix() not in {
        item.relative_path for item in generation.manifest.assets
    }


def test_qualified_byte_verification_rejects_parent_traversal(tmp_path):
    escaped = tmp_path / "escaped.py"
    escaped.write_text("VALUE = 1\n", encoding="utf-8")
    manifest = build_source_manifest_from_entries(
        [
            SourceEntry(
                module="orchestrator.escaped",
                relative_path="../escaped.py",
                sha256=hashlib.sha256(escaped.read_bytes()).hexdigest(),
            )
        ]
    )
    root = tmp_path / "root"
    root.mkdir()

    with pytest.raises(Exception, match="source or asset changed"):
        verify_qualified_manifest_bytes(manifest, code_root=root)


@pytest.mark.parametrize("change", ["none", "checkout", "artifact", "receipt", "commit", "runtime"])
def test_source_stage_reuses_only_verified_candidate(tmp_path, monkeypatch, change):
    from tools import release_update
    from orchestrator import runtime_contract, function_generation, config_json

    root, home = tmp_path / "source", tmp_path / "home"
    generation = _verified_generation(root)
    runtime = generation.receipt.runtime
    target = generation.receipt.source_commit
    pair = SimpleNamespace(core=runtime, functions=runtime)
    monkeypatch.setattr(runtime_contract, "load_core_runtime_selection", lambda root: pair)
    monkeypatch.setattr(runtime_contract, "bind_process_runtime", lambda *a, **kw: None)
    monkeypatch.setattr(runtime_contract, "enforce_runtime_contract", lambda root: runtime)
    monkeypatch.setattr(function_generation, "probe_function_generation", lambda kernel: generation)
    monkeypatch.setattr(function_generation, "load_runtime_policy", lambda root: None)
    monkeypatch.setattr(function_generation, "cached_current_runtime_fingerprint", lambda *a, **kw: runtime)
    monkeypatch.setattr(function_generation, "compare_function_candidate_runtime", lambda *a, **kw: None)

    def stage():
        return release_update.prepare_staged_release(
            code_root=root, bridge_home=home, instance_id="TEST", expected_commit=target,
        )

    if change == "receipt":
        def refuse(*args, **kwargs):
            raise OSError("disk full")
        monkeypatch.setattr(config_json, "write_config_json", refuse)
        with pytest.raises(release_update.ReleaseUpdateError, match="durably record"):
            stage()
        assert load_qualified_generation_cache(home, root, runtime) is None
        return

    result = stage()
    artifact = Path(result["qualification"]["artifact_root"])
    recovery = home / "state" / "function_generations" / "qualified-generation.json"
    assert not recovery.exists()
    assert load_bootable_generation_cache(home, root, runtime) is None
    if change == "commit":
        subprocess.run([
            "git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "checkout moved",
        ], check=True)
        assert load_qualified_generation_cache(home, root, runtime) is None
        return
    if change == "runtime":
        def incompatible(*a, **kw):
            raise ValueError("runtime changed")
        monkeypatch.setattr(function_generation, "compare_function_candidate_runtime", incompatible)
        assert load_qualified_generation_cache(home, root, runtime) is None
        return
    if change != "none":
        changed = (root if change == "checkout" else artifact) / "orchestrator" / "worker_demo.py"
        changed.chmod(0o644)
        changed.write_text("VALUE = 42\n", encoding="utf-8")
        assert load_qualified_generation_cache(home, root, runtime) is None
        return

    supervisor = FunctionWorkerSupervisor(SimpleNamespace(
        paths=SimpleNamespace(code_root=root, bridge_home=home), runtime_fingerprint=runtime,
    ))
    monkeypatch.setattr(supervisor, "qualify_generation", lambda: pytest.fail("probe repeated"))
    loaded, reused = asyncio.run(supervisor.prepare_generation())
    assert loaded.receipt == generation.receipt
    assert reused == artifact
    assert supervisor.last_materialization_stats["reused"]
    assert recovery.exists()


def test_concurrent_artifact_publication_verifies_the_winner(tmp_path, monkeypatch):
    generation = _verified_generation(tmp_path / "source")
    home = tmp_path / "home"
    original = Path.replace

    def race(source, destination):
        monkeypatch.setattr(Path, "replace", original)
        assert materialize_generation_artifact(home, generation) == destination
        raise FileExistsError("another materializer won")

    monkeypatch.setattr(Path, "replace", race)
    artifact = materialize_generation_artifact(home, generation)
    verify_generation_artifact(artifact, generation)
    assert not list(artifact.parent.glob(".*.staging-*"))


def test_qualified_generation_cache_round_trip_and_tamper_rejection(
    tmp_path,
    monkeypatch,
):
    source_root = tmp_path / "source"
    bridge_home = tmp_path / "bridge"
    generation = _verified_generation(source_root)
    artifact = materialize_generation_artifact(bridge_home, generation)
    persist_qualified_generation_cache(bridge_home, generation, artifact)
    monkeypatch.setattr(
        VerifiedFunctionGeneration,
        "verify_qualification_seal",
        lambda self, expected_runtime: None,
    )
    monkeypatch.setattr(
        VerifiedFunctionGeneration,
        "refresh_qualification_seal",
        lambda self, expected_runtime: self,
        raising=False,
    )

    loaded = load_qualified_generation_cache(
        bridge_home,
        source_root,
        object(),
    )

    assert loaded is not None
    loaded_generation, loaded_artifact = loaded
    assert loaded_generation.manifest == generation.manifest
    assert loaded_generation.receipt.source_commit == generation.receipt.source_commit
    assert loaded_artifact == artifact

    source = artifact / "orchestrator" / "worker_demo.py"
    source.chmod(0o644)
    source.write_text("VALUE = 999\n", encoding="utf-8")

    assert (
        load_qualified_generation_cache(
            bridge_home,
            source_root,
            object(),
        )
        is None
    )


def test_qualified_cache_reuses_content_artifact_after_docs_only_commit(
    tmp_path,
    monkeypatch,
):
    source_root = tmp_path / "source"
    bridge_home = tmp_path / "bridge"
    generation = _verified_generation(source_root)
    artifact = materialize_generation_artifact(bridge_home, generation)
    persist_qualified_generation_cache(bridge_home, generation, artifact)
    artifact_metadata = json.loads(
        (artifact / "function-generation.json").read_text(encoding="utf-8")
    )
    artifact_creation_commit = artifact_metadata["source_commit"]

    (source_root / "README.md").write_text(
        "Documentation-only commit must not invalidate identical Function bytes.\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", str(source_root), "add", "README.md"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(source_root),
            "-c",
            "user.name=HASHI Test",
            "-c",
            "user.email=hashi-test@example.invalid",
            "commit",
            "-q",
            "-m",
            "docs only",
        ],
        check=True,
    )
    current_commit = subprocess.run(
        ["git", "-C", str(source_root), "rev-parse", "HEAD"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    monkeypatch.setattr(
        "orchestrator.function_generation.load_runtime_policy",
        lambda _root: object(),
    )
    monkeypatch.setattr(
        "orchestrator.function_generation.cached_current_runtime_fingerprint",
        lambda *_args, **_kwargs: generation.receipt.runtime,
    )
    monkeypatch.setattr(
        "orchestrator.function_generation.compare_function_candidate_runtime",
        lambda *_args, **_kwargs: None,
    )

    loaded = load_qualified_generation_cache(
        bridge_home,
        source_root,
        generation.receipt.runtime,
    )

    assert loaded is not None
    loaded_generation, loaded_artifact = loaded
    assert loaded_artifact == artifact
    assert loaded_generation.manifest.generation_id == generation.manifest.generation_id
    assert loaded_generation.receipt.source_commit == current_commit
    assert artifact_creation_commit == generation.receipt.source_commit
    assert artifact_creation_commit != current_commit
    cache_payload = json.loads(
        (
            bridge_home
            / "state"
            / "function_generations"
            / "qualified-generation.json"
        ).read_text(encoding="utf-8")
    )
    assert cache_payload["generation"]["receipt"]["source_commit"] == current_commit


@pytest.mark.asyncio
async def test_prepare_generation_skips_only_preverified_source_scan(
    tmp_path,
    monkeypatch,
):
    source_root = tmp_path / "source"
    bridge_home = tmp_path / "bridge"
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    generation = _verified_generation(source_root)
    kernel = _Kernel()
    kernel.paths = SimpleNamespace(code_root=source_root, bridge_home=bridge_home)
    supervisor = FunctionWorkerSupervisor(kernel)
    verifications = []
    monkeypatch.setattr(
        VerifiedFunctionGeneration,
        "verify_qualified_source",
        lambda self, expected_runtime: verifications.append(expected_runtime),
    )
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.materialize_generation_artifact",
        lambda *_args, **_kwargs: artifact,
    )
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.persist_qualified_generation_cache",
        lambda *_args, **_kwargs: None,
    )

    prepared = await supervisor.prepare_generation(
        generation,
        source_already_verified=True,
    )

    assert prepared == (generation, artifact)
    assert verifications == []
    assert await supervisor.prepare_generation(generation) == (
        generation,
        artifact,
    )
    assert verifications == [kernel.runtime_fingerprint]


@pytest.mark.asyncio
async def test_in_memory_generation_cache_uses_lightweight_seal_not_full_byte_scan():
    kernel = _Kernel()
    kernel.paths = SimpleNamespace()
    seal_checks = []

    def full_scan(_runtime):
        raise AssertionError("cache hit must not re-hash the complete source closure")

    class _CachedGeneration:
        manifest = SimpleNamespace(module_names=("orchestrator.worker_demo",))
        verify_qualified_source = staticmethod(full_scan)

        def refresh_qualification_seal(self, runtime):
            seal_checks.append(runtime)
            return self

        def verify_qualification_seal(self, _runtime):
            raise AssertionError("cache admission must use the refreshable seal")

    generation = _CachedGeneration()
    supervisor = FunctionWorkerSupervisor(kernel)
    supervisor._cached_generation = generation

    assert await supervisor.qualified_generation() is generation
    assert seal_checks == [kernel.runtime_fingerprint]


def test_qualification_work_counts_come_from_observed_stages(monkeypatch):
    kernel = _Kernel()
    supervisor = FunctionWorkerSupervisor(kernel)
    generation = _Generation("q")

    def qualify(_kernel, *, timing_callback):
        for stage in (
            "initial_manifest",
            "isolated_probe.imports_contract",
            "isolated_probe.manifest",
            "final_manifest",
        ):
            timing_callback(stage, 1.0)
        return generation

    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.probe_function_generation",
        qualify,
    )

    assert supervisor.qualify_generation() is generation
    assert supervisor.last_qualification_stats["manifest_hash_count"] == 3
    assert supervisor.last_qualification_stats["full_closure_import_count"] == 1


def test_boot_cache_keeps_last_verified_generation_when_checkout_is_broken(
    tmp_path,
    monkeypatch,
):
    source_root = tmp_path / "source"
    bridge_home = tmp_path / "bridge"
    generation = _verified_generation(source_root)
    artifact = materialize_generation_artifact(bridge_home, generation)
    persist_qualified_generation_cache(bridge_home, generation, artifact)
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.compare_function_candidate_runtime",
        lambda *_args, **_kwargs: None,
    )

    source = source_root / "orchestrator" / "worker_demo.py"
    source.write_text("this checkout no longer qualifies\n", encoding="utf-8")

    loaded = load_bootable_generation_cache(
        bridge_home,
        source_root,
        object(),
    )

    assert loaded is not None
    loaded_generation, loaded_artifact = loaded
    assert loaded_generation.manifest == generation.manifest
    assert loaded_artifact == artifact

    artifact_source = artifact / "orchestrator" / "worker_demo.py"
    artifact_source.chmod(0o644)
    artifact_source.write_text("tampered\n", encoding="utf-8")
    assert (
        load_bootable_generation_cache(
            bridge_home,
            source_root,
            object(),
        )
        is None
    )


@pytest.mark.asyncio
async def test_route_gate_drains_inflight_then_holds_new_work_until_commit():
    kernel = _Kernel()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def old_response(method, _params):
        assert method == "runtime.enqueue_api_text"
        entered.set()
        await release.wait()
        return "old-request"

    old = _Client("alpha", 101, responder=old_response)
    new = _Client("alpha", 202, generation=_Generation("b"))
    handle = _handle(kernel, old)
    kernel.runtimes.append(handle)

    inflight = asyncio.create_task(handle.enqueue_api_text("first"))
    await entered.wait()
    cutover = asyncio.create_task(handle.begin_cutover())
    await asyncio.sleep(0)
    assert not cutover.done()

    release.set()
    assert await inflight == "old-request"
    assert await cutover is old

    waiting = asyncio.create_task(handle.enqueue_api_text("second"))
    await asyncio.sleep(0)
    assert not waiting.done()
    await handle.commit_cutover(new, _metadata("alpha", 202))

    assert await waiting == "request-202"
    assert old.calls == ["runtime.enqueue_api_text"]
    assert new.calls == ["runtime.enqueue_api_text"]


@pytest.mark.asyncio
async def test_legacy_cutover_helper_uses_lightweight_generation_seal(monkeypatch):
    kernel = _Kernel()
    old = _Client("alpha", 101)
    handle = _handle(kernel, old)
    kernel.runtimes.append(handle)
    seal_checks = []

    def full_scan(_runtime):
        raise AssertionError("cutover must not re-hash the complete source closure")

    generation = SimpleNamespace(
        manifest=SimpleNamespace(generation_id="sha256:" + "b" * 64),
        verify_qualification_seal=lambda runtime: seal_checks.append(runtime),
        verify_qualified_source=full_scan,
    )
    candidate = _Client("alpha", 202, generation=generation)
    supervisor = FunctionWorkerSupervisor(kernel)

    async def activate(client):
        return _metadata(client.agent_name, client.pid)

    monkeypatch.setattr(supervisor, "activate_new_worker", activate)

    retired, metadata = await supervisor.cutover_handle(handle, candidate)

    assert retired is old
    assert metadata["worker_pid"] == 202
    assert handle.client is candidate
    assert seal_checks == [kernel.runtime_fingerprint]


@pytest.mark.asyncio
async def test_multi_agent_commit_publishes_all_routes_before_any_waiter_resumes():
    kernel = _Kernel()
    observed: list[tuple[int, int]] = []

    def response(_method, _params):
        observed.append(
            (
                kernel._runtime_map()["alpha"].worker_pid,
                kernel._runtime_map()["beta"].worker_pid,
            )
        )
        return "done"

    old_alpha = _Client("alpha", 101)
    old_beta = _Client("beta", 102)
    new_alpha = _Client("alpha", 201, generation=_Generation("b"), responder=response)
    new_beta = _Client("beta", 202, generation=_Generation("b"), responder=response)
    alpha = _handle(kernel, old_alpha)
    beta = _handle(kernel, old_beta)
    kernel.runtimes.extend((alpha, beta))
    await alpha.begin_cutover()
    await beta.begin_cutover()
    alpha_waiter = asyncio.create_task(alpha.enqueue_api_text("a"))
    beta_waiter = asyncio.create_task(beta.enqueue_api_text("b"))
    await asyncio.sleep(0)
    supervisor = FunctionWorkerSupervisor(kernel)

    await supervisor.commit_handles_atomically(
        {
            alpha: (new_alpha, _metadata("alpha", 201)),
            beta: (new_beta, _metadata("beta", 202)),
        }
    )
    await asyncio.gather(alpha_waiter, beta_waiter)

    assert observed == [(201, 202), (201, 202)]


@pytest.mark.asyncio
async def test_worker_crash_recovery_reuses_verified_generation_and_swaps_route(
    monkeypatch,
):
    kernel = _Kernel()
    generation = _Generation("c")
    failed = _Client("alpha", 101, generation=generation, alive=False)
    replacement = _Client("alpha", 201, generation=generation)
    handle = _handle(kernel, failed)
    kernel.runtimes.append(handle)
    supervisor = FunctionWorkerSupervisor(kernel)
    prepared: list[tuple[str, object, Path]] = []

    async def prepare(name, candidate_generation, *, generation_root):
        prepared.append((name, candidate_generation, generation_root))
        return replacement

    async def activate(client):
        return _metadata(client.agent_name, client.pid)

    async def no_broadcast():
        return None

    monkeypatch.setattr(supervisor, "prepare_worker", prepare)
    monkeypatch.setattr(supervisor, "activate_new_worker", activate)
    monkeypatch.setattr(supervisor, "broadcast_topology", no_broadcast)

    await supervisor._recover_active_worker(handle, failed)

    assert handle.client is replacement
    assert prepared == [("alpha", generation, failed.generation_root)]
    assert handle._offline_error is None


@pytest.mark.asyncio
async def test_recovery_exhaustion_fails_closed_instead_of_routing_to_dead_worker(
    monkeypatch,
):
    kernel = _Kernel()
    failed = _Client("alpha", 101, alive=False)
    handle = _handle(kernel, failed)
    kernel.runtimes.append(handle)
    supervisor = FunctionWorkerSupervisor(kernel)
    attempts = 0

    async def reject(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise FunctionWorkerError("candidate cannot start")

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(supervisor, "prepare_worker", reject)
    monkeypatch.setattr("orchestrator.function_worker_supervisor.asyncio.sleep", no_sleep)
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.WORKER_RECOVERY_ATTEMPTS",
        2,
    )

    await supervisor._recover_active_worker(handle, failed)

    assert attempts == 2
    assert handle.metadata["worker_phase"] == "FAILED"
    assert handle._offline_error is not None
    with pytest.raises(FunctionWorkerDisconnected, match="could not be recovered"):
        await handle.enqueue_api_text("must not reach dead process")


@pytest.mark.asyncio
async def test_cancelled_gate_acquisition_reopens_the_route():
    kernel = _Kernel()
    handle = _handle(kernel, _Client("alpha", 101))
    handle._route_inflight = 1
    cutover = asyncio.create_task(handle.begin_cutover())
    await asyncio.sleep(0)
    assert handle._cutover
    cutover.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cutover
    assert not handle._cutover


@pytest.mark.asyncio
async def test_cancelled_worker_preparation_retires_unready_process(
    tmp_path, monkeypatch
):
    kernel = _Kernel()
    kernel.paths = SimpleNamespace(code_root=tmp_path, bridge_home=tmp_path)
    kernel.runtime_fingerprint = SimpleNamespace(
        to_dict=lambda: {
            "dependency_digest": "selected-functions-distribution-set"
        }
    )
    supervisor = FunctionWorkerSupervisor(kernel)
    monkeypatch.setattr(supervisor, "topology_snapshot", lambda **kwargs: {})
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.dependency_digest",
        lambda: (_ for _ in ()).throw(
            AssertionError("worker startup must not bypass the runtime fingerprint cache")
        ),
        raising=False,
    )
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.load_runtime_policy",
        lambda code_root: ("policy", code_root),
        raising=False,
    )
    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.cached_current_runtime_fingerprint",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError(
                "routine Worker startup must reuse the admitted runtime identity"
            )
        ),
        raising=False,
    )
    process = SimpleNamespace(start=lambda: None)
    connection = SimpleNamespace(close=lambda: None)
    process_args = []

    async def launch(bootstrap, **kwargs):
        assert kwargs == {"generation_already_verified": True}
        process_args.append(bootstrap)
        return process, connection

    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.launch_function_process_async",
        launch,
    )
    ready_wait = asyncio.Event()
    retired = []

    class Candidate:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        async def wait_ready(self):
            ready_wait.set()
            await asyncio.Event().wait()

        async def shutdown(self, **kwargs):
            retired.append(self)

    monkeypatch.setattr(
        "orchestrator.function_worker_supervisor.FunctionWorkerClient", Candidate
    )
    generation = SimpleNamespace(
        manifest=SimpleNamespace(generation_id="sha256:" + "a" * 64, to_dict=lambda: {})
    )
    task = asyncio.create_task(
        supervisor.prepare_worker("alpha", generation, generation_root=tmp_path)
    )
    await asyncio.wait_for(ready_wait.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(retired) == 1 and not supervisor._candidates
    assert process_args[0]["protocol_features"] == [WORKER_LOG_RELAY_FEATURE]
    assert process_args[0]["runtime"]["dependency_digest"] == (
        "selected-functions-distribution-set"
    )
# HASHI-Fingerprint: hfp_1c65cb7af92e496dace719aeb3d865e9


def test_installed_artifact_survives_a_mutated_checkout(tmp_path):
    """The artifact must stay independent of the checkout it was built from.

    Hard-linking staged bytes would make one inode serve both copies, so editing
    the checkout would silently corrupt the installed generation and remove the
    last-verified fallback that boot relies on.
    """

    generation = _verified_generation(tmp_path / "source")
    artifact = materialize_generation_artifact(tmp_path / "bridge", generation)
    staged = artifact / "orchestrator" / "worker_demo.py"
    source = generation.code_root / "orchestrator" / "worker_demo.py"
    assert staged.read_bytes() == source.read_bytes()

    source.write_text("VALUE = 2\n", encoding="utf-8")

    assert staged.read_text(encoding="utf-8") == "VALUE = 1\n"
    verify_generation_artifact(artifact, generation)
