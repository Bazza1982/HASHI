"""A Shadow Agent has no Worker, so ``runtime is None`` is its normal state.

``POST /api/admin/notify`` with a ``file`` payload used to answer 404
``agent runtime is unavailable`` whenever the recipient had no runtime, which
made direct file delivery fail exactly where it is the only channel. The branch
now publishes through the same stand-in runtime the text and audio branches use,
while an unknown Agent name still answers 404.
"""

from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from orchestrator import notify_attachments as na
from orchestrator.session_store import SessionStore

SHADOW = "shade"
OWNER = "owner:test"
BODY = b"shadow bytes"


def _api(root: Path, *, agents: list[dict], store: SessionStore | None) -> SimpleNamespace:
    return SimpleNamespace(
        _runtime_map=lambda: {},
        _load_agent_rows=lambda include_inactive=True: list(agents),
        global_config=SimpleNamespace(
            bridge_home=str(root), instance_id="MSI", owner_scope_id=OWNER
        ),
        session_store=store,
    )


def _payload(agent: str = SHADOW) -> dict:
    return {
        "agent": agent,
        "surface": "workbench",
        "text": "hello from the shadow",
        "file": {
            "filename": "report.txt",
            "media_type": "text/plain",
            "data_base64": base64.b64encode(BODY).decode("ascii"),
        },
    }


class ShadowNotifyFileTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SessionStore(
            self.root / "state" / "sessions.sqlite3", instance_id="MSI"
        )

    def _shadow_api(self) -> SimpleNamespace:
        return _api(
            self.root,
            agents=[{"name": SHADOW, "workspace_dir": "workspaces/shade"}],
            store=self.store,
        )

    async def test_a_shadow_agent_without_a_runtime_still_receives_the_file(self) -> None:
        response = await na.notify_attachment_response(
            self._shadow_api(), _payload(), SHADOW
        )

        self.assertEqual(response.status, 200, response.text)
        receipt = json.loads(response.text)
        self.assertTrue(receipt["ok"])
        self.assertTrue(receipt["delivered"])
        self.assertEqual(receipt["agent"], SHADOW)
        self.assertEqual(receipt["sha256"], hashlib.sha256(BODY).hexdigest())
        self.assertEqual(receipt["size_bytes"], len(BODY))

        # The delivery is real: the bytes are readable back out of the Session store.
        info = self.store.visible_agent_message_attachment(
            owner_id=OWNER,
            agent_id=SHADOW,
            message_id=receipt["message_id"],
            attachment_id=receipt["attachment_id"],
        )
        self.assertEqual(info["filename"], "report.txt")
        self.assertEqual(info["sha256"], hashlib.sha256(BODY).hexdigest())
        self.assertEqual(Path(info["local_ref"]).read_bytes(), BODY)

    async def test_an_unknown_agent_is_still_refused(self) -> None:
        response = await na.notify_attachment_response(
            self._shadow_api(), _payload("ghost"), "ghost"
        )

        self.assertEqual(response.status, 404)
        self.assertIn("agent not found", json.loads(response.text)["error"])


if __name__ == "__main__":  # pragma: no cover - unittest entry point
    unittest.main()
