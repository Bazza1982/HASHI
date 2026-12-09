"""Canonical ``@home`` workspace resolution and object-shape rejection.

Two review findings are locked here:

* a canonical ``@home/workspaces/<agent>`` workspace must resolve like the
  loader resolves it, so the agent's own files are accepted;
* a malformed ``file`` value must be answered with 400, not a 500/502 raised
  from reading ``raw.get`` on a non-object.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from orchestrator import notify_attachments as na  # noqa: E402
from orchestrator.pathing import resolve_bridge_home, resolve_path_value  # noqa: E402


class _Api:
    def __init__(self, runtimes=None, rows=None, config_path=None):
        self._runtimes = {} if runtimes is None else runtimes
        self._rows = [] if rows is None else rows
        self.config_path = str(config_path or "")

    def _runtime_map(self):
        return self._runtimes

    def _load_agent_rows(self, *, include_inactive=False):
        return list(self._rows)


def _call(api, payload, agent="shade", **kwargs):
    return asyncio.run(na.notify_attachment_response(api, payload, agent, **kwargs))


def _body(response):
    return json.loads(response.text)


class HomeWorkspaceTests(unittest.TestCase):
    """``@home/workspaces/<agent>`` is the canonical workspace form."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        previous = os.environ.get("BRIDGE_HOME")
        os.environ["BRIDGE_HOME"] = str(self.home)

        def restore():
            if previous is None:
                os.environ.pop("BRIDGE_HOME", None)
            else:
                os.environ["BRIDGE_HOME"] = previous

        self.addCleanup(restore)
        self.config_path = self.home / "agents.json"
        self.workspace = self.home / "workspaces" / "shade"
        self.workspace.mkdir(parents=True)
        self.runtime = object()
        self._original = na.publish_attachment
        self.published = []
        self.addCleanup(setattr, na, "publish_attachment", self._original)

        def fake_publish(runtime, attachment, **kwargs):
            self.published.append((runtime, attachment, kwargs))
            return {"message_id": "m-1", "attachment_id": "a-1"}

        na.publish_attachment = fake_publish

    def _api(self, workspace_dir):
        return _Api(
            runtimes={"shade": self.runtime},
            rows=[{"name": "shade", "workspace_dir": workspace_dir}],
            config_path=self.config_path,
        )

    def test_the_canonical_home_workspace_accepts_its_own_file(self):
        marker = self.workspace / "note.txt"
        marker.write_bytes(b"canonical home")
        response = _call(
            self._api("@home/workspaces/shade"),
            {"file": {"path": str(marker), "filename": "note.txt"}},
        )
        self.assertEqual(200, response.status, response.text)
        self.assertEqual(b"canonical home", self.published[0][1].payload)

    def test_a_plain_relative_workspace_resolves_to_the_same_directory(self):
        marker = self.workspace / "note.txt"
        marker.write_bytes(b"relative")
        response = _call(
            self._api("workspaces/shade"),
            {"file": {"path": str(marker), "filename": "note.txt"}},
        )
        self.assertEqual(200, response.status, response.text)
        self.assertEqual(b"relative", self.published[0][1].payload)

    def test_the_resolved_root_is_the_canonical_home_relative_directory(self):
        expected = resolve_path_value(
            "@home/workspaces/shade",
            config_dir=self.config_path.parent,
            bridge_home=resolve_bridge_home(self.config_path.parent),
        )
        self.assertEqual(self.workspace, expected)
        self.assertEqual(
            expected,
            na._workspace_root(self._api("@home/workspaces/shade"), "shade"),
        )

    def test_a_file_outside_the_canonical_home_workspace_is_refused(self):
        outside = self.home / "outside.txt"
        outside.write_bytes(b"nope")
        response = _call(
            self._api("@home/workspaces/shade"),
            {"file": {"path": str(outside), "filename": "outside.txt"}},
        )
        self.assertEqual(400, response.status, response.text)
        self.assertIn("inside the agent workspace", _body(response)["error"])
        self.assertEqual([], self.published)


class AttachmentShapeTests(unittest.TestCase):
    """A malformed ``file`` value is a 400, never a 500."""

    def setUp(self):
        self.runtime = object()
        self.api = _Api(runtimes={"shade": self.runtime}, rows=[], config_path="")

    def test_non_object_shapes_are_rejected_with_400(self):
        for bad in ("/tmp/note.txt", ["note.txt"], 5, True):
            with self.subTest(bad=bad):
                response = _call(self.api, {"file": bad})
                self.assertEqual(400, response.status, response.text)
                self.assertEqual("file must be an object", _body(response)["error"])

    def test_the_attachment_alias_is_judged_the_same_way(self):
        response = _call(self.api, {"attachment": "note.txt"})
        self.assertEqual(400, response.status, response.text)
        self.assertEqual("file must be an object", _body(response)["error"])

    def test_an_explicit_null_is_still_treated_as_no_file(self):
        self.assertIsNone(_call(self.api, {"file": None}))


if __name__ == "__main__":
    unittest.main()
