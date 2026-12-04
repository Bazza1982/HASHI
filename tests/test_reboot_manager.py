from __future__ import annotations

from types import SimpleNamespace
import asyncio
import json
import time

import pytest

from orchestrator.function_worker_supervisor import (
    AgentRuntimeHandle,
    FunctionWorkerDisconnected,
    FunctionWorkerError,
    FunctionWorkerSupervisor,
)
from orchestrator import reboot_manager as reboot_manager_module
from orchestrator.function_generation import UncommittedFunctionSourceError
from orchestrator.reboot_manager import RebootManager, _resolve_restart_targets
from orchestrator.runtime_app_host import RuntimeAppHost
from orchestrator.reboot_receipts import RebootReceipts
from orchestrator.reboot_ui import render_notice


class _Process:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive


class _Generation:
    def __init__(
        self,
        marker: str,
        *,
        verify_error: Exception | None = None,
    ) -> None:
        self.manifest = SimpleNamespace(
            generation_id="sha256:" + marker * 64,
            entries=(object(), object()),
        )
        self.receipt = SimpleNamespace(
            probe_pid=9001,
            runtime=SimpleNamespace(runtime_id="core-runtime"),
            source_commit="f" * 40,
        )
        self.verify_error = verify_error
        self.verify_calls = 0
        self.seal_calls = 0

    def verify(self, _runtime_fingerprint):
        self.verify_calls += 1
        if self.verify_error is not None:
            raise self.verify_error

    def verify_qualification_seal(self, _runtime_fingerprint):
        self.seal_calls += 1
        if self.verify_error is not None:
            raise self.verify_error


class _Client:
    def __init__(
        self,
        name: str,
        pid: int,
        generation: _Generation,
        events: list[str],
        *,
        nonce: str | None = None,
        telegram: bool = True,
        quiesce_error: Exception | None = None,
        activation_error: Exception | None = None,
    ) -> None:
        self.agent_name = name
        self.process = _Process(pid)
        self.generation = generation
        self.nonce = nonce or f"{name}:{pid}:{generation.manifest.generation_id[-8:]}"
        self.started_at = f"started:{self.nonce}"
        self.events = events
        self.telegram = telegram
        self.quiesce_error = quiesce_error
        self.activation_error = activation_error
        self.metadata = _metadata(
            name,
            pid,
            generation,
            nonce=self.nonce,
            started_at=self.started_at,
            telegram=telegram,
        )
        self.shutdown_calls = 0

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def generation_id(self) -> str:
        return self.generation.manifest.generation_id

    async def call(self, method, params=None, **_kwargs):
        self.events.append(f"{self.agent_name}:{self.pid}:{method}")
        if method == "worker.metadata":
            return dict(self.metadata)
        if method == "worker.quiesce" and self.quiesce_error is not None:
            raise self.quiesce_error
        if method == "worker.quiesce":
            self.metadata.update(worker_phase="QUIESCED", worker_accepting=False)
        if method == "worker.resume":
            if getattr(self, "resume_error", None) is not None:
                raise self.resume_error
            self.metadata["worker_phase"] = "ACTIVE"
            self.metadata["worker_accepting"] = True
        if method == "runtime.run_job_now":
            return [True, "heartbeat-ok"]
        return {"ok": True, "params": params}

    async def shutdown(self, *, force=True):
        assert force is True
        self.events.append(f"{self.agent_name}:{self.pid}:shutdown")
        self.shutdown_calls += 1
        self.process.alive = False


def _metadata(
    name: str,
    pid: int,
    generation: _Generation,
    *,
    nonce: str | None = None,
    started_at: str | None = None,
    telegram: bool,
) -> dict:
    worker_nonce = nonce or f"{name}:{pid}:{generation.manifest.generation_id[-8:]}"
    return {
        "name": name,
        "worker_pid": pid,
        "worker_nonce": worker_nonce,
        "worker_started_at": started_at or f"started:{worker_nonce}",
        "worker_adopted_at": f"adopted:{worker_nonce}",
        "generation_id": generation.manifest.generation_id,
        "generation_module_count": len(generation.manifest.entries),
        "runtime_id": "core-runtime",
        "worker_phase": "ACTIVE",
        "worker_accepting": True,
        "startup_success": True,
        "backend_ready": True,
        "online": True,
        "is_generating": False,
        "queue_depth": 0,
        "telegram_connected": telegram,
    }


class _FunctionWorkers:
    schedule_topology = FunctionWorkerSupervisor.schedule_topology
    _refresh_topology = FunctionWorkerSupervisor._refresh_topology
    retire_workers = FunctionWorkerSupervisor.retire_workers

    def __init__(self, kernel, events: list[str]) -> None:
        self.kernel = kernel
        self.events = events
        self.rounds: list[tuple[_Generation, dict[str, _Client]]] = []
        self.current: dict[str, _Client] = {}
        self.qualify_error: Exception | None = None
        self.remembered: list[_Generation] = []
        self.prepared: list[str] = []
        self.published = 0
        self.broadcasts = 0
        self._topology_task = None
        self._topology_revision = 0
        self._retirement_tasks = {}
        self._shutting_down = False

    def queue_round(self, generation: _Generation, candidates: dict[str, _Client]):
        self.rounds.append((generation, candidates))

    def qualify_generation(self):
        self.events.append("qualify")
        if self.qualify_error is not None:
            raise self.qualify_error
        generation, self.current = self.rounds.pop(0)
        return generation

    def remember_generation(self, generation):
        self.remembered.append(generation)

    async def prepare_worker(self, name, generation):
        self.events.append(f"{name}:prepare")
        self.prepared.append(name)
        candidate = self.current[name]
        assert candidate.generation is generation
        return candidate

    async def activate_new_worker(self, candidate):
        self.events.append(f"{candidate.agent_name}:{candidate.pid}:activate")
        if candidate.activation_error is not None:
            raise candidate.activation_error
        candidate.metadata = _metadata(
            candidate.agent_name,
            candidate.pid,
            candidate.generation,
            nonce=candidate.nonce,
            started_at=candidate.started_at,
            telegram=candidate.telegram,
        )
        return dict(candidate.metadata)

    async def commit_handles_atomically(self, assignments):
        self.events.append("commit")
        await FunctionWorkerSupervisor.commit_handles_atomically(self, assignments)

    def publish_generation_state(self):
        self.published += 1
        ids = {handle.generation_id for handle in self.kernel.runtimes}
        self.kernel.function_generation = {
            "generation_id": next(iter(ids)) if len(ids) == 1 else "mixed"
        }

    async def broadcast_topology(self):
        self.broadcasts += 1


class _Kernel:
    def __init__(self, names=("zelda", "sunny")) -> None:
        self.events: list[str] = []
        self.runtime_fingerprint = SimpleNamespace(runtime_id="core-runtime")
        self.workbench_api = object()
        self.api_gateway = object()
        self.scheduler = object()
        self.background_job_manager = object()
        self.runtimes: list[AgentRuntimeHandle] = []
        self.function_generation = {"generation_id": "old"}
        self.function_workers = _FunctionWorkers(self, self.events)
        old_generation = _Generation("0")
        for index, name in enumerate(names, start=1):
            client = _Client(
                name,
                100 + index,
                old_generation,
                self.events,
                telegram=True,
            )
            self.runtimes.append(
                AgentRuntimeHandle(
                    self,
                    client,
                    _metadata(name, client.pid, old_generation, telegram=True),
                )
            )

    def _runtime_map(self):
        return {runtime.name: runtime for runtime in self.runtimes}

    def configured_agent_names(self):
        return ["zelda", "sunny", "offline"]

    def queue_generation(
        self,
        marker: str,
        *,
        names: tuple[str, ...] | None = None,
        verify_error: Exception | None = None,
        quiesce_error_for: str | None = None,
        activation_error_for: str | None = None,
        telegram_for: dict[str, bool] | None = None,
    ) -> dict[str, _Client]:
        generation = _Generation(marker, verify_error=verify_error)
        selected = names or tuple(runtime.name for runtime in self.runtimes)
        telegram_for = telegram_for or {}
        candidates = {
            name: _Client(
                name,
                200 + index,
                generation,
                self.events,
                telegram=telegram_for.get(name, True),
                activation_error=(
                    RuntimeError("activation failed")
                    if name == activation_error_for
                    else None
                ),
            )
            for index, name in enumerate(selected, start=1)
        }
        if quiesce_error_for is not None:
            self._runtime_map()[quiesce_error_for].client.quiesce_error = TimeoutError(
                "old Worker still busy"
            )
        self.function_workers.queue_round(generation, candidates)
        return candidates


def test_in_process_reload_api_is_retired():
    manager = RebootManager(kernel=object(), console_handler=None)

    with pytest.raises(FunctionWorkerError, match="qualified Function processes"):
        manager.reload_project_modules(["orchestrator.runtime_pipeline"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [False, True])
async def test_reboot_persists_truthful_final_receipt_before_notification(
    tmp_path, reject
):
    kernel = _Kernel()
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.queue_generation("a", names=("zelda",))
    if reject:
        kernel.function_workers.qualify_error = RuntimeError("candidate rejected")
    manager = RebootManager(kernel, None)
    ok = await manager.hot_restart({"mode": "min", "agent_name": "zelda"})
    assert ok is (not reject)
    data = json.loads((tmp_path / "state/instance/reboot-receipts.json").read_text())
    record = data["records"][-1]
    assert record["status"] == ("rejected" if reject else "succeeded")
    assert record["lifecycle_state"] == (
        "candidate_rejected" if reject else "online"
    )
    assert record["targets"] == ["zelda"]
    assert record["committed"] is (not reject)
    if not reject:
        evidence = record["workers"]["zelda"]
        assert evidence["state"] == "online_new"
        assert evidence["failed_checks"] == []
        assert evidence["old_worker_nonce"] == "zelda:101:00000000"
        assert evidence["expected_worker_nonce"] == "zelda:201:aaaaaaaa"
        assert evidence["observed_worker_nonce"] == "zelda:201:aaaaaaaa"
        assert evidence["worker_identity_changed"] is True
        assert evidence["worker_started_at"] == "started:zelda:201:aaaaaaaa"
        assert evidence["worker_adopted_at"] == "adopted:zelda:201:aaaaaaaa"
        assert evidence["old_exited"] is True
        assert evidence["online"] is True
        assert record["outcome"] == "succeeded"
        assert record["observation_confidence"] == "confirmed"
        assert set(record["stage_timings_ms"]) == {
            "start_notice",
            "activity_preflight",
            "generation_cache_lookup",
            "qualification",
            "materialization",
            "candidate_start",
            "cutover",
            "final_observation",
            "notification_enqueue",
        }
        assert all(value >= 0 for value in record["stage_timings_ms"].values())
        assert record["work_counts"]["candidate_worker_count"] == 1
        assert set(record["work_counts"]) == {
            "candidate_worker_count",
            "manifest_hash_count",
            "full_closure_import_count",
        }
    assert record["delivery"]["status"] != "sent"


@pytest.mark.asyncio
async def test_pid_reuse_is_confirmed_by_nonce_generation_and_agent_identity():
    kernel = _Kernel(names=("zelda",))
    old = kernel.runtimes[0].client
    generation = _Generation("a")
    candidate = _Client(
        "zelda",
        old.pid,
        generation,
        kernel.events,
        nonce="replacement-nonce",
    )
    kernel.function_workers.queue_round(generation, {"zelda": candidate})
    manager = RebootManager(kernel, None)

    assert await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    record = manager.receipts.records()[-1]
    evidence = record["workers"]["zelda"]
    assert record["outcome"] == "succeeded"
    assert record["observation_confidence"] == "confirmed"
    assert evidence["old_pid"] == evidence["new_pid"] == 101
    assert evidence["pid_changed"] is False
    assert evidence["worker_identity_changed"] is True
    assert evidence["observed_worker_nonce"] == "replacement-nonce"
    assert evidence["failed_checks"] == []
    assert evidence["online"] is True


@pytest.mark.asyncio
async def test_cutover_gate_uses_lightweight_generation_seal_not_full_byte_scan():
    kernel = _Kernel(names=("zelda",))
    candidate = kernel.queue_generation("a", names=("zelda",))["zelda"]
    manager = RebootManager(kernel, None)

    assert await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    generation = candidate.generation
    assert generation.seal_calls == 1
    assert generation.verify_calls == 0


@pytest.mark.asyncio
async def test_pid_change_cannot_hide_worker_nonce_identity_mismatch():
    kernel = _Kernel(names=("zelda",))
    kernel.queue_generation("a", names=("zelda",))
    activate = kernel.function_workers.activate_new_worker

    async def activate_with_wrong_identity(client):
        metadata = await activate(client)
        client.metadata["worker_nonce"] = "unexpected-worker"
        return {**metadata, "worker_nonce": "unexpected-worker"}

    kernel.function_workers.activate_new_worker = activate_with_wrong_identity
    manager = RebootManager(kernel, None)

    assert await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    record = manager.receipts.records()[-1]
    evidence = record["workers"]["zelda"]
    assert evidence["pid_changed"] is True
    assert evidence["state"] == "unavailable"
    assert evidence["failed_checks"] == ["identity_mismatch"]
    assert evidence["online"] is False
    assert record["outcome"] == "failed"
    assert record["observation_confidence"] == "confirmed"


@pytest.mark.asyncio
async def test_healthy_new_route_with_old_exit_pending_is_success_with_warning():
    kernel = _Kernel(names=("zelda",))
    old = kernel.runtimes[0].client
    kernel.queue_generation("a", names=("zelda",))

    async def delayed_shutdown(*, force=True):
        assert force is True
        old.shutdown_calls += 1

    old.shutdown = delayed_shutdown
    manager = RebootManager(kernel, None)

    assert await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    record = manager.receipts.records()[-1]
    evidence = record["workers"]["zelda"]
    assert evidence["state"] == "online_new"
    assert evidence["old_exited"] is False
    assert evidence["online"] is True
    assert record["outcome"] == "succeeded_with_warning"
    assert record["warnings"] == ["old_worker_exit_pending"]
    assert record["observation_confidence"] == "confirmed"


def _notice_manager(tmp_path):
    kernel = _Kernel()
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.shutdown_event = asyncio.Event()
    kernel._restart_request = None
    manager = RebootManager(kernel, None)
    kernel.reboot_manager = manager
    request = {
        "mode": "min",
        "agent_name": "zelda",
        "request_key": "update-1",
        "origin": {"chat_id": 42, "actor_id": "42", "thread_id": 7},
        "locale": "zh-CN",
    }
    return kernel, manager, request


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["workbench", "tui", "session-api"])
async def test_session_bound_reboot_delivers_start_and_result_with_mocked_workers(
    tmp_path, monkeypatch, surface
):
    from orchestrator.admin_local_testing import _CaptureStore, _FakeUpdate
    from orchestrator.frontend_projection import poll_frontend_feed
    from orchestrator.runtime_reboot import origin_from_update
    from orchestrator.session_store import SessionStore

    kernel, manager, request = _notice_manager(tmp_path)
    kernel.global_cfg = SimpleNamespace(
        authorized_id=42, instance_id="REBOOT_TEST", bridge_home=tmp_path
    )
    kernel.session_store = store = SessionStore(
        tmp_path / "sessions.sqlite3", instance_id="REBOOT_TEST"
    )
    primary = store.ensure_default_session(owner_id="user:42", agent_id="zelda")
    selected = store.create_session(owner_id="user:42", agent_id="zelda")
    runtime = SimpleNamespace(
        name="zelda", global_config=kernel.global_cfg, session_store=store
    )
    update = _FakeUpdate(42, 42, _CaptureStore([]), "/reboot", session_metadata={
        "owner_id": "user:42", "session_id": selected["session_id"],
        "context_generation": 1, "session_surface": surface,
        "session_channel_key": "selected-endpoint",
    })
    request["origin"] = origin_from_update(runtime, update)
    kernel.queue_generation("a", names=("zelda",))

    async def forbidden_transport(*_args, **_kwargs):
        pytest.fail("Session-bound reboot must not fall back to Telegram")

    monkeypatch.setattr("orchestrator.reboot_manager.send_runtime_notice", forbidden_transport)
    admitted = manager.submit(request)
    assert admitted["accepted"]
    assert admitted["record"]["delivery"]["status"] == "pending"
    assert await manager.hot_restart(kernel._restart_request)
    await manager.send_pending()
    result = manager.receipts.get(admitted["record"]["id"])
    assert result["status"] == "succeeded"
    assert result["start_delivery"]["status"] == "sent"
    assert result["delivery"]["status"] == "sent"
    rows = store.messages(selected["session_id"], owner_id="user:42")
    assert len(rows) == 2 and all(row["role"] == "assistant" for row in rows)
    assert not store.messages(primary["session_id"], owner_id="user:42")
    feed = poll_frontend_feed(store, selected["session_id"], owner_id="user:42")
    recorded = {event["event_id"] for event in store.events(
        selected["session_id"], owner_id="user:42"
    ) if event["kind"] == "frontend.message.recorded"}
    assert len(recorded) == 2
    assert recorded <= {event["event_id"] for event in feed["durable_events"]}
    assert all(event["session_id"] == selected["session_id"]
               for event in feed["durable_events"])


@pytest.mark.asyncio
async def test_admission_freezes_target_and_repeated_requests_do_not_overwrite(
    tmp_path,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request.update(mode="number", agent_number=1)
    first = manager.submit(request)
    assert first["accepted"] and kernel.shutdown_event.is_set()
    assert manager.receipts.get(first["record"]["id"])["status"] == "accepted"
    assert manager.submit(request)["record"]["id"] == first["record"]["id"]
    assert manager.submit({**request, "request_key": "update-2"}) == {
        "accepted": False,
        "reason": "busy",
    }
    scheduled = kernel._restart_request
    # Configuration ordering changes after acceptance must not retarget #1.
    kernel.configured_agent_names = lambda: ["sunny", "zelda", "offline"]
    kernel.queue_generation("a", names=("zelda",))
    assert await manager.hot_restart(scheduled)
    assert kernel.function_workers.prepared == ["zelda"]
    assert len(manager.receipts.records()) == 1


@pytest.mark.asyncio
async def test_workbench_start_notice_is_durable_before_target_route_is_gated(
    tmp_path,
    monkeypatch,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request["origin"] = {
        "surface": "workbench",
        "owner_id": "owner:operator",
        "actor_id": "operator",
        "chat_id": "session-1",
        "thread_id": None,
    }
    kernel.queue_generation("a", names=("zelda",))
    observed = []

    def record_notice(_kernel, **kwargs):
        observed.append(
            {
                "idempotency_key": kwargs["idempotency_key"],
                "cutover": kernel._runtime_map()["zelda"]._cutover,
            }
        )
        return {"message_id": "reboot-progress-1"}

    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        record_notice,
    )

    accepted = manager.submit(request)

    assert accepted["accepted"]
    assert kernel._runtime_map()["zelda"]._cutover is False
    assert await manager.hot_restart(kernel._restart_request)
    starting = next(
        item for item in observed if item["idempotency_key"].endswith(":starting")
    )
    assert starting["cutover"] is False
    record = manager.receipts.get(accepted["record"]["id"])
    assert record["start_delivery"]["status"] == "sent"
    assert record["start_delivery"]["message_id"] == "reboot-progress-1"
    phases = [event["phase"] for event in record["progress"]]
    assert phases.index("start_visible") < phases.index("switching")
    assert [event["sequence"] for event in record["progress"]] == list(
        range(1, len(record["progress"]) + 1)
    )


@pytest.mark.asyncio
async def test_workbench_start_notice_failure_does_not_block_worker_replacement(
    tmp_path,
    monkeypatch,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request["origin"] = {
        "surface": "workbench",
        "owner_id": "owner:operator",
        "actor_id": "operator",
        "chat_id": "session-1",
        "thread_id": None,
    }
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda *_args, **_kwargs: None,
    )
    old = kernel._runtime_map()["zelda"].client
    candidate = kernel.queue_generation("a", names=("zelda",))["zelda"]

    accepted = manager.submit(request)

    assert accepted["accepted"]
    assert await manager.hot_restart(kernel._restart_request)
    assert kernel._runtime_map()["zelda"]._cutover is False
    assert kernel._runtime_map()["zelda"].client is candidate
    assert old.shutdown_calls == 1
    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "succeeded"
    assert record["reason"] == ""
    assert record["start_delivery"]["status"] == "exhausted"
    assert record["delivery"]["status"] == "pending"


@pytest.mark.asyncio
async def test_workbench_max_publishes_shared_handoff_without_browser_ack(
    tmp_path,
    monkeypatch,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request.update(
        mode="max",
        origin={
            "surface": "workbench",
            "owner_id": "owner:operator",
            "actor_id": "operator",
            "chat_id": "session-1",
            "thread_id": None,
        },
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda *_args, **_kwargs: {"message_id": "reboot-progress-1"},
    )
    accepted = manager.submit(request)
    operation_id = accepted["record"]["id"]
    projection = manager.operation(
        operation_id, owner_id="owner:operator", agent_id="zelda"
    )
    assert projection["presentation_ack"]["required"] is False
    assert await asyncio.wait_for(manager.hot_restart(kernel._restart_request), 1)
    record = manager.receipts.get(operation_id)
    assert record["start_delivery"]["status"] == "sent"
    assert record["presentation_ack"]["status"] == "not_required"
    request_path = (
        tmp_path
        / "state"
        / "instance"
        / "kernel-requests"
        / f"{operation_id}.json"
    )
    assert request_path.exists()
    assert manager.acknowledge_start_presentation(
        operation_id,
        owner_id="owner:operator",
        agent_id="zelda",
        sequence=1,
        message_id="reboot-progress-1",
    ) == {"acknowledged": False, "reason": "not_required"}
    assert manager.receipts.get(operation_id)["phase"] == "shared_replacement_requested"

@pytest.mark.asyncio
async def test_workbench_max_waits_for_its_control_request_to_exit_before_handoff(
    tmp_path,
    monkeypatch,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request.update(
        mode="max",
        origin={
            "surface": "workbench",
            "owner_id": "owner:operator",
            "actor_id": "operator",
            "chat_id": "session-1",
            "thread_id": None,
        },
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda *_args, **_kwargs: {"message_id": "reboot-progress-1"},
    )
    kernel._handoff_requests = 1
    kernel._handoff_requests_idle = asyncio.Event()
    accepted = manager.submit(request)
    operation_id = accepted["record"]["id"]
    request_path = (
        tmp_path
        / "state"
        / "instance"
        / "kernel-requests"
        / f"{operation_id}.json"
    )

    task = asyncio.create_task(manager.hot_restart(kernel._restart_request))
    for _ in range(20):
        if manager.receipts.get(operation_id)["phase"] == "shared_replacement_requested":
            break
        await asyncio.sleep(0)
    assert manager.receipts.get(operation_id)["phase"] == "shared_replacement_requested"
    assert not request_path.exists()

    kernel._handoff_requests = 0
    kernel._handoff_requests_idle.set()
    assert await asyncio.wait_for(task, 1)
    assert request_path.exists()


@pytest.mark.asyncio
async def test_legacy_pending_presentation_does_not_block_shared_handoff(
    tmp_path,
    monkeypatch,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request.update(
        mode="max",
        origin={
            "surface": "workbench",
            "owner_id": "owner:operator",
            "actor_id": "operator",
            "chat_id": "session-1",
            "thread_id": None,
        },
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda *_args, **_kwargs: {"message_id": "reboot-progress-1"},
    )
    accepted = manager.submit(request)
    manager.receipts.update(
        accepted["record"]["id"],
        presentation_ack={
            "status": "pending", "expected_sequence": 1, "sequence": None,
            "message_id": None, "confirmed_at": None,
        },
    )
    assert await asyncio.wait_for(manager.hot_restart(kernel._restart_request), 1)
    record = manager.receipts.get(accepted["record"]["id"])
    assert record["phase"] == "shared_replacement_requested"
    assert record["reason"] == ""
    assert record["presentation_ack"]["status"] == "pending"
    assert manager._operation_projection(record)["presentation_ack"]["required"] is False
    assert (
        tmp_path / "state" / "instance" / "kernel-requests" / f"{record['id']}.json"
    ).exists()
    # A late observation must not move lifecycle progress backwards.
    assert manager.acknowledge_start_presentation(
        record["id"], owner_id="owner:operator", agent_id="zelda", sequence=1,
        message_id="reboot-progress-1",
    )["acknowledged"] is True
    assert manager.receipts.get(record["id"])["phase"] == "shared_replacement_requested"


def test_workbench_max_presentation_ack_is_owner_agent_operation_and_sequence_scoped(
    tmp_path,
):
    _kernel, manager, request = _notice_manager(tmp_path)
    request.update(
        mode="max",
        origin={
            "surface": "workbench",
            "owner_id": "owner:operator",
            "actor_id": "operator",
            "chat_id": "session-1",
            "thread_id": None,
        },
    )
    accepted = manager.submit(request)
    operation_id = accepted["record"]["id"]

    # Legacy pending observations remain authenticated and idempotent.
    manager.receipts.update(
        operation_id,
        presentation_ack={
            "status": "pending", "expected_sequence": 1, "sequence": None,
            "message_id": None, "confirmed_at": None,
        },
    )

    assert manager.acknowledge_start_presentation(
        operation_id,
        owner_id="another-owner",
        agent_id="zelda",
        sequence=1,
    ) == {"acknowledged": False, "reason": "not_found"}
    assert manager.acknowledge_start_presentation(
        operation_id,
        owner_id="owner:operator",
        agent_id="sunny",
        sequence=1,
    ) == {"acknowledged": False, "reason": "not_found"}
    assert manager.acknowledge_start_presentation(
        operation_id,
        owner_id="owner:operator",
        agent_id="zelda",
        sequence=2,
    ) == {"acknowledged": False, "reason": "sequence_mismatch"}
    assert manager.receipts.get(operation_id)["presentation_ack"]["status"] == "pending"
    first = manager.acknowledge_start_presentation(
        operation_id,
        owner_id="owner:operator",
        agent_id="zelda",
        sequence=1,
    )
    repeated = manager.acknowledge_start_presentation(
        operation_id,
        owner_id="owner:operator",
        agent_id="zelda",
        sequence=1,
    )
    assert first["acknowledged"] is True and first["duplicate"] is False
    assert repeated["acknowledged"] is True and repeated["duplicate"] is True


def test_schema_four_receipt_remains_readable_without_inventing_presentation_ack(
    tmp_path,
):
    receipts = RebootReceipts(tmp_path)
    record = receipts.create(
        source="zelda",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="min",
        origin={"surface": "workbench", "owner_id": "owner:operator"},
    )
    path = tmp_path / "state" / "instance" / "reboot-receipts.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["schema"] = 4
    payload["records"][0].pop("presentation_ack")
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = RebootReceipts(tmp_path).get(record["id"])

    assert loaded["presentation_ack"] == {
        "status": "not_required",
        "expected_sequence": None,
        "sequence": None,
        "message_id": None,
        "confirmed_at": None,
    }


@pytest.mark.asyncio
async def test_workbench_min_does_not_wait_for_presentation_ack_or_gate_api(
    tmp_path,
    monkeypatch,
):
    kernel, manager, request = _notice_manager(tmp_path)
    kernel.api_gateway = SimpleNamespace(_accepting_requests=True)
    request["origin"] = {
        "surface": "workbench",
        "owner_id": "owner:operator",
        "actor_id": "operator",
        "chat_id": "session-1",
        "thread_id": None,
    }
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda *_args, **_kwargs: {"message_id": "reboot-progress-1"},
    )
    kernel.queue_generation("a", names=("zelda",))
    accepted = manager.submit(request)

    assert await manager.hot_restart(kernel._restart_request)
    record = manager.receipts.get(accepted["record"]["id"])
    assert record["presentation_ack"]["status"] == "not_required"
    assert kernel.api_gateway._accepting_requests is True


@pytest.mark.asyncio
async def test_reboot_operation_projection_is_monotonic_and_incremental(
    tmp_path,
    monkeypatch,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request["origin"] = {
        "surface": "workbench",
        "owner_id": "owner:operator",
        "actor_id": "operator",
        "chat_id": "session-1",
        "thread_id": None,
    }
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda *_args, **_kwargs: {"message_id": "progress-1"},
    )
    kernel.queue_generation("a", names=("zelda",))
    accepted = manager.submit(request)
    operation_id = accepted["record"]["id"]

    initial = manager.operation(
        operation_id, owner_id="owner:operator", agent_id="zelda"
    )
    assert initial["status"] == "accepted"
    assert initial["terminal"] is False
    assert initial["latest_sequence"] == 1

    assert await manager.hot_restart(kernel._restart_request)
    completed = manager.operation(
        operation_id, owner_id="owner:operator", agent_id="zelda"
    )
    assert completed["status"] == "completed"
    assert completed["terminal"] is True
    assert completed["progress"][-1]["phase"] == "finished"
    assert next(
        event for event in completed["progress"] if event["phase"] == "start_visible"
    )["message_id"] == "progress-1"

    delta = manager.operation(
        operation_id,
        owner_id="owner:operator",
        agent_id="zelda",
        after_sequence=3,
    )
    assert delta["latest_sequence"] == completed["latest_sequence"]
    assert all(event["sequence"] > 3 for event in delta["progress"])
    assert manager.operation(
        operation_id, owner_id="another-owner", agent_id="zelda"
    ) is None
    assert manager.operation(
        operation_id, owner_id="owner:operator", agent_id="sunny"
    ) is None


@pytest.mark.asyncio
async def test_failed_restore_is_reported_as_unavailable_not_restored(
    tmp_path, monkeypatch
):
    kernel, manager, request = _notice_manager(tmp_path)
    notices = []
    mirrored = []

    async def send(_kernel, **kwargs):
        notices.append(kwargs["render_text"]("zelda", "Zelda"))
        return {"sent": True, "sender": "zelda", "message_id": len(notices)}

    monkeypatch.setattr("orchestrator.reboot_manager.send_runtime_notice", send)
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda _kernel, **kwargs: mirrored.append(kwargs),
    )
    kernel.queue_generation("a", names=("zelda",), activation_error_for="zelda")
    kernel._runtime_map()["zelda"].client.resume_error = RuntimeError("cannot resume")
    manager.submit(request)
    assert not await manager.hot_restart(kernel._restart_request)
    await manager.send_pending()
    record = manager.receipts.records()[-1]
    assert record["status"] == "failed" and record["restored"] is False
    assert record["online"] == {"zelda": False}
    assert "尚未在线" in notices[-1]
    assert "已恢复原状态" not in notices[-1]
    assert mirrored[-1]["agent_id"] == "zelda"
    assert mirrored[-1]["text"] == notices[-1]
    assert mirrored[-1]["idempotency_key"].endswith(":final")


@pytest.mark.asyncio
async def test_receipt_delivery_survives_origin_worker_loss_and_does_not_repeat_reboot(
    tmp_path, monkeypatch
):
    from orchestrator.reboot_receipts import RebootReceipts

    kernel, manager, request = _notice_manager(tmp_path)
    kernel._runtime_map()["zelda"].metadata["display_name"] = "显示<&>名称"
    calls = []

    async def send(_kernel, **kwargs):
        record = RebootReceipts(tmp_path).records()[-1]
        calls.append(
            (
                record["status"],
                kwargs["render_text"]("sunny", "备用<&>名称"),
                kwargs["chat_id"],
                kwargs["thread_id"],
            )
        )
        return {
            "sent": record["status"] == "running",
            "sender": "sunny",
            "message_id": 1,
        }

    monkeypatch.setattr("orchestrator.reboot_manager.send_runtime_notice", send)
    kernel.queue_generation("a", names=("zelda",))
    manager.submit(request)
    assert await manager.hot_restart(kernel._restart_request)
    await manager.send_pending()
    assert calls[-1][0] == "succeeded"  # persisted before sending
    assert "备用&lt;&amp;&gt;名称" in calls[-1][1]
    assert calls[-1][1].startswith("✅ 热重启成功")
    assert "备用&lt;&amp;&gt;名称" in calls[-1][1] and calls[-1][2:] == (42, 7)
    assert manager.receipts.records()[-1]["delivery"]["status"] == "pending"
    old_events = list(kernel.events)
    kernel.runtimes.clear()
    recovered = RebootManager(kernel, None)
    recovered.receipts.recover()

    async def recovered_send(_kernel, **kwargs):
        text = kwargs["render_text"]("sunny", "备用<&>名称")
        assert "补发" not in text and "热重启成功" in text
        return {"sent": True, "sender": "sunny", "message_id": 2}

    monkeypatch.setattr(
        "orchestrator.reboot_manager.send_runtime_notice", recovered_send
    )
    await recovered.send_pending(now=10**12)
    await recovered.send_pending(now=10**12)
    assert kernel.events == old_events
    final = RebootReceipts(tmp_path).records()[-1]
    assert final["status"] == "succeeded" and final["delivery"]["status"] == "sent"
    assert final["delivery"]["attempts"] == 2


@pytest.mark.parametrize(
    ("restart", "expected"),
    [
        ({"mode": "min", "agent_name": "zelda"}, ("zelda",)),
        ({"mode": "number", "agent_number": 3}, ("offline",)),
        ({"mode": "same", "agent_name": "zelda"}, ("zelda",)),
        ({"mode": "max"}, ("zelda", "sunny")),
    ],
)
def test_restart_scope_is_explicit_and_immutable(restart, expected):
    kernel = SimpleNamespace(
        runtimes=[SimpleNamespace(name="zelda"), SimpleNamespace(name="sunny")],
        configured_agent_names=lambda: ["zelda", "sunny", "offline"],
    )

    assert _resolve_restart_targets(kernel, restart) == expected


@pytest.mark.parametrize(
    "restart",
    [
        {"mode": "min"},
        {"mode": "same"},
        {"mode": "number", "agent_number": 0},
        {"mode": "number", "agent_number": 4},
        {"mode": "number", "agent_number": "2"},
        {"mode": "number", "agent_number": True},
        {"mode": "unexpected", "agent_name": "zelda"},
    ],
)
def test_invalid_restart_scope_never_falls_back_to_all_agents(restart):
    kernel = SimpleNamespace(
        runtimes=[SimpleNamespace(name="zelda"), SimpleNamespace(name="sunny")],
        configured_agent_names=lambda: ["zelda", "sunny", "offline"],
    )

    with pytest.raises(ValueError):
        _resolve_restart_targets(kernel, restart)


@pytest.mark.asyncio
async def test_candidate_rejection_does_not_gate_or_touch_active_workers(capsys):
    kernel = _Kernel(names=("zelda",))
    old = kernel.runtimes[0]
    kernel.function_workers.qualify_error = RuntimeError("isolated import failed")
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    assert result is False
    assert kernel.runtimes == [old]
    assert old._cutover is False
    assert old.client.process.is_alive()
    assert all("quiesce" not in event for event in kernel.events)
    assert "active Workers were not touched" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_uncommitted_function_source_has_actionable_reboot_notice(tmp_path):
    kernel = _Kernel(names=("zelda",))
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.function_workers.qualify_error = UncommittedFunctionSourceError(
        "Function generation manifest contains files that are not committed: "
        "remote/api/server.py"
    )
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    assert result is False
    record = manager.receipts.records()[-1]
    assert record["reason"] == "source_update_incomplete"
    english = render_notice(record, locale="en")
    chinese = render_notice(record, locale="zh-CN")
    assert "software update incomplete" in english
    assert "程序更新尚未完成" in chinese
    assert "启动检查未通过" not in chinese


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["min", "same"])
async def test_targeted_reboot_switches_only_selected_worker_in_multi_agent_core(mode):
    kernel = _Kernel()
    core_identity = id(kernel)
    fingerprint_identity = id(kernel.runtime_fingerprint)
    core_service_identities = (
        id(kernel.workbench_api),
        id(kernel.api_gateway),
        id(kernel.scheduler),
        id(kernel.background_job_manager),
    )
    old_zelda = kernel._runtime_map()["zelda"].client
    old_sunny = kernel._runtime_map()["sunny"].client
    candidates = kernel.queue_generation("a", names=("zelda",))
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart({"mode": mode, "agent_name": "zelda"})

    handles = kernel._runtime_map()
    assert result is True
    assert handles["zelda"].client is candidates["zelda"]
    assert handles["sunny"].client is old_sunny
    assert old_zelda.shutdown_calls == 1
    assert old_sunny.shutdown_calls == 0
    assert all("sunny" not in event for event in kernel.events if "worker." in event)
    assert id(kernel) == core_identity
    assert id(kernel.runtime_fingerprint) == fingerprint_identity
    assert (
        id(kernel.workbench_api),
        id(kernel.api_gateway),
        id(kernel.scheduler),
        id(kernel.background_job_manager),
    ) == core_service_identities


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["min", "same", "max"])
async def test_reboot_admission_queues_only_selected_routes(tmp_path, mode):
    kernel, manager, request = _notice_manager(tmp_path)
    kernel.api_gateway = SimpleNamespace(_accepting_requests=True)
    request["mode"] = mode
    handles = kernel._runtime_map()
    old = {name: handle.client for name, handle in handles.items()}

    assert manager.submit(request)["accepted"]
    # Admission is durable but non-disruptive.  Route fencing happens only
    # after the start notice has been made readable by the origin frontend.
    assert not handles["zelda"]._cutover
    assert not handles["sunny"]._cutover
    assert kernel.api_gateway._accepting_requests

    for name in ("zelda", "sunny"):
        await handles[name]._route("runtime.probe")
        assert f"{name}:{old[name].pid}:runtime.probe" in kernel.events
    kernel.events.clear()

    selected = ("zelda", "sunny") if mode == "max" else ("zelda",)
    for name in selected:
        handles[name].fence_for_reboot(reject_new=mode == "max")
    if mode == "max":
        kernel.api_gateway._accepting_requests = False

    blocked = None
    if mode == "max":
        with pytest.raises(FunctionWorkerDisconnected, match="rebooting"):
            await handles["zelda"]._route("runtime.probe")
    else:
        blocked = asyncio.create_task(handles["zelda"]._route("runtime.probe"))
        await asyncio.sleep(0)
        assert not blocked.done()
    assert "zelda:101:runtime.probe" not in kernel.events

    if mode == "max":
        with pytest.raises(FunctionWorkerDisconnected, match="rebooting"):
            await handles["sunny"]._route("runtime.probe")
        assert "sunny:102:runtime.probe" not in kernel.events
        await manager._release_reboot_fences({"targets": ["sunny"]})
        await handles["sunny"]._route("runtime.probe")
    else:
        await handles["sunny"]._route("runtime.probe")
        assert "sunny:102:runtime.probe" in kernel.events

    await handles["zelda"].begin_cutover()
    replacement = _Client("zelda", 201, _Generation("a"), kernel.events)
    await handles["zelda"].commit_cutover(
        replacement, _metadata("zelda", 201, replacement.generation, telegram=True)
    )
    if blocked is not None:
        await blocked
    else:
        await handles["zelda"]._route("runtime.probe")
    assert "zelda:201:runtime.probe" in kernel.events
    assert "zelda:101:runtime.probe" not in kernel.events
    assert handles["sunny"].client is old["sunny"]


@pytest.mark.asyncio
async def test_old_worker_drain_failure_discards_candidate_and_reopens_route():
    kernel = _Kernel(names=("zelda",))
    old = kernel.runtimes[0]
    candidates = kernel.queue_generation(
        "a",
        names=("zelda",),
        quiesce_error_for="zelda",
    )
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    assert result is False
    assert old.client is not candidates["zelda"]
    assert old.client.process.is_alive()
    assert old._cutover is False
    assert old._offline_error is None
    assert candidates["zelda"].shutdown_calls == 1
    record = manager.receipts.records()[-1]
    assert record["reason"] == "drain_failed"
    assert record["restored"] is True
    assert record["lifecycle_state"] == "rolled_back"


@pytest.mark.asyncio
async def test_source_change_after_drain_resumes_previous_worker():
    kernel = _Kernel(names=("zelda",))
    old = kernel.runtimes[0]
    candidates = kernel.queue_generation(
        "a",
        names=("zelda",),
        verify_error=RuntimeError("source changed after probe"),
    )
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    assert result is False
    assert old.client.process.is_alive()
    assert old._cutover is False
    assert any(event.endswith("worker.resume") for event in kernel.events)
    assert candidates["zelda"].shutdown_calls == 1


@pytest.mark.asyncio
async def test_candidate_local_ready_commits_while_telegram_reconnects():
    kernel = _Kernel(names=("zelda",))
    old_client = kernel.runtimes[0].client
    candidates = kernel.queue_generation(
        "a", names=("zelda",), telegram_for={"zelda": False},
    )
    manager = RebootManager(kernel, None)

    assert await manager.hot_restart({"mode": "min", "agent_name": "zelda"})
    assert kernel.runtimes[0].client is candidates["zelda"]
    assert not kernel.runtimes[0].telegram_connected
    assert candidates["zelda"].metadata["worker_accepting"]
    assert not any(event.endswith("worker.resume") for event in kernel.events)
    assert old_client.shutdown_calls == 1
    assert candidates["zelda"].shutdown_calls == 0


@pytest.mark.asyncio
async def test_explicit_group_activation_failure_upgrades_every_healthy_route():
    kernel = _Kernel()
    old = {name: handle.client for name, handle in kernel._runtime_map().items()}
    candidates = kernel.queue_generation("b", activation_error_for="sunny")
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart(
        {"mode": "group", "targets": ["zelda", "sunny"]}
    )

    # One Agent's local activation failure must not cancel the healthy targets.
    assert result is True
    current = {name: handle.client for name, handle in kernel._runtime_map().items()}
    assert current["zelda"] is candidates["zelda"]
    assert current["sunny"] is old["sunny"]
    assert old["sunny"].process.is_alive()
    assert candidates["sunny"].shutdown_calls == 1
    assert candidates["zelda"].shutdown_calls == 0
    assert old["zelda"].shutdown_calls == 1
    assert sum(event.endswith("worker.resume") for event in kernel.events) == 1
    record = manager.receipts.records()[-1]
    assert record["outcome"] == "succeeded_with_warning"
    assert "targets_kept" in record["warnings"]
    assert record["kept"] == {"sunny": "activate: RuntimeError: activation failed"}
    assert record["generations"] == {"zelda": candidates["zelda"].generation_id}


@pytest.mark.asyncio
async def test_one_agent_drain_failure_leaves_only_that_agent_behind():
    kernel = _Kernel(names=("zelda", "sunny"))
    old = {name: handle.client for name, handle in kernel._runtime_map().items()}
    candidates = kernel.queue_generation("d", quiesce_error_for="sunny")
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart(
        {"mode": "group", "targets": ["zelda", "sunny"]}
    )

    # A single undrainable Worker no longer aborts the healthy target.
    assert result is True
    current = {name: handle.client for name, handle in kernel._runtime_map().items()}
    assert current["zelda"] is candidates["zelda"]
    assert current["sunny"] is old["sunny"]
    assert old["sunny"].process.is_alive()
    assert candidates["sunny"].shutdown_calls == 1
    assert candidates["zelda"].shutdown_calls == 0
    record = manager.receipts.records()[-1]
    assert record["kept"] == {"sunny": "drain: TimeoutError: old Worker still busy"}
    assert set(record["generations"]) == {"zelda"}
    assert record["outcome"] == "succeeded_with_warning"
    assert "targets_kept" in record["warnings"]


@pytest.mark.asyncio
async def test_one_candidate_that_will_not_start_keeps_the_rest_upgrading(monkeypatch):
    kernel = _Kernel(names=("zelda", "sunny"))
    old = {name: handle.client for name, handle in kernel._runtime_map().items()}
    candidates = kernel.queue_generation("p")
    original = kernel.function_workers.prepare_worker

    async def prepare_worker(name, generation):
        if name == "sunny":
            raise RuntimeError("candidate worker would not start")
        return await original(name, generation)

    monkeypatch.setattr(kernel.function_workers, "prepare_worker", prepare_worker)
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart(
        {"mode": "group", "targets": ["zelda", "sunny"]}
    )

    assert result is True
    current = {name: handle.client for name, handle in kernel._runtime_map().items()}
    assert current["zelda"] is candidates["zelda"]
    assert current["sunny"] is old["sunny"]
    assert old["sunny"].process.is_alive()
    record = manager.receipts.records()[-1]
    assert record["kept"] == {
        "sunny": "prepare: RuntimeError: candidate worker would not start"
    }


@pytest.mark.asyncio
async def test_a_scope_with_no_startable_candidate_is_still_rejected(monkeypatch):
    kernel = _Kernel(names=("zelda", "sunny"))
    old = {name: handle.client for name, handle in kernel._runtime_map().items()}
    candidates = kernel.queue_generation("q")

    async def prepare_worker(name, generation):
        raise RuntimeError("candidate worker would not start")

    monkeypatch.setattr(kernel.function_workers, "prepare_worker", prepare_worker)
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart(
        {"mode": "group", "targets": ["zelda", "sunny"]}
    )

    assert result is False
    assert {
        name: handle.client for name, handle in kernel._runtime_map().items()
    } == old
    assert all(client.process.is_alive() for client in old.values())
    assert all(client.shutdown_calls == 0 for client in candidates.values())
    record = manager.receipts.records()[-1]
    assert record["status"] == "rejected"
    assert record["lifecycle_state"] == "candidate_rejected"
    assert set(record["kept"]) == {"zelda", "sunny"}


@pytest.mark.asyncio
async def test_explicit_group_success_commits_every_route_and_then_retires_old_workers():
    kernel = _Kernel()
    old = {name: handle.client for name, handle in kernel._runtime_map().items()}
    candidates = kernel.queue_generation("c")
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart(
        {"mode": "group", "targets": ["zelda", "sunny"]}
    )

    assert result is True
    assert {
        name: handle.client for name, handle in kernel._runtime_map().items()
    } == candidates
    assert all(client.shutdown_calls == 1 for client in old.values())
    assert all(client.shutdown_calls == 0 for client in candidates.values())
    assert kernel.events.index("commit") < min(
        kernel.events.index(f"{name}:{client.pid}:shutdown")
        for name, client in old.items()
    )


@pytest.mark.asyncio
async def test_max_reboot_submits_one_shared_function_replacement(tmp_path):
    kernel = _Kernel()
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart({"mode": "max", "agent_name": "zelda"})

    assert result is True
    record = manager.receipts.records()[-1]
    assert record["status"] == "running"
    assert record["phase"] == "shared_replacement_requested"
    assert record["shared_replacement"]["request_id"] == record["id"]
    request = json.loads(
        (
            tmp_path / "state" / "instance" / "kernel-requests" / f"{record['id']}.json"
        ).read_text(encoding="utf-8")
    )
    assert request == {"id": record["id"]}
    assert all(not handle._cutover for handle in kernel.runtimes)
    assert await kernel.runtimes[0]._run_job_now(
        {"id": "heartbeat-1"}, kind="heartbeat"
    ) == (True, "heartbeat-ok")
    assert kernel.events == [
        "zelda:101:worker.metadata",
        "sunny:102:worker.metadata",
        "zelda:101:runtime.run_job_now",
    ]


@pytest.mark.asyncio
async def test_max_reboot_rejects_busy_worker_before_shared_handoff(tmp_path):
    kernel = _Kernel()
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel._runtime_map()["sunny"].client.metadata["is_generating"] = True
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart({"mode": "max", "agent_name": "zelda"})

    assert result is False
    record = manager.receipts.records()[-1]
    assert (record["status"], record["reason"]) == ("rejected", "target_busy")
    assert record["busy_targets"] == ["sunny"]
    assert manager._operation_projection(record)["blocking_targets"] == [
        {"agent_id": "sunny", "display_name": "sunny"}
    ]
    assert not any(handle._cutover for handle in kernel.runtimes)
    assert not (
        tmp_path / "state" / "instance" / "kernel-requests" / f"{record['id']}.json"
    ).exists()
    assert kernel.events == [
        "zelda:101:worker.metadata",
        "sunny:102:worker.metadata",
    ]
    assert "Busy Agents: sunny." in render_notice(record, locale="en")
    assert "正在处理任务的智能体：sunny。" in render_notice(record, locale="zh-CN")


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_available,recover", [(True, False), (False, True), (False, False)])
async def test_successor_reconciles_shared_function_without_touching_remote(
    tmp_path,
    monkeypatch,
    remote_available,
    recover,
):
    old_kernel = _Kernel()
    old_kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    old_manager = RebootManager(old_kernel, None)
    assert await old_manager.hot_restart({"mode": "max"})
    pending = old_manager.receipts.records()[-1]

    generation = _Generation("a")
    new_kernel = _Kernel()
    new_kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    new_kernel._shared_replacement_continuity = True
    new_kernel.shared_generation_id = generation.manifest.generation_id
    new_kernel.startup_status = {"services_ready": True, "failed_agents": 0,
                                 "ready": remote_available, "degraded": not remote_available,
                                 "remote": {"enabled": True, "available": remote_available}}
    new_kernel.function_release_adoption = {
        "status": "fallback",
        "reason_code": "source_uncommitted",
    }
    new_kernel.runtimes = []
    for index, name in enumerate(("zelda", "sunny"), start=1):
        client = _Client(name, 200 + index, generation, new_kernel.events)
        new_kernel.runtimes.append(
            AgentRuntimeHandle(
                new_kernel,
                client,
                _metadata(name, client.pid, generation, telegram=True),
            )
        )

    state_dir = tmp_path / "state" / "instance"
    (state_dir / "kernel-requests" / f"{pending['id']}.json").unlink()
    (state_dir / f"replacement-{pending['id']}.json").write_text(
        json.dumps(
            {"ok": True, "generation_id": generation.manifest.generation_id}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.os.getpid",
        lambda: int(pending["shared_replacement"]["old_shared_pid"]) + 1,
    )

    successor = RebootManager(new_kernel, None)
    successor.receipts.recover()
    await successor.reconcile_shared_replacements(now=pending["shared_replacement"]["requested_at"] + 1)

    record = successor.receipts.get(pending["id"])
    if not remote_available:
        assert record["outcome"] == "succeeded_with_warning"
        assert "connectors_unavailable" in record["warnings"]
    assert record["status"] == "succeeded"
    assert record["shared_replacement"]["status"] == "committed"
    assert record["shared_replacement"]["adoption"] == new_kernel.function_release_adoption
    # Wording is presentation, not contract: the restart succeeded, and the
    # uncommitted/legacy source is surfaced as a warning in both locales.
    assert "⚠️" in render_notice(record, locale="en")
    assert "⚠️" in render_notice(record, locale="zh-CN")
    assert "remote" not in record["shared_replacement"]
    assert all(record["online"].values())
    assert {item["old_pid"] for item in record["workers"].values()} == {101, 102}
    assert {item["new_pid"] for item in record["workers"].values()} == {201, 202}


@pytest.mark.asyncio
async def test_cold_start_does_not_confirm_interrupted_shared_replacement(tmp_path):
    old_kernel = _Kernel()
    old_kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    old_manager = RebootManager(old_kernel, None)
    assert await old_manager.hot_restart({"mode": "max"})
    pending = old_manager.receipts.records()[-1]

    generation = _Generation("a")
    cold_kernel = _Kernel()
    cold_kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    cold_kernel._shared_replacement_continuity = False
    cold_kernel.shared_generation_id = generation.manifest.generation_id
    cold_kernel.runtimes = []
    for index, name in enumerate(("zelda", "sunny"), start=1):
        client = _Client(name, 200 + index, generation, cold_kernel.events)
        cold_kernel.runtimes.append(
            AgentRuntimeHandle(
                cold_kernel,
                client,
                _metadata(name, client.pid, generation, telegram=True),
            )
        )

    state_dir = tmp_path / "state" / "instance"
    (state_dir / "kernel-requests" / f"{pending['id']}.json").unlink()
    (state_dir / f"replacement-{pending['id']}.json").write_text(
        json.dumps(
            {"ok": True, "generation_id": generation.manifest.generation_id}
        ),
        encoding="utf-8",
    )

    cold = RebootManager(cold_kernel, None)
    cold.receipts.recover()
    await cold.reconcile_shared_replacements()

    record = cold.receipts.get(pending["id"])
    assert record["status"] == "unconfirmed"
    assert record["outcome"] == "failed"
    assert record["observation_confidence"] == "unconfirmed"
    assert record["committed"] is False
    assert record["reason"] == "interrupted"
    assert record["shared_replacement"]["status"] == "unconfirmed"


@pytest.mark.asyncio
async def test_successor_promotes_completed_legacy_broad_reboot_after_core_commit(
    tmp_path,
    monkeypatch,
):
    shared_generation = _Generation("a")
    worker_generation = _Generation("b")
    shared_generation_id = shared_generation.manifest.generation_id
    worker_generation_id = worker_generation.manifest.generation_id
    legacy = RebootReceipts(tmp_path)
    record = legacy.create(
        source="zelda",
        targets=["zelda", "sunny"],
        display_names={"zelda": "Zelda", "sunny": "Sunny"},
        mode="max",
    )
    legacy_workers = {
        "zelda": {
            "old_pid": 101,
            "new_pid": 151,
            "generation_id": worker_generation_id,
            "online": True,
        },
        "sunny": {
            "old_pid": 102,
            "new_pid": 152,
            "generation_id": worker_generation_id,
            "online": True,
        },
    }
    legacy.update(
        record["id"],
        status="succeeded",
        phase="finished",
        lifecycle_state="online",
        committed=True,
        online={"zelda": True, "sunny": True},
        workers=legacy_workers,
        generations={
            "zelda": worker_generation_id,
            "sunny": worker_generation_id,
        },
    )
    store_path = tmp_path / "state" / "instance" / "reboot-receipts.json"
    store = json.loads(store_path.read_text(encoding="utf-8"))
    store["schema"] = 2
    store["records"][0].pop("shared_replacement")
    store_path.write_text(json.dumps(store), encoding="utf-8")

    state_dir = tmp_path / "state" / "instance"
    marker_dir = state_dir / "legacy-reboot-handoffs"
    marker_dir.mkdir()
    marker_dir.joinpath(f"{record['id']}.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "operation_id": record["id"],
                "requested_at": 1000.0,
                "old_shared_pid": 41,
                "old_shared_generation_id": "sha256:" + "0" * 64,
                "expected_generation_id": worker_generation_id,
                "leader_agent": "sunny",
                "worker_pid": 152,
            }
        ),
        encoding="utf-8",
    )
    state_dir.joinpath(f"replacement-{record['id']}.json").write_text(
        json.dumps({"ok": True, "generation_id": shared_generation_id}),
        encoding="utf-8",
    )

    new_kernel = _Kernel()
    new_kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    new_kernel.shared_generation_id = shared_generation_id
    new_kernel.startup_status = {"ready": True, "degraded": False}
    new_kernel.runtimes = []
    for index, name in enumerate(("zelda", "sunny"), start=1):
        client = _Client(name, 200 + index, shared_generation, new_kernel.events)
        new_kernel.runtimes.append(
            AgentRuntimeHandle(
                new_kernel,
                client,
                _metadata(name, client.pid, shared_generation, telegram=True),
            )
        )
    monkeypatch.setattr("orchestrator.reboot_manager.os.getpid", lambda: 42)

    successor = RebootManager(new_kernel, None)
    successor.receipts.recover()
    await successor.reconcile_shared_replacements(now=1001.0)

    promoted = successor.receipts.get(record["id"])
    assert promoted["status"] == "succeeded"
    assert promoted["shared_replacement"]["status"] == "committed"
    assert {item["old_pid"] for item in promoted["workers"].values()} == {151, 152}
    assert {item["new_pid"] for item in promoted["workers"].values()} == {201, 202}
    assert set(promoted["generations"].values()) == {shared_generation_id}
    assert promoted["shared_replacement"]["generation_id"] == shared_generation_id
    assert not marker_dir.joinpath(f"{record['id']}.json").exists()


def test_legacy_broad_receipt_is_not_promoted_before_core_commit(
    tmp_path,
    monkeypatch,
):
    generation_id = "sha256:" + "a" * 64
    legacy = RebootReceipts(tmp_path)
    record = legacy.create(
        source="sunny",
        targets=["sunny"],
        display_names={"sunny": "Sunny"},
        mode="same",
    )
    legacy.update(
        record["id"],
        status="succeeded",
        phase="finished",
        committed=True,
        online={"sunny": True},
        workers={
            "sunny": {
                "old_pid": 101,
                "new_pid": 151,
                "generation_id": generation_id,
                "online": True,
            }
        },
        generations={"sunny": generation_id},
    )
    store_path = tmp_path / "state" / "instance" / "reboot-receipts.json"
    store = json.loads(store_path.read_text(encoding="utf-8"))
    store["schema"] = 2
    store["records"][0].pop("shared_replacement")
    store_path.write_text(json.dumps(store), encoding="utf-8")
    marker_dir = tmp_path / "state" / "instance" / "legacy-reboot-handoffs"
    marker_dir.mkdir()
    marker = marker_dir / f"{record['id']}.json"
    marker.write_text(
        json.dumps(
            {
                "schema": 1,
                "operation_id": record["id"],
                "requested_at": 1000.0,
                "old_shared_pid": 41,
                "old_shared_generation_id": "sha256:" + "0" * 64,
                "expected_generation_id": generation_id,
                "leader_agent": "sunny",
                "worker_pid": 151,
            }
        ),
        encoding="utf-8",
    )
    kernel = _Kernel(names=("sunny",))
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.shared_generation_id = generation_id
    monkeypatch.setattr("orchestrator.reboot_manager.os.getpid", lambda: 42)

    manager = RebootManager(kernel, None)
    manager.receipts.recover()
    manager._promote_legacy_shared_replacements(tmp_path / "state" / "instance")

    unchanged = json.loads(store_path.read_text(encoding="utf-8"))
    assert unchanged["schema"] == 2
    assert unchanged["records"][0]["status"] == "succeeded"
    assert "shared_replacement" not in unchanged["records"][0]
    assert marker.exists()


@pytest.mark.asyncio
async def test_failed_shared_replacement_reopens_all_agent_routes(tmp_path):
    kernel, manager, _request = _notice_manager(tmp_path)
    kernel.api_gateway = SimpleNamespace(_accepting_requests=True)
    accepted = manager.submit({"mode": "max", "agent_name": "zelda"})
    assert accepted["accepted"]
    assert all(not handle._cutover for handle in kernel.runtimes)
    assert await manager.hot_restart(kernel._restart_request)
    # PAO only publishes the prepared handoff request.  The old Functions and
    # every route remain available until Core owns the final cutover window.
    assert all(not handle._cutover for handle in kernel.runtimes)
    assert kernel.api_gateway._accepting_requests
    record = manager.receipts.get(accepted["record"]["id"])
    state_dir = tmp_path / "state" / "instance"
    (state_dir / "kernel-requests" / f"{record['id']}.json").unlink()
    (state_dir / f"replacement-{record['id']}.json").write_text(
        json.dumps({"ok": False, "generation_id": ""}), encoding="utf-8"
    )

    await manager.reconcile_shared_replacements()

    assert manager.receipts.get(record["id"])["status"] == "failed"
    assert all(not handle._cutover for handle in kernel.runtimes)
    assert kernel.api_gateway._accepting_requests


@pytest.mark.asyncio
async def test_repeated_targeted_reboot_keeps_core_identity_and_advances_generation():
    kernel = _Kernel(names=("zelda",))
    core_identity = id(kernel)
    fingerprint_identity = id(kernel.runtime_fingerprint)
    first = kernel.queue_generation("d", names=("zelda",))["zelda"]
    second = kernel.queue_generation("e", names=("zelda",))["zelda"]
    manager = RebootManager(kernel, None)

    assert await manager.hot_restart({"mode": "min", "agent_name": "zelda"})
    assert kernel.runtimes[0].client is first
    assert await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    assert kernel.runtimes[0].client is second
    assert first.shutdown_calls == 1
    assert id(kernel) == core_identity
    assert id(kernel.runtime_fingerprint) == fingerprint_identity


@pytest.mark.asyncio
async def test_route_gate_timeout_discards_candidate_and_releases_route(
    tmp_path, monkeypatch
):
    kernel, manager, request = _notice_manager(tmp_path)
    handle = kernel.runtimes[0]
    handle._route_inflight = 1
    candidates = kernel.queue_generation("a", names=("zelda",))
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_DRAIN_TIMEOUT_SECONDS", 0.01
    )
    manager.submit(request)
    assert not await asyncio.wait_for(manager.hot_restart(kernel._restart_request), 1)
    assert not handle._cutover and handle.client.process.is_alive()
    assert candidates["zelda"].shutdown_calls == 1
    assert manager.receipts.records()[-1]["restored"] is True
    assert manager.receipts.records()[-1]["reason"] == "route_busy"


@pytest.mark.asyncio
async def test_target_becoming_busy_during_prepare_discards_candidate_before_fence():
    kernel = _Kernel(names=("zelda",))
    handle = kernel.runtimes[0]
    old = handle.client
    candidate = kernel.queue_generation("a", names=("zelda",))["zelda"]
    original_call = old.call
    metadata_reads = 0

    async def observe_activity(method, params=None, **kwargs):
        nonlocal metadata_reads
        result = await original_call(method, params, **kwargs)
        if method == "worker.metadata":
            metadata_reads += 1
            if metadata_reads == 2:
                return {**result, "queue_depth": 1}
        return result

    old.call = observe_activity
    manager = RebootManager(kernel, None)

    assert not await manager.hot_restart({"mode": "min", "agent_name": "zelda"})

    record = manager.receipts.records()[-1]
    assert metadata_reads == 2
    assert record["outcome"] == "rejected"
    assert record["reason"] == "target_became_busy"
    assert manager._operation_projection(record)["blocking_targets"] == [
        {"agent_id": "zelda", "display_name": "zelda"}
    ]
    assert candidate.shutdown_calls == 1
    assert handle.client is old and old.process.is_alive()
    assert handle._cutover is False


@pytest.mark.asyncio
async def test_pending_capacity_recovery_and_bounded_delivery_never_rerun(
    tmp_path, monkeypatch
):
    from orchestrator import reboot_receipts

    monkeypatch.setattr(reboot_receipts, "MAX_RECORDS", 2)
    kernel, manager, request = _notice_manager(tmp_path)
    for key in ("one", "two"):
        assert manager.submit({**request, "request_key": key})["accepted"]
        kernel._restart_request = None  # simulate loss before execution
        await manager._release_reboot_fences({"targets": ["zelda"]})
    assert manager.submit({**request, "request_key": "three"}) == {
        "accepted": False,
        "reason": "storage",
    }
    assert len(manager.receipts.records()) == 2 and not kernel.events
    recovered = RebootManager(kernel, None)
    recovered.receipts.recover()
    recovered_records = recovered.receipts.records()
    assert all(r["outcome"] == "failed" for r in recovered_records)
    assert all(
        r["observation_confidence"] == "unconfirmed" for r in recovered_records
    )
    attempts = []

    async def failed_send(_kernel, **kwargs):
        attempts.append(kwargs["chat_id"])
        return {"sent": False, "retry_after": 30}

    monkeypatch.setattr("orchestrator.reboot_manager.send_runtime_notice", failed_send)
    for now in (
        10**12,
        10**12 + 1,
        10**12 + 100,
        10**12 + 200,
        10**12 + 300,
        10**12 + 400,
    ):
        await recovered.send_pending(now=now)
    assert len(attempts) == 8
    records = recovered.receipts.records()
    assert all(
        r["status"] == "unconfirmed" and r["delivery"]["status"] == "exhausted"
        for r in records
    )
    assert not kernel.events
    assert recovered.submit({**request, "request_key": "three"})["accepted"]
    assert [r["request_key"] for r in recovered.receipts.records()] == ["two", "three"]


@pytest.mark.asyncio
@pytest.mark.parametrize("notice_failure", ["exception", "stalled"])
async def test_start_notice_transport_is_optional_and_bounded(
    tmp_path, monkeypatch, notice_failure
):
    kernel, manager, request = _notice_manager(tmp_path)
    request.update(mode="max", origin={"surface": "workbench", "owner_id": "owner:operator"})
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_START_NOTICE_TIMEOUT_SECONDS", 0.01,
        raising=False,
    )
    cancelled = asyncio.Event()

    async def broken_notice(_record, *, starting=False):
        assert starting
        if notice_failure == "exception":
            raise OSError("frontend unavailable")
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(manager, "_deliver", broken_notice)
    admitted = manager.submit(request)
    assert await asyncio.wait_for(manager.hot_restart(kernel._restart_request), 0.3)
    record = manager.receipts.get(admitted["record"]["id"])
    assert record["phase"] == "shared_replacement_requested"
    assert record["start_delivery"]["status"] == "exhausted"
    assert record["start_delivery"]["attempts"] == 1
    assert record["reason"] == ""
    if notice_failure == "stalled":
        assert cancelled.is_set()


@pytest.mark.asyncio
async def test_terminal_notice_backlog_does_not_hold_reboot_execution(tmp_path, monkeypatch):
    kernel, manager, request = _notice_manager(tmp_path)
    request["origin"] = {"surface": "workbench", "owner_id": "owner:operator"}
    kernel.queue_generation("a", names=("zelda",))
    monkeypatch.setattr(
        "orchestrator.reboot_manager.runtime_session.record_kernel_presentation_notice",
        lambda *_args, **_kwargs: {"message_id": "start-1"},
    )
    delivery_entered = asyncio.Event()

    async def blocked_outbox(**_kwargs):
        delivery_entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(manager, "send_pending", blocked_outbox)
    admitted = manager.submit(request)
    assert await asyncio.wait_for(manager.hot_restart(kernel._restart_request), 0.3)
    record = RebootReceipts(tmp_path).get(admitted["record"]["id"])
    assert record["status"] == "succeeded"
    assert record["delivery"]["status"] == "pending"
    assert not delivery_entered.is_set()


def test_terminal_pending_notices_cannot_exhaust_operation_capacity(tmp_path, monkeypatch):
    from orchestrator import reboot_receipts

    monkeypatch.setattr(reboot_receipts, "MAX_RECORDS", 2)
    kernel, manager, request = _notice_manager(tmp_path)
    old_records = []
    for key in ("completed-one", "completed-two"):
        record = manager.receipts.create(
            source="zelda", targets=["zelda"], display_names={"zelda": "Zelda"},
            mode="min", origin=request["origin"], request_key=key,
        )
        old_records.append(manager.receipts.update(record["id"], status="succeeded", committed=True))
    assert all(r["delivery"]["status"] == "pending" for r in old_records)
    admitted = manager.submit({**request, "request_key": "next-reboot"})
    assert admitted["accepted"]
    saved = RebootReceipts(tmp_path).records()
    assert [r["request_key"] for r in saved] == ["completed-two", "next-reboot"]
    assert saved[0]["status"] == "succeeded"
    assert saved[0]["delivery"]["status"] == "pending"
    assert manager.submit({**request, "request_key": "completed-two"})["duplicate"]
    assert not kernel.events


@pytest.mark.asyncio
async def test_corrupt_receipts_disable_reboot_without_breaking_service_start(tmp_path):
    kernel, manager, request = _notice_manager(tmp_path)
    path = manager.receipts.path
    path.parent.mkdir(parents=True)
    path.write_text('{"schema": 1, "records": [null]}')
    manager.start_delivery()
    assert manager.delivery_task is None
    assert manager.submit(request) == {"accepted": False, "reason": "storage"}
    assert kernel._restart_request is None and not kernel.shutdown_event.is_set()
    assert not kernel.events and kernel.runtimes[0].client.process.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False])
async def test_post_commit_health_decides_receipt_without_false_rollback(
    tmp_path, ready
):
    kernel, manager, request = _notice_manager(tmp_path)
    old = kernel.runtimes[0].client
    candidate = kernel.queue_generation("a", names=("zelda",))["zelda"]

    async def post_commit():
        candidate.metadata["backend_ready"] = ready
        raise RuntimeError("diagnostic publication failed")

    kernel.function_workers.broadcast_topology = post_commit
    manager.submit(request)
    assert await manager.hot_restart(kernel._restart_request)
    record = manager.receipts.records()[-1]
    assert record["status"] == ("succeeded" if ready else "unconfirmed")
    assert record["lifecycle_state"] == ("online" if ready else "unconfirmed")
    assert record["outcome"] == ("succeeded" if ready else "failed")
    assert record["observation_confidence"] == "confirmed"
    # A background diagnostic publication cannot change the durable terminal.
    assert record["warnings"] == []
    task = kernel.function_workers._topology_task
    assert task is not None and not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if not ready:
        assert record["workers"]["zelda"]["failed_checks"] == [
            "backend_not_ready"
        ]
    assert record["committed"] and record["online"] == {"zelda": ready}
    assert kernel.runtimes[0].client is candidate and candidate.process.is_alive()
    assert not old.process.is_alive()


@pytest.mark.asyncio
async def test_committed_group_with_one_unready_worker_reports_partial_truth():
    kernel = _Kernel()
    kernel.queue_generation("a")
    activate = kernel.function_workers.activate_new_worker

    async def activate_with_one_unready(client):
        metadata = await activate(client)
        if client.agent_name == "sunny":
            client.metadata["backend_ready"] = False
            metadata["backend_ready"] = False
        return metadata

    kernel.function_workers.activate_new_worker = activate_with_one_unready
    manager = RebootManager(kernel, None)

    assert await manager.hot_restart(
        {"mode": "group", "targets": ["zelda", "sunny"]}
    )

    record = manager.receipts.records()[-1]
    assert record["outcome"] == "partial"
    assert record["observation_confidence"] == "confirmed"
    assert record["online"] == {"zelda": True, "sunny": False}
    assert record["workers"]["zelda"]["state"] == "online_new"
    assert record["workers"]["sunny"]["state"] == "unavailable"
    assert record["workers"]["sunny"]["failed_checks"] == [
        "backend_not_ready"
    ]


@pytest.mark.asyncio
async def test_post_commit_receipt_disk_error_never_leaks_old_worker_or_claims_rollback(
    tmp_path, monkeypatch
):
    kernel, manager, request = _notice_manager(tmp_path)
    old = kernel.runtimes[0].client
    candidate = kernel.queue_generation("a", names=("zelda",))["zelda"]
    from orchestrator.reboot_receipts import write_record

    def persist(path, payload):
        if payload["records"][-1].get("committed"):
            raise OSError("disk unavailable")
        write_record(path, payload)

    monkeypatch.setattr("orchestrator.reboot_receipts.write_record", persist)
    manager.submit(request)
    assert await manager.hot_restart(kernel._restart_request)
    assert kernel.runtimes[0].client is candidate and not old.process.is_alive()
    assert manager.latest(**request["origin"])["status"] == "unconfirmed"
    assert manager.receipts.records()[-1]["delivery"]["status"] != "sent"
    assert manager.submit({**request, "request_key": "two"})["reason"] == "storage"


@pytest.mark.asyncio
async def test_commands_callbacks_and_rpc_acknowledge_real_transaction_and_scoped_status(
    tmp_path,
):
    from orchestrator import runtime_reboot, ui_language
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.function_worker_host import WorkerKernelFacade
    from orchestrator.function_worker_protocol import FunctionWorkerProtocolError

    kernel, manager, _request = _notice_manager(tmp_path)
    active = kernel.runtimes[0].client
    supervisor = SimpleNamespace(kernel=kernel)

    async def rpc(method, params):
        return await FunctionWorkerSupervisor.handle_worker_request(
            supervisor, active, method, params
        )

    facade = object.__new__(WorkerKernelFacade)
    facade.peer = SimpleNamespace(request=rpc)
    messages = []

    async def reply(_update, text, **kwargs):
        messages.append((text, kwargs))

    runtime = SimpleNamespace(
        name="zelda",
        orchestrator=facade,
        global_config=SimpleNamespace(project_root=tmp_path, ui_language="zh-CN"),
        _is_authorized_user=lambda value: value == 42,
        _reply_text=reply,
    )
    update = SimpleNamespace(
        update_id=123,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=42),
        effective_message=SimpleNamespace(message_thread_id=7),
    )
    ui_language.set_preferred_locale(runtime, "zh-CN", update)
    with ui_language.language_scope(runtime, update):
        await FlexibleAgentRuntime.cmd_reboot(
            runtime, update, SimpleNamespace(args=["min"])
        )
    assert not messages  # acceptance is not a premature success notification
    record = manager.receipts.records()[-1]
    assert record["locale"] == "zh-CN" and record["origin"]["thread_id"] == 7
    assert record["targets"] == ["zelda"] and record["status"] == "accepted"
    kernel.queue_generation("a", names=("zelda",))
    assert await manager.hot_restart(kernel._restart_request)
    active = kernel._runtime_map()["sunny"].client  # status through another Agent
    runtime.name = "sunny"
    with ui_language.language_scope(runtime, update):
        await runtime_reboot.command(runtime, update, SimpleNamespace(args=["status"]))
    assert messages[-1][0].count("✅") == 1 and messages[-1][1]["parse_mode"] == "HTML"
    assert await facade.reboot_status(actor_id=99, chat_id=42, thread_id=7) is None
    assert await facade.reboot_status(actor_id=42, chat_id=42, thread_id=8) is None
    active = kernel._runtime_map()["zelda"].client
    old = active
    kernel._runtime_map()["zelda"]._client = kernel._runtime_map()["sunny"].client
    with pytest.raises(FunctionWorkerProtocolError, match="inactive"):
        await rpc("core.reboot.submit", {"mode": "min"})
    kernel._runtime_map()["zelda"]._client = old


@pytest.mark.asyncio
async def test_real_command_path_carries_delay_and_cancel_to_the_manager(tmp_path):
    from orchestrator import runtime_reboot, ui_language
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.function_worker_host import WorkerKernelFacade
    from orchestrator.function_worker_supervisor import FunctionWorkerSupervisor

    kernel, manager, _request = _notice_manager(tmp_path)
    active = kernel.runtimes[0].client
    supervisor = SimpleNamespace(kernel=kernel)

    async def rpc(method, params):
        return await FunctionWorkerSupervisor.handle_worker_request(
            supervisor, active, method, params
        )

    facade = object.__new__(WorkerKernelFacade)
    facade.peer = SimpleNamespace(request=rpc)
    replies = []

    async def reply(_update, text, **_kwargs):
        replies.append(text)

    runtime = SimpleNamespace(
        name="zelda",
        orchestrator=facade,
        global_config=SimpleNamespace(project_root=tmp_path, ui_language="zh-CN"),
        _is_authorized_user=lambda value: value == 42,
        _reply_text=reply,
    )
    update = SimpleNamespace(
        update_id=321,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=42),
        effective_message=SimpleNamespace(message_thread_id=7),
    )
    ui_language.set_preferred_locale(runtime, "zh-CN", update)
    with ui_language.language_scope(runtime, update):
        await FlexibleAgentRuntime.cmd_reboot(
            runtime, update, SimpleNamespace(args=["min", "delay"])
        )
        # The Worker RPC must carry the modifier: no immediate cutover.
        waiting = manager.receipts.records()[-1]
        assert waiting["phase"] == "waiting_idle"
        assert waiting["wait_limits"]["delay_seconds"] == 1800.0
        assert manager.active_operation == waiting["id"]
        assert kernel._restart_request is None
        assert not kernel.shutdown_event.is_set()

        await runtime_reboot.command(
            runtime, update, SimpleNamespace(args=["cancel"])
        )
        await asyncio.sleep(0)
    record = manager.receipts.get(waiting["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "delay_cancelled"
    assert manager.active_operation is None
    assert kernel._restart_request is None
    assert not kernel.shutdown_event.is_set()
    assert len(replies) == 2  # queued notice, then the cancel confirmation


def test_reboot_notices_use_names_for_one_target_and_counts_for_many():
    from orchestrator.reboot_ui import render_notice

    single = {
        "source_agent": "zelda",
        "mode": "same",
        "targets": ["zelda"],
        "display_names": {"zelda": "Zelda"},
        "status": "succeeded",
        "lifecycle_state": "online",
        "locale": "en",
    }
    assert render_notice(single, starting=True) == (
        "🔄 Starting hot reboot. This usually completes within 10 seconds."
    )
    assert "Zelda" in render_notice(single)
    assert render_notice(single, locale="zh-CN") == "✅ Zelda热重启成功，耗时0秒。"

    many = {
        **single,
        "mode": "max",
        "targets": [f"agent-{index}" for index in range(20)],
        "display_names": {f"agent-{index}": f"Agent {index}" for index in range(20)},
    }
    starting = render_notice(many, starting=True)
    completed = render_notice(many)
    assert starting == "🔄 Starting hot reboot. This usually completes within 1 minute."
    assert "20 agents online" in completed
    assert "The Remote follows this reboot on its own" in completed
    assert "/version" in completed
    assert "/reboot status" not in starting

    partial = {
        **many,
        "status": "unconfirmed",
        "lifecycle_state": "committed",
        "outcome": "partial",
        "observation_confidence": "confirmed",
        "online": {name: index < 18 for index, name in enumerate(many["targets"])},
        "workers": {
            name: {
                "state": "online_new" if index < 18 else "unavailable",
                "failed_checks": [] if index < 18 else ["backend_not_ready"],
            }
            for index, name in enumerate(many["targets"])
        },
    }
    warning = render_notice(partial)
    assert "18/20" in warning and "Agent 18" in warning and "Agent 0" not in warning
    assert "backend is not ready" in warning

    partial_unconfirmed = {
        **partial,
        "observation_confidence": "unconfirmed",
        "online": {
            name: index < 19 for index, name in enumerate(many["targets"])
        },
        "workers": {
            name: {
                "state": "online_new" if index < 19 else "unconfirmed",
                "failed_checks": [] if index < 19 else ["status_read_failed"],
            }
            for index, name in enumerate(many["targets"])
        },
    }
    uncertain = render_notice(partial_unconfirmed)
    assert "result is not fully confirmed" in uncertain
    assert "19/20" in uncertain and "Agent 19" in uncertain
    assert "status could not be read" in uncertain
    assert "unavailable: Agent 19" not in uncertain

    succeeded_with_warning = {
        **single,
        "outcome": "succeeded_with_warning",
        "observation_confidence": "confirmed",
        "warnings": ["topology_publish_failed"],
    }
    warning_text = render_notice(succeeded_with_warning)
    assert "hot reboot succeeded" in warning_text.lower()
    assert "topology update was not published" in warning_text
    assert "background cleanup is still finishing" not in warning_text


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_reboot_menu_status_escapes_target_in_every_runtime_locale(locale):
    from orchestrator import ui_language
    from orchestrator.reboot_ui import render_menu_status

    record = {
        "source_agent": "zelda",
        "mode": "min",
        "targets": ["zelda"],
        "display_names": {"zelda": "<Zelda & Co>"},
        "status": "succeeded",
        "lifecycle_state": "online",
        "locale": locale,
        "created_at": 1_759_457_700.0,
        "finished_at": 1_759_457_712.5,
        "duration_seconds": 12.5,
        "online": {"zelda": True},
        "delivery": {"status": "sent"},
    }

    text = render_menu_status(record, locale=locale)

    assert ui_language.tr("reboot.menu.previous", locale=locale) in text
    assert "&lt;Zelda &amp; Co&gt;" in text
    assert "<Zelda & Co>" not in text


@pytest.mark.asyncio
async def test_shared_frontend_acceptance_relies_on_start_and_final_notices():
    from orchestrator import runtime_reboot

    class Orchestrator:
        async def request_reboot(self, **_request):
            return {"accepted": True, "record": {"id": "operation-1"}}

    replies = []

    async def reply(_update, text, **_kwargs):
        replies.append(text)

    runtime = SimpleNamespace(
        name="zelda",
        orchestrator=Orchestrator(),
        global_config=SimpleNamespace(ui_language="en"),
        _reply_text=reply,
    )
    update = SimpleNamespace(
        update_id=321,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=42),
        effective_message=SimpleNamespace(message_thread_id=None),
        callback_query=None,
        _hashi_session_surface="workbench",
    )
    result = await runtime_reboot.submit(runtime, update, mode="max")
    assert result["accepted"]
    assert replies == []


@pytest.mark.asyncio
async def test_group_button_reboots_one_exact_set_with_one_receipt(tmp_path):
    from orchestrator import runtime_groups

    kernel, manager, _request = _notice_manager(tmp_path)
    kernel.configured_agent_names = lambda: ["zelda", "sunny"]

    async def submit(**request):
        return manager.submit(request)

    replies = []

    async def edit(text, **_kwargs):
        replies.append(text)

    async def answer():
        pass

    update = SimpleNamespace(
        update_id=222,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=42),
        callback_query=SimpleNamespace(
            id="button-1",
            data="group:reboot:team",
            from_user=SimpleNamespace(id=42),
            answer=answer,
            edit_message_text=edit,
        ),
    )
    runtime = SimpleNamespace(
        name="initiator",
        _is_authorized_user=lambda _id: True,
        agent_directory=SimpleNamespace(
            resolve_group=lambda *args, **kwargs: ["zelda", "sunny"]
        ),
        orchestrator=SimpleNamespace(request_reboot=submit),
        global_config=SimpleNamespace(project_root=tmp_path),
    )
    await runtime_groups.callback_group(runtime, update, None)
    await runtime_groups.callback_group(
        runtime, update, None
    )  # duplicate button delivery
    assert len(manager.receipts.records()) == 1
    assert kernel._restart_request["targets"] == ["zelda", "sunny"]
    kernel.queue_generation("a")
    assert await manager.hot_restart(kernel._restart_request)
    assert kernel.function_workers.prepared == ["zelda", "sunny"]
    assert manager.receipts.records()[-1]["status"] == "succeeded"
    assert len(replies) == 1  # duplicate shows status, never enqueues again


@pytest.mark.asyncio
async def test_receipt_watcher_start_does_not_misclassify_newly_accepted_request(
    tmp_path,
):
    kernel, manager, request = _notice_manager(tmp_path)
    assert manager.submit(request)["accepted"]
    manager.start_delivery()
    try:
        assert manager.receipts.records()[-1]["status"] == "accepted"
        kernel.queue_generation("a", names=("zelda",))
        assert await manager.hot_restart(kernel._restart_request)
    finally:
        await manager.stop_delivery()


@pytest.mark.asyncio
async def test_cancelled_candidate_preparation_cleans_candidates_without_touching_active_workers(
    tmp_path,
):
    kernel, manager, request = _notice_manager(tmp_path)
    request.update(mode="group", targets=["zelda", "sunny"])
    candidates = kernel.queue_generation("a")
    pending = asyncio.Event()

    async def prepare(name, _generation):
        if name == "sunny":
            pending.set()
            await asyncio.Event().wait()
        return candidates[name]

    kernel.function_workers.prepare_worker = prepare
    manager.submit(request)
    operation = asyncio.create_task(manager.hot_restart(kernel._restart_request))
    await asyncio.wait_for(pending.wait(), 1)
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert candidates["zelda"].shutdown_calls == 1
    assert all(
        handle.client.process.is_alive() and not handle._cutover
        for handle in kernel.runtimes
    )
    assert manager.receipts.records()[-1]["status"] == "unconfirmed"


@pytest.mark.asyncio
async def test_delivery_receipt_write_failure_cannot_send_unbounded_duplicates(
    tmp_path, monkeypatch
):
    from orchestrator.reboot_receipts import write_record

    kernel, manager, request = _notice_manager(tmp_path)
    manager.submit(request)
    record = manager.receipts.records()[-1]
    manager.receipts.update(record["id"], status="unconfirmed")
    sent = []

    async def send(_kernel, **_kwargs):
        sent.append(True)
        return {"sent": True, "sender": "zelda", "message_id": len(sent)}

    def persist(path, payload):
        if payload["records"][-1]["delivery"]["status"] == "sent":
            raise OSError("lost disk write after Telegram accepted message")
        write_record(path, payload)

    monkeypatch.setattr("orchestrator.reboot_manager.send_runtime_notice", send)
    monkeypatch.setattr("orchestrator.reboot_receipts.write_record", persist)
    for i in range(6):
        try:
            await manager.send_pending(now=10**12 + i * 1000)
        except OSError:
            pass
    assert len(sent) == 4
    assert manager.receipts.records()[-1]["delivery"]["status"] == "exhausted"
    assert not kernel.events


@pytest.mark.asyncio
async def test_other_frontend_destination_is_never_reinterpreted_as_telegram_chat(
    tmp_path, monkeypatch
):
    from orchestrator.runtime_reboot import origin_from_update

    kernel, manager, request = _notice_manager(tmp_path)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=12345),
        _hashi_session_surface="whatsapp",
    )
    origin = origin_from_update(None, update)
    request["origin"] = origin
    admitted = manager.submit(request)
    assert admitted["accepted"]
    assert admitted["record"]["delivery"]["status"] == "not_requested"
    sends = []

    async def forbidden_send(*args, **kwargs):
        sends.append(kwargs)
        return {"sent": False}

    monkeypatch.setattr(
        "orchestrator.reboot_manager.send_runtime_notice", forbidden_send
    )
    kernel.queue_generation("a", names=("zelda",))
    assert await manager.hot_restart(kernel._restart_request)
    assert not sends
    assert manager.latest(**origin)["status"] == "succeeded"
    assert manager.latest(actor_id="42", chat_id=12345) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("activity", [{"is_generating": True}, {"queue_depth": 2}])
async def test_busy_target_rejected_before_preparation_then_idle_retry(tmp_path, activity):
    kernel = _Kernel()
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.queue_generation("a", names=("zelda",))
    handle = kernel._runtime_map()["zelda"]
    old = handle.client
    # Cached proxy metadata remains idle; the live RPC must decide.
    old.metadata.update(activity)
    manager = RebootManager(kernel, None)
    request = {"mode": "min", "agent_name": "zelda"}
    assert not await manager.hot_restart(request)
    record = manager.receipts.records()[-1]
    assert (record["status"], record["reason"]) == ("rejected", "target_busy")
    assert handle.client is old and old.process.alive
    assert all(old.metadata[key] == value for key, value in activity.items())
    assert not any("worker.quiesce" in event or "shutdown" in event for event in kernel.events)
    assert len(kernel.function_workers.rounds) == 1
    old.metadata.update(is_generating=False, queue_depth=0)
    assert await manager.hot_restart(request)
    assert handle.client is not old
    assert manager.receipts.records()[-1]["status"] == "succeeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [None, {"is_generating": False}, {"is_generating": False, "queue_depth": -1}, TimeoutError("metadata timeout"), ConnectionError("worker disconnected")])
async def test_unreadable_activity_retains_worker_and_actionable_receipt(tmp_path, state):
    from orchestrator.reboot_ui import render_status
    kernel = _Kernel(names=("zelda",))
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    old = kernel.runtimes[0].client
    async def metadata(*args, **kwargs):
        if isinstance(state, Exception):
            raise state
        return state
    old.call = metadata
    manager = RebootManager(kernel, None)
    assert not await manager.hot_restart({"mode": "min", "agent_name": "zelda"})
    record = RebootManager(kernel, None).receipts.records()[-1]
    assert record["reason"] == "activity_unavailable"
    assert manager._operation_projection(record)["blocking_targets"] == [
        {"agent_id": "zelda", "display_name": "zelda"}
    ]
    assert old.process.alive and not kernel.events
    rendered = render_status(record, locale="en")
    assert "Agent activity is unavailable; retry later." in rendered
    assert "/reboot status" not in rendered
# HASHI-Fingerprint: hfp_a74a4a95ffee457da410f5e4af23a34c


@pytest.mark.asyncio
async def test_a_candidate_that_will_not_shut_down_never_closes_the_committed_route():
    kernel = _Kernel(names=("zelda", "sunny"))
    old = {name: handle.client for name, handle in kernel._runtime_map().items()}
    candidates = kernel.queue_generation("x", activation_error_for="sunny")

    async def stubborn_shutdown(*, force=True):
        candidates["sunny"].shutdown_calls += 1
        raise OSError("candidate process already gone")

    candidates["sunny"].shutdown = stubborn_shutdown
    manager = RebootManager(kernel, None)

    result = await manager.hot_restart(
        {"mode": "group", "targets": ["zelda", "sunny"]}
    )

    # The route exchange already committed zelda. A failed teardown of the
    # candidate that never activated must not roll that commit back.
    assert result is True
    current = {name: handle.client for name, handle in kernel._runtime_map().items()}
    assert current["zelda"] is candidates["zelda"]
    assert candidates["zelda"].shutdown_calls == 0
    assert candidates["zelda"].process.is_alive()
    assert old["zelda"].shutdown_calls == 1
    assert current["sunny"] is old["sunny"]
    assert old["sunny"].process.is_alive()
    record = manager.receipts.records()[-1]
    assert record["committed"] is True
    assert record["status"] == "succeeded"
    assert record["lifecycle_state"] == "online"
    assert record["outcome"] == "succeeded_with_warning"
    assert record["kept"] == {
        "sunny": "activate: RuntimeError: activation failed; "
        "cleanup: OSError: candidate process already gone"
    }
    assert "candidate_cleanup_failed" in record["warnings"]
    assert "targets_kept" in record["warnings"]
    # The receipt reports the route that is serving now, not a restored one.
    assert record["workers"]["zelda"]["state"] == "online_new"
    assert record["workers"]["zelda"]["online"] is True
    assert candidates["sunny"].shutdown_calls == 1


@pytest.mark.asyncio
async def test_cancelling_after_the_route_swap_keeps_the_committed_routes():
    kernel = _Kernel(names=("zelda", "sunny"))
    old = {name: handle.client for name, handle in kernel._runtime_map().items()}
    candidates = kernel.queue_generation("x", activation_error_for="sunny")
    cleanup_started = asyncio.Event()
    release = asyncio.Event()

    async def hanging_shutdown(*, force=True):
        candidates["sunny"].shutdown_calls += 1
        candidates["sunny"].process.alive = False
        cleanup_started.set()
        # A teardown that never returns is exactly what strands the reboot task.
        await release.wait()

    candidates["sunny"].shutdown = hanging_shutdown
    manager = RebootManager(kernel, None)
    task = asyncio.create_task(
        manager.hot_restart({"mode": "group", "targets": ["zelda", "sunny"]})
    )
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=5)
        # zelda's route was swapped to the new Worker before cleanup began.
        current = {
            name: handle.client for name, handle in kernel._runtime_map().items()
        }
        assert current["zelda"] is candidates["zelda"]
        task.cancel()
        # The interrupted teardown may hang (that is the defect under test), so
        # never await the reboot task unbounded here.
        done, _pending = await asyncio.wait({task}, timeout=5)
        if task in done:
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

    # The cancellation cannot reach the Worker that already owns a route.
    current = {name: handle.client for name, handle in kernel._runtime_map().items()}
    assert current["zelda"] is candidates["zelda"]
    assert candidates["zelda"].shutdown_calls == 0
    assert candidates["zelda"].process.is_alive()
    assert old["zelda"].shutdown_calls == 1
    # The Agent whose candidate never activated still serves on its own Worker.
    assert current["sunny"] is old["sunny"]
    assert old["sunny"].process.is_alive()

    record = manager.receipts.records()[-1]
    assert record["committed"] is True
    assert record.get("restored") is not True
    assert record["status"] == "succeeded"
    assert record["lifecycle_state"] == "online"
    assert record["outcome"] == "succeeded_with_warning"
    assert "cutover_interrupted_after_commit" in record["warnings"]
    assert record["workers"]["zelda"]["online"] is True
    assert record["workers"]["zelda"]["state"] == "online_new"
    assert record["workers"]["zelda"]["new_pid"] == candidates["zelda"].pid


@pytest.mark.asyncio
async def test_a_committed_cancellation_still_publishes_the_served_generation():
    kernel = _Kernel(names=("zelda", "sunny"))
    candidates = kernel.queue_generation("x", activation_error_for="sunny")
    cleanup_started = asyncio.Event()
    release = asyncio.Event()

    async def hanging_shutdown(*, force=True):
        candidates["sunny"].shutdown_calls += 1
        candidates["sunny"].process.alive = False
        cleanup_started.set()
        await release.wait()

    candidates["sunny"].shutdown = hanging_shutdown

    served_generation = candidates["zelda"].generation.manifest.generation_id
    published: list[dict] = []

    def publish_generation_state():
        # The real supervisor persists the recovery snapshot with the generation
        # the routes serve; the test keeps that entry point and records it.
        kernel.function_generation = {"generation_id": served_generation}
        published.append(dict(kernel.function_generation))

    kernel.function_workers.publish_generation_state = publish_generation_state

    adoptions: list[tuple[list[str], bool]] = []

    async def activate_committed_connectors(
        agent_name=None, *, refresh_configuration=False
    ):
        adoptions.append((list(agent_name or []), refresh_configuration))

    kernel.function_workers.activate_committed_connectors = (
        activate_committed_connectors
    )

    manager = RebootManager(kernel, None)
    task = asyncio.create_task(
        manager.hot_restart({"mode": "group", "targets": ["zelda", "sunny"]})
    )
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=5)
        task.cancel()
        done, _pending = await asyncio.wait({task}, timeout=5)
        if task in done:
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

    # The cancellation landed after the route exchange, so the cutover is
    # committed: the recovery snapshot must carry the generation the routes
    # serve, otherwise the next crash recovery starts from a stale artifact.
    assert published == [{"generation_id": served_generation}]
    assert kernel.function_generation["generation_id"] == served_generation
    # The committed Worker also gets its connector hand-over exactly once.
    assert adoptions == [(["zelda"], True)]

    current = {name: handle.client for name, handle in kernel._runtime_map().items()}
    assert current["zelda"] is candidates["zelda"]
    assert candidates["zelda"].shutdown_calls == 0
    # The interrupted teardown was retried in the background; it never blocks.
    assert candidates["sunny"].shutdown_calls >= 1

    record = manager.receipts.records()[-1]
    assert record["committed"] is True
    assert record.get("restored") is not True
    assert record["status"] == "succeeded"
    assert record["generations"] == {"zelda": served_generation}
    assert "cutover_interrupted_after_commit" in record["warnings"]


@pytest.mark.asyncio
async def test_cancelling_inside_the_connector_hand_over_still_finishes_the_cutover():
    kernel = _Kernel(names=("zelda",))
    old = kernel.runtimes[0].client
    candidates = kernel.queue_generation("x", names=("zelda",))
    served_generation = candidates["zelda"].generation.manifest.generation_id

    hand_over_started = asyncio.Event()
    release = asyncio.Event()

    async def activate_committed_connectors(
        agent_name=None, *, refresh_configuration=False
    ):
        hand_over_started.set()
        # The hand-over is where a cancellation lands in this scenario.
        await release.wait()

    kernel.function_workers.activate_committed_connectors = (
        activate_committed_connectors
    )

    retired: list[str] = []

    async def retiring_shutdown(*, force=True):
        assert force is True
        old.shutdown_calls += 1
        old.process.alive = False
        retired.append(old.agent_name)

    old.shutdown = retiring_shutdown

    manager = RebootManager(kernel, None)
    task = asyncio.create_task(
        manager.hot_restart({"mode": "min", "agent_name": "zelda"})
    )
    try:
        await asyncio.wait_for(hand_over_started.wait(), timeout=5)
        current = {
            name: handle.client for name, handle in kernel._runtime_map().items()
        }
        assert current["zelda"] is candidates["zelda"]
        # The committed Worker is not retired while its hand-over is pending.
        assert retired == []
        task.cancel()
        done, _pending = await asyncio.wait({task}, timeout=5)
        assert task in done
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    # The committed tail owns the rest of the cutover. It runs on its own task
    # so the caller's cancellation cannot drop the hand-over or the retirement.
    tails = tuple(getattr(manager, "_committed_finish_tasks", ()))
    if tails:
        await asyncio.wait_for(
            asyncio.gather(*tails, return_exceptions=True), timeout=5
        )

    current = {name: handle.client for name, handle in kernel._runtime_map().items()}
    assert current["zelda"] is candidates["zelda"]
    assert candidates["zelda"].shutdown_calls == 0
    assert candidates["zelda"].process.is_alive()
    # The swapped-in Worker keeps its route and the old Worker goes to
    # retirement even though the caller was cancelled mid hand-over.
    assert retired == ["zelda"]
    assert old.process.alive is False

    record = manager.receipts.records()[-1]
    assert record["committed"] is True
    assert record.get("restored") is not True
    assert record["status"] == "succeeded"
    assert record["lifecycle_state"] == "online"
    assert "cutover_interrupted_after_commit" in record["warnings"]
    assert record["generations"] == {"zelda": served_generation}
    assert record["workers"]["zelda"]["online"] is True
    assert record["workers"]["zelda"]["state"] == "online_new"

def _release_after(seconds: float, event: asyncio.Event) -> None:
    """Finish the hand-over from the running loop, not from the test body."""

    asyncio.get_running_loop().call_later(seconds, event.set)


def _cutover_fixture(*, never_releases: bool = False):
    kernel = _Kernel(names=("zelda",))
    old = kernel.runtimes[0].client
    candidates = kernel.queue_generation("x", names=("zelda",))
    served_generation = candidates["zelda"].generation.manifest.generation_id

    hand_over_started = asyncio.Event()
    hand_over_done = asyncio.Event()
    release = asyncio.Event()
    never = asyncio.Event()

    async def activate_committed_connectors(
        agent_name=None, *, refresh_configuration=False
    ):
        hand_over_started.set()
        if never_releases:
            await never.wait()
        else:
            _release_after(0.2, release)
            await release.wait()
        hand_over_done.set()

    kernel.function_workers.activate_committed_connectors = (
        activate_committed_connectors
    )

    retired: list[str] = []

    async def retiring_shutdown(*, force=True):
        assert force is True
        old.shutdown_calls += 1
        old.process.alive = False
        retired.append(old.agent_name)

    old.shutdown = retiring_shutdown

    manager = RebootManager(kernel, None)
    host = RuntimeAppHost(None, {})
    host.app = SimpleNamespace(reboot_manager=manager)
    return SimpleNamespace(
        kernel=kernel,
        old=old,
        candidates=candidates,
        served_generation=served_generation,
        hand_over_started=hand_over_started,
        hand_over_done=hand_over_done,
        retired=retired,
        manager=manager,
        host=host,
    )


def test_the_functions_exit_path_settles_a_committed_cutover_before_the_loop_closes():
    fixture = _cutover_fixture()
    async def scenario():
        # The shared application task carries the reboot, exactly as serve does.
        fixture.host.task = asyncio.create_task(
            fixture.manager.hot_restart({"mode": "min", "agent_name": "zelda"})
        )
        await asyncio.wait_for(fixture.hand_over_started.wait(), timeout=5)
        current = {
            name: handle.client
            for name, handle in fixture.kernel._runtime_map().items()
        }
        assert current["zelda"] is fixture.candidates["zelda"]
        assert fixture.hand_over_done.is_set() is False
        assert fixture.retired == []
        fixture.host.task.cancel()
        await asyncio.gather(fixture.host.task, return_exceptions=True)
        # The exit path settles the tail while the loop, IPC and connectors are
        # still up: closing the loop here would otherwise cancel it midway.
        await fixture.host.stop()

    # asyncio.run closes the loop afterwards, exactly like the Functions host.
    asyncio.run(scenario())

    current = {
        name: handle.client for name, handle in fixture.kernel._runtime_map().items()
    }
    assert current["zelda"] is fixture.candidates["zelda"]
    assert fixture.candidates["zelda"].shutdown_calls == 0
    assert fixture.candidates["zelda"].process.is_alive()
    # The hand-over and the retirement happened before the loop closed.
    assert fixture.hand_over_done.is_set() is True
    assert fixture.retired == ["zelda"]
    assert fixture.old.process.alive is False
    assert fixture.host.committed_finish_settlement == {
        "pending": 0,
        "finished": 1,
        "timed_out": False,
    }

    record = fixture.manager.receipts.records()[-1]
    assert record["committed"] is True
    assert record.get("restored") is not True
    assert record["status"] == "succeeded"
    assert record["lifecycle_state"] == "online"
    assert "cutover_interrupted_after_commit" in record["warnings"]
    assert record["generations"] == {"zelda": fixture.served_generation}


@pytest.mark.asyncio
async def test_the_exit_path_gives_up_on_a_cutover_tail_that_never_finishes(
    monkeypatch,
):
    fixture = _cutover_fixture(never_releases=True)
    monkeypatch.setattr(
        reboot_manager_module,
        "COMMITTED_FINISH_DRAIN_TIMEOUT_SECONDS",
        0.2,
        raising=False,
    )
    task = asyncio.create_task(
        fixture.manager.hot_restart({"mode": "min", "agent_name": "zelda"})
    )
    try:
        await asyncio.wait_for(fixture.hand_over_started.wait(), timeout=5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        started = time.perf_counter()
        await asyncio.wait_for(fixture.host.stop(), timeout=5)
        elapsed = time.perf_counter() - started
        settled = fixture.host.committed_finish_settlement

        # The bound is honoured instead of hanging the shutdown forever.
        assert elapsed < 5
        assert settled["timed_out"] is True
        assert settled["pending"] == 1
        assert fixture.retired == []
        # The receipt keeps saying it could not be confirmed rather than
        # pretending the cutover finished.
        record = fixture.manager.receipts.records()[-1]
        assert record["status"] == "unconfirmed"
        assert record["reason"] == "interrupted"
    finally:
        for tail in tuple(getattr(fixture.manager, "_committed_finish_tasks", ())):
            tail.cancel()
        await asyncio.gather(
            *tuple(getattr(fixture.manager, "_committed_finish_tasks", ())),
            return_exceptions=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("with_committed_tail", [False, True])
async def test_core_stop_rpc_respects_one_functions_shutdown_budget(
    monkeypatch, with_committed_tail
):
    from multiprocessing import Pipe

    from orchestrator import runtime_app_host as host_module
    from orchestrator.kernel_process import ProcessClient

    # Keep the production proportions while testing the real request and reply.
    scale = 20
    monkeypatch.setattr(host_module, "FUNCTIONS_STOP_TIMEOUT_SECONDS", 40 / scale, raising=False)
    monkeypatch.setattr(reboot_manager_module, "COMMITTED_FINISH_DRAIN_TIMEOUT_SECONDS", 30 / scale)
    fixture = _cutover_fixture()
    shutdown_requested = asyncio.Event()
    application_closed = asyncio.Event()
    shutdown_calls = []
    stop_replies = []

    def request_shutdown(**kwargs):
        shutdown_calls.append(kwargs)
        shutdown_requested.set()

    async def application():
        await shutdown_requested.wait()
        await asyncio.sleep(28 / scale)
        application_closed.set()

    fixture.host.app.request_shutdown = request_shutdown
    fixture.host.task = asyncio.create_task(application())

    def use_host(peer, _bootstrap):
        fixture.host.peer = peer
        return fixture.host

    monkeypatch.setattr(host_module, "RuntimeAppHost", use_host)
    parent, child = Pipe()
    process = _Process(12345)
    process.join = lambda _timeout: setattr(process, "alive", False)
    process.close = lambda: None
    client = ProcessClient(process, parent)
    request = client.peer.request

    async def record_stop_reply(method, *, timeout):
        result = await request(method, timeout=timeout / scale)
        stop_replies.append((method, timeout, result, application_closed.is_set()))
        return result

    monkeypatch.setattr(client.peer, "request", record_stop_reply)
    if with_committed_tail:
        fixture.manager._own_committed_finish(asyncio.sleep(27 / scale))
    serving = asyncio.create_task(host_module.serve(child, {}))
    try:
        await client.close()
        await asyncio.wait_for(serving, timeout=5)
        assert stop_replies == [
            ("stop", 45, {"stopped": not with_committed_tail}, not with_committed_tail)
        ], "Core must receive the Functions reply before closing IPC"
        assert shutdown_calls == [{"reason": "shared-functions-stop", "source": "kernel"}]
        assert fixture.host.committed_finish_settlement == {
            "pending": 0,
            "finished": int(with_committed_tail),
            "timed_out": False,
        }
    finally:
        await client.peer.close()
        fixture.host.task.cancel()
        serving.cancel()
        await asyncio.gather(fixture.host.task, serving, return_exceptions=True)
