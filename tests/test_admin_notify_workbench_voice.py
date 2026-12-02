import base64
import io
import json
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
        self.global_config = SimpleNamespace(
            bridge_home=root,
            instance_id="MSI-TEST",
            owner_id="owner-test",
            workbench_port=0,
            admin_token="test-admin-secret",
        )
        self.session_store = SessionStore(root / "state" / "sessions.db")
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

    async def test_workbench_only_voice_and_text_delivery_skips_telegram_and_llm(self):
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
        self.assertEqual(body["agent"], "agent7")
        self.assertEqual(body["surface"], "workbench")
        self.assertTrue(body["workbench_only"])
        self.assertTrue(body["attachment_id"])
        self.assertEqual(self.runtime.telegram_calls, [])
        self.assertEqual(self.runtime.llm_calls, 0)

        # Idempotent replay with same publication_id must reuse the same message
        resp2 = await self.client.post(
            "/api/admin/notify",
            json=payload,
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp2.status, 200)
        body2 = await resp2.json()
        self.assertEqual(body2["message_id"], body["message_id"])

        # Verify persisted message has native voice_message media component & caption
        owner = SessionStore.owner_id_for(self.global_config)
        msg = self.session_store.get_message(
            body["message_id"], session_id=body["session_id"], owner_id=owner
        )
        content = msg["content"]
        self.assertEqual(content[0]["type"], "media")
        self.assertEqual(content[0]["semantic_role"], "voice_message")
        self.assertEqual(content[0]["presentation_role"], "voice")
        self.assertIn("姐妹双人播报", content[0]["caption"])

    async def test_workbench_only_text_notice_skips_telegram(self):
        resp = await self.client.post(
            "/api/admin/notify",
            json={
                "agent": "agent7",
                "text": "纯文字免推理投递测试",
                "workbench_only": True,
                "publication_id": "text-only-1",
            },
            headers={"X-Admin-Token": "test-admin-secret"},
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["surface"], "workbench")
        self.assertEqual(self.runtime.telegram_calls, [])

    async def test_invalid_audio_signature_and_unauth_rejected(self):
        resp_unauth = await self.client.post(
            "/api/admin/notify",
            json={"agent": "agent7", "text": "hi", "workbench_only": True},
        )
        self.assertEqual(resp_unauth.status, 403)

        resp_bad = await self.client.post(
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
        self.assertEqual(resp_bad.status, 400)


if __name__ == "__main__":
    unittest.main()
