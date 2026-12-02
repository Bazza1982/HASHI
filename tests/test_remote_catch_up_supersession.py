"""The Remote catch-up refusal rules, and the Worker entry point that reaches them.

Two things are pinned here:

* a receipt only describes the shared generation it was adopted from. Retrying an
  older one after a later reboot committed would restart a Remote that is already
  on the right code and then judge it against a commit nothing adopts any more, so
  those retries are refused instead of cutting the gateway;
* a receipt that already proved its catch-up is refused as well — there is
  nothing left to repair.

The third case is the one that made ``/remote restart`` useless for a normal
Agent: the command runs inside a Function Worker, where the Remote manager does
not exist. It has to reach Core over the same audited channel ``/reboot`` uses,
and must not answer "cannot restart from here".
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from orchestrator import ui_language
from orchestrator.runtime_remote import cmd_remote

from tests.test_reboot_remote_catchup import (
    ADOPTED,
    STALE,
    _claim,
    _manager,
    _stub_health,
    _stub_lifecycle,
)
from tests.test_remote_catch_up_restart import _gated_control, _seed_finished_max_reboot

OWNER = "user:1"
SUPERSEDING_GENERATION = "sha256:" + "c" * 64


def _supersede(kernel, monkeypatch) -> None:
    """Make the running generation differ from the one the receipt adopted."""

    try:
        monkeypatch.setattr(kernel, "shared_generation_id", SUPERSEDING_GENERATION)
    except AttributeError:
        # A property without a setter: shadow it on the type instead.
        monkeypatch.setattr(
            type(kernel), "shared_generation_id", SUPERSEDING_GENERATION, raising=False
        )


@pytest.mark.asyncio
async def test_a_superseded_receipt_never_touches_the_remote(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    control = _gated_control(
        monkeypatch, tmp_path=tmp_path, claim_after={"pid": 5353, "commit": ADOPTED}
    )
    _stub_health(monkeypatch, pid=5353, commit=ADOPTED)
    record = _seed_finished_max_reboot(manager)
    _supersede(manager.kernel, monkeypatch)

    result = await manager.request_remote_catch_up(
        owner_id=OWNER, operation_id=record["id"]
    )

    assert result["status"] == "refused"
    assert result["reason"] == "operation_superseded"
    # The whole point: a healthy Remote behind a newer generation is not cut.
    assert control["calls"] == []


@pytest.mark.asyncio
async def test_a_receipt_that_already_proved_its_catch_up_is_not_retried(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    _claim(tmp_path, pid=4242, commit=STALE)
    _stub_lifecycle(monkeypatch)
    control = _gated_control(
        monkeypatch, tmp_path=tmp_path, claim_after={"pid": 5353, "commit": ADOPTED}
    )
    _stub_health(monkeypatch, pid=5353, commit=ADOPTED)
    record = _seed_finished_max_reboot(manager)
    manager.receipts.update(
        record["id"],
        remote_restart={
            "status": "restarted",
            "reason": "supervisor_restarted",
            "target_commit": ADOPTED,
            "running_commit": ADOPTED,
            "verified": True,
        },
    )

    result = await manager.request_remote_catch_up(owner_id=OWNER)

    assert result["status"] == "refused"
    assert result["reason"] == "nothing_to_catch_up"
    assert control["calls"] == []


class _WorkerRuntime:
    """A normal Agent process: no Remote manager here, only the Worker facade."""

    name = "yun"

    def __init__(self, result):
        self.reboot_manager = None
        self.orchestrator = self
        self.result = result
        self.seen: list[dict] = []
        self.replies: list[str] = []

    def _is_authorized_user(self, user_id) -> bool:
        return True

    async def request_remote_catch_up(self, *, owner_id, operation_id=None):
        # This stands in for WorkerKernelFacade.request_remote_catch_up, which
        # forwards to Core; reaching it at all is the behaviour under test.
        self.seen.append({"owner_id": owner_id, "operation_id": operation_id})
        return self.result

    async def _reply_text(self, update, message, **kwargs):
        self.replies.append(str(message))
        return SimpleNamespace(message_id=1)


class _OrphanRuntime(_WorkerRuntime):
    """Neither a manager nor a facade: the honest answer is still "unavailable"."""

    def __init__(self):
        super().__init__({})
        self.orchestrator = None


def _update():
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        _hashi_owner_id=OWNER,
        effective_message=None,
        callback_query=None,
    )


@pytest.mark.asyncio
async def test_the_command_reaches_core_from_a_worker_instead_of_refusing():
    runtime = _WorkerRuntime(
        {"status": "pending", "operation_id": "a" * 32, "target_commit": ADOPTED}
    )

    await cmd_remote(runtime, _update(), SimpleNamespace(args=["restart"]))

    assert runtime.seen == [{"owner_id": OWNER, "operation_id": None}]
    assert ui_language.tr("remote.restart.unavailable") not in runtime.replies


@pytest.mark.asyncio
async def test_a_runtime_with_no_route_at_all_still_says_it_cannot():
    runtime = _OrphanRuntime()

    await cmd_remote(runtime, _update(), SimpleNamespace(args=["restart"]))

    assert runtime.seen == []
    assert runtime.replies == [ui_language.tr("remote.restart.unavailable")]


@pytest.mark.asyncio
async def test_a_superseded_refusal_is_reported_as_its_own_reason():
    runtime = _WorkerRuntime(
        {"status": "refused", "reason": "operation_superseded", "operation_id": "c" * 32}
    )
    operation_id = "c" * 32

    await cmd_remote(runtime, _update(), SimpleNamespace(args=["restart", operation_id]))

    assert runtime.seen == [{"owner_id": OWNER, "operation_id": operation_id}]
    # A superseded retry is not a generic refusal: the operator is told the
    # receipt was replaced, so the warning on screen is not mistaken for a fault.
    assert runtime.replies == [
        ui_language.tr("remote.restart.superseded", operation=operation_id)
    ]
# HASHI-Fingerprint: hfp_07794d8b3d4b43a88ec4c4edc937924b
