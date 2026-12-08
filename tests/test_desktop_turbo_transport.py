"""Turbo Tiles must survive the real desktop API -> worker boundary.

Round 1 review findings reproduced here:

* ``engine_mode`` was rejected by the service allowlist (400
  ``desktop_invalid_fields``) before the worker was ever called;
* the worker reply carried raw patch bytes, so the JSON reply could not be
  serialised and the request failed with ``desktop_worker_failed`` / 503;
* the turbo frame lacked the geometry/``payload_length`` the viewer checks and
  its frame id was never registered for same-frame input mapping.

The fake broker below runs the *real* session code (as the device worker
does), so these cases exercise the same contract the worker implements.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

from PIL import Image

from orchestrator.desktop_api import DesktopSession, DesktopSessionService
from tools import desktop_session as session_module


SID = "sess-turbo"


class Native:
    """Minimal capture layer: one 512x512 picture the test can repaint."""

    def __init__(self):
        self.picture = Image.new("RGB", (512, 512), (10, 20, 30))
        self.captures = 0

    def available(self):
        return None

    def displays(self):
        return ([{"id": "monitor-1", "x": 0, "y": 0, "width": 512, "height": 512,
                  "primary": True}], "display-one")

    def capture(self, rect, scale):
        self.captures += 1
        return self.picture.copy()

    def cursor(self):
        return None

    def close(self):
        return None


class Worker:
    """Fake broker whose worker side is the real session implementation."""

    def __init__(self):
        self.native = Native()
        self.controller = session_module.DesktopController(self.native, lambda: None)
        self.calls = []

    def desktop_targets(self):
        return {"targets": [{"capability_id": "cap-1"}]}

    async def invoke_desktop(self, target, *, actor_id, session_id, operation, args):
        self.calls.append((operation, dict(args)))
        if operation != "desktop_frame":
            raise AssertionError("unexpected operation %r" % (operation,))
        return self.controller.frame(args.get("after_frame", ""), session_id,
                                     args.get("refresh_profile", "standard"),
                                     args.get("engine_mode", "classic"))


def build(worker=None):
    worker = worker or Worker()
    service = DesktopSessionService(lambda: worker)
    now = time.monotonic()
    record = DesktopSession(owner="owner", client="client-1",
                            binding={"capability_id": "cap-1"},
                            expires=now + 600, last_touch=now)
    # The view normally comes from the desktop_view operation; seeding it keeps
    # this test on the frame path the review measured.
    record.view = {"display_id": "monitor-1"}
    service.sessions[SID] = record
    return service, worker


def body(**extra):
    payload = {"operation": "frame", "client_id": "client-1", "session_id": SID}
    payload.update(extra)
    return payload


def test_turbo_reaches_the_worker_and_the_reply_stays_json_serialisable():
    service, worker = build()
    result = asyncio.run(service.run("owner", body(engine_mode="turbo_tiles")))

    assert worker.calls, "the worker was never called"
    operation, args = worker.calls[-1]
    assert operation == "desktop_frame"
    assert args["engine_mode"] == "turbo_tiles"

    # The old bytes value raised TypeError here and became a 503.
    json.dumps(result)
    assert "patch_body_b64" in result
    meta = result["meta"]
    assert meta["encoding"] == "keyframe"
    assert len(base64.b64decode(result["patch_body_b64"])) == meta["payload_length"]


def test_turbo_frame_carries_the_geometry_the_viewer_checks():
    service, worker = build()
    result = asyncio.run(service.run("owner", body(engine_mode="turbo_tiles")))
    meta = result["meta"]
    for key in ("frame_id", "view_revision", "display_revision", "display_ids",
                "width", "height", "rect", "encoding", "patches", "payload_length"):
        assert key in meta
    assert meta["width"] == 512 and meta["height"] == 512
    assert meta["rect"]["width"] == 512
    assert base64.b64decode(result["patch_body_b64"])


def test_the_turbo_frame_id_is_registered_for_same_frame_input_mapping():
    service, worker = build()
    result = asyncio.run(service.run("owner", body(engine_mode="turbo_tiles")))
    frame_id = result["meta"]["frame_id"]
    history = worker.controller.sessions[SID].frame_history
    assert frame_id in history, "turbo frames must be addressable like classic ones"
    assert history[frame_id][1]["width"] == 512


def test_an_empty_after_frame_gets_a_keyframe_then_a_delta_once_acknowledged():
    service, worker = build()
    first = asyncio.run(service.run("owner", body(engine_mode="turbo_tiles")))
    assert first["meta"]["encoding"] == "keyframe"

    # The client never received it: the same unchanged picture with an empty
    # after_frame must still be a keyframe, not a delta.
    worker.native.picture.putpixel((7, 7), (250, 0, 0))
    missed = asyncio.run(service.run("owner", body(engine_mode="turbo_tiles")))
    assert missed["meta"]["encoding"] == "keyframe"

    # Once the viewer acknowledges the frame it holds, the next change is a delta.
    worker.native.picture.putpixel((9, 9), (0, 250, 0))
    delta = asyncio.run(service.run(
        "owner", body(engine_mode="turbo_tiles", after_frame=missed["meta"]["frame_id"])))
    assert delta["meta"]["encoding"] == "tiles"
    assert delta["meta"]["patches"]


def test_an_unknown_engine_mode_falls_back_to_the_classic_frame():
    service, worker = build()
    result = asyncio.run(service.run("owner", body(engine_mode="warp_drive")))
    assert "patch_body_b64" not in result
    assert isinstance(result.get("jpeg"), str)
    assert result["meta"]["frame_id"].startswith("frame-")


def test_classic_is_untouched_when_no_engine_mode_is_sent():
    service, worker = build()
    result = asyncio.run(service.run("owner", body()))
    assert "patch_body_b64" not in result
    assert isinstance(result.get("jpeg"), str)
    assert result["meta"]["frame_id"].startswith("frame-")
