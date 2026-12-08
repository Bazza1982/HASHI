"""Tier 2 negotiation has to survive the frame response, not only the service call.

A frame response is binary: the negotiation report and the fallback reason can only
leave the box in ``X-Desktop-Meta``. These cases go through the real HTTP handler so
"the viewer can show why it is on tiles" is proven where the bug was: at the wire."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from aiohttp import web

from orchestrator import desktop_video
from orchestrator.desktop_api import register_desktop_api

TARGET = {"capability_id": "cap-1", "physical_host_id": "ph-1", "interactive_session_id": "is-1"}
JPEG = base64.b64encode(bytes.fromhex("ffd8") + b"\x00" * 32 + bytes.fromhex("ffd9")).decode()
KEYFRAME = base64.b64encode(b"\x00\x00\x00\x01\x67\x42\x00\x1e").decode()


class Broker:
    """The worker side, reached through the one seam the API has."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def desktop_targets(self):
        return [dict(TARGET)]

    async def invoke_desktop(self, target, *, actor_id, session_id, operation, args):
        self.calls.append((operation, dict(args)))
        return dict(self.reply)


def build(reply):
    broker = Broker(reply)
    api = SimpleNamespace(
        app=web.Application(),
        orchestrator=SimpleNamespace(capability_broker=broker),
        admin_token="tok",
        global_config=SimpleNamespace(desktop_enabled=True),
        _is_governed_profile=lambda: False,
        _check_admin_auth=lambda request: True,
        _v1_owner_id=lambda request: "owner-a",
    )
    register_desktop_api(api)
    return api, broker


async def frame(api, **extra):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(api.app)) as client:
        opened = await (await client.post("/api/v1/desktop/operation",
                                          json={"operation": "open", "client_id": "client-a",
                                                "target": TARGET})).json()
        body = {"operation": "frame", "client_id": "client-a", "session_id": opened["session_id"]}
        body.update(extra)
        response = await client.post("/api/v1/desktop/operation", json=body)
        # The body must be read inside the client scope: leaving the context closes
        # the socket and a later read fails with "Connection closed".
        return response, await response.read()


def report(response):
    meta = json.loads(response.headers.get("X-Desktop-Meta", "null"))
    return (meta or {}).get("engine")


def frame_args(broker):
    return [args for operation, args in broker.calls if operation == "desktop_frame"][-1]


def grant(monkeypatch):
    monkeypatch.setattr(desktop_video, "encode_pipeline_ready", lambda: True)
    monkeypatch.setattr(desktop_video, "hardware_encoders", lambda: {"h264": ("h264_nvenc",)})


async def test_a_refused_stream_reaches_the_viewer_with_its_reason():
    api, _broker = build({"jpeg": JPEG, "meta": {"frame_id": "f-1"}})
    response, body = await frame(api, engine_mode="gpu_video", video={"decoders": ["avc1"]})

    assert response.status == 200 and response.content_type == "image/jpeg"
    assert body == base64.b64decode(JPEG)
    engine = report(response)
    assert engine["engine"] == "turbo_tiles"
    assert engine["fallback_reason"] == "encoder_side_not_ready"
    assert engine["requested"] == "gpu_video"


async def test_the_granted_engine_reaches_the_worker_and_returns_video_bytes(monkeypatch):
    grant(monkeypatch)
    api, broker = build({"video": {"data_b64": KEYFRAME, "codec": "h264", "keyframe": True}})
    response, body = await frame(api, engine_mode="gpu_video", video={"decoders": ["avc1"]})

    assert response.status == 200 and response.content_type == "video/h264"
    assert body == base64.b64decode(KEYFRAME)
    assert response.headers["X-Desktop-Keyframe"] == "1"
    assert report(response)["engine"] == "gpu_video"
    forwarded = frame_args(broker)["video"]
    assert forwarded["codec"] == "h264" and forwarded["encoder"] == "h264_nvenc"
    assert forwarded["settings"]["b_frames"] == 0


async def test_a_worker_that_answers_with_a_jpeg_is_not_reported_as_a_stream(monkeypatch):
    grant(monkeypatch)
    api, _broker = build({"jpeg": JPEG})
    response, _body = await frame(api, engine_mode="gpu_video", video={"decoders": ["avc1"]})

    assert response.status == 200 and response.content_type == "image/jpeg"
    engine = report(response)
    assert engine["engine"] == "turbo_tiles"
    assert engine["fallback_reason"] == "encoder_side_not_ready"
    assert engine["codec"] is None


async def test_legacy_engines_gain_no_engine_report_and_no_video_args():
    api, broker = build({"jpeg": JPEG})
    response, _body = await frame(api, engine_mode="turbo_tiles")

    assert response.status == 200
    assert report(response) is None
    args = frame_args(broker)
    assert args["engine_mode"] == "turbo_tiles"
    assert "video" not in args


async def test_a_frame_in_another_codec_never_ships_as_video(monkeypatch):
    grant(monkeypatch)
    api, _broker = build({"video": {"data_b64": KEYFRAME, "codec": "hevc", "keyframe": True},
                          "jpeg": JPEG, "meta": {"frame_id": "f-1"}})
    response, body = await frame(api, engine_mode="gpu_video", video={"decoders": ["avc1"]})

    assert response.status == 200 and response.content_type == "image/jpeg"
    assert body == base64.b64decode(JPEG)
    engine = report(response)
    assert engine["engine"] == "turbo_tiles"
    assert engine["fallback_reason"] == "encoder_frame_mismatch"
    assert engine["codec"] is None


async def test_a_frame_the_grant_never_covered_is_a_protocol_error(monkeypatch):
    # The default engine refuses GPU, so a video frame here contradicts the grant.
    api, _broker = build({"video": {"data_b64": KEYFRAME, "codec": "h264", "keyframe": True}})
    response, body = await frame(api, video={"decoders": ["avc1"]})

    assert response.status == 502
    assert json.loads(body)["error_code"] == "desktop_frame_codec_mismatch"


async def test_a_string_keyframe_flag_is_not_a_keyframe(monkeypatch):
    grant(monkeypatch)
    api, _broker = build({"video": {"data_b64": KEYFRAME, "codec": "h264", "keyframe": "false"},
                          "jpeg": JPEG})
    response, _body = await frame(api, engine_mode="gpu_video", video={"decoders": ["avc1"]})

    assert response.status == 200 and response.content_type == "image/jpeg"
    assert "X-Desktop-Keyframe" not in response.headers
    assert report(response)["fallback_reason"] == "encoder_frame_mismatch"

async def test_a_tile_patch_never_wins_over_the_frame_the_headers_announce(monkeypatch):
    """A worker that answers with both must not get its patch served under video headers."""
    grant(monkeypatch)
    patch = base64.b64encode(b"tiles-patch-bytes").decode()
    api, _broker = build({"video": {"data_b64": KEYFRAME, "codec": "h264", "keyframe": True},
                          "patch_body_b64": patch})
    response, body = await frame(api, engine_mode="gpu_video", video={"decoders": ["avc1"]})

    assert response.status == 200
    assert response.content_type == "video/h264"
    assert body == base64.b64decode(KEYFRAME)
    assert b"tiles-patch-bytes" not in body
    assert report(response)["engine"] == "gpu_video"


async def test_a_tile_patch_still_ships_when_no_frame_was_produced(monkeypatch):
    """The patch path itself is untouched: no frame means tiles, and the report says so."""
    grant(monkeypatch)
    patch = base64.b64encode(b"tiles-patch-bytes").decode()
    api, _broker = build({"patch_body_b64": patch})
    response, body = await frame(api, engine_mode="gpu_video", video={"decoders": ["avc1"]})

    assert response.status == 200 and response.content_type == "application/octet-stream"
    assert body == b"tiles-patch-bytes"
    assert report(response)["engine"] == "turbo_tiles"
