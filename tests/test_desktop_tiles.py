"""Unit coverage for the source-side tile planner and its frame hook.

Everything here is pure CPU: packed RGB bytes and a stub encoder, so the file
runs on any platform. The frame-hook cases prove the two behaviours that keep
the classic transport untouched: a fresh capture is a full keyframe, and an
unchanged screen produces no payload at all.
"""

import base64
import collections
import threading
import types
import unittest

from tools import desktop_tiles as tiles
from tools import desktop_session as session_module


def frame_bytes(width, height, fill=0):
    return bytes([fill]) * (width * height * 3)


def paint(buffer, width, x, y, w, h, value):
    data = bytearray(buffer)
    row_stride = width * 3
    for row in range(y, y + h):
        start = row * row_stride + x * 3
        for offset in range(w * 3):
            data[start + offset] = value
    return bytes(data)


class PlanPatchesTest(unittest.TestCase):
    def test_identical_frames_report_unchanged(self):
        frame = frame_bytes(64, 48)
        self.assertEqual(tiles.frame_plan(frame, frame, 64, 48), ("unchanged", []))

    def test_first_frame_is_a_keyframe(self):
        kind, rects = tiles.frame_plan(None, frame_bytes(64, 48), 64, 48)
        self.assertEqual(kind, "keyframe")
        self.assertEqual(rects, [{"x": 0, "y": 0, "width": 64, "height": 48}])

    def test_a_small_change_becomes_one_tile(self):
        before = frame_bytes(512, 512)
        after = paint(before, 512, 4, 4, 8, 8, 200)
        kind, rects = tiles.frame_plan(before, after, 512, 512)
        self.assertEqual(kind, "tiles")
        self.assertEqual(rects, [{"x": 0, "y": 0, "width": 256, "height": 256}])

    def test_many_dirty_tiles_fall_back_to_a_keyframe(self):
        before = frame_bytes(256, 256)
        after = before
        for x in range(0, 256, 16):
            for y in range(0, 256, 16):
                if (x // 16 + y // 16) % 2 == 0:
                    after = paint(after, 256, x, y, 16, 16, 120)
        kind, rects = tiles.frame_plan(before, after, 256, 256, tile=16)
        self.assertEqual(kind, "keyframe")
        self.assertEqual(rects, [{"x": 0, "y": 0, "width": 256, "height": 256}])

    def test_a_widespread_change_falls_back_to_a_keyframe(self):
        before = frame_bytes(64, 64)
        after = paint(before, 64, 0, 0, 64, 40, 9)
        kind, _ = tiles.frame_plan(before, after, 64, 64, tile=16)
        self.assertEqual(kind, "keyframe")

    def test_a_resized_frame_is_a_keyframe(self):
        kind, _ = tiles.frame_plan(frame_bytes(32, 32), frame_bytes(64, 48), 64, 48)
        self.assertEqual(kind, "keyframe")


class _StubImage:
    """Minimal stand-in for a PIL image: only what ``pack`` touches."""

    def __init__(self, width, height):
        self.size = (width, height)

    def crop(self, box):
        return ("crop", box)


class PackTest(unittest.TestCase):
    def test_offsets_and_lengths_line_up(self):
        rects = [tiles.rect(0, 0, 16, 16), tiles.rect(32, 32, 16, 16)]
        body, entries = tiles.pack(_StubImage(64, 64), rects, lambda part: bytes([part[1][0], part[1][1]]))
        self.assertEqual([e["offset"] for e in entries], [0, 2])
        self.assertEqual([e["length"] for e in entries], [2, 2])
        self.assertEqual(len(body), 4)
        self.assertEqual(entries[1]["y"], 32)

    def test_an_unencodable_tile_aborts_the_plan(self):
        body, entries = tiles.pack(_StubImage(64, 64), [tiles.rect(0, 0, 16, 16)], lambda part: b"")
        self.assertIsNone(body)
        self.assertEqual(entries, [])


class _FakeImage:
    """Stands in for the captured frame inside ``_tile_payload``."""

    def __init__(self, width, height, buffer):
        self._width, self._height, self._buffer = width, height, buffer

    def convert(self, mode):
        self.mode = mode
        return self

    @property
    def size(self):
        return (self._width, self._height)

    def tobytes(self):
        return self._buffer

    def crop(self, box):
        return box


class FrameHookTest(unittest.TestCase):
    """The turbo payload must satisfy the viewer's frame contract.

    Round 1 review: the turbo return lacked width/height/rect/payload_length,
    its frame id was not registered in the frame history, and an empty
    after_frame still produced a delta for a client that never received the
    first frame.
    """

    WIDTH = HEIGHT = 512

    def setUp(self):
        self.calls = []
        self.original = session_module.jpeg_bytes

        def encode(part, max_bytes=None):
            self.calls.append(part)
            return b"\xff\xd8TILE"

        session_module.jpeg_bytes = encode
        self.sess = types.SimpleNamespace(
            view_revision="view-1", display_revision="display-one", frames=0,
            frame_history=collections.OrderedDict(), last_capture=0.0,
            last_profile=None, last_frame_bytes=0, tile_frame_id="", tile_view="view-1")
        self.controller = types.SimpleNamespace(guard=threading.RLock(), clock=lambda: 1.5,
                                                sessions={"session-one": self.sess})

    def tearDown(self):
        session_module.jpeg_bytes = self.original

    def hook(self, image, after="", view_revision="view-1"):
        rect = {"x": 0, "y": 0, "width": self.WIDTH, "height": self.HEIGHT}
        return session_module.DesktopController._tile_payload(
            self.controller, "session-one", self.sess, image, after, 1.0, "standard",
            view_revision, ["monitor-1"], rect, [])

    def test_the_first_capture_is_a_keyframe_and_repeats_are_unchanged(self):
        buffer = frame_bytes(self.WIDTH, self.HEIGHT)
        first = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, buffer))
        self.assertIsNotNone(first)
        self.assertEqual(first["meta"]["encoding"], "keyframe")
        self.assertEqual(first["meta"]["patches"][0]["width"], self.WIDTH)
        self.assertEqual(first["meta"]["view_revision"], "view-1")
        self.assertEqual(first["patch_body_b64"], base64.b64encode(b"\xff\xd8TILE").decode())
        repeat = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, buffer),
                           after=first["meta"]["frame_id"])
        # Round 3 review: a static picture used to drop out of turbo (None sent
        # the caller back to classic), which threw away the delta baseline.
        self.assertEqual(repeat["meta"]["encoding"], "unchanged")
        self.assertEqual(repeat["meta"]["frame_id"], first["meta"]["frame_id"])
        self.assertEqual(repeat["meta"]["patches"], [])
        self.assertNotIn("patch_body_b64", repeat)
        # The static answer keeps the baseline, so the next small change is a
        # delta of the confirmed frame instead of another keyframe.
        moved = paint(buffer, self.WIDTH, 4, 4, 8, 8, 200)
        resumed = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, moved),
                            after=repeat["meta"]["frame_id"])
        self.assertEqual(resumed["meta"]["encoding"], "tiles")

    def test_a_second_change_emits_only_the_dirty_tile(self):
        before = frame_bytes(self.WIDTH, self.HEIGHT)
        first = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, before))
        after = paint(before, self.WIDTH, 4, 4, 8, 8, 200)
        self.calls.clear()
        result = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, after),
                           after=first["meta"]["frame_id"])
        self.assertEqual(result["meta"]["encoding"], "tiles")
        self.assertEqual(len(result["meta"]["patches"]), 1)
        self.assertEqual(result["meta"]["patches"][0]["width"], 256)
        self.assertEqual(result["meta"]["patches"][0]["height"], 256)

    def test_meta_keeps_the_geometry_and_the_payload_length_the_viewer_checks(self):
        buffer = frame_bytes(self.WIDTH, self.HEIGHT)
        result = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, buffer))
        meta = result["meta"]
        for key in ("frame_id", "view_revision", "display_revision", "display_ids",
                    "width", "height", "rect", "encoding", "patches", "payload_length"):
            self.assertIn(key, meta)
        self.assertEqual(meta["width"], self.WIDTH)
        self.assertEqual(meta["height"], self.HEIGHT)
        self.assertEqual(meta["rect"]["width"], self.WIDTH)
        body = base64.b64decode(result["patch_body_b64"])
        self.assertEqual(meta["payload_length"], len(body))
        self.assertNotIn("patch_body", result)

    def test_the_frame_is_registered_in_the_input_frame_history(self):
        buffer = frame_bytes(self.WIDTH, self.HEIGHT)
        result = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, buffer))
        frame_id = result["meta"]["frame_id"]
        self.assertIn(frame_id, self.sess.frame_history)
        self.assertEqual(self.sess.frame_history[frame_id][1]["width"], self.WIDTH)

    def test_a_stale_or_empty_after_frame_yields_a_keyframe_not_a_delta(self):
        before = frame_bytes(self.WIDTH, self.HEIGHT)
        first = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, before))
        after = paint(before, self.WIDTH, 4, 4, 8, 8, 200)
        # The client never acknowledged the first frame: an empty after_frame
        # must not be answered with a delta it cannot apply.
        missed = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, after), after="")
        self.assertEqual(missed["meta"]["encoding"], "keyframe")
        unknown = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, after), after="frame-unknown-9")
        self.assertEqual(unknown["meta"]["encoding"], "keyframe")
        # Another view also invalidates the baseline.
        self.sess.view_revision = "view-2"
        other = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, after),
                          after=first["meta"]["frame_id"], view_revision="view-2")
        self.assertEqual(other["meta"]["encoding"], "keyframe")

    def test_a_capture_that_outlived_a_view_switch_is_refused(self):
        """Round 3 review: the classic branch refused a stale capture, turbo did not."""
        before = frame_bytes(self.WIDTH, self.HEIGHT)
        self.hook(_FakeImage(self.WIDTH, self.HEIGHT, before))
        # The capture was started on view-1 and the user switched to view-2 while
        # it was still running; answering with the old picture is not allowed.
        self.sess.view_revision = "view-2"
        with self.assertRaises(session_module.DesktopError) as caught:
            self.hook(_FakeImage(self.WIDTH, self.HEIGHT, before), view_revision="view-1")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "desktop_view_changed")

    def test_a_bundle_over_the_receiver_budget_falls_back_to_a_keyframe(self):
        """Round 3 review: the viewer caps the whole payload, not one tile."""
        def bulky(part, max_bytes=None):
            self.calls.append(part)
            return b"\xff\xd8" + b"x" * 400_000

        session_module.jpeg_bytes = bulky
        # Restore the module-level encoder this fixture installed, not the bulky
        # one, so later tests in the session still get real JPEG bytes.
        self.addCleanup(setattr, session_module, "jpeg_bytes", self.original)
        before = frame_bytes(self.WIDTH, self.HEIGHT)
        first = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, before))
        self.assertEqual(first["meta"]["encoding"], "keyframe")
        # Three dirty tiles of 400 KiB each are 1.2 MiB: over the 512 KiB frame
        # budget, so the answer has to be one keyframe that fits it.
        after = frame_bytes(self.WIDTH, self.HEIGHT)
        after = paint(after, self.WIDTH, 0, 0, 8, 8, 200)
        after = paint(after, self.WIDTH, 300, 0, 8, 8, 210)
        after = paint(after, self.WIDTH, 0, 300, 8, 8, 220)
        result = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, after),
                           after=first["meta"]["frame_id"])
        self.assertEqual(result["meta"]["encoding"], "keyframe")
        self.assertEqual(len(result["meta"]["patches"]), 1)
        self.assertLessEqual(result["meta"]["payload_length"], session_module.MAX_FRAME_BYTES)
        # The baseline only moves once the frame is known to be sendable, so the
        # following delta is measured against this keyframe.
        again = self.hook(_FakeImage(self.WIDTH, self.HEIGHT, after),
                          after=result["meta"]["frame_id"])
        self.assertEqual(again["meta"]["encoding"], "unchanged")


if __name__ == "__main__":
    unittest.main()
