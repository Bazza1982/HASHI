from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.modules.setdefault("edge_tts", SimpleNamespace())

from orchestrator import runtime_session
from orchestrator.admin_local_testing import supported_commands
from orchestrator.browser_mode import (
    build_browser_task_prompt,
    get_browser_examples_text,
    get_browser_menu_text,
    get_browser_status_text,
)
from orchestrator.browser_readiness import BrowserReadiness
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime


class _FakeMessage:
    def __init__(self):
        self.replies: list[str] = []
        self.reply_kwargs: list[dict] = []

    async def reply_text(self, text: str, **kwargs):
        self.replies.append(text)
        self.reply_kwargs.append(kwargs)
        return SimpleNamespace(ok=True)


class _FakeUpdate:
    def __init__(self, user_id: int = 123, chat_id: int = 456):
        self.effective_user = SimpleNamespace(id=user_id)
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.message = _FakeMessage()


class _BrowserRuntime:
    def __init__(self):
        self.config = SimpleNamespace(active_backend="codex-cli")
        self.global_config = SimpleNamespace(secrets_path=None, instance_id="MSI")
        self.backend_manager = SimpleNamespace(
            secrets={"brave_api_key": "test-key"}, current_backend=SimpleNamespace(cmd_base="codex")
        )
        self.orchestrator = SimpleNamespace(
            refresh_capability_status=AsyncMock(return_value={"instance_id": "MSI", "capabilities": []})
        )
        self.secrets = self.backend_manager.secrets
        self.logger = SimpleNamespace(warning=lambda *args, **kwargs: None)
        self.enqueued: list[dict] = []

    def _is_authorized_user(self, user_id: int | None) -> bool:
        return user_id == 123

    async def _reply_text(self, update, text: str, **kwargs):
        return await update.message.reply_text(text, **kwargs)

    async def enqueue_request(self, chat_id, prompt, source, summary, **kwargs):
        self.enqueued.append(
            {
                "chat_id": chat_id,
                "prompt": prompt,
                "source": source,
                "summary": summary,
                **kwargs,
            }
        )

    async def cmd_browser(self, update, context):
        return await FlexibleAgentRuntime.cmd_browser(self, update, context)


class BrowserModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target, value in {
            "tools.browser.probe_standalone_headless": None,
            "orchestrator.browser_readiness._probe_command": (0, "--search   Enable live web search"),
            "tools.builtins.execute_web_search": "Search results for: Brave Search",
        }.items():
            fake = patch(target, new_callable=AsyncMock, return_value=value)
            self.addCleanup(fake.stop)
            mocked = fake.start()
            if target.endswith("execute_web_search"):
                self.brave = mocked
            elif target.endswith("probe_standalone_headless"):
                self.headless = mocked
            else:
                self.native = mocked

    def test_menu_and_examples_text(self):
        menu = get_browser_menu_text()
        self.assertIn("/browser &lt;1-4&gt; &lt;task&gt;", menu)
        self.assertIn("<b>BROWSER ROUTES</b>", menu)
        self.assertIn("🟡 <b>1 · HEADLESS</b> · not checked", menu)
        self.assertIn("🟡 <b>3 · SEARCH</b>", menu)
        self.assertIn("🟡 <b>4 · LOGGED-IN</b>", menu)
        self.assertIn("confirmed online", menu)
        self.assertIn("HASHI extension", menu)

        examples = get_browser_examples_text()
        self.assertIn("<b>BROWSER EXAMPLES</b>", examples)
        self.assertIn("/browser 3", examples)
        self.assertIn("<b>4 · Logged-in browser work</b>", examples)
        self.assertNotIn("/broswer", examples)

    def test_status_text_labels_backend_and_keys(self):
        text = get_browser_status_text(
            active_backend="codex-cli",
            readiness={
                "2": BrowserReadiness(True),
                "3": BrowserReadiness(True),
                "4": BrowserReadiness(False, "registration_missing"),
            },
        )
        self.assertIn("available", text)
        self.assertIn("🟢 <b>2 · NATIVE</b>", text)
        self.assertIn("🟢 <b>3 · SEARCH</b>", text)
        self.assertIn("🔴 <b>4 · LOGGED-IN</b>", text)
        self.assertIn("HASHI extension", text)

    def test_status_text_uses_yellow_for_unknowns(self):
        text = get_browser_status_text()
        self.assertIn("🟡 <b>1 · HEADLESS</b> · not checked", text)
        self.assertIn("🟡 <b>2 · NATIVE</b>", text)
        self.assertIn("🟡 <b>3 · SEARCH</b> · not checked", text)
        self.assertIn("🟡 <b>4 · LOGGED-IN</b> · not checked", text)

    def test_build_browser_task_prompt(self):
        prompt, source, summary = build_browser_task_prompt("4", "Open the logged-in library page")
        self.assertEqual(source, "browser:extension")
        self.assertIn("logged-in Windows browser", prompt)
        self.assertIn("Open the logged-in library page", prompt)
        self.assertIn("Browser task", summary)

    def test_invalid_route_or_missing_task_is_rejected(self):
        with self.assertRaises(ValueError):
            build_browser_task_prompt("5", "Do web research")
        with self.assertRaises(ValueError):
            build_browser_task_prompt("1", "")

    async def test_command_status_and_task_enqueue(self):
        runtime = _BrowserRuntime()
        update = _FakeUpdate()

        await runtime.cmd_browser(update, SimpleNamespace(args=["status"]))
        self.assertIn("<b>BROWSER ROUTES</b>", update.message.replies[-1])
        self.assertIn("🟢 <b>3 · SEARCH</b> · available", update.message.replies[-1])
        self.assertEqual(update.message.reply_kwargs[-1].get("parse_mode"), "HTML")

        await runtime.cmd_browser(
            update,
            SimpleNamespace(args=["3", "Find", "recent", "CSR", "sources"]),
        )
        self.assertIn("Running in /browser route 3", update.message.replies[-1])
        self.assertEqual(len(runtime.enqueued), 1)
        self.assertEqual(runtime.enqueued[0]["source"], "browser:brave")
        self.assertIn("Find recent CSR sources", runtime.enqueued[0]["prompt"])
        self.assertTrue(runtime.enqueued[0]["habit_learning_eligible"])

    async def test_configured_but_unavailable_routes_are_red_and_do_not_enqueue(self):
        runtime = _BrowserRuntime()
        update = _FakeUpdate()
        self.headless.side_effect = OSError("missing Chromium")
        self.native.return_value = (0, "CLI help without native search")
        self.brave.return_value = "Brave Search error: 401"

        await runtime.cmd_browser(update, SimpleNamespace(args=["status"]))
        for route in ("1", "2", "3"):
            self.assertIn(f"🔴 <b>{route} ·", update.message.replies[-1])
            await runtime.cmd_browser(update, SimpleNamespace(args=[route, "do the task"]))
            self.assertTrue(update.message.replies[-1].startswith("⚠️"))
            await runtime.cmd_browser(update, SimpleNamespace(args=["status"]))
        self.assertEqual(runtime.enqueued, [])

    async def test_native_search_flag_does_not_hide_missing_login(self):
        runtime = _BrowserRuntime()
        update = _FakeUpdate()
        self.native.side_effect = [(0, "--search"), (1, "Not logged in")]
        await runtime.cmd_browser(update, SimpleNamespace(args=["2", "Find", "news"]))
        self.assertIn("CLI", update.message.replies[-1])
        self.assertEqual(runtime.enqueued, [])
        self.native.assert_any_await("codex", "login", "status")

    async def test_extension_requires_a_live_same_instance_extension_registration(self):
        runtime = _BrowserRuntime()
        update = _FakeUpdate()
        chrome = {
            "capability_kind": "browser_control", "provider_id": "extension",
            "browser_id": "chrome", "browser_name": "Chrome",
            "expires_at": time.time() + 60, "supported_actions": ["get_text"],
        }
        live = runtime.orchestrator.refresh_capability_status
        bad = [
            {"instance_id": "other", "capabilities": [chrome]},
            {"instance_id": "MSI", "capabilities": [
                {**chrome, "expires_at": time.time() - 1},
                {**chrome, "provider_id": "embedded"},
                {**chrome, "instance_id": "other"},
                {**chrome, "supported_actions": ["screenshot"]},
                {key: value for key, value in chrome.items() if key != "expires_at"},
            ]},
        ]
        with patch("orchestrator.browser_readiness._warm_extension_worker",
                   new_callable=AsyncMock) as warm:
            for status in bad:
                live.return_value = status
                await runtime.cmd_browser(update, SimpleNamespace(args=["status"]))
                self.assertIn("🔴 <b>4 · LOGGED-IN</b>", update.message.replies[-1])
            warm.assert_not_awaited()
            live.side_effect = [bad[1], {"instance_id": "MSI", "capabilities": [chrome]}]
            warm.return_value = "worker_started"
            await runtime.cmd_browser(update, SimpleNamespace(args=["4", "Open", "my", "library"]))
            warm.assert_awaited_once_with("MSI")
            self.assertEqual([item["source"] for item in runtime.enqueued], ["browser:extension"])
            self.assertIn("Open my library", runtime.enqueued[0]["prompt"])

    async def test_extension_failed_recovery_reports_next_step_without_dispatch(self):
        runtime = _BrowserRuntime()
        update = _FakeUpdate()
        with patch("orchestrator.browser_readiness._warm_extension_worker",
                   new_callable=AsyncMock, return_value="recovery_unavailable") as warm:
            await runtime.cmd_browser(update, SimpleNamespace(args=["4", "Open", "my", "library"]))
        warm.assert_awaited_once_with("MSI")
        self.assertIn("Could not start a single matching Browser Worker", update.message.replies[-1])
        self.assertIn("try again", update.message.replies[-1])
        self.assertEqual(runtime.enqueued, [])

    async def test_runtime_enqueue_preserves_browser_habit_eligibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
            runtime.name = "browser-test"
            runtime.request_seq = 0
            runtime.session_id_dt = "test"
            runtime.workspace_dir = root / "workspace"
            runtime.global_config = SimpleNamespace(
                bridge_home=root,
                project_root=root,
                instance_id="HASHI1",
                authorized_id=123,
            )
            runtime.config = SimpleNamespace(active_backend="codex-cli")
            runtime.backend_manager = SimpleNamespace(
                _read_state_dict=lambda: {}, agent_mode="flex", privacy_level=0
            )
            runtime._execution_admissions = {}
            runtime.queue = asyncio.Queue()
            runtime.error_logger = SimpleNamespace(error=lambda *_args, **_kwargs: None)
            runtime.message_logger = SimpleNamespace(info=lambda *_args, **_kwargs: None)
            runtime.request_activity = SimpleNamespace(
                start=lambda *_args, **_kwargs: None
            )
            runtime_session.initialize_runtime_sessions(runtime)

            request_id = await runtime.enqueue_request(
                456,
                "Find recent CSR sources",
                "browser:brave",
                "Browser task",
                habit_learning_eligible=True,
            )

            item = runtime.queue.get_nowait()
            self.assertEqual(request_id, "req-browser-test-test-0001")
            self.assertTrue(item.habit_learning_eligible)
            self.assertEqual(item.session_id, runtime.default_session_id)
            run = runtime.session_store.get_run_by_request(
                request_id, agent_id=runtime.name
            )
            self.assertEqual(run["session_id"], item.session_id)
            self.assertEqual(run["state"], "queued")

    async def test_command_without_args_shows_menu(self):
        runtime = _BrowserRuntime()
        update = _FakeUpdate()
        await runtime.cmd_browser(update, SimpleNamespace(args=[]))
        self.assertIn("<b>BROWSER ROUTES</b>", update.message.replies[-1])
        self.assertIn("🟢 <b>3 · SEARCH</b> · available", update.message.replies[-1])
        self.assertEqual(update.message.reply_kwargs[-1].get("parse_mode"), "HTML")

    async def test_command_status_refreshes_secrets_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets_path = Path(tmp) / "secrets.json"
            secrets_path.write_text(json.dumps({"brave_api_key": "new-key"}), encoding="utf-8")
            runtime = _BrowserRuntime()
            runtime.global_config.secrets_path = secrets_path
            runtime.backend_manager.secrets = {}
            runtime.secrets = {}
            update = _FakeUpdate()

            await runtime.cmd_browser(update, SimpleNamespace(args=["status"]))

        self.assertIn("🟢 <b>3 · SEARCH</b> · available", update.message.replies[-1])
        self.assertEqual(runtime.backend_manager.secrets.get("brave_api_key"), "new-key")

    def test_supported_commands_include_browser(self):
        commands = supported_commands(_BrowserRuntime())
        self.assertIn("browser", commands)


if __name__ == "__main__":
    unittest.main()
