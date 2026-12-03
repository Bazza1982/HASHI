import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from adapters.registry import get_backend_class, registered_backend_engines
from adapters.shadow_inbox import ShadowInboxAdapter
from orchestrator.backend_preflight import BackendPreflight
from orchestrator.config import ConfigManager
from orchestrator.flexible_backend_registry import BACKEND_REGISTRY
from orchestrator.pcm import PCMValidationError
from orchestrator.runtime_pipeline import build_turn_prompt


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

    async def test_atomic_markdown_delivery_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "chloe-inbox"
            agent_cfg = SimpleNamespace(
                name="chloe",
                workspace_dir=Path(tmp) / "ws",
                extra={
                    "inbox_dir": str(inbox),
                    # Configured acks are ignored: delivery is silent.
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
            self.assertEqual(resp.text, "")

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

    async def test_default_delivery_writes_file_without_ack_bubble(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "chloe-inbox"
            agent_cfg = SimpleNamespace(
                name="chloe",
                workspace_dir=Path(tmp) / "ws",
                extra={"inbox_dir": str(inbox)},
            )
            adapter = ShadowInboxAdapter(agent_cfg, SimpleNamespace())
            self.assertTrue(await adapter.initialize())

            resp = await adapter.generate_response(
                "[hchat from boss] 在吗", request_id="req-silent-1"
            )

            # Silent hand-off: the inbox file is the receipt, the chat
            # stream must get no acknowledgement text at all.
            self.assertTrue(resp.is_success)
            self.assertEqual(resp.text, "")
            self.assertEqual(resp.stop_reason, "shadow_inbox_delivered")
            self.assertEqual(len(list(inbox.glob("message_*.md"))), 1)

    def test_pure_shadow_config_loads_without_agent_md_while_ai_agent_requires_pcm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "workspaces" / "chloe").mkdir(parents=True, exist_ok=True)
            (root / "secrets.json").write_text("{}", encoding="utf-8")

            shadow_cfg = {
                "global": {"workbench_port": 18800},
                "agents": [
                    {
                        "name": "chloe",
                        "type": "flex",
                        "workspace_dir": "workspaces/chloe",
                        "active_backend": "shadow",
                        "allowed_backends": [{"engine": "shadow", "model": "inbox-bridge"}],
                        "extra": {"inbox_dir": str(root / "inbox")},
                    }
                ],
            }
            cfg_path = root / "agents.json"
            cfg_path.write_text(json.dumps(shadow_cfg), encoding="utf-8")
            _, agents, _ = ConfigManager(cfg_path, root / "secrets.json", bridge_home=root).load()
            self.assertEqual(len(agents), 1)
            self.assertEqual(agents[0].active_backend, "shadow")
            self.assertFalse((root / "workspaces" / "chloe" / "agent.md").exists())

            (root / "workspaces" / "normal").mkdir(parents=True, exist_ok=True)
            normal_cfg = {
                "global": {"workbench_port": 18800},
                "agents": [
                    {
                        "name": "normal",
                        "type": "flex",
                        "workspace_dir": "workspaces/normal",
                        "active_backend": "claude-cli",
                        "allowed_backends": [{"engine": "claude-cli", "model": "sonnet"}],
                    }
                ],
            }
            cfg_path.write_text(json.dumps(normal_cfg), encoding="utf-8")
            with self.assertRaises(PCMValidationError):
                ConfigManager(cfg_path, root / "secrets.json", bridge_home=root).load()

    async def test_build_turn_prompt_delivers_raw_message_without_pcm_for_shadow(self):
        def _must_not_be_called(*_args, **_kwargs):
            raise AssertionError("Shadow relay must not invoke PCM or AI context assembly")

        runtime = SimpleNamespace(
            config=SimpleNamespace(active_backend="shadow"),
            _consume_session_primer=_must_not_be_called,
            context_assembler=SimpleNamespace(build_prompt_payload=_must_not_be_called),
        )
        item = SimpleNamespace(
            prompt="[hchat from hashiko_1] Ping raw relay",
            request_id="req-raw-001",
        )
        turn_prompt = await build_turn_prompt(runtime, item, is_bridge_request=False)
        self.assertEqual(turn_prompt.effective_prompt, item.prompt)
        self.assertEqual(turn_prompt.final_prompt, item.prompt)
        self.assertEqual(turn_prompt.extra_sections, [])
        self.assertFalse(turn_prompt.incremental)
        self.assertTrue(turn_prompt.prompt_audit.get("shadow_raw_relay"))


if __name__ == "__main__":
    unittest.main()
