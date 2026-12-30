"""End-to-end relay stream over the Exchange transport, plus relay frame decoding."""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid

import aiohttp
import pytest
from aiohttp import web

from orchestrator.exchange_config import ConnectivityPeer, ExchangeConfig
from remote import exchange_relay
from remote.exchange_protocol import (
    REQUIRED_CAPABILITIES,
    ExchangeProtocolError,
    decode_server_frame,
    utc_timestamp,
)
from remote.exchange_transport import (
    RELAY_BACKPRESSURE_RETRY_LIMIT,
    ExchangeTransport,
    ExchangeTransportError,
)

# Contract sample copied from the shipped Exchange server (hashi_exchange
# protocol.py RELAY_CAPABILITY). Deliberately a literal, not the client
# constant: a client that only matches its own spelling must fail here.
EXCHANGE_SERVER_RELAY_CAPABILITY = "encrypted_relay_v1"

SHARED_TOKEN = "relay-shared-token-123456"
TOKEN_A = "credential-aaa-111111111111"
TOKEN_B = "credential-bbb-222222222222"

A_ID = {
    "registered_instance_id": "reg_a",
    "remote_instance_id": "PEERA",
    "authority_id": "authority1",
    "actor_id": "actor_a",
    "alias": "alpha",
    "address": "alpha.alice",
}
B_ID = {
    "registered_instance_id": "reg_b",
    "remote_instance_id": "PEERB",
    "authority_id": "authority1",
    "actor_id": "actor_b",
    "alias": "bravo",
    "address": "bravo.bob",
}

EMPTY_STATS = {
    "forward_bytes": 0,
    "reverse_bytes": 0,
    "forward_frames": 0,
    "reverse_frames": 0,
    "pending_frames": 0,
    "backpressure_rejections": 0,
    "dropped_frames": 0,
}


class FakeExchange:
    """Minimal Exchange relay peer: opens streams and forwards their frames."""

    def __init__(self) -> None:
        # The shipped Exchange server advertises encrypted_relay_v1 in WELCOME.
        self.relay_capability = EXCHANGE_SERVER_RELAY_CAPABILITY
        # Relay data frames the Exchange answers with RELAY_BACKPRESSURE once,
        # keyed by the sender's registered instance id; the sequence stays
        # usable so the sender must retry it unchanged.
        self.backpressure_once: dict[str, set[int]] = {}
        self.backpressure_sent: set[tuple[str, str, int]] = set()
        # Registered senders whose every relay_data is refused (never drains).
        self.backpressure_always: set[str] = set()
        self.tokens = {TOKEN_A: A_ID, TOKEN_B: B_ID}
        self.identities = {
            A_ID["registered_instance_id"]: A_ID,
            B_ID["registered_instance_id"]: B_ID,
        }
        self.sessions: dict[str, object] = {}
        self.send_locks: dict[str, asyncio.Lock] = {}
        self.streams: dict[str, dict[str, str]] = {}
        self.received: list[tuple[str, dict]] = []
        self.runner: web.AppRunner | None = None
        self.port = 0

    async def start(self) -> "FakeExchange":
        app = web.Application()
        app.router.add_get("/v1/connect", self._connect)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = self.runner.addresses[0][1]
        return self

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    @staticmethod
    def _peer_identity(identity: dict) -> dict:
        return {
            "authority_id": identity["authority_id"],
            "actor_id": identity["actor_id"],
            "registered_instance_id": identity["registered_instance_id"],
            "instance_address": identity["address"],
        }

    def _welcome(self, identity: dict) -> dict:
        return {
            "v": 1,
            "type": "welcome",
            "connection_id": f"conn_{identity['registered_instance_id']}",
            "epoch": "epoch_1",
            "authority_id": identity["authority_id"],
            "actor_id": identity["actor_id"],
            "registered_instance_id": identity["registered_instance_id"],
            "instance_address": identity["address"],
            "capabilities": [*REQUIRED_CAPABILITIES, self.relay_capability],
            "limits": {"max_message_bytes": 65536, "max_published_agents": 10},
            "heartbeat_seconds": 25,
            "lease_expires_at": utc_timestamp(time.time() + 3600),
        }

    async def _send_to(self, registered: str, frame: dict) -> None:
        ws = self.sessions.get(registered)
        if ws is None or ws.closed:
            return
        lock = self.send_locks.setdefault(registered, asyncio.Lock())
        async with lock:
            if not ws.closed:
                await ws.send_json(frame)

    async def _open(self, identity: dict, frame: dict) -> None:
        opener = identity["registered_instance_id"]
        target = str(frame.get("to_instance") or "")
        if target not in self.sessions:
            await self._send_to(opener, {
                "v": 1,
                "type": "error",
                "code": "RECIPIENT_UNAVAILABLE",
                "retryable": False,
                "request_id": frame.get("request_id"),
                "message_id": None,
            })
            return
        stream_id = uuid.uuid4().hex
        self.streams[stream_id] = {"opener": opener, "peer": target}
        await self._send_to(target, {
            "v": 1,
            "type": "relay_open",
            "stream_id": stream_id,
            "peer": self._peer_identity(identity),
            "incoming": True,
            "window": 32,
        })
        await self._send_to(opener, {
            "v": 1,
            "type": "relay_open",
            "stream_id": stream_id,
            "peer": self._peer_identity(self.identities[target]),
            "incoming": False,
            "window": 32,
            "request_id": frame["request_id"],
        })

    async def _dispatch(self, identity: dict, frame: dict) -> None:
        registered = identity["registered_instance_id"]
        kind = frame.get("type")
        if kind == "hello":
            await self._send_to(registered, self._welcome(identity))
            return
        if kind == "publish":
            await self._send_to(registered, {
                "v": 1,
                "type": "published",
                "request_id": frame["request_id"],
                "revision": frame["revision"],
            })
            return
        if kind == "relay_open":
            await self._open(identity, frame)
            return
        stream_id = str(frame.get("stream_id") or "")
        stream = self.streams.get(stream_id)
        if stream is None:
            return
        if kind == "relay_data":
            sequence = frame.get("sequence")
            if registered in self.backpressure_always:
                await self._send_to(registered, {
                    "v": 1,
                    "type": "error",
                    "code": "RELAY_BACKPRESSURE",
                    "retryable": True,
                    "request_id": None,
                    "message_id": None,
                    "stream_id": stream_id,
                    "sequence": sequence,
                })
                return
            wanted = self.backpressure_once.get(registered)
            key = (registered, stream_id, int(sequence or 0))
            if wanted and sequence in wanted and key not in self.backpressure_sent:
                # Exchange v1: a retryable RELAY_BACKPRESSURE refusal leaves the
                # rejected sequence available for resending and forwards nothing.
                self.backpressure_sent.add(key)
                await self._send_to(registered, {
                    "v": 1,
                    "type": "error",
                    "code": "RELAY_BACKPRESSURE",
                    "retryable": True,
                    "request_id": None,
                    "message_id": None,
                    "stream_id": stream_id,
                    "sequence": sequence,
                })
                return
            other = stream["peer"] if registered == stream["opener"] else stream["opener"]
            await self._send_to(other, frame)
            return
        if kind == "relay_ack":
            other = stream["peer"] if registered == stream["opener"] else stream["opener"]
            await self._send_to(other, frame)
            return
        if kind == "relay_close":
            self.streams.pop(stream_id, None)
            notice = {
                "v": 1,
                "type": "relay_close",
                "stream_id": stream_id,
                "reason": "RELAY_CLOSED",
                "stats": dict(EMPTY_STATS),
            }
            for participant in (stream["opener"], stream["peer"]):
                await self._send_to(participant, notice)
            return
        if kind == "relay_status":
            await self._send_to(registered, {
                "v": 1,
                "type": "relay_status",
                "request_id": frame.get("request_id"),
                "stream_id": stream_id,
                "stats": dict(EMPTY_STATS),
            })

    async def _connect(self, request: web.Request) -> web.StreamResponse:
        auth = str(request.headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        identity = self.tokens.get(token)
        if identity is None:
            return web.Response(status=401)
        ws = web.WebSocketResponse(protocols=("hashi-exchange.v1",))
        await ws.prepare(request)
        registered = identity["registered_instance_id"]
        self.sessions[registered] = ws
        try:
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                frame = json.loads(message.data)
                self.received.append((registered, frame))
                await self._dispatch(identity, frame)
        finally:
            if self.sessions.get(registered) is ws:
                self.sessions.pop(registered, None)
            for stream_id, stream in list(self.streams.items()):
                if registered in (stream["opener"], stream["peer"]):
                    self.streams.pop(stream_id, None)
        return ws


def _write_config(root, *, identity: dict, credential: str, port: int, peer: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "secrets.json").write_text(
        json.dumps(
            {
                "hashi_remote_shared_token": SHARED_TOKEN,
                "exchange_cred": credential,
            }
        ),
        encoding="utf-8",
    )
    (root / "agents.json").write_text(
        json.dumps(
            {
                "exchange": {
                    "enabled": True,
                    "authority_id": identity["authority_id"],
                    "url": f"ws://127.0.0.1:{port}/v1/connect",
                    "registered_instance_id": identity["registered_instance_id"],
                    "instance_alias": identity["alias"],
                    "credential_ref": "exchange_cred",
                    "connectivity_peers": [
                        {
                            "registered_instance_id": peer["registered_instance_id"],
                            "actor_id": peer["actor_id"],
                            "remote_instance_id": peer["remote_instance_id"],
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )


async def _wait_until(predicate, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not reached in time")


@pytest.mark.asyncio
async def test_relay_stream_carries_a_chunked_request_and_returns_the_answer(tmp_path):
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    seen: list[tuple[str, dict]] = []

    async def handler(peer: str, payload: bytes) -> bytes:
        request = exchange_relay.decode_relay_request(payload)
        seen.append((peer, request))
        return exchange_relay.encode_relay_response(
            request_id=request["request_id"],
            status=201,
            headers={
                "content-type": "application/json",
                "transfer-encoding": "chunked",
            },
            body=b"answer:" + request["body"],
        )

    b.set_relay_request_handler(handler)
    await a.start()
    await b.start()
    try:
        await _wait_until(
            lambda: a._ready_event.is_set()
            and b._ready_event.is_set()
            and a._relay_supported
            and b._relay_supported
        )
        big = b"x" * 120_000
        request_bytes = exchange_relay.encode_relay_request(
            request_id="relay_req_1",
            method="POST",
            path="/workbench/v1/proxy/api/v1/echo",
            headers={
                "content-type": "application/json",
                "authorization": "Bearer not-forwarded",
            },
            body=big,
        )
        response = exchange_relay.decode_relay_response(
            await a.relay_forward(
                target_instance="peerb", request_bytes=request_bytes, timeout=10
            )
        )
        assert response["status"] == 201
        assert response["body"] == b"answer:" + big
        assert response["headers"] == {"content-type": "application/json"}
        assert len(seen) == 1
        peer, request = seen[0]
        # The target sees the authenticated peer identity that opened the stream.
        assert peer == "reg_a"
        assert request["method"] == "POST"
        assert request["path"] == "/workbench/v1/proxy/api/v1/echo"
        assert request["headers"] == {"content-type": "application/json"}
        assert request["body"] == big

        # A second request opens a fresh stream and still round-trips.
        second = exchange_relay.encode_relay_request(
            request_id="relay_req_2", method="GET", path="/workbench/v1/status"
        )
        second_response = exchange_relay.decode_relay_response(
            await a.relay_forward(
                target_instance="PEERB", request_bytes=second, timeout=10
            )
        )
        assert second_response["status"] == 201
        assert second_response["body"] == b"answer:"
        assert len(seen) == 2

        # Exchange v1 validates relay_close strictly as {v, type, stream_id}:
        # the local diagnostic reason must never leak onto the wire.
        await _wait_until(
            lambda: sum(
                1 for _, frame in exchange.received if frame.get("type") == "relay_close"
            )
            >= 2
        )
        closes = [
            frame for _, frame in exchange.received if frame.get("type") == "relay_close"
        ]
        assert all(set(frame) == {"v", "type", "stream_id"} for frame in closes)
        assert a.status()["relay_stream_supported"] is True
    finally:
        await a.stop()
        await b.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_relay_negotiates_against_the_shipped_server_capability(tmp_path):
    # The shipped Exchange server advertises the channel as encrypted_relay_v1.
    # HELLO has to name that exact capability.
    exchange = FakeExchange()
    exchange.relay_capability = EXCHANGE_SERVER_RELAY_CAPABILITY
    await exchange.start()
    a_root = tmp_path / "a"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    await a.start()
    try:
        await _wait_until(lambda: a._ready_event.is_set() and a._relay_supported)
        hellos = [
            frame for _, frame in exchange.received if frame.get("type") == "hello"
        ]
        assert hellos
        assert "encrypted_relay_v1" in hellos[0]["capabilities"]
        assert a.status()["relay_stream_supported"] is True
    finally:
        await a.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_relay_also_accepts_the_legacy_server_spelling(tmp_path):
    exchange = FakeExchange()
    exchange.relay_capability = "relay_stream_v1"
    await exchange.start()
    a_root = tmp_path / "a"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    await a.start()
    try:
        await _wait_until(lambda: a._ready_event.is_set() and a._relay_supported)
        assert a.status()["relay_stream_supported"] is True
    finally:
        await a.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_per_peer_relay_evidence_comes_from_exchange_not_negotiation(tmp_path):
    """Negotiation is local; availability has to be proven per peer.

    With the peer not connected, Exchange refuses the probe and the directory
    must not advertise the relay. Once the peer is online the probe is
    confirmed and only that peer's route turns ok.
    """
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    await a.start()
    try:
        await _wait_until(lambda: a._ready_event.is_set() and a._relay_supported)
        # Local negotiation succeeded, but no evidence for the peer exists.
        assert a.relay_state_for("PEERB") == "unavailable"

        await a.refresh_relay_evidence()
        await _wait_until(
            lambda: a._relay_peer_evidence.get("reg_b", {}).get("state") == "unavailable"
        )
        assert a.relay_state_for("PEERB") == "unavailable"

        await b.start()
        try:
            await _wait_until(lambda: b._ready_event.is_set() and b._relay_supported)
            a._relay_probe_attempts.clear()
            await a.refresh_relay_evidence()
            await _wait_until(lambda: a.relay_state_for("PEERB") == "ok")
            # An unconfigured peer is never assumed reachable.
            assert a.relay_state_for("OHTER") == "unavailable"

            # The evidence expires: a stale proof stops advertising the path.
            a.clock = lambda: time.time() + 10_000
            assert a.relay_state_for("PEERB") == "unavailable"
        finally:
            await b.stop()
    finally:
        await a.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_backpressured_last_request_frame_is_retried_at_the_same_sequence(tmp_path):
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    calls: list[bytes] = []

    async def handler(peer: str, payload: bytes) -> bytes:
        request = exchange_relay.decode_relay_request(payload)
        calls.append(payload)
        return exchange_relay.encode_relay_response(
            request_id=request["request_id"], status=200, headers={}, body=b"ok"
        )

    b.set_relay_request_handler(handler)
    await a.start()
    await b.start()
    try:
        await _wait_until(
            lambda: a._ready_event.is_set()
            and b._ready_event.is_set()
            and a._relay_supported
            and b._relay_supported
        )
        # The only (last) request frame from A is refused once for backpressure.
        exchange.backpressure_once["reg_a"] = {1}
        request = exchange_relay.encode_relay_request(
            request_id="relay_req_bp", method="GET", path="/workbench/v1/status"
        )
        answer = exchange_relay.decode_relay_response(
            await a.relay_forward(target_instance="peerb", request_bytes=request, timeout=10)
        )
        assert answer["status"] == 200
        assert answer["body"] == b"ok"
        # One business request reached the handler; only the refused frame went
        # out again, under its original sequence.
        assert len(calls) == 1
        data_sequences = [
            frame["sequence"]
            for registered, frame in exchange.received
            if registered == "reg_a" and frame.get("type") == "relay_data"
        ]
        assert data_sequences == [1, 1]
        assert sum(
            1 for registered, frame in exchange.received
            if registered == "reg_a" and frame.get("type") == "relay_open"
        ) == 1
    finally:
        await a.stop()
        await b.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_backpressured_last_response_frame_is_retried_by_the_target(tmp_path):
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    calls: list[bytes] = []

    async def handler(peer: str, payload: bytes) -> bytes:
        request = exchange_relay.decode_relay_request(payload)
        calls.append(payload)
        return exchange_relay.encode_relay_response(
            request_id=request["request_id"], status=200, headers={}, body=b"answer"
        )

    b.set_relay_request_handler(handler)
    await a.start()
    await b.start()
    try:
        await _wait_until(
            lambda: a._ready_event.is_set()
            and b._ready_event.is_set()
            and a._relay_supported
            and b._relay_supported
        )
        # The only (last) response frame from B is refused once.
        exchange.backpressure_once["reg_b"] = {1}
        request = exchange_relay.encode_relay_request(
            request_id="relay_req_bp2", method="GET", path="/workbench/v1/status"
        )
        answer = exchange_relay.decode_relay_response(
            await a.relay_forward(target_instance="peerb", request_bytes=request, timeout=10)
        )
        assert answer["status"] == 200
        assert answer["body"] == b"answer"
        assert len(calls) == 1
        response_sequences = [
            frame["sequence"]
            for registered, frame in exchange.received
            if registered == "reg_b" and frame.get("type") == "relay_data"
        ]
        assert response_sequences == [1, 1]
    finally:
        await a.stop()
        await b.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_target_handler_serves_the_gateway_over_the_real_relay(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from remote.api import server

    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    monkeypatch.delenv("HASHI_REMOTE_SHARED_TOKEN", raising=False)
    # The app wires serve_exchange_relay_request onto the transport it is given.
    server.create_app(
        {"instance_id": "PEERB", "display_name": "Peer B"},
        SimpleNamespace(lan_mode=False),
        None,
        exchange_transport=b,
        workbench_port=18802,
        hashi_root=str(b_root),
    )
    forwarded = []

    def fake_forward(**kwargs):
        forwarded.append(kwargs)
        return 200, b'{"ok":true,"served":"relay"}', {"content-type": "application/json"}

    monkeypatch.setattr(server, "_forward_workbench_gateway_request", fake_forward)
    await a.start()
    await b.start()
    try:
        await _wait_until(
            lambda: a._ready_event.is_set()
            and b._ready_event.is_set()
            and a._relay_supported
            and b._relay_supported
        )
        request = exchange_relay.encode_relay_request(
            request_id="relay_req_1",
            method="GET",
            path="/workbench/v1/proxy/api/v1/status",
            headers={"accept": "application/json"},
        )
        response = exchange_relay.decode_relay_response(
            await a.relay_forward(target_instance="peerb", request_bytes=request, timeout=10)
        )
        assert response["status"] == 200
        assert response["body"] == b'{"ok":true,"served":"relay"}'
        assert forwarded[0]["api_path"] == "v1/status"

        bad = exchange_relay.encode_relay_request(
            request_id="relay_req_2",
            method="GET",
            path="/workbench/v1/proxy/api/../admin",
        )
        refused = exchange_relay.decode_relay_response(
            await a.relay_forward(target_instance="peerb", request_bytes=bad, timeout=10)
        )
        assert refused["error"] == "relay_path_not_allowed"
        assert len(forwarded) == 1
    finally:
        await a.stop()
        await b.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_relay_forward_refuses_without_capability_or_configured_peer(tmp_path):
    transport = ExchangeTransport(
        hashi_root=tmp_path, instance_info={"instance_id": "X"}, workbench_port=18803
    )
    with pytest.raises(ExchangeTransportError) as caught:
        await transport.relay_forward(target_instance="peer", request_bytes=b"")
    assert caught.value.code == "RELAY_NOT_SUPPORTED"

    transport._relay_supported = True
    transport._config = ExchangeConfig(
        enabled=True,
        authority_id="authority1",
        url="ws://127.0.0.1:9/v1/connect",
        registered_instance_id="reg_x",
        instance_alias="xray",
        credential_ref="exchange_cred",
        connectivity_peers=(
            ConnectivityPeer("reg_peer", "actor_peer", "PEERP"),
        ),
    )
    transport._ws = type("FakeWS", (), {"closed": False})()
    with pytest.raises(ExchangeTransportError) as caught:
        await transport.relay_forward(target_instance="stranger", request_bytes=b"")
    assert caught.value.code == "RELAY_TARGET_UNKNOWN"


# -- protocol decoding -----------------------------------------------------


def _identity() -> dict:
    return FakeExchange._peer_identity(B_ID)


def test_decode_server_frame_accepts_every_relay_frame():
    opened = decode_server_frame(json.dumps({
        "v": 1, "type": "relay_open", "stream_id": "a" * 32,
        "peer": _identity(), "incoming": True, "window": 32,
    }))
    assert opened["type"] == "relay_open"
    assert opened["peer"]["registered_instance_id"] == "reg_b"
    opened_active = decode_server_frame(json.dumps({
        "v": 1, "type": "relay_open", "stream_id": "a" * 32,
        "peer": _identity(), "incoming": False, "window": 32, "request_id": "relay_1",
    }))
    assert opened_active["request_id"] == "relay_1"

    data = base64.b64encode(b"hello").decode("ascii")
    assert decode_server_frame(json.dumps({
        "v": 1, "type": "relay_data", "stream_id": "s1", "sequence": 1, "data": data,
    }))["data"] == data
    assert decode_server_frame(json.dumps({
        "v": 1, "type": "relay_ack", "stream_id": "s1", "sequence": 1,
    }))["sequence"] == 1
    closed = decode_server_frame(json.dumps({
        "v": 1, "type": "relay_close", "stream_id": "s1",
        "reason": "RELAY_CLOSED", "stats": {"forward_bytes": 5},
    }))
    assert closed["reason"] == "RELAY_CLOSED"
    status = decode_server_frame(json.dumps({
        "v": 1, "type": "relay_status", "stream_id": "s1",
        "request_id": "stats_1", "stats": {"forward_bytes": 5},
    }))
    assert status["stats"] == {"forward_bytes": 5}
    error = decode_server_frame(json.dumps({
        "v": 1, "type": "error", "code": "RELAY_BACKPRESSURE", "retryable": True,
        "request_id": "relay_1", "message_id": None, "stream_id": "s1", "sequence": 2,
    }))
    assert error["stream_id"] == "s1" and error["sequence"] == 2


@pytest.mark.parametrize(
    "frame",
    [
        {"v": 1, "type": "relay_data", "stream_id": "s1", "sequence": 1, "data": "!!!"},
        {"v": 1, "type": "relay_data", "stream_id": "s1", "sequence": 0,
         "data": base64.b64encode(b"x").decode("ascii")},
        {"v": 1, "type": "relay_data", "stream_id": "s1", "sequence": 1,
         "data": base64.b64encode(b"x").decode("ascii"), "extra": 1},
        {"v": 1, "type": "relay_open", "stream_id": "s1",
         "peer": {"authority_id": "authority1", "actor_id": "actor_b",
                  "registered_instance_id": "reg_b", "instance_address": "bravo.bob"},
         "incoming": True, "window": 32, "extra": True},
        {"v": 1, "type": "relay_open", "stream_id": "s1",
         "peer": {"authority_id": "authority1", "actor_id": "actor_b",
                  "registered_instance_id": "reg_b"},
         "incoming": True, "window": 32},
        {"v": 1, "type": "relay_close", "stream_id": "s1", "extra": "nope"},
        {"v": 1, "type": "relay_status", "stream_id": "s1",
         "stats": {"forward_bytes": -1}},
    ],
)
def test_decode_server_frame_rejects_malformed_relay_frames(frame):
    with pytest.raises(ExchangeProtocolError):
        decode_server_frame(json.dumps(frame))


@pytest.mark.asyncio
async def test_a_queued_relay_request_times_out_including_the_lock_wait(tmp_path):
    """The deadline covers queueing, not just the work after the lock."""
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    await a.start()
    lock = a._relay_locks.setdefault(B_ID["registered_instance_id"], asyncio.Lock())
    try:
        await _wait_until(lambda: a._ready_event.is_set() and a._relay_supported)
        await lock.acquire()
        started = time.monotonic()
        with pytest.raises(ExchangeTransportError) as caught:
            await a.relay_forward(
                target_instance="peerb", request_bytes=b"queued", timeout=1.0
            )
        elapsed = time.monotonic() - started
        assert caught.value.code == "RELAY_TIMEOUT"
        assert elapsed < 2.5
        # Waiting on the lock sends nothing to Exchange.
        assert not any(
            frame.get("type") in {"relay_open", "relay_data"}
            for _, frame in exchange.received
        )
    finally:
        if lock.locked():
            lock.release()
        await a.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_a_disconnect_ends_a_queued_relay_request_instead_of_reusing_a_new_connection(tmp_path):
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    await a.start()
    lock = a._relay_locks.setdefault(B_ID["registered_instance_id"], asyncio.Lock())
    try:
        await _wait_until(lambda: a._ready_event.is_set() and a._relay_supported)
        await lock.acquire()
        queued = asyncio.create_task(
            a.relay_forward(target_instance="peerb", request_bytes=b"queued", timeout=10)
        )
        await asyncio.sleep(0.05)
        # The connection drops while this request waits for the peer lock.
        a._relay_reset()
        with pytest.raises(ExchangeTransportError) as caught:
            await asyncio.wait_for(queued, timeout=2)
        assert caught.value.code == "EXCHANGE_RECONNECTING"
        # Even after the lock frees, the old request never reaches a new
        # connection: it already failed with the one it queued under.
        lock.release()
        await asyncio.sleep(0.05)
        assert not any(
            frame.get("type") in {"relay_open", "relay_data"}
            for _, frame in exchange.received
        )
    finally:
        if lock.locked():
            lock.release()
        await a.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_a_lock_granted_as_the_wait_is_cancelled_is_released(tmp_path):
    """A lock won in the same loop turn as the cancellation must not leak.

    Holding the peer lock, then granting it and cancelling the queued request
    in one loop turn, used to leave the per-peer lock held forever: every
    later request raised RELAY_TIMEOUT and sent no frame at all.
    """
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    seen: list[str] = []

    async def handler(peer: str, payload: bytes) -> bytes:
        request = exchange_relay.decode_relay_request(payload)
        seen.append(request["request_id"])
        return exchange_relay.encode_relay_response(
            request_id=request["request_id"], status=200, body=b"ok"
        )

    b.set_relay_request_handler(handler)
    await a.start()
    await b.start()
    lock = a._relay_locks.setdefault(B_ID["registered_instance_id"], asyncio.Lock())
    try:
        await _wait_until(
            lambda: a._ready_event.is_set()
            and b._ready_event.is_set()
            and a._relay_supported
            and b._relay_supported
        )
        await lock.acquire()
        queued = asyncio.create_task(
            a.relay_forward(
                target_instance="peerb",
                request_bytes=exchange_relay.encode_relay_request(
                    request_id="relay_queued", method="GET", path="/workbench/v1/status"
                ),
                timeout=10,
            )
        )
        await asyncio.sleep(0.05)
        # The grant and the cancellation land in the same loop turn.
        lock.release()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert not lock.locked(), "the granted lock was not released on cancellation"
        # The peer is usable again, and the next request is sent exactly once.
        opens_before = sum(
            1 for _, frame in exchange.received if frame.get("type") == "relay_open"
        )
        response = exchange_relay.decode_relay_response(
            await a.relay_forward(
                target_instance="peerb",
                request_bytes=exchange_relay.encode_relay_request(
                    request_id="relay_next", method="GET", path="/workbench/v1/status"
                ),
                timeout=10,
            )
        )
        assert response["status"] == 200
        assert response["body"] == b"ok"
        assert seen == ["relay_next"]
        assert (
            sum(1 for _, frame in exchange.received if frame.get("type") == "relay_open")
            == opens_before + 1
        )
    finally:
        if lock.locked():
            lock.release()
        await a.stop()
        await b.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_persistent_backpressure_retries_the_last_frame_bounded_and_never_replays(tmp_path):
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    calls: list[bytes] = []

    async def handler(peer: str, payload: bytes) -> bytes:
        request = exchange_relay.decode_relay_request(payload)
        calls.append(payload)
        return exchange_relay.encode_relay_response(
            request_id=request["request_id"], status=200, headers={}, body=b"never"
        )

    b.set_relay_request_handler(handler)
    await a.start()
    await b.start()
    try:
        await _wait_until(
            lambda: a._ready_event.is_set()
            and b._ready_event.is_set()
            and a._relay_supported
            and b._relay_supported
        )
        # The responder answer frame is refused forever.
        exchange.backpressure_always.add("reg_b")
        request = exchange_relay.encode_relay_request(
            request_id="relay_req_bp3", method="GET", path="/workbench/v1/status"
        )
        with pytest.raises(ExchangeTransportError):
            await a.relay_forward(
                target_instance="peerb", request_bytes=request, timeout=1.5
            )
        response_frames = [
            frame for registered, frame in exchange.received
            if registered == "reg_b" and frame.get("type") == "relay_data"
        ]
        await _wait_until(
            lambda: len([
                frame for registered, frame in exchange.received
                if registered == "reg_b" and frame.get("type") == "relay_data"
            ]) >= 1 + RELAY_BACKPRESSURE_RETRY_LIMIT,
            timeout=5.0,
        )
        await asyncio.sleep(0.2)
        final = [
            frame for registered, frame in exchange.received
            if registered == "reg_b" and frame.get("type") == "relay_data"
        ]
        # Bounded, every retry under the same sequence, and the business
        # request was handled exactly once.
        assert len(final) == 1 + RELAY_BACKPRESSURE_RETRY_LIMIT
        assert all(frame["sequence"] == 1 for frame in final)
        assert len(calls) == 1
        assert len(response_frames) <= len(final)
    finally:
        await a.stop()
        await b.stop()
        await exchange.stop()


@pytest.mark.asyncio
async def test_a_lock_freed_at_the_deadline_leaves_the_peer_usable(tmp_path):
    """Freeing the peer lock on the deadline turn must not lock the peer out.

    Holding the peer lock, freeing it from ``loop.call_later(1.0, ...)`` and
    calling ``relay_forward(timeout=1)`` normally puts the grant and the
    deadline in the same loop turn; blocking the loop briefly makes that
    certain so both timers fire in one batch. The first call still times out,
    but the lock it was granted has to come back: otherwise every later
    request to that peer times out without sending a frame, and
    ``_relay_reset()`` never clears it.
    """
    exchange = FakeExchange()
    await exchange.start()
    a_root = tmp_path / "a"
    b_root = tmp_path / "b"
    _write_config(a_root, identity=A_ID, credential=TOKEN_A, port=exchange.port, peer=B_ID)
    _write_config(b_root, identity=B_ID, credential=TOKEN_B, port=exchange.port, peer=A_ID)
    a = ExchangeTransport(
        hashi_root=a_root, instance_info={"instance_id": "PEERA"}, workbench_port=18801
    )
    b = ExchangeTransport(
        hashi_root=b_root, instance_info={"instance_id": "PEERB"}, workbench_port=18802
    )
    seen: list[str] = []

    async def handler(peer: str, payload: bytes) -> bytes:
        request = exchange_relay.decode_relay_request(payload)
        seen.append(request["request_id"])
        return exchange_relay.encode_relay_response(
            request_id=request["request_id"], status=200, body=b"ok"
        )

    b.set_relay_request_handler(handler)
    await a.start()
    await b.start()
    lock = a._relay_locks.setdefault(B_ID["registered_instance_id"], asyncio.Lock())
    loop = asyncio.get_running_loop()
    try:
        await _wait_until(
            lambda: a._ready_event.is_set()
            and b._ready_event.is_set()
            and a._relay_supported
            and b._relay_supported
        )
        await lock.acquire()
        # Free the lock exactly when this request's deadline expires, and hold
        # the loop past both timers so the release and the deadline are handled
        # in one batch.
        loop.call_later(0.05, lambda: time.sleep(1.2))
        loop.call_later(1.0, lambda: lock.locked() and lock.release())
        with pytest.raises(ExchangeTransportError) as caught:
            await a.relay_forward(
                target_instance="peerb",
                request_bytes=exchange_relay.encode_relay_request(
                    request_id="relay_deadline", method="GET", path="/workbench/v1/status"
                ),
                timeout=1.0,
            )
        assert caught.value.code == "RELAY_TIMEOUT"
        assert not lock.locked(), "the granted lock was not released at the deadline"
        opens_before = sum(
            1 for _, frame in exchange.received if frame.get("type") == "relay_open"
        )
        # The same peer is usable again, and the next request runs once.
        response = exchange_relay.decode_relay_response(
            await a.relay_forward(
                target_instance="peerb",
                request_bytes=exchange_relay.encode_relay_request(
                    request_id="relay_next", method="GET", path="/workbench/v1/status"
                ),
                timeout=10,
            )
        )
        assert response["status"] == 200
        assert response["body"] == b"ok"
        assert seen == ["relay_next"]
        assert (
            sum(1 for _, frame in exchange.received if frame.get("type") == "relay_open")
            == opens_before + 1
        )
    finally:
        if lock.locked():
            lock.release()
        await a.stop()
        await b.stop()
        await exchange.stop()
