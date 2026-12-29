from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
import pytest

from orchestrator.exchange_config import ConnectivityPeer, ExchangeConfig, parse_exchange_config
from remote.api.firewall_policy import maintenance_decision
from remote import exchange_connectivity as connectivity
from remote import relay_route
from remote.exchange_protocol import CONNECTIVITY_CAPABILITY, SUBPROTOCOL, decode_server_frame, utc_timestamp
from remote.exchange_transport import ExchangeTransport, ExchangeTransportError
from remote.protocol_manager import ProtocolManager

PEER = ConnectivityPeer("peer_registered", "peer_actor", "PEER")
LOCAL = {
    "authority_id": "authority", "actor_id": "our_actor", "registered_instance_id": "our_registered",
    "instance_address": "local.operator", "epoch": "current_epoch",
}
REMOTE = {
    "authority_id": "authority", "actor_id": PEER.actor_id,
    "registered_instance_id": PEER.registered_instance_id, "instance_address": "peer.other",
}
HOST = "192.168.88.2"
PORT = 8767


def delivery(now, event="endpoint", content=None, *, sender=None, message="msg", in_reply_to=None):
    return {
        "v": 1, "type": "connectivity_delivery", "delivery_id": "delivery_" + message,
        "grant_revision": 3, "message_id": message, "recipient_epoch": LOCAL["epoch"],
        "sender": sender or REMOTE, "recipient": {k: value for k, value in LOCAL.items() if k != "epoch"},
        "created_at": utc_timestamp(now), "expires_at": utc_timestamp(now + 110),
        "authorization_expires_at": utc_timestamp(now + 90),
        "event": event, "in_reply_to": in_reply_to, "content": content if content is not None else {
            "hosts": [HOST], "remote_port": PORT, "tls": True, "health": "connected",
        },
    }


def outcome(forward="ok", reverse="ok", *, witnessed=True, host=HOST, port=PORT):
    return {
        "status": "connected" if forward == reverse == "ok" else "one_way",
        "peer_verified": witnessed,
        "forward": {"source": "LOCAL", "target": "PEER", "state": forward, "address": host, "port": port,
                    "reason_code": "connected" if forward == "ok" else "tcp_connection_timeout"},
        "reverse": {"source": "PEER", "target": "LOCAL", "state": reverse,
                    "reason_code": "connected" if reverse == "ok" else "tcp_connection_timeout"},
    }


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setattr(connectivity, "lan_host", lambda host: host)
    live = SimpleNamespace(now=1_800_000_000.0)
    owner = connectivity.ExchangeConnectivity(
        local_id="LOCAL", endpoint=lambda: {}, diagnose=AsyncMock(), maintain=AsyncMock(),
        clock=lambda: live.now,
    )
    owner.configure([PEER])
    owner.connected = True
    return owner, live


@pytest.mark.asyncio
async def test_signed_remote_identity_is_required_before_updating_the_route(owner):
    coordinator, live = owner
    target = coordinator.peers[PEER.registered_instance_id]
    bad = outcome("failed", "failed", witnessed=False)
    bad["forward"]["reason_code"] = "identity_mismatch"
    coordinator.diagnose.side_effect = [bad, outcome(port=8768)]
    transmit = AsyncMock()
    await coordinator.handle(target, delivery(live.now), transmit)
    assert coordinator.routes_for("PEER", verified=True) == ()
    assert coordinator.status()["peers"][0]["status"] == "unverified"
    transmit.assert_not_awaited()

    live.now += 1
    changed = {"hosts": [HOST], "remote_port": 8768, "tls": True, "health": "one_way"}
    await coordinator.handle(target, delivery(live.now, content=changed, message="new"), transmit)
    assert coordinator.routes_for("PEER", verified=True) == ((HOST, 8768, True),)
    manager = object.__new__(ProtocolManager)
    manager.exchange_connectivity_routes = coordinator.routes_for
    assert manager.resolve_forward_urls("PEER", "/health") == ["https://192.168.88.2:8768/health"]
    assert coordinator.status()["peers"][0]["status"] == "connected"
    live.now += 91
    assert coordinator.routes_for("PEER", verified=True) == ()
    assert coordinator.status()["peers"][0]["status"] == "unverified"


@pytest.mark.asyncio
async def test_peer_recovery_result_does_not_replace_fresh_two_way_probe(owner):
    coordinator, live = owner
    state = coordinator.peers[PEER.registered_instance_id]
    transmit = AsyncMock(return_value="our_probe")
    coordinator.diagnose.side_effect = [
        outcome("failed", "unverified", witnessed=False), outcome(witnessed=False), outcome(),
    ]
    await coordinator.handle(state, delivery(live.now), transmit)
    transmit.assert_awaited_once_with(PEER, "diagnose_requested", {})
    assert state.recovery == "waiting_for_peer"
    report = {"health": "connected", "reason_code": "connected", "recovery": "recheck_required"}
    unrelated = delivery(live.now, "diagnosis", report, in_reply_to="wrong")
    assert coordinator.admit(unrelated, LOCAL) is None
    related = delivery(live.now, "diagnosis", report, in_reply_to="our_probe", message="report")
    assert coordinator.admit(related, LOCAL) == (state, True)
    await coordinator.handle(state, related, transmit)
    assert coordinator.status()["peers"][0]["status"] == "unverified"
    assert state.recovery == "unverified"
    assert await coordinator.verify(state)
    assert coordinator.status()["peers"][0]["status"] == "connected"
    coordinator.maintain.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_policy_called_once_and_still_requires_peer_echo(owner):
    coordinator, live = owner
    state = coordinator.peers[PEER.registered_instance_id]
    request = delivery(live.now, "diagnose_requested", {})
    impostor = {**request, "sender": {**REMOTE, "actor_id": "other_actor"}}
    assert coordinator.admit(impostor, LOCAL) is None
    assert coordinator.admit(request, {**LOCAL, "epoch": "different"}) is None
    assert coordinator.admit(request, LOCAL) == (state, True)
    coordinator.diagnose.side_effect = [outcome("ok", "failed", witnessed=False), outcome(witnessed=False)]
    coordinator.maintain.return_value = {"action": "apply", "result": "ok"}
    transmit = AsyncMock()
    await coordinator.handle(state, request, transmit)
    coordinator.maintain.assert_awaited_once_with(PEER)
    assert coordinator.diagnose.await_count == 2
    assert coordinator.admit(request, LOCAL) == (state, False)
    transmit.assert_awaited_once_with(
        PEER, "diagnosis", {"health": "unverified", "reason_code": "unknown", "recovery": "recheck_required"},
        in_reply_to="msg",
    )
    assert state.recovery == "unverified"


def test_policy_reconcile_respects_manual_scope_and_cooldown():
    values = {"scope": {"profiles": ["Private"]}, "fingerprint": "same",
              "state": {"fingerprint": "same", "result": "ok", "attempt_at": 100, "applied_at": 100},
              "reconcile": True}
    assert maintenance_decision(policy="manual", now=200, **values)["action"] == "skip"
    assert maintenance_decision(policy="trusted_lan", now=120, **values)["reason"] == "cooldown"
    assert maintenance_decision(policy="trusted_lan", now=200, **values)["reason"] == "diagnostic_recheck"
    assert maintenance_decision(policy="strict_paired", now=200, **{**values, "scope": None})["action"] == "skip"


def test_config_round_trip_preserves_explicit_pair_pins():
    config = ExchangeConfig(connectivity_peers=(PEER,))
    assert parse_exchange_config(config.public_dict()).connectivity_peers == (PEER,)
    with pytest.raises(ValueError, match="unique"):
        parse_exchange_config({"connectivity_peers": [vars_from_peer(PEER)] * 2})


def vars_from_peer(peer):
    from dataclasses import asdict
    return asdict(peer)


def test_coordination_codec_rejects_firewall_instructions_public_targets_and_freshness_downgrade():
    import json

    frame = delivery(1_800_000_000)
    for body in ({**frame["content"], "hosts": ["203.0.113.5"]}, {**frame["content"], "command": "set"}):
        with pytest.raises(ValueError):
            decode_server_frame(json.dumps({**frame, "content": body}))
    with pytest.raises(ValueError):
        decode_server_frame(json.dumps(welcome(time.time())))
    assert decode_server_frame(json.dumps(welcome(time.time())), allow_coordination_only=True)["type"] == "welcome"


def welcome(now):
    return {
        "v": 1, "type": "welcome", **LOCAL, "connection_id": "new_socket",
        "heartbeat_seconds": 25, "lease_expires_at": utc_timestamp(now + 60),
        "capabilities": ["hchat_v1", "receipt_v1", "agent_reply_v1", "public_address_v1", CONNECTIVITY_CAPABILITY],
        "limits": {"max_message_bytes": 65536, "max_published_agents": 100}, "mode": "operator-pilot",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("hchat_freshness", [False, True])
async def test_real_client_socket_negotiates_coordination_without_hchat_downgrade(
    tmp_path, monkeypatch, hchat_freshness
):
    queued = asyncio.Event()
    captured = []

    async def connect(request):
        ws = web.WebSocketResponse(protocols=[SUBPROTOCOL])
        await ws.prepare(request)
        hello = await ws.receive_json()
        captured.append(hello)
        negotiated = welcome(time.time())
        if hchat_freshness:
            negotiated["capabilities"].append("message_freshness_v1")
        await ws.send_json(negotiated)
        notified = False
        async for message in ws:
            import json
            if message.type.name != "TEXT":
                continue
            frame = json.loads(message.data)
            captured.append(frame)
            if frame["type"] == "publish":
                assert hchat_freshness
                await ws.send_json({"v": 1, "type": "published",
                                    "request_id": frame["request_id"], "revision": frame["revision"]})
            elif frame["type"] == "connectivity_send":
                await ws.send_json({"v": 1, "type": "connectivity_receipt", "message_id": frame["message_id"],
                                    "status": "accepted"})
                if not notified:
                    notified = True
                    await ws.send_json(delivery(time.time()))
            elif frame["type"] == "connectivity_ack":
                queued.set()
        return ws

    app = web.Application()
    app.router.add_get("/v1/connect", connect)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    monkeypatch.setattr(connectivity, "lan_host", lambda host: host)
    endpoint = {"hosts": ["192.168.88.3"], "remote_port": PORT, "tls": False}
    coordinator = connectivity.ExchangeConnectivity(
        local_id="LOCAL", endpoint=lambda: endpoint, diagnose=AsyncMock(return_value=outcome()),
        maintain=AsyncMock(),
    )
    transport = ExchangeTransport(hashi_root=tmp_path, instance_info={"instance_id": "LOCAL"},
                                  workbench_port=18800, connectivity=coordinator)
    config = ExchangeConfig(
        enabled=True, authority_id="authority", url=f"ws://127.0.0.1:{runner.addresses[0][1]}/v1/connect",
        registered_instance_id="our_registered", instance_alias="local", credential_ref="fixture",
        connectivity_peers=(PEER,),
    )
    monkeypatch.setattr(transport, "_current_config_and_token", lambda: (config, "test-credential"))
    records = [{"agent_id": "worker", "display_name": "Worker", "message_kinds": ["agent_message"]}]
    monkeypatch.setattr("remote.exchange_transport.published_agent_records",
                        lambda *_: records if hchat_freshness else [])
    task = asyncio.create_task(transport._run_forever())
    try:
        await asyncio.wait_for(queued.wait(), 8)
        assert CONNECTIVITY_CAPABILITY in captured[0]["capabilities"]
        assert not any(frame["type"] in ("send", "ack") for frame in captured)
        assert any(frame["type"] == "publish" for frame in captured) is hchat_freshness
        assert any(item["type"] == "connectivity_ack" and item["status"] == "delivered" for item in captured)
        if hchat_freshness:
            assert transport._ready_ws is transport._ws
            assert transport._ready_event.is_set()
        else:
            assert transport._ready_ws is None
            assert not transport._ready_event.is_set()
            with pytest.raises(ExchangeTransportError, match="UNSUPPORTED_CAPABILITY"):
                await transport.send_message(from_agent="worker", to_address="worker@peer.other", text="hello")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert transport._ready_ws is None
        assert not transport._ready_event.is_set()
        await runner.cleanup()



@pytest.mark.asyncio
async def test_coordination_status_requires_local_instance_and_stays_read_only(tmp_path, monkeypatch):
    import httpx

    from remote.api import server

    transport = SimpleNamespace(connectivity=SimpleNamespace(status=lambda: {
        "schema_version": 1, "available": True, "peers": [{"instance_id": "PEER", "status": "unverified"}],
    }))
    app = server.create_app({"instance_id": "LOCAL"}, SimpleNamespace(lan_mode=False), None,
                            exchange_transport=transport, hashi_root=str(tmp_path))
    proof = SimpleNamespace(instance="OTHER")
    monkeypatch.setattr(server, "verify_protocol_request", lambda *_args, **_kwargs: (True, "ok", proof.instance))
    path = "/exchange/connectivity/status"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app, client=("127.0.0.1", 44000)),
                                 base_url="http://local") as client:
        assert (await client.get(path)).status_code == 403
        proof.instance = "LOCAL"
        accepted = await client.get(path)
        assert accepted.status_code == 200
        assert accepted.json()["peers"] == [{"instance_id": "PEER", "status": "unverified"}]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app, client=("192.168.1.9", 44000)),
                                 base_url="http://local") as client:
        assert (await client.get(path)).status_code == 403


def test_directory_exposes_the_relay_route_contract(owner):
    coordinator, live = owner
    state = coordinator.peers[PEER.registered_instance_id]
    # A cross-network peer has no LAN evidence yet; a healthy relay still gives
    # it a usable route so Workbench discovers and relays to it.
    coordinator.relay_state = lambda peer: "ok"
    peer_view = coordinator.status()["peers"][0]
    assert peer_view["route"] == {
        "schema_version": 1,
        "route": relay_route.RELAY,
        "relay_state": "ok",
        "quality": "nominal",
        "switch_back_pending": False,
        "samples_remaining": 0,
        "reason": relay_route.REASON_RELAY_FALLBACK,
    }

    # Fresh two-way LAN evidence prefers direct while the relay stays ready as
    # the fallback path.
    state.outcome = outcome()
    state.outcome_expires_at = live.now + 60
    direct = coordinator.status()["peers"][0]["route"]
    assert direct["route"] == relay_route.DIRECT
    assert direct["relay_state"] == "ok"
    assert direct["quality"] == "nominal"

    # Relay gone: the direct route remains. No LAN and no relay means no route.
    coordinator.relay_state = lambda peer: "unavailable"
    assert coordinator.status()["peers"][0]["route"]["route"] == relay_route.DIRECT
    state.outcome = {}
    state.outcome_expires_at = 0
    none = coordinator.status()["peers"][0]["route"]
    assert none["route"] == relay_route.NO_ROUTE
    assert none["relay_state"] == "unavailable"
    assert none["quality"] == "degraded"

    # A failing relay probe degrades to unavailable instead of raising.
    def broken(peer):
        raise RuntimeError("relay unavailable")

    coordinator.relay_state = broken
    assert coordinator.status()["peers"][0]["route"]["relay_state"] == "unavailable"
    coordinator.relay_state = None
    assert coordinator.status()["peers"][0]["route"]["relay_state"] == "unavailable"


def _relay_transport(now_box):
    transport = object.__new__(ExchangeTransport)
    transport._relay_supported = True
    transport._ws = SimpleNamespace(closed=False)
    transport._config = ExchangeConfig(
        connectivity_peers=(
            PEER,
            ConnectivityPeer("second_registered", "second_actor", "SECOND"),
        )
    )
    transport._relay_denied_peers = set()
    transport._relay_peer_evidence = {}
    transport.clock = lambda: now_box[0]
    return transport


def test_transport_relay_availability_needs_per_peer_evidence():
    now = [1_800_000_000.0]
    transport = _relay_transport(now)
    # Local negotiation is not evidence that any peer is reachable.
    assert transport.relay_state_for("PEER") == "unavailable"
    assert transport.relay_state_for("SECOND") == "unavailable"

    transport._relay_note_peer_evidence(PEER.registered_instance_id, "ok", "relay_open")
    assert transport.relay_state_for("PEER") == "ok"
    # Evidence belongs to that one peer, never to every configured peer.
    assert transport.relay_state_for("SECOND") == "unavailable"
    assert transport.relay_state_for("OTHER") == "unavailable"

    # A refusal turns that peer's evidence negative again.
    transport._relay_note_peer_evidence(
        PEER.registered_instance_id, "unavailable", "RECIPIENT_UNAVAILABLE"
    )
    assert transport.relay_state_for("PEER") == "unavailable"

    transport._relay_note_peer_evidence(PEER.registered_instance_id, "ok", "relay_open")
    transport._relay_denied_peers.add(PEER.registered_instance_id)
    assert transport.relay_state_for("PEER") == "unavailable"
    transport._relay_denied_peers.clear()

    # Evidence expires: a stale proof no longer advertises a path.
    now[0] += 10_000
    assert transport.relay_state_for("PEER") == "unavailable"

    now[0] += 1
    transport._relay_note_peer_evidence(PEER.registered_instance_id, "ok", "relay_open")
    assert transport.relay_state_for("PEER") == "ok"
    transport._ws.closed = True
    assert transport.relay_state_for("PEER") == "unavailable"
    transport._ws = SimpleNamespace(closed=False)
    transport._relay_supported = False
    assert transport.relay_state_for("PEER") == "unavailable"


def test_directory_route_follows_transport_per_peer_evidence(owner):
    coordinator, live = owner
    now = [live.now]
    transport = _relay_transport(now)
    coordinator.relay_state = transport.relay_state_for
    # Negotiated channel, no per-peer evidence: no relay route is advertised.
    assert coordinator.status()["peers"][0]["route"]["relay_state"] == "unavailable"
    assert coordinator.status()["peers"][0]["route"]["route"] == relay_route.NO_ROUTE

    transport._relay_note_peer_evidence(PEER.registered_instance_id, "ok", "relay_open")
    route = coordinator.status()["peers"][0]["route"]
    assert route["relay_state"] == "ok"
    assert route["route"] == relay_route.RELAY
    assert route["quality"] == "nominal"
