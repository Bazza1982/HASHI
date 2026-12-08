"""Bounded Windows clipboard bridge for the manual-desktop channel.

Text, CF_DIB pictures and CF_HDROP files travel over the existing
authenticated, leased Remote Desktop path; this module only moves clipboard
payloads and keeps every one of them sized. Any Windows failure surfaces as a
typed DesktopError, so a hostile or wedged clipboard can never take the Worker
down.
"""
from __future__ import annotations

import base64
import ctypes
import io
import os
import struct
from ctypes import wintypes as W

from orchestrator.desktop_contract import (
    DesktopError,
    MAX_CLIPBOARD_IMAGE_BYTES,
    MAX_CLIPBOARD_TEXT,
)

CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
#: A 4K picture at 32bpp is ~33 MB; anything past this is not a clipboard picture.
MAX_DIB_BYTES = 64 * 1024 * 1024
MAX_DIB_SIDE = 8192
MAX_HDROP_PATHS = 64
BITMAPINFOHEADER = struct.Struct("<IiiHHIIiiII")
#: A V4 header carries the colour masks inside itself; a 40-byte one does not.
BITMAPV4_HEADER = 108
CHANNEL_MASKS = struct.Struct("<III")
#: Which band of a raw BGR/BGRA reading each byte offset lands in.
_BYTE_BANDS = {3: {0: 2, 1: 1, 2: 0}, 4: {0: 2, 1: 1, 2: 0, 3: 3}}
DROPFILES = struct.Struct("<IiiII")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8"


def _win32():
    if os.name != "nt":
        raise DesktopError("desktop_platform_unsupported", 501)
    from . import win32
    return win32


def _bind(win32):
    user32, kernel32 = win32.user32, win32.kernel32
    user32.IsClipboardFormatAvailable.argtypes = [W.UINT]
    user32.IsClipboardFormatAvailable.restype = W.BOOL
    kernel32.GlobalSize.argtypes = [W.HANDLE]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalFree.argtypes = [W.HANDLE]
    kernel32.GlobalFree.restype = W.HANDLE
    return user32, kernel32


def picture_bytes(picture: bytes) -> bytes:
    """Validate and bound a PNG/JPEG payload before it touches the clipboard."""
    if not isinstance(picture, (bytes, bytearray)) or not picture:
        raise DesktopError("desktop_clipboard_invalid_image")
    picture = bytes(picture)
    if len(picture) > MAX_CLIPBOARD_IMAGE_BYTES:
        raise DesktopError("desktop_clipboard_too_large", 413)
    if not picture.startswith((PNG_MAGIC, JPEG_MAGIC)):
        raise DesktopError("desktop_clipboard_invalid_image")
    return picture


def dib_bytes(picture: bytes) -> bytes:
    """Convert a PNG/JPEG picture to a bottom-up 32bpp CF_DIB payload."""
    from PIL import Image

    with Image.open(io.BytesIO(picture_bytes(picture))) as image:
        image.load()
        if not 0 < image.width <= MAX_DIB_SIDE or not 0 < image.height <= MAX_DIB_SIDE:
            raise DesktopError("desktop_clipboard_invalid_image")
        rgb = image.convert("RGB")
        width, height = rgb.size
        if width * height * 4 > MAX_DIB_BYTES:
            raise DesktopError("desktop_clipboard_too_large", 413)
        # CF_DIB rows run bottom-up and 32bpp BI_RGB is BGRX per pixel.
        pixels = rgb.transpose(Image.FLIP_TOP_BOTTOM).tobytes("raw", "BGRX")
    header = BITMAPINFOHEADER.pack(BITMAPINFOHEADER.size, width, height, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    return header + pixels


def hdrop_bytes(paths) -> bytes:
    """CF_HDROP payload: DROPFILES header plus wide, double-null-terminated paths."""
    if not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= MAX_HDROP_PATHS:
        raise DesktopError("desktop_clipboard_invalid_file")
    body = bytearray()
    for path in paths:
        if not isinstance(path, str) or "\0" in path or not 1 <= len(path) <= 260 or not os.path.isabs(path):
            raise DesktopError("desktop_clipboard_invalid_file")
        body += path.encode("utf-16-le") + b"\x00\x00"
    body += b"\x00\x00"
    return DROPFILES.pack(DROPFILES.size, 0, 0, 0, 1) + bytes(body)


def _dib_layout(size: int, compression: int, bits: int, dib: bytes) -> tuple[int, tuple[int, int, int]]:
    """Pixel offset and colour masks; BI_BITFIELDS keeps its masks outside a 40-byte header."""
    if compression == 3 and size == BITMAPINFOHEADER.size:
        if len(dib) < size + CHANNEL_MASKS.size:
            raise DesktopError("desktop_clipboard_failed", 502)
        return size + CHANNEL_MASKS.size, CHANNEL_MASKS.unpack_from(dib, size)
    if compression == 3 and size >= BITMAPV4_HEADER:
        return size, CHANNEL_MASKS.unpack_from(dib, 40)
    if compression != 3:
        # BI_RGB: no masks and BGR(X) bytes, which is what these masks name.
        return size, (0x00FF0000, 0x0000FF00, 0x000000FF)
    raise DesktopError("desktop_clipboard_failed", 502)


def _channel_band(mask: int, bits: int) -> int:
    """Which band of a BGR/BGRA reading holds the channel a mask names."""
    shift = (mask & -mask).bit_length() - 1 if mask else 0
    if not mask or shift % 8 or mask != 0xFF << shift or shift // 8 not in _BYTE_BANDS[bits // 8]:
        # Sub-byte layouts (10-bit HDR and friends) are outside the contract.
        raise DesktopError("desktop_clipboard_failed", 502)
    return _BYTE_BANDS[bits // 8][shift // 8]


def png_from_dib(dib: bytes) -> tuple[bytes, int, int]:
    """Re-encode a Windows DIB (24/32bpp, either row order) as PNG."""
    if not isinstance(dib, (bytes, bytearray)) or len(dib) < BITMAPINFOHEADER.size:
        raise DesktopError("desktop_clipboard_failed", 502)
    size, width, height, planes, bits, compression, _image_size, _x, _y, _colours, _important = \
        BITMAPINFOHEADER.unpack_from(dib)
    if planes != 1 or compression not in {0, 3} or bits not in {24, 32}:
        raise DesktopError("desktop_clipboard_failed", 502)
    top_down = height < 0
    height = abs(height)
    if not 0 < width <= MAX_DIB_SIDE or not 0 < height <= MAX_DIB_SIDE or width * height * 4 > MAX_DIB_BYTES:
        raise DesktopError("desktop_clipboard_too_large", 413)
    offset, masks = _dib_layout(size, compression, bits, dib)
    stride = ((width * bits + 31) // 32) * 4
    if offset + stride * height > len(dib):
        raise DesktopError("desktop_clipboard_failed", 502)
    from PIL import Image

    # Read the bytes as an untouched band set, then pick each colour by its
    # mask: BI_BITFIELDS may order the channels any way it likes.
    image = Image.frombuffer("RGBA" if bits == 32 else "RGB", (width, height), dib[offset:], "raw",
                             "BGRA" if bits == 32 else "BGR", stride, 1 if top_down else -1)
    bands = image.split()
    image = Image.merge("RGB", tuple(bands[_channel_band(mask, bits)] for mask in masks))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue(), width, height


def hdrop_names(payload: bytes) -> list[str]:
    """File names of a CF_HDROP payload; never the payload itself."""
    if not isinstance(payload, (bytes, bytearray)) or len(payload) < DROPFILES.size:
        raise DesktopError("desktop_clipboard_failed", 502)
    _p, _x, _y, _nc, wide = DROPFILES.unpack_from(payload)
    if not wide:
        raise DesktopError("desktop_clipboard_failed", 502)
    text = bytes(payload[DROPFILES.size:]).decode("utf-16-le", errors="replace")
    return [os.path.basename(part) for part in text.split("\0") if part][:MAX_HDROP_PATHS]


def _set(win32, fmt: int, payload: bytes) -> None:
    user32, kernel32 = _bind(win32)
    handle = kernel32.GlobalAlloc(win32.GMEM_MOVEABLE | win32.GMEM_ZEROINIT, len(payload))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ctypes.memmove(pointer, payload, len(payload))
    finally:
        kernel32.GlobalUnlock(handle)
    try:
        with win32._open_clipboard():
            if not user32.EmptyClipboard() or not user32.SetClipboardData(fmt, handle):
                raise ctypes.WinError(ctypes.get_last_error())
    except Exception:
        # Only ours until SetClipboardData takes ownership.
        kernel32.GlobalFree(handle)
        raise


def _get(kernel32, fmt: int) -> bytes:
    handle = _win32().user32.GetClipboardData(fmt)
    if not handle:
        return b""
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        return b""
    try:
        size = kernel32.GlobalSize(handle)
        if not 0 < size <= MAX_DIB_BYTES:
            raise DesktopError("desktop_clipboard_too_large", 413)
        return ctypes.string_at(pointer, size)
    finally:
        kernel32.GlobalUnlock(handle)


def write_text(text: str) -> None:
    if not isinstance(text, str) or not 1 <= len(text) <= MAX_CLIPBOARD_TEXT or "\0" in text:
        raise DesktopError("desktop_clipboard_invalid_text")
    win32 = _win32()
    _set(win32, win32.CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))


def write_picture(picture: bytes) -> None:
    payload = dib_bytes(picture)
    win32 = _win32()
    _set(win32, CF_DIB, payload)


def write_files(paths) -> None:
    payload = hdrop_bytes(list(paths))
    win32 = _win32()
    _set(win32, CF_HDROP, payload)


def _picture_result(dib: bytes) -> dict:
    png, width, height = png_from_dib(dib)
    if len(png) > MAX_CLIPBOARD_IMAGE_BYTES:
        return {"kind": "too_large", "bytes": len(png)}
    return {"kind": "image", "mime": "image/png",
            "image_base64": base64.b64encode(png).decode("ascii"),
            "width": width, "height": height}


def read() -> dict:
    """Read the remote clipboard: picture first, then text, then file names."""
    win32 = _win32()
    user32, kernel32 = _bind(win32)
    with win32._open_clipboard():
        if user32.IsClipboardFormatAvailable(CF_DIB):
            dib = _get(kernel32, CF_DIB)
            if dib:
                return _picture_result(dib)
        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            raw = _get(kernel32, CF_UNICODETEXT)
            if raw:
                text = raw.decode("utf-16-le", errors="replace").split("\0", 1)[0]
                if text:
                    return {"kind": "text", "text": text}
        if user32.IsClipboardFormatAvailable(CF_HDROP):
            payload = _get(kernel32, CF_HDROP)
            if payload:
                names = hdrop_names(payload)
                if names:
                    return {"kind": "files", "files": names}
    return {"kind": "empty"}
