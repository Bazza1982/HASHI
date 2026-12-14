"""A late open confirmation must never revive a stream we gave up on (3B)."""

from __future__ import annotations

import unittest

from remote import relay_stream


class StaleOpenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sent: list[dict] = []
        self.health: list[str] = []

        async def send(frame):
            self.sent.append(frame)

        self.stream = relay_stream.RelayStream(
            peer="peer-b", send_frame=send, on_health=self.health.append
        )

    async def test_a_confirmation_that_lands_after_close_keeps_the_stream_dead(self):
        await self.stream.open("req-1")
        await self.stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32, "request_id": "req-1"}
        )
        await self.stream.close()
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)

        result = await self.stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32, "request_id": "req-1"}
        )

        self.assertEqual(result["action"], "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_CLOSED)
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)
        self.assertEqual(self.health[-1], relay_stream.HEALTH_UNAVAILABLE)

    async def test_a_confirmation_for_another_request_is_ignored(self):
        await self.stream.open("req-1")

        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-9",
                "window": 32,
                "request_id": "req-0",
            }
        )

        self.assertEqual(result["action"], "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)
        self.assertIsNone(self.stream.stream_id)

    async def test_the_matching_confirmation_still_opens_the_stream(self):
        await self.stream.open("req-1")

        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-1",
                "window": 32,
                "request_id": "req-1",
            }
        )

        self.assertEqual(result["action"], "opened")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_OK)
