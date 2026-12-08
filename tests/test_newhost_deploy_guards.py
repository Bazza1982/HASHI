"""Guards for a fresh HASHI host: no APIPA endpoints, BOM-tolerant config, HTTP-first probe."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import types
import unittest
from pathlib import Path

from orchestrator import service_endpoints
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime


class LinkLocalEndpointTests(unittest.TestCase):
    def test_apipa_and_ipv6_link_local_are_never_collected(self) -> None:
        values: list[str] = []
        for host in (
            "169.254.10.10",
            "169.254.255.254",
            "fe80::1",
            "fe80::a:b:c:d",
            "127.0.0.1",
            "192.168.1.5",
            "10.0.0.7",
        ):
            service_endpoints._add_host(values, host)
        self.assertEqual(values, ["127.0.0.1", "192.168.1.5", "10.0.0.7"])

    def test_discovery_drops_dhcp_failure_addresses(self) -> None:
        module = types.ModuleType("ifaddr")
        adapter = types.SimpleNamespace(
            ips=[
                types.SimpleNamespace(ip="169.254.87.12"),
                types.SimpleNamespace(ip="192.168.0.44"),
            ]
        )
        module.get_adapters = lambda: [adapter]
        original = sys.modules.get("ifaddr")
        sys.modules["ifaddr"] = module
        real_hostname = socket.gethostbyname_ex
        socket.gethostbyname_ex = lambda *a, **k: ("host", [], ["169.254.9.9", "10.1.2.3"])
        try:
            hosts = service_endpoints.discover_local_hosts()
        finally:
            socket.gethostbyname_ex = real_hostname
            if original is None:
                del sys.modules["ifaddr"]
            else:
                sys.modules["ifaddr"] = original
        self.assertIn("192.168.0.44", hosts)
        self.assertIn("10.1.2.3", hosts)
        for host in hosts:
            self.assertFalse(host.startswith("169.254."), f"APIPA leaked into {hosts}")


class RemoteConfigToleranceTests(unittest.TestCase):
    """The Remote config path must survive files PowerShell 5.1 wrote with a BOM."""

    def _snapshot(self, tmp: Path):
        runtime = object.__new__(FlexibleAgentRuntime)
        runtime.global_config = types.SimpleNamespace(
            instance_id="test-instance", project_root=str(tmp)
        )
        runtime._remote_state_root = lambda: tmp
        return runtime._remote_config_snapshot()

    def test_bom_prefixed_config_files_still_parse(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "remote").mkdir()
            (tmp / "remote" / "config.yaml").write_text(
                "\ufeffserver:\n  port: 48255\ndiscovery:\n  backend: lan\n",
                encoding="utf-8",
            )
            (tmp / "agents.json").write_text(
                "\ufeff" + json.dumps({"agents": []}), encoding="utf-8"
            )
            (tmp / "instances.json").write_text(
                "\ufeff" + json.dumps({"instances": {}}), encoding="utf-8"
            )
            snapshot = self._snapshot(tmp)
        self.assertEqual(snapshot["port"], 48255)
        self.assertEqual(snapshot["backend"], "lan")

    def test_a_remote_without_the_tls_key_is_probed_over_http_first(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "remote").mkdir()
            (tmp / "remote" / "config.yaml").write_text(
                "server:\n  port: 48255\n", encoding="utf-8"
            )
            snapshot = self._snapshot(tmp)
            self.assertIs(snapshot["use_tls"], False)
            runtime = object.__new__(FlexibleAgentRuntime)
            runtime._remote_config_snapshot = lambda: snapshot
            urls = runtime._remote_urls("/health")
        self.assertTrue(urls[0].startswith("http://"), urls)
        self.assertTrue(any(url.startswith("https://") for url in urls), urls)

    def test_no_plain_utf8_read_remains_on_the_config_path(self) -> None:
        source = (
            Path(__file__).resolve().parents[1]
            / "orchestrator"
            / "flexible_agent_runtime.py"
        ).read_text(encoding="utf-8-sig")
        self.assertNotIn('read_text(encoding="utf-8")', source)


class RemoteTlsDefaultTests(unittest.TestCase):
    """A fresh host without remote/config.yaml must serve plain HTTP, not self-signed TLS."""

    def test_lifecycle_settings_default_to_plain_http(self) -> None:
        from orchestrator import remote_lifecycle

        with tempfile.TemporaryDirectory() as raw:
            settings = remote_lifecycle.load_settings(Path(raw))
        self.assertIs(settings.use_tls, False)

    def test_remote_entrypoint_defaults_to_plain_http(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "remote" / "main.py"
        ).read_text(encoding="utf-8-sig")
        self.assertIn('as_bool(server_cfg.get("use_tls"), False)', source)
        self.assertNotIn('server_cfg.get("use_tls", True)', source)

    def test_remote_service_tls_is_opt_in(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "remote" / "main.py"
        ).read_text(encoding="utf-8-sig")
        self.assertIn("    use_tls: bool = False,", source)


if __name__ == "__main__":
    unittest.main()
