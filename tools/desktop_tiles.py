"""Tile planning for the source-side patch transport.

Pure functions only: no ctypes, no Win32, no I/O. The caller hands in raw RGB
frames; this module decides which rectangles changed and lays the encoded
tiles out in one binary body that the Workbench ``sourceSide`` channel already
knows how to splice.

Keeping the decision here (and not inside the capture path) is deliberate: it
can be unit-tested on any platform with plain bytes.
"""

from __future__ import annotations

KEYFRAME_MAX_PATCHES = 24
KEYFRAME_MAX_COVERAGE = 0.6
DEFAULT_TILE = 256


def rect(x, y, width, height):
    return {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}


def plan_patches(previous, current, width, height, tile=DEFAULT_TILE):
    """Changed tile rectangles between two RGB frames.

    ``previous``/``current`` are packed ``width*height*3`` RGB byte strings.
    A missing or size-mismatched ``previous`` yields the whole frame, which is
    how a fresh viewer gets its first keyframe.
    """
    if not width or not height:
        return []
    stride = width * 3
    expected = stride * height
    if not current or len(current) != expected:
        return []
    if not previous or len(previous) != expected:
        return [rect(0, 0, width, height)]
    tile = max(16, int(tile or DEFAULT_TILE))
    found = []
    for top in range(0, height, tile):
        rows = min(tile, height - top)
        base = top * stride
        block = rows * stride
        prev_block = previous[base:base + block]
        cur_block = current[base:base + block]
        if prev_block == cur_block:
            continue
        for left in range(0, width, tile):
            cols = min(tile, width - left)
            span = cols * 3
            for row in range(rows):
                off = row * stride + left * 3
                if cur_block[off:off + span] != prev_block[off:off + span]:
                    found.append(rect(left, top, cols, rows))
                    break
    return found


def coverage(rects, width, height):
    """Fraction of the frame covered by ``rects``."""
    if not rects or not width or not height:
        return 0.0
    area = sum(r["width"] * r["height"] for r in rects)
    return min(1.0, area / float(width * height))


def frame_plan(previous, current, width, height, tile=DEFAULT_TILE):
    """Decide the wire shape for one capture.

    Returns ``(kind, rects)`` where kind is ``"unchanged"``, ``"keyframe"`` or
    ``"tiles"``. Tiles deliberately fall back to a keyframe whenever there are
    too many of them, they cover most of the frame, or the frame is new: one
    big JPEG beats two dozen tiny ones.
    """
    rects = plan_patches(previous, current, width, height, tile)
    if not rects:
        return "unchanged", []
    whole = len(rects) == 1 and rects[0]["width"] == width and rects[0]["height"] == height
    if whole or len(rects) > KEYFRAME_MAX_PATCHES or coverage(rects, width, height) > KEYFRAME_MAX_COVERAGE:
        return "keyframe", [rect(0, 0, width, height)]
    return "tiles", rects


def pack(image, rects, encode):
    """Encode each rectangle and concatenate them into one body.

    ``encode`` takes a cropped image and returns bytes (or a falsy value to
    abort). Returns ``(body, entries)`` where each entry carries the rectangle
    plus its ``offset``/``length`` inside ``body`` — the shape the browser
    already slices on.
    """
    body = bytearray()
    entries = []
    for item in rects:
        box = (item["x"], item["y"], item["x"] + item["width"], item["y"] + item["height"])
        data = encode(image.crop(box))
        if not data:
            return None, []
        entries.append(dict(item, offset=len(body), length=len(data), mime="image/jpeg"))
        body.extend(data)
    return bytes(body), entries
