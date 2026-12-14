"""Concurrent replay boundaries.

Two orderings the relay protocol cannot survive:

* A second ``retry_refused`` while the first batch is still on the wire would
  clear the recycle guard early, letting a fresh ``send`` slip between the
  frames the peer is waiting for.
* A ``close`` that lands inside a batch must stop the remaining frames:
  ``relay_data(1) -> relay_close -> relay_data(2)`` is never acceptable.
"""

from __future__ import annotations

import asyncio
import unittest

from remote import relay_route, relay_stream


class _Harness:
    """A stream whose next write can be held open by the test."""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.health: list[str] = []
        self.holdup: asyncio.Event | None = None
        self.stream = relay_stream.RelayStream(
            peer="peer-b",
            send_frame=self._send,
            on_health=self.health.append,
        )

    async def _send(self, frame: dict) -> None:
        self.frames.append(dict(frame))
        if self.holdup is not None:
            event, self.holdup = self.holdup, None
            await event.wait()

    async def open(self) -> None:
        await self.stream.open("req-1")
        await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-1",
                "request_id": "req-1",
            }
        )

    async def refuse(self, sequence: int) -> None:
        try:
            await self.stream.handle_frame(
                {
                    "v": 1,
                    "type": "error",
                    "code": relay_route.REASON_RELAY_BACKLOG,
                    "sequence": sequence,
                }
            )
        except relay_stream.RelayStreamError:
            pass


class ConcurrentReplayTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_second_replay_cannot_take_the_batch(self) -> None:
        harness = _Harness()
        await harness.open()
        await harness.stream.send(b"one")
        await harness.refuse(1)

        gate = asyncio.Event()
        harness.holdup = gate
        first = asyncio.create_task(harness.stream.retry_refused())
        await asyncio.sleep(0)  # the first batch is blocked on its write

        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await harness.stream.retry_refused()
        self.assertEqual(caught.exception.code, "relay_replay_in_progress")
        self.assertTrue(caught.exception.retryable)

        gate.set()
        self.assertEqual(await first, 1)
        # The guard is released once the batch finishes: a later frame may go.
        self.assertEqual(await harness.stream.send(b"after"), 2)

    async def test_a_close_inside_a_batch_stops_the_rest(self) -> None:
        harness = _Harness()
        await harness.open()
        await harness.stream.send(b"one")
        await harness.stream.send(b"two")
        await harness.refuse(1)

        harness.frames.clear()
        gate = asyncio.Event()
        harness.holdup = gate
        replay = asyncio.create_task(harness.stream.retry_refused())
        await asyncio.sleep(0)  # relay_data(1) is out; its write is held

        await harness.stream.close("closed mid-batch")
        gate.set()
        await replay

        sequences = [
            frame["sequence"]
            for frame in harness.frames
            if frame.get("type") == "relay_data"
        ]
        self.assertEqual(sequences, [1], "no frame may follow the close")
        self.assertEqual(harness.stream.health_state(), "unavailable")


if __name__ == "__main__":
    unittest.main()
