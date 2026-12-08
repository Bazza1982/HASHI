"""Unit coverage for the source-side tile planner and its frame hook.

Everything here is pure CPU: packed RGB bytes and a stub encoder, so the file
runs on any platform. The frame-hook cases prove the two behaviours that keep
the classic transport untouched: a fresh capture is a full keyframe, and an
unchanged screen produces no payload at all.
"""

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
    def setUp(self):
        self.calls = []
        self.original = session_module.jpeg_bytes

        def encode(part, max_bytes=None):
            self.calls.append(part)
            return b"\xff\xd8TILE"

        session_module.jpeg_bytes = encode

    def tearDown(self):
        session_module.jpeg_bytes = self.original

    def hook(self, sess, image):
        return session_module.DesktopController._tile_payload(types.SimpleNamespace(), sess, image)

    def test_the_first_capture_is_a_keyframe_and_repeats_are_unchanged(self):
        sess = types.SimpleNamespace(view_revision="view-1")
        buffer = frame_bytes(512, 512)
        first = self.hook(sess, _FakeImage(512, 512, buffer))
        self.assertIsNotNone(first)
        self.assertEqual(first["meta"]["encoding"], "keyframe")
        self.assertEqual(first["meta"]["patches"][0]["width"], 512)
        self.assertEqual(first["patch_body"], b"\xff\xd8TILE")
        self.assertEqual(first["meta"]["view_revision"], "view-1")
        self.assertIsNone(self.hook(sess, _FakeImage(512, 512, buffer)))

    def test_a_second_change_emits_only_the_dirty_tile(self):
        sess = types.SimpleNamespace(view_revision="view-1")
        before = frame_bytes(512, 512)
        self.hook(sess, _FakeImage(512, 512, before))
        after = paint(before, 512, 4, 4, 8, 8, 200)
        self.calls.clear()
        result = self.hook(sess, _FakeImage(512, 512, after))
        self.assertEqual(result["meta"]["encoding"], "tiles")
        self.assertEqual(len(result["meta"]["patches"]), 1)
        self.assertEqual(result["meta"]["patches"][0]["width"], 256)
        self.assertEqual(result["meta"]["patches"][0]["height"], 256)
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
