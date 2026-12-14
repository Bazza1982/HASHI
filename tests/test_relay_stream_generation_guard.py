"""Stream-generation guard around the relay writer (3B).

A write that errors or is cancelled must only take down the stream it belongs
to. A stream that was closed or replaced in the meantime keeps its state.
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


class RelayGenerationGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.health: list[str] = []
        self.sender = _Sender()
        self.stream = relay_stream.RelayStream(
            peer="peer-b",
            send_frame=self.sender,
            on_health=lambda state: self.health.append(state),
        )

    async def _open(self, request_id: str = "req-1", stream_id: str = "s-1") -> None:
        await self.stream.open(request_id)
        await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": stream_id,
                "window": 32,
                "request_id": request_id,
            }
        )
        assert self.stream.state == relay_stream.STATE_OPEN

    async def test_a_late_write_of_the_old_stream_leaves_the_new_stream_alone(self) -> None:
        await self._open("req-1", "s-1")
        self.sender.gate = asyncio.Event()
        late = asyncio.ensure_future(self.stream.send(b"first"))
        await asyncio.sleep(0)

        # The old stream is replaced while its write is still on the wire.
        await self.stream.close("replaced")
        await self._open("req-2", "s-2")

        self.sender.error = ConnectionError("write failed")
        self.sender.gate.set()
        with self.assertRaises(relay_stream.RelayStreamError):
            await late

        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s-2")
        self.assertEqual(self.stream.health_state(), "ok")

    async def test_a_cancelled_write_closes_the_stream_it_belongs_to(self) -> None:
        await self._open()
        self.sender.gate = asyncio.Event()
        task = asyncio.ensure_future(self.stream.send(b"payload"))
        await asyncio.sleep(0)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
        self.assertEqual(self.stream.health_state(), "unavailable")
        self.assertEqual(self.health[-1], "unavailable")

    async def test_a_failed_open_leaves_the_stream_reopenable(self) -> None:
        self.sender.error = ConnectionError("open failed")
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.open("req-1")
        self.assertEqual(caught.exception.code, "relay_stream_unavailable")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)

        # A second open must be allowed: the stream is closed, not opening.
        self.sender.error = None
        await self._open("req-2", "s-2")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)

    async def test_a_failed_send_degrades_the_stream_at_once(self) -> None:
        await self._open()
        self.sender.error = OSError("broken pipe")
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.send(b"payload")
        self.assertEqual(caught.exception.code, "relay_stream_unavailable")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
        self.assertEqual(self.stream.health_state(), "unavailable")
        self.assertEqual(self.health[-1], "unavailable")
