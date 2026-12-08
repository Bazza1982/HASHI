"""Round-7 regressions: per-device endpoint identity, one LAN basis, safe URLs."""

import unittest

from orchestrator.desktop_lan_direct import (
    STREAM_PATH,
    LanDirectError,
    LanDirectPolicy,
    negotiate,
    target_endpoint,
    target_identity,
    verify,
)

TWO_DEVICES = {
    "dev-a": "wss://10.0.0.5:8443" + STREAM_PATH,
    "dev-b": "wss://10.0.0.6:8443" + STREAM_PATH,
}


class TargetIdentity(unittest.TestCase):
    def test_a_binding_with_a_device_is_keyed_by_the_device(self):
        # One instance, two desktops: instance_id must not shadow device_id,
        # otherwise both targets resolve to the same endpoint entry.
        first = target_identity({"instance_id": "inst-1", "device_id": "dev-a"})
        second = target_identity({"instance_id": "inst-1", "device_id": "dev-b"})
        self.assertEqual(first, "dev-a")
        self.assertEqual(second, "dev-b")
        self.assertNotEqual(first, second)

        table = dict(TWO_DEVICES)
        self.assertNotEqual(target_endpoint(table, first), target_endpoint(table, second))
        self.assertEqual(target_endpoint(table, second), (TWO_DEVICES["dev-b"], "10.0.0.6"))

    def test_an_instance_only_binding_still_resolves(self):
        self.assertEqual(target_identity({"instance_id": "inst-1"}), "inst-1")
        self.assertEqual(target_identity({}), "")


class EndpointUrls(unittest.TestCase):
    def test_a_malformed_endpoint_falls_back_instead_of_raising(self):
        broken = {"dev-a": "wss://[::1:8443/ws"}
        with self.assertRaises(LanDirectError) as caught:
            target_endpoint(broken, "dev-a")
        self.assertEqual(caught.exception.code, "lan_direct_wss_unconfigured")

        policy = LanDirectPolicy(secret="s3cret-for-tests")
        result = negotiate(
            policy,
            peer="10.0.0.7",
            session_id="sess-1",
            target="tgt-1",
            endpoints=broken,
            target_id="dev-a",
        )
        self.assertNotEqual(result.get("mode"), "lan_direct")
        self.assertEqual(result.get("reason"), "lan_direct_wss_unconfigured")
        self.assertNotIn("token", result)


class RedemptionBasis(unittest.TestCase):
    def test_a_client_next_to_the_target_passes_verification(self):
        policy = LanDirectPolicy(secret="s3cret-for-tests")
        token, _ttl = policy.mint(session_id="sess-1", target="tgt-1", owner="alice")

        claims = verify(
            policy,
            token=token,
            session_id="sess-1",
            target="tgt-1",
            peer="10.0.0.7",
            addresses=["10.0.0.6"],
        )
        self.assertEqual(claims["s"], "sess-1")

        # The old basis (this machine's own addresses) refused that same client.
        with self.assertRaises(LanDirectError) as caught:
            verify(
                policy,
                token=token,
                session_id="sess-1",
                target="tgt-1",
                peer="10.0.0.7",
                addresses=["10.9.9.9"],
            )
        self.assertEqual(caught.exception.code, "not_same_lan")


if __name__ == "__main__":
    unittest.main()
