import tempfile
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


class AdminNotifyCrossVersionReceiptKindTest(AioHTTPTestCase):
    """A pre-upgrade ordinary notice is not silently reused as a receipt.

    Notices stored before the category existed carry exactly the bytes of an
    old receipt, so no stored row can be exempted: a retry that only adds
    ``message_key`` has to conflict instead of answering 200 with a message
    whose kind stays empty.
    """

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

    def _notice_rows(self):
        owner = SessionStore.owner_id_for(self.global_config)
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

    async def test_an_ordinary_notice_written_before_the_upgrade_is_not_reused_as_a_receipt(self):
        headers = {"X-Admin-Token": "test-admin-secret"}
        text = "\u2705 MSI has restarted and is back online."
        first = await self.client.post(
            "/api/admin/notify",
            headers=headers,
            json={
                "agent": "agent7",
                "text": text,
                "content_format": "plain-text",
                "surface": "workbench",
                "workbench_only": True,
                "publication_id": "legacy-ordinary-1",
            },
        )
        self.assertEqual(first.status, 200, await first.text())
        rows = self._notice_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].get("text"), text)
        self.assertIsNone(rows[0].get("kind"))

        retry = await self.client.post(
            "/api/admin/notify",
            headers=headers,
            json={
                "agent": "agent7",
                "message_key": "api.restart.completed",
                "message_args": {"instance": "MSI"},
                "surface": "workbench",
                "workbench_only": True,
                "publication_id": "legacy-ordinary-1",
            },
        )
        self.assertEqual(retry.status, 409, await retry.text())
        rows = self._notice_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].get("text"), text)
        self.assertIsNone(rows[0].get("kind"))
