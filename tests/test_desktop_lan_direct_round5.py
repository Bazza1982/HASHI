"""Round-5: a refused caller keeps its token, and the proxy chain is judged by
its right-most hop behind a trusted proxy."""

import io
import os
import re
import unittest

from orchestrator import desktop_api
from orchestrator.desktop_lan_direct import (
    LanDirectError,
    LanDirectPolicy,
    admit,
    negotiate,
    verify,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API_PATH = os.path.join(ROOT, "orchestrator", "desktop_api.py")
LAN = ["192.168.1.5"]


class Request(object):
    def __init__(self, remote, headers=None):
        self.remote = remote
        self.headers = headers or {}


def _issue(policy):
    answer = negotiate(
        policy,
        peer="192.168.1.10",
        session_id="session-1",
        target="desk-1",
        port=8730,
        addresses=LAN,
        endpoints={"pc": "wss://192.168.1.10:8730/api/v1/desktop/lan-direct/stream"}, target_id="pc",
    )
    if answer.get("mode") != "lan_direct":
        raise AssertionError("expected a direct token, got %r" % (answer,))
    return answer["token"]


class TokenSpendTest(unittest.TestCase):
    def setUp(self):
        self.policy = LanDirectPolicy(secret="x" * 32, clock=lambda: 1000.0)

    def test_verify_does_not_spend_so_a_refused_caller_can_retry(self):
        token = _issue(self.policy)
        claims = verify(
            self.policy, token=token, session_id="session-1", target="desk-1",
            peer="192.168.1.10", addresses=LAN,
        )
        self.assertEqual(claims.get("s"), "session-1")
        spent = admit(
            self.policy, token=token, session_id="session-1", target="desk-1",
            peer="192.168.1.10", addresses=LAN,
        )
        self.assertEqual(spent.get("s"), "session-1")

    def test_a_second_admit_is_still_a_replay(self):
        token = _issue(self.policy)
        admit(self.policy, token=token, session_id="session-1", target="desk-1",
              peer="192.168.1.10", addresses=LAN)
        with self.assertRaises(LanDirectError) as caught:
            admit(self.policy, token=token, session_id="session-1", target="desk-1",
                  peer="192.168.1.10", addresses=LAN)
        self.assertEqual(caught.exception.code, "lan_direct_token_replayed")

    def test_verify_still_refuses_an_off_lan_caller(self):
        token = _issue(self.policy)
        with self.assertRaises(LanDirectError) as caught:
            verify(self.policy, token=token, session_id="session-1", target="desk-1",
                   peer="203.0.113.9", addresses=LAN)
        self.assertEqual(caught.exception.code, "not_same_lan")


class PeerChainTest(unittest.TestCase):
    def test_the_right_most_hop_wins_over_a_spoofed_prefix(self):
        request = Request("127.0.0.1", {"X-Forwarded-For": "192.168.1.77, 203.0.113.9"})

        class Trusted(object):
            lan_direct_trusted_proxies = "127.0.0.1"

        self.assertEqual(desktop_api._lan_peer(request, Trusted()), "203.0.113.9")

    def test_an_untrusted_proxy_leaves_the_caller_unknown(self):
        request = Request("127.0.0.1", {"X-Forwarded-For": "192.168.1.77"})

        class Api(object):
            lan_direct_trusted_proxies = "10.9.9.9"

        self.assertEqual(desktop_api._lan_peer(request, Api()), "")

    def test_a_trusted_proxy_is_believed_at_its_last_hop(self):
        request = Request("127.0.0.1", {"Forwarded": "for=192.168.1.77;for=192.168.1.10"})

        class Api(object):
            lan_direct_trusted_proxies = "127.0.0.1"

        self.assertEqual(desktop_api._lan_peer(request, Api()), "192.168.1.10")

    def test_a_lan_client_cannot_spoof_a_hop_header(self):
        """A self-supplied chain from an unconfigured forwarder is unknown.

        Round 4/5 review: believing the transport address while ignoring the
        header still let a caller decide which of the two was used. The source
        is now unverifiable, so the direct plane is refused instead.
        """
        request = Request("192.168.1.42", {"X-Forwarded-For": "192.168.1.77"})
        self.assertEqual(desktop_api._lan_peer(request, None), "")

    def test_a_plain_local_process_has_no_forwarded_chain(self):
        request = Request("127.0.0.1")
        self.assertEqual(desktop_api._lan_peer(request, None), "127.0.0.1")


class StreamWiringTest(unittest.TestCase):
    def setUp(self):
        with io.open(API_PATH, "r", encoding="utf-8") as handle:
            self.source = handle.read()

    def test_verify_precedes_admit_in_the_stream(self):
        body = self.source[self.source.index("async def lan_direct_stream"):]
        body = body[: body.index("stream = web.WebSocketResponse")]
        self.assertLess(body.index("verify_lan_direct("), body.index("admit_lan_direct("))
        self.assertLess(
            body.index('"lan_direct_client_required"'), body.index("admit_lan_direct(")
        )
        self.assertLess(body.index("service._record("), body.index("admit_lan_direct("))

    def test_both_entry_points_share_the_peer_rule(self):
        # The stream resolves the peer once, refuses when it is unknown, and
        # hands the same value to verify and admit.
        self.assertEqual(len(re.findall(r"_lan_peer\(request, api\)", self.source)), 2)
        stream = self.source[self.source.index("async def lan_direct_stream"):]
        self.assertLess(stream.index("lan_direct_source_unknown"), stream.index("verify_lan_direct("))


if __name__ == "__main__":
    unittest.main()