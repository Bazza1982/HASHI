"""Refusals of an open request must name the request they end.

An error frame without a stream id refuses the open request named on it. A
late refusal of a request this side already abandoned must not end the attempt
that is still running, and a refusal that does match must leave ``opening`` so
the caller's retry can actually reach the peer (PR #439, 3B).
"""

from __future__ import annotations

import unittest

from remote import relay_stream


class OpenRefusals(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.health: list[str] = []
        self.sent: list[dict] = []

        async def send_frame(frame):
            self.sent.append(dict(frame))

        self.stream = relay_stream.RelayStream(
            peer="peer-a",
            send_frame=send_frame,
            on_health=lambda state: self.health.append(state),
        )

    def _opens(self) -> list[str]:
        return [
            str(frame.get("request_id"))
            for frame in self.sent
            if frame.get("type") == "relay_open"
        ]

    async def test_a_late_refusal_of_an_abandoned_request_is_ignored(self):
        await self.stream.open("req-1")
        await self.stream.close()
        await self.stream.open("req-2")
        # The replacement waits for its own receipt: no stream id exists yet.
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)

        result = await self.stream.handle_frame(
            {
                "type": "error",
                "code": "RECIPIENT_UNAVAILABLE",
                "request_id": "req-1",
            }
        )

        self.assertEqual(result["action"], "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)
        self.assertEqual(self.stream._open_request_id, "req-2")
        # The transfer that is still running keeps its receipt.
        await self.stream.handle_frame(
            {"type": "relay_open", "request_id": "req-2", "stream_id": "s2"}
        )
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s2")

    async def test_a_matching_refusal_ends_the_attempt_so_open_can_retry(self):
        await self.stream.open("req-1")

        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.handle_frame(
                {
                    "type": "error",
                    "code": "RECIPIENT_UNAVAILABLE",
                    "request_id": "req-1",
                }
            )

        self.assertEqual(caught.exception.code, "RECIPIENT_UNAVAILABLE")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
        self.assertIsNone(self.stream._open_request_id)

        # The retry has to reach the peer, not return early while still opening.
        await self.stream.open("req-2")
        self.assertEqual(self._opens(), ["req-1", "req-2"])

    async def test_a_refused_open_frame_ends_the_attempt_for_every_backlog_code(self):
        for code in ("RELAY_BACKPRESSURE", "relay_backlog_budget"):
            with self.subTest(code=code):
                self.sent.clear()
                async def send_again(frame, _sent=self.sent):
                    _sent.append(dict(frame))

                self.stream = relay_stream.RelayStream(
                    peer="peer-a",
                    send_frame=send_again,
                    on_health=self.health.append,
                )
                await self.stream.open("req-1")

                with self.assertRaises(relay_stream.RelayStreamError) as caught:
                    await self.stream.handle_frame(
                        {"type": "error", "code": code, "request_id": "req-1"}
                    )

                self.assertTrue(caught.exception.retryable)
                self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
                self.assertIsNone(self.stream._open_request_id)
                await self.stream.open("req-2")
                self.assertEqual(self._opens(), ["req-1", "req-2"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
