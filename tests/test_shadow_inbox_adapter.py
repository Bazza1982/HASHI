import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from adapters.registry import get_backend_class, registered_backend_engines
from adapters.shadow_inbox import ShadowInboxAdapter
from orchestrator.backend_preflight import BackendPreflight
from orchestrator.flexible_backend_registry import BACKEND_REGISTRY


class ShadowInboxAdapterTest(unittest.IsolatedAsyncioTestCase):
    def test_shadow_engine_registered_and_preflight_available(self):
        self.assertIn("shadow", registered_backend_engines())
        self.assertIn("shadow", BACKEND_REGISTRY)
        self.assertEqual(BACKEND_REGISTRY["shadow"]["privacy_levels"], [0, 1])
        self.assertIs(get_backend_class("shadow"), ShadowInboxAdapter)

        preflight = BackendPreflight()
        agent_cfg = SimpleNamespace(name="chloe", engine="shadow", extra={})
        global_cfg = SimpleNamespace(claude_cmd="claude", codex_cmd="codex", agy_cmd="agy", grok_cmd="grok", dsh_cmd="dsh")
        availability = preflight.check_backend_availability(global_cfg, [agent_cfg], {})
        self.assertTrue(availability["shadow"][0])

    async def test_atomic_markdown_delivery_and_custom_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "chloe-inbox"
            agent_cfg = SimpleNamespace(
                name="chloe",
                workspace_dir=Path(tmp) / "ws",
                extra={
                    "inbox_dir": str(inbox),
                    "ack_text": "收到啦，已写入 {filename}",
                },
            )
            adapter = ShadowInboxAdapter(agent_cfg, SimpleNamespace())
            self.assertTrue(await adapter.initialize())
            self.assertTrue(inbox.is_dir())

            resp = await adapter.generate_response(
                "[hchat from boss] 帮我看下 5176 端口状态",
                request_id="req/123:abc",
                request_content={"surface": "workbench"},
            )
            self.assertTrue(resp.is_success)
            self.assertEqual(resp.stop_reason, "shadow_inbox_delivered")
            self.assertIn("收到啦，已写入 message_", resp.text)

            files = list(inbox.glob("message_*.md"))
            self.assertEqual(len(files), 1)
            self.assertEqual(list(inbox.glob(".tmp_*")), [])
            content = files[0].read_text(encoding="utf-8")
            self.assertIn('agent: "chloe"', content)
            self.assertIn('request_id: "req/123:abc"', content)
            self.assertIn("帮我看下 5176 端口状态", content)
            self.assertIn('"surface": "workbench"', content)

            self.assertTrue(await adapter.handle_new_session())
            await adapter.shutdown()


if __name__ == "__main__":
    unittest.main()
