from __future__ import annotations

import asyncio
import json
import socket as _sock
import threading
from types import SimpleNamespace

import aiohttp
import pytest
import uvicorn
from aiohttp import WSMsgType, web

from remote.api import server as remote_server
from remote.security import auth as remote_auth
from remote.security.shared_token import build_auth_headers


def _start_mock_local_hashi(reject_status: int | None = None):
    ready = threading.Event()
    holder = {}
    seen = []

    async def _run():
        app = web.Application()

        async def handle_media(request):
            seen.append({
                "call_id": request.match_info["call_id"],
                "query": request.query_string,
                "token": request.headers.get("X-Workbench-Token"),
            })
            if reject_status is not None:
                return web.json_response({"ok": False, "error_code": "rejected"}, status=reject_status)
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    await ws.send_bytes(b"HASHI:" + msg.data)
            return ws

        app.router.add_get("/api/v1/translate/calls/{call_id}/media", handle_media)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        stop = asyncio.Event()
        holder["port"] = port
        holder["loop"] = asyncio.get_running_loop()
        holder["stop"] = stop
        ready.set()
        await stop.wait()
        await runner.cleanup()

    thread = threading.Thread(target=lambda: asyncio.run(_run()), daemon=True)
    thread.start()
    assert ready.wait(timeout=5)
    return holder, seen, thread


def test_remote_translate_ws_media_auth_relay_and_status_propagation(tmp_path, monkeypatch):
    secret_token = "test-shared-remote-token-123456"
    (tmp_path / "secrets.json").write_text(
        json.dumps({"workbench_admin_token": "local-admin-secret"}), encoding="utf-8"
    )

    holder, seen, thread = _start_mock_local_hashi()
    try:
        app = remote_server.create_app(
            instance_info={"instance_id": "SPARK"},
            pairing_manager=SimpleNamespace(lan_mode=False),
            terminal_executor=object(),
            workbench_port=holder["port"],
            hashi_root=str(tmp_path),
        )
        remote_auth.set_shared_token(secret_token)

        async def _exercise():
            s = _sock.socket()
            s.bind(("127.0.0.1", 0))
            remote_port = s.getsockname()[1]
            s.close()
            config = uvicorn.Config(app, host="127.0.0.1", port=remote_port, log_level="error")
            srv = uvicorn.Server(config)
            srv_task = asyncio.create_task(srv.serve())
            try:
                for _ in range(100):
                    if srv.started:
                        break
                    await asyncio.sleep(0.02)
                assert srv.started
                target_path = "/workbench/v1/proxy/api/v1/translate/calls/call_42/media?agent_id=a1&session_id=s1"
                ws_url = f"ws://127.0.0.1:{remote_port}{target_path}"

                async with aiohttp.ClientSession() as http:
                    # 1. Unsigned request -> 401, never touches local HASHI
                    with pytest.raises(aiohttp.WSServerHandshakeError) as unauth_exc:
                        await http.ws_connect(ws_url)
                    assert unauth_exc.value.status == 401
                    assert seen == []

                    # 2. Properly signed HMAC request -> relays binary PCM + attaches local admin token
                    headers = build_auth_headers(
                        shared_token=secret_token,
                        method="GET",
                        path=target_path,
                        from_instance="WORKBENCH",
                        body_bytes=b"",
                    )
                    async with http.ws_connect(ws_url, headers=headers) as ws:
                        await ws.send_bytes(b"\x10\x20\x30\x40")
                        msg = await asyncio.wait_for(ws.receive(), timeout=5)
                        assert msg.type == WSMsgType.BINARY
                        assert msg.data == b"HASHI:\x10\x20\x30\x40"
                    assert len(seen) == 1
                    assert seen[0]["call_id"] == "call_42"
                    assert seen[0]["token"] == "local-admin-secret"
            finally:
                srv.should_exit = True
                await srv_task

        asyncio.run(_exercise())
    finally:
        holder["loop"].call_soon_threadsafe(holder["stop"].set)
        thread.join(timeout=5)


def test_remote_translate_ws_media_propagates_409_from_local_hashi(tmp_path, monkeypatch):
    secret_token = "test-shared-remote-token-654321"
    (tmp_path / "secrets.json").write_text(
        json.dumps({"workbench_admin_token": "local-admin-secret"}), encoding="utf-8"
    )

    holder, _seen, thread = _start_mock_local_hashi(reject_status=409)
    try:
        app = remote_server.create_app(
            instance_info={"instance_id": "SPARK"},
            pairing_manager=SimpleNamespace(lan_mode=False),
            terminal_executor=object(),
            workbench_port=holder["port"],
            hashi_root=str(tmp_path),
        )
        remote_auth.set_shared_token(secret_token)

        async def _exercise():
            s = _sock.socket()
            s.bind(("127.0.0.1", 0))
            remote_port = s.getsockname()[1]
            s.close()
            config = uvicorn.Config(app, host="127.0.0.1", port=remote_port, log_level="error")
            srv = uvicorn.Server(config)
            srv_task = asyncio.create_task(srv.serve())
            try:
                for _ in range(100):
                    if srv.started:
                        break
                    await asyncio.sleep(0.02)
                assert srv.started
                target_path = "/workbench/v1/proxy/api/v1/translate/calls/call_42/media?agent_id=a1"
                ws_url = f"ws://127.0.0.1:{remote_port}{target_path}"
                headers = build_auth_headers(
                    shared_token=secret_token,
                    method="GET",
                    path=target_path,
                    from_instance="WORKBENCH",
                    body_bytes=b"",
                )
                async with aiohttp.ClientSession() as http:
                    with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                        await http.ws_connect(ws_url, headers=headers)
                    assert exc_info.value.status == 409
            finally:
                srv.should_exit = True
                await srv_task

        asyncio.run(_exercise())
    finally:
        holder["loop"].call_soon_threadsafe(holder["stop"].set)
        thread.join(timeout=5)
