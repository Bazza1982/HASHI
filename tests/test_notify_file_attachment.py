"""Notify must be able to deliver any file, so a Shadow agent can hand the user
a document/image/video exactly like a native Agent does.

Pure-CPU tests: the publisher is replaced by a recorder, the handler-level
branch is exercised through ``notify_attachment_response``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from orchestrator import notify_attachments as na  # noqa: E402


class _FakeApi:
    def __init__(self, runtimes):
        self._runtimes = runtimes

    def _runtime_map(self):
        return self._runtimes


def _run(coro):
    return asyncio.run(coro)


def _body(response):
    return json.loads(response.text)


class AttachmentParsingTests(unittest.TestCase):
    def test_a_base64_file_keeps_its_exact_bytes_and_digest(self):
        data = b"%PDF-1.7 shadow mode" * 3
        attachment = na.build_attachment(
            {
                "filename": "report.pdf",
                "media_type": "application/pdf",
                "data_base64": base64.b64encode(data).decode("ascii"),
            }
        )
        self.assertEqual(attachment.filename, "report.pdf")
        self.assertEqual(attachment.media_type, "application/pdf")
        self.assertEqual(attachment.payload, data)
        self.assertEqual(attachment.sha256, hashlib.sha256(data).hexdigest())

    def test_a_local_path_is_read_and_the_media_type_is_inferred(self):
        tmp = Path(self._tmpdir()) / "clip.png"
        tmp.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
        attachment = na.build_attachment({"filename": "clip.png", "path": str(tmp)})
        self.assertEqual(attachment.payload, tmp.read_bytes())
        self.assertEqual(attachment.media_type, "image/png")

    def _tmpdir(self):
        import tempfile

        if not hasattr(self, "_dir"):
            self._dir = tempfile.TemporaryDirectory()
            self.addCleanup(self._dir.cleanup)
        return self._dir.name

    def test_only_the_leaf_of_a_filename_is_used(self):
        attachment = na.build_attachment(
            {"filename": "../../etc/evil.txt", "data_base64": "aGk="}
        )
        self.assertEqual(attachment.filename, "evil.txt")

    def test_unknown_suffix_falls_back_to_octet_stream(self):
        attachment = na.build_attachment(
            {"filename": "blob.weird-ext", "data_base64": "aGk="}
        )
        self.assertEqual(attachment.media_type, "application/octet-stream")

    def test_rejections_are_value_errors_not_crashes(self):
        cases = [
            ({"filename": "a.txt"}, "data_base64 or path"),
            ({"data_base64": "aGk="}, "filename"),
            ({"filename": "a.txt", "data_base64": "not base64!!"}, "valid base64"),
            ({"filename": "a.txt", "data_base64": ""}, "base64 string"),
            ({"filename": "a.txt", "path": "relative.txt"}, "absolute"),
            ({"filename": "a.txt", "data_base64": "aGk=", "media_type": "nonsense"}, "MIME"),
            ("not-an-object", "object"),
        ]
        for raw, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(na.NotifyAttachmentError) as ctx:
                    na.build_attachment(raw)
                self.assertIn(expected, str(ctx.exception))

    def test_the_size_cap_rejects_instead_of_publishing(self):
        original = na.attachment_limit_bytes
        na.attachment_limit_bytes = lambda: 8
        self.addCleanup(setattr, na, "attachment_limit_bytes", original)
        with self.assertRaises(na.NotifyAttachmentError) as ctx:
            na.build_attachment({"filename": "big.txt", "data_base64": "aGVsbG8gd29ybGQ="})
        self.assertIn("exceeds", str(ctx.exception))


class NotifyBranchTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._original = na.publish_attachment
        self._original_cap = na.MAX_NOTIFY_ATTACHMENT_BYTES

        def recorder(runtime, attachment, *, publication_id, **_kwargs):
            self.calls.append(
                {
                    "runtime": runtime,
                    "filename": attachment.filename,
                    "media_type": attachment.media_type,
                    "payload": attachment.payload,
                    "sha256": attachment.sha256,
                    "publication_id": publication_id,
                }
            )
            return {"message_id": "msg-1", "attachment_id": "att-1"}

        na.publish_attachment = recorder
        self.addCleanup(setattr, na, "publish_attachment", self._original)

    def test_a_text_only_notify_is_left_to_the_existing_paths(self):
        api = _FakeApi({"angie": object()})
        self.assertIsNone(
            _run(na.notify_attachment_response(api, {"agent": "angie", "text": "hi"}, "angie"))
        )
        self.assertEqual(self.calls, [])

    def test_a_file_notify_publishes_once_with_a_downloadable_receipt(self):
        api = _FakeApi({"angie": object()})
        data = b"\x89PNG\r\n\x1a\n" + b"payload" * 4
        response = _run(
            na.notify_attachment_response(
                api,
                {
                    "agent": "angie",
                    "text": "截图",
                    "file": {
                        "filename": "screen.png",
                        "media_type": "image/png",
                        "data_base64": base64.b64encode(data).decode("ascii"),
                    },
                },
                "angie",
            )
        )
        self.assertEqual(response.status, 200)
        body = _body(response)
        self.assertTrue(body["ok"])
        self.assertEqual(body["message_id"], "msg-1")
        self.assertEqual(body["attachment_id"], "att-1")
        self.assertEqual(body["filename"], "screen.png")
        self.assertEqual(body["media_type"], "image/png")
        self.assertEqual(body["size_bytes"], len(data))
        self.assertEqual(body["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(body["agent"], "angie")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["payload"], data)
        self.assertEqual(self.calls[0]["sha256"], hashlib.sha256(data).hexdigest())

    def test_the_attachment_key_is_accepted_too(self):
        api = _FakeApi({"angie": object()})
        response = _run(
            na.notify_attachment_response(
                api,
                {"attachment": {"filename": "a.bin", "data_base64": "aGk="}},
                "angie",
            )
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.calls[0]["filename"], "a.bin")

    def test_a_malformed_file_is_a_400_and_publishes_nothing(self):
        api = _FakeApi({"angie": object()})
        response = _run(
            na.notify_attachment_response(
                api, {"file": {"filename": "a.txt", "data_base64": "!!"}}, "angie"
            )
        )
        self.assertEqual(response.status, 400)
        self.assertIn("valid base64", _body(response)["error"])
        self.assertEqual(self.calls, [])

    def test_an_unknown_agent_runtime_is_a_404(self):
        api = _FakeApi({})
        response = _run(
            na.notify_attachment_response(
                api, {"file": {"filename": "a.txt", "data_base64": "aGk="}}, "ghost"
            )
        )
        self.assertEqual(response.status, 404)
        self.assertEqual(self.calls, [])

    def test_a_non_workbench_surface_is_refused(self):
        api = _FakeApi({"angie": object()})
        response = _run(
            na.notify_attachment_response(
                api,
                {
                    "surface": "telegram",
                    "file": {"filename": "a.txt", "data_base64": "aGk="},
                },
                "angie",
            )
        )
        self.assertEqual(response.status, 400)
        self.assertIn("workbench-only", _body(response)["error"])
        self.assertEqual(self.calls, [])

    def test_the_handler_calls_the_file_branch_before_the_text_path(self):
        source = (REPO / "orchestrator" / "workbench_api.py").read_text(encoding="utf-8")
        anchor = source.find("from orchestrator.notify_attachments import notify_attachment_response")
        self.assertTrue(anchor > 0)
        call = source.find("file_notice = await notify_attachment_response(")
        self.assertGreater(call, anchor)
        # The handler passes the scope it already verified, not just the name.
        tail = source[call : call + 400]
        self.assertIn("origin=origin,", tail)
        self.assertIn("owner=", tail)
        # The branch must sit inside handle_admin_notify and before the audio publish.
        handler = source.find("async def handle_admin_notify")
        self.assertLess(handler, anchor)
        audio_publish = source.find("published = runtime_session.publish_frontend_media_notification(", anchor)
        self.assertGreater(audio_publish, call)


if __name__ == "__main__":
    unittest.main()
