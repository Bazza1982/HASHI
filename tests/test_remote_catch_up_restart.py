"""`/remote restart` — the operator retries the Remote catch-up from HASHI.

A client cannot stop and start the Remote through the gateway it is restarting:
the stop lands, the gateway goes away, and the start is never delivered. These
tests pin the replacement: one request, executed here, verified here, recorded
on the receipt the operator is already reading, and never twice.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from orchestrator.runtime_remote import cmd_remote

from tests.test_reboot_remote_catchup import (
    ADOPTED,
    STALE,
    _claim,
    _finish_with_catch_up,
    _manager,
    _stub_health,
    _stub_lifecycle,
)

OWNER = "user:1"


def _seed_finished_max_reboot(manager, *, owner: str = OWNER, request_key: str = "op-1"):
    """A finished /reboot max receipt whose Remote never caught up."""

    generation = manager.kernel.paths.bridge_home / "state" / "function_generations" / ("a" * 64)
    generation.mkdir(parents=True, exist_ok=True)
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
        origin={"owner_id": owner, "surface": "workbench"},
        request_key=request_key,
    )
    manager.receipts.update(
        record["id"],
        shared_replacement={
            "status": "committed",
            "request_id": "b" * 32,
            "generation_id": generation_id,
        },
    )
    _finish_with_catch_up(manager, manager.receipts.get(record["id"]))
    # The automatic catch-up already ran and came back empty-handed.
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "failed",
            "reason": "remote_restart_failed",
            "target_commit": ADOPTED,
            "verified": False,
        },
    )
    return record


def _gated_control(monkeypatch, *, tmp_path, claim_after):
    """A supervisor restart that waits until the test releases it."""

    calls = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_control(root, *, action, code_root=None):
        calls.append(action)
        started.set()
        await release.wait()
        _claim(tmp_path, **claim_after)
        return {"ok": True, "action": "supervisor_restarted"}

    monkeypatch.setattr(
        "orchestrator.remote_lifecycle.control_remote_supervisor", fake_control
    )
    return {"calls": calls, "started": started, "release": release}


@pytest.mark.asyncio
async def test_an_operator_restart_runs_on_the_target_side(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    control = _gated_control(
        monkeypatch, tmp_path=tmp_path, claim_after={"pid": 5353, "commit": ADOPTED}
    )
    _stub_health(monkeypatch, pid=5353, commit=ADOPTED)
    record = _seed_finished_max_reboot(manager)

    result = await manager.request_remote_catch_up(owner_id=OWNER)

    assert result["status"] == "pending"
    assert result["operation_id"] == record["id"]
    assert result["target_commit"] == ADOPTED
    # The operator can read the promise before the gateway is cut.
    stored = manager.receipts.get(record["id"])
    assert stored["remote_restart"]["status"] == "pending"
    assert stored["remote_restart"]["requested_by"] == "operator"

    await asyncio.wait_for(control["started"].wait(), timeout=5)
    control["release"].set()
    await asyncio.gather(*list(manager._remote_restart_tasks))

    assert control["calls"] == ["restart"]
    stored = manager.receipts.get(record["id"])
    assert stored["status"] == "succeeded"
    assert stored["remote_restart"]["status"] == "restarted"
    assert stored["remote_restart"]["target_commit"] == ADOPTED
    assert stored["remote_restart"]["verified"] is True


@pytest.mark.asyncio
async def test_a_second_request_never_cuts_the_gateway_twice(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    control = _gated_control(
        monkeypatch, tmp_path=tmp_path, claim_after={"pid": 5353, "commit": ADOPTED}
    )
    _stub_health(monkeypatch, pid=5353, commit=ADOPTED)
    record = _seed_finished_max_reboot(manager)

    first = await manager.request_remote_catch_up(owner_id=OWNER)
    second = await manager.request_remote_catch_up(owner_id=OWNER)

    assert first["status"] == "pending"
    assert second["status"] == "pending"
    assert second["reason"] == "already_queued"
    assert second["operation_id"] == record["id"]

    await asyncio.wait_for(control["started"].wait(), timeout=5)
    control["release"].set()
    await asyncio.gather(*list(manager._remote_restart_tasks))
    assert control["calls"] == ["restart"]


@pytest.mark.asyncio
async def test_a_receipt_that_never_finished_is_refused(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _stub_lifecycle(monkeypatch)
    calls = []

    async def fake_control(root, *, action, code_root=None):
        calls.append(action)
        return {"ok": True}

    monkeypatch.setattr(
        "orchestrator.remote_lifecycle.control_remote_supervisor", fake_control
    )
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="max",
        origin={"owner_id": OWNER, "surface": "workbench"},
        request_key="op-running",
    )

    result = await manager.request_remote_catch_up(
        owner_id=OWNER, operation_id=record["id"]
    )

    assert result["status"] == "refused"
    assert result["reason"] == "operation_not_settled"
    assert calls == []
    assert "remote_restart" not in (manager.receipts.get(record["id"]) or {})


@pytest.mark.asyncio
async def test_a_reboot_that_never_moved_the_remote_is_refused(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _stub_lifecycle(monkeypatch)
    record = manager.receipts.create(
        source="shirley",
        targets=["zelda"],
        display_names={"zelda": "Zelda"},
        mode="min",
        origin={"owner_id": OWNER, "surface": "workbench"},
        request_key="op-min",
    )
    _finish_with_catch_up(manager, manager.receipts.get(record["id"]))

    result = await manager.request_remote_catch_up(
        owner_id=OWNER, operation_id=record["id"]
    )

    assert result["status"] == "refused"
    assert result["reason"] == "mode_does_not_restart_remote"
    assert manager._remote_restart_tasks == set()


@pytest.mark.asyncio
async def test_nothing_queued_is_reported_instead_of_restarting(tmp_path):
    manager = _manager(tmp_path)

    result = await manager.request_remote_catch_up(owner_id=OWNER)

    assert result["status"] == "refused"
    assert result["reason"] == "nothing_to_catch_up"
    assert manager._remote_restart_tasks == set()


@pytest.mark.asyncio
async def test_another_owners_operation_is_never_restarted(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _stub_lifecycle(monkeypatch)
    record = _seed_finished_max_reboot(manager, owner="user:2")

    implicit = await manager.request_remote_catch_up(owner_id=OWNER)
    explicit = await manager.request_remote_catch_up(
        owner_id=OWNER, operation_id=record["id"]
    )

    assert implicit["status"] == "refused"
    assert implicit["reason"] == "nothing_to_catch_up"
    assert explicit["status"] == "refused"
    assert explicit["reason"] == "operation_not_found"


class _CommandRuntime:
    """Just enough runtime for the `/remote restart` branch."""

    name = "yun"

    def __init__(self, result):
        self.reboot_manager = self
        self.result = result
        self.seen: list[dict] = []
        self.replies: list[str] = []

    def _is_authorized_user(self, user_id) -> bool:
        return True

    async def request_remote_catch_up(self, *, owner_id, operation_id=None):
        self.seen.append({"owner_id": owner_id, "operation_id": operation_id})
        return self.result

    async def _reply_text(self, update, message, **kwargs):
        self.replies.append(str(message))
        return SimpleNamespace(message_id=1)


@pytest.mark.asyncio
async def test_the_command_asks_hashi_to_restart_and_reports_the_promise():
    runtime = _CommandRuntime(
        {"status": "pending", "operation_id": "a" * 32, "target_commit": ADOPTED}
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        _hashi_owner_id=OWNER,
        effective_message=None,
        callback_query=None,
    )

    await cmd_remote(runtime, update, SimpleNamespace(args=["restart"]))

    assert runtime.seen == [{"owner_id": OWNER, "operation_id": None}]
    assert len(runtime.replies) == 1
    assert "a" * 32 in runtime.replies[0]
    # The client is told this HASHI does the restart itself.
    assert ("connection" in runtime.replies[0]) or ("连接" in runtime.replies[0]) or (
        "連線" in runtime.replies[0]
    )


@pytest.mark.asyncio
async def test_the_command_reports_an_operation_id_when_one_was_given():
    runtime = _CommandRuntime(
        {"status": "refused", "reason": "operation_not_settled", "operation_id": "c" * 32}
    )
    operation_id = "c" * 32
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        _hashi_owner_id=OWNER,
        effective_message=None,
        callback_query=None,
    )

    await cmd_remote(runtime, update, SimpleNamespace(args=["restart", operation_id]))

    assert runtime.seen == [{"owner_id": OWNER, "operation_id": operation_id}]
    assert "operation_not_settled" in runtime.replies[0]
# HASHI-Fingerprint: hfp_ef9ce8e29fdc4155ba1f10dcb198331e
