"""One Remote endpoint resolver, LAN-first publish, first-boot config, doctor probes.

Round-2 review of card ``fa18d076`` reproduced three gaps on a fresh host:

* a BOM in ``instances.json`` made the launcher fall back to ``server.port``
  while the Workbench probe read the instance port (48255 vs 48257);
* a quoted ``use_tls: 'false'`` read as *off* for the lifecycle and *on* for the
  probe;
* publishing a wildcard bind could hand out ``127.0.0.1``;
* nothing wrote the standard ``remote/config.yaml`` on a new machine, and the
  doctor had no LAN or firewall diagnostics.

These tests exercise the real entry points (``load_settings``, the probe's
``_remote_config_snapshot``, ``ServiceEndpointRegistry.publish``, ``doctor``).
"""

from __future__ import annotations

import json
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from orchestrator import remote_lifecycle, service_endpoints
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.runtime_defaults import DEFAULT_HASHI_REMOTE_PORT
from scripts import terminal_support


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _probe(root: Path) -> dict:
    """Call the real probe snapshot with a stub runtime (no full runtime needed)."""

    stub = types.SimpleNamespace(
        global_config=types.SimpleNamespace(bridge_home=str(root), project_root=str(root)),
        _remote_state_root=lambda: root,
    )
    return FlexibleAgentRuntime._remote_config_snapshot(stub)


class EndpointAgreementTests(unittest.TestCase):
    def test_a_bom_in_instances_json_cannot_split_launcher_and_probe(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            _write(tmp / "remote" / "config.yaml", "server:\n  port: 48255\ndiscovery:\n  backend: lan\n")
            _write(
                tmp / "agents.json",
                "\ufeff" + json.dumps({"agents": [], "global": {"instance_id": "msi"}}),
            )
            _write(
                tmp / "instances.json",
                "\ufeff" + json.dumps({"instances": {"msi": {"remote_port": 48257}}}),
            )
            launcher_port = remote_lifecycle.load_settings(tmp).port
            probe_port = _probe(tmp)["port"]
            self.assertEqual(launcher_port, 48257)
            self.assertEqual(probe_port, 48257)
            self.assertEqual(launcher_port, probe_port)

    def test_a_quoted_false_tls_flag_reads_as_off_on_both_sides(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            _write(tmp / "remote" / "config.yaml", "server:\n  port: 48255\n  use_tls: 'false'\n")
            _write(tmp / "agents.json", json.dumps({"agents": []}))
            self.assertFalse(remote_lifecycle.load_settings(tmp).use_tls)
            self.assertFalse(_probe(tmp)["use_tls"])

    def test_a_real_true_tls_flag_still_reads_as_on(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            _write(tmp / "remote" / "config.yaml", "server:\n  port: 48255\n  use_tls: true\n")
            _write(tmp / "agents.json", json.dumps({"agents": []}))
            self.assertTrue(remote_lifecycle.load_settings(tmp).use_tls)
            self.assertTrue(_probe(tmp)["use_tls"])


class WildcardPublishTests(unittest.TestCase):
    def test_a_wildcard_listen_publishes_a_lan_address_not_loopback(self) -> None:
        candidates = ["169.254.10.10", "127.0.0.1", "192.168.1.50"]
        self.assertEqual(
            service_endpoints.connectable_host_for_bind("0.0.0.0", candidates=candidates),
            "192.168.1.50",
        )

    def test_loopback_is_still_used_when_nothing_else_exists(self) -> None:
        candidates = ["169.254.10.10", "127.0.0.1"]
        self.assertEqual(
            service_endpoints.connectable_host_for_bind("0.0.0.0", candidates=candidates),
            "127.0.0.1",
        )

    def test_the_publish_entry_point_publishes_the_lan_address(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            kernel = types.SimpleNamespace(
                paths=types.SimpleNamespace(bridge_home=str(tmp), instance_id="MSI"),
                global_cfg=types.SimpleNamespace(instance_id="MSI"),
            )
            registry = service_endpoints.ServiceEndpointRegistry(kernel)
            order = ("169.254.10.10", "127.0.0.1", "192.168.1.50")
            with mock.patch.object(service_endpoints, "discover_local_hosts", return_value=order):
                endpoint = registry.publish("remote", instance_id="MSI", host="0.0.0.0", port=8766)
            self.assertEqual(endpoint.host, "192.168.1.50")


class FirstBootConfigTests(unittest.TestCase):
    def test_a_new_host_gets_a_plain_http_config_written_once(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            created = remote_lifecycle.ensure_default_remote_config(tmp)
            self.assertIsNotNone(created)
            text = (tmp / "remote" / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("  use_tls: false", text)
            self.assertIn("  port: %d" % DEFAULT_HASHI_REMOTE_PORT, text)
            settings = remote_lifecycle.load_settings(tmp)
            self.assertFalse(settings.use_tls)
            self.assertEqual(settings.port, DEFAULT_HASHI_REMOTE_PORT)
            self.assertTrue(settings.enabled)

    def test_an_operator_config_is_never_overwritten(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            original = "server:\n  port: 9999\n  use_tls: true\n"
            _write(tmp / "remote" / "config.yaml", original)
            self.assertIsNone(remote_lifecycle.ensure_default_remote_config(tmp))
            self.assertEqual((tmp / "remote" / "config.yaml").read_text(encoding="utf-8"), original)


class DoctorProbeTests(unittest.TestCase):
    def _registry(self, root: Path):
        return types.SimpleNamespace(
            environment_id="test",
            program_root=root,
            records=lambda: [],
            resolved_code_root=lambda record: root,
        )

    def test_doctor_reports_lan_and_firewall_without_touching_anything(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            _write(tmp / "remote" / "config.yaml", "server:\n  port: 48255\n  use_tls: false\n")
            _write(tmp / "agents.json", json.dumps({"agents": []}))
            payload = terminal_support.doctor(self._registry(tmp), lambda record, code_root: {})
            self.assertIn("lan", payload)
            self.assertIn("firewall", payload)
            self.assertEqual(payload["lan"]["port"], 48255)
            self.assertEqual(payload["lan"]["scheme"], "http")
            self.assertIsInstance(payload["lan"]["reachable"], bool)
            self.assertIn("checked", payload["firewall"])
            self.assertEqual(payload["effects"], [])


if __name__ == "__main__":
    unittest.main()
