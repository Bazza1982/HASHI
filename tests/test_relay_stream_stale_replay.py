"""A repaired refusal window may still draw one late out-of-order answer.

Timing: frame 1 is refused for backpressure, frame 2 was already on the wire and
comes back as INVALID_RELAY_SEQUENCE. The caller retries at once, which replays
1 then 2 and closes the window. The peer's report about the older copy of
frame 2 can still arrive afterwards: it must be consumed, not taken for a new
fault that drops the stream. A second such report, or one after the frame was
acknowledged, is a real fault again.
"""

from __future__ import annotations

import unittest

from remote import relay_route, relay_stream


class StaleRefusalReplayTests(unittest.IsolatedAsyncioTestCase):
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
        with self.assertRaises(relay_stream.RelayStreamError):
            await self.stream.handle_frame(
                {"v": 1, "type": "error", "code": code, "sequence": sequence}
            )

    async def _open_window(self) -> None:
        """Frames 1 and 2 out, 1 refused for backpressure, 2 overtaken."""
        await self._open()
        await self.stream.send(b"one")
        await self.stream.send(b"two")
        self.sent.clear()
        await self._refuse(relay_route.REASON_RELAY_BACKLOG, 1)
        await self._refuse(relay_stream.CODE_INVALID_SEQUENCE, 2)

    async def _replay(self) -> None:
        self.sent.clear()
        replayed = await self.stream.retry_refused()
        self.assertEqual(replayed, 1)
        self.assertEqual([frame["sequence"] for frame in self.sent], [1, 2])
        self.assertIsNone(self.stream._refused_sequence)

    async def test_a_late_invalid_sequence_for_a_replayed_frame_is_consumed(self) -> None:
        await self._open_window()
        await self._replay()
        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "error",
                "code": relay_stream.CODE_INVALID_SEQUENCE,
                "sequence": 2,
            }
        )
        self.assertEqual(result.get("action"), "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertTrue(self.stream.healthy())

    async def test_a_second_late_answer_still_drops_the_stream(self) -> None:
        await self._open_window()
        await self._replay()
        await self.stream.handle_frame(
            {
                "v": 1,
                "type": "error",
                "code": relay_stream.CODE_INVALID_SEQUENCE,
                "sequence": 2,
            }
        )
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

    async def test_an_ack_retires_the_expected_stale_answer(self) -> None:
        await self._open_window()
        await self._replay()
        result = await self.stream.handle_frame(
            {"v": 1, "type": "relay_ack", "stream_id": "s-1", "sequence": 2}
        )
        self.assertEqual(result.get("action"), "acked")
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


if __name__ == "__main__":
    unittest.main()
