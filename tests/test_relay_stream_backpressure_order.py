"""Backpressure replay: refused frames only, in the peer's order.

Two timings the peer's protocol allows:

* A frame it already received (waiting for its ack) is not a refused frame, so
  a later refusal must not make us replay the earlier one.
* A frame sent behind a refused one comes back as an invalid sequence while the
  peer still waits for the refused one; that is the same window, not a fault.
"""

from __future__ import annotations

import base64
import unittest

from remote import relay_route, relay_stream


class BackpressureOrderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sent: list[dict] = []

        async def send(frame):
            self.sent.append(frame)

        self.stream = relay_stream.RelayStream(peer="peer-b", send_frame=send)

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

    async def test_a_frame_waiting_for_its_ack_is_not_replayed(self) -> None:
        """Frame 1 was received; only the refused frame 2 goes out again."""
        await self._open()
        await self.stream.send(b"one")
        await self.stream.send(b"two")

        # The peer received frame 1 and refuses frame 2 for pressure: frame 1
        # is unacknowledged but in the peer's hands, so it must not be replayed.
        await self._refuse(relay_route.REASON_RELAY_BACKLOG, 2)
        self.assertEqual(self.stream._refused_sequence, 2)

        self.sent.clear()
        self.assertEqual(await self.stream.retry_refused(), 2)
        self.assertEqual([frame["sequence"] for frame in self.sent], [2])
        self.assertEqual(
            [base64.b64decode(frame["data"]) for frame in self.sent], [b"two"]
        )
        self.assertIsNone(self.stream._refused_sequence)

    async def test_an_out_of_order_frame_during_recovery_keeps_the_stream(self) -> None:
        """Frame 2 refused as out of order while frame 1 is the refused one."""
        await self._open()
        await self.stream.send(b"one")
        await self.stream.send(b"two")

        await self._refuse("relay_backlog_budget", 1)
        self.assertEqual(self.stream._refused_sequence, 1)

        # The peer still waits for frame 1, so frame 2 comes back as an invalid
        # sequence: the stream must stay open and both frames replay in order.
        await self._refuse(relay_stream.CODE_INVALID_SEQUENCE, 2)
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertTrue(self.stream.healthy())
        self.assertEqual(self.stream._refused_sequence, 1)
        self.assertIn(2, self.stream._pending)

        self.sent.clear()
        self.assertEqual(await self.stream.retry_refused(), 1)
        self.assertEqual([frame["sequence"] for frame in self.sent], [1, 2])
        self.assertEqual(
            [base64.b64decode(frame["data"]) for frame in self.sent], [b"one", b"two"]
        )
        self.assertIsNone(self.stream._refused_sequence)

    async def test_an_invalid_sequence_without_recovery_still_closes(self) -> None:
        """No refused frame waiting: an out-of-order answer is a real fault."""
        await self._open()
        await self.stream.send(b"one")
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.handle_frame(
                {
                    "v": 1,
                    "type": "error",
                    "code": relay_stream.CODE_INVALID_SEQUENCE,
                    "sequence": 2,
                }
            )
        self.assertEqual(caught.exception.code, relay_stream.CODE_INVALID_SEQUENCE)
        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
        self.assertFalse(self.stream.healthy())
