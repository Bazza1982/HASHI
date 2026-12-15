import base64
import io
import json
import sqlite3
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from aiohttp.test_utils import AioHTTPTestCase

from orchestrator.session_store import SessionStore
from orchestrator.workbench_api import WorkbenchApiServer


def _minimal_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


class _FakeRuntime:
    def __init__(self, name: str, global_config, session_store: SessionStore):
        self.name = name
        self.global_config = global_config
        self.session_store = session_store
        self.telegram_calls: list[tuple[int, str]] = []
        self.llm_calls: int = 0

    async def _send_text(self, chat_id: int, text: str):
        self.telegram_calls.append((chat_id, text))

    def _primary_chat_id(self):
        return 123456


class AdminNotifyWorkbenchVoiceTest(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.db_path = root / "state" / "sessions.db"
        self.global_config = SimpleNamespace(
            bridge_home=root,
            instance_id="MSI-TEST",
            owner_id="owner-test",
            workbench_port=0,
            admin_token="test-admin-secret",
        )
        self.session_store = SessionStore(self.db_path)
        self.runtime = _FakeRuntime("agent7", self.global_config, self.session_store)

        server = WorkbenchApiServer.__new__(WorkbenchApiServer)
        server.global_config = self.global_config
        server.session_store = self.session_store
        server.orchestrator = None
        server._check_admin_auth = (
            lambda req: req.headers.get("X-Admin-Token") == "test-admin-secret"
        )
        server._runtime_map = lambda: {"agent7": self.runtime}

        from aiohttp import web

        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_post("/api/admin/notify", server.handle_admin_notify)
        return app

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmp.cleanup()

    def _persisted_route_and_outbox(self, delivery_event_id: str) -> tuple[dict, list[str]]:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT detail_json FROM run_events WHERE event_id = ?",
                (delivery_event_id,),
            ).fetchone()
            outbox_connectors = [
                r[0]
                for r in conn.execute(
                    "SELECT connector_id FROM connector_delivery_tasks WHERE event_id = ?",
                    (delivery_event_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
        detail = json.loads(row[0]) if row and row[0] else {}
        return detail.get("delivery_route") or {}, outbox_connectors

    async def test_workbench_only_voice_idempotency_and_omitted_publication_id(self):
        wav = _minimal_wav_bytes()
        payload = {
            "agent": "agent7",
            "text": "姐妹双人播报：\n1. 远程桌面 PR #206 已合并上线。",
            "workbench_only": True,
            "publication_id": "broadcast-20261202-1800",
            "audio": {
                "data_base64": base64.b64encode(wav).decode("ascii"),
                "media_type": "audio/wav",
                "filename": "sisters-1800.wav",
            },
        }
        resp = await self.client.post(
            "/api/admin/notify",
            json=payload,
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["surface"], "workbench")
        self.assertTrue(body["attachment_id"])
        self.assertEqual(self.runtime.telegram_calls, [])
        self.assertEqual(self.runtime.llm_calls, 0)

        # Persisted delivery route must target only workbench (no telegram/mirrors)
        route, connectors = self._persisted_route_and_outbox(body["delivery_event_id"])
        self.assertEqual((route.get("primary") or {}).get("surface"), "workbench")
        self.assertEqual(route.get("mirrors"), [])
        self.assertEqual(connectors, ["backend_api"])

        # Idempotent replay with same publication_id reuses the same message
        resp2 = await self.client.post(
            "/api/admin/notify",
            json=payload,
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp2.status, 200)
        self.assertEqual((await resp2.json())["message_id"], body["message_id"])

        # Omitting publication_id on audio notification succeeds via uuid4().hex
        no_pub = {k: v for k, v in payload.items() if k != "publication_id"}
        resp3 = await self.client.post(
            "/api/admin/notify",
            json=no_pub,
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp3.status, 200)
        body3 = await resp3.json()
        self.assertTrue(body3["publication_id"].startswith("admin-notify-"))
        self.assertNotEqual(body3["message_id"], body["message_id"])

        owner = SessionStore.owner_id_for(self.global_config)
        msg = self.session_store.get_message(
            body["message_id"], session_id=body["session_id"], owner_id=owner
        )
        content = msg["content"]
        self.assertEqual(content[0]["type"], "media")
        self.assertEqual(content[0]["semantic_role"], "voice_message")
        self.assertEqual(content[0]["presentation_role"], "voice")
        self.assertIn("姐妹双人播报", content[0]["caption"])

    async def test_workbench_only_text_omitted_pub_id_and_origin_handling(self):
        # 1. Text-only omitting publication_id succeeds and persists workbench-only route
        resp = await self.client.post(
            "/api/admin/notify",
            json={"agent": "agent7", "text": "纯文字免推理投递测试", "workbench_only": True},
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["publication_id"].startswith("admin-notify-"))
        route, connectors = self._persisted_route_and_outbox(body["delivery_event_id"])
        self.assertEqual((route.get("primary") or {}).get("surface"), "workbench")
        self.assertEqual(route.get("mirrors"), [])
        self.assertEqual(connectors, ["backend_api"])
        self.assertEqual(self.runtime.telegram_calls, [])

        # 2. Workbench-only text WITH valid workbench origin preserves session binding and skips Telegram
        owner = SessionStore.owner_id_for(self.global_config)
        sess = self.session_store.get_session(
            body["session_id"], owner_id=owner, agent_id="agent7"
        )
        resp_origin = await self.client.post(
            "/api/admin/notify",
            json={
                "agent": "agent7",
                "text": "带 origin 的纯文字通知",
                "workbench_only": True,
                "publication_id": "wb-origin-text-1",
                "origin": {
                    "surface": "workbench",
                    "owner_id": owner,
                    "session_id": sess["session_id"],
                    "context_generation": sess["context_generation"],
                    "session_channel_key": "workbench",
                },
            },
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp_origin.status, 200)
        body_origin = await resp_origin.json()
        self.assertEqual(body_origin["session_id"], sess["session_id"])
        route2, connectors2 = self._persisted_route_and_outbox(body_origin["delivery_event_id"])
        self.assertEqual((route2.get("primary") or {}).get("surface"), "workbench")
        self.assertEqual(route2.get("mirrors"), [])
        self.assertEqual(connectors2, ["backend_api"])
        self.assertEqual(self.runtime.telegram_calls, [])

        # 3. Conflicting telegram origin with workbench_only is rejected with 400
        resp_tg = await self.client.post(
            "/api/admin/notify",
            json={
                "agent": "agent7",
                "text": "冲突 origin",
                "workbench_only": True,
                "publication_id": "wb-origin-conflict-1",
                "origin": {
                    "surface": "telegram",
                    "chat_id": 123456,
                    "owner_id": owner,
                    "session_id": sess["session_id"],
                    "context_generation": sess["context_generation"],
                    "session_channel_key": "123456",
                },
            },
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp_tg.status, 400)

    def _stored_message_context(self, message_id: str, session_id: str) -> dict:
        owner = SessionStore.owner_id_for(self.global_config)
        msg = self.session_store.get_message(
            message_id, session_id=session_id, owner_id=owner
        )
        return msg["message_context"]

    async def _post_notify(self, payload: dict):
        return await self.client.post(
            "/api/admin/notify",
            json=payload,
            headers={"X-Admin-Token": "test-admin-secret"},
        )

    async def test_workbench_only_text_defaults_to_markdown(self):
        markdown_text = (
            "**已核对 MSI 三项服务**\n"
            "- `gateway` 正常\n"
            "- `simulmt` 正常\n"
            "- `gallery` 正常"
        )
        resp = await self._post_notify(
            {
                "agent": "agent7",
                "text": markdown_text,
                "workbench_only": True,
                "publication_id": "wb-markdown-default-1",
            }
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        context = self._stored_message_context(body["message_id"], body["session_id"])
        self.assertEqual(context["content_format"], "markdown")
        blocks = context["frontend_presentation"]["content_blocks"]
        self.assertEqual(blocks[0]["format"], "markdown")
        self.assertEqual(blocks[0]["text"], markdown_text)

    async def test_workbench_only_text_can_opt_back_into_plain_text(self):
        plain_text = "**原文保留**\n- 这一段要按纯文本显示"
        resp = await self._post_notify(
            {
                "agent": "agent7",
                "text": plain_text,
                "workbench_only": True,
                "publication_id": "wb-plain-explicit-1",
                "content_format": "plain-text",
            }
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        context = self._stored_message_context(body["message_id"], body["session_id"])
        self.assertEqual(context["content_format"], "plain-text")
        blocks = context["frontend_presentation"]["content_blocks"]
        self.assertEqual(blocks[0]["format"], "plain")
        self.assertEqual(blocks[0]["text"], plain_text)

    async def test_restart_message_in_workbench_includes_elapsed_time_and_failed_ids(self):
        from unittest.mock import patch

        with patch("orchestrator.workbench_api.preferred_locale", return_value="zh-CN"):
            resp = await self._post_notify({
                "agent": "agent7", "workbench_only": True,
                "publication_id": "wb-restart-agent-failures",
                "message_key": "api.restart.completed_degraded",
                "message_args": {
                    "instance": "DEMO", "duration_ms": 73250.0,
                    "ready": "5", "total": "6", "failed": "agent2",
                },
            })
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        ctx = self._stored_message_context(body["message_id"], body["session_id"])
        self.assertEqual(ctx["content_format"], "plain-text")
        self.assertEqual(ctx["frontend_presentation"]["content_blocks"][0]["text"], (
            "✅ DEMO 重启成功，耗时 1 分 13 秒，5/6 位智能体在线。\n\n"
            "⚠️ 以下智能体启动失败，需要关注：agent2"
        ))

    async def test_system_notice_stays_plain_text_even_when_markdown_requested(self):
        resp = await self._post_notify(
            {
                "agent": "agent7",
                "message_key": "api.restart.completed",
                "message_args": {"instance": "HASHI"},
                "workbench_only": True,
                "publication_id": "wb-restart-receipt-1",
                "content_format": "markdown",
            }
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        context = self._stored_message_context(body["message_id"], body["session_id"])
        self.assertEqual(context["content_format"], "plain-text")
        blocks = context["frontend_presentation"]["content_blocks"]
        self.assertEqual(blocks[0]["format"], "plain")

    async def test_retry_without_content_format_keeps_legacy_plain_text_notice(self):
        from orchestrator.frontend_projection import build_frontend_presentation_context

        text = "**旧版发布器写入的纯文本回执**\n- 升级前就已经发布"
        pub = "wb-legacy-plain-1"
        owner = SessionStore.owner_id_for(self.global_config)
        session = self.session_store.resolve_primary_session(
            owner_id=owner, agent_id="agent7", establish=True
        )
        seeded = self.session_store.append_presentation_message(
            session_id=session["session_id"],
            owner_id=owner,
            agent_id="agent7",
            role="assistant",
            text=text,
            source="frontend.runtime_notice",
            idempotency_key=f"workbench:workbench:publication:{pub}",
            content_format="plain-text",
            presentation_channel="notification",
            history_eligible=False,
            message_context=build_frontend_presentation_context(
                text=text,
                content_format="plain-text",
                presentation_channel="notification",
                message_context=None,
            ),
            outbox=True,
            delivery_route={},
        )
        seeded_context = self._stored_message_context(
            seeded["message_id"], seeded["session_id"]
        )
        self.assertEqual(seeded_context["content_format"], "plain-text")

        # A pre-upgrade publisher never sent content_format: its retry must
        # replay the stored row instead of conflicting on the new default.
        resp = await self._post_notify(
            {
                "agent": "agent7",
                "text": text,
                "workbench_only": True,
                "publication_id": pub,
            }
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["message_id"], seeded["message_id"])
        self.assertEqual(body["delivery_event_id"], seeded["delivery_event_id"])
        replayed = self._stored_message_context(body["message_id"], body["session_id"])
        self.assertEqual(replayed["content_format"], "plain-text")
        self.assertEqual(
            replayed["frontend_presentation"]["content_blocks"][0]["format"], "plain"
        )

        # An explicit format change or changed body still conflicts.
        resp_flip = await self._post_notify(
            {
                "agent": "agent7",
                "text": text,
                "workbench_only": True,
                "publication_id": pub,
                "content_format": "markdown",
            }
        )
        self.assertEqual(resp_flip.status, 409)
        resp_body = await self._post_notify(
            {
                "agent": "agent7",
                "text": text + "（改过正文）",
                "workbench_only": True,
                "publication_id": pub,
            }
        )
        self.assertEqual(resp_body.status, 409)

    async def test_explicit_null_content_format_is_rejected_before_publish(self):
        for index, raw_format in enumerate((None, 123)):
            text = f"显式非法格式不该被发布 {index}"
            resp = await self._post_notify(
                {
                    "agent": "agent7",
                    "text": text,
                    "workbench_only": True,
                    "publication_id": f"wb-bad-format-{index}",
                    "content_format": raw_format,
                }
            )
            self.assertEqual(resp.status, 400)
            body = await resp.json()
            self.assertIn("content_format", body["error"])
            conn = sqlite3.connect(self.db_path)
            try:
                count = conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE text = ?", (text,)
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(count, 0)

    async def test_invalid_content_format_is_rejected(self):
        resp = await self._post_notify(
            {
                "agent": "agent7",
                "text": "hi",
                "workbench_only": True,
                "publication_id": "wb-bad-format-1",
                "content_format": "html",
            }
        )
        self.assertEqual(resp.status, 400)
        body = await resp.json()
        self.assertFalse(body["ok"])
        self.assertIn("content_format", body["error"])
        self.assertEqual(self.runtime.telegram_calls, [])

    def _stored_message_text(self, message_id: str, session_id: str) -> str:
        owner = SessionStore.owner_id_for(self.global_config)
        msg = self.session_store.get_message(
            message_id, session_id=session_id, owner_id=owner
        )
        for block in msg["content"]:
            text = block.get("text")
            if isinstance(text, str) and text:
                return text
        self.fail("stored message has no text block")

    async def test_system_receipt_does_not_adopt_stored_markdown_format(self):
        # Learn the exact text a restart receipt renders to.
        probe = await self._post_notify(
            {
                "agent": "agent7",
                "message_key": "api.restart.completed",
                "message_args": {"instance": "HASHI"},
                "workbench_only": True,
                "publication_id": "wb-receipt-probe-1",
            }
        )
        self.assertEqual(probe.status, 200)
        probe_body = await probe.json()
        receipt_text = self._stored_message_text(
            probe_body["message_id"], probe_body["session_id"]
        )
        self.assertTrue(receipt_text)
        probe_context = self._stored_message_context(
            probe_body["message_id"], probe_body["session_id"]
        )
        self.assertEqual(probe_context["content_format"], "plain-text")

        # An ordinary Workbench notice already owns this publication id with
        # byte-identical text, and was stored as Markdown.
        shared_pub = "wb-receipt-vs-markdown-1"
        published = await self._post_notify(
            {
                "agent": "agent7",
                "text": receipt_text,
                "workbench_only": True,
                "publication_id": shared_pub,
            }
        )
        self.assertEqual(published.status, 200)
        published_body = await published.json()
        published_context = self._stored_message_context(
            published_body["message_id"], published_body["session_id"]
        )
        self.assertEqual(published_context["content_format"], "markdown")

        # A system receipt that omits content_format must stay plain text: the
        # stored Markdown row is a real format conflict, never a replay.
        conflict = await self._post_notify(
            {
                "agent": "agent7",
                "message_key": "api.restart.completed",
                "message_args": {"instance": "HASHI"},
                "workbench_only": True,
                "publication_id": shared_pub,
            }
        )
        self.assertEqual(conflict.status, 409)
        self.assertFalse((await conflict.json())["ok"])

        # Identical plain-text system receipts still retry safely.
        retry_payload = {
            "agent": "agent7",
            "message_key": "api.restart.completed",
            "message_args": {"instance": "HASHI"},
            "workbench_only": True,
            "publication_id": "wb-receipt-retry-1",
        }
        first = await self._post_notify(retry_payload)
        self.assertEqual(first.status, 200)
        first_body = await first.json()
        again = await self._post_notify(retry_payload)
        self.assertEqual(again.status, 200)
        again_body = await again.json()
        self.assertEqual(again_body["message_id"], first_body["message_id"])
        again_context = self._stored_message_context(
            again_body["message_id"], again_body["session_id"]
        )
        self.assertEqual(again_context["content_format"], "plain-text")
        self.assertEqual(
            again_context["frontend_presentation"]["content_blocks"][0]["format"],
            "plain",
        )

    async def test_invalid_audio_metadata_and_unauth_rejected_without_500(self):
        resp_unauth = await self.client.post(
            "/api/admin/notify",
            json={"agent": "agent7", "text": "hi", "workbench_only": True},
        )
        self.assertEqual(resp_unauth.status, 403)

        # Bad signature -> 400
        resp_bad_sig = await self.client.post(
            "/api/admin/notify",
            json={
                "agent": "agent7",
                "text": "bad audio",
                "workbench_only": True,
                "audio": {
                    "data_base64": base64.b64encode(b"not-a-wav").decode("ascii"),
                    "media_type": "audio/wav",
                    "filename": "fake.wav",
                },
            },
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp_bad_sig.status, 400)

        # Format / MIME mismatch -> 400 (never 500)
        resp_mismatch = await self.client.post(
            "/api/admin/notify",
            json={
                "agent": "agent7",
                "text": "mismatch",
                "workbench_only": True,
                "audio": {
                    "data_base64": base64.b64encode(_minimal_wav_bytes()).decode("ascii"),
                    "media_type": "audio/mpeg",
                    "format": "wav",
                    "filename": "mismatch.mp3",
                },
            },
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp_mismatch.status, 400)


if __name__ == "__main__":
    unittest.main()
# HASHI-Fingerprint: hfp_a81ac7b59a4647558d73decd51d9e98d
