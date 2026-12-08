"""LAN Direct Ultra (Tier 3a) control plane + data-plane admission.

Pure module tests plus a real aiohttp round trip: negotiate on the control
plane, then open the direct socket with the handed-out token.  Frame relay
itself needs a live desktop session, so those cases assert the handshake and
the single-use rule only.
"""

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiohttp import WSServerHandshakeError

from orchestrator import desktop_lan_direct as lan
from orchestrator.desktop_api import DesktopSession
from orchestrator.desktop_api import register_desktop_api

pytestmark = pytest.mark.usefixtures("_lan_direct_endpoint_reachable")


# --------------------------------------------------------------------------- #
# pure module
# --------------------------------------------------------------------------- #
def test_same_lan_matrix():
    addresses = ["192.168.1.10", "10.0.0.5"]
    assert lan.same_lan("127.0.0.1", addresses) is True
    assert lan.same_lan("127.0.0.1", []) is False
    assert lan.same_lan("192.168.1.77", addresses) is True
    assert lan.same_lan("10.0.0.9", addresses) is True
    assert lan.same_lan("192.168.2.77", addresses) is False, "different /24 is not the same LAN"
    assert lan.same_lan("203.0.113.9", addresses) is False, "public peer keeps the relay"
    assert lan.same_lan("169.254.10.4", addresses) is False, "link-local keeps the relay"
    assert lan.same_lan("", addresses) is False


def test_private_addresses_are_private():
    for address in lan.private_addresses():
        assert lan._is_private(address), address


def test_token_is_bound_to_session_and_target():
    policy = lan.LanDirectPolicy(secret="s3cret", clock=lambda: 100.0)
    token, ttl = policy.mint(session_id="s1", target="pc", owner="kqs")
    assert ttl == lan.DEFAULT_TTL_SECONDS
    claims = policy.redeem(token, session_id="s1", target="pc")
    assert claims["o"] == "kqs" and claims["s"] == "s1"


def test_token_rejects_other_session_other_target_and_replay():
    policy = lan.LanDirectPolicy(secret="s3cret", clock=lambda: 100.0)
    token, _ = policy.mint(session_id="s1", target="pc")
    for kwargs, code in (
        ({"session_id": "s2", "target": "pc"}, "lan_direct_token_mismatch"),
        ({"session_id": "s1", "target": "other"}, "lan_direct_token_mismatch"),
    ):
        try:
            policy.redeem(token, **kwargs)
        except lan.LanDirectError as failure:
            assert failure.code == code
        else:
            raise AssertionError(f"{code} not raised")
    policy.redeem(token, session_id="s1", target="pc")
    try:
        policy.redeem(token, session_id="s1", target="pc")
    except lan.LanDirectError as failure:
        assert failure.code == "lan_direct_token_replayed"
    else:
        raise AssertionError("replay accepted")


def test_token_expires_and_tampering_is_rejected():
    now = [100.0]
    policy = lan.LanDirectPolicy(secret="s3cret", ttl_seconds=5, clock=lambda: now[0])
    token, _ = policy.mint(session_id="s1", target="pc")
    now[0] = 106.0
    try:
        policy.redeem(token, session_id="s1", target="pc")
    except lan.LanDirectError as failure:
        assert failure.code == "lan_direct_token_expired"
    else:
        raise AssertionError("expired token accepted")

    fresh = lan.LanDirectPolicy(secret="s3cret", clock=lambda: 100.0)
    token, _ = fresh.mint(session_id="s1", target="pc")
    prefix, body, signature = token.split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    for bad in (f"{prefix}.{body}.{flipped}", "", "nonsense"):
        try:
            fresh.redeem(bad, session_id="s1", target="pc")
        except lan.LanDirectError as failure:
            assert failure.code == "lan_direct_token_invalid"
        else:
            raise AssertionError(f"tampered token accepted: {bad!r}")


def test_negotiate_matrix_falls_back_to_relay():
    addresses = ["192.168.1.10"]
    policy = lan.LanDirectPolicy(secret="s3cret", clock=lambda: 100.0)

    direct = lan.negotiate(policy, peer="192.168.1.50", session_id="s1", target="pc",
                           port=8765, addresses=addresses,
                           endpoints={"pc": "wss://192.168.1.10:9443" + lan.STREAM_PATH}, target_id="pc")
    assert direct["mode"] == lan.LAN_DIRECT
    assert direct["endpoint"] == "wss://192.168.1.10:9443" + lan.STREAM_PATH, (
        "only an endpoint that really terminates TLS may be announced"
    )
    assert direct["expires_in_seconds"] == lan.DEFAULT_TTL_SECONDS
    assert direct["engine_modes"] == list(lan.LAN_DIRECT_ENGINE_MODES)

    cases = {
        "not_same_lan": dict(peer="203.0.113.9", addresses=addresses),
        "probe_failed": dict(peer="192.168.1.50", addresses=addresses, probe_ok=False),
        "disabled": dict(peer="192.168.1.50", addresses=addresses, policy=lan.LanDirectPolicy(secret="s3cret", enabled=False)),
        "lan_direct_unconfigured": dict(peer="192.168.1.50", addresses=addresses, policy=lan.LanDirectPolicy(secret="")),
    }
    for expected, case in cases.items():
        chosen = case.pop("policy", policy)
        result = lan.negotiate(
            chosen, session_id="s1", target="pc", port=8765, **case,
            endpoints={"pc": "wss://192.168.1.10:9443" + lan.STREAM_PATH}, target_id="pc",
        )
        assert result["mode"] == lan.RELAY, (expected, result)
        assert result["reason"] == expected, (expected, result)
        assert "token" not in result, "a relay answer must never leak a token"
        assert result["engine_modes"] == list(lan.LAN_DIRECT_ENGINE_MODES)

    assert lan.negotiate(
        policy, peer="192.168.1.50", session_id="s1", target="pc",
        endpoints={"pc": "wss://10.9.9.9:9443" + lan.STREAM_PATH}, target_id="pc",
    )["mode"] == lan.RELAY, "a target on another subnet means the relay path, not a direct one"


# --------------------------------------------------------------------------- #
# control plane + data plane over real aiohttp
# --------------------------------------------------------------------------- #
class _Orchestrator:
    capability_broker = None


class _Api:
    def __init__(self):
        self.orchestrator = _Orchestrator()
        self.app = web.Application()
        self.lan_direct_secret = "s3cret"
        self.lan_direct_addresses = ["192.168.1.10"]
        self.lan_direct_endpoints = {"pc-1": "wss://192.168.1.10:9443" + lan.STREAM_PATH}
        self._v1_owner_id = lambda request: "kqs"


def _client():
    api = _Api()
    register_desktop_api(api)
    # A direct token only means something for a real session, so seed the one
    # the data-plane tests talk to (owner+client pinned, exactly like open).
    service = api.desktop_service
    service.sessions["sess-1"] = DesktopSession(
        owner="kqs", client="cli-1", binding={"host": "pc-1"},
        expires=service.clock() + 600, last_touch=service.clock(),
    )
    return TestClient(TestServer(api.app))


def test_negotiate_route_hands_out_a_bound_token():
    async def scenario():
        client = _client()
        await client.start_server()
        try:
            response = await client.post(
                "/api/v1/desktop/lan-direct/negotiate",
                json={"session_id": "sess-1", "target": "pc-1", "client_id": "cli-1"},
            )
            assert response.status == 200, await response.text()
            data = await response.json()
            assert data["mode"] == lan.LAN_DIRECT, data
            assert data["endpoint"].startswith("wss://")
            assert data["engine_modes"] == list(lan.LAN_DIRECT_ENGINE_MODES)

            # A caller that says its LAN probe failed keeps the relay path.
            degraded = await client.post(
                "/api/v1/desktop/lan-direct/negotiate",
                json={"session_id": "sess-1", "target": "pc-1", "client_id": "cli-1",
                      "probe_ok": False},
            )
            assert (await degraded.json())["mode"] == lan.RELAY
        finally:
            await client.close()

    asyncio.run(scenario())


def test_stream_admits_once_then_refuses_the_same_token():
    async def scenario():
        client = _client()
        await client.start_server()
        try:
            data = await (await client.post(
                "/api/v1/desktop/lan-direct/negotiate",
                json={"session_id": "sess-1", "target": "pc-1", "client_id": "cli-1"},
            )).json()
            query = f"?token={data['token']}&session_id=sess-1&target=pc-1&client_id=cli-1"

            socket = await client.ws_connect("/api/v1/desktop/lan-direct/stream" + query)
            first = await socket.receive_json()
            assert first["type"] == "ready"
            assert first["mode"] == lan.LAN_DIRECT
            # No capability broker here, so the frame call fails and the stream
            # closes: the handshake itself is what this case proves.
            await socket.close()

            try:
                await client.ws_connect("/api/v1/desktop/lan-direct/stream" + query)
            except WSServerHandshakeError as failure:
                assert failure.status == 401, failure.status
            else:
                raise AssertionError("replayed token opened a second data plane")

            try:
                await client.ws_connect(
                    "/api/v1/desktop/lan-direct/stream?token=hld1.x.y&session_id=sess-1&target=pc-1&client_id=cli-1"
                )
            except WSServerHandshakeError as failure:
                assert failure.status == 401
            else:
                raise AssertionError("forged token opened a data plane")
        finally:
            await client.close()

    asyncio.run(scenario())
