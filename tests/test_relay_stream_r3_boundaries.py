"""R3 boundaries: passive open notifications, dead-stream retries, ordered resend."""

from __future__ import annotations

import base64
import unittest

from remote import relay_route, relay_stream


class PassiveOpenTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_a_passive_notification_opens_the_stream_we_never_asked_for(self) -> None:
        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-9",
                "window": 8,
                "incoming": True,
            }
        )
        self.assertEqual(result["action"], "opened")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertEqual(self.stream.stream_id, "s-9")
        self.assertTrue(self.stream.healthy())
        self.assertEqual(await self.stream.send(b"first"), 1)

    async def test_a_passive_notification_starts_its_own_ordering_space(self) -> None:
        await self._open()
        self.assertEqual(await self.stream.send(b"one"), 1)
        await self.stream.close("done")
        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-9",
                "window": 8,
                "incoming": True,
            }
        )
        self.assertEqual(result["action"], "opened")
        self.assertEqual(list(self.stream._pending), [])
        self.assertEqual(self.stream._sequence, 0)
        self.assertEqual(await self.stream.send(b"again"), 1)

    async def test_a_passive_notification_never_replaces_a_carried_stream(self) -> None:
        await self._open()
        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-9",
                "window": 8,
                "incoming": True,
            }
        )
        self.assertEqual(result["action"], "ignored")
        self.assertEqual(self.stream.stream_id, "s-1")

    async def test_a_passive_notification_is_not_our_own_receipt(self) -> None:
        await self.stream.open("req-1")
        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_open",
                "stream_id": "s-9",
                "window": 8,
                "incoming": True,
            }
        )
        self.assertEqual(result["action"], "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)
        self.assertFalse(self.stream.healthy())

    async def test_an_active_receipt_without_our_request_id_is_ignored(self) -> None:
        await self.stream.open("req-1")
        result = await self.stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32}
        )
        self.assertEqual(result["action"], "ignored")
        self.assertEqual(self.stream.state, relay_stream.STATE_OPENING)
        self.assertFalse(self.stream.healthy())


class DeadStreamRetryTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_a_closed_stream_never_resends_a_refused_frame(self) -> None:
        await self._open()
        await self.stream.send(b"one")
        with self.assertRaises(relay_stream.RelayStreamError):
            await self.stream.handle_frame(
                {"v": 1, "type": "error", "code": "RELAY_BACKPRESSURE", "sequence": 1}
            )
        self.assertEqual(self.stream._refused_sequence, 1)

        await self.stream.close("done")
        self.assertIsNone(self.stream._refused_sequence)
        sent_before = len(self.sent)
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.retry_refused()
        self.assertEqual(caught.exception.code, "relay_stream_closed")
        self.assertEqual(len(self.sent), sent_before)

    async def test_a_refusal_behind_an_earlier_frame_resends_in_order(self) -> None:
        await self._open()
        self.assertEqual(await self.stream.send(b"one"), 1)
        self.assertEqual(await self.stream.send(b"two"), 2)
        for sequence in (1, 2):
            with self.assertRaises(relay_stream.RelayStreamError):
                await self.stream.handle_frame(
                    {
                        "v": 1,
                        "type": "error",
                        "code": relay_route.REASON_RELAY_BACKLOG,
                        "sequence": sequence,
                    }
                )
        # The later refusal names frame 2, but frame 1 is still owed the peer.
        self.assertEqual(self.stream.state, relay_stream.STATE_OPEN)
        self.assertTrue(self.stream.healthy())
        self.assertEqual(self.stream._refused_sequence, 1)

        self.sent.clear()
        self.assertEqual(await self.stream.retry_refused(), 1)
        self.assertEqual([frame["sequence"] for frame in self.sent], [1, 2])
        self.assertEqual(
            [base64.b64decode(frame["data"]) for frame in self.sent], [b"one", b"two"]
        )
        self.assertIsNone(self.stream._refused_sequence)
