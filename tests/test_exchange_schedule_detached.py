"""Regression: PAO scheduling must not block the Exchange receive loop.

Round 2 review (PR #387) found that awaiting the local ``/schedule`` response
inline, after the durable ACK, delays the accept + ACK of the next delivery
queued on the same connection, and that the wait grows with the schedule
budget.  These cases pin the detached scheduling contract:

* the delivery path spawns ``_schedule_acked`` instead of awaiting the post;
* two detached schedules run concurrently (a hung one cannot order the other);
* a failed schedule is swallowed and logged, because Workbench owns the
  recovery loop for an already-ACKed row;
* the recovery warning now carries the exception message, which is what makes
  the Shadow ``accepted`` stall diagnosable from logs.
"""

import asyncio
import io
import pathlib
import re
import types
import unittest

from remote import exchange_transport as ET

ROOT = pathlib.Path(ET.__file__).resolve().parents[1]


def _source(rel: str) -> str:
    return io.open(ROOT / rel, encoding="utf-8").read()


class ScheduleIsDetachedFromTheReceiveLoop(unittest.IsolatedAsyncioTestCase):
    def test_the_delivery_path_spawns_instead_of_awaiting_the_post(self) -> None:
        src = _source("remote/exchange_transport.py")

        self.assertIn("_schedule_acked", src)
        self.assertRegex(
            src,
            r"task = asyncio\.create_task\(\s*self\._schedule_acked\(",
            "the ACK branch must spawn _schedule_acked",
        )
        awaits = re.findall(
            r"await self\._post_ingress\(\s*\n\s*\"/api/bridge/exchange/schedule\"",
            src,
        )
        self.assertEqual(1, len(awaits))
        helper = src.split("async def _schedule_acked_slot(", 1)[1].split("async def ", 1)[0]
        self.assertIn('"/api/bridge/exchange/schedule"', helper)
        self.assertIn("_SCHEDULE_TASKS.add(task)", src)
        self.assertIn("task.add_done_callback(_SCHEDULE_TASKS.discard)", src)

    async def test_two_detached_schedules_run_concurrently(self) -> None:
        gate = asyncio.Event()
        started: list[str] = []

        async def post(path, *, prompt, evidence, timeout_total=0.0):
            started.append(prompt)
            if prompt == "slow":
                await gate.wait()
            return 200, {"ok": True}

        fake = types.SimpleNamespace(
            _post_ingress=post,
            _stop_event=asyncio.Event(),
            _run_generation=0,
        )
        # round 4: the bounded gate lives in _schedule_acked, the request in
        # _schedule_acked_slot.  Bind the slot so the fake exercises the real one.
        fake._schedule_acked_slot = lambda **kw: ET.ExchangeTransport._schedule_acked_slot(
            fake, **kw
        )

        slow = asyncio.create_task(
            ET.ExchangeTransport._schedule_acked(fake, prompt="slow", evidence={})
        )
        fast = asyncio.create_task(
            ET.ExchangeTransport._schedule_acked(fake, prompt="fast", evidence={})
        )

        await asyncio.wait_for(fast, timeout=2.0)
        self.assertFalse(
            slow.done(),
            "a hung schedule must not order a later one (both are detached)",
        )
        gate.set()
        await asyncio.wait_for(slow, timeout=2.0)
        self.assertEqual(["slow", "fast"], started)

    async def test_a_failed_schedule_is_swallowed_after_the_ack(self) -> None:
        async def post(path, *, prompt, evidence, timeout_total=0.0):
            raise ET.ExchangeTransportError("LOCAL_INGRESS_UNAVAILABLE", retryable=True)

        fake = types.SimpleNamespace(
            _post_ingress=post,
            _stop_event=asyncio.Event(),
            _run_generation=0,
        )
        # round 4: the bounded gate lives in _schedule_acked, the request in
        # _schedule_acked_slot.  Bind the slot so the fake exercises the real one.
        fake._schedule_acked_slot = lambda **kw: ET.ExchangeTransport._schedule_acked_slot(
            fake, **kw
        )
        with self.assertLogs(level="WARNING") as captured:
            await ET.ExchangeTransport._schedule_acked(fake, prompt="p", evidence={})
        self.assertTrue(
            any("Exchange inbox scheduling deferred" in line for line in captured.output),
            captured.output,
        )

    async def test_a_rejected_schedule_keeps_the_existing_warning(self) -> None:
        async def post(path, *, prompt, evidence, timeout_total=0.0):
            return 503, {"ok": False, "code": "LOCAL_INGRESS_UNAVAILABLE"}

        fake = types.SimpleNamespace(
            _post_ingress=post,
            _stop_event=asyncio.Event(),
            _run_generation=0,
        )
        # round 4: the bounded gate lives in _schedule_acked, the request in
        # _schedule_acked_slot.  Bind the slot so the fake exercises the real one.
        fake._schedule_acked_slot = lambda **kw: ET.ExchangeTransport._schedule_acked_slot(
            fake, **kw
        )
        with self.assertLogs(level="WARNING") as captured:
            await ET.ExchangeTransport._schedule_acked(fake, prompt="p", evidence={})
        self.assertTrue(
            any(
                "LOCAL_INGRESS_UNAVAILABLE" in line and "deferred" in line
                for line in captured.output
            ),
            captured.output,
        )


class RecoveryWarningNamesTheCause(unittest.TestCase):
    def test_the_recovery_warning_carries_the_exception_message(self) -> None:
        src = _source("orchestrator/exchange_ingress.py")
        self.assertIn("Exchange inbox item recovery deferred (%s: %s)", src)
        self.assertIn("str(exc)[:160]", src)


if __name__ == "__main__":
    unittest.main()
