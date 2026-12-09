"""Round-7 regressions for card 1a56b422 (PR #387).

P1 ``deliver_shadow_inbox()`` answered ``None`` both for "not a Shadow agent"
   and for "the recipient's watcher is offline".  The caller therefore
   continued into ordinary runtime scheduling and reported the delivery
   ``scheduled`` although no inbox file existed.  Offline now raises
   ``ShadowInboxOffline``, and the ingress caller turns it into the retryable
   ``ExchangeIngressUnavailable`` so the row stays ``accepted`` for recovery.

P2 the transport's stop flag alone could not separate a stop from a later
   ``start()`` (which clears the same event), so the waiters queued before the
   stop resumed on the next run.  Schedule tasks are now bound to the run
   generation and ``stop()`` reclaims them.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from orchestrator.exchange_shadow import (
    ShadowInboxOffline,
    deliver_shadow_inbox,
    shadow_inbox_dir,
)
from remote import exchange_transport as ET

REPO = Path(__file__).resolve().parents[1]

DELIVERY = {
    "message_id": "mid-1",
    "recipient": {"agent_id": "angie"},
    "agent": "angie",
    "request_id": "req-1",
    "received_at": "2026-12-09T03:00:00Z",
    "is_retry": False,
    "silent": True,
}


def _root(tmp_path: Path, *, backend: str = "shadow") -> Path:
    root = tmp_path / "hashi"
    (root / "state").mkdir(parents=True, exist_ok=True)
    document = {
        "agents": [
            {
                "name": "angie",
                "type": "flex",
                "active_backend": backend,
                "allowed_backends": [backend],
                "workspace_dir": "workspaces/reviewer",
                "extra": {},
            }
        ]
    }
    (root / "agents.json").write_text(json.dumps(document), encoding="utf-8")
    return root


def _inbox(root: Path) -> Path:
    inbox = shadow_inbox_dir(root, "angie")
    assert inbox is not None
    inbox.mkdir(parents=True, exist_ok=True)
    return inbox


def _write_presence(inbox: Path) -> None:
    payload = {
        "state": "listening",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "pid": os.getpid(),
    }
    (inbox / ".presence.json").write_text(json.dumps(payload), encoding="utf-8")


class OfflineShadowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_a_non_shadow_recipient_still_answers_none(self) -> None:
        root = _root(self.tmp, backend="her-v2")
        self.assertIsNone(
            deliver_shadow_inbox(root, DELIVERY, "prompt", identity="k1")
        )

    def test_an_offline_shadow_is_not_reported_as_not_shadow(self) -> None:
        root = _root(self.tmp)
        inbox = _inbox(root)
        with self.assertRaises(ShadowInboxOffline):
            deliver_shadow_inbox(root, DELIVERY, "prompt", identity="k1")
        self.assertEqual(list(inbox.glob("message_*.md")), [])

    def test_a_live_shadow_writes_once_and_reuses_the_file(self) -> None:
        root = _root(self.tmp)
        inbox = _inbox(root)
        _write_presence(inbox)
        first = deliver_shadow_inbox(root, DELIVERY, "prompt", identity="k1")
        self.assertIsNotNone(first)
        self.assertTrue((inbox / str(first)).exists())
        again = deliver_shadow_inbox(root, DELIVERY, "prompt", identity="k1")
        self.assertEqual(again, first)
        self.assertEqual(len(list(inbox.glob("message_*.md"))), 1)

    def test_the_ingress_never_schedules_an_offline_shadow(self) -> None:
        source = (REPO / "orchestrator" / "exchange_ingress.py").read_text(
            encoding="utf-8"
        )
        offline = source.index("except ShadowInboxOffline as exc:")
        refused = source.index("raise ExchangeIngressUnavailable", offline)
        scheduled = source.index("self.inbox.mark_scheduled", refused)
        self.assertLess(refused, scheduled)
        self.assertIn(
            "Shadow inbox watcher is offline:", source[refused:scheduled]
        )


class GenerationGateTests(unittest.IsolatedAsyncioTestCase):
    def _transport(self, generation: int):
        transport = object.__new__(ET.ExchangeTransport)
        transport._stop_event = asyncio.Event()
        transport._run_generation = generation
        transport._schedule_tasks = set()
        return transport

    async def test_a_waiter_from_a_stopped_run_never_resumes_after_start(self) -> None:
        transport = self._transport(generation=2)
        calls: list[str] = []

        async def slot(*, prompt: str, evidence) -> None:
            calls.append(prompt)

        transport._schedule_acked_slot = slot  # type: ignore[assignment]
        await transport._schedule_acked(prompt="stale", evidence={}, generation=1)
        self.assertEqual(calls, [], "a waiter of an older run started work")
        # a later start(): the same event is cleared, the generation advances
        transport._run_generation = 3
        transport._stop_event.clear()
        await transport._schedule_acked(prompt="stale", evidence={}, generation=1)
        self.assertEqual(calls, [], "start() let a stale waiter resume")
        await transport._schedule_acked(
            prompt="fresh", evidence={}, generation=3
        )
        self.assertEqual(calls, ["fresh"])

    async def test_a_stopped_run_refuses_even_its_own_generation(self) -> None:
        transport = self._transport(generation=4)
        calls: list[str] = []

        async def slot(*, prompt: str, evidence) -> None:
            calls.append(prompt)

        transport._schedule_acked_slot = slot  # type: ignore[assignment]
        transport._stop_event.set()
        await transport._schedule_acked(prompt="current", evidence={}, generation=4)
        self.assertEqual(calls, [])

    async def test_stop_reclaims_the_schedule_tasks_of_this_instance(self) -> None:
        transport = object.__new__(ET.ExchangeTransport)
        transport._stop_event = asyncio.Event()
        transport._run_generation = 1
        transport._schedule_tasks = set()
        transport._ready_event = asyncio.Event()
        transport._ws = None
        transport._task = None
        transport._routes_supported = False
        transport._routes_stale = False
        transport._fail_waiters = lambda _code: None  # type: ignore[assignment]
        blocker = asyncio.Event()

        async def queued() -> None:
            await blocker.wait()

        waiter = asyncio.create_task(queued())
        transport._schedule_tasks.add(waiter)
        try:
            await transport.stop()
            # cancellation is delivered on the next loop iteration
            await asyncio.sleep(0)
            self.assertEqual(transport._schedule_tasks, set())
            self.assertTrue(waiter.cancelled() or waiter.done())
        finally:
            blocker.set()
            await asyncio.gather(waiter, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
