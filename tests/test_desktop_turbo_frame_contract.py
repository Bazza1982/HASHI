"""The turbo frame has to satisfy the viewer's frame contract.

Round 2 review reproduced two defects:

* the meta declared the *display* size (1920x1080) while the encoded JPEG and
  the whole-frame patch were the scaled capture (1600x900), and neither
  ``age_ms`` nor a patch ``mime`` were sent, so Workbench's real
  ``RemoteDesktopFrameDecoder`` refused the keyframe;
* switching to a monitor of the same size kept the previous view's delta
  baseline, so the first frame of the new view was sent as tiles and the
  viewer answered ``desktop_stream_keyframe_required``.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from PIL import Image

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from tools import desktop_session as session_module  # noqa: E402

SESSION = "sess-turbo-contract"
WORKBENCH_ROOT = os.environ.get("WORKBENCH_SOURCE_ROOT", "")


def _node_binary():
    return os.environ.get("WORKBENCH_NODE") or shutil.which("node")


class ScaledDesktop:
    """Two 1920x1080 monitors whose captures follow the requested fit size."""

    def __init__(self):
        self.inputs = []
        self.rows = [
            {"id": "monitor-a", "x": 0, "y": 0, "width": 1920, "height": 1080, "primary": True},
            {"id": "monitor-b", "x": 1920, "y": 0, "width": 1920, "height": 1080, "primary": False},
        ]
        self.tint = (10, 20, 30)
        # Two small marks so a change stays well below the keyframe coverage
        # threshold: the delta tests need real tiles, not a forced keyframe.
        self.marks = {(0, 0): (0, 0, 0), (40, 40): (0, 0, 0)}
        self.captures = 0

    def available(self):
        return None

    def displays(self):
        return [dict(row) for row in self.rows], "displays-a"

    def capture(self, rect, size):
        self.captures += 1
        width, height = int(size[0]), int(size[1])
        image = Image.new("RGB", (width, height), self.tint)
        for (left, top), colour in self.marks.items():
            image.paste(colour, (left, top, min(width, left + 8), min(height, top + 8)))
        return image

    def inject(self, event):
        self.inputs.append(dict(event))

    def cursor(self):
        return None

    def close(self):
        return None


DECODER_SCRIPT = """
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [moduleRoot, payloadPath] = process.argv.slice(2);
const moduleUrl = pathToFileURL(moduleRoot + '/src/features/remote-desktop/remoteDesktopStream.js').href;
const { RemoteDesktopFrameDecoder } = await import(moduleUrl);
const payloads = JSON.parse(readFileSync(payloadPath, 'utf8'));

const canvas = {
  width: 0,
  height: 0,
  getContext: () => ({ clearRect() {}, drawImage() {} }),
};
const decoder = new RemoteDesktopFrameDecoder({
  canvasFactory: () => canvas,
  bitmapFactory: async () => ({ width: 0, height: 0, close() {} }),
});

const decoded = [];
for (const payload of payloads) {
  const bytes = Buffer.from(payload.body, 'base64');
  const buffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
  const meta = payload.meta;
  const header = { type: 'frame', protocol_version: 1, encoding: meta.encoding, meta,
    patches: meta.patches, payload_length: meta.payload_length };
  const frame = await decoder.decode(header, buffer);
  decoded.push({
    width: canvas.width,
    height: canvas.height,
    viewRevision: decoder.viewRevision,
    encoding: frame?.encoding ?? meta.encoding,
    revision: decoder.revision,
  });
}
process.stdout.write(JSON.stringify(decoded));
"""


class TurboFrameContract(unittest.TestCase):
    def setUp(self):
        self.native = ScaledDesktop()
        self.controller = session_module.DesktopController(self.native, lambda: None)

    def frame(self, **kwargs):
        return self.controller.handle("desktop_frame", kwargs, "tester", SESSION)

    def test_a_scaled_capture_emits_the_encoded_frame_contract(self):
        result = self.frame(engine_mode="turbo_tiles")
        meta = result["meta"]

        self.assertEqual(meta["encoding"], "keyframe")
        # The viewer draws into a 1600x900 bitmap, so the frame must describe
        # the encoded picture, not the 1920x1080 monitor it came from.
        self.assertEqual((meta["width"], meta["height"]), (1600, 900))
        # Input mapping still needs the physical rectangle.
        self.assertEqual(
            {key: meta["rect"][key] for key in ("x", "y", "width", "height")},
            {"x": 0, "y": 0, "width": 1920, "height": 1080},
        )
        self.assertIsInstance(meta["age_ms"], int)
        self.assertGreaterEqual(meta["age_ms"], 0)

        body = base64.b64decode(result["patch_body_b64"])
        self.assertEqual(len(body), meta["payload_length"])
        self.assertEqual(len(meta["patches"]), 1)
        patch = meta["patches"][0]
        self.assertEqual(patch["mime"], "image/jpeg")
        self.assertEqual(
            (patch["x"], patch["y"], patch["width"], patch["height"]),
            (0, 0, 1600, 900),
        )
        self.assertEqual((patch["offset"], patch["length"]), (0, len(body)))

    def test_delta_tiles_stay_inside_the_encoded_frame(self):
        first = self.frame(engine_mode="turbo_tiles")
        self.native.marks[(0, 0)] = (255, 255, 255)
        second = self.frame(engine_mode="turbo_tiles", after_frame=first["meta"]["frame_id"])
        meta = second["meta"]

        self.assertEqual(meta["encoding"], "tiles")
        self.assertEqual((meta["width"], meta["height"]), (1600, 900))
        body = base64.b64decode(second["patch_body_b64"])
        self.assertEqual(len(body), meta["payload_length"])
        for patch in meta["patches"]:
            self.assertEqual(patch["mime"], "image/jpeg")
            self.assertGreaterEqual(patch["width"], 1)
            self.assertGreaterEqual(patch["height"], 1)
            self.assertLessEqual(patch["x"] + patch["width"], meta["width"])
            self.assertLessEqual(patch["y"] + patch["height"], meta["height"])
            self.assertLessEqual(patch["offset"] + patch["length"], len(body))

    def test_switching_to_a_same_size_monitor_starts_with_a_keyframe(self):
        first = self.frame(engine_mode="turbo_tiles")
        self.assertEqual(first["meta"]["encoding"], "keyframe")

        # Same size, same picture apart from one small mark: the only thing
        # that changed is which monitor the view shows.
        self.native.marks[(40, 40)] = (255, 0, 0)
        self.controller.handle("desktop_view", {"display_ids": ["monitor-b"]}, "tester", SESSION)
        second = self.frame(engine_mode="turbo_tiles", after_frame=first["meta"]["frame_id"])

        self.assertNotEqual(second["meta"]["view_revision"], first["meta"]["view_revision"])
        self.assertEqual(second["meta"]["encoding"], "keyframe")

        # The new view still gets deltas once its own keyframe is acknowledged.
        self.native.marks[(40, 40)] = (0, 0, 255)
        third = self.frame(engine_mode="turbo_tiles", after_frame=second["meta"]["frame_id"])
        self.assertEqual(third["meta"]["encoding"], "tiles")
        self.assertEqual(third["meta"]["view_revision"], second["meta"]["view_revision"])

    def test_a_view_switch_during_the_encode_is_never_published(self):
        first = self.frame(engine_mode="turbo_tiles")
        self.assertEqual(first["meta"]["encoding"], "keyframe")
        history = dict(self.controller.sessions[SESSION].frame_history)

        entered, release = threading.Event(), threading.Event()
        original = session_module.jpeg_bytes

        def slow_jpeg(image, **kwargs):
            entered.set()
            release.wait(5)
            return original(image, **kwargs)

        outcome = {}
        session_module.jpeg_bytes = slow_jpeg
        try:
            self.native.marks[(9, 9)] = (0, 250, 0)

            def encode():
                try:
                    outcome["frame"] = self.frame(
                        engine_mode="turbo_tiles", after_frame=first["meta"]["frame_id"])
                except session_module.DesktopError as error:
                    outcome["error"] = error.code

            worker = threading.Thread(target=encode)
            worker.start()
            self.assertTrue(entered.wait(5), "the JPEG encode was never entered")
            # The desktop switches to the other monitor while the encode runs.
            self.controller.sessions[SESSION].view_revision = "view-two"
            release.set()
            worker.join(5)
        finally:
            session_module.jpeg_bytes = original

        self.assertEqual(outcome.get("error"), "desktop_view_changed")
        self.assertNotIn("frame", outcome)
        # The picture of the monitor we left never enters the new view's history.
        self.assertEqual(dict(self.controller.sessions[SESSION].frame_history), history)

    def test_a_static_picture_still_accepts_a_click_after_several_seconds(self):
        now = [self.controller.clock()]
        self.controller.clock = lambda: now[0]

        # The first frame discovers the view (and releases a fresh lease), so the
        # lease is taken once the picture is on screen, as the client does.
        first = self.frame(engine_mode="turbo_tiles")
        frame_id = first["meta"]["frame_id"]
        self.assertEqual(first["meta"]["encoding"], "keyframe")
        self.controller.lock_factory = threading.Lock
        self.controller.handle(
            "desktop_control", {"mode": "acquire", "lease_id": "lease-1"}, "tester", SESSION)

        held = first
        for step in range(4):
            now[0] += 1.0
            held = self.frame(engine_mode="turbo_tiles", after_frame=frame_id)
            self.assertEqual(held["meta"]["encoding"], "unchanged")
            self.assertEqual(held["meta"]["frame_id"], frame_id)
            # The client heartbeats the lease with every refresh it sends.
            self.controller.handle(
                "desktop_control", {"mode": "heartbeat", "lease_id": "lease-1"}, "tester", SESSION)

        receipt = self.controller.handle("desktop_input", {
            "lease_id": "lease-1",
            "event": {"seq": 1, "kind": "down", "x": 0.5, "y": 0.5, "button": "left",
                      "frame_id": frame_id, "view_revision": held["meta"]["view_revision"]},
        }, "tester", SESSION)
        self.assertTrue(receipt["injected"])
        self.assertEqual(self.native.inputs[-1]["kind"], "down")

    def test_an_immediate_classic_fallback_has_its_own_frame_id(self):
        now = [self.controller.clock()]
        self.controller.clock = lambda: now[0]
        classic = self.frame()
        turbo = self.frame(engine_mode="turbo_tiles")
        captures = self.native.captures

        result = self.frame(engine_mode="gpu_video", after_frame=turbo["meta"]["frame_id"])

        self.assertEqual(self.native.captures, captures + 1)
        self.assertTrue(result["jpeg"])
        self.assertNotIn(result["meta"]["frame_id"],
                         {classic["meta"]["frame_id"], turbo["meta"]["frame_id"]})
        self.assertEqual(result["meta"]["age_ms"], 0)

        now[0] += 0.1
        cached = self.frame(after_frame=result["meta"]["frame_id"])
        self.assertEqual(self.native.captures, captures + 1)
        self.assertEqual(cached["meta"]["frame_id"], result["meta"]["frame_id"])
        self.assertEqual(cached["meta"]["age_ms"], 100)
        self.assertIsNone(cached["jpeg"])

    def _decode_with_workbench(self, results):
        node = _node_binary()
        payloads = [
            {"meta": result["meta"], "body": result["patch_body_b64"]}
            for result in results
        ]
        with tempfile.TemporaryDirectory() as folder:
            payload_path = pathlib.Path(folder) / "frames.json"
            payload_path.write_text(json.dumps(payloads), encoding="utf-8")
            script_path = pathlib.Path(folder) / "decode.mjs"
            script_path.write_text(DECODER_SCRIPT, encoding="utf-8")
            completed = subprocess.run(
                [node, str(script_path), str(WORKBENCH_ROOT), str(payload_path)],
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    @unittest.skipUnless(
        WORKBENCH_ROOT and _node_binary(),
        "set WORKBENCH_SOURCE_ROOT (and have node) to decode frames with the real Workbench viewer",
    )
    def test_the_workbench_decoder_accepts_the_turbo_keyframe_and_tiles(self):
        first = self.frame(engine_mode="turbo_tiles")
        self.native.marks[(0, 0)] = (255, 255, 255)
        second = self.frame(engine_mode="turbo_tiles", after_frame=first["meta"]["frame_id"])
        self.assertEqual(second["meta"]["encoding"], "tiles")

        decoded = self._decode_with_workbench([first, second])

        self.assertEqual(len(decoded), 2)
        for entry, result in zip(decoded, (first, second)):
            self.assertEqual((entry["width"], entry["height"]), (1600, 900))
            self.assertEqual(entry["viewRevision"], result["meta"]["view_revision"])
        self.assertEqual(decoded[1]["revision"], 2)


    def test_a_static_picture_enters_turbo_in_the_same_session(self):
        """Classic -> Turbo must not wait for the picture to move.

        Review round 6: after a classic frame in the same session the cached
        JPEG answered the first turbo request, so a still picture kept getting
        unmarked 204s until some pixel changed.
        """
        now = [self.controller.clock()]
        self.controller.clock = lambda: now[0]

        classic = self.frame()
        self.assertTrue(classic["jpeg"])

        first = self.frame(engine_mode="turbo_tiles")
        self.assertEqual(first["meta"]["encoding"], "keyframe")
        self.assertIsNone(first.get("jpeg"))
        self.assertEqual(len(first["meta"]["patches"]), 1)

        frame_id = first["meta"]["frame_id"]
        for _ in range(6):
            now[0] += 1.0
            still = self.frame(engine_mode="turbo_tiles", after_frame=frame_id)
            self.assertEqual(still["meta"]["encoding"], "unchanged")
            self.assertIsNone(still.get("jpeg"))
            self.assertEqual(still["meta"]["frame_id"], frame_id)

        # A small change after the static stretch is still a delta.
        self.native.marks[(0, 0)] = (255, 255, 255)
        now[0] += 1.0
        delta = self.frame(engine_mode="turbo_tiles", after_frame=frame_id)
        self.assertEqual(delta["meta"]["encoding"], "tiles")
        self.assertTrue(delta["meta"]["patches"])


    def test_a_classic_fallback_serves_the_current_picture_and_accepts_a_click(self):
        now = [self.controller.clock()]
        self.controller.clock = lambda: now[0]

        classic = self.frame()
        classic_id = classic["meta"]["frame_id"]
        self.assertEqual(classic["meta"]["age_ms"], 0)

        # Seven seconds of a static picture, then the screen turns red. The turbo
        # answer refreshes the shared capture clock.
        now[0] += 7.0
        self.native.tint = (200, 30, 30)
        turbo = self.frame(engine_mode="turbo_tiles", after_frame=classic_id)
        self.assertEqual(turbo["meta"]["encoding"], "keyframe")

        # A mode this build does not know falls back to Classic in the same session.
        self.controller.lock_factory = threading.Lock
        self.controller.handle(
            "desktop_control", {"mode": "acquire", "lease_id": "lease-1"}, "tester", SESSION)
        captures_before = self.native.captures
        fallback = self.frame(engine_mode="hovercraft")

        self.assertGreater(self.native.captures, captures_before,
                           "the fallback has to capture, not replay a stale classic cache")
        self.assertNotEqual(fallback["meta"]["frame_id"], classic_id,
                            "the old classic frame id must never come back after a turbo turn")
        self.assertEqual(fallback["meta"]["age_ms"], 0)

        import io as _io
        picture = Image.open(_io.BytesIO(base64.b64decode(fallback["jpeg"])))
        red, _green, _blue = picture.getpixel((picture.width // 2, picture.height // 2))
        self.assertGreater(red, 150, "the fallback must serve the current red screen")

        receipt = self.controller.handle("desktop_input", {
            "lease_id": "lease-1",
            "event": {"seq": 1, "kind": "down", "x": 0.5, "y": 0.5, "button": "left",
                      "frame_id": fallback["meta"]["frame_id"],
                      "view_revision": fallback["meta"]["view_revision"]},
        }, "tester", SESSION)
        self.assertTrue(receipt["injected"])
        self.assertEqual(self.native.inputs[-1]["kind"], "down")


if __name__ == "__main__":
    unittest.main()
