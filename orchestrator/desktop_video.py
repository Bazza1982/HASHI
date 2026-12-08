"""Tier 2 (``gpu_video``) negotiation between the viewer and the capture worker.

The card's Tier 2 engine streams a hardware-encoded H.264/HEVC byte stream over
the existing authenticated desktop WebSocket and decodes it in the browser with
``WebCodecs``. This module owns the *decision*, not the encoder:

* which codec the pair can agree on (viewer decoders ∩ hardware encoders),
* the low-latency encoder settings that go with it, and
* the deterministic degradation path (``turbo_tiles``) plus the reason, so the
  API never forwards an engine the worker cannot serve and the viewer never
  shows a blank screen.

The capture worker's encoder itself is not implemented in this tree yet; until
it advertises support, :func:`encode_pipeline_ready` answers ``False`` and every
``gpu_video`` request degrades with ``encoder_side_not_ready`` instead of
pretending to stream. That keeps ``classic``/``turbo_tiles`` untouched while the
protocol half of 2a is already exercised end to end.
"""

from __future__ import annotations

import re
import subprocess
import threading

from .desktop_contract import ENGINE_GPU_VIDEO, ENGINE_TURBO_TILES

ENGINE_CLASSIC = "classic"
ENGINES = (ENGINE_CLASSIC, ENGINE_TURBO_TILES, ENGINE_GPU_VIDEO)

CODEC_H264 = "h264"
CODEC_HEVC = "hevc"

#: Decoder tokens a browser advertises through ``video.decoders``. Profile
#: suffixes (``avc1.42E01E``) name the same decoder family, so only the family
#: token is compared.
DECODER_FAMILIES = {
    "avc1": CODEC_H264,
    "avc3": CODEC_H264,
    "h264": CODEC_H264,
    "hvc1": CODEC_HEVC,
    "hev1": CODEC_HEVC,
    "hevc": CODEC_HEVC,
}
MAX_DECODERS = 8

#: Hardware encoder names in preference order. H.264 first: it is the only
#: codec every WebCodecs browser decodes and encoders produce at lower latency.
ENCODER_ORDER = (
    (CODEC_H264, ("h264_nvenc", "h264_amf", "h264_qsv", "h264_videotoolbox", "h264_vaapi")),
    (CODEC_HEVC, ("hevc_nvenc", "hevc_amf", "hevc_qsv", "hevc_videotoolbox", "hevc_vaapi")),
)

#: Degraded engine for a refused ``gpu_video`` request. Tiles change far less
#: bandwidth than whole-frame JPEG, so it is the closer fallback.
FALLBACK_ENGINE = ENGINE_TURBO_TILES

_MAX_BITRATE = 6 * 1024 * 1024
_MAX_FRAME_BYTES = 512 * 1024
_ENCODER_CACHE = {}
_ENCODER_LOCK = threading.Lock()


def encode_pipeline_ready() -> bool:
    """Whether the capture worker can actually serve an encoded stream.

    The DXGI + NVENC/AMF/QSV pipeline lands with the sidecar; until it
    advertises support here, the API degrades instead of forwarding an engine
    whose frames would silently arrive as whole-frame JPEG.
    """

    return False


def normalise_decoders(video) -> tuple:
    """Decoder families the viewer claims, in declaration order, capped."""

    if isinstance(video, dict):
        raw = video.get("decoders")
    else:
        raw = video
    if not isinstance(raw, (list, tuple)):
        return ()
    families = []
    for value in raw:
        if not isinstance(value, str):
            continue
        token = value.strip().lower().split(".", 1)[0]
        family = DECODER_FAMILIES.get(token)
        if family and family not in families:
            families.append(family)
        if len(families) >= MAX_DECODERS:
            break
    return tuple(families)


def _probe_ffmpeg() -> dict:
    """Hardware encoders this machine's ffmpeg build lists, per codec."""

    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    found = {}
    for codec, names in ENCODER_ORDER:
        available = tuple(name for name in names if re.search(r"\s%s\s" % re.escape(name), out))
        if available:
            found[codec] = available
    return found


def hardware_encoders(probe=None) -> dict:
    """Cached hardware-encoder probe (``{codec: (encoder, ...)}``)."""

    with _ENCODER_LOCK:
        if "value" not in _ENCODER_CACHE:
            _ENCODER_CACHE["value"] = (probe or _probe_ffmpeg)() or {}
        return dict(_ENCODER_CACHE["value"])


def reset_hardware_cache() -> None:
    with _ENCODER_LOCK:
        _ENCODER_CACHE.clear()


def encoder_settings(codec: str, encoder: str) -> dict:
    """Ultra low latency, no B-frames, on-demand IDR (card's Tier 2 profile)."""

    return {
        "codec": codec,
        "encoder": encoder,
        "b_frames": 0,
        "zerolatency": True,
        "intra_refresh": True,
        "idr_on_demand": True,
        "max_bitrate": _MAX_BITRATE,
        "max_frame_bytes": _MAX_FRAME_BYTES,
    }


def _decision(engine, requested, reason=None, codec=None, encoder=None):
    return {
        "requested": requested,
        "engine": engine,
        "codec": codec,
        "encoder": encoder,
        "settings": encoder_settings(codec, encoder) if codec else None,
        "fallback_reason": reason,
    }


def negotiate_engine(requested, *, video=None, hardware=None, pipeline_ready=None) -> dict:
    """Resolve the frame engine for one request.

    ``classic``/``turbo_tiles`` pass through unchanged (no report). An unknown
    name is a client error. ``gpu_video`` is granted only when the viewer can
    decode a codec *and* the worker can encode it; every refusal degrades to
    :data:`FALLBACK_ENGINE` with a machine-readable reason so the caller can
    tell the viewer why it lost the stream.
    """

    name = (requested or "").strip().lower()
    if name != ENGINE_GPU_VIDEO:
        # Every other name keeps the pre-existing behaviour: it is forwarded
        # as sent and the worker answers with a classic whole frame.
        return _decision(name, name)

    decoders = normalise_decoders(video)
    if not decoders:
        return _decision(FALLBACK_ENGINE, name, "client_cannot_decode")

    ready = encode_pipeline_ready() if pipeline_ready is None else bool(pipeline_ready)
    if not ready:
        return _decision(FALLBACK_ENGINE, name, "encoder_side_not_ready")

    available = hardware if hardware is not None else hardware_encoders()
    if not available:
        return _decision(FALLBACK_ENGINE, name, "no_hardware_encoder")

    for codec, _names in ENCODER_ORDER:
        if codec in decoders and available.get(codec):
            return _decision(ENGINE_GPU_VIDEO, name, None, codec, available[codec][0])
    return _decision(FALLBACK_ENGINE, name, "codec_not_supported")
