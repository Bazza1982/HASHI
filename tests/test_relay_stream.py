"""Protocol behaviour of the Exchange relay stream client (3B)."""

from __future__ import annotations

import base64
import unittest

from remote import relay_route, relay_stream


class RelayStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sent: list[dict] = []

        async def send(frame):
            self.sent.append(frame)

        self.stream = relay_stream.RelayStream(peer="peer-b", send_frame=send)

    async def _open(self) -> None:
        await self.stream.open("req-1")
        await self.stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32, "request_id": "req-1"}
        )
        self.sent.clear()

    # -- opening --------------------------------------------------------

    async def test_open_asks_the_server_for_the_exact_peer(self) -> None:
        await self.stream.open("req-1")
        self.assertEqual(
            self.sent,
            [
                {
                    "v": 1,
                    "type": "relay_open",
                    "request_id": "req-1",
                    "to_instance": "peer-b",
                }
            ],
        )

    async def test_health_is_unavailable_until_the_server_confirms(self) -> None:
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)
        await self.stream.open("req-1")
        # Still only asked, not opened.
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)
        await self.stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32, "request_id": "req-1"}
        )
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_OK)
        self.assertEqual(self.stream.route_sample(), "ok")

    # -- sending --------------------------------------------------------

    async def test_data_is_base64_sequenced_and_held_until_acked(self) -> None:
        await self._open()
        sequence = await self.stream.send(b"\x00\x01payload")

        self.assertEqual(sequence, 1)
        (frame,) = self.sent
        self.assertEqual(frame["type"], "relay_data")
        self.assertEqual(frame["stream_id"], "s-1")
        self.assertEqual(frame["sequence"], 1)
        self.assertEqual(base64.b64decode(frame["data"]), b"\x00\x01payload")

        await self.stream.handle_frame(
            {"v": 1, "type": "relay_ack", "stream_id": "s-1", "sequence": 1}
        )
        self.assertEqual(self.stream.stats["acked"], 1)

    async def test_a_frame_that_can_never_fit_is_refused_before_sending(self) -> None:
        await self._open()
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.send(b"x" * relay_route.MAX_RELAY_FRAME_BYTES)
        self.assertEqual(caught.exception.code, relay_route.REASON_RELAY_FRAME)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(self.sent, [])

    async def test_a_full_window_is_refused_as_backpressure(self) -> None:
        await self._open()
        for _ in range(relay_route.MAX_RELAY_QUEUE):
            await self.stream.send(b"x")
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.send(b"y")
        self.assertEqual(caught.exception.code, relay_route.REASON_RELAY_BACKLOG)
        self.assertTrue(caught.exception.retryable)

    async def test_server_backpressure_keeps_the_stream_open(self) -> None:
        await self._open()
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.handle_frame(
                {"v": 1, "type": "error", "code": "RELAY_BACKPRESSURE", "sequence": 1}
            )
        self.assertEqual(caught.exception.code, relay_route.REASON_RELAY_BACKLOG)
        self.assertTrue(caught.exception.retryable)
        # Pressure is not a disconnect: the channel is still the healthy path.
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_OK)

    # -- closing and revocation -----------------------------------------

    async def test_a_close_frame_drops_health_immediately(self) -> None:
        await self._open()
        result = await self.stream.handle_frame(
            {"v": 1, "type": "relay_close", "stream_id": "s-1", "reason": "idle"}
        )
        self.assertEqual(result["action"], "closed")
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)

    async def test_a_revoked_grant_closes_and_reports_unavailable(self) -> None:
        await self._open()
        seen: list[str] = []
        self.stream._on_health = seen.append
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.handle_frame(
                {"v": 1, "type": "error", "code": "RELAY_GRANT_REVOKED"}
            )
        self.assertEqual(caught.exception.code, "RELAY_GRANT_REVOKED")
        self.assertEqual(seen, ["unavailable"])
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)

    async def test_close_reports_the_server_the_stream_we_opened(self) -> None:
        await self._open()
        await self.stream.close("done")
        self.assertEqual(
            self.sent,
            [
                {
                    "v": 1,
                    "type": "relay_close",
                    "stream_id": "s-1",
                    "reason": "done",
                }
            ],
        )
        self.assertEqual(self.stream.health_state(), relay_stream.HEALTH_UNAVAILABLE)

    # -- inbound --------------------------------------------------------

    async def test_inbound_data_is_acked_and_drained(self) -> None:
        await self._open()
        result = await self.stream.handle_frame(
            {
                "v": 1,
                "type": "relay_data",
                "stream_id": "s-1",
                "sequence": 7,
                "data": base64.b64encode(b"hello").decode("ascii"),
            }
        )
        self.assertEqual(result, {"action": "delivered", "sequence": 7, "size": 5})
        self.assertEqual(self.stream.drain_inbound(), [b"hello"])
        self.assertEqual(self.sent[-1]["type"], "relay_ack")
        self.assertEqual(self.sent[-1]["sequence"], 7)

    async def test_an_unknown_frame_type_is_refused(self) -> None:
        await self._open()
        with self.assertRaises(relay_stream.RelayStreamError) as caught:
            await self.stream.handle_frame({"v": 1, "type": "relay_magic"})
        self.assertEqual(caught.exception.code, "relay_stream_frame_unknown")

    # -- backpressure and reopening -------------------------------------

    async def test_backpressure_keeps_the_stream_and_the_sequence_for_a_retry(self) -> None:
        for code in ("RELAY_BACKPRESSURE", relay_route.REASON_RELAY_BACKLOG):
            with self.subTest(code=code):
                sent: list[dict] = []

                async def record(frame):
                    sent.append(frame)

                stream = relay_stream.RelayStream(peer="peer-b", send_frame=record)
                await stream.open("req-1")
                await stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32, "request_id": "req-1"}
                )
                self.assertEqual(await stream.send(b"payload"), 1)
                sent.clear()

                with self.assertRaises(relay_stream.RelayStreamError) as caught:
                    await stream.handle_frame(
                        {"v": 1, "type": "error", "code": code, "sequence": 1}
                    )
                self.assertEqual(
                    caught.exception.code, relay_route.REASON_RELAY_BACKLOG
                )
                self.assertTrue(caught.exception.retryable)
                self.assertEqual(stream.state, relay_stream.STATE_OPEN)
                self.assertEqual(stream.health_state(), relay_stream.HEALTH_OK)

                # A fresh send must not skip past the number the peer kept.
                with self.assertRaises(relay_stream.RelayStreamError) as blocked:
                    await stream.send(b"next")
                self.assertEqual(
                    blocked.exception.code, relay_route.REASON_RELAY_BACKLOG
                )

                # The retry goes out as frame 1 again, with the original bytes.
                self.assertEqual(await stream.retry_refused(), 1)
                (frame,) = sent[-1:]
                self.assertEqual(frame["type"], "relay_data")
                self.assertEqual(frame["sequence"], 1)
                self.assertEqual(base64.b64decode(frame["data"]), b"payload")

                # Once retried, the next fresh frame takes the next number.
                self.assertEqual(await stream.send(b"next"), 2)

    async def test_reopening_the_stream_starts_the_sequence_over(self) -> None:
        sent: list[dict] = []

        async def record(frame):
            sent.append(frame)

        stream = relay_stream.RelayStream(peer="peer-b", send_frame=record)
        await stream.open("req-1")
        await stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32, "request_id": "req-1"}
        )
        self.assertEqual(await stream.send(b"first"), 1)
        await stream.handle_frame(
            {"v": 1, "type": "relay_ack", "stream_id": "s-1", "sequence": 1}
        )
        self.assertEqual(await stream.send(b"left-unacked"), 2)
        await stream.handle_frame(
            {
                "v": 1,
                "type": "relay_data",
                "stream_id": "s-1",
                "sequence": 9,
                "data": base64.b64encode(b"stale").decode("ascii"),
            }
        )
        await stream.close("done")
        self.assertEqual(stream.state, relay_stream.STATE_CLOSED)

        await stream.open("req-2")
        await stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-2", "window": 32, "request_id": "req-2"}
        )

        # The peer expects frame 1 on the new stream.
        self.assertEqual(await stream.send(b"again"), 1)
        self.assertEqual(sent[-1]["stream_id"], "s-2")
        self.assertEqual(sent[-1]["sequence"], 1)
        # Neither the unacknowledged frame nor the received queue survived.
        self.assertEqual(list(stream._pending), [1])
        self.assertEqual(stream.drain_inbound(), [])


class ProtocolNameTests(unittest.TestCase):
    def test_both_spellings_are_accepted(self) -> None:
        self.assertTrue(
            relay_stream.protocol_advertised((relay_route.RELAY_PROTOCOL_STREAM,))
        )
        self.assertTrue(
            relay_stream.protocol_advertised((relay_stream.EXCHANGE_RELAY_PROTOCOL,))
        )
        self.assertTrue(relay_stream.protocol_advertised(("encrypted_relay_v1",)))

    def test_the_real_exchange_name_reaches_the_coordinator(self) -> None:
        # 3A1 compared against one literal; the server advertises the other.
        from remote import relay_session

        self.assertTrue(relay_session.capability_advertised(("relay_stream_v1",)))

    def test_unrelated_or_empty_capabilities_are_refused(self) -> None:
        self.assertFalse(relay_stream.protocol_advertised(("connectivity_coordination_v1",)))
        self.assertFalse(relay_stream.protocol_advertised(()))
        self.assertFalse(relay_stream.protocol_advertised(None))
        self.assertFalse(relay_stream.protocol_advertised(42))


if __name__ == "__main__":
    unittest.main()
