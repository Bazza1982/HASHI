from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, Request
import httpx
import pytest
import uvicorn

import json
import uuid

from remote import peer_check
from remote import relay_session
from remote.api import peer_connectivity as connectivity
from remote.api.server import _bounded_request_body, _shared_token_response
from remote.security import auth
from remote.security.shared_token import build_auth_headers

TOKEN = "independent-test-peer-token"


@asynccontextmanager
async def serve(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


class Routes:
    def __init__(self):
        self.urls = {}
        self.requests = []

    def lan_connectivity_urls(self, peer, path, *, sender_host=""):
        self.requests.append((peer, sender_host))
        return [self.urls[peer] + path] if peer in self.urls else []


def app_for(name, manager, snapshot=None):
    app = FastAPI()
    app.include_router(connectivity.create_router(
        instance_id=name, protocol_manager=manager,
        readiness_cache=SimpleNamespace(projection=lambda: snapshot),
        read_body=_bounded_request_body, signed_response=_shared_token_response,
    ))
    return app


@pytest.fixture
def local_wire_lan(monkeypatch):
    # Exercise real HTTP requests without using live devices. Only the socket
    # address classifier is substituted so loopback represents the test LAN.
    monkeypatch.setattr(connectivity, "lan_host", lambda value: value if value == "127.0.0.1" else "")
    monkeypatch.setattr(auth, "_shared_token", TOKEN)


@pytest.mark.asyncio
async def test_two_way_probe_and_repair_recheck_use_real_peer_connections(local_wire_lan, tmp_path, monkeypatch):
    a_routes, b_routes = Routes(), Routes()
    snapshot = {
        "instance_id": "A", "stale": False, "listener": {"state": "degraded"},
        "reason_codes": ["loopback_only_bind"],
    }
    a = app_for("A", a_routes, snapshot)
    b = app_for("B", b_routes)
    monkeypatch.setattr(peer_check, "apply_windows_repair", lambda **_: {
        "repaired": True, "instance_id": "A", "health_accepted": True,
    })
    async with serve(a) as a_url, serve(b) as b_url:
        port = httpx.URL(a_url).port
        a_routes.urls["B"] = b_url
        # A can send to B, but the route advertised to B currently refuses
        # connections. The separate socket reserves that port without listening.
        with socket.socket() as blocked:
            blocked.bind(("127.0.0.1", 0))
            b_routes.urls["A"] = f"http://127.0.0.1:{blocked.getsockname()[1]}"
            exit_code, failed = await peer_check.run_check("B", port, tls=False, repair_root=tmp_path)
        assert exit_code == 2
        assert failed["status"] == "repair_applied_unverified"
        assert not failed["repair"]["verified"]
        result = failed["connectivity"]
        assert result["status"] == "one_way"
        assert result["forward"]["state"] == "ok"
        assert result["reverse"]["source"] == "B"
        assert result["reverse"]["fault_instance"] == "A"
        assert result["reverse"]["reason_code"] == "loopback_only_bind"
        assert b_routes.requests == [("A", "127.0.0.1")]

        # A new connection from B after repair is required for a green receipt.
        b_routes.urls["A"] = a_url
        exit_code, repaired = await peer_check.run_check("B", port, tls=False, repair_root=tmp_path)
        assert exit_code == 0
        assert repaired["status"] == "repair_verified"
        assert repaired["connectivity"]["reverse"]["state"] == "ok"
        assert b_routes.requests == [("A", "127.0.0.1"), ("A", "127.0.0.1")]


@pytest.mark.asyncio
async def test_forward_reaches_wrong_authenticated_instance_without_false_green(local_wire_lan):
    a_routes, wrong_routes = Routes(), Routes()
    async with serve(app_for("A", a_routes)) as a_url, serve(app_for("C", wrong_routes)) as c_url:
        a_routes.urls["B"] = c_url
        result = await peer_check.verify_peer("B", httpx.URL(a_url).port, tls=False)
    assert result["status"] == "unverified"
    assert result["forward"]["reason_code"] == "identity_mismatch"
    assert result["reverse"]["reason_code"] == "reverse_not_tested"
    assert not result["peer_verified"]


@pytest.mark.asyncio
async def test_unknown_lan_source_or_bad_proof_cannot_trigger_reverse(monkeypatch):
    monkeypatch.setattr(auth, "_shared_token", TOKEN)
    manager = Routes()
    callback = AsyncMock()
    monkeypatch.setattr(connectivity, "probe", callback)
    app = app_for("A", manager)
    body = b'{"from_instance":"B","reverse":true,"probe_id":"f150750da4ed4c4595fd0b06bbbfa9a5"}'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app, client=("8.8.8.8", 49000)),
                                 base_url="http://fixture") as client:
        assert (await client.post(connectivity.PROBE_PATH, content=body)).status_code == 401
        proof = build_auth_headers(shared_token=TOKEN, method="POST", path=connectivity.PROBE_PATH,
                                   from_instance="B", body_bytes=body)
        assert (await client.post(connectivity.PROBE_PATH, content=body, headers=proof)).status_code == 403
        assert (await client.post(connectivity.LOCAL_PATH + "/B")).status_code == 403
    callback.assert_not_awaited()


def test_transport_failure_remains_unlocated_without_fresh_destination_evidence():
    timeout = connectivity.observation("B", "A", "tcp_connection_timeout")
    snapshot = {"instance_id": "A", "stale": True, "firewall": {
        "effective_policy_checked": True, "reason_code": "firewall_explicitly_blocked",
    }}
    assert connectivity.attribute_destination_fault(timeout, snapshot) == timeout
    current = {**snapshot, "stale": False}
    result = connectivity.attribute_destination_fault(timeout, current)
    assert result["fault_instance"] == "A"
    assert result["reason_code"] == "firewall_explicitly_blocked"


@pytest.mark.asyncio
async def test_green_receipt_for_a_different_local_remote_does_not_verify_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(peer_check, "apply_windows_repair", lambda **_: {
        "repaired": True, "instance_id": "A",
    })
    checked = connectivity.summarize(
        connectivity.observation("C", "B", "connected"),
        connectivity.observation("B", "C", "connected"),
    )
    monkeypatch.setattr(peer_check, "verify_peer", AsyncMock(return_value=checked))
    code, result = await peer_check.run_check("B", 8767, tls=False, repair_root=tmp_path)
    assert code == 2
    assert result["status"] == "repair_applied_unverified"


@pytest.mark.asyncio
async def test_a_signed_claim_without_an_inbound_connection_is_not_proof(local_wire_lan):
    a_routes = Routes()
    stale_peer = FastAPI()

    @stale_peer.post(connectivity.PROBE_PATH)
    async def stale_health(request: Request):
        payload = await request.json()
        return _shared_token_response(request, {
            "instance_id": "B", "probe_id": payload["probe_id"],
            "reverse": connectivity.observation("B", "A", "connected"),
        })

    async with serve(app_for("A", a_routes)) as a_url, serve(stale_peer) as b_url:
        a_routes.urls["B"] = b_url
        result = await peer_check.verify_peer("B", httpx.URL(a_url).port, tls=False)
    assert result["forward"]["state"] == "ok"
    assert result["reverse"]["reason_code"] == "reverse_probe_not_observed"
    assert not result["peer_verified"]


def test_reverse_route_uses_the_known_port_and_observed_source_only(monkeypatch):
    from remote.protocol_manager import ProtocolManager
    from remote.routing import RouteCandidate

    manager = object.__new__(ProtocolManager)
    manager._peer_registry = SimpleNamespace(get_peer=lambda instance: instance)
    manager._use_tls = False
    monkeypatch.setattr(connectivity, "is_local_http_host", lambda value: value == "192.168.4.7")
    monkeypatch.setattr(manager, "_route_candidates_for_peer", lambda _peer: [
        RouteCandidate("127.0.0.1", 8767, "same_host", "local", same_host=True),
        RouteCandidate("192.168.4.7", 8767, "lan", "local_nic"),
        RouteCandidate("192.168.4.20", 8767, "lan", "discovered"),
        RouteCandidate("8.8.8.8", 80, "configured", "invalid"),
    ])
    monkeypatch.setattr(manager, "_ordered_candidate_hosts", lambda _id, _port, hosts: hosts)
    assert manager.lan_connectivity_urls("B", connectivity.PROBE_PATH, sender_host="192.168.4.99") == []
    direct = manager.lan_connectivity_urls("B", connectivity.PROBE_PATH, sender_host="192.168.4.20")
    assert direct == ["http://192.168.4.20:8767" + connectivity.PROBE_PATH,
                      "https://192.168.4.20:8767" + connectivity.PROBE_PATH]


def test_listener_report_for_another_port_does_not_blame_firewall():
    refused = connectivity.observation("B", "A", "tcp_connection_refused", port=8767)
    result = connectivity.attribute_destination_fault(refused, {
        "instance_id": "A", "stale": False, "listener": {"port": 9876},
        "firewall": {"effective_policy_checked": True, "reason_code": "firewall_explicitly_blocked"},
    })
    assert result["reason_code"] == "peer_route_port_mismatch"
    assert result["expected_port"] == 9876
    assert result["fault_instance"] is None


@pytest.fixture
def relay_evidence():
    """Reset the peer relay evidence and the measured channel health."""
    saved = dict(relay_session._PEER_EVIDENCE)
    connectivity.set_peer_relay_health("B", None)
    relay_session._COORDINATORS.pop("B", None)
    try:
        yield relay_session
    finally:
        relay_session._PEER_EVIDENCE.clear()
        relay_session._PEER_EVIDENCE.update(saved)
        relay_session._COORDINATORS.pop("B", None)
        connectivity.set_peer_relay_health("B", None)


async def _peer_route(app, peer: str = "B"):
    """Ask the controller endpoint for one peer and return its payload."""
    transport = httpx.ASGITransport(app, client=("127.0.0.1", 49000))
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as client:
        response = await client.post(connectivity.LOCAL_PATH + "/" + peer)
    return response.status_code, response.json()


@pytest.mark.asyncio
async def test_a_declared_relay_without_a_measured_channel_never_gets_selected(
    local_wire_lan, relay_evidence, monkeypatch,
):
    """Capability plus a credential is not a channel: LAN down still means none."""
    relay_evidence.register_peer_relay_evidence(
        "B", capabilities=("encrypted_relay_v1",),
    )
    monkeypatch.setenv("HASHI_RELAY_TOKEN", "independent-relay-token")
    routes = Routes()  # no LAN route for B, so the direct path is unavailable
    status, payload = await _peer_route(app_for("A", routes))
    assert status == 200
    assert payload["route"]["route"] == "none"
    assert payload["route"]["relay_state"] == "unknown"


@pytest.mark.asyncio
async def test_a_measured_healthy_relay_is_selected_when_the_lan_is_down(
    local_wire_lan, relay_evidence, monkeypatch,
):
    """The same declaration with a real channel sample is what admits the relay."""
    relay_evidence.register_peer_relay_evidence(
        "B", capabilities=("encrypted_relay_v1",),
    )
    monkeypatch.setenv("HASHI_RELAY_TOKEN", "independent-relay-token")
    connectivity.set_peer_relay_health("B", "ok")
    routes = Routes()
    status, payload = await _peer_route(app_for("A", routes))
    assert status == 200
    assert payload["route"]["route"] == "exchange_relay"
    assert payload["route"]["relay_state"] == "ok"
