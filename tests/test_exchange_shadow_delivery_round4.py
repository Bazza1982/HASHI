"""Round-4 regressions: Shadow acceptance without a runtime, file identity, bounds.

Review points (card 1a56b422, round 3):
  P1 a pure Shadow recipient has no runtime, so ``/accept`` rejected the public
     delivery before the scheduling branch could ever run;
  P1 the inbox path was re-resolved without the HASHI root, so a relative
     ``inbox_dir`` landed under the process working directory;
  P1 file dedupe keyed on ``_safe_id(message_id)`` (32 chars), so two different
     deliveries with a shared prefix collapsed into one file;
  P2 one unbounded task per ACKed message.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.exchange_shadow import deliver_shadow_inbox, shadow_inbox_dir
from tests.test_exchange_shadow_schedule import _shadow_ingress  # real service fixture


def _listen(inbox) -> None:
    """Stand in for a working Shadow watcher: it publishes a live marker."""
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    (inbox / ".presence.json").write_text(
        json.dumps({"state": "processing", "updated_at": stamp}), encoding="utf-8"
    )


def _shadow_root(tmp_path: Path, *, inbox: str | None) -> Path:
    root = tmp_path / "hashi"
    (root / "state").mkdir(parents=True, exist_ok=True)
    extra = {"inbox_dir": inbox} if inbox is not None else {}
    document = {
        "agents": [
            {
                "name": "angie",
                "type": "flex",
                "active_backend": "shadow",
                "allowed_backends": ["shadow"],
                "workspace_dir": None,
                "extra": extra,
            }
        ]
    }
    (root / "agents.json").write_text(json.dumps(document), encoding="utf-8")
    resolved = shadow_inbox_dir(root, "angie")
    if resolved is not None:
        _listen(resolved)
    return root


def test_a_pure_shadow_delivery_is_accepted_without_any_runtime(tmp_path):
    """The public delivery must be accepted even though no runtime exists at all."""

    service, delivery, prompt, evidence, runtimes, inbox = _shadow_ingress(tmp_path)
    runtimes.clear()  # pure Shadow: nothing was ever running for this agent

    accepted = service.accept(evidence=evidence, prompt=prompt)
    assert accepted.state == "accepted"

    scheduled = asyncio.run(service.schedule(evidence=evidence, prompt=prompt))

    assert scheduled.state == "scheduled"
    assert getattr(scheduled, "run_id", None) is None
    files = sorted(Path(inbox).glob("message_*.md"))
    assert len(files) == 1
    assert str(delivery["message_id"])[:16] in files[0].read_text(encoding="utf-8")


def test_file_identity_separates_different_deliveries(tmp_path):
    """Two deliveries sharing a 32-character prefix keep one file each."""

    root = _shadow_root(tmp_path, inbox="state/inboxes/angie")
    delivery = {"recipient": {"agent_id": "angie"}, "message_id": "m" * 40}
    shared_prefix = "a" * 32

    first = deliver_shadow_inbox(root, delivery, "first", identity=shared_prefix + "1")
    second = deliver_shadow_inbox(root, delivery, "second", identity=shared_prefix + "2")

    assert first is not None and second is not None
    assert first != second
    inbox_dir = root / "state" / "inboxes" / "angie"
    assert len(sorted(inbox_dir.glob("message_*.md"))) == 2

    # A retry of the same delivery must reuse its file, not add a third.
    retried = deliver_shadow_inbox(root, delivery, "first", identity=shared_prefix + "1")
    assert retried == first
    assert len(sorted(inbox_dir.glob("message_*.md"))) == 2


def test_a_relative_inbox_dir_resolves_under_the_instance_root(tmp_path):
    """A relative inbox_dir must land under the HASHI root, not the working directory."""

    root = _shadow_root(tmp_path, inbox="state/inboxes/angie")

    resolved = shadow_inbox_dir(root, "angie")

    assert resolved == (root / "state" / "inboxes" / "angie").resolve()
    assert resolved.is_relative_to(root.resolve())


def test_background_scheduling_is_bounded_and_drops_queued_work_on_shutdown():
    """At most SCHEDULE_CONCURRENCY requests run; cancelled waiters never run."""

    # Imported here so the other cases still discriminate on old code, where
    # this module symbol does not exist yet.
    from remote.exchange_transport import (
        SCHEDULE_CONCURRENCY,
        ExchangeTransport,
        _schedule_slots,
    )

    gate = asyncio.Event()
    state = {"running": 0, "peak": 0, "started": 0}

    async def _slot(self, *, prompt, evidence):  # stands in for the real request
        state["running"] += 1
        state["started"] += 1
        state["peak"] = max(state["peak"], state["running"])
        try:
            await gate.wait()
        finally:
            state["running"] -= 1

    fake = SimpleNamespace(
        _schedule_acked_slot=lambda **kw: _slot(fake, **kw),
        _stop_event=asyncio.Event(),
        _run_generation=0,
    )

    async def _drive():
        tasks = [
            asyncio.create_task(ExchangeTransport._schedule_acked(fake, prompt="p", evidence={}))
            for _ in range(SCHEDULE_CONCURRENCY + 3)
        ]
        for _ in range(5):
            await asyncio.sleep(0)
        peak = state["peak"]
        queued = state["started"]
        for task in tasks:
            task.cancel()
        gate.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        return peak, queued

    peak, queued = asyncio.run(_drive())

    assert SCHEDULE_CONCURRENCY >= 1
    assert peak == SCHEDULE_CONCURRENCY, f"peak concurrency {peak}"
    assert queued == SCHEDULE_CONCURRENCY, "waiting work must not have started"
    # The bound is a module-level semaphore, not a per-call object.
    assert isinstance(_schedule_slots(), asyncio.Semaphore)
