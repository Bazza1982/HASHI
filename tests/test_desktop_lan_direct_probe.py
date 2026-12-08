import asyncio
import base64
import os
import ssl
import unittest
from functools import partial
from types import SimpleNamespace

import pytest
from aiohttp import TCPConnector, web, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from orchestrator import desktop_lan_direct as lan
from orchestrator import desktop_api

HERE = os.path.dirname(os.path.abspath(__file__))
CERT = os.path.join(HERE, "fixtures", "lan_direct_test_cert.pem")
KEY = os.path.join(HERE, "fixtures", "lan_direct_test_key.pem")


def client_context():
    ctx = ssl.create_default_context(cafile=CERT)
    return ctx


async def test_tls_negotiation_relays_for_another_service_and_streams_from_the_session_owner(monkeypatch):
    target = {"instance_id": "desktop-fixture", "device_id": "pc", "user_session_id": "1"}
    jpeg = b"\xff\xd8fixture\xff\xd9"
    calls = []

    class Broker:
        def __init__(self, calls):
            self.calls = calls

        def desktop_targets(self):
            return [target]

        async def invoke_desktop(self, binding, *, actor_id, session_id, operation, args):
            assert binding == target
            assert actor_id == "fixture-owner"
            self.calls.append((operation, session_id))
            if operation == "desktop_frame":
                if args["after_frame"]:
                    raise desktop_api.DesktopError("desktop_worker_unavailable", 503)
                return {"meta": {"frame_id": "frame-1"}, "jpeg": base64.b64encode(jpeg).decode("ascii")}
            return {}

    def make_server(calls):
        api = SimpleNamespace(
            app=web.Application(),
            orchestrator=SimpleNamespace(capability_broker=Broker(calls)),
            _v1_owner_id=lambda request: "fixture-owner",
            lan_direct_secret="test-direct-secret",
            lan_direct_endpoints={},
        )
        desktop_api.register_desktop_api(api)
        return api, TestServer(api.app)

    api, server = make_server(calls)
    peer_calls = []
    _, peer_server = make_server(peer_calls)
    trust = client_context()
    monkeypatch.setattr(desktop_api, "probe_direct_endpoint", partial(lan.probe_direct_endpoint, ssl_context=trust))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(CERT, KEY)
    await server.start_server(ssl=tls)
    await peer_server.start_server(ssl=tls)
    async with (
        TestClient(server, connector=TCPConnector(ssl=trust)) as client,
        TestClient(peer_server, connector=TCPConnector(ssl=trust)),
    ):
        endpoint = str(server.make_url(lan.STREAM_PATH).with_scheme("wss"))
        api.lan_direct_endpoints["pc"] = endpoint
        opened = await client.post("/api/v1/desktop/operation", json={
            "operation": "open", "client_id": "fixture-client", "target": target,
        })
        assert opened.status == 200, await opened.text()
        session_id = (await opened.json())["session_id"]
        session = {"session_id": session_id, "client_id": "fixture-client"}

        with pytest.raises(WSServerHandshakeError) as unauthorized:
            async with client.session.ws_connect(endpoint, params=session):
                pytest.fail("a tokenless stream upgraded")
        assert unauthorized.value.status == 401
        assert calls == [("desktop_info", session_id)]

        route = "/api/v1/desktop/lan-direct/negotiate"
        api.lan_direct_endpoints["pc"] = str(peer_server.make_url(lan.STREAM_PATH).with_scheme("wss"))
        response = await client.post(route, json=session)
        assert response.status == 200, await response.text()
        alternate = await response.json()
        assert alternate["mode"] == "relay"
        assert alternate["reason"] == "lan_direct_target_unconfirmed"
        assert "token" not in alternate and "endpoint" not in alternate
        relayed = await client.post("/api/v1/desktop/operation", json={**session, "operation": "frame"})
        assert relayed.status == 200, await relayed.text()
        assert await relayed.read() == jpeg
        assert peer_calls == []

        api.lan_direct_endpoints["pc"] = endpoint
        calls.clear()
        response = await client.post(route, json=session)
        assert response.status == 200, await response.text()
        result = await response.json()
        assert result["mode"] == "lan_direct", result
        assert result["endpoint"] == endpoint
        assert calls == []
        async with client.session.ws_connect(result["endpoint"], params={**session, "token": result["token"]}) as stream:
            assert (await stream.receive_json(timeout=2))["type"] == "ready"
            assert (await stream.receive_json(timeout=2))["meta"]["frame_id"] == "frame-1"
            assert await stream.receive_bytes(timeout=2) == jpeg
        assert ("desktop_frame", session_id) in calls

        for invalid in (
            f"wss://127.0.0.1:invalid{lan.STREAM_PATH}",
            endpoint.replace(lan.STREAM_PATH, "/wrong-stream"),
            endpoint + "?token=preconfigured",
            endpoint + "#fragment",
        ):
            api.lan_direct_endpoints["pc"] = invalid
            response = await client.post(route, json=session)
            assert response.status == 200, await response.text()
            result = await response.json()
            assert result["mode"] == "relay"
            assert result["reason"] == "lan_direct_wss_unconfigured"
            assert "token" not in result and "endpoint" not in result


async def _read_head(reader):
    try:
        return await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return b""


class EndpointProbeTest(unittest.IsolatedAsyncioTestCase):
    """The advertised endpoint must terminate TLS and answer our frame entry."""

    async def asyncSetUp(self):
        self.servers = []
        self.probe = partial(
            lan.probe_direct_endpoint,
            readiness_key=b"fixture-readiness-key",
            ssl_context=client_context(),
        )

    async def asyncTearDown(self):
        for server in self.servers:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass

    async def _serve(self, handler, tls=False):
        ctx = None
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(CERT, KEY)
        server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=ctx)
        self.servers.append(server)
        port = server.sockets[0].getsockname()[1]
        return port

    def _table(self, port, target="pc"):
        return {target: "wss://127.0.0.1:%d%s" % (port, lan.STREAM_PATH)}

    async def test_a_bound_socket_that_never_speaks_tls_is_not_announced(self):
        async def handler(reader, writer):
            writer.close()

        port = await self._serve(handler)
        reason = await self.probe(self._table(port), "pc")
        self.assertEqual(reason, "lan_direct_target_unreachable")

    async def test_a_tls_listener_without_the_frame_entry_is_not_announced(self):
        async def handler(reader, writer):
            await _read_head(reader)
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()

        port = await self._serve(handler, tls=True)
        reason = await self.probe(self._table(port), "pc")
        self.assertEqual(reason, "lan_direct_target_unreachable")

    async def test_a_generic_tls_health_response_does_not_prove_the_stream_route(self):
        async def handler(reader, writer):
            await _read_head(reader)
            writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
            await writer.drain()
            writer.close()

        port = await self._serve(handler, tls=True)
        reason = await self.probe(self._table(port), "pc")
        self.assertEqual(reason, "lan_direct_target_unreachable")

    async def test_a_closed_port_falls_back_to_the_relay(self):
        port = 1  # nothing listens there
        reason = await self.probe(self._table(port), "pc")
        self.assertEqual(reason, "lan_direct_target_unreachable")

    async def test_an_unconfigured_target_is_left_to_the_resolution_reason(self):
        reason = await self.probe({}, "pc")
        self.assertEqual(reason, "")

    async def test_an_unreachable_endpoint_never_issues_a_token(self):
        policy = lan.LanDirectPolicy(enabled=True, secret=b"x" * 32)
        result = lan.negotiate(
            policy,
            session_id="sess-1",
            target="target-1",
            owner="kqs",
            peer="127.0.0.1",
            endpoints={"pc": "wss://192.168.1.90:9443" + lan.STREAM_PATH},
            target_id="pc",
            endpoint_unreachable="lan_direct_target_unreachable",
        )
        self.assertEqual(result["mode"], "relay")
        self.assertEqual(result["reason"], "lan_direct_target_unreachable")
        self.assertNotIn("token", result)
