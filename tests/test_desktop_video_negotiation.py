"""Tier 2 (``gpu_video``) negotiation and its degradation path.

2a ships the protocol half of the Tier 2 engine: the pair agrees on a codec
only when the viewer advertises a decoder family *and* the capture worker can
encode it, and every refusal degrades to ``turbo_tiles`` with a reason instead
of forwarding an engine whose frames would arrive as whole-frame JPEG.

The cases below separate the pure decision from the API wiring, and prove the
wiring keeps ``classic``/``turbo_tiles`` byte-identical (no extra reply field).
"""

from __future__ import annotations

import asyncio
import time

import pytest

from orchestrator import desktop_video
from orchestrator.desktop_api import DesktopSession, DesktopSessionService

SID = "sess-video"


# --- pure negotiation -------------------------------------------------------


def test_classic_and_turbo_pass_through_without_a_report():
    for name in ("classic", "turbo_tiles"):
        decision = desktop_video.negotiate_engine(name)
        assert decision["engine"] == name
        assert decision["fallback_reason"] is None
        assert decision["codec"] is None


def test_any_other_engine_name_keeps_its_classic_fallback():
    decision = desktop_video.negotiate_engine("gpu_magic")
    assert decision["engine"] == "gpu_magic"
    assert decision["fallback_reason"] is None


def test_decoders_are_compared_by_family_and_capped():
    assert desktop_video.normalise_decoders({"decoders": ["avc1.42E01E", "AVC1", "hvc1"]}) == ("h264", "hevc")
    assert desktop_video.normalise_decoders({"decoders": "avc1"}) == ()
    assert desktop_video.normalise_decoders(None) == ()
    many = {"decoders": ["avc1", "junk"] + ["avc3"] * 20}
    assert desktop_video.normalise_decoders(many) == ("h264",)


def test_a_viewer_without_webcodecs_degrades_to_tiles():
    decision = desktop_video.negotiate_engine("gpu_video", video={}, hardware={"h264": ("h264_nvenc",)},
                                              pipeline_ready=True)
    assert decision["engine"] == "turbo_tiles"
    assert decision["fallback_reason"] == "client_cannot_decode"


def test_a_worker_that_cannot_encode_degrades_before_the_probe_runs():
    decision = desktop_video.negotiate_engine(
        "gpu_video", video={"decoders": ["avc1"]}, hardware={"h264": ("h264_nvenc",)}, pipeline_ready=False)
    assert decision["engine"] == "turbo_tiles"
    assert decision["fallback_reason"] == "encoder_side_not_ready"
    assert decision["codec"] is None


def test_no_hardware_encoder_degrades_to_tiles():
    decision = desktop_video.negotiate_engine(
        "gpu_video", video={"decoders": ["avc1"]}, hardware={}, pipeline_ready=True)
    assert decision["engine"] == "turbo_tiles"
    assert decision["fallback_reason"] == "no_hardware_encoder"


def test_a_client_that_cannot_decode_the_host_codec_degrades():
    decision = desktop_video.negotiate_engine(
        "gpu_video", video={"decoders": ["hvc1"]}, hardware={"h264": ("h264_nvenc",)}, pipeline_ready=True)
    assert decision["engine"] == "turbo_tiles"
    assert decision["fallback_reason"] == "codec_not_supported"


def test_h264_is_preferred_and_hevc_is_used_only_when_alone():
    both = desktop_video.negotiate_engine(
        "gpu_video", video={"decoders": ["hvc1", "avc1"]},
        hardware={"h264": ("h264_nvenc",), "hevc": ("hevc_nvenc",)}, pipeline_ready=True)
    assert (both["engine"], both["codec"], both["encoder"]) == ("gpu_video", "h264", "h264_nvenc")

    hevc_only = desktop_video.negotiate_engine(
        "gpu_video", video={"decoders": ["hvc1"]}, hardware={"hevc": ("hevc_amf",)}, pipeline_ready=True)
    assert (hevc_only["engine"], hevc_only["codec"], hevc_only["encoder"]) == ("gpu_video", "hevc", "hevc_amf")


def test_the_granted_engine_carries_the_low_latency_profile():
    decision = desktop_video.negotiate_engine(
        "gpu_video", video={"decoders": ["avc1"]}, hardware={"h264": ("h264_qsv",)}, pipeline_ready=True)
    settings = decision["settings"]
    assert settings["b_frames"] == 0
    assert settings["zerolatency"] is True
    assert settings["intra_refresh"] is True
    assert settings["idr_on_demand"] is True
    assert settings["codec"] == "h264" and settings["encoder"] == "h264_qsv"


# --- API wiring -------------------------------------------------------------


class Worker:
    def __init__(self):
        self.calls = []

    async def invoke_desktop(self, target, *, actor_id, session_id, operation, args):
        self.calls.append((operation, dict(args)))
        return {"frame_id": "f-1", "encoding": "keyframe", "payload_length": 4}


def build(worker):
    service = DesktopSessionService(lambda: worker)
    now = time.monotonic()
    record = DesktopSession(owner="owner", client="client-1", binding={"capability_id": "cap-1"},
                            expires=now + 600, last_touch=now)
    record.view = {"display_id": "monitor-1"}
    service.sessions[SID] = record
    return service


def frame(service, **extra):
    body = {"operation": "frame", "client_id": "client-1", "session_id": SID}
    body.update(extra)
    return asyncio.run(service.run("owner", body))


@pytest.mark.parametrize("engine", ["classic", "turbo_tiles"])
def test_legacy_engines_reach_the_worker_unchanged_and_gain_no_field(engine):
    worker = Worker()
    reply = frame(build(worker), engine_mode=engine)
    assert worker.calls[0][1]["engine_mode"] == engine
    assert "engine" not in reply


def test_gpu_video_degrades_on_a_worker_that_cannot_encode(monkeypatch):
    monkeypatch.setattr(desktop_video, "hardware_encoders", lambda probe=None: {"h264": ("h264_nvenc",)})
    worker = Worker()
    reply = frame(build(worker), engine_mode="gpu_video", video={"decoders": ["avc1"]})
    assert worker.calls[0][1]["engine_mode"] == "turbo_tiles"
    assert reply["engine"]["requested"] == "gpu_video"
    assert reply["engine"]["fallback_reason"] == "encoder_side_not_ready"


def test_gpu_video_is_forwarded_when_the_pair_can_agree(monkeypatch):
    monkeypatch.setattr(desktop_video, "encode_pipeline_ready", lambda: True)
    monkeypatch.setattr(desktop_video, "hardware_encoders", lambda probe=None: {"h264": ("h264_nvenc", "h264_qsv")})
    worker = Worker()
    reply = frame(build(worker), engine_mode="gpu_video", video={"decoders": ["avc1.42E01E"]})
    assert worker.calls[0][1]["engine_mode"] == "gpu_video"
    assert reply["engine"]["codec"] == "h264"
    assert reply["engine"]["encoder"] == "h264_nvenc"
    assert reply["engine"]["settings"]["b_frames"] == 0


def test_an_unknown_engine_still_reaches_the_worker_like_before():
    worker = Worker()
    reply = frame(build(worker), engine_mode="gpu_magic")
    assert worker.calls[0][1]["engine_mode"] == "gpu_magic"
    assert "engine" not in reply
