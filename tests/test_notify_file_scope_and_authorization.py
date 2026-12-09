"""The verified Session scope, the local-path authorization and the receipt
contract of the notify file branch.

Three separate promises are locked here:

* a notify file is published into the scope the handler already verified
  (owner, session, context generation) and never into a configured mirror;
* a local path may only read a file inside the sender's own workspace, and the
  bytes are read with a bound instead of after the fact;
* the size ceiling is the instance's Session policy and the error codes match
  the audio branch (400 for input, 409 for a publication conflict).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from orchestrator import notify_attachments as na  # noqa: E402
from orchestrator.session_attachment_limits import AttachmentSizeExceeded  # noqa: E402
from orchestrator.session_store import IdempotencyConflict  # noqa: E402


class _Api:
    def __init__(self, runtimes, rows=None, config_path=None):
        self._runtimes = runtimes
        self._rows = list(rows or [])
        self.config_path = Path(config_path or (Path(tempfile.gettempdir()) / "agents.json"))

    def _runtime_map(self):
        return self._runtimes

    def _load_agent_rows(self, *, include_inactive=False):
        return list(self._rows)


def _call(api, payload, agent="shade", **kwargs):
    return asyncio.run(na.notify_attachment_response(api, payload, agent, **kwargs))


def _body(response):
    return json.loads(response.text)


class PublishScopeTests(unittest.TestCase):
    """A notify file lands in the verified scope, Workbench-only."""

    def setUp(self):
        self._original = na.publish_attachment
        self.addCleanup(setattr, na, "publish_attachment", self._original)
        self.calls = []

    def _record(self):
        def recorder(runtime, attachment, **kwargs):
            self.calls.append(kwargs)
            return {"message_id": "m-1", "attachment_id": "a-1"}

        na.publish_attachment = recorder

    def test_the_verified_scope_reaches_the_publisher(self):
        self._record()
        api = _Api({"shade": object()})
        payload = {
            "file": {
                "filename": "report.txt",
                "data_base64": base64.b64encode(b"scope").decode("ascii"),
            },
            "publication_id": "pub-scope",
        }
        response = _call(
            api,
            payload,
            owner="owner-1",
            origin={"session_id": "sess-9", "context_generation": 4},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(len(self.calls), 1)
        call = self.calls[0]
        self.assertEqual(call["explicit_owner_id"], "owner-1")
        self.assertEqual(call["explicit_session_id"], "sess-9")
        self.assertEqual(call["expected_context_generation"], 4)

    def test_a_notify_file_is_never_mirrored(self):
        """The publisher carries origin_only, exactly like the audio branch."""

        source = io.open(
            REPO / "orchestrator" / "notify_attachments.py", encoding="utf-8"
        ).read()
        self.assertIn("origin_only=True", source)

        from orchestrator import runtime_session

        seen = {}
        original = runtime_session.publish_frontend_media_notification

        def recorder(runtime, **kwargs):
            seen.update(kwargs)
            return {"message_id": "m-2"}

        runtime_session.publish_frontend_media_notification = recorder
        try:
            attachment = na.build_attachment(
                {
                    "filename": "a.txt",
                    "data_base64": base64.b64encode(b"mirror").decode("ascii"),
                }
            )
            na.publish_attachment(
                object(),
                attachment,
                publication_id="pub-mirror",
                explicit_owner_id="owner-1",
                explicit_session_id="sess-1",
                expected_context_generation=2,
            )
        finally:
            runtime_session.publish_frontend_media_notification = original
        self.assertIs(seen.get("origin_only"), True)
        self.assertEqual(seen.get("surface"), "workbench")
        self.assertEqual(seen.get("channel_key"), "workbench")
        self.assertEqual(seen.get("explicit_session_id"), "sess-1")
        self.assertEqual(seen.get("expected_context_generation"), 2)


class ConflictContractTests(unittest.TestCase):
    """The same publication_id with different content is a 409, not a 502."""

    def setUp(self):
        self._original = na.publish_attachment
        self.addCleanup(setattr, na, "publish_attachment", self._original)

    def test_a_publication_conflict_is_a_409(self):
        def conflicted(runtime, attachment, **kwargs):
            raise IdempotencyConflict("same publication_id with different content")

        na.publish_attachment = conflicted
        api = _Api({"shade": object()})
        response = _call(
            api,
            {
                "file": {
                    "filename": "a.txt",
                    "data_base64": base64.b64encode(b"one").decode("ascii"),
                },
                "publication_id": "pub-dup",
            },
        )
        self.assertEqual(response.status, 409)
        self.assertIn("different content", _body(response)["error"])

    def test_a_size_failure_from_the_publisher_is_a_400(self):
        def too_big(runtime, attachment, **kwargs):
            raise AttachmentSizeExceeded(99, 10)

        na.publish_attachment = too_big
        api = _Api({"shade": object()})
        response = _call(
            api,
            {
                "file": {
                    "filename": "a.txt",
                    "data_base64": base64.b64encode(b"one").decode("ascii"),
                }
            },
        )
        self.assertEqual(response.status, 400)


class LocalPathAuthorizationTests(unittest.TestCase):
    """A local path is a read of the sender's own workspace, nothing else."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.workspace = self.root / "workspaces" / "shade"
        self.workspace.mkdir(parents=True)
        self.api = _Api(
            {"shade": object()},
            rows=[{"name": "shade", "workspace_dir": str(self.workspace)}],
        )

    def _attachment(self, path):
        guard = na._local_path_guard(self.api, "shade")
        return na.build_attachment(
            {"filename": Path(path).name, "path": str(path)}, path_guard=guard
        )

    def test_a_file_inside_the_workspace_is_delivered(self):
        target = self.workspace / "out" / "note.txt"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"inside")
        attachment = self._attachment(target)
        self.assertEqual(attachment.payload, b"inside")

    def test_a_file_outside_the_workspace_is_refused(self):
        outside = self.root / "secret.txt"
        outside.write_bytes(b"nope")
        with self.assertRaises(na.NotifyAttachmentError) as ctx:
            self._attachment(outside)
        self.assertIn("inside the agent workspace", str(ctx.exception))

    def test_an_unknown_workspace_refuses_every_path(self):
        api = _Api({"shade": object()})
        outside = self.workspace / "note.txt"
        outside.write_bytes(b"x")
        with self.assertRaises(na.NotifyAttachmentError) as ctx:
            na.build_attachment(
                {"filename": "note.txt", "path": str(outside)},
                path_guard=na._local_path_guard(api, "shade"),
            )
        self.assertIn("workspace is unknown", str(ctx.exception))

    def test_a_directory_is_not_a_file_source(self):
        with self.assertRaises(na.NotifyAttachmentError) as ctx:
            self._attachment(self.workspace)
        self.assertIn("not a regular file", str(ctx.exception))

    def test_the_read_is_bounded_by_the_instance_limit(self):
        target = self.workspace / "big.bin"
        target.write_bytes(b"x" * 64)
        original = na.attachment_limit_bytes
        na.attachment_limit_bytes = lambda: 8
        self.addCleanup(setattr, na, "attachment_limit_bytes", original)
        with self.assertRaises(na.NotifyAttachmentError) as ctx:
            self._attachment(target)
        self.assertIn("over the 8 byte limit", str(ctx.exception))

    def test_the_ceiling_comes_from_the_instance_policy(self):
        """The fallback constant is not the live ceiling any more."""

        source = io.open(
            REPO / "orchestrator" / "notify_attachments.py", encoding="utf-8"
        ).read()
        self.assertIn("load_session_attachment_limits", source)
        self.assertGreater(na.attachment_limit_bytes(), 0)


if __name__ == "__main__":
    unittest.main()
