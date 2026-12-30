"""Tests for the opt-in /localmodelwarmup switch and its background warm-up.

Covers the task-card contract: default off, on/off/status persistence, invalid
argument hint, target collection and de-duplication, asynchronous warm-up with
success/failure tolerance, and Workbench command-menu visibility.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import orchestrator.admin_local_testing as alt
from orchestrator import local_model_warmup
from orchestrator.command_registry import load_runtime_commands
from orchestrator.command_scopes import SCOPE_GLOBAL, scope_spec
from orchestrator.connector_delivery_preferences import (
    INSTANCE_SCOPE_OWNER,
    get_connector_preference,
    get_instance_preference,
    set_connector_preference,
)

CONNECTOR = "localmodelwarmup"
PREFERENCE = "enabled"


def _fake_runtime(tmp_path, *, backends=None):
    config = SimpleNamespace(
        allowed_backends=backends if backends is not None else []
    )
    return SimpleNamespace(
        name="nonprod-lab",
        is_function_worker_proxy=False,
        workspace_dir=tmp_path / "workspaces" / "nonprod-lab",
        global_config=SimpleNamespace(
            bridge_home=str(tmp_path),
            project_root=str(tmp_path),
            authorized_id=12345,
            instance_id="NONPROD",
            workbench_port=18802,
        ),
        config=config,
        _is_command_allowed=lambda _cmd: True,
    )


@pytest.fixture
def no_transport_dispatch(monkeypatch):
    async def _no_dispatch(*args, **kwargs):
        return None

    monkeypatch.setattr(
        alt, "try_dispatch_voice_confirmation_transport", _no_dispatch
    )
    monkeypatch.setattr(
        alt, "try_dispatch_chat_projection_transport", _no_dispatch
    )
    monkeypatch.setattr(
        alt, "try_dispatch_command_interaction_transport", _no_dispatch
    )


def _run(runtime, text, *, owner="owner-a"):
    return asyncio.run(
        alt.try_execute_slash_command_text(
            runtime,
            text,
            source_channel="api_chat",
            session_metadata={"owner_id": owner},
        )
    )


def _pref(tmp_path):
    return get_instance_preference(
        tmp_path, CONNECTOR, PREFERENCE,
        default=local_model_warmup.DEFAULT_ENABLED,
    )


# --------------------------------------------------------------------------
# Default off
# --------------------------------------------------------------------------

def test_switch_defaults_off(tmp_path, no_transport_dispatch):
    assert local_model_warmup.DEFAULT_ENABLED is False
    assert _pref(tmp_path) is False
    # Reading the status never flips the default or writes state.
    result = _run(_fake_runtime(tmp_path), "/localmodelwarmup")
    assert result["ok"] is True
    assert result["messages"]
    assert _pref(tmp_path) is False
    assert not local_model_warmup.state_path(tmp_path).exists()


def test_status_shows_off_state_in_both_languages(tmp_path, no_transport_dispatch):
    runtime = _fake_runtime(tmp_path)
    english = asyncio.run(
        alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup status", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a", "ui_locale": "en"},
        )
    )
    chinese = asyncio.run(
        alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a", "ui_locale": "zh-CN"},
        )
    )
    assert "LOCAL MODEL WARM-UP" in english["messages"][0]["text"]
    assert "本地模型预热" in chinese["messages"][0]["text"]


# --------------------------------------------------------------------------
# on / off / status persistence
# --------------------------------------------------------------------------

def test_on_persists_and_off_persists(tmp_path, no_transport_dispatch, monkeypatch):
    monkeypatch.setattr(
        "orchestrator.commands.localmodelwarmup._schedule_warmup",
        lambda _runtime: None,
    )
    runtime = _fake_runtime(tmp_path)
    turned_on = _run(runtime, "/localmodelwarmup on")
    assert turned_on["ok"] is True
    assert _pref(tmp_path) is True
    turned_off = _run(runtime, "/localmodelwarmup off")
    assert turned_off["ok"] is True
    assert _pref(tmp_path) is False
    # The status card after off still renders.
    assert _run(runtime, "/localmodelwarmup status")["ok"] is True


def test_on_triggers_background_warmup_without_blocking(
    tmp_path, no_transport_dispatch, monkeypatch
):
    warmed = []
    started = asyncio.Event()

    def fake_warm_one(target, *, timeout=None):
        warmed.append(target)
        started.set()

    monkeypatch.setattr(local_model_warmup, "warm_one", fake_warm_one)
    runtime = _fake_runtime(tmp_path, backends=list(_HLI_BACKENDS))

    async def scenario():
        result = await alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup on", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a"},
        )
        assert result["ok"] is True
        # The command returned immediately; the warm-up runs in background
        # and actually warms the live runtime's local HLI model.
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert _pref(tmp_path) is True
    assert [t["model"] for t in warmed] == ["qwen4-35b-a3b-q8-0"]
    assert local_model_warmup.read_state(tmp_path)["last"]["succeeded"] == [
        "qwen4-35b-a3b-q8-0 @ http://127.0.0.1:19446/v1"
    ]


def test_invalid_argument_shows_usage(tmp_path, no_transport_dispatch):
    result = _run(_fake_runtime(tmp_path), "/localmodelwarmup maybe")
    assert result["ok"] is True
    text = result["messages"][0]["text"]
    assert "on|off|status" in text
    assert _pref(tmp_path) is False


def test_switch_is_instance_wide_and_matches_startup_reader(
    tmp_path, no_transport_dispatch, monkeypatch
):
    monkeypatch.setattr(
        "orchestrator.commands.localmodelwarmup._schedule_warmup",
        lambda _runtime: None,
    )
    runtime = _fake_runtime(tmp_path)
    _run(runtime, "/localmodelwarmup on", owner="owner-a")
    assert _pref(tmp_path) is True
    assert (
        get_connector_preference(
            tmp_path, INSTANCE_SCOPE_OWNER, CONNECTOR, PREFERENCE, default=False
        )
        is True
    )
    # Any authorized owner sees the same instance-wide state.
    status_b = _run(runtime, "/localmodelwarmup status", owner="owner-b")
    assert status_b["ok"] is True
    assert _pref(tmp_path) is True


# --------------------------------------------------------------------------
# Target collection and de-duplication
# --------------------------------------------------------------------------

_HLI_BACKENDS = [
    {
        "engine": "hli-api",
        "models": ["qwen4-35b-a3b-q8-0"],
        "base_url": "http://127.0.0.1:19446/v1",
    },
    {
        "engine": "her-v2",
        "model": "role-configured",
        "her_v2": {
            "main": {
                "provider": "hli",
                "model": "qwen4-35b-a3b-q8-0",
            }
        },
        "base_url": "http://127.0.0.1:19446/v1",
    },
]


def test_collect_targets_uses_live_herv3_provider_in_worker_metadata():
    active = {"engine": "her-v3", "provider": "hli", "model": "live"}
    runtime = SimpleNamespace(metadata={
        "active_backend": "her-v3",
        "allowed_backends": [
            active,
            {"engine": "hli-api", "base_url": "http://127.0.0.1:5555/v1", "model": "standby"},
        ],
    })
    assert local_model_warmup.collect_warmup_targets([runtime]) == [
        {"engine": "her-v2", "model": "live", "base_url": "http://127.0.0.1:5555/v1"}
    ]
    active["provider"] = "openai-compatible"
    assert local_model_warmup.collect_warmup_targets([runtime]) == []
    runtime.metadata["allowed_backends"] = list(_HLI_BACKENDS)
    assert local_model_warmup.collect_warmup_targets([runtime]) == []


def test_collect_targets_deduplicates_and_ignores_remote():
    runtime_a = SimpleNamespace(
        metadata={"allowed_backends": list(_HLI_BACKENDS)}
    )
    runtime_b = SimpleNamespace(
        config=SimpleNamespace(
            allowed_backends=[
                dict(_HLI_BACKENDS[0]),
                {"engine": "openai", "model": "gpt-5", "base_url": "https://x"},
                {"engine": "her-v2", "her_v2": {"main": {"provider": "openrouter",
                 "model": "m"}}, "base_url": "http://127.0.0.1:1/v1"},
            ]
        )
    )
    targets = local_model_warmup.collect_warmup_targets([runtime_a, runtime_b])
    assert targets == [
        {
            "base_url": "http://127.0.0.1:19446/v1",
            "model": "qwen4-35b-a3b-q8-0",
            "engine": "her-v2",
        }
    ]


def test_collect_targets_uses_primary_model_and_sibling_hli_base_url():
    """her-v2 without its own base_url inherits sibling hli-api base_url and
    never preloads secondary alternate models listed in hli-api.models."""
    lanlan_like = SimpleNamespace(
        metadata={
            "allowed_backends": [
                {
                    "engine": "her-v2",
                    "model": "role-configured",
                    "her_v2": {
                        "main": {
                            "provider": "hli",
                            "model": "qwen4-35b-a3b-q8-0",
                        }
                    },
                },
                {
                    "engine": "hli-api",
                    "models": [
                        "qwen4-35b-a3b-q8-0",
                        "qwen4-35b-a3b-uncensored-q8-0",
                    ],
                    "default_model": "qwen4-35b-a3b-q8-0",
                    "base_url": "http://127.0.0.1:19446/v1",
                },
            ]
        }
    )
    assert local_model_warmup.collect_warmup_targets([lanlan_like]) == [
        {
            "base_url": "http://127.0.0.1:19446/v1",
            "model": "qwen4-35b-a3b-q8-0",
            "engine": "her-v2",
        }
    ]


def test_collect_targets_respects_active_backend_default_url_and_full_endpoint():
    # Active backend is openrouter-api -> standby HLI must NOT be warmed.
    remote_active = SimpleNamespace(
        metadata={
            "active_backend": "openrouter-api",
            "allowed_backends": [
                {"engine": "openrouter-api", "model": "anthropic/claude"},
                {
                    "engine": "hli-api",
                    "model": "qwen4-35b-a3b-q8-0",
                    "base_url": "http://127.0.0.1:19446/v1",
                },
            ],
        }
    )
    assert local_model_warmup.collect_warmup_targets([remote_active]) == []

    # Active backend is hli-api without explicit base_url -> uses adapter default.
    default_url_hli = SimpleNamespace(
        metadata={
            "active_backend": "hli-api",
            "allowed_backends": [
                {"engine": "hli-api", "model": "qwen4-35b-a3b-q8-0"},
            ],
        }
    )
    assert local_model_warmup.collect_warmup_targets([default_url_hli]) == [
        {
            "base_url": local_model_warmup.DEFAULT_HLI_BASE_URL,
            "model": "qwen4-35b-a3b-q8-0",
            "engine": "hli-api",
        }
    ]

    # Full /v1/chat/completions URL is normalized and never doubled.
    full_url_hli = SimpleNamespace(
        metadata={
            "active_backend": "hli-api",
            "allowed_backends": [
                {
                    "engine": "hli-api",
                    "model": "qwen4-35b-a3b-q8-0",
                    "base_url": "http://127.0.0.1:19446/v1/chat/completions",
                }
            ],
        }
    )
    targets = local_model_warmup.collect_warmup_targets([full_url_hli])
    assert targets == [
        {
            "base_url": "http://127.0.0.1:19446/v1",
            "model": "qwen4-35b-a3b-q8-0",
            "engine": "hli-api",
        }
    ]
    assert (
        local_model_warmup._normalize_completions_url(
            "http://127.0.0.1:19446/v1/chat/completions"
        )
        == "http://127.0.0.1:19446/v1/chat/completions"
    )


def test_rapid_on_on_off_coalesces_and_aborts_before_warmup(
    tmp_path, no_transport_dispatch, monkeypatch
):
    warm_calls = []

    def fake_warm_one(target, *, timeout=None):
        warm_calls.append(target)

    monkeypatch.setattr(local_model_warmup, "warm_one", fake_warm_one)
    runtime = _fake_runtime(tmp_path, backends=list(_HLI_BACKENDS))

    async def scenario():
        await alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup on", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a"},
        )
        await alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup on", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a"},
        )
        await alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup off", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a"},
        )
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert _pref(tmp_path) is False
    assert warm_calls == []


def test_inflight_on_off_on_does_not_launch_duplicate_warmup_request(
    tmp_path, no_transport_dispatch, monkeypatch
):
    """If a blocking warm_one() thread is already running, off -> on must not
    start a second concurrent warm-up request for the same instance."""
    import threading

    entered = threading.Event()
    release = threading.Event()
    warm_calls = []

    def blocking_warm_one(target, *, timeout=None):
        warm_calls.append(target)
        entered.set()
        release.wait(timeout=5)

    monkeypatch.setattr(local_model_warmup, "warm_one", blocking_warm_one)
    runtime = _fake_runtime(tmp_path, backends=list(_HLI_BACKENDS))

    async def scenario():
        await alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup on", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a"},
        )
        # Wait until the first warm-up request is genuinely inside warm_one().
        assert await asyncio.to_thread(entered.wait, 2.0)
        await alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup off", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a"},
        )
        await alt.try_execute_slash_command_text(
            runtime, "/localmodelwarmup on", source_channel="api_chat",
            session_metadata={"owner_id": "owner-a"},
        )
        await asyncio.sleep(0.1)
        assert len(warm_calls) == 1
        release.set()
        await asyncio.sleep(0.1)

    asyncio.run(scenario())
    assert len(warm_calls) == 1


def test_collect_targets_skips_inactive_and_junk():
    inactive = SimpleNamespace(is_active=False, config=SimpleNamespace(
        allowed_backends=list(_HLI_BACKENDS)))
    junk = SimpleNamespace(config=SimpleNamespace(allowed_backends="nope"))
    assert local_model_warmup.collect_warmup_targets([inactive, junk, None]) == []


# --------------------------------------------------------------------------
# Warm-up execution: success and failure tolerance
# --------------------------------------------------------------------------

def test_run_warmup_records_success(tmp_path, monkeypatch):
    calls = []

    def fake_warm_one(target, *, timeout=None):
        calls.append(target["model"])

    monkeypatch.setattr(local_model_warmup, "warm_one", fake_warm_one)
    runtime = SimpleNamespace(metadata={"allowed_backends": list(_HLI_BACKENDS)})
    state = asyncio.run(
        local_model_warmup.run_warmup(tmp_path, [runtime])
    )
    assert calls == ["qwen4-35b-a3b-q8-0"]
    last = state["last"]
    assert last["succeeded"] == ["qwen4-35b-a3b-q8-0 @ http://127.0.0.1:19446/v1"]
    assert last["failed"] == {}
    assert last["duration_seconds"] >= 0
    # Persisted and readable back.
    assert local_model_warmup.read_state(tmp_path)["last"] == last


def test_run_warmup_survives_failure(tmp_path, monkeypatch):
    def failing_warm_one(target, *, timeout=None):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(local_model_warmup, "warm_one", failing_warm_one)
    runtime = SimpleNamespace(metadata={"allowed_backends": list(_HLI_BACKENDS)})
    state = asyncio.run(local_model_warmup.run_warmup(tmp_path, [runtime]))
    last = state["last"]
    assert last["succeeded"] == []
    assert len(last["failed"]) == 1
    assert "ConnectionRefusedError" in next(iter(last["failed"].values()))
    # No targets at all: still records cleanly, never raises.
    empty = asyncio.run(local_model_warmup.run_warmup(tmp_path, []))
    assert empty["last"]["succeeded"] == []
    assert empty["last"]["failed"] == {}


def test_warm_one_posts_max_tokens_one(tmp_path, monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, limit):
            return b"{}"

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse()

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    local_model_warmup.warm_one(
        {"base_url": "http://127.0.0.1:19446/v1", "model": "qwen4-35b-a3b-q8-0"}
    )
    assert captured["url"] == "http://127.0.0.1:19446/v1/chat/completions"
    assert captured["body"]["max_tokens"] == 1
    assert captured["body"]["model"] == "qwen4-35b-a3b-q8-0"


# --------------------------------------------------------------------------
# Registration: menu visibility and scope table
# --------------------------------------------------------------------------

def test_command_is_registered_globally_visible():
    command = next(
        (item for item in load_runtime_commands() if item.name == CONNECTOR),
        None,
    )
    assert command is not None
    assert command.callback.__module__ == "orchestrator.commands.localmodelwarmup"
    assert command.scope == SCOPE_GLOBAL
    assert command.panel_category == "models"
    assert command.panel_visible is True
    spec = scope_spec(CONNECTOR)
    assert spec is not None and spec.scope == SCOPE_GLOBAL


def test_command_appears_in_workbench_catalogue(tmp_path, no_transport_dispatch):
    from orchestrator.command_interaction_bridge import _catalogue

    runtime = _fake_runtime(tmp_path)
    runtime._is_authorized_user = lambda _uid: True
    catalogue = _catalogue(runtime, "en")
    names = {row["name"] for row in catalogue["commands"]}
    assert CONNECTOR in names