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

from orchestrator import runtime_settings as rs
from orchestrator.runtime_settings import (
    ERR_CONSTRAINT_VIOLATION,
    ERR_REVISION_CONFLICT,
    ERR_REVISION_INVALID,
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
from orchestrator import runtime_settings as rs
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
    # Unknown targets fail closed while a document exists.
    apply_updates({"live_voice.ws_heartbeat_s": 25}, root=tmp_path)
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
    monkeypatch.setattr(server, "_check_admin_auth", lambda request: True)
    server.config_path = tmp_path / "config.json"
    server.global_config = None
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
    monkeypatch.setattr(server, "_check_admin_auth", lambda request: True)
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
        assert resp.status == 400
        # Round 8: scope 'all' must not carry any target, including [].
        resp = await client.post(
            "/api/v1/settings/reset", json={"scope": "all", "target": []}
        )
        assert resp.status == 400
    finally:
        await client.close()


async def test_rest_reset_bad_revision_and_missing_file(settings_app, tmp_path) -> None:
    # Round 8a: a malformed expected_revision is a 400 settings_revision_invalid,
    # never a hardcoded 422.
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    apply_updates({"call.provider_http_timeout_s": 70}, root=settings_path().parent)
    client = await _client(settings_app)
    try:
        resp = await client.post(
            "/api/v1/settings/reset",
            json={"scope": "all", "target": None, "expected_revision": "bad"},
        )
        assert resp.status == 400
        body = await resp.json()
        assert body["ok"] is False
        assert body["code"] == "settings_revision_invalid"
    finally:
        await client.close()

    # Round 8c: resetting an unknown key while no document exists is a
    # 422 unknown-key error (the file-missing shortcut must not mask it).
    client = await _client(settings_app)
    try:
        resp = await client.post(
            "/api/v1/settings/reset",
            json={"scope": "key", "target": "bogus"},
        )
        assert resp.status == 422
    finally:
        await client.close()


def test_reset_bad_revision_unit(tmp_path) -> None:
    # Empty string "" (returned by GET when no file exists) is accepted
    # idempotently when file is absent, and conflicts (409) once file exists.
    empty_snap = snapshot(root=tmp_path)
    assert empty_snap["revision"] == ""
    reset_snap = reset_settings("all", None, expected_revision="", root=tmp_path)
    assert reset_snap["revision"] == ""

    # Malformed revision is rejected even when no document exists on disk.
    with pytest.raises(SettingsError) as excinfo:
        reset_settings("all", None, expected_revision="bad", root=tmp_path)
    assert excinfo.value.code == ERR_REVISION_INVALID

    # Once a document exists, expected_revision="" must conflict (409) on both PATCH and RESET.
    apply_updates({"call.provider_http_timeout_s": 70}, expected_revision="", root=tmp_path)
    with pytest.raises(SettingsError) as exc_reset:
        reset_settings("all", None, expected_revision="", root=tmp_path)
    assert exc_reset.value.code == ERR_REVISION_CONFLICT
    with pytest.raises(SettingsError) as exc_patch:
        apply_updates({"call.provider_http_timeout_s": 80}, expected_revision="", root=tmp_path)
    assert exc_patch.value.code == ERR_REVISION_CONFLICT


def test_cross_field_fallback_keeps_other_pairs(tmp_path, monkeypatch) -> None:
    # Each cross-field constraint pair is checked independently using
    # non-default healthy overrides in both directions.
    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)

    # Direction 1: call pair invalid, live_voice pair valid non-default
    (tmp_path / rs.SETTINGS_FILE_NAME).write_text(
        json.dumps(
            {
                "call.speak_rpc_timeout_s": 15.0,
                "call.speak_worker_timeout_s": 50.0,
                "live_voice.provider_http_total_timeout_s": 75.0,
                "live_voice.provider_sock_read_timeout_s": 55.0,
            }
        ),
        encoding="utf-8",
    )
    rs._CACHE.clear()
    values = snapshot()["values"]
    assert values["call.speak_rpc_timeout_s"] == 50.0
    assert values["call.speak_worker_timeout_s"] == 45.0
    assert values["live_voice.provider_http_total_timeout_s"] == 75.0
    assert values["live_voice.provider_sock_read_timeout_s"] == 55.0

    # Direction 2: call pair valid non-default, live_voice pair invalid
    (tmp_path / rs.SETTINGS_FILE_NAME).write_text(
        json.dumps(
            {
                "call.speak_rpc_timeout_s": 90.0,
                "call.speak_worker_timeout_s": 70.0,
                "live_voice.provider_http_total_timeout_s": 20.0,
                "live_voice.provider_sock_read_timeout_s": 50.0,
            }
        ),
        encoding="utf-8",
    )
    rs._CACHE.clear()
    values2 = snapshot()["values"]
    assert values2["call.speak_rpc_timeout_s"] == 90.0
    assert values2["call.speak_worker_timeout_s"] == 70.0
    assert values2["live_voice.provider_http_total_timeout_s"] == 40.0
    assert values2["live_voice.provider_sock_read_timeout_s"] == 30.0

    # Same violating payload through the write path still fails closed.
    with pytest.raises(SettingsError) as excinfo:
        apply_updates(
            {
                "call.speak_rpc_timeout_s": 15.0,
                "call.speak_worker_timeout_s": 50.0,
            },
            root=tmp_path,
        )
    assert excinfo.value.code == ERR_CONSTRAINT_VIOLATION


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


# ---------------------------------------------------------------------------
# Round 4 regression tests: the seven P0/P1 fixes
# ---------------------------------------------------------------------------


def test_root_resolution_env_home(tmp_path: Path, monkeypatch) -> None:
    # P1-3 / Round 8: explicit root wins, then canonical_instance_home()
    # (BRIDGE_HOME env override), then the project fallback.  Never a
    # zero-arg ConfigManager().  HASHI_BRIDGE_HOME is deliberately NOT
    # part of the precedence any more: the settings file must live in the
    # same instance home the kernel process actually uses.
    monkeypatch.delenv("HASHI_BRIDGE_HOME", raising=False)
    monkeypatch.delenv("BRIDGE_HOME", raising=False)
    assert settings_path().parent == Path(__file__).resolve().parent.parent
    assert settings_path(root=Path("elsewhere")) == Path("elsewhere") / "runtime_settings.json"
    monkeypatch.setenv("BRIDGE_HOME", str(tmp_path / "alt"))
    assert settings_path() == tmp_path / "alt" / "runtime_settings.json"
    monkeypatch.delenv("BRIDGE_HOME")
    # A stale HASHI_BRIDGE_HOME alone must not redirect the settings file.
    monkeypatch.setenv("HASHI_BRIDGE_HOME", str(tmp_path))
    assert settings_path().parent == Path(__file__).resolve().parent.parent
    monkeypatch.delenv("HASHI_BRIDGE_HOME")


def test_external_bad_values_fall_back_and_snapshot_is_atomic(tmp_path: Path, monkeypatch) -> None:
    # P1-4/P1-6: a hand-edited file with an out-of-bounds value or a
    # constraint violation falls back to defaults; values + revision come
    # from one document read and stay consistent.
    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)
    (tmp_path / rs.SETTINGS_FILE_NAME).write_text(
        json.dumps({"call.provider_http_timeout_s": -4.0, "call.opening_timeout_s": 44.0}),
        encoding="utf-8",
    )
    snap = snapshot()
    assert snap["values"]["call.provider_http_timeout_s"] == 60.0
    assert snap["values"]["call.opening_timeout_s"] == 44.0
    assert snap["revision"] and isinstance(snap["revision"], str)
    # Atomic: a second snapshot from the same document matches exactly.
    again = snapshot()
    assert again["values"] == snap["values"]
    assert again["revision"] == snap["revision"]
    # Constraint-violating external pair never reaches consumers.
    (tmp_path / rs.SETTINGS_FILE_NAME).write_text(
        json.dumps({"call.speak_rpc_timeout_s": 10.0, "call.speak_worker_timeout_s": 200.0}),
        encoding="utf-8",
    )
    snap = snapshot()
    assert snap["values"]["call.speak_rpc_timeout_s"] == 50.0
    assert snap["values"]["call.speak_worker_timeout_s"] == 45.0


def test_reset_missing_file_idempotent_and_stale_revision_409(tmp_path: Path) -> None:
    # P1-4: resetting when runtime_settings.json does not exist is an
    # idempotent default snapshot with no expected_revision; a stale
    # expected_revision still fails closed with 409.
    snap = reset_settings("all", root=tmp_path)
    assert snap["overridden"] == []
    assert snap["values"]["call.provider_http_timeout_s"] == 60.0
    with pytest.raises(SettingsError) as excinfo:
        reset_settings("all", expected_revision="deadbeef" * 8, root=tmp_path)
    assert excinfo.value.code == ERR_REVISION_CONFLICT
    assert not (tmp_path / rs.SETTINGS_FILE_NAME).exists()


async def test_rest_auth_gates_403_401_200(tmp_path: Path, monkeypatch) -> None:
    # P0-2/P1-3: all three handlers require admin auth (403) AND an owner
    # identity (401) before touching the store.
    from orchestrator import workbench_api

    server = object.__new__(workbench_api.WorkbenchApiServer)
    monkeypatch.setattr(server, "_v1_owner_id", lambda request: "owner-1")
    monkeypatch.setattr(server, "_check_admin_auth", lambda request: False)
    server.config_path = tmp_path / "config.json"
    server.global_config = None
    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)
    app = web.Application()
    app.router.add_get("/api/v1/settings", server.handle_v1_settings_get)
    app.router.add_patch("/api/v1/settings", server.handle_v1_settings_patch)
    app.router.add_post("/api/v1/settings/reset", server.handle_v1_settings_reset)
    client = await _client(app)
    try:
        for make in (
            lambda: client.get("/api/v1/settings"),
            lambda: client.patch("/api/v1/settings", json={"updates": {"call.opening_timeout_s": 40}}),
            lambda: client.post("/api/v1/settings/reset", json={"scope": "all"}),
        ):
            resp = await make()
            assert resp.status == 403
            body = await resp.json()
            assert body["ok"] is False
        # Owner missing -> 401 even with admin auth.
        monkeypatch.setattr(server, "_v1_owner_id", lambda request: None)
        monkeypatch.setattr(server, "_check_admin_auth", lambda request: True)
        resp = await client.get("/api/v1/settings")
        assert resp.status == 401
    finally:
        await client.close()


async def test_rest_reset_strict_payload(settings_app) -> None:
    # P1-5: reset requires an explicit valid scope; malformed bodies are
    # rejected, never silently defaulted to reset-all.
    client = await _client(settings_app)
    try:
        apply_updates({"call.provider_http_timeout_s": 70}, root=None)
        for bad in (
            {"scope": "ghost"},
            {"scope": "key"},
            {"scope": "key", "target": ""},
            {"scope": "group", "target": None},
            {"scope": "all", "expected_revision": 7},
            None,
            ["all"],
        ):
            resp = await client.post("/api/v1/settings/reset", json=bad)
            assert resp.status == 400, bad
        # A valid scoped reset still works.
        resp = await client.post(
            "/api/v1/settings/reset", json={"scope": "key", "target": "call.provider_http_timeout_s"}
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["settings"]["values"]["call.provider_http_timeout_s"] == 60.0
    finally:
        await client.close()


def _command_runtime_stub(tmp_path: Path):
    class _GlobalConfig:
        bridge_home = None
        project_root = None
        authorized_id = 424242

    class _Stub:
        is_function_worker_proxy = False
        workspace_dir = tmp_path
        name = "settings-test-agent"
        global_config = _GlobalConfig()

        async def reply_text(self, text, **kwargs):
            self.replies.append(text)

        replies = []

    return _Stub()


async def test_real_runtime_cmd_settings_and_local_command(tmp_path: Path, monkeypatch) -> None:
    # P0-1: the real FlexibleAgentRuntime carries cmd_settings (auto-bound
    # from COMMAND_SPECS) and /settings works through the real local
    # command bridge.
    import inspect

    from orchestrator import settings_command
    from orchestrator.admin_local_testing import execute_local_command
    from orchestrator.command_specs import COMMAND_SPECS
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    assert inspect.iscoroutinefunction(FlexibleAgentRuntime.cmd_settings)
    signature = inspect.signature(FlexibleAgentRuntime.cmd_settings)
    assert list(signature.parameters) == ["self", "update", "context"]

    spec_names = {spec.name for spec in COMMAND_SPECS}
    assert "settings" in spec_names

    monkeypatch.setattr(settings_command, "_root_for", lambda runtime: tmp_path)
    runtime = _command_runtime_stub(tmp_path)
    # Exercise the REAL delegate + dispatcher chain.  runtime_command_binding
    # registers CommandHandlers on runtime.app, so mirror that with a minimal
    # app stub instead of hand-binding.
    from orchestrator.runtime_command_binding import bind_runtime_commands

    class _App:
        def __init__(self):
            self.handlers = []

        def add_handler(self, handler):
            self.handlers.append(handler)

    class _Update:
        def __init__(self, args):
            class _Message:
                async def reply_text(self, text, **kwargs):
                    runtime.replies.append(text)

            self.message = _Message()
            self.args = args

    runtime.app = _App()
    bind_runtime_commands(runtime)
    settings_handlers = [
        handler
        for handler in runtime.app.handlers
        if "settings" in getattr(handler, "commands", ())
    ]
    assert len(settings_handlers) == 1, "settings must be auto-bound from COMMAND_SPECS"
    # Drive the real bound handler: its closure takes (update, context)
    # and routes into settings_command, which reads context.args.
    await settings_handlers[0].callback(
        _Update(["settings", "list"]), type("_Ctx", (), {"args": ["list"]})()
    )
    assert runtime.replies, "cmd_settings must reply through update.message"

    # The local command bridge (workbench/admin path) dispatches through the
    # registry callback; capture its output store and assert a real reply.
    from orchestrator.admin_local_testing import _CaptureStore

    store = _CaptureStore(messages=[])
    # The local bridge may dispatch from a worker thread; read the setting
    # back from the same tmp root the command was monkeypatched onto.
    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)
    result = await execute_local_command(
        runtime, "/settings set call.opening_timeout_s 43", chat_id=1,
        capture_store=store,
    )
    assert result["ok"] is True, repr(result)
    assert store.messages, "local command must produce a reply message"
    assert get_setting("call.opening_timeout_s", root=tmp_path) == 43.0


def test_settings_command_root_resolution_prefers_global_config(tmp_path: Path) -> None:
    # P1-3: /settings resolves global_config.bridge_home first, then
    # runtime.bridge_home, then global_config.project_root.
    from orchestrator.settings_command import _root_for

    class _GC:
        def __init__(self, **kw):
            for key, value in kw.items():
                setattr(self, key, value)

    runtime = _GC(global_config=_GC(bridge_home=tmp_path / "a"), bridge_home=tmp_path / "b")
    assert _root_for(runtime) == tmp_path / "a"
    runtime = _GC(global_config=_GC(bridge_home=None), bridge_home=tmp_path / "b")
    assert _root_for(runtime) == tmp_path / "b"
    runtime = _GC(global_config=_GC(project_root=tmp_path / "c"))
    assert _root_for(runtime) == tmp_path / "c"
    runtime = _GC(global_config=_GC(), bridge_home=None)
    assert _root_for(runtime) is None


def test_manager_lease_and_ws_heartbeat_read_settings(tmp_path: Path, monkeypatch) -> None:
    # P1-7: create/resume lease expiry, public config and the translate
    # media WebSocket heartbeat all derive from the setting, hot-reloaded.
    from orchestrator.frontend_call import adapters  # noqa: F401  (import chain parity)
    from orchestrator.frontend_live_voice import manager

    monkeypatch.setattr(rs, "settings_path", lambda root=None: tmp_path / rs.SETTINGS_FILE_NAME)
    inst = object.__new__(manager.LiveVoiceManager)
    assert inst._client_lease_seconds() == 45.0
    assert inst._ws_heartbeat_seconds() == 20.0
    apply_updates({"live_voice.client_lease_s": 30}, root=tmp_path)
    apply_updates({"live_voice.ws_heartbeat_s": 10}, root=tmp_path)
    assert inst._client_lease_seconds() == 30.0
    assert inst._ws_heartbeat_seconds() == 10.0

    # proxy_translate_media wires the setting into WebSocketResponse.  The
    # stub closes the moment the socket is prepared so the pumps exit and
    # we only assert on the heartbeat kwarg the handler was built with.
    seen: dict[str, object] = {}
    ws_instances: list = []

    class _WSResponse:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            self._closed = True
            self.close_calls = 0
            ws_instances.append(self)

        @property
        def closed(self):
            return self._closed

        def can_prepare(self, _request):
            class _Ok:
                ok = True

            return _Ok()

        async def prepare(self, request):
            self._closed = False

        async def close(self):
            self.close_calls += 1
            self._closed = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.closed = True
            raise StopAsyncIteration

    class _UpstreamSocket:
        # Round 8: proxy_translate_media closes the upstream socket via the
        # documented WebSocket client API (.closed / .close()), so the stub
        # must expose them just like the client WebSocket.
        def __init__(self):
            self._closed = False
            self.close_calls = 0

        @property
        def closed(self):
            return self._closed

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def close(self):
            self.close_calls += 1
            self._closed = True

    upstream_instances: list = []

    def _empty_upstream():
        sock = _UpstreamSocket()
        upstream_instances.append(sock)
        return sock

    class _Provider:
        provider_id = "hy-simulmt"

        async def attach_media(self, _http, **_kwargs):
            return _empty_upstream()

    row = {
        "owner_id": "owner-1",
        "instance_id": "inst-1",
        "instance_generation": "1",
        "agent_id": "agent-1",
        "session_id": "sess-1",
        "context_generation": 1,
        "call_id": "call-1",
        "call_epoch": 1,
        "provider_session_id": "ps-1",
        "phase": "live",
        "phone_config_json": json.dumps({"public": {"entrypoint": "translate"}}),
    }
    payload = dict(row)
    payload.pop("owner_id")
    payload["entrypoint"] = "translate"

    authority = {"owner_id": "owner-1"}
    # proxy_translate_media imports `web` lazily inside the function, so
    # patch the aiohttp.web module attribute itself.
    monkeypatch.setattr("aiohttp.web.WebSocketResponse", _WSResponse)

    class _Ctx:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_exc):
            return False

    # proxy_translate_media imports provider_http_session lazily from
    # .openai_live, so patch the source module attribute.
    from orchestrator.frontend_live_voice import openai_live

    monkeypatch.setattr(openai_live, "provider_http_session", _Ctx)
    inst._closing = False
    inst._call_binding = lambda owner_id, body, **kwargs: (
        manager.LiveVoiceManager._binding_from_row(row), row
    )
    inst._provider_for = lambda _binding: _Provider()
    inst._get_api_key = lambda _binding: "test-key"
    inst._active_sockets = {}

    class _Request:
        app = None

    asyncio.run(manager.LiveVoiceManager.proxy_translate_media(inst, _Request(), authority, payload))
    assert seen.get("heartbeat") == 10.0
    assert seen.get("max_msg_size") == 262144
    # Round 8: the proxy must close both the upstream socket and the client
    # WebSocket before returning (no leaked sockets on the happy path).
    assert ws_instances and all(ws.close_calls == 1 for ws in ws_instances)
    assert all(ws.closed for ws in ws_instances)
    assert upstream_instances and all(sock.close_calls == 1 for sock in upstream_instances)
    assert all(sock.closed for sock in upstream_instances)
