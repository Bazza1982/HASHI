import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from orchestrator.chat_transcript_projection import build_chat_projection
from orchestrator.session_store import SessionStore
from orchestrator.workbench_api import WorkbenchApiServer


class _FakeRuntime:
    def __init__(self, name, global_config, session_store):
        self.name = name
        self.global_config = global_config
        self.session_store = session_store

    def _primary_chat_id(self):
        return 123456


class AdminNotifySystemReceiptKindTest(AioHTTPTestCase):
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
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_post("/api/admin/notify", server.handle_admin_notify)
        return app

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmp.cleanup()

    def _notice_rows(self, session=None):
        owner = SessionStore.owner_id_for(self.global_config)
        if session is None:
            session = self.session_store.resolve_primary_session(
                owner_id=owner, agent_id="agent7", establish=True,
            )
        projection = build_chat_projection(
            self.session_store, session=session, owner_id=owner,
        )
        return [
            row for row in projection["messages"]
            if row.get("canonical") and row.get("channel") == "notification"
        ]

    async def test_remote_origin_receipt_is_labelled_and_a_relayed_answer_is_not(self):
        # Remote's _notify_restart_result sends message_key plus the Workbench
        # origin it was asked from; that reaches the handler's origin branch.
        owner = SessionStore.owner_id_for(self.global_config)
        primary = self.session_store.resolve_primary_session(
            owner_id=owner, agent_id="agent7", establish=True,
        )
        local = self.session_store.resolve_session(
            owner_id=owner, agent_id="agent7", surface="workbench",
            channel_key="workbench",
        )
        session = self.session_store.get_session(
            local["session_id"], owner_id=owner, agent_id="agent7",
        )
        origin = {
            "surface": "workbench",
            "owner_id": owner,
            "session_id": session["session_id"],
            "context_generation": session["context_generation"],
            "session_channel_key": "workbench",
            "chat_id": "workbench",
        }
        headers = {"X-Admin-Token": "test-admin-secret"}
        receipt = await self.client.post(
            "/api/admin/notify",
            headers=headers,
            json={
                "agent": "agent7",
                "message_key": "api.restart.completed",
                "message_args": {"instance": "MSI"},
                "origin": origin,
                "publication_id": "remote-reboot-receipt-1",
                "ui_locale": "en-US",
            },
        )
        self.assertEqual(receipt.status, 200, await receipt.text())
        answer = await self.client.post(
            "/api/admin/notify",
            headers=headers,
            json={
                "agent": "agent7",
                "text": "\u2705 Port 40729 is listening.",
                "content_format": "plain-text",
                "origin": origin,
                "publication_id": "remote-reboot-answer-1",
                "ui_locale": "en-US",
            },
        )
        self.assertEqual(answer.status, 200, await answer.text())

        notices = self._notice_rows(session=session)
        print(json.dumps([
            {key: row.get(key) for key in
             ("role", "kind", "channel", "content_format", "source", "text")}
            for row in notices
        ], ensure_ascii=False, indent=2))
        self.assertEqual(len(notices), 2, notices)
        receipt_row, answer_row = notices
        self.assertEqual(receipt_row.get("kind"), "system-receipt")
        self.assertEqual(receipt_row["channel"], "notification")
        self.assertEqual(receipt_row["source"], "frontend.runtime_notice")
        # The answer is the same shape as the receipt apart from text and the
        # publisher's category: the origin branch normalises both to the same
        # channel, source and format, so nothing else can separate them.
        self.assertIsNone(answer_row.get("kind"))
        self.assertEqual(answer_row["content_format"], receipt_row["content_format"])
        self.assertEqual(answer_row["channel"], receipt_row["channel"])
        self.assertEqual(answer_row["source"], receipt_row["source"])
        self.assertTrue(answer_row["text"].startswith("\u2705"))

    async def test_rendered_receipt_is_labelled_and_a_relayed_answer_is_not(self):
        headers = {"X-Admin-Token": "test-admin-secret"}
        receipt = await self.client.post(
            "/api/admin/notify",
            headers=headers,
            json={
                "agent": "agent7",
                "message_key": "api.restart.completed",
                "message_args": {"instance": "MSI"},
                "surface": "workbench",
                "workbench_only": True,
                "publication_id": "receipt-1",
            },
        )
        self.assertEqual(receipt.status, 200, await receipt.text())
        answer = await self.client.post(
            "/api/admin/notify",
            headers=headers,
            json={
                "agent": "agent7",
                "text": "\u2705 Port 40729 is listening.",
                "content_format": "plain-text",
                "surface": "workbench",
                "workbench_only": True,
                "publication_id": "answer-1",
            },
        )
        self.assertEqual(answer.status, 200, await answer.text())

        notices = self._notice_rows()
        print(json.dumps([
            {key: row.get(key) for key in
             ("role", "kind", "channel", "content_format", "source", "text")}
            for row in notices
        ], ensure_ascii=False, indent=2))
        self.assertEqual(len(notices), 2, notices)
        receipt_row, answer_row = notices
        # HASHI's own rendered receipt carries the publisher's category.
        self.assertEqual(receipt_row.get("kind"), "system-receipt")
        self.assertEqual(receipt_row["content_format"], "plain-text")
        # The relayed answer looks identical except for the text it carries.
        self.assertIsNone(answer_row.get("kind"))
        self.assertEqual(answer_row["content_format"], "plain-text")
        self.assertEqual(answer_row["source"], receipt_row["source"])
        self.assertEqual(answer_row["channel"], receipt_row["channel"])


if __name__ == "__main__":
    unittest.main()