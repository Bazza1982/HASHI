"""Round-3 regressions: LAN Direct issuance/redeem binding and the upgrade path."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from orchestrator import desktop_lan_direct as lan
from orchestrator.desktop_api import DesktopSession, register_desktop_api

pytestmark = pytest.mark.usefixtures("_lan_direct_endpoint_reachable")


POLICY = lan.LanDirectPolicy(secret="s3cret", ttl_seconds=20)
# ``binding_key`` is part of this round; keep the module importable against
# the previous revision so the reverse verification reports per-case results.
BOUND = lan.binding_key({"host": "pc-1"}) if hasattr(lan, "binding_key") else "unbound"


def test_one_presentation_variant_cannot_spend_the_same_authorization_twice():
    """The ledger keys on the signed body, so padding is not a second token."""

    token, _ttl = POLICY.mint(session_id="sess-1", target=BOUND, owner="kqs")
    bound = {"session_id": "sess-1", "target": BOUND}

    POLICY.redeem(token, **bound)
    with pytest.raises(lan.LanDirectError) as failure:
        POLICY.redeem(token + "=", **bound)
    assert failure.value.code == "lan_direct_token_replayed"


def test_the_binding_key_is_stable_and_target_specific():
    assert hasattr(lan, "binding_key")
    assert lan.binding_key({"host": "pc-1", "user": "a"}) == lan.binding_key(
        {"user": "a", "host": "pc-1"}
    )
    assert lan.binding_key({"host": "pc-1"}) != lan.binding_key({"host": "pc-2"})
    assert lan.binding_key(None).startswith("b1:")


class _Orchestrator:
    capability_broker = None


class _Api:
    def __init__(self):
        self._v1_owner_id = lambda request: "kqs"
        self.orchestrator = _Orchestrator()
        self.app = web.Application()
        self.lan_direct_secret = "s3cret"
        self.lan_direct_addresses = ["192.168.1.10"]
        self.lan_direct_endpoints = {"pc-1": "wss://192.168.1.10:9443" + lan.STREAM_PATH}


def _client(*, seed=True):
    api = _Api()
    register_desktop_api(api)
    service = api.desktop_service
    if seed:
        service.sessions["sess-1"] = DesktopSession(
            owner="kqs",
            client="cli-1",
            binding={"host": "pc-1"},
            expires=service.clock() + 600,
            last_touch=service.clock(),
        )
    return api, TestClient(TestServer(api.app))


def _negotiate(client, *, session_id="sess-1", client_id="cli-1", headers=None):
    return client.post(
        "/api/v1/desktop/lan-direct/negotiate",
        json={"session_id": session_id, "client_id": client_id, "target": "pc-1"},
        headers=headers or {},
    )


def test_negotiate_binds_the_token_to_the_session_binding():
    async def scenario():
        api, client = _client()
        await client.start_server()
        try:
            data = await (await _negotiate(client)).json()
            assert data["mode"] == lan.LAN_DIRECT, data
            claims = lan.admit(
                lan.LanDirectPolicy(secret="s3cret"),
                token=data["token"],
                session_id="sess-1",
                target=BOUND,
            )
            assert claims["t"] == BOUND
            with pytest.raises(lan.LanDirectError) as failure:
                lan.admit(
                    lan.LanDirectPolicy(secret="s3cret", ttl_seconds=20),
                    token=data["token"],
                    session_id="sess-1",
                    target="pc-1",
                )
            assert failure.value.code == "lan_direct_token_mismatch"
        finally:
            await client.close()

    asyncio.run(scenario())


def test_negotiate_on_a_closed_session_answers_410():
    async def scenario():
        _api, client = _client(seed=False)
        await client.start_server()
        try:
            response = await _negotiate(client)
            assert response.status == 410, await response.text()
            assert (await response.json())["error"] == "desktop_session_expired"
        finally:
            await client.close()

    asyncio.run(scenario())


def test_the_upgrade_after_a_close_answers_410_instead_of_500():
    """The old branch closed a WebSocket that was never created."""

    async def scenario():
        api, client = _client()
        await client.start_server()
        try:
            data = await (await _negotiate(client)).json()
            token = data["token"]
            api.desktop_service.sessions.pop("sess-1", None)
            query = f"?token={token}&session_id=sess-1&client_id=cli-1"
            with pytest.raises(WSServerHandshakeError) as failure:
                await client.ws_connect("/api/v1/desktop/lan-direct/stream" + query)
            assert failure.value.status == 410, failure.value
        finally:
            await client.close()

    asyncio.run(scenario())


def test_a_remote_client_behind_a_loopback_proxy_falls_back_to_the_relay():
    """A loopback peer with a forwarded address is a proxy, not a local process."""

    async def scenario():
        _api, client = _client()
        await client.start_server()
        try:
            data = await (
                await _negotiate(client, headers={"X-Forwarded-For": "203.0.113.5"})
            ).json()
            assert data["mode"] == lan.RELAY, data
            assert data["reason"] == "not_same_lan", data
            assert "token" not in data
        finally:
            await client.close()

    asyncio.run(scenario())
