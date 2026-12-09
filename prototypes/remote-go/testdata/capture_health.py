"""Freeze only the Python /health response contract for synthetic snapshots."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import httpx

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root))
from remote.api import server


async def main():
    cases = []
    with tempfile.TemporaryDirectory(dir=root.parent) as scratch:
        for index, state in enumerate(("ready", "degraded", "disabled"), start=1):
            instance = {"instance_id": "FIXTURE", "display_name": "Fixture", "remote_port": 8766,
                        "platform": "windows", "private_fixture_field": "private"}
            discovery = {"readiness": state, "state": state}
            credential = {"configured": False, "generation": 1}
            peers = [{"instance_id": "FIXTURE_PEER", "host": "192.0.2.10"}]
            profile = {"environment_kind": "windows", "address_candidates": [
                {"host": f"192.168.1.{index}", "scope": "lan", "source": "interface_scan"}],
            }
            protocol = SimpleNamespace(
                get_peer_view=lambda peer: peer,
                get_protocol_status=lambda: {"local_network_profile": profile,
                    "discovery": discovery, "capabilities": list(server.API_PROTOCOL_CAPABILITIES),
                    "credential": credential},
            )
            pairing = SimpleNamespace(lan_mode=False, auto_approve=False, token_ttl_seconds=30)
            app = server.create_app(instance, pairing, None, hashi_root=scratch,
                peer_registry=SimpleNamespace(get_peers=lambda: peers), protocol_manager=protocol)
            liveness = {"hashi_state": "inactive", "hashi_running": False}
            snapshot = {"instance": instance, "discovery": discovery, "credential": credential,
                        "peers": peers, "profile": profile, "hashi_status": "inactive",
                        "can_start_hashi": True, "capabilities": list(server.API_PROTOCOL_CAPABILITIES),
                        "hostname": "fixture-host", "platform": "windows",
                        "pairing_token_ttl_seconds": 30}
            views = {}
            for view, address in (("public", "192.0.2.1"), ("trusted", "127.0.0.1")):
                with (patch.object(server, "_HASHI_LIVENESS_STATE", liveness),
                      patch.object(server.socket, "gethostname", return_value="fixture-host"),
                      patch.object(server.platform, "system", return_value="Windows"),
                      patch("remote.local_http._interface_ipv4_hosts", return_value=[])):
                    transport = httpx.ASGITransport(app=app, client=(address, 9000))
                    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as client:
                        response = await client.get("/health")
                        response.raise_for_status()
                payload = response.json()
                assert payload.pop("ts")
                views[view] = payload
            cases.append({"name": state, "snapshot": snapshot, **views})
    print(json.dumps(cases, sort_keys=True, indent=2))


asyncio.run(main())
