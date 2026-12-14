from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from orchestrator.frontend_live_voice.manager import LiveVoiceManager
from orchestrator.frontend_live_voice.protocol import LiveVoiceError
from orchestrator.frontend_live_voice.routes import register_live_voice_routes
from orchestrator.frontend_live_voice.simulmt_provider import SimulMTProvider
from orchestrator.session_store import SessionStore
from orchestrator.translate_manager import TranslateManager


def _seed_call(
    tmp_path,
    *,
    owner_id: str = "owner-a",
    entrypoint: str = "translate",
    provider: str = "hy-simulmt",
    phase: str = "active",
    upstream_events_url: str = "ws://127.0.0.1:9999/v1/live/sessions/prov-1/attach",
    upstream_headers: dict[str, str] | None = None,
):
    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI6")
    session = store.create_session(owner_id=owner_id, agent_id="test-agent", title="Translate")
    translator = TranslateManager(tmp_path / "agent")
    resolved = translator.resolve_live_session()
    adapter = SimulMTProvider(directory=object(), node_id="test-node", service_id="simulmt")
    adapter.bindings["prov-1"] = (
        upstream_events_url,
        dict(upstream_headers or {"Authorization": "Bearer upstream-secret"}),
        time.monotonic(),
    )
    manager = LiveVoiceManager(
        store,
        SimpleNamespace(instance_id="HASHI6", instance_generation="1", live_voice_v1=True),
        provider_registry={"hy-simulmt": adapter},
    )
    call_id = "call_ws_media_1"
    phone_public = dict(resolved["public"])
    phone_public["entrypoint"] = entrypoint
    phone_public["mode"] = "interpretation" if entrypoint == "translate" else "conversation"
    phone_cfg = {
        "provider": provider,
        "model": resolved["model"],
        "voice": "default",
        "public": phone_public,
        "selection": resolved["selection"],
    }
    with store._lock, store._connection() as conn:
        conn.execute(
            """
            INSERT INTO live_calls (
                call_id, owner_id, session_id, agent_id, instance_id,
                instance_generation, context_generation, call_epoch,
                provider_session_id, phase, controller_lease, lease_expiry,
                started_at, max_ends_at, phone_config_json
            ) VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?, ?, 'test-lease', ?, ?, ?, ?)
            """,
            (
                call_id,
                owner_id,
                session["session_id"],
                "test-agent",
                "HASHI6",
                "1",
                "prov-1",
                phase,
                "2099-01-01T00:00:00Z",
                "2026-12-14T00:00:00Z",
                "2099-01-01T00:00:00Z",
                json.dumps(phone_cfg),
            ),
        )
        conn.commit()
    scope_qs = (
        f"instance_id=HASHI6&instance_generation=1&agent_id=test-agent"
        f"&session_id={session['session_id']}&context_generation=1"
    )
    return manager, call_id, scope_qs


def _build_app(manager: LiveVoiceManager, *, auth_owner: str | None = "owner-a"):
    async def authorize(request, operation, payload):
        if auth_owner is None:
            raise LiveVoiceError("live_not_authenticated", 401)
        return {"owner_id": auth_owner}

    app = web.Application()
    register_live_voice_routes(app, manager, authorize, qualified=True)
    register_live_voice_routes(
        app,
        manager,
        authorize,
        qualified=True,
        root="/api/v1/translate",
        entrypoint="translate",
    )
    return app


def test_translate_ws_media_fail_closed_auth_scope_and_entrypoint(tmp_path):
    async def scenario():
        # 1. Unauthenticated -> 401 JSON, no upgrade
        manager, call_id, scope_qs = _seed_call(tmp_path / "unauth")
        async with TestClient(TestServer(_build_app(manager, auth_owner=None))) as client:
            resp = await client.get(f"/api/v1/translate/calls/{call_id}/media?{scope_qs}")
            assert resp.status == 401
            assert (await resp.json())["error_code"] == "live_not_authenticated"

        # 2. Unknown call_id -> 404; cross-owner -> 404 (no existence leak); phone entrypoint route -> 404
        manager2, call_id2, scope_qs2 = _seed_call(tmp_path / "scope", owner_id="owner-a")
        async with TestClient(TestServer(_build_app(manager2, auth_owner="owner-b"))) as client:
            resp = await client.get(f"/api/v1/translate/calls/{call_id2}/media?{scope_qs2}")
            assert resp.status == 404
            assert (await resp.json())["error_code"] == "live_not_found"

            resp_missing = await client.get(f"/api/v1/translate/calls/call_missing/media?{scope_qs2}")
            assert resp_missing.status == 404
            assert (await resp_missing.json())["error_code"] == "live_not_found"

            resp_phone_route = await client.get(f"/api/v1/live-voice/calls/{call_id2}/media?{scope_qs2}")
            assert resp_phone_route.status == 404

        # 3. Phone call accessed via translate media route -> 409 live_entrypoint_conflict
        manager3, call_id3, scope_qs3 = _seed_call(tmp_path / "phone_call", entrypoint="phone")
        async with TestClient(TestServer(_build_app(manager3, auth_owner="owner-a"))) as client:
            resp = await client.get(f"/api/v1/translate/calls/{call_id3}/media?{scope_qs3}")
            assert resp.status == 409
            assert (await resp.json())["error_code"] == "live_entrypoint_conflict"

        # 4. Ended call -> 409 live_call_ended
        manager4, call_id4, scope_qs4 = _seed_call(tmp_path / "ended", phase="ended")
        async with TestClient(TestServer(_build_app(manager4, auth_owner="owner-a"))) as client:
            resp = await client.get(f"/api/v1/translate/calls/{call_id4}/media?{scope_qs4}")
            assert resp.status == 409
            assert (await resp.json())["error_code"] == "live_call_ended"

    asyncio.run(scenario())


def test_translate_ws_media_upstream_409_and_404_rejected_before_upgrade(tmp_path):
    async def scenario():
        for upstream_status in (409, 404):
            upstream_app = web.Application()

            async def reject_media(request):
                return web.json_response({"error": "rejected"}, status=upstream_status)

            upstream_app.router.add_get("/v1/live/sessions/{session_id}/media", reject_media)
            async with TestServer(upstream_app) as upstream_server:
                events_url = str(upstream_server.make_url("/v1/live/sessions/prov-1/attach")).replace(
                    "http://", "ws://"
                )
                manager, call_id, scope_qs = _seed_call(
                    tmp_path / f"up_{upstream_status}",
                    upstream_events_url=events_url,
                )
                async with TestClient(TestServer(_build_app(manager))) as client:
                    with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                        await client.ws_connect(
                            f"/api/v1/translate/calls/{call_id}/media?{scope_qs}"
                        )
                    assert exc_info.value.status == upstream_status

    asyncio.run(scenario())


def test_translate_ws_media_bidirectional_binary_relay_and_clean_teardown(tmp_path):
    async def scenario():
        received_on_upstream: list[bytes] = []
        seen_auth_headers: list[str | None] = []
        upstream_closed = asyncio.Event()

        upstream_app = web.Application()

        async def handle_media(request):
            seen_auth_headers.append(request.headers.get("Authorization"))
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            try:
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY:
                        received_on_upstream.append(msg.data)
                        await ws.send_bytes(b"TTS:" + msg.data)
            finally:
                upstream_closed.set()
            return ws

        upstream_app.router.add_get("/v1/live/sessions/{session_id}/media", handle_media)
        async with TestServer(upstream_app) as upstream_server:
            events_url = str(upstream_server.make_url("/v1/live/sessions/prov-1/attach")).replace(
                "http://", "ws://"
            )
            manager, call_id, scope_qs = _seed_call(
                tmp_path / "relay",
                upstream_events_url=events_url,
                upstream_headers={"Authorization": "Bearer secret-compute-token"},
            )
            async with TestClient(TestServer(_build_app(manager))) as client:
                pcm_in = b"\x01\x02" * 320
                ws = await client.ws_connect(f"/api/v1/translate/calls/{call_id}/media?{scope_qs}")
                await ws.send_bytes(pcm_in)
                reply = await asyncio.wait_for(ws.receive(), timeout=5)
                assert reply.type == WSMsgType.BINARY
                assert reply.data == b"TTS:" + pcm_in
                assert received_on_upstream == [pcm_in]
                assert seen_auth_headers == ["Bearer secret-compute-token"]

                # Closing client cleanly closes upstream and leaves no leaked proxy tasks.
                await ws.close()
                await asyncio.wait_for(upstream_closed.wait(), timeout=5)

        leaked = [
            t for t in asyncio.all_tasks()
            if not t.done() and t.get_name().startswith("hashi-translate-media-")
        ]
        assert leaked == []

    asyncio.run(scenario())


def test_translate_ws_media_upstream_close_propagates_to_client(tmp_path):
    async def scenario():
        upstream_app = web.Application()

        async def handle_media(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_bytes(b"hello-pcm")
            await ws.close(code=1000, message=b"done")
            return ws

        upstream_app.router.add_get("/v1/live/sessions/{session_id}/media", handle_media)
        async with TestServer(upstream_app) as upstream_server:
            events_url = str(upstream_server.make_url("/v1/live/sessions/prov-1/attach")).replace(
                "http://", "ws://"
            )
            manager, call_id, scope_qs = _seed_call(
                tmp_path / "up_close",
                upstream_events_url=events_url,
            )
            async with TestClient(TestServer(_build_app(manager))) as client:
                ws = await client.ws_connect(f"/api/v1/translate/calls/{call_id}/media?{scope_qs}")
                first = await asyncio.wait_for(ws.receive(), timeout=5)
                assert first.type == WSMsgType.BINARY
                assert first.data == b"hello-pcm"
                second = await asyncio.wait_for(ws.receive(), timeout=5)
                assert second.type in {WSMsgType.CLOSE, WSMsgType.CLOSED}

        leaked = [
            t for t in asyncio.all_tasks()
            if not t.done() and t.get_name().startswith("hashi-translate-media-")
        ]
        assert leaked == []

    asyncio.run(scenario())


def test_translate_ws_media_plain_http_and_head_never_touch_upstream(tmp_path):
    async def scenario():
        upstream_hits = 0
        upstream_app = web.Application()

        async def handle_media(request):
            nonlocal upstream_hits
            upstream_hits += 1
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            return ws

        upstream_app.router.add_get("/v1/live/sessions/{session_id}/media", handle_media)
        async with TestServer(upstream_app) as upstream_server:
            events_url = str(upstream_server.make_url("/v1/live/sessions/prov-1/attach")).replace(
                "http://", "ws://"
            )
            manager, call_id, scope_qs = _seed_call(
                tmp_path / "plain_http",
                upstream_events_url=events_url,
            )
            async with TestClient(TestServer(_build_app(manager))) as client:
                resp_get = await client.get(f"/api/v1/translate/calls/{call_id}/media?{scope_qs}")
                assert resp_get.status == 400
                assert (await resp_get.json())["error_code"] == "live_websocket_required"

                resp_head = await client.head(f"/api/v1/translate/calls/{call_id}/media?{scope_qs}")
                assert resp_head.status == 405

        assert upstream_hits == 0

    asyncio.run(scenario())
