"""After /reboot max the supervised Remote must catch up to the adopted code.

The catch-up runs *after* the reboot's completion receipt is durable, so every
assertion here is about a receipt that has already finished plus a Remote that
is either left strictly alone or restarted exactly once.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.reboot_manager import RebootManager

from tests.test_reboot_manager import _Kernel

STALE = "1" * 40
ADOPTED = "2" * 40


def _manager(tmp_path):
    kernel = _Kernel(names=("zelda",))
    kernel.paths = SimpleNamespace(
        bridge_home=tmp_path, code_root=tmp_path / "code"
    )
    kernel.startup_status = {"ready": True, "services_ready": True}
    kernel.shared_generation_id = ""
    return RebootManager(kernel, None)


def _claim(tmp_path, *, pid: int, commit: str, port: int = 8775) -> Path:
    path = tmp_path / "state" / "remote_runtime_claim.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "instance_id": "HASHI8",
                "root": str(tmp_path),
                "code_root": str(tmp_path / "code"),
                "pid": pid,
                "port": port,
                "bind_host": "0.0.0.0",
                "supervised": True,
                "started_at": 1.0,
                "updated_at": 1.0,
                "provenance": {
                    "schema_version": 1,
                    "artifact_kind": "hashi-remote",
                    "commit": commit,
                    "build_id": "sha256:" + "0" * 64,
                    "verifiable": True,
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _stub_lifecycle(monkeypatch, *, enabled: bool = True, disabled=None):
    monkeypatch.setattr(
        "orchestrator.remote_lifecycle.load_settings",
        lambda root: SimpleNamespace(enabled=enabled, port=8775, use_tls=False),
    )
    monkeypatch.setattr(
        "orchestrator.remote_lifecycle.read_disabled_state",
        lambda root: disabled,
    )
    monkeypatch.setattr(
        "remote.runtime_identity.pid_is_alive", lambda pid: True
    )


def _stub_control(monkeypatch, *, result=None, claim_after=None, tmp_path=None):
    calls = []

    async def fake_control(root, *, action, code_root=None):
        calls.append({"root": str(root), "action": action, "code_root": str(code_root)})
        if claim_after is not None:
            _claim(tmp_path, **claim_after)
        return result if result is not None else {
            "ok": True,
            "action": "supervisor_restarted",
        }

    monkeypatch.setattr(
        "orchestrator.remote_lifecycle.control_remote_supervisor", fake_control
    )
    return calls


def _stub_health(
    monkeypatch,
    *,
    pid=None,
    commit=None,
    status="ready",
    present=True,
    only_port=None,
):
    """A Remote ``/health`` answer for the process a restart is verifying."""

    calls = []

    async def fake_fetch(host, port, *, use_tls=False):
        calls.append({"host": host, "port": port, "use_tls": use_tls})
        if not present or (only_port is not None and port != only_port):
            return None
        return {
            "ok": True,
            "status": status,
            "instance": {
                "instance_id": "HASHI8",
                "runtime_claim": {
                    "pid": pid,
                    "provenance": {"commit": commit},
                },
            },
        }

    monkeypatch.setattr(
        "orchestrator.remote_lifecycle.fetch_remote_health", fake_fetch
    )
    return calls


def _finish_with_catch_up(manager, record):
    """Finish a broad reboot the way reconcile does: promise rides the answer."""

    return manager._finish(
        record,
        "succeeded",
        remote_restart=manager._remote_restart_pending_marker(record),
    )


@pytest.mark.asyncio
async def test_stale_remote_is_restarted_once_against_the_adopted_commit(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    _stub_health(monkeypatch, pid=5353, commit=ADOPTED)

    outcome = await manager._restart_stale_remote({"id": "op-1"}, target_commit=ADOPTED)

    assert outcome["status"] == "restarted"
    assert outcome["verified"] is True
    assert outcome["old_pid"] == 4242
    assert outcome["new_pid"] == 5353
    assert outcome["running_commit"] == ADOPTED
    assert len(calls) == 1
    assert calls[0]["action"] == "restart"
    assert Path(calls[0]["root"]) == tmp_path
    assert Path(calls[0]["code_root"]) == tmp_path / "code"


def _fast_verify(monkeypatch):
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_VERIFY_SECONDS", 0.05
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_VERIFY_POLL_SECONDS", 0.01
    )


@pytest.mark.asyncio
async def test_a_live_process_on_the_adopted_commit_needs_a_ready_health_answer(
    tmp_path, monkeypatch
):
    """A claim file is written before the HTTP service serves."""

    _fast_verify(monkeypatch)
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    health_calls = _stub_health(monkeypatch, present=False)

    outcome = await manager._restart_stale_remote(
        {"id": "op-h1"}, target_commit=ADOPTED
    )

    assert outcome["status"] == "unconfirmed"
    assert outcome["reason"] == "remote_health_unconfirmed"
    assert outcome["verified"] is False
    assert outcome["new_pid"] == 5353
    assert outcome["health"]["reason"] == "health_unreachable"
    assert health_calls


@pytest.mark.asyncio
async def test_health_answered_by_another_process_never_verifies(
    tmp_path, monkeypatch
):
    _fast_verify(monkeypatch)
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    _stub_health(monkeypatch, pid=9999, commit=ADOPTED)

    outcome = await manager._restart_stale_remote(
        {"id": "op-h2"}, target_commit=ADOPTED
    )

    assert outcome["status"] == "unconfirmed"
    assert outcome["verified"] is False
    assert outcome["health"]["reason"] == "health_pid_mismatch"


@pytest.mark.asyncio
async def test_a_degraded_remote_health_is_not_verified(tmp_path, monkeypatch):
    _fast_verify(monkeypatch)
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    _stub_health(monkeypatch, pid=5353, commit=ADOPTED, status="degraded")

    outcome = await manager._restart_stale_remote(
        {"id": "op-h3"}, target_commit=ADOPTED
    )

    assert outcome["status"] == "unconfirmed"
    assert outcome["verified"] is False
    assert outcome["health"]["reason"] == "health_not_ready"


@pytest.mark.asyncio
async def test_health_is_probed_on_the_port_the_new_process_claims(
    tmp_path, monkeypatch
):
    """A taken configured port moves the Remote to a stable fallback port."""

    _fast_verify(monkeypatch)
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)  # configured port stays 8775
    _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED, "port": 8776},
        tmp_path=tmp_path,
    )
    health_calls = _stub_health(monkeypatch, pid=5353, commit=ADOPTED, only_port=8776)

    outcome = await manager._restart_stale_remote(
        {"id": "op-port-1"}, target_commit=ADOPTED
    )

    assert outcome["status"] == "restarted"
    assert outcome["verified"] is True
    assert outcome["health"]["port"] == 8776
    assert health_calls[0]["port"] == 8776


@pytest.mark.asyncio
async def test_health_falls_back_to_the_configured_port_without_a_claim_port(
    tmp_path, monkeypatch
):
    """Older claims carry no port; the configured port stays the fallback."""

    _fast_verify(monkeypatch)
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE, port=0)
    _stub_lifecycle(monkeypatch)
    _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED, "port": 0},
        tmp_path=tmp_path,
    )
    health_calls = _stub_health(monkeypatch, pid=5353, commit=ADOPTED, only_port=8775)

    outcome = await manager._restart_stale_remote(
        {"id": "op-port-2"}, target_commit=ADOPTED
    )

    assert outcome["status"] == "restarted"
    assert outcome["verified"] is True
    assert outcome["health"]["port"] == 8775
    assert {call["port"] for call in health_calls} == {8775}


@pytest.mark.asyncio
async def test_remote_already_on_the_adopted_commit_is_left_alone(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=ADOPTED)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(monkeypatch)

    outcome = await manager._restart_stale_remote({"id": "op-2"}, target_commit=ADOPTED)

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "remote_current"
    assert calls == []


@pytest.mark.asyncio
async def test_stopped_remote_is_never_started_by_a_reboot(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(monkeypatch)

    outcome = await manager._restart_stale_remote({"id": "op-3"}, target_commit=ADOPTED)

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "remote_not_running"
    assert calls == []


@pytest.mark.asyncio
async def test_operator_disabled_remote_is_not_restarted(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch, disabled={"disabled": True, "disabled_by": "barry"})
    calls = _stub_control(monkeypatch)

    outcome = await manager._restart_stale_remote({"id": "op-4"}, target_commit=ADOPTED)

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "remote_disabled_by_operator"
    assert calls == []


@pytest.mark.asyncio
async def test_unknown_target_commit_does_not_restart_on_a_guess(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(monkeypatch)

    outcome = await manager._restart_stale_remote({"id": "op-5"}, target_commit="")

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "target_commit_unknown"
    assert calls == []


@pytest.mark.asyncio
async def test_remote_that_comes_back_on_other_code_is_reported_as_failed(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": "3" * 40},
        tmp_path=tmp_path,
    )

    outcome = await manager._restart_stale_remote({"id": "op-6"}, target_commit=ADOPTED)

    assert outcome["status"] == "failed"
    assert outcome["reason"] == "remote_commit_mismatch"
    assert outcome["verified"] is False


@pytest.mark.asyncio
async def test_restart_that_never_changes_the_claim_is_unconfirmed(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_VERIFY_SECONDS", 0.05
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_VERIFY_POLL_SECONDS", 0.01
    )
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    _stub_control(monkeypatch)

    outcome = await manager._restart_stale_remote({"id": "op-7"}, target_commit=ADOPTED)

    assert outcome["status"] == "unconfirmed"
    assert outcome["reason"] == "remote_restart_unverified"
    assert outcome["new_pid"] is None


@pytest.mark.asyncio
async def test_failed_supervisor_control_is_reported_not_hidden(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_VERIFY_SECONDS", 0.05
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_VERIFY_POLL_SECONDS", 0.01
    )
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    _stub_control(monkeypatch, result={"ok": False, "reason": "task missing"})

    outcome = await manager._restart_stale_remote({"id": "op-8"}, target_commit=ADOPTED)

    assert outcome["status"] == "failed"
    assert outcome["reason"] == "remote_restart_failed"
    assert outcome["control"]["ok"] is False


@pytest.mark.asyncio
async def test_only_max_queues_a_remote_catch_up(tmp_path):
    manager = _manager(tmp_path)

    assert manager._request_remote_restart({"id": "op-9", "mode": "min"}) is None
    assert manager._request_remote_restart({"id": "op-10", "mode": "same"}) is None
    assert manager._remote_restart_tasks == set()


@pytest.mark.asyncio
async def test_catch_up_is_recorded_on_an_already_finished_receipt(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=ADOPTED)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(monkeypatch)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="catch-up-1",
    )
    _finish_with_catch_up(manager, record)
    finished = manager.receipts.get(record["id"])
    assert finished["status"] == "succeeded"
    assert finished["remote_restart"]["status"] == "pending"

    task = manager._request_remote_restart(finished)
    assert task is not None
    await asyncio.gather(task)

    stored = manager.receipts.get(record["id"])
    assert stored["status"] == "succeeded"
    assert stored["outcome"] == finished["outcome"]
    # No generation provenance in this fixture: the adopted commit is unknown,
    # so the Remote keeps running rather than being restarted on a guess.
    assert stored["remote_restart"]["status"] == "skipped"
    assert stored["remote_restart"]["reason"] == "target_commit_unknown"
    assert calls == []


def _write_generation(tmp_path, generation_id: str, commit: str) -> None:
    digest = generation_id.removeprefix("sha256:")
    target = tmp_path / "state" / "function_generations" / digest
    target.mkdir(parents=True, exist_ok=True)
    (target / "function-generation.json").write_text(
        json.dumps(
            {
                "generation_id": generation_id,
                "provenance": {
                    "schema_version": 1,
                    "generation_id": generation_id,
                    "commit": commit,
                },
            }
        ),
        encoding="utf-8",
    )


async def _succeeded_successor(tmp_path, monkeypatch):
    """A successor process that finishes a max reboot with a stale Remote."""

    from orchestrator.function_worker_supervisor import AgentRuntimeHandle

    from tests.test_reboot_manager import _Client, _Generation, _metadata

    old_kernel = _Kernel()
    old_kernel.paths = SimpleNamespace(
        bridge_home=tmp_path, code_root=tmp_path / "code"
    )
    old_manager = RebootManager(old_kernel, None)
    assert await old_manager.hot_restart({"mode": "max"})
    pending = old_manager.receipts.records()[-1]

    generation = _Generation("a")
    new_kernel = _Kernel()
    new_kernel.paths = SimpleNamespace(
        bridge_home=tmp_path, code_root=tmp_path / "code"
    )
    new_kernel._shared_replacement_continuity = True
    new_kernel.shared_generation_id = generation.manifest.generation_id
    new_kernel.startup_status = {
        "services_ready": True,
        "failed_agents": 0,
        "ready": True,
        "degraded": False,
    }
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
    _write_generation(tmp_path, generation.manifest.generation_id, ADOPTED)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    _stub_health(monkeypatch, pid=5353, commit=ADOPTED)

    successor = RebootManager(new_kernel, None)
    successor.receipts.recover()
    return successor, pending, calls


@pytest.mark.asyncio
async def test_succeeded_max_reboot_queues_the_catch_up_after_the_receipt(
    tmp_path, monkeypatch
):
    """The hook must fire only once the max reboot has answered ``succeeded``."""

    successor, pending, calls = await _succeeded_successor(tmp_path, monkeypatch)
    await successor.reconcile_shared_replacements(
        now=pending["shared_replacement"]["requested_at"] + 1
    )

    finished = successor.receipts.get(pending["id"])
    assert finished["status"] == "succeeded"
    # The completion receipt is the answer: the catch-up runs behind it and is
    # projected as pending while it does, never folded into that outcome.
    assert finished["remote_restart"]["status"] == "pending"
    assert successor._remote_restart_tasks

    await asyncio.gather(*successor._remote_restart_tasks)

    stored = successor.receipts.get(pending["id"])
    assert stored["status"] == "succeeded"
    assert stored["outcome"] == finished["outcome"]
    assert stored["remote_restart"]["status"] == "restarted"
    assert stored["remote_restart"]["verified"] is True
    assert stored["remote_restart"]["old_pid"] == 4242
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_lost_terminal_write_never_schedules_the_catch_up(
    tmp_path, monkeypatch
):
    """A reboot whose result cannot be read back must not restart the Remote."""

    successor, pending, calls = await _succeeded_successor(tmp_path, monkeypatch)
    real_update = successor.receipts.update

    def failing_update(operation_id, **changes):
        if changes.get("status") == "succeeded":
            raise OSError("disk full")
        return real_update(operation_id, **changes)

    monkeypatch.setattr(successor.receipts, "update", failing_update)

    await successor.reconcile_shared_replacements(
        now=pending["shared_replacement"]["requested_at"] + 1
    )

    assert successor.receipts.get(pending["id"])["status"] != "succeeded"
    assert successor._remote_restart_tasks == set()
    assert calls == []


@pytest.mark.asyncio
async def test_catch_up_refuses_a_receipt_that_never_reached_success(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="catch-up-guard",
    )

    await manager._apply_remote_restart(record)

    assert calls == []
    assert "remote_restart" not in manager.receipts.get(record["id"])


def test_operation_projection_surfaces_a_failed_remote_catch_up(tmp_path):
    manager = _manager(tmp_path)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="projection-failed",
    )
    manager._finish(record, "succeeded")
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "failed",
            "reason": "remote_commit_mismatch",
            "target_commit": ADOPTED,
            "running_commit": "3" * 40,
            "verified": False,
        },
    )

    projection = RebootManager._operation_projection(
        manager.receipts.get(record["id"])
    )

    # The reboot itself still succeeded; the Remote is reported beside it.
    assert projection["status"] == "completed"
    assert projection["remote"]["status"] == "failed"
    assert projection["remote"]["reason"] == "remote_commit_mismatch"
    assert "remote_restart_failed:remote_commit_mismatch" in projection["warnings"]


def test_operation_projection_keeps_a_clean_catch_up_warning_free(tmp_path):
    manager = _manager(tmp_path)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="projection-ok",
    )
    manager._finish(record, "succeeded")
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "restarted",
            "target_commit": ADOPTED,
            "verified": True,
        },
    )

    projection = RebootManager._operation_projection(
        manager.receipts.get(record["id"])
    )

    assert projection["warnings"] == []
    assert projection["remote"]["status"] == "restarted"


def test_operation_projection_keeps_a_queued_catch_up_observable(tmp_path):
    """A finished reboot under a queued catch-up is not a finished answer."""

    manager = _manager(tmp_path)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="projection-pending",
    )
    manager._finish(record, "succeeded")
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "pending",
            "target_commit": ADOPTED,
            "verified": False,
            "queued_at": time.time(),
        },
    )

    projection = RebootManager._operation_projection(
        manager.receipts.get(record["id"])
    )

    # The shared result stays successful; the Remote is still settling.
    assert projection["status"] == "completed"
    assert projection["terminal"] is True
    assert projection["remote"]["status"] == "pending"
    assert projection["warnings"] == []


def test_operation_projection_bounds_a_catch_up_that_never_answers(tmp_path):
    """A marker left by a Core that died mid-catch-up must not stay pending."""

    manager = _manager(tmp_path)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="projection-pending-expired",
    )
    manager._finish(record, "succeeded")
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "pending",
            "target_commit": ADOPTED,
            "verified": False,
            "queued_at": time.time() - 3600,
        },
    )

    projection = RebootManager._operation_projection(
        manager.receipts.get(record["id"])
    )

    assert projection["status"] == "completed"
    assert projection["remote"]["status"] == "unconfirmed"
    assert projection["remote"]["reason"] == "remote_restart_pending_expired"
    assert (
        "remote_restart_unconfirmed:remote_restart_pending_expired"
        in projection["warnings"]
    )

async def test_catch_up_restart_lands_on_the_finished_receipt(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    generation = tmp_path / "state" / "function_generations" / ("a" * 64)
    generation.mkdir(parents=True)
    generation_id = "sha256:" + "a" * 64
    (generation / "function-generation.json").write_text(
        json.dumps(
            {
                "generation_id": generation_id,
                "provenance": {
                    "schema_version": 1,
                    "generation_id": generation_id,
                    "commit": ADOPTED,
                },
            }
        ),
        encoding="utf-8",
    )
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="catch-up-2",
    )
    manager.receipts.update(
        record["id"],
        shared_replacement={
            "status": "committed",
            "request_id": "b" * 32,
            "generation_id": generation_id,
        },
    )
    finished = manager.receipts.get(record["id"])
    _finish_with_catch_up(manager, finished)

    _stub_health(monkeypatch, pid=5353, commit=ADOPTED)
    task = manager._request_remote_restart(manager.receipts.get(record["id"]))
    assert task is not None
    await asyncio.gather(task)

    stored = manager.receipts.get(record["id"])
    assert stored["status"] == "succeeded"
    assert stored["remote_restart"]["status"] == "restarted"
    assert stored["remote_restart"]["target_commit"] == ADOPTED
    assert stored["remote_restart"]["verified"] is True


@pytest.mark.asyncio
async def test_captured_work_hand_back_still_shows_an_unsettled_remote(
    tmp_path, monkeypatch
):
    """A forced reboot's first readable answer must already promise the catch-up.

    The hand-back of captured work can take a while and interleaves with
    operator polling. A reader in that window used to see ``completed`` with no
    Remote state at all and stopped observing, so the catch-up's failure was
    never read.
    """

    successor, pending, calls = await _succeeded_successor(tmp_path, monkeypatch)
    reads = []

    async def slow_hand_back(record):
        stored = successor.receipts.get(record["id"])
        reads.append(successor._operation_projection(stored))
        return {"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 0}

    monkeypatch.setattr(successor, "resume_restored_work", slow_hand_back)
    successor.receipts.update(
        pending["id"], resume_manifest=str(tmp_path / "resume-manifest.json")
    )

    await successor.reconcile_shared_replacements(
        now=pending["shared_replacement"]["requested_at"] + 1
    )

    assert reads, "the captured work was never handed back"
    during_hand_back = reads[0]
    assert during_hand_back["status"] == "completed"
    assert during_hand_back["remote"]["status"] == "pending"
    # Nothing may cut the gateway before its promise is readable.
    assert calls == []

    await asyncio.gather(*successor._remote_restart_tasks)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_catch_up_nobody_can_read_never_restarts(tmp_path, monkeypatch):
    """No readable promise, no restart: an unexplained cut is not acceptable.

    Runs with a live loop on purpose: without one the scheduler refuses the task
    for an unrelated reason and the guard would look effective while it is not.
    """

    manager = _manager(tmp_path)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(monkeypatch)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="catch-up-unreadable",
    )
    manager._finish(record, "succeeded")
    assert "remote_restart" not in manager.receipts.get(record["id"])

    assert manager._request_remote_restart(manager.receipts.get(record["id"])) is None
    assert manager._remote_restart_tasks == set()
    assert calls == []


def _failed_catch_up_notice(manager, *, request_key):
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key=request_key,
    )
    _finish_with_catch_up(manager, record)
    settled_notice = manager._operation_projection(
        manager.receipts.get(record["id"])
    )["notice"]
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "failed",
            "reason": "remote_commit_mismatch",
            "target_commit": ADOPTED,
            "running_commit": STALE,
            "verified": False,
        },
    )
    return manager._operation_projection(
        manager.receipts.get(record["id"])
    ), settled_notice


def test_the_receipt_body_keeps_the_remote_problem_out_of_its_prose(tmp_path):
    """The status-bar surface reads the projection, not a glued-on sentence."""

    manager = _manager(tmp_path)
    projected, settled_notice = _failed_catch_up_notice(
        manager, request_key="catch-up-notice"
    )

    # The reboot itself still succeeded; only the Remote fell behind.
    assert projected["status"] == "completed"
    assert "remote_restart_failed:remote_commit_mismatch" in projected["warnings"]
    assert projected["remote"]["status"] == "failed"
    # ...and that is where a status-bar surface learns it from.
    assert "remote_catch_up" not in projected["notice"]
    assert "did not follow" not in projected["notice"]
    # Neither does the prose keep claiming the Remote follows on its own.
    assert "follows this reboot on its own" not in projected["notice"]
    assert projected["notice"] != settled_notice


def test_a_transport_without_a_status_bar_still_names_the_remote(tmp_path):
    """Telegram has nowhere else to say it, so its notice keeps the line."""

    from orchestrator import reboot_ui

    manager = _manager(tmp_path)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key="telegram-catch-up",
    )
    _finish_with_catch_up(manager, record)
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "unconfirmed",
            "reason": "remote_restart_pending_expired",
            "target_commit": ADOPTED,
            "verified": False,
        },
    )
    settled = manager.receipts.get(record["id"])

    telegram = reboot_ui.render_notice(settled, surface="telegram", locale="en")
    workbench = reboot_ui.render_notice(settled, surface="workbench", locale="en")
    default = reboot_ui.render_notice(settled, locale="en")

    assert "Remote" in telegram and len(telegram) > len(workbench)
    assert "did not" in telegram or "could not" in telegram
    assert "remote_catch_up" not in workbench
    # A caller that never names its surface keeps the old, complete text.
    assert default == telegram


def _pending_receipt(manager, tmp_path, *, key, queued_at):
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        request_key=key,
    )
    manager._finish(
        record,
        "succeeded",
        remote_restart={
            "status": "pending",
            "target_commit": ADOPTED,
            "verified": False,
            "queued_at": queued_at,
        },
    )
    return manager.receipts.get(record["id"])


@pytest.mark.asyncio
async def test_the_hand_back_refreshes_a_promise_still_inside_its_budget(
    tmp_path, monkeypatch
):
    """A live hand-back is proof the catch-up is still coming.

    The hand-back runs one bounded restore request per Agent and can outlast the
    promise's age budget, so the marker is refreshed while it runs — as long as
    each refresh lands before the deadline it is extending.
    """

    manager = _manager(tmp_path)
    queued_at = time.time() - 10.0
    stored = _pending_receipt(
        manager, tmp_path, key="hold-promise", queued_at=queued_at
    )
    assert RebootManager._operation_projection(stored)["remote"]["status"] == (
        "pending"
    )

    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_PENDING_HEARTBEAT_SECONDS", 0.01
    )
    holder = asyncio.create_task(
        manager._hold_remote_restart_promise(stored["id"])
    )
    try:
        await asyncio.sleep(0.06)
        refreshed = RebootManager._operation_projection(
            manager.receipts.get(stored["id"])
        )
    finally:
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)

    assert refreshed["remote"]["status"] == "pending"
    assert refreshed["warnings"] == []
    assert (
        manager.receipts.get(stored["id"])["remote_restart"]["heartbeat_at"]
        > queued_at
    )


@pytest.mark.asyncio
async def test_a_refresh_that_misses_its_deadline_never_reopens_the_promise(
    tmp_path, monkeypatch
):
    """A heartbeat arriving after the deadline must not resurrect the promise.

    A reader that already saw ``unconfirmed`` stops observing. If a refresh that
    overslept could put the marker back to ``pending``, the admission would then
    honour it and the restart would cut the gateway behind that reader.
    """

    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    stored = _pending_receipt(
        manager, tmp_path, key="late-refresh", queued_at=time.time() - 3600
    )
    assert RebootManager._operation_projection(
        manager.receipts.get(stored["id"])
    )["remote"]["status"] == ("unconfirmed")

    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_PENDING_HEARTBEAT_SECONDS", 0.01
    )
    holder = asyncio.create_task(
        manager._hold_remote_restart_promise(stored["id"])
    )
    try:
        await asyncio.sleep(0.06)
        during = manager.receipts.get(stored["id"])
    finally:
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)

    # The verdict a reader already saw never flips back, and the late refresh
    # left no proof of life behind.
    assert RebootManager._operation_projection(during)["remote"]["status"] == (
        "unconfirmed"
    )
    assert during["remote_restart"].get("heartbeat_at") is None

    # Admission refuses exactly as it would have without the late refresh.
    await manager._apply_remote_restart(stored)

    settled = manager.receipts.get(stored["id"])
    assert calls == []
    assert settled["remote_restart"]["status"] == "unconfirmed"
    assert settled["remote_restart"]["reason"] == "remote_restart_pending_expired"


@pytest.mark.asyncio
async def test_a_promise_that_already_reads_terminal_never_cuts_the_gateway(
    tmp_path, monkeypatch
):
    """A reader that saw ``unconfirmed`` must not be contradicted afterwards."""

    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    calls = _stub_control(
        monkeypatch,
        claim_after={"pid": 5353, "commit": ADOPTED},
        tmp_path=tmp_path,
    )
    stored = _pending_receipt(
        manager, tmp_path, key="expired-promise", queued_at=time.time() - 3600
    )

    await manager._apply_remote_restart(stored)

    settled = manager.receipts.get(stored["id"])
    assert calls == []
    assert settled["status"] == "succeeded"
    assert settled["remote_restart"]["status"] == "unconfirmed"
    assert settled["remote_restart"]["reason"] == "remote_restart_pending_expired"
    # What the last reader saw and what is now stored are the same verdict.
    projection = RebootManager._operation_projection(settled)
    assert projection["remote"]["status"] == "unconfirmed"
    assert projection["remote"]["reason"] == "remote_restart_pending_expired"


@pytest.mark.asyncio
async def test_a_slow_hand_back_stays_observable_and_still_restarts(
    tmp_path, monkeypatch
):
    """One timeline: successive reads stay ``pending``, then the restart lands."""

    successor, pending, calls = await _succeeded_successor(tmp_path, monkeypatch)
    # A tight budget whose refreshes land well inside it: the hand-back as a
    # whole outlives the budget, each refresh does not.
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_PENDING_MAX_AGE_SECONDS", 1.0
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_PENDING_HEARTBEAT_SECONDS", 0.05
    )
    reads = []

    async def slow_hand_back(record):
        stored = successor.receipts.get(record["id"])
        reads.append(successor._operation_projection(stored))
        # The hand-back outlives the promise's whole age budget.
        await asyncio.sleep(1.2)
        reads.append(
            successor._operation_projection(successor.receipts.get(record["id"]))
        )
        return {"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 0}

    monkeypatch.setattr(successor, "resume_restored_work", slow_hand_back)
    successor.receipts.update(
        pending["id"], resume_manifest=str(tmp_path / "resume-manifest.json")
    )

    await successor.reconcile_shared_replacements(
        now=pending["shared_replacement"]["requested_at"] + 1
    )

    assert [read["remote"]["status"] for read in reads] == ["pending", "pending"]
    assert all(read["warnings"] == [] for read in reads)

    await asyncio.gather(*successor._remote_restart_tasks)
    stored = successor.receipts.get(pending["id"])
    assert stored["remote_restart"]["status"] == "restarted"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_hand_back_that_overruns_its_hold_does_not_restart_behind_a_reader(
    tmp_path, monkeypatch
):
    """Without a live promise the reader sees the terminal state and no cut follows."""

    successor, pending, calls = await _succeeded_successor(tmp_path, monkeypatch)
    # The hold gives up immediately: this hand-back outlives what the Core is
    # willing to vouch for.
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REMOTE_RESTART_HANDBACK_MAX_SECONDS", 0.0
    )
    reads = []

    async def silent_hand_back(record):
        stored = successor.receipts.get(record["id"])
        successor.receipts.update(
            record["id"],
            remote_restart={
                **dict(stored["remote_restart"]),
                "queued_at": time.time() - 3600,
            },
        )
        await asyncio.sleep(0.02)
        reads.append(
            successor._operation_projection(successor.receipts.get(record["id"]))
        )
        return {"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 0}

    monkeypatch.setattr(successor, "resume_restored_work", silent_hand_back)
    successor.receipts.update(
        pending["id"], resume_manifest=str(tmp_path / "resume-manifest.json")
    )

    await successor.reconcile_shared_replacements(
        now=pending["shared_replacement"]["requested_at"] + 1
    )

    assert reads and reads[0]["remote"]["status"] == "unconfirmed"
    assert reads[0]["remote"]["reason"] == "remote_restart_pending_expired"
    # The terminal answer was already readable, so nothing may cut the gateway.
    assert successor._remote_restart_tasks == set()
    assert calls == []
    stored = successor.receipts.get(pending["id"])
    assert stored["remote_restart"]["status"] == "unconfirmed"
    assert stored["remote_restart"]["reason"] == "remote_restart_pending_expired"
# HASHI-Fingerprint: hfp_5610e33fde284565bf7450f623e0c5a7



def test_an_operator_retry_keeps_the_receipt_discoverable(tmp_path):
    """A retry moves only the catch-up marker; discovery must follow it.

    Without the marker's clock the operator's retry is invisible: the receipt's
    last progress event is older than the discovery window, so a reload drops
    the warning while the Remote is still behind.
    """

    manager = _manager(tmp_path)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        origin={"surface": "workbench", "owner_id": "user:7"},
        request_key="retry-discovery",
    )
    manager._finish(record, "succeeded")
    finished = manager.receipts.get(record["id"])
    old = time.time() - 900
    manager.receipts.update(
        record["id"],
        finished_at=old,
        progress=[
            {**event, "created_at": old} for event in finished.get("progress") or ()
        ],
        remote_restart={
            "status": "failed",
            "reason": "remote_restart_pending_expired",
            "target_commit": ADOPTED,
            "verified": False,
        },
    )
    assert manager.visible_operations(owner_id="user:7") == [], (
        "an expired catch-up from long ago is not discovered"
    )

    # The operator presses the retry and the instance accepts it.
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "pending",
            "target_commit": ADOPTED,
            "verified": False,
            "queued_at": time.time(),
        },
    )

    visible = manager.visible_operations(owner_id="user:7")
    assert [operation["operation_id"] for operation in visible] == [record["id"]]
    assert visible[0]["remote"]["status"] == "pending"


@pytest.mark.asyncio
async def test_a_settled_retry_keeps_its_clock_and_stays_discoverable(
    tmp_path, monkeypatch
):
    """Settling must refresh the clock a reader measures the promise by.

    An operator retried a receipt older than the reboot's own age. The round the
    retry queued then answers ``restarted / verified``. Replacing the marker
    wholesale used to drop the catch-up clock, so the receipt left discovery the
    moment it finally resolved and the page that stopped on the queued
    ``pending`` could never see the recovery.
    """

    manager = _manager(tmp_path)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        origin={"surface": "workbench", "owner_id": "user:7"},
        request_key="settled-retry-clock",
    )
    manager._finish(record, "succeeded")
    finished = manager.receipts.get(record["id"])
    old = time.time() - 90000
    manager.receipts.update(
        record["id"],
        finished_at=old,
        progress=[
            {**event, "created_at": old} for event in finished.get("progress") or ()
        ],
        remote_restart={
            "status": "pending",
            "target_commit": ADOPTED,
            "verified": False,
            "queued_at": time.time(),
            "requested_by": "user:7",
        },
    )

    async def fake_restart(self, record, *, target_commit):
        return {
            "status": "restarted",
            "target_commit": target_commit,
            "running_commit": target_commit,
            "verified": True,
            "old_pid": 11,
            "new_pid": 22,
        }

    monkeypatch.setattr(RebootManager, "_restart_stale_remote", fake_restart)
    await manager._apply_remote_restart(manager.receipts.get(record["id"]))

    stored = manager.receipts.get(record["id"])
    assert stored["remote_restart"]["status"] == "restarted"
    assert stored["remote_restart"]["requested_by"] == "user:7"
    assert stored["remote_restart"]["heartbeat_at"] >= time.time() - 30, (
        "the settlement has to refresh the catch-up clock"
    )
    assert stored["remote_restart"]["queued_at"], "the queue time is kept"

    visible = manager.visible_operations(owner_id="user:7")
    assert [operation["operation_id"] for operation in visible] == [record["id"]], (
        "the resolved retry stays discoverable so the warning can clear"
    )
    projection = visible[0]
    assert projection["remote"]["status"] == "restarted"
    assert projection["remote"]["catch_up_at"] > 0, (
        "a reader needs the catch-up clock to bound its own observation"
    )
    assert projection["remote"]["catch_up_at"] <= time.time() + 1
