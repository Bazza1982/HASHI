"""LAN Direct, round 6: one verifiable source, and no direct plane without it.

Round 4/5 review (P1): ``_lan_peer()`` concatenated ``X-Forwarded-For``,
``Forwarded`` and ``X-Real-IP`` and took the last parsed value, so a caller
could smuggle a private address into one format while the proxy appended its
own into another; and with *no* trusted proxies configured a loopback proxy
header was still believed. Negotiate fell back on an empty peer, but the
redeem path only ran its LAN check when the peer was non-empty.
"""

import pathlib
import unittest

from orchestrator.desktop_api import _forwarded_chain, _lan_peer

ROOT = pathlib.Path(__file__).resolve().parents[1]


class _Request:
    def __init__(self, remote, headers=None):
        self.remote = remote
        self.headers = headers or {}


class _Api:
    def __init__(self, trusted=""):
        self.lan_direct_trusted_proxies = trusted


class SourceIsUnique(unittest.TestCase):
    def test_a_request_without_forwarding_headers_is_judged_on_its_transport(self):
        self.assertEqual(_lan_peer(_Request("192.168.0.55"), None), "192.168.0.55")
        self.assertEqual(_lan_peer(_Request("127.0.0.1"), None), "127.0.0.1")

    def test_without_a_trusted_proxy_a_forwarded_header_is_unknown(self):
        """The defect: an unconfigured deployment still believed the header."""
        request = _Request("127.0.0.1", {"X-Forwarded-For": "192.168.0.77"})
        self.assertEqual(_lan_peer(request, None), "")
        self.assertEqual(_lan_peer(request, _Api("")), "")

    def test_a_forwarder_that_is_not_trusted_leaves_the_source_unknown(self):
        request = _Request("192.168.0.9", {"X-Forwarded-For": "192.168.0.77"})
        self.assertEqual(_lan_peer(request, _Api("192.168.0.254")), "")

    def test_a_trusted_proxy_speaks_for_the_right_most_hop(self):
        request = _Request("127.0.0.1", {"X-Forwarded-For": "192.168.0.77, 203.0.113.9"})
        self.assertEqual(_lan_peer(request, _Api("127.0.0.1")), "203.0.113.9")

    def test_header_formats_that_disagree_are_unknown_instead_of_merged(self):
        """Two formats, different last hop: neither value can be trusted."""
        request = _Request(
            "127.0.0.1",
            {"X-Forwarded-For": "192.168.0.77", "X-Real-IP": "203.0.113.9"},
        )
        self.assertEqual(_forwarded_chain(request), [])
        self.assertEqual(_lan_peer(request, _Api("127.0.0.1")), "")

    def test_formats_that_agree_keep_the_longest_chain(self):
        request = _Request(
            "127.0.0.1",
            {"X-Forwarded-For": "198.51.100.4, 203.0.113.9", "X-Real-IP": "203.0.113.9"},
        )
        self.assertEqual(_forwarded_chain(request), ["198.51.100.4", "203.0.113.9"])
        self.assertEqual(_lan_peer(request, _Api("127.0.0.1")), "203.0.113.9")

    def test_the_forwarded_header_is_parsed_on_its_own(self):
        request = _Request(
            "127.0.0.1",
            {"Forwarded": 'for="[2001:db8::7]:4431";proto=https, for=192.0.2.60'},
        )
        self.assertEqual(_forwarded_chain(request), ["2001:db8::7", "192.0.2.60"])
        self.assertEqual(_lan_peer(request, _Api("127.0.0.1")), "192.0.2.60")


class RedeemRefusesAnUnknownSource(unittest.TestCase):
    def test_the_stream_refuses_before_the_token_is_verified(self):
        source = (ROOT / "orchestrator" / "desktop_api.py").read_text(encoding="utf-8")
        start = source.index("async def lan_direct_stream")
        end = source.find("\ndef ", start + 10)
        body = source[start : end if end != -1 else len(source)]
        guard = body.index("lan_direct_source_unknown")
        self.assertLess(guard, body.index("verify_lan_direct("))
        self.assertIn("peer=peer,", body)
        self.assertNotIn("_lan_peer(request, api),", body)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
