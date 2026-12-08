"""Round 3 review: the doctor probes must read what the service really says.

Round 2 called a port reachable on a bare TCP connect (a 503 still counted as
up, and the service saw zero HTTP requests), and the firewall reader read a
fixed window of lines so one rule's Action answered for its neighbour.
"""

from __future__ import annotations

import http.server
import json
import os
import threading
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from orchestrator import remote_endpoint_config, remote_lifecycle, service_endpoints
from scripts import terminal_support

REMOTE_CONFIG = """server:
  host: 127.0.0.1
  port: %d
  use_tls: false
discovery:
  backend: lan
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class _HealthServer:
    """A real HTTP server, so the probe has something to actually talk to."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.requests = 0
        self.paths: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server naming
                outer.requests += 1
                outer.paths.append(self.path)
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"x"}')

            def log_message(self, *args) -> None:
                return

        self._server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])

    def __enter__(self) -> "_HealthServer":
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        return False


def _configured_root(tmp: Path, port: int) -> Path:
    _write(tmp / "remote" / "config.yaml", REMOTE_CONFIG % port)
    return tmp


class LanProbeTests(unittest.TestCase):
    def test_a_serving_remote_answers_health_on_the_configured_endpoint(self) -> None:
        with TemporaryDirectory() as raw, _HealthServer(200) as server:
            root = _configured_root(Path(raw), server.port)
            report = terminal_support._lan_probe(root)
            self.assertTrue(report["reachable"])
            self.assertEqual(report["detail"], "")
            self.assertGreaterEqual(server.requests, 1)
            self.assertEqual(server.paths[0], "/health")
            self.assertEqual(report["port"], server.port)
            self.assertEqual(report["scheme"], "http")
            self.assertEqual(report["bind_host"], "127.0.0.1")

    def test_a_503_is_unreachable_and_the_status_is_visible(self) -> None:
        with TemporaryDirectory() as raw, _HealthServer(503) as server:
            root = _configured_root(Path(raw), server.port)
            report = terminal_support._lan_probe(root)
            self.assertFalse(report["reachable"])
            self.assertIn("503", report["detail"])
            self.assertGreaterEqual(server.requests, 1)

    def test_a_port_nobody_listens_on_is_unreachable(self) -> None:
        with TemporaryDirectory() as raw:
            probe = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
            closed_port = int(probe.server_address[1])
            probe.server_close()
            root = _configured_root(Path(raw), closed_port)
            report = terminal_support._lan_probe(root)
            self.assertFalse(report["reachable"])
            self.assertTrue(report["detail"])

    def test_the_recorded_api_host_is_the_address_peers_are_told(self) -> None:
        with TemporaryDirectory() as raw, _HealthServer(200) as server:
            root = _configured_root(Path(raw), server.port)
            _write(root / "agents.json", json.dumps({"global": {"api_host": "127.0.0.1"}}))
            report = terminal_support._lan_probe(root)
            self.assertEqual(report["api_host"], "127.0.0.1")
            self.assertTrue(report["reachable"])

    def test_a_wildcard_api_host_is_not_reported_as_an_address(self) -> None:
        with TemporaryDirectory() as raw:
            root = _configured_root(Path(raw), 8766)
            _write(root / "agents.json", json.dumps({"global": {"api_host": "0.0.0.0"}}))
            self.assertIsNone(terminal_support._configured_api_host(root))


NETSH_TWO_RULES = """----------------------------------------------------------------------
Rule Name:                            HASHI Remote (allow)
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Domain,Private,Public
LocalIP:                              Any
RemoteIP:                             Any
Protocol:                             TCP
LocalPort:                            48255
RemotePort:                           Any
Edge traversal:                       No
Action:                               Allow

Rule Name:                            HASHI Remote (block)
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Domain,Private,Public
LocalIP:                              Any
RemoteIP:                             Any
Protocol:                             TCP
LocalPort:                            48255
RemotePort:                           Any
Edge traversal:                       No
Action:                               Block
"""

NETSH_NEIGHBOUR_BLOCK = """Rule Name:                            other (allow)
Enabled:                              Yes
LocalPort:                            48255
Action:                               Allow

Rule Name:                            other (block)
Enabled:                              Yes
LocalPort:                            1111
Action:                               Block
"""

NETSH_DISABLED_ALLOW = """Rule Name:                            disabled (allow)
Enabled:                              No
LocalPort:                            48255
Action:                               Allow
"""

NETSH_PORT_RANGE = """Rule Name:                            range (allow)
Enabled:                              Yes
LocalPort:                            48200-48300
Action:                               Allow
"""


def _firewall_probe(output: str, port: int) -> dict:
    completed = types.SimpleNamespace(stdout=output, returncode=0)
    with mock.patch.object(terminal_support.subprocess, "run", return_value=completed):
        return terminal_support._firewall_probe(port)


@unittest.skipUnless(os.name == "nt", "netsh parsing only runs on Windows")
class FirewallProbeTests(unittest.TestCase):
    def test_allow_and_block_on_the_same_port_are_both_reported(self) -> None:
        report = _firewall_probe(NETSH_TWO_RULES, 48255)
        self.assertTrue(report["rule_present"])
        self.assertTrue(report["blocked"])
        self.assertIn("Block", report["detail"])

    def test_a_neighbour_rule_action_is_not_borrowed(self) -> None:
        report = _firewall_probe(NETSH_NEIGHBOUR_BLOCK, 48255)
        self.assertTrue(report["rule_present"])
        self.assertFalse(report["blocked"])

    def test_a_block_without_a_protocol_is_not_a_definite_block(self) -> None:
        report = _firewall_probe(NETSH_TWO_RULES.split("Rule Name:                            HASHI Remote (allow)")[0]
                                 + "Rule Name:                            HASHI Remote (block)\n"
                                 + "Enabled:                              Yes\n"
                                 + "LocalPort:                            48255\n"
                                 + "Action:                               Block\n", 48255)
        self.assertFalse(report["rule_present"])
        # An unconfirmed scope is not evidence that the port is blocked.
        self.assertFalse(report["blocked"])
        self.assertTrue(report["uncertain"])
        self.assertIn("possible conflict", report["detail"])

    def test_a_disabled_rule_does_not_count(self) -> None:
        report = _firewall_probe(NETSH_DISABLED_ALLOW, 48255)
        self.assertFalse(report["rule_present"])

    def test_a_port_range_covers_the_wanted_port(self) -> None:
        report = _firewall_probe(NETSH_PORT_RANGE, 48255)
        self.assertTrue(report["rule_present"])


class PortPrecedenceTests(unittest.TestCase):
    def test_an_invalid_instance_port_falls_through_to_the_global_port(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            _write(root / "agents.json", json.dumps(
                {"global": {"instance_id": "msi", "remote_port": 48256}}))
            _write(root / "instances.json", "\ufeff" + json.dumps(
                {"instances": {"msi": {"remote_port": "not-a-port"}}}))
            self.assertEqual(remote_endpoint_config.resolve_remote_endpoint(root)["port"], 48256)
            self.assertEqual(remote_lifecycle.load_settings(root).port, 48256)

    def test_a_zero_instance_port_falls_through_to_the_global_port(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            _write(root / "agents.json", json.dumps(
                {"global": {"instance_id": "msi", "remote_port": 48256}}))
            _write(root / "instances.json", json.dumps(
                {"instances": {"msi": {"remote_port": 0}}}))
            self.assertEqual(remote_endpoint_config.resolve_remote_endpoint(root)["port"], 48256)

    def test_a_valid_instance_port_still_wins(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            _write(root / "agents.json", json.dumps(
                {"global": {"instance_id": "msi", "remote_port": 48256}}))
            _write(root / "instances.json", json.dumps(
                {"instances": {"msi": {"remote_port": 48257}}}))
            self.assertEqual(remote_endpoint_config.resolve_remote_endpoint(root)["port"], 48257)

    def test_the_configured_bind_host_reaches_settings(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            _write(root / "remote" / "config.yaml", "server:\n  host: 0.0.0.0\n  port: 48255\n")
            self.assertEqual(remote_lifecycle.load_settings(root).host, "0.0.0.0")


class FirstBootTemplateTests(unittest.TestCase):
    def test_the_written_template_names_the_wildcard_host(self) -> None:
        with TemporaryDirectory() as raw:
            path = remote_lifecycle.ensure_default_remote_config(raw)
            self.assertIsNotNone(path)
            text = path.read_text(encoding="utf-8")
            self.assertIn("host: 0.0.0.0", text)
            settings = remote_lifecycle.load_settings(raw)
            self.assertEqual(settings.host, "0.0.0.0")
            self.assertFalse(settings.use_tls)


class WildcardPublishOrderTests(unittest.TestCase):
    def test_a_private_ipv4_wins_whatever_the_enumeration_order(self) -> None:
        forward = ["8.8.8.8", "10.1.2.3"]
        self.assertEqual(
            service_endpoints.connectable_host_for_bind("0.0.0.0", candidates=forward),
            "10.1.2.3",
        )
        self.assertEqual(
            service_endpoints.connectable_host_for_bind("0.0.0.0", candidates=list(reversed(forward))),
            "10.1.2.3",
        )

    def test_loopback_is_still_the_last_resort(self) -> None:
        self.assertEqual(
            service_endpoints.connectable_host_for_bind("0.0.0.0", candidates=["127.0.0.1"]),
            "127.0.0.1",
        )


if __name__ == "__main__":
    unittest.main()


NETSH_TCP_ALLOW_PLUS_PROTOCOLLESS_BLOCK = (
    'Rule Name:                            allow-remote' + chr(10)
    + '-' * 70 + chr(10)
    + 'Enabled:                              Yes' + chr(10)
    + 'Profiles:                             Any' + chr(10)
    + 'LocalPort:                            48255' + chr(10)
    + 'Protocol:                             TCP' + chr(10)
    + 'Action:                               Allow' + chr(10)
    + 'Rule Name:                            block-remote' + chr(10)
    + '-' * 70 + chr(10)
    + 'Enabled:                              Yes' + chr(10)
    + 'Profiles:                             Any' + chr(10)
    + 'LocalPort:                            48255' + chr(10)
    + 'Action:                               Block' + chr(10)
)

NETSH_PRIVATE_ALLOW_PUBLIC_BLOCK = (
    'Rule Name:                            allow-private' + chr(10)
    + '-' * 70 + chr(10)
    + 'Enabled:                              Yes' + chr(10)
    + 'Profiles:                             Private' + chr(10)
    + 'LocalPort:                            48255' + chr(10)
    + 'Protocol:                             TCP' + chr(10)
    + 'Action:                               Allow' + chr(10)
    + 'Rule Name:                            block-public' + chr(10)
    + '-' * 70 + chr(10)
    + 'Enabled:                              Yes' + chr(10)
    + 'Profiles:                             Public' + chr(10)
    + 'LocalPort:                            48255' + chr(10)
    + 'Protocol:                             TCP' + chr(10)
    + 'Action:                               Block' + chr(10)
)

NETSH_PRIVATE_ALLOW_PRIVATE_BLOCK = NETSH_PRIVATE_ALLOW_PUBLIC_BLOCK.replace(
    'Profiles:                             Public',
    'Profiles:                             Private',
)


# A private Allow plus a TCP Block that names no profile: the block scope
# cannot be read, so it is a possible conflict rather than a confirmed block.
NETSH_PRIVATE_ALLOW_UNSCOPED_BLOCK = NETSH_PRIVATE_ALLOW_PUBLIC_BLOCK.replace(
    'Profiles:                             Public' + chr(10),
    '',
)


class NewHostFirewallScopeTests(unittest.TestCase):
    """Round-5 review: an unconfirmed or disjoint scope is not a definite block."""

    def test_a_private_allow_without_a_block_reports_no_conflict(self) -> None:
        allow, _, _ = NETSH_PRIVATE_ALLOW_PUBLIC_BLOCK.partition("Rule Name:                            block-public")
        report = _firewall_probe(allow, 48255)
        self.assertTrue(report["rule_present"])
        self.assertFalse(report["blocked"])
        self.assertFalse(report["uncertain"])
        self.assertIn("inbound allow rule", report["detail"])

    def test_a_lone_tcp_block_with_missing_profiles_is_uncertain(self) -> None:
        block = """Rule Name: Unscoped block
Enabled: Yes
Protocol: TCP
LocalPort: 48255
Action: Block
"""
        report = _firewall_probe(block, 48255)
        self.assertFalse(report["rule_present"])
        self.assertFalse(report["blocked"])
        self.assertTrue(report["uncertain"])
        self.assertIn("scope is unconfirmed", report["detail"])

    def test_a_block_without_a_protocol_is_reported_as_a_possible_conflict(self) -> None:
        report = _firewall_probe(NETSH_TCP_ALLOW_PLUS_PROTOCOLLESS_BLOCK, 48255)
        self.assertTrue(report['rule_present'])
        self.assertFalse(report['blocked'])
        self.assertTrue(report['uncertain'])
        self.assertIn('possible conflict', report['detail'])
        self.assertNotIn('Block wins', report['detail'])

    def test_a_block_for_another_profile_does_not_block_the_allowed_one(self) -> None:
        report = _firewall_probe(NETSH_PRIVATE_ALLOW_PUBLIC_BLOCK, 48255)
        self.assertTrue(report['rule_present'])
        self.assertFalse(report['blocked'])
        self.assertIn('different profiles', report['detail'])

    def test_a_block_on_the_same_profile_is_still_a_conflict(self) -> None:
        report = _firewall_probe(NETSH_PRIVATE_ALLOW_PRIVATE_BLOCK, 48255)
        self.assertTrue(report['rule_present'])
        self.assertTrue(report['blocked'])
        self.assertIn('Block wins', report['detail'])


class NewHostConfigReportingTests(unittest.TestCase):
    """Round-5 review: report config state and api_host validity on their own."""

    def test_the_config_state_is_reported_separately_from_reachability(self) -> None:
        import tempfile
        from pathlib import Path as _Path

        from scripts.terminal_support import _config_probe

        with tempfile.TemporaryDirectory() as raw:
            root = _Path(raw)
            self.assertEqual(_config_probe(root)['state'], 'missing')
            (root / 'remote').mkdir()
            broken = root / 'remote' / 'config.yaml'
            broken.write_text('server: [unclosed' + chr(10), encoding='utf-8')
            invalid = _config_probe(root)
            self.assertEqual(invalid['state'], 'invalid')
            self.assertTrue(invalid['error'])
            broken.write_text('server:' + chr(10) + '  port: 48255' + chr(10), encoding='utf-8')
            self.assertEqual(_config_probe(root)['state'], 'valid')

    def test_a_malformed_api_host_is_flagged_independently(self) -> None:
        from scripts.terminal_support import _api_host_state

        self.assertIsNone(_api_host_state(None))
        self.assertIsNone(_api_host_state(''))
        self.assertTrue(_api_host_state('192.168.1.50'))
        self.assertFalse(_api_host_state('127.0.0.1:8766'))
        self.assertFalse(_api_host_state('http://127.0.0.1/'))


class Round6DoctorGapTests(unittest.TestCase):
    """The two gaps the round-5 review reproduced on 8e0036c."""

    def test_nonfinite_server_ports_leave_a_readable_lan_report(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            _write(root / "agents.json", json.dumps({"global": {"api_host": "127.0.0.1"}}))
            for port in (".inf", "-.inf", ".nan"):
                with self.subTest(port=port):
                    _write(root / "remote" / "config.yaml", f"server:\n  host: 127.0.0.1\n  port: {port}\n")
                    with mock.patch.object(service_endpoints, "discover_local_hosts", return_value=[]):
                        with mock.patch.object(terminal_support, "_health_status", return_value=(False, "")):
                            report = terminal_support._lan_probe(root)
                    self.assertEqual(report["config"]["state"], "invalid")
                    self.assertIn("server.port", report["config"]["error"])
                    self.assertEqual(report["api_host"], "127.0.0.1")
                    self.assertIs(report["api_host_state"], True)
                    self.assertEqual(report["port"], remote_endpoint_config.DEFAULT_HASHI_REMOTE_PORT)

    def test_a_parseable_but_wrong_config_shape_is_reported_not_crashed(self) -> None:
        import tempfile

        from scripts.terminal_support import _config_probe, _lan_probe

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / 'remote').mkdir(parents=True, exist_ok=True)
            (root / 'remote' / 'config.yaml').write_text(
                'server: 1' + chr(10), encoding='utf-8')
            self.assertEqual(_config_probe(root)['state'], 'invalid')
            report = _lan_probe(root)
            self.assertEqual(report['config']['state'], 'invalid')
            self.assertIn('api_host_state', report)
            self.assertNotEqual(report['detail'], '')

    def test_a_block_without_a_readable_profile_is_only_a_possible_conflict(self) -> None:
        report = _firewall_probe(NETSH_PRIVATE_ALLOW_UNSCOPED_BLOCK, 48255)
        self.assertTrue(report['rule_present'])
        self.assertFalse(report['blocked'])
        self.assertTrue(report['uncertain'])
        self.assertIn('possible conflict', report['detail'])
        self.assertNotIn('Block wins', report['detail'])
