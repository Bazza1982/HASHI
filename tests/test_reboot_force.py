"""Forced reboot: stop what still runs, keep exactly what the stop removed, restart."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from orchestrator import ui_language
from orchestrator.agent_stop_fence import AgentStopFenceStore, stop_fence_path
from orchestrator.reboot_manager import RebootManager
from orchestrator.reboot_ui import render_notice
from tests.test_reboot_manager import _Kernel


def _setup(tmp_path, monkeypatch, *, confirm=0.2, poll=0.01, names=("zelda",)):
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_FORCE_STOP_CONFIRM_SECONDS", confirm
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_FORCE_STOP_POLL_SECONDS", poll
    )
    kernel = _Kernel(names=names)
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.shutdown_event = asyncio.Event()
    kernel._restart_request = None
    manager = RebootManager(kernel, None)
    request = {
        "mode": "min",
        "agent_name": "zelda",
        "request_key": "force-1",
        "origin": {"chat_id": 42, "actor_id": "42", "thread_id": 7},
        "locale": "en",
    }
    return kernel, manager, request


def _capture_file(tmp_path, operation_id, agent="zelda"):
    directory = tmp_path / "state" / "reboot_resume"
    return directory / f"capture-{operation_id}-{agent}.json"


def _manifests(tmp_path):
    directory = tmp_path / "state" / "reboot_resume"
    if not directory.exists():
        return []
    return [path for path in directory.glob("*.json") if not path.name.startswith("capture-")]


def _write_capture(tmp_path, operation_id, agent, payload):
    path = _capture_file(tmp_path, operation_id, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "operation_id": operation_id,
                "agent": agent,
                "pending": list(payload.get("pending") or ()),
                "delayed": list(payload.get("delayed") or ()),
                "interrupted": list(payload.get("interrupted") or ()),
                "unconfirmed": list(payload.get("unconfirmed") or ()),
                # Only a finished record is evidence; the stop writes this last.
                "phase": payload.get("phase", "stopped"),
                "broken": bool(payload.get("broken", False)),
            }
        ),
        encoding="utf-8",
    )


def _worker(handle, tmp_path, payload=None, *, stop=True, seen=None):
    """Fake the Worker contract: arming succeeds and /stop writes its record.

    The record is written by the stop, exactly as the Worker writes it at the
    removal point; nothing else is inspected afterwards.
    """
    name = handle.name
    state = {"operation_id": ""}

    async def arm(operation_id, **_kwargs):
        state["operation_id"] = str(operation_id)
        return {"armed": True, "operation_id": str(operation_id), "durable": True}

    async def execute(text, *, source_channel, **_kwargs):
        if seen is not None:
            seen.append(text)
        if stop:
            handle.client.metadata["is_generating"] = False
            handle.client.metadata["queue_depth"] = 0
        _write_capture(tmp_path, state["operation_id"], name, payload or {})
        return {"ok": True}

    handle.arm_reboot_capture = arm
    handle.execute_slash_command = execute
    return state


def _stop_clears_busy(handle, seen):
    async def execute(text, *, source_channel, **_kwargs):
        seen.append(text)
        handle.client.metadata["is_generating"] = False
        handle.client.metadata["queue_depth"] = 0
        return {"ok": True}

    return execute


def _resuming(handle, *, result=None):
    calls: list[dict] = []

    async def resume(pending=(), *, interrupted=(), operation_id="", **_kw):
        calls.append(
            {
                "pending": list(pending),
                "interrupted": list(interrupted),
                "operation_id": operation_id,
            }
        )
        return result or {
            "pending_resumed": len(pending),
            "turns_resumed": len(interrupted),
        }

    handle.resume_after_reboot = resume
    return calls


@pytest.mark.asyncio
async def test_force_reboot_stops_the_busy_agent_before_the_cutover(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    seen: list[str] = []
    _worker(handle, tmp_path, seen=seen)

    accepted = manager.submit({**request, "force": True})
    assert accepted["accepted"] and accepted["stopping"]

    await asyncio.sleep(0.25)
    assert seen == ["/stop"]
    assert kernel.shutdown_event.is_set()
    assert kernel._restart_request["operation_id"] == accepted["record"]["id"]
    assert kernel._restart_request["targets"] == ["zelda"]


@pytest.mark.asyncio
async def test_force_reboot_keeps_the_old_instance_when_stop_is_unconfirmed(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch, confirm=0.15)

    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    _worker(handle, tmp_path, stop=False)

    accepted = manager.submit({**request, "force": True})
    assert accepted["stopping"]

    await asyncio.sleep(0.4)
    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_stop_unconfirmed"
    assert record["busy_targets"] == ["zelda"]
    assert not kernel.shutdown_event.is_set()
    assert kernel._restart_request is None
    assert manager.active_operation is None
    assert "could not be stopped" in render_notice(record, locale="en")


@pytest.mark.asyncio
async def test_delayed_force_reboot_forces_once_the_wait_budget_runs_out(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr("orchestrator.reboot_manager.REBOOT_DELAY_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_DELAY_IDLE_WINDOW_SECONDS", 0.05
    )
    handle = kernel.runtimes[0]
    handle.client.metadata["queue_depth"] = 3
    seen: list[str] = []
    _worker(handle, tmp_path, seen=seen)

    accepted = manager.submit({**request, "force": True, "delay_seconds": 0.2})
    assert accepted["waiting"]
    await asyncio.sleep(0.05)
    assert not kernel.shutdown_event.is_set()

    await asyncio.sleep(0.6)
    assert seen == ["/stop"]
    assert kernel.shutdown_event.is_set()
    assert kernel._restart_request["operation_id"] == accepted["record"]["id"]


@pytest.mark.asyncio
async def test_forced_wait_is_not_cancellable_once_stopping_began(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch, confirm=1.0)
    kernel.runtimes[0].client.metadata["is_generating"] = True
    _worker(kernel.runtimes[0], tmp_path)

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.05)
    manager.receipts.update(accepted["record"]["id"], phase="stopping_targets")

    result = manager.submit({"cancel": True})
    assert result["accepted"] is False
    assert result["reason"] == "not_waiting"


@pytest.mark.asyncio
async def test_resume_restores_captured_work_after_the_cutover(tmp_path, monkeypatch):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True

    queued = {"request_id": "req-1", "chat_id": 42, "prompt": "queued", "session_id": "s1"}
    turn = {
        "session_id": "s1",
        "request_id": "req-2",
        "chat_id": 42,
        "prompt": "long task",
        "source": "telegram",
        "summary": "long task",
    }
    _worker(handle, tmp_path, {"pending": [queued], "interrupted": [turn]})
    calls = _resuming(handle)

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    manifests = _manifests(tmp_path)
    assert len(manifests) == 1
    written = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert written["phase"] == "stopped"
    assert written["agents"]["zelda"]["pending"] == [queued]
    assert written["agents"]["zelda"]["interrupted"] == [turn]
    assert kernel._restart_request["resume_manifest"] == str(manifests[0])

    totals = await manager.resume_restored_work(kernel._restart_request)

    assert totals == {"pending": 1, "turns": 1, "delayed": 0, "unconfirmed": 0}
    assert calls[0]["interrupted"] == [turn]
    assert calls[0]["operation_id"] == accepted["record"]["id"]
    assert _manifests(tmp_path) == [], "nothing left once every item is confirmed"
    record = manager.receipts.get(accepted["record"]["id"])
    assert record["resume"] == {"pending": 1, "turns": 1, "delayed": 0, "unconfirmed": 0}
    rendered = render_notice(record, locale="en")
    assert "1 queued request" in rendered and "1 interrupted turn" in rendered


@pytest.mark.asyncio
async def test_the_manifest_is_exactly_what_the_stop_recorded(tmp_path, monkeypatch):
    """No before/after interpretation: the stop's own record is the manifest."""
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True

    recorded = {
        "pending": [
            {"request_id": "req-gone", "chat_id": 42, "prompt": "enqueued after the arm"}
        ],
        "delayed": [
            {"id": "d1", "chat_id": 42, "prompt": "later", "due_at": 1_900_000_000.0,
             "record": {"id": "d1", "agent": "zelda", "chat_id": 42, "prompt": "later",
                        "due_at": 1_900_000_000.0}}
        ],
        "interrupted": [],
    }
    _worker(handle, tmp_path, recorded)
    _resuming(handle)

    manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    written = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert written["agents"]["zelda"]["pending"] == recorded["pending"]
    assert written["agents"]["zelda"]["delayed"] == recorded["delayed"]


@pytest.mark.asyncio
async def test_force_reboot_stops_nothing_when_capture_cannot_be_armed(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    seen: list[str] = []
    handle.execute_slash_command = _stop_clears_busy(handle, seen)

    async def arm(*_args, **_kwargs):
        raise TimeoutError("worker did not answer")

    handle.arm_reboot_capture = arm

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_capture_failed"
    assert seen == []
    assert not kernel.shutdown_event.is_set()
    assert _manifests(tmp_path) == []


@pytest.mark.asyncio
async def test_an_armed_agent_is_disarmed_when_a_later_arm_fails(
    tmp_path, monkeypatch
):
    kernel = _Kernel(names=("zelda", "sunny"))
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.shutdown_event = asyncio.Event()
    kernel._restart_request = None
    manager = RebootManager(kernel, None)
    first, second = kernel.runtimes
    for handle in (first, second):
        handle.client.metadata["is_generating"] = True
    seen: list[str] = []
    disarmed: list[tuple[str, str]] = []

    async def arm(operation_id, **_kwargs):
        return {"armed": True, "operation_id": str(operation_id), "durable": True}

    async def disarm(operation_id, **_kwargs):
        disarmed.append((first.name, str(operation_id)))
        return {"disarmed": True}

    async def arm_too_late(*_args, **_kwargs):
        raise TimeoutError("worker did not answer")

    first.arm_reboot_capture = arm
    first.disarm_reboot_capture = disarm
    first.execute_slash_command = _stop_clears_busy(first, seen)
    second.arm_reboot_capture = arm_too_late
    second.execute_slash_command = _stop_clears_busy(second, seen)

    accepted = manager.submit(
        {
            "mode": "max",
            "force": True,
            "request_key": "force-2",
            "origin": {"chat_id": 42, "actor_id": "42", "thread_id": 7},
            "locale": "en",
        }
    )
    await asyncio.sleep(0.25)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_capture_failed"
    # The Agent that armed first must give its record back: left armed, a later
    # plain /stop would be filed as work this reboot removed.
    assert [name for name, _ in disarmed] == [first.name]
    assert seen == []
    assert not kernel.shutdown_event.is_set()
    assert _manifests(tmp_path) == []
    assert list((tmp_path / "state" / "reboot_resume").glob("capture-*")) == []


@pytest.mark.asyncio
async def test_a_missing_record_stops_the_cutover_and_keeps_what_exists(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    seen: list[str] = []

    async def arm(operation_id, **_kwargs):
        return {"armed": True, "operation_id": str(operation_id), "durable": True}

    async def execute(text, *, source_channel, **_kwargs):
        seen.append(text)
        handle.client.metadata["is_generating"] = False
        handle.client.metadata["queue_depth"] = 0
        return {"ok": True}

    handle.arm_reboot_capture = arm
    handle.execute_slash_command = execute  # never writes a record

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_capture_unconfirmed"
    assert seen == ["/stop"]
    assert not kernel.shutdown_event.is_set()
    assert kernel._restart_request is None


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_stored_hands_the_work_back(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    queued = {"request_id": "req-1", "chat_id": 42, "prompt": "queued"}
    _worker(handle, tmp_path, {"pending": [queued]})
    calls = _resuming(handle)

    def broken(*_args, **_kwargs):
        raise OSError("disk is gone")

    monkeypatch.setattr(manager, "_write_resume_manifest", broken)

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_manifest_unavailable"
    assert not kernel.shutdown_event.is_set()
    assert calls and calls[0]["pending"] == [queued], "stopped work goes back"
    # The stop's own record is what made the hand-back possible; it is only
    # cleared once every item is confirmed back in the queue.
    assert not _capture_file(tmp_path, accepted["record"]["id"]).exists()


@pytest.mark.asyncio
async def test_an_abort_keeps_the_record_when_the_hand_back_is_unconfirmed(
    tmp_path, monkeypatch
):
    """Regression: an unconfirmed hand-back must not delete the manifest."""
    kernel, manager, request = _setup(tmp_path, monkeypatch, confirm=0.15)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    queued = {"request_id": "req-1", "chat_id": 42, "prompt": "queued"}
    _worker(handle, tmp_path, {"pending": [queued]}, stop=False)
    _resuming(handle, result={"pending_resumed": 0})

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.4)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_stop_unconfirmed"
    assert record["resume"]["unconfirmed"] == 1
    written = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert written["agents"]["zelda"]["pending"] == [queued]


@pytest.mark.asyncio
async def test_unconfirmed_restore_keeps_the_manifest(tmp_path, monkeypatch):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    queued = {"request_id": "req-1", "chat_id": 42, "prompt": "queued"}
    _worker(handle, tmp_path, {"pending": [queued]})
    _resuming(handle, result={"pending_resumed": 0})

    manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)
    totals = await manager.resume_restored_work(kernel._restart_request)

    assert totals["pending"] == 0
    assert totals["unconfirmed"] == 1
    manifests = _manifests(tmp_path)
    assert len(manifests) == 1, "unconfirmed work must stay on disk"
    written = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert written["agents"]["zelda"]["pending"] == [queued]


@pytest.mark.asyncio
async def test_a_failed_restore_keeps_the_record_and_reports_it(tmp_path, monkeypatch):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    queued = {"request_id": "req-1", "chat_id": 42, "prompt": "queued"}
    _worker(handle, tmp_path, {"pending": [queued]})

    async def broken(*_args, **_kwargs):
        raise RuntimeError("worker is not there yet")

    handle.resume_after_reboot = broken

    manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)
    totals = await manager.resume_restored_work(kernel._restart_request)

    assert totals == {"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 1}
    written = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert written["agents"]["zelda"]["pending"] == [queued]


@pytest.mark.asyncio
async def test_a_capture_time_unconfirmed_entry_is_reported_and_kept(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    _worker(
        handle,
        tmp_path,
        {
            "delayed": [],
            "unconfirmed": [
                {
                    "kind": "delayed",
                    "entry": {"id": "d1", "prompt": "later"},
                    "reason": "cancel_not_confirmed",
                }
            ],
        },
    )
    calls = _resuming(handle)

    manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)
    totals = await manager.resume_restored_work(kernel._restart_request)

    assert totals["unconfirmed"] == 1
    assert calls == [], "nothing was removed, so there is nothing to re-admit"
    written = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert written["agents"]["zelda"]["unconfirmed"][0]["entry"]["id"] == "d1"


class _DelayScheduler:
    """The Scheduler's real restore contract: a receipt, or nothing."""

    def __init__(self, *, accept=True):
        self.records: list[dict] = []
        self.accept = accept

    async def restore_delayed_message(self, record):
        if not self.accept:
            return None
        self.records.append(dict(record))
        return dict(record)


@pytest.mark.asyncio
async def test_a_cancelled_delayed_message_comes_back_through_the_scheduler(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    AgentStopFenceStore(stop_fence_path(tmp_path)).advance("zelda")
    scheduler = _DelayScheduler()
    kernel.scheduler = scheduler
    due_at = 1_900_000_000.0
    recorded = {
        "delayed": [
            {
                "id": "d1",
                "chat_id": 42,
                "prompt": "later",
                "due_at": due_at,
                "record": {
                    "id": "d1",
                    "agent": "zelda",
                    "chat_id": 42,
                    "prompt": "later",
                    "created_at": 1_700_000_000.0,
                    "due_at": due_at,
                    "request_metadata": {"agent_stop_epoch": 0, "owner_id": "42"},
                },
            }
        ]
    }
    _worker(handle, tmp_path, recorded)
    calls = _resuming(handle)

    manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)
    totals = await manager.resume_restored_work(kernel._restart_request)

    assert totals == {"pending": 0, "turns": 0, "delayed": 1, "unconfirmed": 0}
    assert calls == [], "Core restores the schedule; the Worker is not asked"
    restored = scheduler.records[0]
    assert restored["id"] == "d1"
    assert restored["created_at"] == 1_700_000_000.0
    assert restored["due_at"] == due_at
    assert restored["request_metadata"]["agent_stop_epoch"] == 1
    assert restored["request_metadata"]["owner_id"] == "42"
    assert _manifests(tmp_path) == []


@pytest.mark.asyncio
async def test_a_delayed_message_the_scheduler_rejects_stays_unconfirmed(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    kernel.scheduler = _DelayScheduler(accept=False)
    entry = {"id": "d1", "prompt": "later", "due_at": 1_900_000_000.0, "record": {}}
    _worker(handle, tmp_path, {"delayed": [entry]})
    _resuming(handle)

    manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)
    totals = await manager.resume_restored_work(kernel._restart_request)

    assert totals == {"pending": 0, "turns": 0, "delayed": 0, "unconfirmed": 1}
    written = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert written["agents"]["zelda"]["delayed"] == [entry]


@pytest.mark.asyncio
async def test_only_the_rejected_delayed_message_stays_unconfirmed(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True

    class _PartialScheduler:
        """Accepts the first delayed record and refuses the second."""

        def __init__(self):
            self.restored: list[str] = []

        async def restore_delayed_message(self, record):
            if record.get("id") != "d1":
                return None
            self.restored.append(str(record.get("id")))
            return dict(record)

    scheduler = _PartialScheduler()
    kernel.scheduler = scheduler
    restored = {"id": "d1", "prompt": "still due", "due_at": 1_900_000_000.0, "record": {}}
    refused = {"id": "d2", "prompt": "later", "due_at": 1_900_000_100.0, "record": {}}
    _worker(handle, tmp_path, {"delayed": [restored, refused]})
    _resuming(handle)

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)
    totals = await manager.resume_restored_work(kernel._restart_request)

    # One delayed message came back, one did not: exactly one is unconfirmed,
    # and only the one that did not come back stays recorded.
    assert totals == {"pending": 0, "turns": 0, "delayed": 1, "unconfirmed": 1}
    reply = manager.receipts.get(accepted["record"]["id"])
    assert reply["resume"] == {
        "pending": 0,
        "turns": 0,
        "delayed": 1,
        "unconfirmed": 1,
    }
    # The final notice reports all four numbers off that same receipt.
    summary = ui_language.tr("reboot.resume_summary", locale="en", **reply["resume"])
    assert "1 delayed message(s)" in summary
    assert "1 unconfirmed" in summary
    assert scheduler.restored == ["d1"]
    written = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    agent = written["agents"]["zelda"]
    assert agent["delayed"] == [refused]
    assert agent["unconfirmed"] == []


@pytest.mark.asyncio
async def test_an_unfinished_record_stops_the_cutover_and_is_kept(
    tmp_path, monkeypatch
):
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    queued = {"request_id": "req-1", "chat_id": 42, "prompt": "queued"}
    seen: list[str] = []
    # The stop armed the record and wrote it, but never finished: no evidence.
    _worker(handle, tmp_path, {"pending": [queued], "phase": "recording"}, seen=seen)

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_capture_unconfirmed"
    assert seen == ["/stop"]
    assert not kernel.shutdown_event.is_set()
    assert kernel._restart_request is None
    # The queued request could not go back, and the capture itself is unknown:
    # two different facts, both kept.
    assert record["resume"]["unconfirmed"] == 2
    assert _capture_file(tmp_path, accepted["record"]["id"]).exists()
    manifest = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    unknown = manifest["agents"]["zelda"]["unknown"]
    assert unknown[0]["reason"] == "capture_incomplete"
    assert unknown[0]["entry"]["pending"][0]["prompt"] == "queued"


@pytest.mark.asyncio
async def test_an_unfinished_record_still_hands_back_the_turn_it_recorded(
    tmp_path, monkeypatch
):
    """Regression: a turn written down before the stop died must be re-run.

    The stop writes the turn before it interrupts it and finishes the record
    last, so a stop that died in between left real, already-removed work behind
    a file that says ``recording``.  Unknown is not "nothing to restore".
    """
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    turn = {
        "request_id": "req-turn",
        "chat_id": 42,
        "session_id": "s1",
        "prompt": "review card 88e3b4ff",
        "source": "hal",
        "summary": "review",
        "context_generation": 1,
    }
    seen: list[str] = []
    _worker(handle, tmp_path, {"interrupted": [turn], "phase": "recording"}, seen=seen)
    calls = _resuming(handle)

    accepted = manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] == "rejected"
    assert record["reason"] == "force_capture_unconfirmed"
    assert seen == ["/stop"]
    assert calls and calls[0]["interrupted"][0]["prompt"] == "review card 88e3b4ff"
    assert record["resume"]["turns"] == 1, "the removed turn is re-run"
    manifest = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    unknown = manifest["agents"]["zelda"]["unknown"][0]
    assert unknown["reason"] == "capture_incomplete"
    assert unknown["entry"]["interrupted"][0]["prompt"] == "review card 88e3b4ff"


@pytest.mark.asyncio
async def test_one_unreachable_worker_does_not_abandon_the_other_targets(
    tmp_path, monkeypatch
):
    """Regression: one dead Worker stopped the whole 29-target force reboot."""
    kernel = _Kernel(names=("zelda", "sunny", "mira"))
    kernel.paths = SimpleNamespace(bridge_home=tmp_path)
    kernel.shutdown_event = asyncio.Event()
    kernel._restart_request = None
    manager = RebootManager(kernel, None)
    stopped: list[str] = []
    for handle in kernel.runtimes[:2]:
        handle.client.metadata["is_generating"] = True
        _worker(handle, tmp_path, seen=stopped)
    dead = kernel.runtimes[2]
    dead.client.metadata["is_generating"] = True

    async def unavailable(*_args, **_kwargs):
        raise TimeoutError("worker did not answer")

    dead.client.call = unavailable

    accepted = manager.submit(
        {
            "mode": "max",
            "force": True,
            "request_key": "force-unreachable",
            "origin": {"chat_id": 42, "actor_id": "42", "thread_id": 7},
            "locale": "en",
        }
    )
    await asyncio.sleep(0.3)

    record = manager.receipts.get(accepted["record"]["id"])
    assert record["status"] != "rejected", record.get("reason")
    assert stopped == ["/stop", "/stop"], "the reachable Agents are still stopped"
    assert kernel.shutdown_event.is_set()
    assert kernel._restart_request["operation_id"] == accepted["record"]["id"]
    manifest = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert manifest["agents"]["mira"]["unknown"][0]["reason"] == "target_unavailable"
    assert "zelda" not in manifest["agents"], "a stopped Agent with no work is not unknown"
    assert record["unknown_targets"] == ["mira"], "the receipt names the Agent to check"


@pytest.mark.asyncio
async def test_a_stop_that_was_only_not_awaited_still_gets_its_late_work_back(
    tmp_path, monkeypatch
):
    """Regression: Core giving up on the /stop reply is not the stop finishing.

    The manager completed the hand-back from a mid-flight record while the
    Worker was still draining the queue, so the request that stop removed one
    moment later reached neither the manifest nor the queue.  The record is read
    again once the stop comes to rest, and what it really took is put back once.
    """
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_FORCE_SETTLE_POLL_SECONDS",
        0.01,
        raising=False,
    )
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    handle.client.metadata["queue_depth"] = 1
    release = asyncio.Event()
    calls = _resuming(handle)
    queued = {
        "request_id": "req-late",
        "chat_id": 42,
        "prompt": "queued while stopping",
    }

    async def arm(operation_id, **_kwargs):
        return {"armed": True, "operation_id": str(operation_id), "durable": True}

    async def execute(text, *, source_channel, session_metadata=None, **_kwargs):
        operation_id = str((session_metadata or {}).get("_hashi_reboot_operation_id"))
        # The stop is inside its drain: armed, nothing removed yet.
        _write_capture(tmp_path, operation_id, handle.name, {"phase": "recording"})

        async def drain():
            await release.wait()
            _write_capture(tmp_path, operation_id, handle.name, {"pending": [queued]})
            handle.client.metadata["is_generating"] = False
            handle.client.metadata["queue_depth"] = 0

        asyncio.ensure_future(drain())
        raise TimeoutError("request 'runtime.slash' exceeded 1.0s")

    handle.arm_reboot_capture = arm
    handle.execute_slash_command = execute

    accepted = manager.submit({**request, "force": True})
    operation_id = accepted["record"]["id"]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while loop.time() < deadline:
        record = manager.receipts.get(operation_id)
        if record and record.get("status") == "rejected":
            break
        await asyncio.sleep(0.01)

    record = manager.receipts.get(operation_id)
    assert record["reason"] == "force_capture_unconfirmed"
    assert calls == [], "a mid-flight record was handed back as if it were final"

    release.set()
    settle_deadline = loop.time() + 5.0
    while loop.time() < settle_deadline:
        current = manager.receipts.get(operation_id) or {}
        if current.get("late_restore"):
            break
        await asyncio.sleep(0.02)

    assert calls, (
        "the request the stop removed after its reply timed out was never handed back"
    )
    assert [item["prompt"] for item in calls[-1]["pending"]] == [
        "queued while stopping"
    ]
    record = manager.receipts.get(operation_id)
    assert record["late_restore"]["zelda"]["pending"] == 1
    assert _capture_file(tmp_path, operation_id).exists() is False


@pytest.mark.asyncio
async def test_a_stop_that_never_settles_leaves_its_record_instead_of_guessing(
    tmp_path, monkeypatch
):
    """A stop that never comes to rest is unknown, not restored: its record stays
    on disk and the Agent stays named instead of a snapshot being called final."""
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_FORCE_SETTLE_POLL_SECONDS",
        0.01,
        raising=False,
    )
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_FORCE_SETTLE_TIMEOUT_SECONDS",
        0.05,
        raising=False,
    )
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    calls = _resuming(handle)
    recorded = {
        "request_id": "req-partial",
        "chat_id": 42,
        "prompt": "recorded but not final",
    }

    async def arm(operation_id, **_kwargs):
        return {"armed": True, "operation_id": str(operation_id), "durable": True}

    async def execute(text, *, source_channel, session_metadata=None, **_kwargs):
        operation_id = str((session_metadata or {}).get("_hashi_reboot_operation_id"))
        # Written by the stop before it removed anything, and still growing.
        _write_capture(
            tmp_path,
            operation_id,
            handle.name,
            {"pending": [recorded], "phase": "recording"},
        )
        raise TimeoutError("request 'runtime.slash' exceeded 1.0s")

    handle.arm_reboot_capture = arm
    handle.execute_slash_command = execute

    accepted = manager.submit({**request, "force": True})
    operation_id = accepted["record"]["id"]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while loop.time() < deadline:
        record = manager.receipts.get(operation_id)
        if record and record.get("status") == "rejected":
            break
        await asyncio.sleep(0.01)
    assert calls == [], "an unconfirmed snapshot was handed back as final"
    watchers = list(getattr(manager, "_settle_tasks", {}).values())
    assert watchers, "the stop that never answered was not watched"
    await asyncio.gather(*watchers)

    assert _capture_file(tmp_path, operation_id).exists()
    record = manager.receipts.get(operation_id)
    assert record["late_restore"]["zelda"]["reason"] == "stop_never_settled"
    manifest = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert manifest["agents"]["zelda"]["unknown"][0]["reason"] == "stop_unsettled"


@pytest.mark.asyncio
async def test_a_timed_out_stop_whose_record_is_final_still_cuts_over(
    tmp_path, monkeypatch
):
    """Only a record that can still grow is deferred: a stop that already finished
    writing must not be turned into an unknown just because its reply was late."""
    kernel, manager, request = _setup(tmp_path, monkeypatch)
    handle = kernel.runtimes[0]
    handle.client.metadata["is_generating"] = True
    handle.client.metadata["queue_depth"] = 1
    calls = _resuming(handle)
    queued = {
        "request_id": "req-done",
        "chat_id": 42,
        "prompt": "already drained",
    }

    async def arm(operation_id, **_kwargs):
        return {"armed": True, "operation_id": str(operation_id), "durable": True}

    async def execute(text, *, source_channel, session_metadata=None, **_kwargs):
        operation_id = str((session_metadata or {}).get("_hashi_reboot_operation_id"))
        handle.client.metadata["is_generating"] = False
        handle.client.metadata["queue_depth"] = 0
        _write_capture(tmp_path, operation_id, handle.name, {"pending": [queued]})
        raise TimeoutError("request 'runtime.slash' exceeded 1.0s")

    handle.arm_reboot_capture = arm
    handle.execute_slash_command = execute

    manager.submit({**request, "force": True})
    await asyncio.sleep(0.25)

    assert kernel.shutdown_event.is_set()
    assert not getattr(manager, "_settle_tasks", {}), (
        "a finished record was treated as in flight"
    )
    assert calls == [], "a stop that finished is not handed back a second time"
    assert kernel._restart_request["resume_manifest"] == str(
        _manifests(tmp_path)[0]
    )
    manifest = json.loads(_manifests(tmp_path)[0].read_text(encoding="utf-8"))
    assert manifest["agents"]["zelda"]["pending"][0]["prompt"] == "already drained"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "manifest_fault"),
    [
        ("zelda", None),
        ("sunny", None),
        ("zelda", "read"),
        ("zelda", "invalid"),
        ("zelda", "write"),
        ("zelda", "unavailable"),
    ],
)
async def test_two_stops_settling_together_keep_each_others_work(
    tmp_path, monkeypatch, failing, manifest_fault
):
    """Regression: the stop that settled last erased the other Agent's work.

    Both stops were still running when the cutover was abandoned, and both wrote
    their final record afterwards.  The Agent that finished last rewrote the
    manifest from the copy it had read before awaiting its Worker: the request
    the other Agent could not get back disappeared from the manifest, while the
    receipt still counted it and the summary claimed nothing was left.
    """
    kernel, manager, request = _setup(tmp_path, monkeypatch, names=("zelda", "sunny"))
    monkeypatch.setattr(
        "orchestrator.reboot_manager.REBOOT_FORCE_SETTLE_POLL_SECONDS",
        0.01,
        raising=False,
    )
    if manifest_fault == "unavailable":
        monkeypatch.setattr(
            "orchestrator.reboot_manager.REBOOT_FORCE_SETTLE_TIMEOUT_SECONDS", 1.0
        )
    succeeding = "sunny" if failing == "zelda" else "zelda"
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []
    queued = {
        name: {
            "request_id": f"req-{name}",
            "chat_id": 42,
            "prompt": f"{name} queued",
        }
        for name in ("zelda", "sunny")
    }

    def install(handle):
        name = handle.name
        handle.client.metadata["is_generating"] = True
        handle.client.metadata["queue_depth"] = 1

        async def arm(operation_id, **_kwargs):
            return {"armed": True, "operation_id": str(operation_id), "durable": True}

        async def execute(text, *, source_channel, session_metadata=None, **_kwargs):
            operation_id = str(
                (session_metadata or {}).get("_hashi_reboot_operation_id")
            )
            # The stop is inside its drain: armed, nothing removed yet.
            _write_capture(tmp_path, operation_id, name, {"phase": "recording"})
            raise TimeoutError("request 'runtime.slash' exceeded 1.0s")

        async def resume(pending=(), *, interrupted=(), operation_id="", **_kw):
            calls.append(name)
            if name == failing:
                # Wait until the other Agent is inside its own hand-back, so the
                # Agent that finishes last is the one whose merge must not
                # overwrite what is already recorded.
                await entered.wait()
                raise RuntimeError(f"{name} could not restore its work")
            entered.set()
            await release.wait()
            return {"pending_resumed": len(pending), "turns_resumed": 0}

        handle.arm_reboot_capture = arm
        handle.execute_slash_command = execute
        handle.resume_after_reboot = resume

    for handle in kernel.runtimes:
        install(handle)

    accepted = manager.submit({**request, "mode": "max", "force": True})
    operation_id = accepted["record"]["id"]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while loop.time() < deadline:
        record = manager.receipts.get(operation_id)
        if record and record.get("status") == "rejected":
            break
        await asyncio.sleep(0.01)
    record = manager.receipts.get(operation_id)
    assert record["reason"] == "force_capture_unconfirmed"
    assert calls == [], "a mid-flight record was handed back as if it were final"

    for name, entry in queued.items():
        _write_capture(tmp_path, operation_id, name, {"pending": [entry]})

    deadline = loop.time() + 5.0
    while loop.time() < deadline:
        record = manager.receipts.get(operation_id) or {}
        if failing in (record.get("late_restore") or {}):
            break
        await asyncio.sleep(0.02)
    assert failing in (record.get("late_restore") or {}), (
        "the stop that settled first was never handed back"
    )

    manifest_path = _manifests(tmp_path)[0]
    if manifest_fault:
        before = manifest_path.read_bytes()
        before_summary = record["resume"]
        capture_paths = [_capture_file(tmp_path, operation_id, name) for name in queued]
        captures = {path: path.read_bytes() for path in capture_paths}
        fault_seen = asyncio.Event()
        read_text = type(manifest_path).read_text
        write_manifest = manager._write_resume_manifest

        def faulty_read(path, *args, **kwargs):
            if path == manifest_path and manifest_fault in {"read", "invalid", "unavailable"}:
                fault_seen.set()
                if manifest_fault == "invalid":
                    return json.dumps({"operation_id": operation_id, "agents": []})
                raise PermissionError("manifest temporarily locked")
            return read_text(path, *args, **kwargs)

        def faulty_write(*args, **kwargs):
            if manifest_fault == "write":
                fault_seen.set()
                raise PermissionError("manifest temporarily locked")
            return write_manifest(*args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(type(manifest_path), "read_text", faulty_read)
            fault.setattr(manager, "_write_resume_manifest", faulty_write)
            release.set()
            await asyncio.wait_for(fault_seen.wait(), 2)
            if manifest_fault == "unavailable":
                await asyncio.wait_for(
                    manager._settle_tasks[f"{operation_id}|{succeeding}"], 3
                )
            assert manifest_path.exists(), "a read error erased the recovery manifest"
            assert manifest_path.read_bytes() == before
            assert {path: path.read_bytes() for path in captures} == captures
            receipt = manager.receipts.get(operation_id)
            assert receipt["resume"] == before_summary
            if manifest_fault == "unavailable":
                outcome = receipt["late_restore"][succeeding]
                assert outcome["pending"] == 1
                assert outcome["manifest_recorded"] is False
                assert calls.count(succeeding) == 1
                return
    else:
        release.set()

    deadline = loop.time() + 5.0
    while loop.time() < deadline:
        record = manager.receipts.get(operation_id) or {}
        if succeeding in (record.get("late_restore") or {}):
            break
        await asyncio.sleep(0.02)

    late = record.get("late_restore") or {}
    assert late[failing]["unconfirmed"] == 1
    assert late[succeeding]["pending"] == 1
    assert calls.count(succeeding) == 1, "a manifest retry re-dispatched accepted work"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert [item["request_id"] for item in manifest["agents"][failing]["pending"]] == [
        f"req-{failing}"
    ], "work another Agent had already reported missing was erased"
    assert succeeding not in manifest["agents"]
    assert record["resume"]["unconfirmed"] == 1, (
        "the operation reported nothing left while work was still recorded"
    )


def test_parser_accepts_force_alongside_delay():
    from orchestrator.runtime_reboot import parse_request

    assert parse_request("max delay=15 force") == (
        "max",
        {"delay_seconds": 900.0, "force": True},
    )
    assert parse_request("max force delay") == ("max", {"delay_seconds": 1800.0, "force": True})
    assert parse_request("max bogus") == (None, {})
# HASHI-Fingerprint: hfp_a098c810a7a4475282a2b62e57f1b229
