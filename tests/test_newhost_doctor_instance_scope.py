"""Round 4 review: doctor must read the instance, and judge only TCP rules.

Round 3 read the Remote config from the program directory (wrong for installs
whose program and instance directories differ), probed the Backend API bind
(``global.api_host``) instead of the published address, counted a UDP block as
blocking the TCP listener, ignored ``LocalPort: Any`` blocks, and reported a
failed ``netsh`` query as "no rules". The Remote entry also kept its own port
precedence, so an invalid instance port resolved differently from the launcher.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from orchestrator import remote_endpoint_config, remote_lifecycle, service_endpoints
from scripts import terminal_support

CONFIG = """server:
  host: %s
  port: %d
  use_tls: false
discovery:
  backend: lan
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, payload: dict) -> None:
    _write(path, json.dumps(payload, ensure_ascii=False))


def _registry(program: Path, home: Path):
    return SimpleNamespace(
        environment_id="test",
        program_root=program,
        records=lambda: [{"bridge_home": str(home)}],
        resolved_code_root=lambda record: program,
    )


class DoctorInstanceScopeTests(unittest.TestCase):
    def test_doctor_reads_the_instance_home_not_the_program_directory(self) -> None:
        with TemporaryDirectory() as raw:
            tmp = Path(raw)
            program, home = tmp / "program", tmp / "instance"
            _write(program / "remote" / "config.yaml", CONFIG % ("0.0.0.0", 48255))
            _write(home / "remote" / "config.yaml", CONFIG % ("0.0.0.0", 48256))
            _write_json(home / "agents.json", {"global": {"instance_id": "msi"}})
            with mock.patch(
                "scripts.hashi_instance_cli._select_runtime", return_value={}
            ), mock.patch.object(terminal_support, "_health_status", return_value=(False, "")):
                payload = terminal_support.doctor(
                    _registry(program, home), lambda record, code_root: {}
                )
            self.assertEqual(payload["lan"]["port"], 48256)


class ApiBindingTests(unittest.TestCase):
    def test_the_probe_uses_the_published_address_not_a_loopback_api_bind(self) -> None:
        with TemporaryDirectory() as raw:
            home = Path(raw)
            _write(home / "remote" / "config.yaml", CONFIG % ("0.0.0.0", 48255))
            _write_json(home / "agents.json", {"global": {"api_host": "127.0.0.1"}})
            with mock.patch.object(
                service_endpoints,
                "discover_local_hosts",
                return_value=["127.0.0.1", "192.168.50.20"],
            ), mock.patch.object(
                terminal_support, "_health_status", return_value=(True, "")
            ) as probe:
                report = terminal_support._lan_probe(home)
            self.assertEqual(report["publishable_host"], "192.168.50.20")
            self.assertEqual(report["target"], "192.168.50.20")
            self.assertEqual(report["api_host"], "127.0.0.1")
            self.assertTrue(report["api_loopback_only"])
            probe.assert_called_once_with("192.168.50.20", 48255, False)

    def test_a_wildcard_api_bind_is_reported_separately(self) -> None:
        with TemporaryDirectory() as raw:
            home = Path(raw)
            _write(home / "remote" / "config.yaml", CONFIG % ("0.0.0.0", 48255))
            _write_json(home / "agents.json", {"global": {"api_host": "0.0.0.0"}})
            with mock.patch.object(
                service_endpoints, "discover_local_hosts", return_value=["127.0.0.1"]
            ), mock.patch.object(
                terminal_support, "_health_status", return_value=(True, "")
            ):
                report = terminal_support._lan_probe(home)
            self.assertIsNone(report["api_host"])
            self.assertIsNone(report["api_loopback_only"])
            self.assertEqual(report["target"], "127.0.0.1")


NETSH_UDP_BLOCK = """----------------------------------------------------------------------
Rule Name:                            Remote UDP
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Protocol:                             UDP
LocalPort:                            48255
Action:                               Block"""

NETSH_ANY_PORT_BLOCK_THEN_ALLOW = """----------------------------------------------------------------------
Rule Name:                            Block everything
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Protocol:                             TCP
Profiles:                             Private
LocalPort:                            80,Any
Action:                               Block

----------------------------------------------------------------------
Rule Name:                            HASHI Remote
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Protocol:                             TCP
Profiles:                             Private
LocalPort:                            48255
Action:                               Allow"""

NETSH_BLOCK_WITHOUT_PROTOCOL = """----------------------------------------------------------------------
Rule Name:                            legacy block
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
LocalPort:                            48255
Action:                               Block"""


def _netsh(stdout: str, returncode: int = 0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


class FirewallJudgeTests(unittest.TestCase):
    def _probe(self, completed):
        with mock.patch.object(terminal_support.os, "name", "nt"), mock.patch.object(
            terminal_support.subprocess, "run", return_value=completed
        ):
            return terminal_support._firewall_probe(48255)

    def test_a_udp_block_does_not_report_the_tcp_listener_as_blocked(self) -> None:
        report = self._probe(_netsh(NETSH_UDP_BLOCK))
        self.assertFalse(report["blocked"])
        self.assertFalse(report["rule_present"])
        self.assertIn("no enabled inbound rule", report["detail"])

    def test_an_any_port_block_still_counts_against_the_remote_port(self) -> None:
        report = self._probe(_netsh(NETSH_ANY_PORT_BLOCK_THEN_ALLOW))
        self.assertTrue(report["rule_present"])
        self.assertTrue(report["blocked"])
        self.assertIn("Block wins", report["detail"])

    def test_a_block_without_a_protocol_is_flagged_as_unconfirmed(self) -> None:
        report = self._probe(_netsh(NETSH_BLOCK_WITHOUT_PROTOCOL))
        # Unconfirmed scope: a possible conflict, never a definite block.
        self.assertFalse(report["blocked"])
        self.assertTrue(report["uncertain"])
        self.assertIn("possible conflict", report["detail"])

    def test_a_failed_query_is_unknown_not_an_empty_rule_set(self) -> None:
        report = self._probe(_netsh("", returncode=1))
        self.assertTrue(report["checked"])
        self.assertIsNone(report["rule_present"])
        self.assertIsNone(report["blocked"])
        self.assertIn("unknown", report["detail"])


def _instance_home(home: Path, instance_port, global_port, yaml_port) -> Path:
    _write_json(
        home / "agents.json",
        {"global": {"instance_id": "msi", "remote_port": global_port}},
    )
    _write_json(home / "instances.json", {"instances": {"msi": {"remote_port": instance_port}}})
    _write(home / "remote" / "config.yaml", CONFIG % ("0.0.0.0", yaml_port))
    return home


class PortPrecedenceTests(unittest.TestCase):
    def test_an_invalid_instance_port_falls_back_to_the_global_port_everywhere(self) -> None:
        from remote import main as remote_main

        with TemporaryDirectory() as raw:
            home = _instance_home(Path(raw), "not-a-port", 48256, 48255)
            self.assertEqual(
                remote_endpoint_config.resolve_remote_endpoint(home)["port"], 48256
            )
            self.assertEqual(
                remote_main._resolve_configured_remote_port(home, {"server": {"port": 48255}}),
                48256,
            )
            self.assertEqual(remote_lifecycle.load_settings(home).port, 48256)

    def test_an_out_of_range_instance_port_is_not_used_as_is(self) -> None:
        from remote import main as remote_main

        with TemporaryDirectory() as raw:
            home = _instance_home(Path(raw), 70000, 48258, 48255)
            self.assertEqual(
                remote_endpoint_config.resolve_remote_endpoint(home)["port"], 48258
            )
            self.assertEqual(
                remote_main._resolve_configured_remote_port(home, {"server": {"port": 48255}}),
                48258,
            )
            self.assertEqual(remote_lifecycle.load_settings(home).port, 48258)


if __name__ == "__main__":
    unittest.main()
