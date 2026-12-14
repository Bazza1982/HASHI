"""Closed loop: LAN direct, fall over to the encrypted relay, and come back.

Drives the real RouteCoordinator with the real RelayStream health, so the test
fails if either side stops agreeing about what "healthy relay" means.
"""

from __future__ import annotations

import unittest

from remote import relay_route, relay_session, relay_stream

PEER = "peer-b"
RELAY_TOKEN = "relay-token-independent"
HCHAT_TOKEN = "hchat-token"


class RelayFailoverLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # The coordinator lives per peer at module scope; leave no state behind.
        relay_session._COORDINATORS.pop(PEER, None)
        self.sent: list[dict] = []

        async def send(frame):
            self.sent.append(frame)

        self.stream = relay_stream.RelayStream(peer=PEER, send_frame=send)

    def _observe(self, lan_state: str) -> dict:
        return relay_session.observe_peer(
            PEER,
            lan_state=lan_state,
            relay_state=self.stream.route_sample(),
            capabilities=(relay_route.RELAY_PROTOCOL_STREAM,),
            relay_token=RELAY_TOKEN,
            hchat_token=HCHAT_TOKEN,
        )

    async def _open_relay(self) -> None:
        await self.stream.open("req-open")
        await self.stream.handle_frame(
            {"v": 1, "type": "relay_open", "stream_id": "s-1", "window": 32, "request_id": "req-open"}
        )

    # -- the loop -------------------------------------------------------

    async def test_lan_keeps_the_session_local_even_with_a_healthy_relay(self) -> None:
        await self._open_relay()
        decision = self._observe("ok")
        self.assertEqual(decision["route"], relay_route.DIRECT)
        self.assertEqual(decision["reason"], relay_route.REASON_DIRECT_OK)

    async def test_a_lost_lan_falls_over_to_the_healthy_relay(self) -> None:
        await self._open_relay()
        decision = self._observe("failed")
        self.assertEqual(decision["route"], relay_route.RELAY)
        self.assertEqual(decision["relay_state"], "ok")

    async def test_a_closed_relay_leaves_no_path_instead_of_a_dead_one(self) -> None:
        await self._open_relay()
        await self.stream.handle_frame(
            {"v": 1, "type": "relay_close", "stream_id": "s-1", "reason": "revoked"}
        )
        decision = self._observe("failed")
        self.assertEqual(decision["route"], relay_route.NO_ROUTE)
        self.assertEqual(decision["relay_state"], "unavailable")

    async def test_two_healthy_lan_samples_come_back_without_losing_the_session(self) -> None:
        await self._open_relay()
        self.assertEqual(self._observe("failed")["route"], relay_route.RELAY)
        held = self._observe("ok")
        self.assertEqual(held["route"], relay_route.RELAY)
        self.assertTrue(held["switch_back_pending"])
        back = self._observe("ok")
        self.assertEqual(back["route"], relay_route.DIRECT)
        self.assertEqual(back["reason"], relay_route.REASON_SWITCH_BACK)

    async def test_a_relay_that_died_hands_over_on_the_first_healthy_lan_sample(self) -> None:
        await self._open_relay()
        self.assertEqual(self._observe("failed")["route"], relay_route.RELAY)
        with self.assertRaises(relay_stream.RelayStreamError):
            await self.stream.handle_frame(
                {"v": 1, "type": "error", "code": "RELAY_GRANT_REVOKED"}
            )
        decision = self._observe("ok")
        self.assertEqual(decision["route"], relay_route.DIRECT)
        self.assertEqual(decision["reason"], relay_route.REASON_SWITCH_BACK)

    async def test_payloads_cross_the_relay_after_the_switch(self) -> None:
        await self._open_relay()
        self.assertEqual(self._observe("failed")["route"], relay_route.RELAY)
        self.sent.clear()
        sequence = await self.stream.send(b"encrypted-bytes")
        self.assertEqual(sequence, 1)
        self.assertEqual(self.sent[0]["type"], "relay_data")
        self.assertEqual(self.form_of(self.sent[0]["data"]), b"encrypted-bytes")

    @staticmethod
    def form_of(encoded: str) -> bytes:
        import base64

        return base64.b64decode(encoded)


if __name__ == "__main__":
    unittest.main()
