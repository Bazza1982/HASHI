"""Replay guard: no interleaving while a refused batch is replayed.

Two boundaries the peer's protocol exposes:

* While a refused batch is being replayed in order, a fresh ``send`` must not
  slip between the refused frame and the frames already on the wire, which
  would arrive as ``1 -> 3 -> 2``.
* A write that fails mid-replay means the relay can no longer carry the
  session; the stream must go unusable and health must drop instead of
  reporting a healthy relay.
"""

from __future__ import annotations

import asyncio
import unittest

from remote import relay_route, relay_stream


class ReplayGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sent: list[dict] = []
        self.gate = asyncio.Event()
        self.hold = False
        self.fail = False

        async def send(frame: dict) -> None:
            self.sent.append(frame)
            if self.fail:
                raise ConnectionError("relay socket went away")
            if self.hold and frame.get("sequence") == 2:
                await self.gate.wait()

        self.health: list[str] = []
        self.stream = relay_stream.RelayStream(
            peer="peer-b", send_frame=send, on_health=self.health.append
        )

    async def _open(self) -> None:
        await self.stream.open("req-1")
        await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-1",
                "window": 32,
                "request_id": "req-1",
            }
        )
        self.sent.clear()

    async def _refuse(self, code: str, sequence: int) -> None:
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.handle_frame(
                {"v": 1, "type": "error", "code": code, "sequence": sequence}
            )
        self.assertEqual(caught.exception.code, relay_route.REASON_RELAY_BACKLOG)
        self.assertTrue(caught.exception.retryable)

    async def test_a_send_during_the_replay_cannot_jump_the_queue(self) -> None:
        """Frame 3 must wait until frames 1 and 2 have both been replayed."""
        await self._open()
        await self.stream.send(b"one")
        await self.stream.send(b"two")
        await self._refuse(relay_route.REASON_RELAY_BACKLOG, 1)

        self.hold = True
        replay = asyncio.ensure_future(self.stream.retry_refused())
        await asyncio.sleep(0.05)

        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.send(b"three")
        self.assertEqual(caught.exception.code, "relay_replay_in_progress")
        self.assertTrue(caught.exception.retryable)

        self.gate.set()
        self.assertEqual(await replay, 1)
        self.assertEqual([frame["sequence"] for frame in self.sent], [1, 2, 1, 2])
        self.assertFalse(self.stream._replaying)
        self.assertEqual(await self.stream.send(b"three"), 3)
        self.assertEqual([frame["sequence"] for frame in self.sent], [1, 2, 1, 2, 3])

    async def test_a_failing_write_during_the_replay_leaves_the_relay_unusable(
        self,
    ) -> None:
        """A broken write makes the stream closed and unhealthy, never ok."""
        await self._open()
        await self.stream.send(b"one")
        await self.stream.send(b"two")
        await self._refuse(relay_route.REASON_RELAY_BACKLOG, 1)
        self.fail = True

        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.retry_refused()

        self.assertEqual(caught.exception.code, "relay_stream_unavailable")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
        self.assertEqual(self.stream.health_state(), "unavailable")
        self.assertFalse(self.stream.healthy())
        self.assertIn("unavailable", self.health)
        self.assertFalse(self.stream._replaying)
        with self.assertRaises(relay_stream.RelayStreamError):
            await self.stream.retry_refused()


if __name__ == "__main__":
    unittest.main()
