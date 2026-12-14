#!/usr/bin/env python3
# ruff: noqa: E402 -- dependency stubs must be installed before project imports.

import asyncio
import os
import stat
import sys
import time
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.modules.setdefault("edge_tts", SimpleNamespace())
sys.modules.setdefault(
    "zeroconf",
    SimpleNamespace(
        IPVersion=object,
        InterfaceChoice=object,
        ServiceBrowser=object,
        ServiceInfo=object,
        ServiceListener=object,
        Zeroconf=object,
    ),
)

from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
import remote.peer.registry as peer_registry_module
import remote.protocol_manager as protocol_manager_module
from remote.peer.base import PeerInfo
from remote.peer.lan import LanDiscovery, _service_info_to_peer
from remote.peer.registry import PeerRegistry
from remote.peer.tailscale import TailscaleDiscovery
from remote.protocol_manager import ProtocolManager
from remote.live_endpoints import read_live_endpoints, remove_live_endpoint, write_live_endpoint, write_live_endpoints
from tools.hchat_send import parse_hchat_message


class _PresenceDummy:
    _format_remote_age = FlexibleAgentRuntime._format_remote_age


class _RemoteStartDummy:
    _read_remote_start_log_excerpt = FlexibleAgentRuntime._read_remote_start_log_excerpt


class _RemoteRenderDummy:
    _remote_state_root = FlexibleAgentRuntime._remote_state_root
    _render_remote_peer_endpoints = FlexibleAgentRuntime._render_remote_peer_endpoints
    _load_remote_instances = FlexibleAgentRuntime._load_remote_instances
    _peer_network_hosts = FlexibleAgentRuntime._peer_network_hosts


class _RemoteConfigDummy:
    _remote_state_root = FlexibleAgentRuntime._remote_state_root
    _remote_config_snapshot = FlexibleAgentRuntime._remote_config_snapshot
    _remote_urls = FlexibleAgentRuntime._remote_urls


class _RemoteListDummy:
    _format_remote_age = FlexibleAgentRuntime._format_remote_age
    _remote_peer_presence = FlexibleAgentRuntime._remote_peer_presence
    _render_remote_peer_block = FlexibleAgentRuntime._render_remote_peer_block

    def __init__(self):
        self._instances = {}

    def _render_remote_peer_endpoints(self, peer):
        return ["addr: <code>local 127.0.0.1:8766</code>  ·  <code>lan 100.64.100.6:8766</code>"]


def test_registry_derives_offline_for_timed_out_peer_without_live_fields(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI2")

    status = registry._derive_live_status(
        {
            "handshake_state": "handshake_timed_out",
            "last_handshake_at": int(time.time()),
            "last_error": "all hosts unreachable",
        }
    )

    assert status == "offline"


def test_lan_discovery_rejects_service_without_instance_id():
    class FakeInfo:
        properties = {}
        port = 36069
        server = "hashi-remote.local."

        def parsed_addresses(self):
            return ["10.0.0.1"]

    assert _service_info_to_peer(FakeInfo(), "HASHI1") is None


def test_lan_discovery_rejects_unknown_instance_id():
    class FakeInfo:
        properties = {b"instance_id": b"UNKNOWN"}
        port = 36069
        server = "hashi-remote.local."

        def parsed_addresses(self):
            return ["10.0.0.1"]

    assert _service_info_to_peer(FakeInfo(), "HASHI1") is None


def test_lan_discovery_prefers_advertised_non_loopback_candidate_when_mdns_address_is_loopback():
    class FakeInfo:
        properties = {
            b"instance_id": b"HASHI9",
            b"display_name": b"HASHI9",
            b"platform": b"windows",
            b"workbench_port": b"18819",
            b"protocol_version": b"2.0",
            b"address_candidates_json": json.dumps([["192.168.50.21", "l", "in"]]).encode(),
            b"observed_candidates_json": json.dumps([["192.168.50.21", "l", "in"]]).encode(),
        }
        port = 35821
        server = "hashi9.local."

        def parsed_addresses(self):
            return ["127.0.0.1"]

    peer = _service_info_to_peer(FakeInfo(), "HASHI2")

    assert peer is not None
    assert peer.host == "192.168.50.21"


def test_lan_advertisement_uses_bounded_digest_and_leaves_capabilities_to_handshake(monkeypatch):
    captured = {}

    class CapturingServiceInfo:
        def __init__(self, *, type_, name, port, properties, server, addresses):
            del type_, name, addresses
            for key, value in properties.items():
                assert len(key) + 1 + len(value) <= 255
            self.properties = properties
            self.port = port
            self.server = server
            captured["service"] = self

        def parsed_addresses(self):
            return ["127.0.0.1"]

    monkeypatch.setattr("remote.peer.lan.ServiceInfo", CapturingServiceInfo)
    monkeypatch.setattr("remote.peer.lan.socket.gethostname", lambda: "hashi-host")
    monkeypatch.setattr("remote.peer.lan._get_local_ip", lambda: "127.0.0.1")
    monkeypatch.setattr(
        "remote.peer.lan.build_local_network_profile",
        lambda _peer: {
            "host_identity": "hashi-host",
            "environment_kind": "windows",
            "address_candidates": [],
            "observed_candidates": [],
        },
    )
    capabilities = [f"capability_{index:02d}_{'x' * 12}" for index in range(20)]
    peer = PeerInfo(
        instance_id="HASHI4",
        display_name="HASHI4",
        host="127.0.0.1",
        port=8771,
        workbench_port=18806,
        platform="windows",
        protocol_version="2.0",
        capabilities=capabilities,
    )

    LanDiscovery("HASHI4")._service_info_for_peer(peer)
    decoded = _service_info_to_peer(captured["service"], "HASHI3")

    assert decoded is not None
    assert decoded.capabilities == []
    assert decoded.properties["capabilities_digest"]


def test_registry_rejects_unknown_peer_and_prunes_unknown_instance_seed(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "unknown": {
                        "instance_id": "UNKNOWN",
                        "api_host": "10.0.0.1",
                        "remote_port": 36069,
                        "_discovery": "lan",
                        "active": True,
                    },
                    "hashi2": {
                        "instance_id": "HASHI2",
                        "api_host": "192.168.50.21",
                        "remote_port": 8767,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI1")

    registry.on_peers_changed(
        [
            PeerInfo(
                instance_id="UNKNOWN",
                display_name="UNKNOWN",
                host="10.0.0.1",
                port=36069,
                workbench_port=18800,
                platform="unknown",
                properties={"discovery": "lan"},
            )
        ]
    )

    assert registry.get_peer("UNKNOWN") is None
    data = json.loads((hashi_root / "instances.json").read_text(encoding="utf-8"))
    assert "unknown" not in data["instances"]
    assert "hashi2" in data["instances"]


def test_handle_handshake_prefers_payload_lan_candidate_over_loopback_client_ip():
    captured = []

    class RegistryStub:
        def on_peers_changed(self, peers):
            captured.extend(peers)

    manager = object.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI2", "remote_port": 8767, "workbench_port": 18802, "platform": "wsl"}
    manager._peer_registry = RegistryStub()
    manager._capabilities = ["handshake_v2"]
    manager.get_local_agents_snapshot = lambda: []
    manager.get_local_agent_directory_state = lambda: {"version": "", "directory_state": "fresh"}
    manager._local_network_profile = lambda: {
        "host_identity": "sample-host",
        "environment_kind": "wsl",
        "address_candidates": [{"host": "172.21.12.144", "scope": "lan", "source": "interface_scan"}],
        "observed_candidates": [{"host": "172.21.12.144", "scope": "lan", "source": "interface_scan"}],
    }

    response = ProtocolManager.handle_handshake(
        manager,
        {
            "from_instance": "HASHI1",
            "_client_ip": "127.0.0.1",
            "remote_port": 8766,
            "workbench_port": 18800,
            "platform": "wsl",
            "address_candidates": [{"host": "192.168.50.21", "scope": "lan", "source": "in"}],
            "observed_candidates": [{"host": "192.168.50.21", "scope": "lan", "source": "in"}],
        },
    )

    assert response["status"] == "handshake_accept"
    assert captured
    assert captured[0].host == "192.168.50.21"


def test_equivalent_inbound_handshake_refreshes_liveness_without_rebuilding_peer():
    accepted = []

    class RegistryStub:
        def observation_is_equivalent(self, peer, *, backend):
            assert peer.instance_id == "HASHI1"
            assert backend == "handshake_inbound"
            return True

        def on_peers_changed(self, _peers):
            pytest.fail("equivalent inbound observation must not rebuild peer state")

        def mark_handshake_result(self, instance_id, **kwargs):
            accepted.append((instance_id, kwargs))

    manager = object.__new__(ProtocolManager)
    manager._instance_info = {
        "instance_id": "HASHI2",
        "remote_port": 8767,
        "workbench_port": 18802,
        "platform": "wsl",
    }
    manager._peer_registry = RegistryStub()
    manager._capabilities = ["handshake_v2"]
    manager.get_local_agents_snapshot = lambda: []
    manager.get_local_agent_directory_state = lambda: {
        "version": "local-v1",
        "directory_state": "fresh",
    }
    manager._local_network_profile = lambda: {
        "host_identity": "sample-host",
        "environment_kind": "wsl",
        "address_candidates": [],
        "observed_candidates": [],
    }

    response = manager.handle_handshake(
        {
            "from_instance": "HASHI1",
            "_client_ip": "192.168.50.21",
            "remote_port": 8766,
            "workbench_port": 18800,
            "platform": "wsl",
            "protocol_version": "2.0",
            "capabilities": ["handshake_v2"],
            "agents": [{"agent_name": "rika", "updated_at": 123}],
            "agent_directory": {"version": "peer-v1", "directory_state": "fresh"},
            "remote_supervisor": {"mode": "supervised"},
            "address_candidates": [
                {"host": "192.168.50.21", "scope": "lan", "source": "in"}
            ],
            "observed_candidates": [],
        }
    )

    assert response["status"] == "handshake_accept"
    assert accepted[0][0] == "HASHI1"
    assert accepted[0][1]["state"] == "handshake_accepted"
    assert accepted[0][1]["remote_agent_directory"]["version"] == "peer-v1"


def test_live_endpoints_skip_unknown_instance_id(tmp_path):
    write_live_endpoints(
        tmp_path,
        [
            PeerInfo(
                instance_id="UNKNOWN",
                display_name="UNKNOWN",
                host="10.0.0.1",
                port=36069,
                workbench_port=18800,
                platform="unknown",
            )
        ],
    )

    assert read_live_endpoints(tmp_path) == {}


def test_remote_peer_presence_shows_offline_for_timed_out_peer_without_live_status():
    dummy = _PresenceDummy()
    peer = {
        "properties": {
            "handshake_state": "handshake_timed_out",
            "last_handshake_at": int(time.time()),
            "last_error": "all hosts unreachable",
        }
    }

    rank, presence, state = FlexibleAgentRuntime._remote_peer_presence(dummy, peer)

    assert rank == 3
    assert presence == "🔴 offline"
    assert state == "handshake_timed_out"


def test_remote_peer_presence_shows_offline_for_legacy_in_progress_peer_with_last_error():
    dummy = _PresenceDummy()
    peer = {
        "properties": {
            "handshake_state": "handshake_in_progress",
            "last_handshake_at": int(time.time()),
            "last_error": "all hosts unreachable",
        }
    }

    rank, presence, state = FlexibleAgentRuntime._remote_peer_presence(dummy, peer)

    assert rank == 3
    assert presence == "🔴 offline"
    assert state == "handshake_in_progress"


def test_registry_keeps_recently_healthy_peer_online_across_refresh_window(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI2")

    now = int(time.time())
    status = registry._derive_live_status(
        {
            "handshake_state": "handshake_accepted",
            "last_seen_ok": now - 45,
            "consecutive_failures": 0,
        },
        now=now,
    )

    assert status == "online"


def test_registry_marks_healthy_peer_stale_after_refresh_window_expires(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI2")

    now = int(time.time())
    status = registry._derive_live_status(
        {
            "handshake_state": "handshake_accepted",
            "last_seen_ok": now - 120,
            "consecutive_failures": 0,
        },
        now=now,
    )

    assert status == "stale"


def test_registry_does_not_mark_old_success_offline_without_failures(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI2")

    now = int(time.time())
    status = registry._derive_live_status(
        {
            "handshake_state": "handshake_accepted",
            "last_seen_ok": now - 300,
            "consecutive_failures": 0,
        },
        now=now,
    )

    assert status == "stale"


@pytest.mark.asyncio
async def test_protocol_status_refresh_recovers_reachable_cached_offline_peer(tmp_path, monkeypatch):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI1")
    now = int(time.time())
    registry._peers = {
        "WATCHTOWER": PeerInfo(
            instance_id="WATCHTOWER",
            display_name="HASHI WatchTower",
            host="192.168.50.21",
            port=43766,
            workbench_port=18800,
            platform="windows",
            properties={
                "live_status": "offline",
                "handshake_state": "handshake_accepted",
                "last_seen_ok": now - 300,
                "consecutive_failures": 2,
            },
        )
    }
    protocol = ProtocolManager(
        hashi_root=hashi_root,
        instance_info={"instance_id": "HASHI1"},
        peer_registry=registry,
        workbench_port=18800,
        use_tls=False,
    )

    def fake_get_json(url: str, timeout: float = 4):
        assert timeout == 1.0
        return {
            "ok": True,
            "instance": {
                "instance_id": "WATCHTOWER",
                "remote_port": 43766,
                "workbench_port": 18800,
            },
            "local_network_profile": {
                "host_identity": "sample-host",
                "environment_kind": "windows",
                "address_candidates": [{"host": "192.168.50.21", "scope": "lan"}],
                "observed_candidates": [{"host": "192.168.50.21", "scope": "lan"}],
            },
        }

    monkeypatch.setattr(protocol, "_get_json", fake_get_json)

    result = await protocol.refresh_peer_liveness_for_status(timeout=1.0)

    props = registry.get_peer("WATCHTOWER").properties
    assert result["checked"] == 1
    assert result["refreshed"] == 1
    assert props["live_status"] == "online"
    assert props["consecutive_failures"] == 0
    assert props["last_seen_ok"] >= now


def test_registry_refresh_success_derives_live_status_via_common_path(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI2")
    registry._peers["HASHI1"] = PeerInfo(
        instance_id="HASHI1",
        display_name="HASHI1",
        host="192.168.50.21",
        port=8766,
        workbench_port=18800,
        platform="wsl",
        properties={"handshake_state": "handshake_accepted"},
    )

    now = int(time.time())
    registry.mark_refresh_result("HASHI1", ok=True, checked_at=now)

    assert registry._peers["HASHI1"].properties["live_status"] == "online"


def test_healthy_peer_heartbeat_does_not_rewrite_registry_each_cycle(
    tmp_path, monkeypatch
):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        '{"instances": {}}', encoding="utf-8"
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    now = int(time.time())
    registry._peers["HASHI1"] = PeerInfo(
        instance_id="HASHI1",
        display_name="HASHI1",
        host="192.168.50.21",
        port=8766,
        workbench_port=18800,
        platform="wsl",
        properties={
            "handshake_state": "handshake_accepted",
            "live_status": "online",
            "last_seen_ok": now,
            "consecutive_failures": 0,
        },
    )
    registry._last_refresh_persist_at = time.monotonic()
    sync_calls = []
    save_calls = []
    monkeypatch.setattr(
        registry, "_sync_to_instances_json", lambda: sync_calls.append(True)
    )
    monkeypatch.setattr(registry, "_save_state", lambda: save_calls.append(True))

    registry.mark_refresh_result("HASHI1", ok=True, checked_at=now + 1)

    assert sync_calls == []
    assert save_calls == []
    assert registry.activity_snapshot()["heartbeat_writes_suppressed"] == 1


def test_repeated_offline_peer_failure_does_not_rewrite_registry_each_cycle(
    tmp_path, monkeypatch
):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        '{"instances": {}}', encoding="utf-8"
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    now = int(time.time())
    registry._peers["HASHI1"] = PeerInfo(
        instance_id="HASHI1",
        display_name="HASHI1",
        host="192.168.50.21",
        port=8766,
        workbench_port=18800,
        platform="wsl",
        properties={
            "handshake_state": "handshake_in_progress",
            "live_status": "offline",
            "last_seen_error": now,
            "last_refresh_error": "unreachable",
            "consecutive_failures": 2,
        },
    )
    registry._last_refresh_persist_at = time.monotonic()
    sync_calls = []
    save_calls = []
    monkeypatch.setattr(
        registry, "_sync_to_instances_json", lambda: sync_calls.append(True)
    )
    monkeypatch.setattr(registry, "_save_state", lambda: save_calls.append(True))

    registry.mark_refresh_result(
        "HASHI1",
        ok=False,
        checked_at=now + 1,
        last_error="unreachable via 192.0.2.71",
    )

    assert registry._peers["HASHI1"].properties["consecutive_failures"] == 3
    assert sync_calls == []
    assert save_calls == []
    assert registry.activity_snapshot()["heartbeat_writes_suppressed"] == 1


def test_repeated_handshake_failure_does_not_rewrite_registry_each_cycle(
    tmp_path, monkeypatch
):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        '{"instances": {}}', encoding="utf-8"
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    registry._peers["HASHI1"] = PeerInfo(
        instance_id="HASHI1",
        display_name="HASHI1",
        host="192.168.50.21",
        port=8766,
        workbench_port=18800,
        platform="wsl",
        properties={
            "handshake_state": "handshake_timed_out",
            "live_status": "offline",
            "last_error": "unreachable",
            "consecutive_failures": 2,
        },
    )
    registry._last_refresh_persist_at = time.monotonic()
    sync_calls = []
    save_calls = []
    monkeypatch.setattr(
        registry, "_sync_to_instances_json", lambda: sync_calls.append(True)
    )
    monkeypatch.setattr(registry, "_save_state", lambda: save_calls.append(True))

    registry.mark_handshake_result(
        "HASHI1",
        state="handshake_timed_out",
        last_error="all hosts unreachable: ['192.0.2.71']",
    )

    assert registry._peers["HASHI1"].properties["consecutive_failures"] == 3
    assert sync_calls == []
    assert save_calls == []
    assert registry.activity_snapshot()["state_writes_suppressed"] == 1


def test_authenticated_liveness_age_change_does_not_rewrite_registry(
    tmp_path, monkeypatch
):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        '{"instances": {}}', encoding="utf-8"
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    now = int(time.time())
    registry._peers["HASHI1"] = PeerInfo(
        instance_id="HASHI1",
        display_name="HASHI1",
        host="192.168.50.21",
        port=8766,
        workbench_port=18800,
        platform="wsl",
        protocol_version="2.0",
        capabilities=["handshake_v2"],
        properties={
            "handshake_state": "handshake_accepted",
            "live_status": "stale",
            "last_handshake_at": now - 90,
            "last_seen_ok": now - 90,
            "consecutive_failures": 0,
            "agent_snapshot_version": "peer-v1",
            "directory_state": "fresh",
            "remote_agent_directory": {
                "version": "peer-v1",
                "directory_state": "fresh",
                "updated_at": now - 90,
            },
        },
    )
    registry._last_refresh_persist_at = time.monotonic()
    sync_calls = []
    save_calls = []
    monkeypatch.setattr(
        registry, "_sync_to_instances_json", lambda: sync_calls.append(True)
    )
    monkeypatch.setattr(registry, "_save_state", lambda: save_calls.append(True))

    registry.mark_handshake_result(
        "HASHI1",
        state="handshake_accepted",
        protocol_version="2.0",
        capabilities=["handshake_v2"],
        remote_agent_directory={
            "version": "peer-v1",
            "directory_state": "fresh",
            "updated_at": now,
        },
    )

    assert registry._peers["HASHI1"].properties["live_status"] == "online"
    assert sync_calls == []
    assert save_calls == []
    assert registry.activity_snapshot()["state_writes_suppressed"] == 1


def test_unchanged_discovery_refresh_does_not_rewrite_registry(
    tmp_path, monkeypatch
):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        '{"instances": {}}', encoding="utf-8"
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    peer = PeerInfo(
        instance_id="HASHI1",
        display_name="HASHI1",
        host="192.168.50.21",
        port=8766,
        workbench_port=18800,
        platform="wsl",
        properties={"discovery": "lan", "metadata_schema": "2"},
    )
    registry.on_peers_changed([peer], backend="lan")
    first_observed_at = registry._observations["HASHI1"]["lan"].properties[
        "route_observed_at"
    ]
    registry._last_refresh_persist_at = time.monotonic()
    sync_calls = []
    save_calls = []
    monkeypatch.setattr(
        registry, "_sync_to_instances_json", lambda: sync_calls.append(True)
    )
    monkeypatch.setattr(registry, "_save_state", lambda: save_calls.append(True))
    monkeypatch.setattr(
        peer_registry_module.time, "time", lambda: first_observed_at + 60
    )

    assert registry.observation_is_equivalent(peer, backend="lan") is True
    registry.on_peers_changed([peer], backend="lan")

    assert (
        registry._observations["HASHI1"]["lan"].properties[
            "route_observed_at"
        ]
        == first_observed_at + 60
    )
    assert sync_calls == []
    assert save_calls == []
    assert registry.activity_snapshot()["discovery_writes_suppressed"] == 2


def test_registry_rebuild_keeps_observed_host_for_same_host_wsl_peer(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi2": {
                        "instance_id": "HASHI2",
                        "platform": "wsl",
                        "wsl_root_from_windows": r"\\\\wsl$\\Ubuntu-22.04\\home\\example\\projects\\hashi2",
                    },
                    "hashi1": {
                        "instance_id": "HASHI1",
                        "platform": "wsl",
                        "wsl_root_from_windows": r"\\\\wsl$\\Ubuntu-22.04\\home\\example\\projects\\hashi",
                        "host_identity": "sample-host",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    registry._observations["HASHI1"] = {
        "lan": PeerInfo(
            instance_id="HASHI1",
            display_name="HASHI1",
            host="192.168.50.21",
            port=8766,
            workbench_port=18800,
            platform="wsl",
            properties={"discovery": "lan", "host_identity": "sample-host", "environment_kind": "wsl"},
        )
    }

    registry._rebuild_canonical_peers()

    peer = registry.get_peer("HASHI1")
    assert peer is not None
    assert peer.host == "192.168.50.21"
    assert peer.properties["same_host_loopback"] == "127.0.0.1"


def test_registry_prefers_bootstrap_over_loopback_fallback_when_bootstrap_exists(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi9": {"instance_id": "HASHI9", "platform": "windows"},
                    "hashi1": {"instance_id": "HASHI1", "platform": "wsl"},
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI9")
    registry._observations["HASHI1"] = {
        "bootstrap": PeerInfo(
            instance_id="HASHI1",
            display_name="HASHI1",
            host="127.0.0.1",
            port=8766,
            workbench_port=18800,
            platform="wsl",
            properties={"discovery": "bootstrap"},
        ),
        "bootstrap_fallback": PeerInfo(
            instance_id="HASHI1",
            display_name="HASHI1",
            host="127.0.0.1",
            port=8767,
            workbench_port=18800,
            platform="wsl",
            properties={"discovery": "bootstrap_fallback"},
        ),
    }

    registry._rebuild_canonical_peers()

    peer = registry.get_peer("HASHI1")
    assert peer is not None
    assert peer.port == 8766
    assert peer.properties["preferred_backend"] == "bootstrap"


def test_handshake_success_does_not_clobber_lan_peer_with_loopback_fallback(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi2": {"instance_id": "HASHI2", "platform": "wsl"},
                    "hashi9": {"instance_id": "HASHI9", "platform": "windows", "wsl_root": r"/mnt/c/Users/sampleuser/projects/HASHI"},
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    registry._observations["HASHI9"] = {
        "lan": PeerInfo(
            instance_id="HASHI9",
            display_name="HASHI9",
            host="192.168.50.21",
            port=8767,
            workbench_port=18819,
            platform="windows",
            properties={"discovery": "lan", "host_identity": "sample-host", "environment_kind": "windows"},
        ),
        "bootstrap_fallback": PeerInfo(
            instance_id="HASHI9",
            display_name="HASHI9",
            host="127.0.0.1",
            port=60862,
            workbench_port=18819,
            platform="windows",
            properties={"discovery": "bootstrap_fallback", "host_identity": "sample-host", "environment_kind": "windows"},
        ),
    }

    registry._rebuild_canonical_peers()
    registry.mark_handshake_result("HASHI9", state="handshake_accepted")

    peer = registry.get_peer("HASHI9")
    assert peer is not None
    assert peer.host == "192.168.50.21"
    assert peer.port == 8767
    assert peer.properties["preferred_backend"] == "lan"


def test_registry_route_replacement_drops_stale_loopback_handshake_state(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI2")
    now = int(time.time())

    registry._peers["HASHI9"] = PeerInfo(
        instance_id="HASHI9",
        display_name="HASHI9",
        host="127.0.0.1",
        port=60862,
        workbench_port=18819,
        platform="windows",
        properties={
            "discovery": "bootstrap_fallback",
            "preferred_backend": "bootstrap_fallback",
            "handshake_state": "handshake_timed_out",
            "last_handshake_at": now,
            "last_error": "all hosts unreachable",
            "same_host_loopback": "127.0.0.1",
            "last_seen_error": now,
            "consecutive_failures": 3,
            "live_status": "offline",
        },
    )
    registry._observations["HASHI9"] = {
        "lan": PeerInfo(
            instance_id="HASHI9",
            display_name="HASHI9",
            host="192.168.50.21",
            port=35821,
            workbench_port=18819,
            platform="windows",
            properties={"discovery": "lan", "host_identity": "sample-host", "environment_kind": "windows"},
        )
    }

    registry._rebuild_canonical_peers()

    peer = registry.get_peer("HASHI9")
    assert peer is not None
    assert peer.host == "192.168.50.21"
    assert peer.port == 35821
    assert peer.properties["preferred_backend"] == "lan"
    assert peer.properties.get("handshake_state", "") == ""
    assert peer.properties.get("last_error") is None
    assert peer.properties["consecutive_failures"] == 0
    assert peer.properties["live_status"] == "unknown"


def test_registry_prunes_legacy_alias_when_new_identity_shares_same_endpoint(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI9")
    registry._observations["MSI"] = {
        "lan": PeerInfo(
            instance_id="MSI",
            display_name="MSI",
            host="192.168.50.41",
            port=8767,
            workbench_port=8779,
            platform="windows",
            protocol_version="2.0",
            capabilities=["handshake_v2"],
            properties={
                "discovery": "lan",
                "host_identity": "desktopvn0amd7",
                "address_candidates": [{"host": "192.168.50.41", "scope": "lan"}],
                "observed_candidates": [{"host": "192.168.50.41", "scope": "lan"}],
            },
        )
    }
    registry._observations["HASHI-DESKTOP"] = {
        "bootstrap": PeerInfo(
            instance_id="HASHI-DESKTOP",
            display_name="HASHI Desktop",
            host="192.168.50.41",
            port=8766,
            workbench_port=8779,
            platform="windows",
            protocol_version="1.0",
            capabilities=[],
            properties={"discovery": "bootstrap"},
        )
    }

    registry._rebuild_canonical_peers()

    assert registry.get_peer("MSI") is not None
    assert registry.get_peer("HASHI-DESKTOP") is None


def test_registry_load_state_prunes_legacy_alias_when_new_identity_exists(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    state_dir = tmp_path / "state-home"
    state_dir.mkdir()
    original_home = Path.home
    Path.home = staticmethod(lambda: state_dir)
    try:
        state_path = state_dir / ".hashi-remote" / "peers_state_hashi9.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "peers": {
                        "MSI": {
                            "canonical": {
                                "instance_id": "MSI",
                                "display_name": "MSI",
                                "display_handle": "@msi",
                                "host": "192.168.50.41",
                                "port": 8767,
                                "workbench_port": 8779,
                                "platform": "windows",
                                "version": "unknown",
                                "hashi_version": "unknown",
                                "protocol_version": "2.0",
                                "capabilities": ["handshake_v2"],
                                "properties": {
                                    "discovery": "lan",
                                    "preferred_backend": "lan",
                                    "host_identity": "desktopvn0amd7",
                                },
                            },
                            "observations": {
                                "lan": {
                                    "instance_id": "MSI",
                                    "display_name": "MSI",
                                    "display_handle": "@msi",
                                    "host": "192.168.50.41",
                                    "port": 8767,
                                    "workbench_port": 8779,
                                    "platform": "windows",
                                    "version": "unknown",
                                    "hashi_version": "unknown",
                                    "protocol_version": "2.0",
                                    "capabilities": ["handshake_v2"],
                                    "properties": {
                                        "discovery": "lan",
                                        "host_identity": "desktopvn0amd7",
                                    },
                                }
                            },
                        },
                        "HASHI-DESKTOP": {
                            "canonical": {
                                "instance_id": "HASHI-DESKTOP",
                                "display_name": "HASHI Desktop",
                                "display_handle": "@hashi-desktop",
                                "host": "192.168.50.41",
                                "port": 8766,
                                "workbench_port": 8779,
                                "platform": "windows",
                                "version": "unknown",
                                "hashi_version": "unknown",
                                "protocol_version": "1.0",
                                "capabilities": [],
                                "properties": {
                                    "discovery": "bootstrap",
                                    "preferred_backend": "bootstrap",
                                },
                            },
                            "observations": {
                                "bootstrap": {
                                    "instance_id": "HASHI-DESKTOP",
                                    "display_name": "HASHI Desktop",
                                    "display_handle": "@hashi-desktop",
                                    "host": "192.168.50.41",
                                    "port": 8766,
                                    "workbench_port": 8779,
                                    "platform": "windows",
                                    "version": "unknown",
                                    "hashi_version": "unknown",
                                    "protocol_version": "1.0",
                                    "capabilities": [],
                                    "properties": {
                                        "discovery": "bootstrap",
                                    },
                                }
                            },
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        registry = PeerRegistry(hashi_root, "HASHI9")

        assert registry.get_peer("MSI") is not None
        assert registry.get_peer("HASHI-DESKTOP") is None
    finally:
        Path.home = original_home


def test_registry_load_state_rebuilds_stale_canonical_from_fresher_observation(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    state_dir = tmp_path / "state-home"
    state_dir.mkdir()
    original_home = Path.home
    Path.home = staticmethod(lambda: state_dir)
    try:
        state_path = state_dir / ".hashi-remote" / "peers_state_hashi9.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        state_path.write_text(
            json.dumps(
                {
                    "peers": {
                        "HASHI2": {
                            "canonical": {
                                "instance_id": "HASHI2",
                                "display_name": "HASHI2 (WSL)",
                                "display_handle": "@hashi2",
                                "host": "127.0.0.1",
                                "port": 8767,
                                "workbench_port": 18802,
                                "platform": "wsl",
                                "version": "1.0.0",
                                "hashi_version": "unknown",
                                "protocol_version": "2.0",
                                "capabilities": ["handshake_v2"],
                                "properties": {
                                    "discovery": "bootstrap_fallback",
                                    "preferred_backend": "bootstrap_fallback",
                                    "handshake_state": "handshake_accepted",
                                    "last_handshake_at": now,
                                    "last_seen_ok": now - 9 * 3600,
                                    "live_status": "offline",
                                },
                            },
                            "observations": {
                                "bootstrap_fallback": {
                                    "instance_id": "HASHI2",
                                    "display_name": "HASHI2 (WSL)",
                                    "display_handle": "@hashi2",
                                    "host": "127.0.0.1",
                                    "port": 8767,
                                    "workbench_port": 18802,
                                    "platform": "wsl",
                                    "version": "1.0.0",
                                    "hashi_version": "unknown",
                                    "protocol_version": "2.0",
                                    "capabilities": ["handshake_v2"],
                                    "properties": {
                                        "discovery": "bootstrap_fallback",
                                        "host_identity": "sample-host",
                                        "environment_kind": "wsl",
                                        "handshake_state": "handshake_accepted",
                                        "last_seen_ok": now,
                                        "consecutive_failures": 0,
                                        "live_status": "online",
                                    },
                                },
                                "handshake_inbound": {
                                    "instance_id": "HASHI2",
                                    "display_name": "@hashi2",
                                    "display_handle": "@hashi2",
                                    "host": "127.0.0.1",
                                    "port": 8767,
                                    "workbench_port": 18802,
                                    "platform": "wsl",
                                    "version": "unknown",
                                    "hashi_version": "unknown",
                                    "protocol_version": "2.0",
                                    "capabilities": ["handshake_v2"],
                                    "properties": {
                                        "discovery": "handshake_inbound",
                                        "host_identity": "sample-host",
                                        "environment_kind": "wsl",
                                    },
                                },
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        registry = PeerRegistry(hashi_root, "HASHI9")
        peer = registry.get_peer("HASHI2")

        assert peer is not None
        assert peer.properties["live_status"] == "online"
        assert peer.properties["last_seen_ok"] == now
    finally:
        Path.home = original_home


def test_registry_load_state_prefers_newer_inbound_route_over_stale_loopback_fallback(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    state_dir = tmp_path / "state-home-inbound"
    state_dir.mkdir()
    original_home = Path.home
    Path.home = staticmethod(lambda: state_dir)
    try:
        state_path = state_dir / ".hashi-remote" / "peers_state_hashi2.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        state_path.write_text(
            json.dumps(
                {
                    "peers": {
                        "HASHI9": {
                            "canonical": {
                                "instance_id": "HASHI9",
                                "display_name": "HASHI9",
                                "display_handle": "@hashi9",
                                "host": "127.0.0.1",
                                "port": 60862,
                                "workbench_port": 18819,
                                "platform": "windows",
                                "protocol_version": "2.0",
                                "capabilities": ["handshake_v2"],
                                "properties": {
                                    "discovery": "bootstrap_fallback",
                                    "preferred_backend": "bootstrap_fallback",
                                    "last_seen_ok": now - 300,
                                    "route_observed_at": now - 300,
                                    "live_status": "stale",
                                },
                            },
                            "observations": {
                                "bootstrap_fallback": {
                                    "instance_id": "HASHI9",
                                    "display_name": "HASHI9",
                                    "display_handle": "@hashi9",
                                    "host": "127.0.0.1",
                                    "port": 60862,
                                    "workbench_port": 18819,
                                    "platform": "windows",
                                    "protocol_version": "2.0",
                                    "capabilities": ["handshake_v2"],
                                    "properties": {
                                        "discovery": "bootstrap_fallback",
                                        "route_observed_at": now - 300,
                                        "last_seen_ok": now - 300,
                                        "live_status": "stale",
                                    },
                                },
                                "handshake_inbound": {
                                    "instance_id": "HASHI9",
                                    "display_name": "@hashi9",
                                    "display_handle": "@hashi9",
                                    "host": "127.0.0.1",
                                    "port": 35821,
                                    "workbench_port": 18819,
                                    "platform": "windows",
                                    "protocol_version": "2.0",
                                    "capabilities": ["handshake_v2"],
                                    "properties": {
                                        "discovery": "handshake_inbound",
                                        "route_observed_at": now,
                                        "host_identity": "sample-host",
                                        "environment_kind": "windows",
                                    },
                                },
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        registry = PeerRegistry(hashi_root, "HASHI2")
        peer = registry.get_peer("HASHI9")

        assert peer is not None
        assert peer.port == 35821
        assert peer.properties["preferred_backend"] == "handshake_inbound"
    finally:
        Path.home = original_home


def test_registry_load_state_prunes_expired_peer_state(tmp_path, monkeypatch):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    state_home = tmp_path / "state-home-expired"
    monkeypatch.setattr(Path, "home", staticmethod(lambda: state_home))
    state_path = state_home / ".hashi-remote" / "peers_state_hashi1.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    old_seen = int(time.time()) - (25 * 3600)
    state_path.write_text(
        json.dumps(
            {
                "peers": {
                    "MSI": {
                        "canonical": {
                            "instance_id": "MSI",
                            "display_name": "MSI",
                            "host": "192.168.50.41",
                            "port": 8767,
                            "workbench_port": 8779,
                            "platform": "windows",
                            "properties": {
                                "discovery": "lan",
                                "live_status": "offline",
                                "last_seen_ok": old_seen,
                            },
                        },
                        "observations": {},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    registry = PeerRegistry(hashi_root, "HASHI1")

    assert registry.get_peer("MSI") is None
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["peers"] == {}


def test_bootstrap_dedupes_legacy_aliases_on_same_endpoint():
    manager = object.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI2", "platform": "wsl"}
    manager._load_instances = lambda: {}

    instances = {
        "msi": {
            "instance_id": "MSI",
            "display_name": "MSI (Barry's Main Gaming Rig)",
            "platform": "windows",
            "api_host": "192.168.50.41",
            "lan_ip": "192.168.50.41",
            "remote_port": 8766,
            "workbench_port": 8779,
            "protocol_version": "2.0",
            "capabilities": ["handshake_v2", "protocol_message_v1"],
            "host_identity": "desktopvn0amd7",
            "environment_kind": "windows",
        },
        "hashi-desktop": {
            "instance_id": "HASHI-DESKTOP",
            "display_name": "HASHI Desktop (5950X/3090)",
            "platform": "windows",
            "api_host": "192.168.50.41",
            "lan_ip": "192.168.50.41",
            "remote_port": 8766,
            "workbench_port": 8779,
            "protocol_version": "1.0",
            "capabilities": [],
        },
    }

    deduped = ProtocolManager._dedupe_bootstrap_instances(manager, instances)

    assert "msi" in deduped
    assert "hashi-desktop" not in deduped


def test_bootstrap_dedupes_multiple_addresses_for_one_instance():
    manager = object.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI4", "platform": "windows"}
    instances = {
        "hashi7-old": {
            "instance_id": "HASHI7",
            "api_host": "192.0.2.70",
            "remote_port": 8766,
            "workbench_port": 18807,
            "protocol_version": "1.0",
        },
        "hashi7-current": {
            "instance_id": "HASHI7",
            "api_host": "192.0.2.71",
            "remote_port": 8766,
            "workbench_port": 18807,
            "protocol_version": "2.0",
            "capabilities": ["handshake_v2"],
        },
    }

    deduped = ProtocolManager._dedupe_bootstrap_instances(manager, instances)

    assert list(deduped) == ["hashi7-current"]


def test_same_machine_hint_recognizes_same_host_wsl_siblings():
    manager = object.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI2", "platform": "wsl"}
    manager._local_network_profile = lambda: {
        "host_identity": "sample-host",
        "environment_kind": "wsl",
        "address_candidates": [{"host": "192.168.50.21", "scope": "lan"}],
    }
    manager._load_instances = lambda: {
        "hashi2": {
            "instance_id": "HASHI2",
            "platform": "wsl",
            "wsl_root_from_windows": r"\\\\wsl$\\Ubuntu-22.04\\home\\example\\projects\\hashi2",
        }
    }

    entry = {
        "instance_id": "HASHI1",
        "platform": "wsl",
        "host_identity": "sample-host",
        "wsl_root_from_windows": r"\\\\wsl$\\Ubuntu-22.04\\home\\example\\projects\\hashi",
        "lan_ip": "192.168.50.21",
    }

    assert ProtocolManager._same_machine_hint(manager, entry) is True


def test_same_machine_hint_does_not_falsely_match_wsl_siblings_on_different_hosts():
    manager = object.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI2", "platform": "wsl"}
    manager._local_network_profile = lambda: {
        "host_identity": "sample-host",
        "environment_kind": "wsl",
        "address_candidates": [{"host": "192.168.50.21", "scope": "lan"}],
    }
    manager._load_instances = lambda: {
        "hashi2": {
            "instance_id": "HASHI2",
            "platform": "wsl",
            "host_identity": "sample-host",
            "wsl_root_from_windows": r"\\\\wsl$\\Ubuntu-22.04\\home\\example\\projects\\hashi2",
        }
    }

    entry = {
        "instance_id": "HASHI-REMOTE",
        "platform": "wsl",
        "host_identity": "otherhost",
        "wsl_root_from_windows": r"\\\\wsl$\\Ubuntu-22.04\\home\\remote\\projects\\hashi",
        "lan_ip": "192.168.50.12",
    }

    assert ProtocolManager._same_machine_hint(manager, entry) is False


def test_resolve_peer_route_uses_loopback_candidate_for_live_same_host_peer():
    manager = object.__new__(ProtocolManager)
    peer = PeerInfo(
        instance_id="HASHI1",
        display_name="HASHI1",
        host="192.168.50.21",
        port=8766,
        workbench_port=18800,
        platform="wsl",
        properties={"address_candidates": [{"host": "127.0.0.1", "scope": "same_host"}]},
    )
    manager._peer_registry = SimpleNamespace(get_peer=lambda _iid: peer)
    manager._load_instances = lambda: {
        "hashi1": {"instance_id": "HASHI1", "same_host_loopback": "127.0.0.1", "remote_port": 8766}
    }
    manager._candidate_hosts_for_peer = lambda _peer: ["127.0.0.1", "192.168.50.21"]
    manager._probe_route = lambda *_args, **_kwargs: pytest.fail(
        "route resolution must not synchronously probe external endpoints"
    )

    route = ProtocolManager._resolve_peer_route(manager, "HASHI1")

    assert route == {"host": "127.0.0.1", "port": 8766, "instance_id": "HASHI1"}


def test_resolve_peer_route_fast_fails_while_all_endpoint_circuits_are_open():
    manager = object.__new__(ProtocolManager)
    manager._route_probe_state = {}
    manager._last_successful_routes = {}
    manager._activity = {}
    peer = PeerInfo(
        instance_id="HASHI7",
        display_name="HASHI7",
        host="192.0.2.70",
        port=8766,
        workbench_port=18807,
        platform="windows",
    )
    manager._peer_registry = SimpleNamespace(get_peer=lambda _iid: peer)
    manager._load_instances = lambda: {}
    manager._candidate_hosts_for_peer = lambda _peer: [
        "192.0.2.70",
        "192.0.2.71",
    ]
    manager._record_route_probe("HASHI7", "192.0.2.70", 8766, ok=False)
    manager._record_route_probe("HASHI7", "192.0.2.71", 8766, ok=False)

    assert ProtocolManager._resolve_peer_route(manager, "HASHI7") is None
    assert manager._activity["route_circuit_skips"] == 2


def test_failed_peer_endpoints_are_circuit_broken_between_liveness_runs():
    manager = object.__new__(ProtocolManager)
    manager._route_probe_state = {}
    manager._last_successful_routes = {}
    manager._activity = {}
    peer = PeerInfo(
        instance_id="HASHI7",
        display_name="HASHI7",
        host="192.0.2.70",
        port=8766,
        workbench_port=18807,
        platform="windows",
    )
    refreshes = []
    manager._peer_registry = SimpleNamespace(
        mark_refresh_result=lambda *args, **kwargs: refreshes.append((args, kwargs))
    )
    manager._candidate_hosts_for_peer = lambda _peer: ["192.0.2.70", "192.0.2.71"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    calls = []

    def unavailable(url, *, timeout):
        calls.append((url, timeout))
        raise TimeoutError("unreachable")

    manager._get_json = unavailable
    assert asyncio.run(manager._refresh_single_peer_liveness(peer, timeout=0.01)) is False
    assert len(calls) == 1
    assert len(refreshes) == 1

    assert asyncio.run(manager._refresh_single_peer_liveness(peer, timeout=0.01)) is False
    assert len(calls) == 2
    assert len(refreshes) == 2

    assert asyncio.run(manager._refresh_single_peer_liveness(peer, timeout=0.01)) is None
    assert len(calls) == 2
    assert len(refreshes) == 2
    assert manager._activity["route_circuit_skips"] >= 2


def test_liveness_rotates_from_failed_preferred_route_at_normal_cycle(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(protocol_manager_module.time, "time", lambda: clock[0])
    manager = object.__new__(ProtocolManager)
    manager._route_probe_state = {}
    manager._last_successful_routes = {"HASHI7": ("192.0.2.70", 8766)}
    manager._activity = {}
    peer = PeerInfo(
        instance_id="HASHI7",
        display_name="HASHI7",
        host="192.0.2.70",
        port=8766,
        workbench_port=18807,
        platform="windows",
    )
    refreshes = []
    manager._peer_registry = SimpleNamespace(
        mark_refresh_result=lambda *args, **kwargs: refreshes.append((args, kwargs))
    )
    manager._candidate_hosts_for_peer = lambda _peer: ["192.0.2.70", "192.0.2.71"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    calls = []

    def get_json(url, *, timeout):
        calls.append((url, timeout))
        if "192.0.2.70" in url:
            raise TimeoutError("preferred route unavailable")
        return {"ok": True, "instance": {"instance_id": "HASHI7"}}

    manager._get_json = get_json

    assert asyncio.run(manager._refresh_single_peer_liveness(peer)) is False
    clock[0] += 120.0
    assert asyncio.run(manager._refresh_single_peer_liveness(peer)) is True
    clock[0] += 120.0
    assert asyncio.run(manager._refresh_single_peer_liveness(peer)) is True

    assert [url for url, _timeout in calls] == [
        "http://192.0.2.70:8766/health",
        "http://192.0.2.71:8766/health",
        "http://192.0.2.71:8766/health",
    ]
    assert manager._last_successful_routes["HASHI7"] == ("192.0.2.71", 8766)
    assert len(refreshes) == 3


def test_handshake_rotates_from_failed_preferred_route_at_normal_cycle(monkeypatch):
    clock = [2_000.0]
    monkeypatch.setattr(protocol_manager_module.time, "time", lambda: clock[0])
    manager = object.__new__(ProtocolManager)
    manager._route_probe_state = {}
    manager._last_successful_routes = {"HASHI7": ("192.0.2.70", 8766)}
    manager._activity = {}
    manager._force_handshake = False
    manager._handshake_timeout_seconds = 8
    manager._instance_info = {
        "instance_id": "HASHI3",
        "remote_port": 8769,
        "workbench_port": 18804,
        "platform": "windows",
    }
    peer = PeerInfo(
        instance_id="HASHI7",
        display_name="HASHI7",
        host="192.0.2.70",
        port=8766,
        workbench_port=18807,
        platform="windows",
        properties={"handshake_state": "handshake_pending"},
    )
    handshakes = []
    manager._peer_registry = SimpleNamespace(
        get_peers=lambda: [peer],
        mark_handshake_result=lambda *args, **kwargs: handshakes.append((args, kwargs)),
        on_peers_changed=lambda _peers: None,
    )
    manager._candidate_hosts_for_peer = lambda _peer: ["192.0.2.70", "192.0.2.71"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    manager._local_network_profile = lambda: {}
    manager._load_instances = lambda: {}
    manager.get_local_agents_snapshot = lambda: []
    manager.get_local_agent_directory_state = lambda: {}
    calls = []

    def post_json(url, _payload, *, timeout):
        calls.append((url, timeout))
        if "192.0.2.70" in url:
            raise TimeoutError("preferred route unavailable")
        return {
            "status": "handshake_accept",
            "instance_id": "HASHI7",
            "protocol_version": "2.0",
            "capabilities": ["handshake_v2"],
            "agents": [],
        }

    manager._post_json = post_json

    assert asyncio.run(manager._handshake_once()) == 1
    clock[0] += 30.0
    assert asyncio.run(manager._handshake_once()) == 1

    assert [url for url, _timeout in calls] == [
        "http://192.0.2.70:8766/protocol/handshake",
        "http://192.0.2.71:8766/protocol/handshake",
    ]
    assert handshakes[-1][1]["state"] == "handshake_accepted"


def test_forwarding_skips_expired_failed_preference_and_uses_healthy_route(monkeypatch):
    clock = [3_000.0]
    monkeypatch.setattr(protocol_manager_module.time, "time", lambda: clock[0])
    manager = object.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI3"}
    manager._max_allowed_ttl = 8
    manager._inflight = {}
    manager._route_probe_state = {}
    manager._last_successful_routes = {"HASHI7": ("192.0.2.70", 8766)}
    manager._activity = {}
    peer = PeerInfo(
        instance_id="HASHI7",
        display_name="HASHI7",
        host="192.0.2.70",
        port=8766,
        workbench_port=18807,
        platform="windows",
    )
    manager._peer_registry = SimpleNamespace(get_peer=lambda _instance_id: peer)
    manager._candidate_hosts_for_peer = lambda _peer: ["192.0.2.70", "192.0.2.71"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    manager._record_route_probe("HASHI7", "192.0.2.70", 8766, ok=False)
    clock[0] += 120.0
    calls = []

    def post_json(url, _payload, *, timeout):
        calls.append((url, timeout))
        if "192.0.2.70" in url:
            raise TimeoutError("stale preferred route was retried")
        return {"ok": True, "accepted": True}

    manager._post_json = post_json
    payload = {
        "message_type": "agent_message",
        "message_id": "forward-route-1",
        "idempotency_key": "hchat:forward-route-1",
        "conversation_id": "conv-route-1",
        "from_instance": "HASHI1",
        "from_agent": "sender",
        "to_instance": "HASHI7",
        "to_agent": "receiver",
        "body": {"text": "route test"},
        "ttl": 8,
        "route_trace": ["HASHI1"],
    }

    status, result = asyncio.run(manager.handle_protocol_message(payload))

    assert status == 202
    assert result["ok"] is True
    assert calls == [("http://192.0.2.71:8766/protocol/message", 4)]
    assert manager._last_successful_routes["HASHI7"] == ("192.0.2.71", 8766)


def test_offline_peer_retry_uses_existing_failure_state_for_bounded_backoff():
    manager = object.__new__(ProtocolManager)
    peer = PeerInfo(
        instance_id="HASHI7",
        display_name="HASHI7",
        host="192.0.2.70",
        port=8766,
        workbench_port=18807,
        platform="windows",
        properties={
            "handshake_state": "handshake_timed_out",
            "live_status": "offline",
            "consecutive_failures": 12,
            "last_seen_error": 1_000,
            "last_handshake_at": 990,
        },
    )

    assert manager._peer_retry_backoff_seconds(peer) == 300.0
    assert manager._peer_retry_due(peer, now=1_299) is False
    assert manager._peer_retry_due(peer, now=1_300) is True


def test_offline_peer_liveness_backoff_performs_no_network_work():
    manager = object.__new__(ProtocolManager)
    manager._activity = {}
    peer = PeerInfo(
        instance_id="HASHI7",
        display_name="HASHI7",
        host="192.0.2.70",
        port=8766,
        workbench_port=18807,
        platform="windows",
        properties={
            "live_status": "offline",
            "consecutive_failures": 8,
            "last_seen_error": time.time(),
        },
    )
    manager._peer_registry = SimpleNamespace()
    manager._get_json = lambda *_args, **_kwargs: pytest.fail(
        "backed-off peer must not perform network I/O"
    )

    result = asyncio.run(manager._refresh_single_peer_liveness(peer))

    assert result is None
    assert manager._activity["liveness_backoff_skips"] == 1


def test_protocol_status_includes_route_diagnostics(tmp_path):
    (tmp_path / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi1": {
                        "instance_id": "HASHI1",
                        "platform": "wsl",
                        "host_identity": "sample-host",
                        "remote_port": 8766,
                    },
                    "hashi2": {
                        "instance_id": "HASHI2",
                        "platform": "wsl",
                        "host_identity": "sample-host",
                        "remote_port": 8766,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1", "platform": "wsl"}

    diagnostics = ProtocolManager.get_route_diagnostics(manager)

    assert diagnostics["local_instance"] == "HASHI1"
    assert diagnostics["port_conflicts"][0]["instances"] == ["HASHI1", "HASHI2"]


def test_remote_start_failure_message_includes_exit_code_and_log_excerpt(tmp_path):
    dummy = _RemoteStartDummy()
    dummy.global_config = SimpleNamespace(project_root=tmp_path)
    dummy.config = SimpleNamespace(agent_name="lin_yueru")
    log_path = tmp_path / "tmp" / "lin_yueru_remote_startup.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("Traceback\nModuleNotFoundError: No module named 'uvicorn'\n", encoding="utf-8")

    message = FlexibleAgentRuntime._build_remote_start_failure_message(
        dummy,
        cfg={"port": 8766, "use_tls": False, "backend": "lan"},
        cmd=["/tmp/python", "-m", "remote", "--no-tls"],
        reason="process exited before /health became ready",
        log_path=log_path,
        exit_code=1,
    )

    assert "failed to start" in message
    assert "Exit code: <code>1</code>" in message
    assert "uvicorn" in message


def test_remote_start_failure_message_falls_back_to_log_path(tmp_path):
    dummy = _RemoteStartDummy()
    dummy.global_config = SimpleNamespace(project_root=tmp_path)
    dummy.config = SimpleNamespace(agent_name="lin_yueru")
    log_path = tmp_path / "tmp" / "lin_yueru_remote_startup.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    message = FlexibleAgentRuntime._build_remote_start_failure_message(
        dummy,
        cfg={"port": 8767, "use_tls": True, "backend": "tailscale"},
        cmd=["/tmp/python", "-m", "remote"],
        reason="health endpoint did not become ready within timeout",
        log_path=log_path,
        exit_code=None,
    )

    assert "health endpoint did not become ready within timeout" in message
    assert str(log_path) in message


def test_remote_config_snapshot_prefers_instances_remote_port_over_agents_and_yaml(tmp_path):
    (tmp_path / "remote").mkdir()
    (tmp_path / "remote" / "config.yaml").write_text(
        "server:\n  port: 8767\n  use_tls: false\ndiscovery:\n  backend: lan\n",
        encoding="utf-8",
    )
    (tmp_path / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "HASHI1", "remote_port": 9999}}),
        encoding="utf-8",
    )
    (tmp_path / "instances.json").write_text(
        json.dumps({"instances": {"hashi1": {"instance_id": "HASHI1", "remote_port": 8766}}}),
        encoding="utf-8",
    )
    dummy = _RemoteConfigDummy()
    dummy.global_config = SimpleNamespace(project_root=tmp_path)

    cfg = FlexibleAgentRuntime._remote_config_snapshot(dummy)

    assert cfg["port"] == 8766


def test_remote_config_snapshot_prefers_bridge_home_runtime_state_when_separated(tmp_path):
    code_root = tmp_path / "code"
    state_root = tmp_path / "home"
    (code_root / "remote").mkdir(parents=True)
    (state_root / "state").mkdir(parents=True)
    (code_root / "remote" / "config.yaml").write_text(
        "server:\n  port: 8767\n  use_tls: false\ndiscovery:\n  backend: lan\n",
        encoding="utf-8",
    )
    (state_root / "agents.json").write_text(
        json.dumps({"global": {"instance_id": "HASHI9", "remote_port": 8766}}),
        encoding="utf-8",
    )
    (state_root / "instances.json").write_text(
        json.dumps({"instances": {"hashi9": {"instance_id": "HASHI9", "remote_port": 8768}}}),
        encoding="utf-8",
    )
    (state_root / "state" / "remote_runtime_claim.json").write_text(
        json.dumps({"instance_id": "HASHI9", "port": 8768}),
        encoding="utf-8",
    )
    dummy = _RemoteConfigDummy()
    dummy.global_config = SimpleNamespace(project_root=code_root, bridge_home=state_root)

    cfg = FlexibleAgentRuntime._remote_config_snapshot(dummy)

    # HashiRoot owns credentials/configuration; CodeRoot owns program assets.
    assert cfg["root"] == state_root
    assert cfg["code_root"] == code_root
    assert cfg["state_root"] == state_root
    assert cfg["port"] == 8768
    assert cfg["ports"] == [8768]


def test_remote_urls_use_local_http_hosts_for_wsl_alias(monkeypatch, tmp_path):
    dummy = _RemoteConfigDummy()
    dummy.global_config = SimpleNamespace(project_root=tmp_path)
    monkeypatch.setattr(
        "orchestrator.flexible_agent_runtime.local_http_hosts",
        lambda: ("10.255.255.254", "127.0.0.1"),
    )
    (tmp_path / "remote").mkdir()
    (tmp_path / "remote" / "config.yaml").write_text(
        "server:\n  port: 8766\n  use_tls: false\n",
        encoding="utf-8",
    )

    urls = FlexibleAgentRuntime._remote_urls(dummy, "peers")

    assert urls[:2] == [
        "http://10.255.255.254:8766/peers",
        "https://10.255.255.254:8766/peers",
    ]
    assert "http://127.0.0.1:8766/peers" in urls


def test_load_remote_instances_uses_bridge_home_when_present(tmp_path):
    code_root = tmp_path / "code"
    state_root = tmp_path / "home"
    code_root.mkdir()
    state_root.mkdir()
    (state_root / "instances.json").write_text(
        json.dumps({"instances": {"hashi9": {"instance_id": "HASHI9", "remote_port": 8768}}}),
        encoding="utf-8",
    )
    dummy = _RemoteRenderDummy()
    dummy.global_config = SimpleNamespace(project_root=code_root, bridge_home=state_root)

    instances = FlexibleAgentRuntime._load_remote_instances(dummy)

    assert instances["hashi9"]["remote_port"] == 8768


def test_render_remote_peer_endpoints_explains_same_host_loopback(tmp_path):
    (tmp_path / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi9": {
                        "instance_id": "HASHI9",
                        "api_host": "127.0.0.1",
                        "lan_ip": "192.168.50.21",
                        "remote_port": 8768,
                        "same_host_loopback": "127.0.0.1",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    dummy = _RemoteRenderDummy()
    dummy.global_config = SimpleNamespace(project_root=tmp_path)
    peer = {
        "instance_id": "HASHI9",
        "host": "127.0.0.1",
        "port": 8768,
        "properties": {},
    }

    lines = FlexibleAgentRuntime._render_remote_peer_endpoints(dummy, peer)

    assert lines == ["addr: <code>local 127.0.0.1:8768</code>  ·  <code>lan 192.168.50.21:8768</code>"]


def test_render_remote_peer_endpoints_shows_route_and_network_when_they_differ(tmp_path):
    (tmp_path / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "msi": {
                        "instance_id": "MSI",
                        "api_host": "192.168.50.41",
                        "lan_ip": "192.168.50.41",
                        "remote_port": 8767,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    dummy = _RemoteRenderDummy()
    dummy.global_config = SimpleNamespace(project_root=tmp_path)
    peer = {
        "instance_id": "MSI",
        "host": "desktopvn0amd7",
        "port": 8767,
        "properties": {},
    }

    lines = FlexibleAgentRuntime._render_remote_peer_endpoints(dummy, peer)

    assert lines == [
        "addr: <code>desktopvn0amd7:8767</code>",
        "lan: <code>192.168.50.41:8767</code>",
    ]


def test_handshake_ignores_successful_response_from_wrong_instance():
    manager = object.__new__(ProtocolManager)
    peer = PeerInfo(
        instance_id="INTEL",
        display_name="INTEL",
        host="10.0.0.2",
        port=8767,
        workbench_port=18802,
        platform="windows",
        properties={"handshake_state": "handshake_pending"},
    )
    recorded: list[tuple[str, dict]] = []

    class _Registry:
        def get_peers(self):
            return [peer]

        def mark_handshake_result(self, instance_id, **kwargs):
            recorded.append((instance_id, kwargs))

    manager._peer_registry = _Registry()
    manager._instance_info = {"instance_id": "MSI", "remote_port": 8766, "workbench_port": 8779, "platform": "windows"}
    manager._handshake_timeout_seconds = 1
    manager._candidate_hosts_for_peer = lambda _peer: ["10.0.0.2"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    manager._local_network_profile = lambda: {
        "host_identity": "desktopvn0amd7",
        "environment_kind": "windows",
        "address_candidates": [],
        "observed_candidates": [],
    }
    manager.get_local_agents_snapshot = lambda: []
    manager._post_json = lambda _url, _payload, timeout=0: {
        "status": "handshake_accept",
        "instance_id": "HASHI2",
        "protocol_version": "2.0",
        "capabilities": ["handshake_v2"],
        "agents": [{"agent_name": "rika"}],
    }

    asyncio.run(ProtocolManager._handshake_once(manager))

    assert recorded[-1][0] == "INTEL"
    assert recorded[-1][1]["state"] == "handshake_timed_out"


def test_old_peer_without_hmac_is_marked_rejected_auth_required():
    manager = object.__new__(ProtocolManager)
    peer = PeerInfo(
        instance_id="HASHI2",
        display_name="HASHI2",
        host="10.0.0.2",
        port=8767,
        workbench_port=18802,
        platform="wsl",
        properties={"handshake_state": "handshake_pending"},
    )
    recorded: list[tuple[str, dict]] = []

    class _Registry:
        def get_peers(self):
            return [peer]

        def mark_handshake_result(self, instance_id, **kwargs):
            recorded.append((instance_id, kwargs))

    manager._peer_registry = _Registry()
    manager._instance_info = {"instance_id": "HASHI1", "remote_port": 8766, "workbench_port": 18800, "platform": "wsl"}
    manager._handshake_timeout_seconds = 1
    manager._candidate_hosts_for_peer = lambda _peer: ["10.0.0.2"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    manager._local_network_profile = lambda: {"host_identity": "sample-host", "environment_kind": "wsl", "address_candidates": [], "observed_candidates": []}
    manager.get_local_agents_snapshot = lambda: []
    manager.get_local_agent_directory_state = lambda: {"version": "", "directory_state": "fresh"}
    manager._post_json = lambda _url, _payload, timeout=0: {
        "status": "handshake_reject",
        "reason": "auth_required",
    }

    asyncio.run(ProtocolManager._handshake_once(manager))

    assert recorded[0] == (
        "HASHI2",
        {"state": "handshake_rejected", "last_error": "auth_required"},
    )


def test_recent_handshake_rejection_does_not_retry_until_revalidation_window():
    manager = object.__new__(ProtocolManager)
    peer = PeerInfo(
        instance_id="HASHI2",
        display_name="HASHI2",
        host="10.0.0.2",
        port=8767,
        workbench_port=18802,
        platform="wsl",
        properties={
            "handshake_state": "handshake_rejected",
            "last_handshake_at": time.time(),
        },
    )
    manager._peer_registry = SimpleNamespace(get_peers=lambda: [peer])
    manager._force_handshake = False
    manager._post_json = lambda *_args, **_kwargs: pytest.fail(
        "permanent rejection must not retry every control-loop pass"
    )

    asyncio.run(ProtocolManager._handshake_once(manager))


def test_trusted_peer_stays_accepted_while_periodic_revalidation_runs():
    manager = object.__new__(ProtocolManager)
    peer = PeerInfo(
        instance_id="HASHI4",
        display_name="HASHI4",
        host="192.0.2.21",
        port=8771,
        workbench_port=18806,
        platform="windows",
        properties={
            "handshake_state": "handshake_accepted",
            "last_handshake_at": time.time() - 301,
        },
    )
    recorded: list[tuple[str, dict]] = []

    class _Registry:
        def get_peers(self):
            return [peer]

        def mark_handshake_result(self, instance_id, **kwargs):
            recorded.append((instance_id, kwargs))

    manager._peer_registry = _Registry()
    manager._instance_info = {
        "instance_id": "HASHI3",
        "remote_port": 8769,
        "workbench_port": 18804,
        "platform": "windows",
    }
    manager._handshake_timeout_seconds = 1
    manager._force_handshake = False
    manager._candidate_hosts_for_peer = lambda _peer: ["192.0.2.21"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    manager._local_network_profile = lambda: {
        "host_identity": "workstation-a",
        "environment_kind": "windows",
        "address_candidates": [],
        "observed_candidates": [],
    }
    manager.get_local_agents_snapshot = lambda: []
    manager.get_local_agent_directory_state = lambda: {
        "version": "",
        "directory_state": "fresh",
    }
    manager._post_json = lambda _url, _payload, timeout=0: {
        "status": "handshake_accept",
        "instance_id": "HASHI4",
        "protocol_version": "2.0",
        "capabilities": ["handshake_v2"],
        "agents": [],
    }

    asyncio.run(ProtocolManager._handshake_once(manager))

    assert recorded
    assert all(call[1].get("state") != "handshake_in_progress" for call in recorded)
    assert recorded[-1][0] == "HASHI4"
    assert recorded[-1][1]["state"] == "handshake_accepted"


@pytest.mark.parametrize("hint_source", ["peer", "profile", "none"])
def test_handshake_does_not_publish_known_same_host_loopback_as_new_discovery(hint_source):
    manager = object.__new__(ProtocolManager)
    peer = PeerInfo(
        instance_id="HASHI2", display_name="HASHI2", host="192.0.2.2", port=8767,
        workbench_port=18802, platform="wsl",
        properties={"handshake_state": "handshake_pending", "preferred_backend": "lan",
                    **({"same_host_loopback": "127.0.0.1"} if hint_source == "peer" else {})},
    )
    observed, accepted = [], []
    manager._peer_registry = SimpleNamespace(
        get_peers=lambda: [peer], on_peers_changed=lambda peers: observed.extend(peers),
        mark_handshake_result=lambda _iid, **kwargs: accepted.append(kwargs),
    )
    manager._instance_info = {"instance_id": "HASHI1", "platform": "wsl"}
    manager._handshake_timeout_seconds = 1
    manager._candidate_hosts_for_peer = lambda _peer: ["127.0.0.1"]
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    manager._local_network_profile = lambda: {}
    manager._load_instances = lambda: {}
    manager._same_machine_hint = lambda _entry: hint_source == "profile"
    manager.get_local_agents_snapshot = lambda: []
    manager.get_local_agent_directory_state = lambda: {}
    manager._post_json = lambda *_args, **_kwargs: {
        "status": "handshake_accept", "instance_id": "HASHI2", "agents": [],
    }
    asyncio.run(manager._handshake_once())
    assert accepted[-1]["state"] == "handshake_accepted"
    assert len(observed) == (1 if hint_source == "none" else 0)
    assert peer.host == "192.0.2.2"


def test_control_loop_retries_bootstrap_after_startup_window():
    manager = object.__new__(ProtocolManager)
    manager._running = True
    manager._bootstrap_retry_seconds = 0
    manager._last_bootstrap_run = 0.0
    now = time.time()
    manager._last_refresh_run = now
    manager._last_handshake_run = now
    manager._poll_interval_seconds = 0

    calls: list[float] = []

    async def fake_bootstrap(*, initial_delay=0.0):
        calls.append(initial_delay)
        manager._last_bootstrap_run = time.time()

    async def fake_refresh():
        manager._last_refresh_run = time.time()

    async def fake_handshake():
        manager._last_handshake_run = time.time()

    async def fake_process():
        manager._running = False

    manager._bootstrap_known_peers = fake_bootstrap
    manager._refresh_peer_liveness_once = fake_refresh
    manager._handshake_once = fake_handshake
    manager._process_inflight_once = fake_process

    asyncio.run(ProtocolManager._control_loop(manager))

    assert calls == [0.0]


@pytest.mark.asyncio
async def test_control_loop_wakes_immediately_for_new_inflight_work(tmp_path):
    manager = object.__new__(ProtocolManager)
    now = time.time()
    manager._running = True
    manager._bootstrap_retry_seconds = 300.0
    manager._last_bootstrap_run = now
    manager._last_refresh_run = now
    manager._last_handshake_run = now
    manager._last_agent_snapshot_check = now
    manager._last_superloop_review = now
    manager._core_health_cache = (now, True)
    manager._force_handshake = False
    manager._poll_interval_seconds = 30.0
    manager._inflight = {}
    manager._inflight_path = tmp_path / "inflight.json"
    manager._activity = {}
    manager._control_wakeup = asyncio.Event()
    processed = asyncio.Event()

    async def fake_process():
        processed.set()
        manager._running = False

    manager._process_inflight_once = fake_process
    task = asyncio.create_task(manager._control_loop())
    try:
        await asyncio.sleep(0.05)
        manager._inflight["message-1"] = {"state": "awaiting_confirmation"}
        manager._save_inflight()
        await asyncio.wait_for(processed.wait(), timeout=0.5)
        await asyncio.wait_for(task, timeout=0.5)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert manager._activity["control_wakeups"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "maintenance_kind", ["handshake", "liveness", "core_health"]
)
async def test_control_loop_processes_new_work_while_control_maintenance_stalls(
    tmp_path, maintenance_kind
):
    manager = object.__new__(ProtocolManager)
    now = time.time()
    manager._running = True
    manager._bootstrap_retry_seconds = 300.0
    manager._last_bootstrap_run = now
    manager._last_refresh_run = 0.0 if maintenance_kind == "liveness" else now
    manager._last_handshake_run = 0.0 if maintenance_kind == "handshake" else now
    manager._last_agent_snapshot_check = now
    manager._last_superloop_review = now
    manager._core_health_cache = (
        (0.0, True) if maintenance_kind == "core_health" else (now, True)
    )
    manager._force_handshake = False
    manager._poll_interval_seconds = 30.0
    manager._inflight = {}
    manager._inflight_path = tmp_path / "inflight.json"
    manager._activity = {}
    manager._control_wakeup = asyncio.Event()
    manager._control_maintenance_task = None
    maintenance_started = asyncio.Event()
    release_maintenance = asyncio.Event()
    processed = asyncio.Event()

    async def stalled_maintenance():
        maintenance_started.set()
        await release_maintenance.wait()
        return 1

    async def idle_maintenance():
        return 0

    manager._refresh_peer_liveness_once = (
        stalled_maintenance if maintenance_kind == "liveness" else idle_maintenance
    )
    manager._handshake_once = (
        stalled_maintenance if maintenance_kind == "handshake" else idle_maintenance
    )
    manager._refresh_core_online = (
        stalled_maintenance if maintenance_kind == "core_health" else idle_maintenance
    )

    async def fake_process():
        processed.set()
        manager._running = False

    manager._process_inflight_once = fake_process
    control_task = asyncio.create_task(manager._control_loop())
    maintenance_task = None
    try:
        await asyncio.wait_for(maintenance_started.wait(), timeout=0.5)
        maintenance_task = manager._control_maintenance_task
        assert maintenance_task is not None and not maintenance_task.done()

        started = asyncio.get_running_loop().time()
        manager._inflight["message-1"] = {"state": "awaiting_confirmation"}
        manager._save_inflight()
        await asyncio.wait_for(processed.wait(), timeout=0.5)
        latency = asyncio.get_running_loop().time() - started

        assert latency < 0.25
        assert not maintenance_task.done()
        await asyncio.wait_for(control_task, timeout=0.5)
        release_maintenance.set()
        await asyncio.wait_for(maintenance_task, timeout=0.5)
    finally:
        release_maintenance.set()
        for task in (control_task, maintenance_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (control_task, maintenance_task) if task is not None),
            return_exceptions=True,
        )

    assert manager._activity["inflight_cycles"] == 1
    activity_key = {
        "handshake": "handshake_runs",
        "liveness": "liveness_runs",
        "core_health": "core_health_checks",
    }[maintenance_kind]
    assert manager._activity[activity_key] == 1


@pytest.mark.asyncio
@pytest.mark.real_wall_clock
async def test_control_loop_wakes_after_a_real_minute_idle(tmp_path):
    manager = object.__new__(ProtocolManager)
    now = time.time()
    quiet_until = now + 120.0
    manager._running = True
    manager._bootstrap_retry_seconds = 300.0
    manager._last_bootstrap_run = quiet_until
    manager._last_refresh_run = quiet_until
    manager._last_handshake_run = quiet_until
    manager._last_agent_snapshot_check = quiet_until
    manager._last_superloop_review = quiet_until
    manager._core_health_cache = (quiet_until, True)
    manager._force_handshake = False
    manager._poll_interval_seconds = 30.0
    manager._inflight = {}
    manager._inflight_path = tmp_path / "inflight.json"
    manager._activity = {}
    manager._control_wakeup = asyncio.Event()
    processed = asyncio.Event()
    process_calls = 0

    async def fake_process():
        nonlocal process_calls
        process_calls += 1
        processed.set()
        manager._running = False

    manager._process_inflight_once = fake_process
    task = asyncio.create_task(manager._control_loop())
    try:
        await asyncio.sleep(60.2)
        wakeups_while_idle = manager._activity.get("control_wakeups", 0)
        started = asyncio.get_running_loop().time()
        manager._inflight["message-1"] = {"state": "awaiting_confirmation"}
        manager._save_inflight()
        await asyncio.wait_for(processed.wait(), timeout=1.0)
        latency = asyncio.get_running_loop().time() - started
        await asyncio.wait_for(task, timeout=1.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert 2 <= wakeups_while_idle <= 3
    assert process_calls == 1
    assert latency < 0.75


def test_candidate_urls_follow_protocol_tls_setting(tmp_path):
    manager = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI1", "remote_port": 30264, "workbench_port": 18800},
        peer_registry=None,
        workbench_port=18800,
        use_tls=True,
    )

    urls = manager._candidate_urls("10.0.0.1", 30264, "/health")

    assert urls[0] == "https://10.0.0.1:30264/health"


def test_candidate_urls_follow_protocol_plain_http_setting(tmp_path):
    manager = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI1", "remote_port": 30264, "workbench_port": 18800},
        peer_registry=None,
        workbench_port=18800,
        use_tls=False,
    )

    urls = manager._candidate_urls("10.0.0.1", 30264, "/health")

    assert urls[0] == "http://10.0.0.1:30264/health"


def test_bootstrap_probe_ports_prefers_live_endpoint(tmp_path):
    manager = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI1", "remote_port": 8766, "workbench_port": 18800},
        peer_registry=None,
        workbench_port=18800,
    )

    ports = manager._bootstrap_probe_ports({"remote_port": 8767}, {"port": 30264})

    assert ports == [30264, 8767]


def test_bootstrap_probe_ports_adds_default_for_windows_peer(tmp_path):
    manager = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI1", "remote_port": 8766, "workbench_port": 18800},
        peer_registry=None,
        workbench_port=18800,
    )

    ports = manager._bootstrap_probe_ports({"remote_port": 40050, "platform": "windows"}, {})

    assert ports == [40050, 8766]


def test_bootstrap_probe_ports_does_not_default_wsl_peer(tmp_path):
    manager = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI1", "remote_port": 8766, "workbench_port": 18800},
        peer_registry=None,
        workbench_port=18800,
    )

    ports = manager._bootstrap_probe_ports({"remote_port": 8767, "platform": "wsl"}, {})

    assert ports == [8767]


def test_instances_config_is_reparsed_only_when_source_changes(tmp_path):
    instances_path = tmp_path / "instances.json"
    instances_path.write_text(
        json.dumps({"instances": {"hashi1": {"instance_id": "HASHI1"}}}),
        encoding="utf-8",
    )
    manager = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI4"},
        peer_registry=None,
        workbench_port=18800,
    )
    original_load_json = manager._load_json
    reads = []
    manager._load_json = lambda path: reads.append(path) or original_load_json(path)

    assert manager._load_instances()["hashi1"]["instance_id"] == "HASHI1"
    assert manager._load_instances()["hashi1"]["instance_id"] == "HASHI1"
    assert reads == [instances_path]
    assert manager._activity["instances_source_checks"] == 1

    instances_path.write_text(
        json.dumps(
            {
                "instances": {
                    "hashi1": {"instance_id": "HASHI1"},
                    "hashi2": {"instance_id": "HASHI2"},
                }
            }
        ),
        encoding="utf-8",
    )
    manager._last_instances_source_check_monotonic = 0.0

    assert manager._load_instances()["hashi2"]["instance_id"] == "HASHI2"
    assert reads == [instances_path, instances_path]
    assert manager._activity["instances_source_checks"] == 2


def test_bootstrap_known_peers_recovers_stale_windows_remote_port(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    captured = []

    class RegistryStub:
        def get_peer(self, instance_id):
            return None

        def on_peers_changed(self, peers):
            captured.extend(peers)

    manager = object.__new__(ProtocolManager)
    manager._hashi_root = hashi_root
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = RegistryStub()
    manager._load_instances = lambda: {
        "intel": {
            "instance_id": "INTEL",
            "display_name": "INTEL",
            "platform": "windows",
            "lan_ip": "192.168.50.6",
            "remote_port": 40050,
            "workbench_port": 18802,
        }
    }
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._candidate_hosts_for_entry = lambda entry: ["192.168.50.6"]
    manager._probe_instance_route = (
        lambda host, port, instance_id, timeout=2: host == "192.168.50.6" and int(port) == 8766 and instance_id == "INTEL"
    )

    asyncio.run(manager._bootstrap_known_peers())

    assert len(captured) == 1
    peer = captured[0]
    assert peer.host == "192.168.50.6"
    assert peer.port == 8766


def test_bootstrap_known_peers_tries_second_address_within_one_instance_budget(tmp_path):
    captured = []
    probes = []

    class RegistryStub:
        def get_peer(self, _instance_id):
            return None

        def on_peers_changed(self, peers):
            captured.extend(peers)

    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = RegistryStub()
    manager._activity = {}
    manager._route_probe_state = {}
    manager._last_successful_routes = {}
    manager._load_instances = lambda: {
        "intel": {
            "instance_id": "INTEL",
            "display_name": "Intel",
            "platform": "windows",
            "remote_port": 8766,
            "workbench_port": 18802,
        }
    }
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._candidate_hosts_for_entry = lambda _entry: ["192.0.2.1", "192.0.2.2"]
    manager._bootstrap_probe_ports = lambda _entry, _live=None: [8766]
    def probe(host, port, instance_id, timeout=2):
        probes.append((host, int(port), instance_id))
        if host == "192.0.2.1":
            time.sleep(0.1)
            return False
        return host == "192.0.2.2"

    manager._probe_instance_route = probe

    started = time.perf_counter()
    asyncio.run(manager._bootstrap_known_peers())
    elapsed = time.perf_counter() - started

    assert probes == [
        ("192.0.2.1", 8766, "INTEL"),
        ("192.0.2.2", 8766, "INTEL"),
    ]
    assert [(peer.host, peer.port) for peer in captured] == [("192.0.2.2", 8766)]
    assert 0.09 <= elapsed < 0.5


def test_bootstrap_known_peers_prefers_last_successful_address(tmp_path):
    captured = []
    probes = []

    class RegistryStub:
        def get_peer(self, _instance_id):
            return None

        def on_peers_changed(self, peers):
            captured.extend(peers)

    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = RegistryStub()
    manager._activity = {}
    manager._route_probe_state = {}
    manager._last_successful_routes = {"INTEL": ("192.0.2.2", 8766)}
    manager._load_instances = lambda: {
        "intel": {
            "instance_id": "INTEL",
            "display_name": "Intel",
            "platform": "windows",
            "remote_port": 8766,
            "workbench_port": 18802,
        }
    }
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._candidate_hosts_for_entry = lambda _entry: ["192.0.2.1", "192.0.2.2"]
    manager._bootstrap_probe_ports = lambda _entry, _live=None: [8766]
    manager._probe_instance_route = lambda host, port, instance_id, timeout=2: (
        probes.append((host, int(port), instance_id)) or host == "192.0.2.2"
    )

    asyncio.run(manager._bootstrap_known_peers())

    assert probes == [("192.0.2.2", 8766, "INTEL")]
    assert [(peer.host, peer.port) for peer in captured] == [("192.0.2.2", 8766)]


def test_bootstrap_bounds_multiple_offline_instances_with_concurrent_probes(tmp_path):
    probes = []

    class RegistryStub:
        def get_peer(self, _instance_id):
            return None

        def on_peers_changed(self, _peers):
            raise AssertionError("offline peers must not be registered")

    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = RegistryStub()
    manager._activity = {}
    manager._route_probe_state = {}
    manager._last_successful_routes = {}
    manager._load_instances = lambda: {
        name.lower(): {
            "instance_id": name,
            "display_name": name,
            "platform": "windows",
            "lan_ip": f"192.0.2.{index}",
            "remote_port": 8766,
        }
        for index, name in enumerate(("HASHI3", "HASHI7", "INTEL", "MSI"), 1)
    }
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._candidate_hosts_for_entry = lambda entry: [entry["lan_ip"]]
    manager._bootstrap_probe_ports = lambda _entry, _live=None: [8766]

    def unavailable(host, port, instance_id, timeout=2):
        probes.append((host, int(port), instance_id, timeout))
        time.sleep(0.15)
        return False

    manager._probe_instance_route = unavailable
    started = time.perf_counter()
    asyncio.run(manager._bootstrap_known_peers())
    elapsed = time.perf_counter() - started

    assert len(probes) == 4
    assert {probe[2] for probe in probes} == {"HASHI3", "HASHI7", "INTEL", "MSI"}
    assert elapsed < 0.45


def test_bootstrap_known_peers_leaves_existing_offline_peer_to_recovery_owner(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    stale_peer = PeerInfo(
        instance_id="INTEL",
        display_name="INTEL",
        host="192.168.50.6",
        port=40050,
        workbench_port=18802,
        platform="windows",
        properties={"live_status": "offline", "handshake_state": "handshake_timed_out"},
    )
    captured = []
    probes = []

    class RegistryStub:
        def get_peer(self, instance_id):
            return stale_peer

        def on_peers_changed(self, peers):
            captured.extend(peers)

    manager = object.__new__(ProtocolManager)
    manager._hashi_root = hashi_root
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = RegistryStub()
    manager._load_instances = lambda: {
        "intel": {
            "instance_id": "INTEL",
            "display_name": "INTEL",
            "platform": "windows",
            "lan_ip": "192.168.50.6",
            "remote_port": 40050,
            "workbench_port": 18802,
        }
    }
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._candidate_hosts_for_entry = lambda entry: ["192.168.50.6"]
    manager._probe_instance_route = (
        lambda host, port, instance_id, timeout=2: probes.append(
            (host, int(port), instance_id)
        )
        or True
    )

    asyncio.run(manager._bootstrap_known_peers())

    assert probes == []
    assert captured == []


def test_bootstrap_known_peers_skips_existing_online_peer(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    online_peer = PeerInfo(
        instance_id="INTEL",
        display_name="INTEL",
        host="192.168.50.6",
        port=8766,
        workbench_port=18802,
        platform="windows",
        properties={"live_status": "online", "handshake_state": "handshake_accepted"},
    )
    captured = []

    class RegistryStub:
        def get_peer(self, instance_id):
            return online_peer

        def on_peers_changed(self, peers):
            captured.extend(peers)

    manager = object.__new__(ProtocolManager)
    manager._hashi_root = hashi_root
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = RegistryStub()
    manager._load_instances = lambda: {
        "intel": {
            "instance_id": "INTEL",
            "display_name": "INTEL",
            "platform": "windows",
            "lan_ip": "192.168.50.6",
            "remote_port": 40050,
            "workbench_port": 18802,
        }
    }
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._candidate_hosts_for_entry = lambda entry: ["192.168.50.6"]
    manager._probe_route = lambda host, port, timeout=2: True

    asyncio.run(manager._bootstrap_known_peers())

    assert captured == []


def test_bootstrap_known_peers_skips_existing_peer_owned_by_live_discovery(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    existing_peer = PeerInfo(
        instance_id="INTEL",
        display_name="INTEL",
        host="192.168.50.6",
        port=8766,
        workbench_port=18802,
        platform="windows",
        properties={"live_status": "offline", "handshake_state": "handshake_timed_out", "preferred_backend": "lan"},
    )
    captured = []

    class RegistryStub:
        def get_peer(self, instance_id):
            return existing_peer

        def on_peers_changed(self, peers):
            captured.extend(peers)

    manager = object.__new__(ProtocolManager)
    manager._hashi_root = hashi_root
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = RegistryStub()
    manager._load_instances = lambda: {
        "intel": {
            "instance_id": "INTEL",
            "display_name": "INTEL",
            "platform": "windows",
            "lan_ip": "192.168.50.6",
            "remote_port": 40050,
            "workbench_port": 18802,
        }
    }
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._candidate_hosts_for_entry = lambda entry: ["192.168.50.6"]
    manager._probe_instance_route = lambda host, port, instance_id, timeout=2: True

    asyncio.run(manager._bootstrap_known_peers())

    assert captured == []


def test_bootstrap_known_peers_logs_when_no_probe_ports(caplog, tmp_path):
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._peer_registry = None
    manager._load_instances = lambda: {"hashi2": {"instance_id": "HASHI2"}}
    manager._dedupe_bootstrap_instances = lambda instances: instances
    manager._bootstrap_probe_ports = lambda entry, live_entry=None: []

    caplog.set_level("DEBUG", logger="remote.protocol_manager")

    asyncio.run(manager._bootstrap_known_peers())

    assert "Bootstrap: HASHI2 has no live or fallback probe ports, skipping" in caplog.text


def test_bootstrap_probe_rejects_mismatched_instance_identity():
    manager = object.__new__(ProtocolManager)
    manager._use_tls = False
    manager._candidate_urls = lambda host, port, path: [f"http://{host}:{port}{path}"]
    manager._get_json = lambda url, timeout=2: {
        "ok": True,
        "instance": {"instance_id": "HASHI1"},
    }

    assert manager._probe_instance_route("127.0.0.1", 8766, "WATCHTOWER_VALIDATE2") is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode-bit contract")
def test_live_endpoints_file_is_private(tmp_path):
    write_live_endpoints(
        tmp_path,
        [
            PeerInfo(
                instance_id="HASHI2",
                display_name="HASHI2",
                host="192.168.50.21",
                port=30264,
                workbench_port=18802,
                platform="wsl",
            )
        ],
    )

    mode = (tmp_path / "state" / "remote_live_endpoints.json").stat().st_mode

    assert stat.S_IMODE(mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode-bit contract")
def test_remove_live_endpoint_removes_only_matching_instance(tmp_path):
    write_live_endpoints(
        tmp_path,
        [
            PeerInfo(
                instance_id="HASHI2",
                display_name="HASHI2",
                host="192.168.50.21",
                port=30264,
                workbench_port=18802,
                platform="wsl",
            ),
            PeerInfo(
                instance_id="HASHI3",
                display_name="HASHI3",
                host="192.168.0.212",
                port=30265,
                workbench_port=18803,
                platform="linux",
            ),
        ],
    )

    assert remove_live_endpoint(tmp_path, "hashi2") is True

    endpoints = read_live_endpoints(tmp_path)
    assert "hashi2" not in endpoints
    assert endpoints["hashi3"]["port"] == 30265
    mode = (tmp_path / "state" / "remote_live_endpoints.json").stat().st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_write_live_endpoints_can_preserve_self_endpoint(tmp_path):
    write_live_endpoint(
        tmp_path,
        PeerInfo(
            instance_id="HASHI9",
            display_name="HASHI9",
            host="192.168.50.21",
            port=35821,
            workbench_port=18819,
            platform="windows",
        ),
    )
    write_live_endpoints(
        tmp_path,
        [
            PeerInfo(
                instance_id="HASHI2",
                display_name="HASHI2",
                host="192.168.50.21",
                port=8767,
                workbench_port=18802,
                platform="wsl",
            )
        ],
        preserve_existing=True,
    )

    endpoints = read_live_endpoints(tmp_path)
    assert endpoints["hashi9"]["port"] == 35821
    assert endpoints["hashi2"]["port"] == 8767


def test_write_live_endpoints_can_preserve_only_selected_existing_endpoint(tmp_path):
    write_live_endpoint(
        tmp_path,
        PeerInfo(
            instance_id="HASHI9",
            display_name="HASHI9",
            host="192.168.50.21",
            port=35821,
            workbench_port=18819,
            platform="windows",
        ),
    )
    write_live_endpoint(
        tmp_path,
        PeerInfo(
            instance_id="WATCHTOWER",
            display_name="WatchTower",
            host="192.168.50.21",
            port=43766,
            workbench_port=18800,
            platform="windows",
        ),
    )
    write_live_endpoints(
        tmp_path,
        [],
        preserve_existing=True,
        preserve_instance_ids={"hashi9"},
    )

    endpoints = read_live_endpoints(tmp_path)
    assert set(endpoints) == {"hashi9"}
    assert endpoints["hashi9"]["port"] == 35821


def test_tailscale_discovery_uses_live_endpoint_port(monkeypatch, tmp_path):
    status_path = tmp_path / "tailscale.json"
    status_path.write_text(
        json.dumps(
            {
                "Peer": {
                    "node1": {
                        "Online": True,
                        "HostName": "hashi2",
                        "TailscaleIPs": ["100.64.0.2"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HASHI_TAILSCALE_STATUS_JSON", str(status_path))
    (tmp_path / "instances.json").write_text(
        json.dumps({"instances": {"hashi2": {"instance_id": "HASHI2", "remote_port": 8767}}}),
        encoding="utf-8",
    )
    write_live_endpoints(
        tmp_path,
        [
            PeerInfo(
                instance_id="HASHI2",
                display_name="HASHI2",
                host="192.168.50.21",
                port=30264,
                workbench_port=18802,
                platform="wsl",
            )
        ],
    )
    discovery = TailscaleDiscovery("HASHI1", tmp_path)

    peers = discovery._load_peers()

    assert peers[0].port == 30264
    assert peers[0].properties["live_endpoint_source"] == "cache"


@pytest.mark.asyncio
async def test_tailscale_failure_backoff_never_busy_polls(tmp_path, monkeypatch):
    discovery = TailscaleDiscovery("HASHI1", tmp_path, poll_seconds=60)
    discovery._running = True
    sleeps = []

    async def fail_refresh():
        raise OSError("tailscale unavailable")

    async def stop_after_sleep(delay):
        sleeps.append(delay)
        discovery._running = False

    monkeypatch.setattr(discovery, "_refresh_once", fail_refresh)
    monkeypatch.setattr("remote.peer.tailscale.asyncio.sleep", stop_after_sleep)

    await discovery._poll_loop()

    assert sleeps == [60.0]
    assert discovery.get_status()["retry_count"] == 1


def test_local_agents_snapshot_marks_fresh_directory_state(tmp_path):
    (tmp_path / "agents.json").write_text(
        json.dumps({"agents": [{"name": "zelda", "display_name": "Zelda", "is_active": True}]}),
        encoding="utf-8",
    )
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    snapshot = ProtocolManager.get_local_agents_snapshot(manager)

    assert snapshot[0]["agent_name"] == "zelda"
    assert snapshot[0]["directory_state"] == "fresh"
    assert snapshot[0]["agent_snapshot_version"]


def test_unchanged_agent_snapshot_does_not_reread_file(tmp_path):
    (tmp_path / "agents.json").write_text(
        json.dumps({"agents": [{"name": "zelda", "is_active": True}]}),
        encoding="utf-8",
    )
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    first = ProtocolManager.get_local_agents_snapshot(manager)
    second = ProtocolManager.get_local_agents_snapshot(manager)

    assert second == first
    assert manager._activity["agent_snapshot_file_reads"] == 1


def test_core_online_reads_cached_health_without_probing_network():
    manager = object.__new__(ProtocolManager)
    manager._core_health_cache = (0.0, True)
    manager._local_workbench_routes = lambda: (_ for _ in ()).throw(
        AssertionError("cached health reads must not enumerate network routes")
    )
    manager._probe_local_workbench = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("cached health reads must not perform network probes")
    )

    assert ProtocolManager._core_online(manager) is True


def test_core_health_refresh_runs_blocking_probes_off_event_loop(monkeypatch):
    manager = object.__new__(ProtocolManager)
    manager._core_health_cache = (0.0, False)
    manager._local_workbench_routes = lambda: [("127.0.0.1", 18804)]
    events = []

    async def fake_to_thread(callback):
        events.append("offloaded")
        return callback()

    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)
    manager._probe_local_workbench = lambda host, port, timeout: (
        events.append((host, port, timeout)) or True
    )

    assert asyncio.run(ProtocolManager._refresh_core_online(manager)) is True
    assert events == ["offloaded", ("127.0.0.1", 18804, 0.4)]
    assert ProtocolManager._core_online(manager) is True


def test_local_agents_snapshot_marks_stale_when_core_is_offline(tmp_path):
    (tmp_path / "agents.json").write_text(
        json.dumps({"agents": [{"name": "zelda", "display_name": "Zelda", "is_active": True}]}),
        encoding="utf-8",
    )
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: False

    snapshot = ProtocolManager.get_local_agents_snapshot(manager)
    state = ProtocolManager.get_local_agent_directory_state(manager)

    assert snapshot[0]["directory_state"] == "stale"
    assert state["directory_state"] == "stale"


def test_agent_snapshot_change_forces_handshake(tmp_path):
    agents_path = tmp_path / "agents.json"
    agents_path.write_text(json.dumps({"agents": [{"name": "zelda", "is_active": True}]}), encoding="utf-8")
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is False
    agents_path.write_text(json.dumps({"agents": [{"name": "akane", "is_active": True}]}), encoding="utf-8")

    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is True
    assert manager._force_handshake is True


def test_agent_snapshot_refresh_detects_same_size_content_change_with_restored_mtime(tmp_path):
    agents_path = tmp_path / "agents.json"
    original = json.dumps({"agents": [{"name": "zelda", "is_active": True}]})
    agents_path.write_text(original, encoding="utf-8")
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    initial = ProtocolManager.get_local_agents_snapshot(manager)
    assert [item["agent_name"] for item in initial] == ["zelda"]

    stat_before = agents_path.stat()
    original_atime_ns = stat_before.st_atime_ns
    original_mtime_ns = stat_before.st_mtime_ns

    # "zelda" -> "akane" keeps the exact same byte length.
    replacement = json.dumps({"agents": [{"name": "akane", "is_active": True}]})
    assert len(replacement.encode("utf-8")) == len(original.encode("utf-8"))
    agents_path.write_text(replacement, encoding="utf-8")

    # Restore the original modification timestamp so (mtime_ns, size) is
    # indistinguishable from the previous revision.
    os.utime(agents_path, ns=(original_atime_ns, original_mtime_ns))
    assert agents_path.stat().st_size == stat_before.st_size
    assert agents_path.stat().st_mtime_ns == original_mtime_ns

    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is True
    assert manager._force_handshake is True

    refreshed = ProtocolManager.get_local_agents_snapshot(manager)
    assert [item["agent_name"] for item in refreshed] == ["akane"]


def test_agent_snapshot_refresh_unchanged_content_does_not_repeat_handshake(tmp_path):
    agents_path = tmp_path / "agents.json"
    agents_path.write_text(json.dumps({"agents": [{"name": "zelda", "is_active": True}]}), encoding="utf-8")
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is False
    manager._force_handshake = False
    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is False
    assert manager._force_handshake is False


def test_agent_snapshot_refresh_detects_rapid_consecutive_changes(tmp_path):
    agents_path = tmp_path / "agents.json"
    agents_path.write_text(json.dumps({"agents": [{"name": "alpha", "is_active": True}]}), encoding="utf-8")
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is False
    agents_path.write_text(json.dumps({"agents": [{"name": "beta", "is_active": True}]}), encoding="utf-8")
    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is True
    agents_path.write_text(json.dumps({"agents": [{"name": "gamma", "is_active": True}]}), encoding="utf-8")
    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is True


def test_agent_snapshot_refresh_unchanged_content_does_not_reparse_json(tmp_path, monkeypatch):
    agents_path = tmp_path / "agents.json"
    agents_path.write_text(json.dumps({"agents": [{"name": "zelda", "is_active": True}]}), encoding="utf-8")
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    # Establish the baseline version and directory state first.
    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is False

    parse_calls = []
    real_loads = protocol_manager_module.json.loads

    def counting_loads(*args, **kwargs):
        parse_calls.append(1)
        return real_loads(*args, **kwargs)

    monkeypatch.setattr(protocol_manager_module.json, "loads", counting_loads)

    assert ProtocolManager._refresh_local_agent_snapshot_if_changed(manager) is False
    assert parse_calls == []


def test_local_agents_snapshot_missing_file_keeps_previous_snapshot(tmp_path):
    agents_path = tmp_path / "agents.json"
    agents_path.write_text(json.dumps({"agents": [{"name": "zelda", "is_active": True}]}), encoding="utf-8")
    manager = object.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._core_online = lambda: True

    initial = ProtocolManager.get_local_agents_snapshot(manager)
    assert [item["agent_name"] for item in initial] == ["zelda"]

    agents_path.unlink()

    snapshot = ProtocolManager.get_local_agents_snapshot(manager)
    assert [item["agent_name"] for item in snapshot] == ["zelda"]
    assert snapshot[0]["directory_state"] == "stale"


def test_registry_prunes_legacy_alias_with_same_host_and_workbench(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi1": {"instance_id": "HASHI1", "platform": "wsl"},
                    "msi": {
                        "instance_id": "MSI",
                        "display_name": "MSI",
                        "platform": "windows",
                        "api_host": "192.168.50.41",
                        "lan_ip": "192.168.50.41",
                        "remote_port": 8767,
                        "workbench_port": 8779,
                        "protocol_version": "2.0",
                        "capabilities": ["handshake_v2"],
                        "host_identity": "desktopvn0amd7",
                        "environment_kind": "windows",
                        "handshake_state": "handshake_accepted",
                        "live_status": "online",
                    },
                    "hashi-desktop": {
                        "instance_id": "HASHI-DESKTOP",
                        "display_name": "HASHI Desktop",
                        "platform": "windows",
                        "api_host": "192.168.50.41",
                        "lan_ip": "192.168.50.41",
                        "remote_port": 8767,
                        "workbench_port": 8779,
                        "protocol_version": "1.0",
                        "capabilities": [],
                        "handshake_state": "handshake_timed_out",
                        "live_status": "offline",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI1")
    registry._peers = {
        "MSI": PeerInfo(
            instance_id="MSI",
            display_name="MSI",
            host="192.168.50.41",
            port=8767,
            workbench_port=8779,
            platform="windows",
            protocol_version="2.0",
            capabilities=["handshake_v2"],
            properties={
                "address_candidates": [{"host": "192.168.50.41", "scope": "lan"}],
                "handshake_state": "handshake_accepted",
                "live_status": "online",
                "host_identity": "desktopvn0amd7",
                "environment_kind": "windows",
            },
        ),
        "HASHI-DESKTOP": PeerInfo(
            instance_id="HASHI-DESKTOP",
            display_name="HASHI Desktop",
            host="192.168.50.41",
            port=8767,
            workbench_port=8779,
            platform="windows",
            protocol_version="1.0",
            capabilities=[],
            properties={
                "address_candidates": [{"host": "192.168.50.41", "scope": "peer"}],
                "handshake_state": "handshake_timed_out",
                "live_status": "offline",
            },
        ),
    }
    registry._observations = {
        "MSI": {"lan": registry._peers["MSI"]},
        "HASHI-DESKTOP": {"bootstrap": registry._peers["HASHI-DESKTOP"]},
    }

    assert registry._prune_duplicate_peer_aliases() is True
    assert set(registry._peers) == {"MSI"}

    instances = json.loads((hashi_root / "instances.json").read_text(encoding="utf-8"))["instances"]
    pruned, changed = registry._prune_duplicate_instance_aliases(instances)

    assert changed is True
    assert "msi" in pruned
    assert "hashi-desktop" not in pruned


def test_registry_prunes_failed_legacy_alias_with_obsolete_remote_port(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI1")

    instances = {
        "msi": {
            "instance_id": "MSI",
            "display_name": "MSI",
            "platform": "windows",
            "api_host": "192.168.50.41",
            "lan_ip": "192.168.50.41",
            "remote_port": 8767,
            "workbench_port": 8779,
            "_discovery": "lan",
            "protocol_version": "2.0",
            "capabilities": ["handshake_v2"],
            "host_identity": "desktopvn0amd7",
            "environment_kind": "windows",
            "handshake_state": "handshake_accepted",
            "live_status": "online",
        },
        "hashi-desktop": {
            "instance_id": "HASHI-DESKTOP",
            "display_name": "HASHI Desktop",
            "platform": "windows",
            "api_host": "192.168.50.41",
            "lan_ip": "192.168.50.41",
            "remote_port": 8768,
            "workbench_port": 8779,
            "_discovery": "bootstrap",
            "protocol_version": "1.0",
            "capabilities": [],
            "handshake_state": "handshake_timed_out",
            "live_status": "offline",
        },
    }

    pruned, changed = registry._prune_duplicate_instance_aliases(instances)

    assert changed is True
    assert "msi" in pruned
    assert "hashi-desktop" not in pruned


def test_registry_keeps_distinct_live_peers_with_same_host_and_workbench(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi2": {"instance_id": "HASHI2", "platform": "wsl"},
                    "hashi1": {"instance_id": "HASHI1", "platform": "wsl"},
                    "watchtower": {"instance_id": "WATCHTOWER", "platform": "wsl"},
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI2")
    registry._observations = {
        "HASHI1": {
            "lan": PeerInfo(
                instance_id="HASHI1",
                display_name="HASHI1 (WSL)",
                host="127.0.0.1",
                port=8766,
                workbench_port=18800,
                platform="wsl",
                protocol_version="2.0",
                capabilities=["handshake_v2"],
                properties={
                    "discovery": "lan",
                    "host_identity": "sample-host",
                    "environment_kind": "wsl",
                    "last_seen_ok": int(time.time()),
                    "handshake_state": "handshake_accepted",
                    "live_status": "online",
                    "address_candidates": [{"host": "192.168.50.21", "scope": "lan"}],
                },
            )
        },
        "WATCHTOWER": {
            "lan": PeerInfo(
                instance_id="WATCHTOWER",
                display_name="HASHI Watchtower",
                host="127.0.0.1",
                port=35990,
                workbench_port=18800,
                platform="wsl",
                protocol_version="2.0",
                capabilities=["handshake_v2", "rescue_start"],
                properties={
                    "discovery": "lan",
                    "host_identity": "sample-host",
                    "environment_kind": "wsl",
                    "address_candidates": [{"host": "192.168.50.21", "scope": "lan"}],
                },
            )
        },
    }

    registry._rebuild_canonical_peers()

    assert set(registry._peers) == {"HASHI1", "WATCHTOWER"}
    assert registry._prune_duplicate_peer_aliases() is False
    assert set(registry._peers) == {"HASHI1", "WATCHTOWER"}


def test_registry_keeps_distinct_live_instance_entries_with_same_host_and_workbench(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI2")

    instances = {
        "hashi1": {
            "instance_id": "HASHI1",
            "display_name": "HASHI1 (WSL)",
            "platform": "wsl",
            "api_host": "127.0.0.1",
            "lan_ip": "192.168.50.21",
            "remote_port": 8766,
            "workbench_port": 18800,
            "_discovery": "lan",
            "protocol_version": "2.0",
            "capabilities": ["handshake_v2"],
            "host_identity": "sample-host",
            "environment_kind": "wsl",
            "handshake_state": "handshake_accepted",
            "live_status": "online",
        },
        "watchtower": {
            "instance_id": "WATCHTOWER",
            "display_name": "HASHI Watchtower",
            "platform": "wsl",
            "api_host": "127.0.0.1",
            "lan_ip": "192.168.50.21",
            "remote_port": 35990,
            "workbench_port": 18800,
            "_discovery": "lan",
            "protocol_version": "2.0",
            "capabilities": ["handshake_v2", "rescue_start"],
            "host_identity": "sample-host",
            "environment_kind": "wsl",
            "live_status": "online",
        },
    }

    pruned, changed = registry._prune_duplicate_instance_aliases(instances)

    assert changed is False
    assert set(pruned) == {"hashi1", "watchtower"}


def test_registry_keeps_distinct_mixed_backend_entries_with_same_host_and_workbench_but_different_remote_port(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    registry = PeerRegistry(hashi_root, "HASHI1")

    instances = {
        "hashi9": {
            "instance_id": "HASHI9",
            "platform": "windows",
            "api_host": "192.168.50.21",
            "lan_ip": "192.168.50.21",
            "remote_port": 35821,
            "workbench_port": 18800,
            "_discovery": "bootstrap_fallback",
            "live_status": "stale",
        },
        "watchtower": {
            "instance_id": "WATCHTOWER",
            "platform": "windows",
            "api_host": "192.168.50.21",
            "lan_ip": "192.168.50.21",
            "remote_port": 43766,
            "workbench_port": 18800,
            "_discovery": "lan",
            "live_status": "online",
        },
    }

    pruned, changed = registry._prune_duplicate_instance_aliases(instances)

    assert changed is False
    assert set(pruned) == {"hashi9", "watchtower"}


def test_render_remote_peer_block_keeps_remote_list_compact():
    dummy = _RemoteListDummy()
    now = int(time.time())

    lines = dummy._render_remote_peer_block(
        {
            "instance_id": "HASHI1",
            "properties": {
                "live_status": "online",
                "handshake_state": "handshake_accepted",
                "last_seen_ok": now - 11,
                "last_handshake_at": now - 11,
                "remote_agents": [{}] * 18,
                "directory_state": "fresh",
                "agent_snapshot_version": "8e7c4adabb8048e8",
                "preferred_backend": "lan",
            },
            "capabilities": ["rescue_control"],
        }
    )

    joined = "\n".join(lines)
    assert "agents: <code>18</code>" in joined
    assert "seen: <code>11s ago</code>" in joined
    assert "backend:" not in joined
    assert "directory:" not in joined
    assert "snapshot:" not in joined
    assert "state:" not in joined
    assert "watchtower:" not in joined
    assert "supervisor:" not in joined


def test_render_remote_peer_block_shows_handshake_only_when_never_seen():
    dummy = _RemoteListDummy()
    now = int(time.time())

    lines = dummy._render_remote_peer_block(
        {
            "instance_id": "INTEL",
            "properties": {
                "live_status": "offline",
                "handshake_state": "handshake_timed_out",
                "last_handshake_at": now - 20,
                "remote_agents": [],
            },
            "capabilities": [],
        }
    )

    joined = "\n".join(lines)
    assert "last handshake: <code>20s ago</code>" in joined
    assert "seen:" not in joined
    assert "route:" not in joined
    assert "addr:" not in joined
    assert "agents:" not in joined


def test_render_remote_peer_block_keeps_offline_rows_compact():
    dummy = _RemoteListDummy()
    now = int(time.time())

    lines = dummy._render_remote_peer_block(
        {
            "instance_id": "MSI",
            "host": "192.168.50.41",
            "port": 8767,
            "properties": {
                "live_status": "offline",
                "handshake_state": "handshake_timed_out",
                "last_seen_ok": now - 300,
                "last_handshake_at": now - 120,
                "last_error": "connection refused",
                "last_refresh_error": "refresh timed out",
                "remote_agents": [{}] * 5,
            },
            "capabilities": [],
        }
    )

    joined = "\n".join(lines)
    assert "🔴 offline <b>MSI</b>" in joined
    assert "seen: <code>5m ago</code>" in joined
    assert "route:" not in joined
    assert "addr:" not in joined
    assert "network:" not in joined
    assert "agents:" not in joined
    assert "error:" not in joined
    assert "refresh:" not in joined


def test_registry_prunes_stale_legacy_instance_not_in_live_peers(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    state_home = tmp_path / "state-home"
    state_home.mkdir()
    old_seen = int(time.time()) - (25 * 3600)
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi1": {"instance_id": "HASHI1", "platform": "wsl"},
                    "msi": {
                        "instance_id": "MSI",
                        "display_name": "MSI",
                        "platform": "windows",
                        "lan_ip": "192.168.50.41",
                        "remote_port": 8767,
                        "_discovery": "lan",
                        "last_seen": old_seen,
                        "last_seen_ok": old_seen,
                        "last_seen_error": int(time.time()),
                        "last_handshake_at": int(time.time()),
                        "live_status": "offline",
                        "active": False,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    original_home = Path.home
    Path.home = staticmethod(lambda: state_home)
    try:
        registry = PeerRegistry(hashi_root, "HASHI1")

        registry._sync_to_instances_json()
    finally:
        Path.home = original_home

    instances = json.loads((hashi_root / "instances.json").read_text(encoding="utf-8"))["instances"]
    assert "hashi1" in instances
    assert "msi" not in instances


def test_registry_prunes_unknown_bootstrap_instance_without_live_timestamp(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi1": {"instance_id": "HASHI1", "platform": "wsl"},
                    "watchtower_validate2": {
                        "instance_id": "WATCHTOWER_VALIDATE2",
                        "platform": "windows",
                        "api_host": "127.0.0.1",
                        "lan_ip": "192.168.50.21",
                        "remote_port": 8766,
                        "workbench_port": 18800,
                        "_discovery": "bootstrap",
                        "last_seen": int(time.time()),
                        "last_seen_ok": 0,
                        "live_status": "unknown",
                        "active": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI1")

    registry._sync_to_instances_json()

    instances = json.loads((hashi_root / "instances.json").read_text(encoding="utf-8"))["instances"]
    assert "hashi1" in instances
    assert "watchtower_validate2" not in instances


def test_registry_sync_writes_prune_only_changes_without_live_peers(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi1": {"instance_id": "HASHI1", "platform": "wsl"},
                    "watchtower_validate2": {
                        "instance_id": "WATCHTOWER_VALIDATE2",
                        "platform": "windows",
                        "api_host": "127.0.0.1",
                        "lan_ip": "192.168.50.21",
                        "remote_port": 8766,
                        "workbench_port": 18800,
                        "_discovery": "bootstrap",
                        "last_seen": int(time.time()),
                        "last_seen_ok": 0,
                        "live_status": "unknown",
                        "active": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI1")
    registry._peers = {}

    registry._sync_to_instances_json()

    instances = json.loads((hashi_root / "instances.json").read_text(encoding="utf-8"))["instances"]
    assert set(instances) == {"hashi1"}


def test_registry_missing_legacy_instances_file_keeps_live_cache_without_warning(
    tmp_path,
    monkeypatch,
    caplog,
):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    state_home = tmp_path / "state-home"
    state_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: state_home))
    registry = PeerRegistry(hashi_root, "HASHI3")
    registry._peers = {
        "HASHI2": PeerInfo(
            instance_id="HASHI2",
            display_name="HASHI2",
            host="192.0.2.211",
            port=8767,
            workbench_port=18802,
            platform="wsl",
            properties={"live_status": "online", "last_seen_ok": int(time.time())},
        )
    }

    with caplog.at_level("WARNING", logger="remote.peer.registry"):
        registry._sync_to_instances_json()

    assert not (hashi_root / "instances.json").exists()
    assert read_live_endpoints(hashi_root)["hashi2"]["remote_port"] == 8767
    assert "instances.json not found" not in caplog.text


def test_registry_keeps_current_peer_even_when_legacy_timestamp_is_old(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    old_seen = int(time.time()) - (25 * 3600)
    (hashi_root / "instances.json").write_text(
        json.dumps(
            {
                "instances": {
                    "hashi1": {"instance_id": "HASHI1", "platform": "wsl"},
                    "intel": {
                        "instance_id": "INTEL",
                        "display_name": "INTEL",
                        "platform": "windows",
                        "lan_ip": "192.168.50.6",
                        "remote_port": 8766,
                        "_discovery": "lan",
                        "last_seen": old_seen,
                        "last_seen_ok": old_seen,
                        "live_status": "offline",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI1")
    registry._peers = {
        "INTEL": PeerInfo(
            instance_id="INTEL",
            display_name="INTEL",
            host="192.168.50.6",
            port=8766,
            workbench_port=18802,
            platform="windows",
            properties={"discovery": "lan", "live_status": "online", "last_seen_ok": int(time.time())},
        )
    }
    registry._observations = {"INTEL": {"lan": registry._peers["INTEL"]}}

    registry._sync_to_instances_json()

    instances = json.loads((hashi_root / "instances.json").read_text(encoding="utf-8"))["instances"]
    assert "intel" in instances
    assert instances["intel"]["live_status"] == "online"


def test_registry_sync_skips_unchanged_optional_fields_but_persists_live_changes(tmp_path, monkeypatch):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps({"instances": {"hashi1": {"instance_id": "HASHI1", "platform": "wsl"}}}),
        encoding="utf-8",
    )
    state_home = tmp_path / "state-home"
    state_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: state_home))
    registry = PeerRegistry(hashi_root, "HASHI1")
    peer = PeerInfo(
        instance_id="INTEL", display_name="INTEL", host="192.168.50.6",
        port=8766, workbench_port=18802, platform="windows",
        properties={"discovery": "lan", "live_status": "online", "last_seen_ok": int(time.time())},
    )
    registry._peers = {"INTEL": peer}
    registry._observations = {"INTEL": {"lan": peer}}
    registry._sync_to_instances_json()

    writes = []
    original_write = peer_registry_module._write_json_atomic

    def recording_write(path, payload):
        writes.append(path)
        original_write(path, payload)

    monkeypatch.setattr(peer_registry_module, "_write_json_atomic", recording_write)
    registry._sync_to_instances_json()
    assert writes == []

    peer.properties["live_status"] = "offline"
    peer.properties["consecutive_failures"] = 2
    registry._sync_to_instances_json()
    assert writes == [hashi_root / "instances.json"]
    saved = json.loads((hashi_root / "instances.json").read_text(encoding="utf-8"))
    assert saved["instances"]["intel"]["live_status"] == "offline"


def test_registry_sync_salvages_and_rewrites_malformed_instances_json(tmp_path):
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        '{"instances":{"hashi1":{"instance_id":"HASHI1","platform":"wsl"}}} trailing-bytes',
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI1")
    now = int(time.time())
    registry._peers = {
        "INTEL": PeerInfo(
            instance_id="INTEL",
            display_name="INTEL",
            host="192.168.50.6",
            port=8766,
            workbench_port=18802,
            platform="windows",
            properties={"discovery": "lan", "live_status": "online", "last_seen_ok": now},
        )
    }
    registry._observations = {"INTEL": {"lan": registry._peers["INTEL"]}}

    registry._sync_to_instances_json()

    instances_path = hashi_root / "instances.json"
    data = json.loads(instances_path.read_text(encoding="utf-8"))
    assert "trailing-bytes" not in instances_path.read_text(encoding="utf-8")
    assert data["instances"]["intel"]["lan_ip"] == "192.168.50.6"


def test_parse_hchat_message_exposes_reply_body_for_loop_guard():
    parsed = parse_hchat_message("[hchat from rain@HASHI2] [hchat reply from lily] hello")

    assert parsed is not None
    assert parsed["agent"] == "rain"
    assert parsed["instance_id"] == "HASHI2"
    assert parsed["body"] == "[hchat reply from lily] hello"


def test_flex_hchat_cross_instance_reply_is_tagged(monkeypatch):
    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.name = "sakura"
    runtime.logger = Mock()
    runtime.orchestrator = None

    sent = {}

    def fake_send_hchat(to_agent, from_agent, text, target_instance=None, **kwargs):
        sent["to_agent"] = to_agent
        sent["from_agent"] = from_agent
        sent["text"] = text
        sent["target_instance"] = target_instance
        sent["kwargs"] = kwargs
        return True

    monkeypatch.setattr("tools.hchat_send.send_hchat", fake_send_hchat)
    monkeypatch.setattr("tools.hchat_send._load_config", lambda: {})
    monkeypatch.setattr("tools.hchat_send._get_instance_id", lambda _cfg: "HASHI1")

    item = SimpleNamespace(prompt="[hchat from rika@HASHI2] hello")

    outcome = asyncio.run(runtime._hchat_route_reply(item, "Roger that"))

    assert sent["to_agent"] == "rika"
    assert sent["from_agent"] == "sakura"
    assert sent["target_instance"] == "HASHI2"
    assert sent["text"].startswith("[hchat reply from sakura] Roger that")
    # A receipt carries no "repeat this verbatim" instruction any more.
    assert "show the reply body above verbatim" not in sent["text"]
    assert sent["text"].count("[hchat reply from sakura]") == 1
    assert outcome == {
        "attempted": True,
        "delivered": False,
        "surface": "hchat",
        "channel_key": "rika@HASHI2",
        "transport": "hchat",
        "disposition": "cross_instance_enqueued",
        "state": "queued",
    }


def test_flex_hchat_reply_body_is_not_replied_again(monkeypatch):
    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.name = "sakura"
    runtime.logger = Mock()
    runtime.orchestrator = None

    send_mock = Mock(return_value=True)
    monkeypatch.setattr("tools.hchat_send.send_hchat", send_mock)

    item = SimpleNamespace(prompt="[hchat from rika@HASHI2] [hchat reply from rika] done")

    asyncio.run(runtime._hchat_route_reply(item, "ack"))

    send_mock.assert_not_called()


def test_protocol_status_counts_only_active_inflight_messages():
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._peer_registry = None
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._capabilities = ["protocol_message_v1"]
    manager._inflight = {
        "active": {"state": "assistant_started"},
        "queued": {"state": "delivered_to_local_queue"},
        "sent": {"state": "reply_sent"},
        "failed": {"state": "failed"},
        "timed_out": {"state": "timed_out"},
    }
    manager._max_allowed_ttl = 8
    manager.get_local_agents_snapshot = lambda: []
    manager.get_local_agent_directory_state = lambda: {}
    manager.get_route_diagnostics = lambda: {}
    manager._local_network_profile = lambda: {}

    status = manager.get_protocol_status()

    assert status["inflight_count"] == 2
    assert status["inflight_total_count"] == 5
    assert status["inflight_terminal_count"] == 3
    assert "reply_soft_timeout_seconds" not in status
    assert "reply_hard_timeout_seconds" not in status


def test_protocol_message_preserves_hchat_sender_relay_and_private_proofs(tmp_path):
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI3"}
    manager._max_allowed_ttl = 8
    manager._inflight = {}
    manager._inflight_path = tmp_path / "inflight.json"
    manager._peer_registry = None
    manager.get_local_agents_snapshot = lambda: [{"agent_name": "sunny"}]
    manager._save_inflight = lambda: None

    async def enqueue(agent_name, text, **kwargs):
        manager._captured_enqueue = (agent_name, text, kwargs)
        return "req-private"

    manager._enqueue_local_prompt = enqueue
    proof = {"credential_id": "finance", "digest": "a" * 64}
    payload = {
        "message_type": "agent_message",
        "message_id": "wire-private-1",
        "idempotency_key": "hchat:wire-private-1",
        "originated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "conversation_id": "conv-private-1",
        "from_instance": "HASHI1",
        "from_agent": "sender",
        "to_instance": "HASHI3",
        "to_agent": "sunny",
        "body": {"text": "synthetic report"},
        "ttl": 8,
        "route_trace": ["HASHI1", "HASHI2"],
        "private_authorization_proofs": [proof],
        "authorization_resources": ["user:synthetic"],
        "_network_authenticated_instance": "HASHI2",
        "_network_authentication": "shared_network_hmac",
    }

    status, result = asyncio.run(manager.handle_protocol_message(payload))

    assert status == 202
    assert result["request_id"] == "req-private"
    agent, _prompt, kwargs = manager._captured_enqueue
    assert agent == "sunny"
    assert kwargs["authenticated_peer"] == "HASHI2"
    assert kwargs["route_trace"] == ["HASHI1", "HASHI2"]
    assert kwargs["private_authorization_proofs"] == [proof]
    assert kwargs["authorization_resources"] == ["user:synthetic"]


def test_protocol_message_forwards_only_server_verified_attachment_manifest(tmp_path):
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI3"}
    manager._max_allowed_ttl = 8
    manager._inflight = {}
    manager._inflight_path = tmp_path / "inflight.json"
    manager._peer_registry = None
    manager.get_local_agents_snapshot = lambda: [{"agent_name": "sunny"}]
    manager._save_inflight = lambda: None

    async def enqueue(agent_name, text, **kwargs):
        manager._captured_enqueue = (agent_name, text, kwargs)
        return "req-attachment"

    manager._enqueue_local_prompt = enqueue
    attachment = {
        "attachment_id": "att-1",
        "filename": "bundle.7z",
        "mime_type": "application/x-7z-compressed",
        "size_bytes": 7,
        "sha256": "a" * 64,
        "stored_path": str(tmp_path / "bundle.7z"),
    }
    payload = {
        "message_type": "agent_message",
        "message_id": "wire-attachment-1",
        "idempotency_key": "hchat:wire-attachment-1",
        "originated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "conversation_id": "conv-attachment-1",
        "from_instance": "HASHI1",
        "from_agent": "sender",
        "to_instance": "HASHI3",
        "to_agent": "sunny",
        "body": {"text": "inspect bundle", "attachments": [attachment]},
        "ttl": 8,
        "route_trace": ["HASHI1"],
        "_local_attachment_manifest_verified": True,
        "_network_authenticated_instance": "HASHI1",
        "_network_authentication": "shared_network_hmac",
    }

    status, result = asyncio.run(manager.handle_protocol_message(payload))

    assert status == 202
    assert result["request_id"] == "req-attachment"
    assert manager._captured_enqueue[2]["attachments"] == [
        {**attachment, "caption": None}
    ]

    payload["message_id"] = "wire-attachment-2"
    payload["idempotency_key"] = "hchat:wire-attachment-2"
    payload["_local_attachment_manifest_verified"] = False
    asyncio.run(manager.handle_protocol_message(payload))
    assert manager._captured_enqueue[2].get("attachments") is None


def test_protocol_ignores_legacy_reply_deadline_instead_of_timing_out():
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._inflight = {
        "active": {
            "state": "delivered_to_local_queue",
            "reply_hard_deadline": 1,
        }
    }
    manager._save_inflight = lambda: None

    async def no_change(item, *, now):
        del item, now
        return False

    manager._advance_inflight_item = no_change

    asyncio.run(manager._process_inflight_once())

    assert manager._inflight["active"]["state"] == "delivered_to_local_queue"


def test_protocol_reply_recovers_durable_identity_for_legacy_inflight_item():
    manager = ProtocolManager.__new__(ProtocolManager)
    async def resolve_request_identity(agent_name, request_id):
        assert (agent_name, request_id) == ("agent1", "req-legacy")
        return {
            "request_id": request_id,
            "session_id": "ses-legacy",
            "run_id": "run-legacy",
        }

    async def poll_session_result(agent_name, session_id, run_id):
        assert (agent_name, session_id, run_id) == (
            "agent1",
            "ses-legacy",
            "run-legacy",
        )
        return {
            "state": "completed",
            "request_id": "req-legacy",
            "text": "EXPECTED_REPLY",
        }

    sent = []

    async def send_agent_reply(_item, reply_text):
        sent.append(reply_text)
        return True

    manager._resolve_request_identity = resolve_request_identity
    manager._poll_session_result = poll_session_result
    manager._send_agent_reply = send_agent_reply
    item = {
        "to_agent": "agent1",
        "request_id": "req-legacy",
        "state": "delivered_to_local_queue",
    }

    changed = asyncio.run(manager._advance_inflight_item(item, now=100.0))

    assert changed is True
    assert item["session_id"] == "ses-legacy"
    assert item["run_id"] == "run-legacy"
    assert item["reply_text"] == "EXPECTED_REPLY"
    assert item["state"] == "reply_sent"
    assert sent == ["EXPECTED_REPLY"]


def test_protocol_reply_uses_canonical_run_result_not_transcript_matching():
    manager = ProtocolManager.__new__(ProtocolManager)

    async def poll_session_result(agent_name, session_id, run_id):
        assert agent_name == "agent1"
        assert session_id == "ses-1"
        assert run_id == "run-1"
        return {
            "state": "completed",
            "request_id": "req-1",
            "text": "EXPECTED_REPLY",
        }

    async def transcript_must_not_be_read(*_args, **_kwargs):
        raise AssertionError("typed Run correlation must not scan transcript text")

    sent = []

    async def send_agent_reply(_item, reply_text):
        sent.append(reply_text)
        return True

    manager._poll_session_result = poll_session_result
    manager._poll_transcript = transcript_must_not_be_read
    manager._send_agent_reply = send_agent_reply
    item = {
        "to_agent": "agent1",
        "request_id": "req-1",
        "session_id": "ses-1",
        "run_id": "run-1",
        "state": "delivered_to_local_queue",
    }

    changed = asyncio.run(manager._advance_inflight_item(item, now=100.0))

    assert changed is True
    assert item["reply_text"] == "EXPECTED_REPLY"
    assert item["state"] == "reply_sent"
    assert sent == ["EXPECTED_REPLY"]


def test_protocol_reply_claims_standard_fc_event_before_transport(tmp_path):
    from orchestrator.frontend_delivery import freeze_run_delivery_route
    from orchestrator.session_store import SessionStore

    hashi_root = tmp_path / "hashi"
    store = SessionStore(
        hashi_root / "state" / "sessions.sqlite3",
        instance_id="HASHI1",
        attachment_root=hashi_root / "media" / "session_attachments",
    )
    owner = "user:7"
    channel_key = "HASHI2:conv-1"
    session = store.resolve_session(
        owner_id=owner,
        agent_id="agent1",
        surface="remote",
        channel_key=channel_key,
    )
    accepted = store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id="agent1",
        request_id="req-remote-fc",
        text="question",
        source="protocol:message",
        idempotency_key="remote-fc-key",
        delivery_route=freeze_run_delivery_route(
            message_source_id="hchat",
            session_surface="remote",
            session_channel_key=channel_key,
            chat_id=7,
            telegram_requested=False,
        ),
    )
    store.mark_request_running(accepted.request_id, worker_id="test-worker")
    store.finish_request(
        accepted.request_id,
        success=True,
        assistant_text="standard reply",
    )

    manager = ProtocolManager.__new__(ProtocolManager)
    manager._hashi_root = hashi_root
    manager._instance_info = {"instance_id": "HASHI1"}
    sent = []

    async def send_agent_reply(_item, reply_text):
        sent.append(reply_text)
        return True

    manager._send_agent_reply = send_agent_reply
    item = {
        "message_id": "msg-1",
        "conversation_id": "conv-1",
        "from_instance": "HASHI2",
        "from_agent": "sender",
        "to_agent": "agent1",
        "request_id": accepted.request_id,
        "session_id": session["session_id"],
        "run_id": accepted.run_id,
        "reply_attachments": [],
    }

    first = asyncio.run(manager._dispatch_agent_reply(item, "untrusted fallback"))
    second = asyncio.run(manager._dispatch_agent_reply(item, "must not replay"))

    assert first == {"sent": True, "known_failure": False, "state": "delivered"}
    assert second == {
        "sent": True,
        "known_failure": False,
        "state": "already_completed",
    }
    assert sent == ["standard reply"]
    receipts = store.frontend_delivery_receipts(
        session_id=session["session_id"],
        owner_id=owner,
    )
    assert receipts[-1]["status"] == "delivered"


def _reply_payload(**overrides):
    payload = {
        "message_type": "agent_reply",
        "message_id": "msg-1:reply",
        "idempotency_key": "hchat:msg-1:reply",
        "originated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "conversation_id": "conv-1",
        "in_reply_to": "msg-1",
        "from_instance": "HASHI2",
        "from_agent": "rika",
        "to_instance": "HASHI1",
        "to_agent": "zelda",
        "body": {"text": "done"},
        "ttl": 8,
        "route_trace": ["HASHI2"],
    }
    payload.update(overrides)
    return payload


def _reply_manager(tmp_path):
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": "HASHI1"}
    manager._max_allowed_ttl = 8
    manager._inflight = {}
    manager._inflight_path = tmp_path / "inflight.json"
    manager._outbound_path = tmp_path / "outbound.json"
    manager.get_local_agents_snapshot = lambda: [{"agent_name": "zelda"}]

    async def enqueue(agent_name, text, **kwargs):
        manager._last_enqueue = (agent_name, text)
        manager._last_enqueue_kwargs = kwargs
        return "req-1"

    manager._enqueue_local_prompt = enqueue
    return manager


def test_agent_reply_rejects_missing_correlation_field(tmp_path):
    manager = _reply_manager(tmp_path)

    status, result = asyncio.run(manager._handle_agent_reply(_reply_payload(in_reply_to="")))

    assert status == 400
    assert result["body"]["code"] == "invalid_reply"


def test_agent_reply_rejects_route_trace_loop(tmp_path):
    manager = _reply_manager(tmp_path)

    status, result = asyncio.run(manager._handle_agent_reply(_reply_payload(route_trace=["HASHI2", "HASHI1"])))

    assert status == 409
    assert result["body"]["code"] == "loop_detected"


def test_agent_reply_dedupes_terminal_reply_without_second_enqueue(tmp_path):
    manager = _reply_manager(tmp_path)
    manager._inflight["msg-1:reply"] = {"state": "reply_delivered_locally", "request_id": "req-old"}

    status, result = asyncio.run(manager._handle_agent_reply(_reply_payload()))

    assert status == 200
    assert result["state"] == "reply_delivered_locally"
    assert not hasattr(manager, "_last_enqueue")


def test_agent_reply_sender_accepts_terminal_duplicate_as_delivery_success():
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI2"}
    manager._max_allowed_ttl = 8
    manager._peer_registry = None
    manager._resolve_peer_route = lambda _instance_id: {
        "instance_id": "HASHI3",
        "host": "peer.example",
        "port": 8769,
    }
    manager._candidate_urls = lambda host, port, path: [
        f"http://{host}:{port}{path}"
    ]
    sent = []

    def post(_url, payload, timeout):
        sent.append(payload)
        return {
            "ok": False,
            "message_type": "error",
            "body": {
                "code": "duplicate_message",
                "message": "Reply message already terminal",
                "retryable": False,
                "failed_message_id": "msg-1:reply",
                "conversation_id": "conv-1",
            },
            "__http_status": 409,
        }
    manager._post_json = post
    item = {
        "message_id": "msg-1",
        "conversation_id": "conv-1",
        "from_instance": "HASHI3",
        "from_agent": "agent1",
        "to_agent": "zhao_ling",
        "reply_target_agent": "agent1",
        "ttl": 8,
    }

    assert asyncio.run(manager._send_agent_reply(item, "done")) is True
    assert sent[0]["idempotency_key"] == "hchat:msg-1:reply"


def test_agent_reply_accepts_and_records_legacy_missing_correlation(tmp_path):
    manager = _reply_manager(tmp_path)
    payload = _reply_payload()

    status, result = asyncio.run(manager._handle_agent_reply(payload))

    assert status == 202
    assert result["state"] == "reply_delivered_locally"
    assert result["correlation_state"] == "missing_legacy_allowed"
    assert manager._inflight["msg-1:reply"]["state"] == "reply_delivered_locally"
    assert manager._inflight["msg-1:reply"]["correlation_state"] == "missing_legacy_allowed"
    assert manager._last_enqueue[0] == "zelda"
    assert manager._last_enqueue[1].startswith(
        "System exchange reply from rika@HASHI2:\ndone"
    )
    assert "Terminal protocol notice" in manager._last_enqueue[1]
    assert {
        key: manager._last_enqueue_kwargs[key]
        for key in (
            "exchange_kind",
            "message_id",
            "conversation_id",
            "from_instance",
            "from_agent",
            "terminal_response_text",
            "idempotency_key",
        )
    } == {
        "exchange_kind": "reply",
        "message_id": "msg-1:reply",
        "conversation_id": "conv-1",
        "from_instance": "HASHI2",
        "from_agent": "rika",
        "terminal_response_text": "done",
        "idempotency_key": "hchat:msg-1:reply",
    }
    assert manager._last_enqueue_kwargs["originated_at"] == payload["originated_at"]
    assert manager._last_enqueue_kwargs["payload_digest"].startswith("sha256:")


def test_protocol_reply_enqueue_is_idempotent_and_tool_terminal(monkeypatch):
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._workbench_port = 18804
    manager._local_workbench_routes = lambda: [("127.0.0.1", 18804)]
    manager._probe_local_workbench = lambda _host, _port: True
    captured = []

    def post(url, payload, timeout):
        captured.append((url, payload, timeout))
        return {
            "ok": True,
            "request_id": "req-terminal",
            "session_id": "ses-terminal",
            "run_id": "run-terminal",
            "message_id": "msg-terminal",
        }

    manager._post_json = post
    monkeypatch.setattr(
        "remote.protocol_manager.local_http_hosts",
        lambda: ("127.0.0.1",),
    )

    acceptance = asyncio.run(
        manager._enqueue_local_prompt(
            "zelda",
            "terminal reply",
            exchange_kind="reply",
            message_id="reply-1",
            conversation_id="conversation-1",
            from_instance="HASHI2",
            from_agent="rika",
            terminal_response_text="done",
        )
    )

    assert acceptance == {
        "request_id": "req-terminal",
        "session_id": "ses-terminal",
        "run_id": "run-terminal",
        "message_id": "msg-terminal",
    }
    # /api/chat acknowledges queue admission with a request id. It does not
    # return the later Telegram transport receipt.
    assert captured[0][0] == "http://127.0.0.1:18804/api/chat"
    payload = captured[0][1]
    assert payload["source"] == "protocol:reply"
    assert payload["idempotency_key"] == "hchat:reply-1"
    assert payload["request_metadata"]["system_exchange_terminal"] is True
    assert payload["request_metadata"]["system_exchange_terminal_text"] == "done"
    assert payload["request_metadata"]["tool_allowlist"] == []


def test_protocol_local_workbench_probe_rejects_wrong_instance_identity():
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._instance_info = {"instance_id": "HASHI3"}
    manager._workbench_identity_cache = {}
    manager._get_json = lambda _url, timeout: {
        "ok": True,
        "instance_id": "HASHI1",
        "workbench_endpoint": {"instance_id": "HASHI1"},
    }

    assert manager._probe_local_workbench("127.0.0.1", 18804) is False


def test_protocol_message_prompt_forbids_side_channel_ack():
    manager = ProtocolManager.__new__(ProtocolManager)

    prompt = manager._render_remote_message_prompt(
        "rika",
        "HASHI2",
        {"text": "please inspect this"},
    )

    assert "System exchange message from rika@HASHI2:\nplease inspect this" in prompt
    assert "respond once" in prompt
    assert "Do not send Hchat" in prompt
    assert "protocol returns this response automatically" in prompt


def test_protocol_terminal_reply_prompt_requires_verbatim_body_presentation():
    manager = ProtocolManager.__new__(ProtocolManager)
    body = "Review complete.\n\n- one\n- two"

    prompt = manager._render_remote_reply_prompt(
        "rika",
        "HASHI2",
        {"text": body},
    )

    assert prompt.startswith(f"System exchange reply from rika@HASHI2:\n{body}\n\n")
    assert "show the reply body above verbatim in your normal assistant response" not in prompt
    assert "archived for the user" in prompt
    assert "do not answer the peer" in prompt.lower()


def test_agent_reply_marks_existing_correlation_terminal(tmp_path):
    manager = _reply_manager(tmp_path)
    manager._inflight["msg-1"] = {"state": "outbound_sent", "conversation_id": "conv-1"}

    status, result = asyncio.run(manager._handle_agent_reply(_reply_payload()))

    assert status == 202
    assert result["correlation_state"] == "matched"
    assert manager._inflight["msg-1"]["state"] == "reply_delivered_locally"
    assert manager._inflight["msg-1"]["reply_message_id"] == "msg-1:reply"


def test_agent_reply_matches_outbound_correlation_file(tmp_path):
    manager = _reply_manager(tmp_path)
    manager._outbound_path.write_text(
        json.dumps(
            {
                "messages": {
                    "msg-1": {
                        "message_id": "msg-1",
                        "conversation_id": "conv-1",
                        "state": "delivered_to_local_queue",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    status, result = asyncio.run(manager._handle_agent_reply(_reply_payload()))

    assert status == 202
    assert result["correlation_state"] == "matched_outbound"
    saved = json.loads(manager._outbound_path.read_text(encoding="utf-8"))
    assert saved["messages"]["msg-1"]["state"] == "reply_delivered_locally"
    assert saved["messages"]["msg-1"]["reply_message_id"] == "msg-1:reply"


def test_protocol_manager_marks_nonterminal_inflight_abandoned_after_restart(tmp_path, monkeypatch):
    state_dir = tmp_path / ".hashi-remote"
    state_dir.mkdir()
    inflight_path = state_dir / "protocol_inflight_hashi1.json"
    inflight_path.write_text(
        json.dumps(
            {
                "messages": {
                    "active": {"state": "assistant_started"},
                    "sent": {"state": "reply_sent"},
                    "reply": {"state": "reply_delivered_locally"},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("remote.protocol_manager.Path.home", lambda: tmp_path)

    manager = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI1"},
        peer_registry=None,
        workbench_port=18800,
    )

    assert manager._inflight["active"]["state"] == "abandoned_after_restart"
    assert manager._inflight["active"]["previous_state"] == "assistant_started"
    assert manager._inflight["sent"]["state"] == "reply_sent"
    assert manager._inflight["reply"]["state"] == "reply_delivered_locally"
    saved = json.loads(inflight_path.read_text(encoding="utf-8"))
    assert saved["messages"]["active"]["state"] == "abandoned_after_restart"


def test_registry_keeps_instances_view_quiet_when_its_identity_may_not_write_it(
    tmp_path, monkeypatch, caplog
):
    """A service identity may hold read-only access to the instance root.

    The live endpoint cache under state/ stays authoritative, so the failure to
    rewrite the legacy compatibility view must be reported once - not as an
    error on every peer change.
    """

    import logging

    from remote.peer import registry as registry_module

    hashi_root = tmp_path / "hashi read only"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text(
        json.dumps({"instances": {"unknown": {"instance_id": "UNKNOWN", "api_host": "10.0.0.1"}}}),
        encoding="utf-8",
    )
    registry = PeerRegistry(hashi_root, "HASHI1")
    attempts = []

    def denied(path, payload):
        attempts.append(path)
        raise PermissionError(13, "Access is denied", str(path))

    monkeypatch.setattr(registry_module, "_write_json_atomic", denied)
    caplog.set_level(logging.INFO, logger=registry_module.__name__)

    registry._sync_to_instances_json()

    assert len(attempts) == 1
    assert registry._instances_view_read_only is True
    messages = [record.getMessage() for record in caplog.records]
    assert len([text for text in messages if "stays read-only" in text]) == 1, messages
    assert [text for text in messages if "failed to sync instances.json" in text] == []

    # The second sync must not even attempt the write again.
    registry._sync_to_instances_json()
    assert len(attempts) == 1
    assert len([text for text in messages if "stays read-only" in text]) == 1
    assert len(
        [record for record in caplog.records if "stays read-only" in record.getMessage()]
    ) == 1