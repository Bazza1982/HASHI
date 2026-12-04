"""The shipped heartbeat helper, and a real watcher adopting it end to end."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from adapters.shadow_inbox import ShadowInboxAdapter
from tools.shadow_inbox_presence import (
    DEFAULT_TTL_SECONDS,
    PRESENCE_FILENAME,
    Heartbeat,
    clear_presence,
    write_presence,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
# The venv python.exe is a trampoline that spawns the real interpreter as a
# child, so a watcher started through it would publish a pid that is not
# Popen.pid. The helper is stdlib-only, so run it on the base interpreter.
INTERPRETER = getattr(sys, "_base_executable", sys.executable)

# The canonical short-lived watcher ships with HASHI (docs/SHADOW_INBOX.md
# section 2.2). These tests run that file rather than a copy of it: a retyped
# example is exactly how the wait loop once lost its heartbeat refresh.
WATCHER = REPO_ROOT / "tools" / "shadow_inbox_watcher.py"


def _archive(inbox: Path) -> None:
    """Do what the agent does after handling a message (§3)."""
    processed = inbox / "processed"
    processed.mkdir(exist_ok=True)
    for path in sorted(inbox.glob("message_*.md")):
        os.replace(path, processed / path.name)

def _read_presence(inbox: Path) -> dict:
    return json.loads((inbox / PRESENCE_FILENAME).read_text(encoding="utf-8"))


def _parsed(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


class ShadowPresenceHelperTest(unittest.TestCase):
    """The helper writes exactly what the adapter documents (§2.1)."""

    def test_write_presence_publishes_the_documented_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"

            path = write_presence(inbox, "listening")

            self.assertEqual(path, inbox / PRESENCE_FILENAME)
            data = _read_presence(inbox)
            self.assertEqual(data["state"], "listening")
            self.assertEqual(data["pid"], os.getpid())
            self.assertEqual(data["ttl_seconds"], DEFAULT_TTL_SECONDS["listening"])
            age = datetime.now(timezone.utc) - _parsed(data["updated_at"])
            self.assertLess(abs(age.total_seconds()), 30)
            # Atomic write: no staging file survives, and no BOM is prepended.
            self.assertEqual(list(inbox.glob(".presence.json.tmp*")), [])
            self.assertFalse(path.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_processing_is_a_hand_off_state_with_a_longer_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"

            write_presence(inbox, "processing")

            data = _read_presence(inbox)
            self.assertEqual(data["state"], "processing")
            self.assertNotIn("pid", data)
            self.assertEqual(data["ttl_seconds"], DEFAULT_TTL_SECONDS["processing"])

    def test_out_of_range_ttl_falls_back_to_the_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"

            write_presence(inbox, "listening", ttl_seconds=0)
            self.assertEqual(_read_presence(inbox)["ttl_seconds"], 45.0)

            write_presence(inbox, "listening", ttl_seconds=99999)
            self.assertEqual(_read_presence(inbox)["ttl_seconds"], 45.0)

            write_presence(inbox, "listening", ttl_seconds=20)
            self.assertEqual(_read_presence(inbox)["ttl_seconds"], 20.0)

    def test_unsupported_state_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                write_presence(Path(tmp) / "inbox", "away")

    def test_clear_presence_reports_whether_it_removed_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            write_presence(inbox, "listening")

            self.assertTrue(clear_presence(inbox))
            self.assertFalse((inbox / PRESENCE_FILENAME).exists())
            self.assertFalse(clear_presence(inbox))

    def test_cli_writes_and_clears_without_importing_hashi(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            module = REPO_ROOT / "tools" / "shadow_inbox_presence.py"

            written = subprocess.run(
                [INTERPRETER, "-B", str(module), "--inbox", str(inbox), "--state", "processing"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(written.returncode, 0, written.stderr)
            self.assertEqual(_read_presence(inbox)["state"], "processing")

            cleared = subprocess.run(
                [INTERPRETER, "-B", str(module), "--inbox", str(inbox), "--clear"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(cleared.returncode, 0, cleared.stderr)
            self.assertEqual(cleared.stdout.strip(), "cleared")
            self.assertFalse((inbox / PRESENCE_FILENAME).exists())

    def test_cli_refuses_to_name_a_pid_that_dies_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            module = REPO_ROOT / "tools" / "shadow_inbox_presence.py"

            result = subprocess.run(
                [INTERPRETER, "-B", str(module), "--inbox", str(inbox), "--state", "listening"],
                capture_output=True,
                text=True,
                timeout=120,
            )

            # A shelled-out heartbeat exits at once: its own pid would tell HASHI
            # a listener is live milliseconds after it is gone.
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--pid is required", result.stderr)
            self.assertFalse((inbox / PRESENCE_FILENAME).exists())

    def test_cli_names_the_watcher_pid_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            module = REPO_ROOT / "tools" / "shadow_inbox_presence.py"

            result = subprocess.run(
                [
                    INTERPRETER,
                    "-B",
                    str(module),
                    "--inbox",
                    str(inbox),
                    "--state",
                    "listening",
                    "--pid",
                    str(os.getpid()),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_read_presence(inbox)["pid"], os.getpid())

    def test_the_upgrade_doc_uses_the_shipped_reference_watcher(self):
        doc = (REPO_ROOT / "docs" / "SHADOW_INBOX.md").read_text(encoding="utf-8")

        # §2.2 must name the watcher these tests actually run.
        self.assertTrue(
            "tools/shadow_inbox_watcher.py" in doc,
            "§2.2 no longer points at the shipped reference watcher",
        )
        # §2.1 must not contradict the hand-off rule: a fresh "processing"
        # accepts delivery, so a blanket "non-listening means offline" is wrong.
        self.assertTrue(
            "non-`listening`" not in doc,
            "§2.1 still calls a non-listening state offline",
        )
        # The adoption pattern must show the timed republish: publishing once
        # before the loop expires and refuses a watcher that is still waiting.
        self.assertTrue(
            "published_at >= REFRESH_SECONDS" in doc,
            "§2.2 shows a wait loop that never republishes the heartbeat",
        )
    def test_heartbeat_refreshes_while_the_watcher_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            heartbeat = Heartbeat(inbox, interval=0.1)

            heartbeat.start()
            try:
                first = _read_presence(inbox)["updated_at"]
                time.sleep(0.35)
                second = _read_presence(inbox)["updated_at"]
                self.assertGreater(_parsed(second), _parsed(first))
            finally:
                heartbeat.stop()

            self.assertFalse((inbox / PRESENCE_FILENAME).exists())

    def test_heartbeat_hand_off_keeps_the_file_for_processing(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            heartbeat = Heartbeat(inbox, interval=0.1)

            heartbeat.start()
            heartbeat.stop(clear=False)

            # The hand-off must leave the heartbeat in place: clearing it here
            # would report the agent offline between "file handed over" and the
            # "processing" write that follows.
            self.assertTrue((inbox / PRESENCE_FILENAME).exists())
            self.assertEqual(_read_presence(inbox)["state"], "listening")

            write_presence(inbox, "processing")
            self.assertEqual(_read_presence(inbox)["state"], "processing")


class ShadowWatcherUpgradeTest(unittest.IsolatedAsyncioTestCase):
    """An existing watcher that adopted the helper keeps working — until it stops."""

    def _adapter(self, root: Path, inbox: Path) -> ShadowInboxAdapter:
        return ShadowInboxAdapter(
            SimpleNamespace(
                name="chloe",
                workspace_dir=root / "ws",
                extra={"inbox_dir": str(inbox)},
            ),
            SimpleNamespace(),
        )

    def _start_watcher(
        self,
        inbox: Path,
        *,
        refresh: str = "0.5",
        extra: tuple[str, ...] = (),
    ) -> subprocess.Popen:
        return subprocess.Popen(
            [
                INTERPRETER,
                "-B",
                str(WATCHER),
                "--inbox",
                str(inbox),
                "--poll-seconds",
                "0.1",
                "--refresh-seconds",
                refresh,
                *extra,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _wait_for_listener(self, inbox: Path, pid: int, timeout: float = 60.0) -> dict:
        deadline = time.time() + timeout
        seen = None
        while time.time() < deadline:
            try:
                seen = _read_presence(inbox)
            except (OSError, ValueError):
                seen = None
            else:
                if seen.get("state") == "listening" and seen.get("pid") == pid:
                    return seen
            time.sleep(0.05)
        raise AssertionError(f"watcher {pid} never published a listening heartbeat: {seen!r}")

    @staticmethod
    def _stop(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=60)

    async def test_delivery_survives_the_watcher_upgrade_and_fails_when_it_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            adapter = self._adapter(root, inbox)
            self.assertTrue(await adapter.initialize())

            # 1. The upgraded watcher is live: the message is really handed off.
            watcher = self._start_watcher(inbox)
            try:
                self._wait_for_listener(inbox, watcher.pid)

                delivered = await adapter.generate_response(
                    "在吗", request_id="req-upgraded-watcher"
                )

                self.assertTrue(delivered.is_success, delivered.structured_data)
                self.assertEqual(delivered.stop_reason, "shadow_inbox_delivered")
                stdout, stderr = watcher.communicate(timeout=60)
                self.assertEqual(watcher.returncode, 0, stderr)
                self.assertIn("INBOX_BATCH: 1", stdout, stderr)
                # The hand-off leaves the agent online while it works.
                self.assertEqual(_read_presence(inbox)["state"], "processing")
                self.assertEqual(len(list(inbox.glob("message_*.md"))), 1)
                _archive(inbox)
                processed = inbox / "processed"
                self.assertEqual(len(list(processed.glob("message_*.md"))), 1)
            finally:
                self._stop(watcher)

            # 2. A watcher that stopped is proven by its dead pid: refused at once.
            stopped = self._start_watcher(inbox)
            try:
                self._wait_for_listener(inbox, stopped.pid)
                stopped.kill()
                stopped.communicate(timeout=60)

                started = time.perf_counter()
                refused = await adapter.generate_response(
                    "还在吗", request_id="req-stopped-watcher"
                )
                elapsed = time.perf_counter() - started

                self.assertFalse(refused.is_success)
                self.assertEqual(refused.stop_reason, "shadow_offline")
                self.assertIn("is gone", refused.structured_data["shadow_presence"])
                self.assertEqual(list(inbox.glob("message_*.md")), [])
                # Waiting out a stale heartbeat would take 45 s; a dead pid is instant.
                self.assertLess(elapsed, 2.0)
            finally:
                self._stop(stopped)

            # 3. Restarting the watcher restores delivery (the docs' third check).
            restarted = self._start_watcher(inbox)
            try:
                self._wait_for_listener(inbox, restarted.pid)

                recovered = await adapter.generate_response(
                    "回来了吗", request_id="req-restarted-watcher"
                )

                self.assertTrue(recovered.is_success, recovered.structured_data)
                stdout, stderr = restarted.communicate(timeout=60)
                self.assertEqual(restarted.returncode, 0, stderr)
                self.assertIn("INBOX_BATCH: 1", stdout, stderr)
                _archive(inbox)
                self.assertEqual(len(list(processed.glob("message_*.md"))), 2)
            finally:
                self._stop(restarted)

    async def test_the_helpers_processing_window_still_accepts_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            adapter = self._adapter(root, inbox)
            self.assertTrue(await adapter.initialize())
            write_presence(inbox, "processing")

            accepted = await adapter.generate_response(
                "继续", request_id="req-processing-window"
            )

            self.assertTrue(accepted.is_success, accepted.structured_data)
            self.assertEqual(len(list(inbox.glob("message_*.md"))), 1)
    async def test_the_reference_watcher_outlives_its_heartbeat_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            adapter = self._adapter(root, inbox)
            self.assertTrue(await adapter.initialize())

            ttl = 2.0
            watcher = self._start_watcher(
                inbox, refresh="0.4", extra=("--ttl-seconds", str(ttl))
            )
            try:
                first = self._wait_for_listener(inbox, watcher.pid)

                # Wait past a whole TTL: a heartbeat published once before the
                # loop is stale by now, and §2.2's example used to do exactly
                # that -- a live watcher was then reported offline.
                time.sleep(ttl * 2.5)

                current = _read_presence(inbox)
                self.assertGreater(
                    _parsed(current["updated_at"]), _parsed(first["updated_at"])
                )
                self.assertEqual(current["pid"], watcher.pid)

                delivered = await adapter.generate_response(
                    "还在等吗", request_id="req-long-wait"
                )

                self.assertTrue(delivered.is_success, delivered.structured_data)
                self.assertEqual(delivered.stop_reason, "shadow_inbox_delivered")
                stdout, stderr = watcher.communicate(timeout=60)
                self.assertEqual(watcher.returncode, 0, stderr)
                self.assertIn("INBOX_BATCH: 1", stdout, stderr)
                self.assertEqual(_read_presence(inbox)["state"], "processing")
            finally:
                self._stop(watcher)
