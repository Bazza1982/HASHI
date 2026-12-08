import asyncio, base64, hashlib, os, ssl, unittest

from orchestrator import desktop_lan_direct as lan

HERE = os.path.dirname(os.path.abspath(__file__))
CERT = os.path.join(HERE, "fixtures", "lan_direct_test_cert.pem")
KEY = os.path.join(HERE, "fixtures", "lan_direct_test_key.pem")
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def client_context():
    ctx = ssl.create_default_context(cafile=CERT)
    return ctx


async def _read_head(reader):
    try:
        return await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return b""


class EndpointProbeTest(unittest.IsolatedAsyncioTestCase):
    """The advertised endpoint must terminate TLS and answer our frame entry."""

    async def asyncSetUp(self):
        self.servers = []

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
        reason = await lan.probe_direct_endpoint(
            self._table(port), "pc", ssl_context=client_context())
        self.assertEqual(reason, "lan_direct_target_unreachable")

    async def test_a_tls_listener_without_the_frame_entry_is_not_announced(self):
        async def handler(reader, writer):
            await _read_head(reader)
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()

        port = await self._serve(handler, tls=True)
        reason = await lan.probe_direct_endpoint(
            self._table(port), "pc", ssl_context=client_context())
        self.assertEqual(reason, "lan_direct_target_unreachable")

    async def test_a_tls_endpoint_that_upgrades_its_frame_entry_is_announced(self):
        async def handler(reader, writer):
            head = (await _read_head(reader)).decode("latin-1")
            key = ""
            for line in head.split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            digest = base64.b64encode(
                hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")
            writer.write((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                "Sec-WebSocket-Accept: " + digest + "\r\n\r\n").encode("ascii"))
            await writer.drain()
            writer.close()

        port = await self._serve(handler, tls=True)
        reason = await lan.probe_direct_endpoint(
            self._table(port), "pc", ssl_context=client_context())
        self.assertEqual(reason, "")

    async def test_a_closed_port_falls_back_to_the_relay(self):
        port = 1  # nothing listens there
        reason = await lan.probe_direct_endpoint(
            {"pc": "wss://127.0.0.1:%d%s" % (port, lan.STREAM_PATH)}, "pc",
            ssl_context=client_context())
        self.assertEqual(reason, "lan_direct_target_unreachable")

    async def test_an_unconfigured_target_is_left_to_the_resolution_reason(self):
        reason = await lan.probe_direct_endpoint({}, "pc")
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
