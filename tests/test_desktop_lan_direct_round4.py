"""Round-4 regressions: the LAN Direct data plane really streams, and an expired
session is refused before anything is issued or consumed."""

from __future__ import annotations

import asyncio
import base64
import dataclasses

import pytest
from aiohttp import web, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from orchestrator import desktop_lan_direct as lan
from orchestrator.desktop_api import DesktopSession, register_desktop_api

pytestmark = pytest.mark.usefixtures("_lan_direct_endpoint_reachable")

NEGOTIATE = "/api/v1/desktop/lan-direct/negotiate"
JPEG = b"\xff\xd8\xff\xe0" + b"payload" * 4 + b"\xff\xd9"
BOUND = lan.binding_key({"host": "pc-1"})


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


def _client(*, expires_in=600.0):
    api = _Api()
    register_desktop_api(api)
    service = api.desktop_service
    service.sessions["sess-1"] = DesktopSession(
        owner="kqs",
        client="cli-1",
        binding={"host": "pc-1"},
        expires=service.clock() + expires_in,
        last_touch=service.clock(),
    )
    return api, service, TestClient(TestServer(api.app))


async def _negotiate(client):
    response = await client.post(
        NEGOTIATE, json={"session_id": "sess-1", "client_id": "cli-1", "target": "pc-1"}
    )
    return response.status, await response.json()


def _params(token):
    return {"token": token, "session_id": "sess-1", "client_id": "cli-1"}


def test_a_live_session_reaches_ready_and_keeps_streaming_frames():
    """The first frame used a local removed this round: NameError closed the
    socket right after ``ready``.  Frame requests must carry the verified
    binding the session opened, and the chain must keep going."""

    async def scenario():
        _api, service, client = _client()
        seen = []

        async def run(owner, args):
            seen.append(dict(args))
            number = len(seen)
            if number == 1:
                return {"meta": {"frame_id": "f1", "encoding": "keyframe"},
                        "jpeg": base64.b64encode(JPEG).decode("ascii")}
            if number == 2:
                return {"meta": {"frame_id": "f2", "encoding": "keyframe"},
                        "patch_body_b64": base64.b64encode(JPEG).decode("ascii")}
            return {}

        service.run = run
        async with client:
            status, data = await _negotiate(client)
            assert status == 200, data
            assert data["mode"] == "lan_direct", data
            async with client.ws_connect(lan.STREAM_PATH, params=_params(data["token"])) as socket:
                ready = await socket.receive_json()
                assert ready["type"] == "ready", ready
                first = await socket.receive_json()
                assert first["type"] == "frame", first
                assert first["meta"]["frame_id"] == "f1"
                assert (await socket.receive_bytes()).startswith(b"\xff\xd8")
                second = await socket.receive_json()
                assert second["type"] == "frame", second
                assert (await socket.receive_bytes()).startswith(b"\xff\xd8")

        assert seen[0]["target"] == BOUND
        assert seen[0]["engine_mode"] == "turbo_tiles"
        assert seen[0]["after_frame"] == ""
        assert seen[1]["after_frame"] == "f1", seen[1]

    asyncio.run(scenario())


def test_an_expired_session_is_refused_before_a_token_is_issued():
    async def scenario():
        _api, _service, client = _client(expires_in=-1.0)
        async with client:
            status, data = await _negotiate(client)
            assert status == 410, data
            assert data["error"] == "desktop_session_expired", data
            assert "token" not in data

    asyncio.run(scenario())


def test_stream_checks_the_targets_subnet_and_refuses_a_removed_endpoint():
    async def scenario():
        api, _service, client = _client()
        api.lan_direct_addresses = ["10.9.9.10"]
        api.lan_direct_trusted_proxies = "127.0.0.1"
        endpoint = api.lan_direct_endpoints["pc-1"]
        target_peer = {"X-Forwarded-For": "192.168.1.20"}
        api_peer = {"X-Forwarded-For": "10.9.9.20"}
        async with client:
            response = await client.post(NEGOTIATE, headers=target_peer, json={"session_id": "sess-1", "client_id": "cli-1"})
            assert response.status == 200, await response.text()
            data = await response.json()
            assert data["mode"] == "lan_direct", data
            params = _params(data["token"])

            with pytest.raises(WSServerHandshakeError) as outside:
                async with client.ws_connect(lan.STREAM_PATH, params=params, headers=api_peer):
                    pytest.fail("a peer on the API-only subnet upgraded")
            assert outside.value.status == 401

            api.lan_direct_endpoints.clear()
            with pytest.raises(WSServerHandshakeError) as unconfigured:
                async with client.ws_connect(lan.STREAM_PATH, params=params, headers=api_peer):
                    pytest.fail("an API address substituted for a removed target")
            assert unconfigured.value.status == 401

            api.lan_direct_endpoints["pc-1"] = endpoint
            async with client.ws_connect(lan.STREAM_PATH, params=params, headers=target_peer) as stream:
                assert (await stream.receive_json())["type"] == "ready"

    asyncio.run(scenario())


def test_an_expired_session_never_burns_the_token():
    async def scenario():
        _api, service, client = _client()
        async with client:
            status, data = await _negotiate(client)
            assert status == 200, data
            token = data["token"]
            live = service.sessions["sess-1"]
            service.sessions["sess-1"] = dataclasses.replace(
                live, expires=service.clock() - 1
            )
            with pytest.raises(WSServerHandshakeError) as failure:
                async with client.ws_connect(lan.STREAM_PATH, params=_params(token)):
                    pass
            assert failure.value.status == 410
            service.sessions["sess-1"] = live
            async with client.ws_connect(lan.STREAM_PATH, params=_params(token)) as socket:
                ready = await socket.receive_json()
                assert ready["type"] == "ready", ready

    asyncio.run(scenario())
