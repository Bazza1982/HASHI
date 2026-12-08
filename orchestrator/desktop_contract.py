"""Client-neutral, bounded manual desktop contract (Functions; no model calls)."""
from __future__ import annotations

import base64
import math
import re
from collections.abc import Mapping

from orchestrator.desktop_keys import KEY_NAMES

VERSION = 1
ACTIONS = frozenset({"desktop_info", "desktop_frame", "desktop_view", "desktop_control", "desktop_input", "desktop_close",
                     # Clipboard transfer rides the same session, lease and transport.
                     "desktop_clipboard_push", "desktop_clipboard_file", "desktop_clipboard_pull"})
CLIPBOARD_ACTIONS = frozenset({"desktop_clipboard_push", "desktop_clipboard_file", "desktop_clipboard_pull"})
# Optional extensions must not make older desktop Workers undiscoverable.
SUPPORTED_ACTIONS = ACTIONS | {"desktop_previews"}
PREVIEW_MAX_DISPLAYS = 4
PREVIEW_MAX_BYTES = 40 * 1024
PREVIEW_INTERVAL = 2.0
PREVIEW_TTL_MS = 4000
PIN_FIELDS = ("instance_id", "capability_id", "device_id", "user_session_id", "worker_generation")
MAX_FRAME_BYTES = 512 * 1024

# Frame wire shapes shared with the Workbench source-side transport.
FRAME_ENCODING_KEYFRAME = "keyframe"
FRAME_ENCODING_TILES = "tiles"
FRAME_ENCODING_UNCHANGED = "unchanged"
ENGINE_TURBO_TILES = "turbo_tiles"
#: Tier 2 engine: hardware H.264/HEVC over the same authenticated channel.
ENGINE_GPU_VIDEO = "gpu_video"
#: Frame encoding a ``gpu_video`` reply carries (the viewer decodes it).
FRAME_ENCODING_VIDEO = "video"
ULTRA_FRAME_BYTES = 256 * 1024
ULTRA_BYTES_PER_SECOND = 4 * 1024 * 1024
MAX_TEXT = 4096
#: Clipboard payload caps. The worker request body is 16 MB and every chunk
#: below base64-encodes to well under it, so a 50 MB file never arrives in one
#: JSON body.
MAX_CLIPBOARD_TEXT = 256 * 1024
MAX_CLIPBOARD_IMAGE_BYTES = 10 * 1024 * 1024
MAX_CLIPBOARD_FILE_BYTES = 50 * 1024 * 1024
CLIPBOARD_CHUNK_BYTES = 4 * 1024 * 1024
CLIPBOARD_MIME = frozenset({"image/png", "image/jpeg"})
CLIPBOARD_UPLOAD_TTL = 600.0
MAX_CLIPBOARD_NAME = 100
CLIPBOARD_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
)
CLIPBOARD_PNG = b"\x89PNG\r\n\x1a\n"
CLIPBOARD_JPEG = b"\xff\xd8"
CONTROL_TTL = 30.0
SESSION_TTL = 600.0
IDLE_RESET_SECONDS = 30.0
FRAME_INTERVAL_SECONDS = {"standard": (0.5, 2.0), "smooth": (1 / 20, 0.5), "ultra_smooth": (1 / 30, 0.5)}
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$")


class DesktopError(ValueError):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code, self.status = code, status

    def projection(self):
        windows = {"desktop_locked", "desktop_input_failed", "desktop_displays_unavailable", "desktop_platform_unsupported",
                   "desktop_clipboard_invalid_image", "desktop_clipboard_invalid_name",
                   "desktop_clipboard_invalid_file", "desktop_clipboard_failed",
                   "desktop_capture_unavailable", "desktop_capture_failed", "desktop_capture_busy",
                   "desktop_frame_too_large", "desktop_invalid_frame", "desktop_invalid_size", "desktop_stale_frame",
                   "desktop_display_changed", "desktop_control_busy", "desktop_session_expired"}
        transport = {"desktop_outcome_unknown"}
        worker = {"desktop_worker_failed", "desktop_worker_unavailable", "desktop_secure_host_unavailable",
                  "desktop_session_limit", "desktop_clipboard_unsupported"}
        retryable = {
            "desktop_locked", "desktop_worker_unavailable", "desktop_capture_busy",
            "desktop_session_expired", "desktop_display_changed", "desktop_target_changed",
            "desktop_capture_unavailable", "desktop_capture_failed", "desktop_frame_too_large",
            "desktop_invalid_frame", "desktop_frame_codec_mismatch",
            "desktop_invalid_size", "desktop_stale_frame",
            "desktop_control_busy", "desktop_worker_failed", "desktop_secure_host_unavailable",
            "desktop_session_limit", "desktop_outcome_unknown",
            "desktop_clipboard_unsupported",
        }
        layer = ("windows" if self.code in windows else "transport" if self.code in transport
                 else "worker" if self.code in worker else "hashi")
        return {"error_code": self.code, "reason": self.code, "layer": layer, "retryable": self.code in retryable}


def identifier(value, field="id") -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise DesktopError(f"desktop_invalid_{field}")
    return value


def fields(value, allowed, required=()) -> dict:
    if not isinstance(value, Mapping) or set(value) - set(allowed) or set(required) - set(value):
        raise DesktopError("desktop_invalid_fields")
    return dict(value)


def integer(value, low, high) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise DesktopError("desktop_invalid_number")
    return value


def unit(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise DesktopError("desktop_invalid_coordinate")
    return float(value)


def frame_interval_seconds(profile, *, idle: bool) -> float:
    if not isinstance(profile, str) or profile not in FRAME_INTERVAL_SECONDS:
        raise DesktopError("desktop_invalid_refresh_profile")
    return FRAME_INTERVAL_SECONDS[profile][int(idle)]


def preview_options(value) -> dict:
    v = fields(value, {"display_ids", "display_revision"}, {"display_ids", "display_revision"})
    ids = v["display_ids"]
    if not isinstance(ids, list) or not 1 <= len(ids) <= PREVIEW_MAX_DISPLAYS:
        raise DesktopError("desktop_invalid_display")
    if any(not isinstance(item, str) or not 1 <= len(item) <= 128 for item in ids):
        raise DesktopError("desktop_invalid_display")
    if len(set(ids)) != len(ids):
        raise DesktopError("desktop_invalid_display")
    return {"display_ids": list(ids), "display_revision": identifier(v["display_revision"], "display_revision")}


def view_options(value) -> dict:
    v = fields(value, {"display_id", "display_ids", "small", "crop", "sequence"})
    single, multiple = "display_id" in v, "display_ids" in v
    if single == multiple:
        raise DesktopError("desktop_invalid_display")
    if single:
        if not isinstance(v["display_id"], str) or not 1 <= len(v["display_id"]) <= 128:
            raise DesktopError("desktop_invalid_display")
        selection = {"display_id": v["display_id"]}
    else:
        display_ids = v["display_ids"]
        if not isinstance(display_ids, list) or not 1 <= len(display_ids) <= 16:
            raise DesktopError("desktop_invalid_display")
        if any(not isinstance(display_id, str) or not 1 <= len(display_id) <= 128 for display_id in display_ids):
            raise DesktopError("desktop_invalid_display")
        if len(set(display_ids)) != len(display_ids):
            raise DesktopError("desktop_invalid_display")
        # Selection order is presentation-only. Canonicalizing it keeps one
        # stable view revision for the same set of physical displays.
        selection = {"display_ids": sorted(display_ids)}
    if "small" in v and not isinstance(v["small"], bool):
        raise DesktopError("desktop_invalid_size")
    crop = v.get("crop") or {"x": 0, "y": 0, "width": 1, "height": 1}
    crop = fields(crop, {"x", "y", "width", "height"}, {"x", "y", "width", "height"})
    crop = {k: unit(n) for k, n in crop.items()}
    if crop["width"] < .05 or crop["height"] < .05 or crop["x"] + crop["width"] > 1.000001 or crop["y"] + crop["height"] > 1.000001:
        raise DesktopError("desktop_invalid_crop")
    sequence = {"sequence": integer(v["sequence"], 1, 2**53 - 1)} if "sequence" in v else {}
    return {**selection, "small": v.get("small", False), "crop": crop, **sequence}


def validate_input(value) -> dict:
    v = fields(value, {"seq", "kind", "x", "y", "button", "key", "text", "delta", "horizontal", "frame_id", "view_revision"}, {"seq", "kind"})
    integer(v["seq"], 1, 2**53 - 1)
    kind = v["kind"]
    if kind not in {"move", "down", "up", "wheel", "key_down", "key_up", "text", "reset"}:
        raise DesktopError("desktop_invalid_input")
    if kind in {"move", "down", "wheel"}:
        v["x"], v["y"] = unit(v.get("x")), unit(v.get("y"))
    if kind in {"down", "up"} and v.get("button") not in {"left", "right", "middle"}:
        raise DesktopError("desktop_invalid_button")
    if kind in {"key_down", "key_up"}:
        key = v.get("key")
        # Physical windows keys only. One shared table keeps acceptance and
        # injection in step; layout/IME characters travel as "text" instead.
        if not isinstance(key, str) or key not in KEY_NAMES:
            raise DesktopError("desktop_invalid_key")
    if kind == "text":
        text = v.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= MAX_TEXT or "\0" in text or any(0xD800 <= ord(c) <= 0xDFFF for c in text):
            raise DesktopError("desktop_invalid_text")
    if kind == "wheel":
        integer(v.get("delta"), -1200, 1200)
        if not isinstance(v.get("horizontal", False), bool):
            raise DesktopError("desktop_invalid_wheel")
    # Releases always remain possible, including with an expired frame.
    if kind not in {"reset", "up", "key_up"}:
        identifier(v.get("frame_id"), "frame")
        identifier(v.get("view_revision"), "view_revision")
    return v


def clipboard_text(value) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_CLIPBOARD_TEXT or "\0" in value:
        raise DesktopError("desktop_clipboard_invalid_text")
    return value


def clipboard_image(value) -> tuple[bytes, str]:
    """Decode a bounded base64 picture; the declared MIME must match the bytes."""
    if not isinstance(value, Mapping):
        raise DesktopError("desktop_clipboard_invalid_image")
    raw, mime = value.get("image_base64"), value.get("mime")
    if not isinstance(raw, str) or not raw or not isinstance(mime, str) or mime not in CLIPBOARD_MIME:
        raise DesktopError("desktop_clipboard_invalid_mime")
    try:
        data = base64.b64decode(raw, validate=True)
    except (ValueError, TypeError) as exc:
        raise DesktopError("desktop_clipboard_invalid_image") from exc
    if not data:
        raise DesktopError("desktop_clipboard_invalid_image")
    if len(data) > MAX_CLIPBOARD_IMAGE_BYTES:
        raise DesktopError("desktop_clipboard_too_large", 413)
    magic = CLIPBOARD_PNG if mime == "image/png" else CLIPBOARD_JPEG
    if not data.startswith(magic):
        raise DesktopError("desktop_clipboard_invalid_image")
    return data, mime


def clipboard_chunk(value) -> bytes:
    if not isinstance(value, str) or not value:
        raise DesktopError("desktop_clipboard_invalid_chunk")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise DesktopError("desktop_clipboard_invalid_chunk") from exc
    if not 0 < len(data) <= CLIPBOARD_CHUNK_BYTES:
        raise DesktopError("desktop_clipboard_invalid_chunk")
    return data


def clipboard_name(value) -> str:
    """One plain file name: no separators, no device names, no trailing dot/space."""
    if not isinstance(value, str):
        raise DesktopError("desktop_clipboard_invalid_name")
    name = value.strip()
    if not 1 <= len(name) <= MAX_CLIPBOARD_NAME or name in {".", ".."}:
        raise DesktopError("desktop_clipboard_invalid_name")
    if any(character in name for character in '/\\:*?"<>|') or any(ord(character) < 32 for character in name):
        raise DesktopError("desktop_clipboard_invalid_name")
    if name[-1] in {" ", "."} or name.split(".")[0].upper() in CLIPBOARD_RESERVED_NAMES:
        raise DesktopError("desktop_clipboard_invalid_name")
    return name
# HASHI-Fingerprint: hfp_40c7676608e5406991bded622208b0fc
