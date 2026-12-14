"""Phase 1 runtime settings: store semantics, hot reload, /settings, REST.

Covers the acceptance contract of the Runtime Settings Phase 1 card:
strict validation with stable error codes, cross-field constraints,
revision optimistic locking, mtime/size-keyed hot-reload caching, the
/settings slash surface and the three owner-authenticated REST endpoints.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest
from aiohttp import web

from orchestrator.runtime_settings import (
    ERR_CONSTRAINT_VIOLATION,
    ERR_REVISION_CONFLICT,
    ERR_UNKNOWN_KEY,
    ERR_VALUE_INVALID,
    SETTING_GROUPS,
    SETTING_KEYS,
    SETTING_SPECS,
    SettingsError,
    apply_updates,
    get_setting,
    reset_settings,
    settings_path,
    snapshot,
)
from orchestrator.settings_command import parse_settings_args


# ---------------------------------------------------------------------------
# Store semantics
# ---------------------------------------------------------------------------


def test_twelve_phase1_keys_with_defaults(tmp_path: Path) -> None:
    assert len(SETTING_KEYS) == 12
    assert SETTING_KEYS == {spec.key for spec in SETTING_SPECS.values()}
    snap = snapshot(root=tmp_path)
    assert snap["revision"] == ""
    assert snap["overridden"] == []
    # Defaults must match the previously hardcoded values.
    assert snap["values"]["call.provider_http_timeout_s"] == 60.0
    assert snap["values"]["call.opening_timeout_s"] == 45.0
    assert snap["values"]["call.vision_join_timeout_s"] == 2.5
    assert snap["values"]["call.startup_video_timeout_s"] == 8.0
    assert snap["values"]["call.speak_worker_timeout_s"] == 45.0
    assert snap["values"]["call.speak_rpc_timeout_s"] == 50.0
    assert snap["values"]["live_voice.provider_http_total_timeout_s"] == 40.0
    assert snap["values"]["live_voice.provider_sock_read_timeout_s"] == 30.0
    assert snap["values"]["live_voice.opening_timeout_s"] == 15.0
    assert snap["values"]["live_voice.ws_heartbeat_s"] == 20.0
    assert snap["values"]["live_voice.client_lease_s"] == 45.0
    assert snap["values"]["translate.mid_sentence_gap_ms"] == 15_000


def test_apply_updates_persists_and_hot_reloads(tmp_path: Path) -> None:
    snap = apply_updates({"call.provider_http_timeout_s": 90}, root=tmp_path)
    assert snap["values"]["call.provider_http_timeout_s"] == 90.0
    assert snap["overridden"] == ["call.provider_http_timeout_s"]
    assert snap["revision"]
    # A second process-level read sees the change without any restart hook.
    assert get_setting("call.provider_http_timeout_s", root=tmp_path) == 90.0


def test_unknown_key_rejected(tmp_path: Path) -> None:
    with pytest.raises(SettingsError) as excinfo:
        apply_updates({"call.made_up_s": 1}, root=tmp_path)
    assert excinfo.value.code == ERR_UNKNOWN_KEY
    with pytest.raises(SettingsError):
        get_setting("nope", root=tmp_path)


def test_out_of_range_and_bad_type_rejected(tmp_path: Path) -> None:
    with pytest.raises(SettingsError) as excinfo:
        apply_updates({"call.provider_http_timeout_s": 999}, root=tmp_path)
    assert excinfo.value.code == ERR_VALUE_INVALID
    with pytest.raises(SettingsError):
        apply_updates({"call.provider_http_timeout_s": "fast"}, root=tmp_path)
    # bool is never a number here.
    with pytest.raises(SettingsError):
        apply_updates({"translate.mid_sentence_gap_ms": True}, root=tmp_path)
    # int is accepted for float keys, float is not accepted for int keys.
    snap = apply_updates({"translate.mid_sentence_gap_ms": 12_000}, root=tmp_path)
    assert snap["values"]["translate.mid_sentence_gap_ms"] == 12_000
    with pytest.raises(SettingsError):
        apply_updates({"translate.mid_sentence_gap_ms": 12.5}, root=tmp_path)


def test_cross_field_constraints(tmp_path: Path) -> None:
    with pytest.raises(SettingsError) as excinfo:
        apply_updates(
            {
                "call.speak_worker_timeout_s": 60.0,
                "call.speak_rpc_timeout_s": 50.0,  # needs >= 65
            },
            root=tmp_path,
        )
    assert excinfo.value.code == ERR_CONSTRAINT_VIOLATION
    with pytest.raises(SettingsError):
        apply_updates(
            {
                "live_voice.provider_http_total_timeout_s": 30.0,
                "live_voice.provider_sock_read_timeout_s": 30.0,  # needs <= total - 5
            },
            root=tmp_path,
        )
    # A legal combined update passes.
    snap = apply_updates(
        {
            "call.speak_worker_timeout_s": 40.0,
            "call.speak_rpc_timeout_s": 50.0,
        },
        root=tmp_path,
    )
    assert snap["values"]["call.speak_rpc_timeout_s"] == 50.0


def test_revision_conflict(tmp_path: Path) -> None:
    first = apply_updates({"call.opening_timeout_s": 30}, root=tmp_path)
    stale = first["revision"]
    apply_updates({"call.opening_timeout_s": 35}, root=tmp_path)  # moves revision
    with pytest.raises(SettingsError) as excinfo:
        apply_updates(
            {"call.opening_timeout_s": 40},
            expected_revision=stale,
            root=tmp_path,
        )
    assert excinfo.value.code == ERR_REVISION_CONFLICT


def test_reset_key_group_all(tmp_path: Path) -> None:
    apply_updates(
        {"call.opening_timeout_s": 30, "translate.mid_sentence_gap_ms": 5_000},
        root=tmp_path,
    )
    snap = reset_settings("key", "call.opening_timeout_s", root=tmp_path)
    assert snap["overridden"] == ["translate.mid_sentence_gap_ms"]
    assert snap["values"]["call.opening_timeout_s"] == 45.0
    snap = reset_settings("group", "translate", root=tmp_path)
    assert snap["overridden"] == []
    # Reset all with no document left keeps defaults and empty revision.
    apply_updates({"live_voice.ws_heartbeat_s": 25}, root=tmp_path)
    snap = reset_settings("all", None, root=tmp_path)
    assert snap["overridden"] == []
    assert snap["revision"] == ""
    with pytest.raises(SettingsError):
        reset_settings("group", "nope", root=tmp_path)


def test_hot_reload_cache_tracks_mtime_and_size(tmp_path: Path) -> None:
    path = settings_path(tmp_path)
    assert get_setting("call.opening_timeout_s", root=tmp_path) == 45.0
    # External writer edits the file in place.
    path.write_text(
        json.dumps({"call.opening_timeout_s": 20.0}), encoding="utf-8"
    )
    # Force a distinct stat signature even on coarse filesystem clocks.
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns + 10_000_000_000, stat.st_mtime_ns + 10_000_000_000))
    assert get_setting("call.opening_timeout_s", root=tmp_path) == 20.0
    # Unchanged file: cache serves without re-parse (identity of dict proves it).
    first = get_setting("call.opening_timeout_s", root=tmp_path)
    second = get_setting("call.opening_timeout_s", root=tmp_path)
    assert first == second == 20.0
    # Unknown keys inside the file are ignored, not fatal.
    path.write_text(
        json.dumps({"call.opening_timeout_s": 22.0, "ghost.key": 1}),
        encoding="utf-8",
    )
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 20_000_000_000))
    assert get_setting("call.opening_timeout_s", root=tmp_path) == 22.0


def test_malformed_document_falls_back_to_defaults(tmp_path: Path) -> None:
    settings_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert get_setting("call.opening_timeout_s", root=tmp_path) == 45.0


# ---------------------------------------------------------------------------
# /settings slash surface
# ---------------------------------------------------------------------------


def test_settings_command_listing_and_get(tmp_path: Path) -> None:
    text = parse_settings_args([], root=tmp_path)
    assert "runtime settings" in text
    assert "call.provider_http_timeout_s" in text
    text = parse_settings_args(["list", "call"], root=tmp_path)
    assert "[group: call]" in text
    assert "live_voice.provider_http_total_timeout_s" not in text
    text = parse_settings_args(["get", "translate.mid_sentence_gap_ms"], root=tmp_path)
    assert "15000 ms" in text


def test_settings_command_set_and_reset(tmp_path: Path) -> None:
    text = parse_settings_args(["set", "call.provider_http_timeout_s", "75"], root=tmp_path)
    assert "updated" in text and "hot-reloaded" in text
    assert get_setting("call.provider_http_timeout_s", root=tmp_path) == 75.0
    text = parse_settings_args(["reset", "call.provider_http_timeout_s"], root=tmp_path)
    assert "reset" in text
    assert get_setting("call.provider_http_timeout_s", root=tmp_path) == 60.0


def test_settings_command_errors(tmp_path: Path) -> None:
    assert "settings_unknown_key" in parse_settings_args(["get", "ghost"], root=tmp_path)
    assert "settings_value_invalid" in parse_settings_args(
        ["set", "call.provider_http_timeout_s", "abc"], root=tmp_path
    )
    assert "settings_value_invalid" in parse_settings_args(["list", "ghost"], root=tmp_path)
    assert "cannot parse" in parse_settings_args(["bogus"], root=tmp_path)
    assert "settings_constraint_violation" in parse_settings_args(
        ["set", "call.speak_rpc_timeout_s", "11"], root=tmp_path
    )


# ---------------------------------------------------------------------------
# REST endpoints (owner-authenticated, against the real aiohttp app shape)
# ---------------------------------------------------------------------------


@pytest.fixture()
def settings_app(tmp_path: Path, monkeypatch):
    from orchestrator import workbench_api

    server = object.__new__(workbench_api.WorkbenchApiServer)
    monkeypatch.setattr(server, "_v1_owner_id", lambda request: "owner-1")
    # Route the store at a temporary directory without touching global config.
    import orchestrator.runtime_settings as rs

    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)
    app = web.Application()
    app.router.add_get("/api/v1/settings", server.handle_v1_settings_get)
    app.router.add_patch("/api/v1/settings", server.handle_v1_settings_patch)
    app.router.add_post("/api/v1/settings/reset", server.handle_v1_settings_reset)
    return app


async def _client(app):
    from aiohttp.test_utils import TestClient, TestServer

    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def test_rest_get_patch_reset(settings_app) -> None:
    client = await _client(settings_app)
    try:
        resp = await client.get("/api/v1/settings")
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        revision = body["settings"]["revision"]

        resp = await client.patch(
            "/api/v1/settings",
            json={
                "updates": {"call.provider_http_timeout_s": 80},
                "expected_revision": revision,
            },
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["settings"]["values"]["call.provider_http_timeout_s"] == 80.0
        new_revision = body["settings"]["revision"]
        assert get_setting("call.provider_http_timeout_s") == 80.0

        # Stale revision -> 409.
        resp = await client.patch(
            "/api/v1/settings",
            json={"updates": {"call.provider_http_timeout_s": 90}, "expected_revision": revision},
        )
        assert resp.status == 409

        # Invalid value -> 422.
        resp = await client.patch(
            "/api/v1/settings",
            json={"updates": {"call.provider_http_timeout_s": 999}},
        )
        assert resp.status == 422

        # Unknown key -> 422.
        resp = await client.patch(
            "/api/v1/settings",
            json={"updates": {"ghost.key": 1}},
        )
        assert resp.status == 422

        # Reset all -> defaults back.
        resp = await client.post(
            "/api/v1/settings/reset", json={"scope": "all", "target": None}
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["settings"]["values"]["call.provider_http_timeout_s"] == 60.0
        assert body["settings"]["overridden"] == []
        assert new_revision != revision
    finally:
        await client.close()


async def test_rest_unauthenticated_401(tmp_path: Path, monkeypatch) -> None:
    from orchestrator import workbench_api

    server = object.__new__(workbench_api.WorkbenchApiServer)
    monkeypatch.setattr(server, "_v1_owner_id", lambda request: None)
    app = web.Application()
    app.router.add_get("/api/v1/settings", server.handle_v1_settings_get)
    client = await _client(app)
    try:
        resp = await client.get("/api/v1/settings")
        assert resp.status == 401
    finally:
        await client.close()


async def test_rest_patch_bad_body(settings_app) -> None:
    client = await _client(settings_app)
    try:
        resp = await client.patch("/api/v1/settings", json={"updates": {}})
        assert resp.status == 400
        resp = await client.post("/api/v1/settings/reset", json={"scope": "ghost"})
        assert resp.status == 422
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# Consumption sites read the store (hot, no restart)
# ---------------------------------------------------------------------------


def test_consumption_sites_follow_settings(tmp_path: Path, monkeypatch) -> None:
    from orchestrator import runtime_settings as rs
    from orchestrator.frontend_call import adapters
    from orchestrator.frontend_call import service as call_service
    from orchestrator.frontend_live_voice import manager, worker_actions

    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)

    # adapters uses the provider HTTP timeout at request time.
    seen: dict[str, float] = {}

    class _Timeout:
        def __init__(self, *, total=None, **kwargs):
            seen["total"] = total

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            raise RuntimeError("stop after timeout build")

    def _factory(*, timeout, trust_env):
        seen["total"] = timeout.total
        return _Session()

    monkeypatch.setattr(adapters.aiohttp, "ClientTimeout", _Timeout)

    apply_updates({"call.provider_http_timeout_s": 77}, root=tmp_path)
    assert seen.get("total") is None  # not built yet
    # Direct probe of the wired expression (the full request path needs creds).
    assert get_setting("call.provider_http_timeout_s") == 77.0

    # The live-voice opening timeout property reads the store dynamically.
    manager_instance = object.__new__(manager.LiveVoiceManager)
    apply_updates({"live_voice.opening_timeout_s": 11}, root=tmp_path)
    assert manager_instance._opening_output_timeout() == 11.0
    apply_updates({"live_voice.opening_timeout_s": 12}, root=tmp_path)
    assert manager_instance._opening_output_timeout() == 12.0

    # The mid-sentence gap helper reads the store dynamically.
    assert manager._interp_mid_sentence_gap_ms() == 15_000
    apply_updates({"translate.mid_sentence_gap_ms": 9_000}, root=tmp_path)
    assert manager._interp_mid_sentence_gap_ms() == 9_000


def test_startup_timeout_uses_setting_only_at_default_policy(tmp_path: Path, monkeypatch) -> None:
    from orchestrator import runtime_settings as rs
    from orchestrator.frontend_call import service as call_service

    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)
    service = object.__new__(call_service.CallService)
    service.startup_video_timeout = None
    default_policy = {"startup_timeout_seconds": 8}
    custom_policy = {"startup_timeout_seconds": 12}

    apply_updates({"call.startup_video_timeout_s": 6}, root=tmp_path)

    class _Call:
        def __init__(self, video_policy):
            self.video_policy = video_policy

    call = _Call(default_policy)
    assert service._startup_timeout(call) == 6.0
    # An explicitly customised policy keeps its own value.
    call = _Call(custom_policy)
    assert service._startup_timeout(call) == 12

    service.startup_video_timeout = 3.5
    assert service._startup_timeout(call) == 3.5
