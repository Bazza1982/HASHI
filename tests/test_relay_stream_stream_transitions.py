"""Stream transitions must each get their own generation (PR #439, 3B).

A remote close, a passive open and a local close all replace the stream. A write
left over from the stream that was replaced may fail later; it must not be able
to take down the stream that took its place.
"""

from __future__ import annotations

import asyncio
import unittest

from remote import relay_stream


class _Sender:
    """Controllable transport: block, fail or succeed per call."""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.gate: asyncio.Event | None = None
        self.error: BaseException | None = None
        self.block_types = {"relay_data"}

    async def __call__(self, frame: dict) -> None:
        self.frames.append(frame)
        if self.gate is not None and frame.get("type") in self.block_types:
            await self.gate.wait()
        if self.error is not None:
            raise self.error


class RelayStreamTransitionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.health: list[str] = []
        self.sender = _Sender()
        self.stream = relay_stream.RelayStream(
            peer="peer-b",
            send_frame=self.sender,
            on_health=lambda state: self.health.append(state),
        )
        await self.stream.open("req-1")
        await self.stream.handle_frame(
            {"type": "relay_open", "request_id": "req-1", "stream_id": "s1"}
        )
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s1")

    async def _start_blocked_write(self) -> asyncio.Task:
        self.sender.gate = asyncio.Event()
        self.sender.error = ConnectionError("peer hung up")
        task = asyncio.create_task(self.stream.send(b"payload"))
        await asyncio.sleep(0)
        self.assertEqual(self.sender.frames[-1]["type"], "relay_data")
        return task

    async def test_a_stream_adopted_after_a_remote_close_survives_the_old_write(self):
        """The old stream's late failure must not mark the adopted stream unavailable."""

        pending = await self._start_blocked_write()

        await self.stream.handle_frame(
            {"type": "relay_close", "stream_id": "s1", "reason": "peer"}
        )
        await self.stream.handle_frame(
            {"type": "relay_open", "incoming": True, "stream_id": "s2"}
        )
        self.assertEqual(self.stream.stream_id, "s2")

        self.sender.gate.set()
        with self.assertRaises(relay_stream.RelayStreamError):
            await pending

        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s2")
        self.assertEqual(self.stream.health_state(), "ok")

    async def test_a_remote_close_gives_the_next_stream_its_own_identity(self):
        before = self.stream._generation
        await self.stream.handle_frame(
            {"type": "relay_close", "stream_id": "s1", "reason": "peer"}
        )
        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
        self.assertGreater(self.stream._generation, before)

    async def test_close_advances_once_before_its_write_and_never_after(self):
        self.sender.gate = asyncio.Event()
        self.sender.block_types = {"relay_close"}
        before = self.stream._generation

        closing = asyncio.create_task(self.stream.close("done"))
        await asyncio.sleep(0)
        self.assertEqual(self.sender.frames[-1]["type"], "relay_close")
        self.assertEqual(self.stream._generation, before + 1)

        await self.stream.handle_frame(
            {"type": "relay_open", "incoming": True, "stream_id": "s2"}
        )
        adopted = self.stream._generation
        self.assertGreater(adopted, before + 1)

        self.sender.gate.set()
        await closing

        self.assertEqual(self.stream._generation, adopted)
        self.assertEqual(self.stream.stream_id, "s2")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
