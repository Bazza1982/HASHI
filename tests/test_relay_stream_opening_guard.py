"""A stream that is still opening must not be killed by the stream it replaces.

The guard in ``handle_frame`` compares the frame's ``stream_id`` with the live
one. While the replacement stream waits for its own receipt the client has no
stream id yet, so the comparison must not be skipped: a late frame of the old
stream would otherwise close the stream that is about to open (PR #439, 3B).
"""

from __future__ import annotations

import unittest

from remote import relay_stream


async def _noop(frame):
    return None


class OpeningStreamGuard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.health: list[str] = []
        self.stream = relay_stream.RelayStream(
            peer="peer-a",
            send_frame=_noop,
            on_health=lambda state: self.health.append(state),
        )

    async def _establish_first_stream(self):
        await self.stream.open("req-1")
        await self.stream.handle_frame(
            {"type": "relay_open", "request_id": "req-1", "stream_id": "s1"}
        )
        self.assertEqual(self.stream.stream_id, "s1")

    async def test_a_late_close_of_the_old_stream_leaves_the_new_one_opening(self):
        await self._establish_first_stream()
        await self.stream.handle_frame(
            {"type": "relay_close", "stream_id": "s1", "reason": "peer"}
        )
        # The replacement is requested, not yet confirmed: no stream id exists.
        await self.stream.open("req-2")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)
        self.assertFalse(self.stream.stream_id)
        health_before = list(self.health)

        result = await self.stream.handle_frame(
            {"type": "relay_close", "stream_id": "s1", "reason": "peer"}
        )

        self.assertEqual(result.get("action"), "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)
        # The late close must not report a health change for the new attempt.
        self.assertEqual(self.health, health_before)

        receipt = await self.stream.handle_frame(
            {"type": "relay_open", "request_id": "req-2", "stream_id": "s2"}
        )

        self.assertEqual(receipt.get("action"), "opened")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s2")

    async def test_a_late_acknowledgement_of_the_old_stream_is_ignored_while_opening(self):
        await self._establish_first_stream()
        await self.stream.handle_frame(
            {"type": "relay_close", "stream_id": "s1", "reason": "peer"}
        )
        await self.stream.open("req-2")

        result = await self.stream.handle_frame(
            {"type": "relay_ack", "stream_id": "s1", "sequence": 1}
        )

        self.assertEqual(result.get("action"), "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)


if __name__ == "__main__":
    unittest.main()
