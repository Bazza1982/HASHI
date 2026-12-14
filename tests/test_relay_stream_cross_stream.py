"""A frame that names another stream must never touch the live one (PR #439, 3B).

After a stream is replaced, frames written for the old stream can still arrive.
An acknowledgement for the old stream must not clear the pending frame of the
new one, and a close for the old stream must not close the new one.
"""

from __future__ import annotations

import base64
import unittest

from remote import relay_stream


async def _noop(frame):
    return None


class CrossStreamFrames(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.health: list[str] = []
        self.stream = relay_stream.RelayStream(
            peer="peer-a",
            send_frame=_noop,
            on_health=lambda state: self.health.append(state),
        )
        await self.stream.open("req-1")
        await self.stream.handle_frame(
            {"type": "relay_open", "request_id": "req-1", "stream_id": "s1"}
        )
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        # The peer closed s1 and opened s2 in its place.
        await self.stream.handle_frame(
            {"type": "relay_close", "stream_id": "s1", "reason": "peer"}
        )
        await self.stream.handle_frame(
            {"type": "relay_open", "incoming": True, "stream_id": "s2"}
        )
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s2")
        await self.stream.send(b"first frame of s2")
        self.assertIn(1, self.stream._pending)

    async def test_a_late_ack_of_the_old_stream_keeps_the_new_pending_frame(self):
        result = await self.stream.handle_frame(
            {"type": "relay_ack", "stream_id": "s1", "sequence": 1}
        )

        self.assertEqual(result.get("action"), "ignored")
        self.assertIn(1, self.stream._pending)
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)

    async def test_a_late_close_of_the_old_stream_leaves_the_new_one_open(self):
        generation = self.stream._generation
        result = await self.stream.handle_frame(
            {"type": "relay_close", "stream_id": "s1", "reason": "peer"}
        )

        self.assertEqual(result.get("action"), "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s2")
        self.assertEqual(self.stream._generation, generation)
        self.assertEqual(self.stream.health_state(), "ok")

    async def test_a_late_data_frame_of_the_old_stream_is_ignored_not_fatal(self):
        inbound = len(self.stream._inbound)
        result = await self.stream.handle_frame(
            {
                "type": "relay_data",
                "stream_id": "s1",
                "sequence": 9,
                "data": base64.b64encode(b"late").decode("ascii"),
            }
        )

        self.assertEqual(result.get("action"), "ignored")
        self.assertEqual(len(self.stream._inbound), inbound)
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.health_state(), "ok")


if __name__ == "__main__":
    unittest.main()
