"""Supervision M2: the backend refuses what a dispatch locks.

The policy is a document, so these tests write real state files and read them
back through the same functions the server and the tool registry call.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time as clock_module
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from orchestrator.supervision import SupervisionStore
from orchestrator.supervision_apply import OverlayApplication
import os

import pytest

from orchestrator import supervision_guard
# The device owner's own account on the console, and this machine's service
# subject. Both are facts about who is calling, so tests inject them instead of
# depending on the machine they run on.
OWNER_IDENTITY = {
    "session_id": 2,
    "user_sid": "S-1-5-21-117609710-2025429175-1801674531-1001",
    "console_id": 2,
    "console_sid": "S-1-5-21-117609710-2025429175-1801674531-1001",
}
SERVICE_IDENTITY = {
    "session_id": 0,
    "user_sid": "S-1-5-18",
    "console_id": 2,
    "console_sid": "S-1-5-21-117609710-2025429175-1801674531-1001",
}
from orchestrator.runtime_model_selection import model_write_denial, set_backend_model
from orchestrator.runtime_pipeline import turn_admission_refusal
from orchestrator.supervision import SupervisionError, SupervisionService
from orchestrator.supervision_control import route_capability, tool_capability

from orchestrator.supervision_control import (
    CAPABILITIES,
    LOCKED_REASON,
    PROTECTED_REASON,
    WINDOW_REASON,
    ControlError,
    ControlPolicy,
    control_middleware,
    is_turn_route,
    load_policy,
    policy_from_state,
    protected_write_denial,
    reset_policy_cache,
    route_capability,
    tool_capability,
    validate_control,
)
from tools.registry import ToolRegistry

ADMINISTRATOR = {
    "instance": "admin-one",
    "endpoint": "http://127.0.0.1:9",
    "paired_at": "2026-01-01T00:00:00Z",
}
SWITCHES = ("administration", "control", "supervision")


def _config(home: Path) -> SimpleNamespace:
    return SimpleNamespace(bridge_home=str(home))


def _write_state(
    home: Path,
    *,
    role: str = "managed",
    control: dict | None = None,
    switches: dict | None = None,
) -> SupervisionStore:
    (home / "state").mkdir(parents=True, exist_ok=True)
    store = SupervisionStore(home / "state")

    def mutate(doc):
        doc["role"] = role
        doc["instance"] = "managed-one"
        doc["administrator"] = dict(ADMINISTRATOR) if role == "managed" else None
        doc["overlay"] = {"control": dict(control)} if control is not None else {}
        doc["switches"] = {
            **{name: False for name in SWITCHES},
            **(switches or {}),
        }
        doc["policy_version"] = 3

    store.transaction("managed-one", mutate)
    store.update_credentials(
        lambda cred: cred["self"].update(
            {"token": "tok_self", "administrator": "admin-one"}
        )
    )
    reset_policy_cache()
    return store


# ---- the document ---------------------------------------------------------


def test_validate_control_accepts_the_documented_shape():
    control = validate_control(
        {
            "enforce": True,
            "locked": ["agent.create", "tool.shell"],
            "usage_window": {"start": "08:00", "end": "22:00"},
        }
    )
    assert control == {
        "enforce": True,
        "locked": ["agent.create", "tool.shell"],
        "usage_window": {"start": "08:00", "end": "22:00"},
    }


def test_an_unknown_capability_is_refused():
    with pytest.raises(ControlError) as caught:
        validate_control({"enforce": True, "locked": ["agent.destroy"]})
    assert "unknown capability" in str(caught.value)
    assert "agent.modify" in str(caught.value)  # the vocabulary is named


def test_a_usage_window_must_be_a_real_hh_mm_pair():
    with pytest.raises(ControlError):
        validate_control({"enforce": True, "usage_window": {"start": "8:00", "end": "22:00"}})
    with pytest.raises(ControlError):
        validate_control({"enforce": True, "usage_window": {"start": "08:00", "end": "08:00"}})
    with pytest.raises(ControlError):
        validate_control({"enforce": True, "usage_window": {"start": "08:00", "end": "22:00", "days": []}})


def test_a_policy_is_inert_until_a_managed_instance_arms_it():
    armed = ControlPolicy(role="managed", enforce=True, locked=frozenset({"tool.shell"}))
    standalone = ControlPolicy(role="standalone", enforce=True, locked=frozenset({"tool.shell"}))
    administrator = ControlPolicy(role="administrator", enforce=True, locked=frozenset({"tool.shell"}))
    unarmed = ControlPolicy(role="managed", enforce=False, locked=frozenset({"tool.shell"}))
    assert armed.denial("tool.shell") == LOCKED_REASON
    assert standalone.denial("tool.shell") is None
    assert administrator.denial("tool.shell") is None
    assert unarmed.denial("tool.shell") is None


def test_a_usage_window_wraps_over_midnight_and_refuses_new_work():
    policy = ControlPolicy(
        role="managed",
        enforce=True,
        window=(time(22, 0), time(6, 0)),
    )
    assert policy.denial(None, datetime(2026, 1, 1, 23, 0)) is None
    assert policy.denial(None, datetime(2026, 1, 2, 5, 59)) is None
    assert policy.denial(None, datetime(2026, 1, 2, 6, 0)) == WINDOW_REASON
    assert policy.denial(None, datetime(2026, 1, 2, 12, 0)) == WINDOW_REASON


# ---- routes and tools -----------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "capability"),
    [
        ("POST", "/api/admin/add-agent", "agent.create"),
        ("DELETE", "/api/admin/agents/helper/deletion", "agent.delete"),
        ("PUT", "/api/agents/helper/agent-document", "agent.modify"),
        ("PATCH", "/api/agents/helper/metadata", "agent.modify"),
        ("POST", "/api/agents/helper/active", "agent.modify"),
        ("PUT", "/api/agents/helper/workzones/primary", "agent.modify"),
        ("PATCH", "/api/v1/agents/helper/settings/permissions", "agent.modify"),
        ("POST", "/api/admin/her-providers", "model.modify"),
        ("PATCH", "/api/admin/her-providers/openrouter", "model.modify"),
        ("DELETE", "/api/admin/her-providers/openrouter", "model.modify"),
        ("POST", "/api/admin/agents/helper/telegram-credential", "credential.modify"),
        ("POST", "/api/agents/helper/scheduler/jobs", "egress.automation"),
        ("DELETE", "/api/agents/helper/superloops/loop-1", "egress.automation"),
        ("POST", "/api/background-jobs", "egress.automation"),
        ("DELETE", "/api/v1/hal/rules/rule-1", "egress.automation"),
    ],
)
def test_each_locked_capability_names_the_routes_that_write_it(
    method: str, path: str, capability: str
):
    assert route_capability(method, path) == capability
    assert capability in CAPABILITIES


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/agents"),
        ("GET", "/api/models"),
        ("POST", "/api/chat"),
        ("GET", "/api/agents/helper/agent-document"),
        ("POST", "/api/admin/notify"),
    ],
)
def test_routes_that_write_nothing_locked_are_never_restricted(method: str, path: str):
    assert route_capability(method, path) is None


@pytest.mark.parametrize(
    ("tool", "capability"),
    [
        ("shell", "tool.shell"),
        ("bash", "tool.shell"),
        ("file_write", "tool.file_access"),
        ("apply_patch", "tool.file_access"),
        ("desktop_click", "tool.computer_use"),
        ("browser_click", "egress.internet"),
        ("web_fetch", "egress.internet"),
        ("hashi_scheduler_create", "egress.automation"),
        ("background_job_start", "egress.automation"),
    ],
)
def test_tools_map_to_the_capabilities_the_card_names(tool: str, capability: str):
    assert tool_capability(tool) == capability


def test_tools_outside_the_vocabulary_are_left_alone():
    assert tool_capability("frontend_publish_deliverable") is None
    assert tool_capability("memory_search") is None


def test_a_turn_outside_the_usage_window_is_a_turn_route():
    assert is_turn_route("POST", "/api/chat") is True
    assert is_turn_route("POST", "/api/bridge/message") is True
    assert is_turn_route("GET", "/api/chat") is False
    assert is_turn_route("POST", "/api/agents") is False


# ---- the HTTP surface -----------------------------------------------------


def _make_app(loader, extra_routes=()):
    """Built inside the running loop: an Application belongs to one loop."""

    app = web.Application(middlewares=[control_middleware(loader)])
    calls: list[str] = []

    async def mutation(request):
        calls.append(request.path)
        return web.json_response({"ok": True})

    async def reading(request):
        calls.append(request.path)
        return web.json_response({"ok": True})

    app["calls"] = calls
    app.router.add_post("/api/admin/add-agent", mutation)
    app.router.add_patch("/api/admin/her-providers/{name}", mutation)
    app.router.add_post("/api/users/helper/active", mutation)
    app.router.add_get("/api/agents", reading)
    app.router.add_post("/api/v1/supervision/status", reading)
    for method, route, handler in extra_routes:
        app.router.add_route(method, route, handler)
    return app


def _calls(factory, *requests: tuple[str, str]):
    """Every request of one test on one loop; the app is built inside it."""

    async def run():
        app = factory()
        async with TestClient(TestServer(app)) as client:
            answered = []
            for method, path in requests:
                response = await client.request(method, path)
                answered.append((response.status, await response.json()))
            return answered, app

    return asyncio.run(run())


def test_the_middleware_refuses_a_locked_route_before_the_handler_runs(tmp_path: Path):
    _write_state(tmp_path, control={"enforce": True, "locked": ["agent.create"]})
    answered, app = _calls(
        lambda: _make_app(lambda: load_policy(_config(tmp_path))),
        ("POST", "/api/admin/add-agent"),
    )
    status, body = answered[0]
    assert status == 403
    assert body == {
        "ok": False,
        "error": "supervision_control",
        "reason": LOCKED_REASON,
        "capability": "agent.create",
        "policy_version": 3,
    }
    assert app["calls"] == []  # the handler never ran


def test_the_middleware_lets_what_the_policy_does_not_name_through(tmp_path: Path):
    _write_state(tmp_path, control={"enforce": True, "locked": ["agent.create"]})
    answered, app = _calls(
        lambda: _make_app(lambda: load_policy(_config(tmp_path))),
        ("GET", "/api/agents"),
        ("PATCH", "/api/admin/her-providers/openrouter"),
        ("POST", "/api/users/helper/active"),
        # the escape hatch must always be reachable, or a lock could never be left
        ("POST", "/api/v1/supervision/status"),
    )
    assert [status for status, _ in answered] == [200, 200, 200, 200]
    assert sorted(app["calls"]) == sorted(
        [
            "/api/agents",
            "/api/admin/her-providers/openrouter",
            "/api/users/helper/active",
            "/api/v1/supervision/status",
        ]
    )


def test_a_policy_read_from_disk_applies_without_a_restart(tmp_path: Path):
    store = _write_state(tmp_path, control={"enforce": True, "locked": ["agent.create"]})

    async def run():
        app = _make_app(lambda: load_policy(_config(tmp_path)))
        async with TestClient(TestServer(app)) as client:
            locked = await client.post("/api/admin/add-agent")
            assert locked.status == 403

            def unlock(doc):
                doc["role"] = "managed"
                doc["overlay"] = {
                    "control": {"enforce": True, "locked": [], "usage_window": None}
                }

            store.transaction("managed-one", unlock)
            reset_policy_cache()
            opened = await client.post("/api/admin/add-agent")
            return locked.status, opened.status

    # One loop, two requests: the policy is re-read from disk between them, which
    # is what "applies without a restart" means.
    assert asyncio.run(run()) == (403, 200)


def test_the_middleware_refuses_a_turn_outside_the_usage_window(tmp_path: Path):
    _write_state(
        tmp_path,
        control={
            "enforce": True,
            "locked": [],
            "usage_window": {"start": "00:00", "end": "00:01"},
        },
    )

    async def chat(request):
        return web.json_response({"ok": True})

    async def read(request):
        return web.json_response({"ok": True})

    answered, _ = _calls(
        lambda: _make_app(
            lambda: load_policy(_config(tmp_path)),
            extra_routes=(("POST", "/api/chat", chat), ("GET", "/api/agents", read)),
        ),
        ("POST", "/api/chat"),
        ("GET", "/api/agents"),
    )
    assert [status for status, _ in answered] == [403, 200]


def test_nothing_is_refused_before_the_policy_is_armed(tmp_path: Path):
    _write_state(tmp_path, control={"enforce": False, "locked": ["agent.create"]})
    answered, _ = _calls(
        lambda: _make_app(lambda: load_policy(_config(tmp_path))),
        ("POST", "/api/admin/add-agent"),
    )
    assert answered[0][0] == 200


# ---- tool admission -------------------------------------------------------


def _registry(home: Path, workspace: Path) -> ToolRegistry:
    return ToolRegistry(
        allowed_tools=["*"],
        access_root=workspace,
        workspace_dir=workspace,
        secrets={},
        audit_context={"global_config": _config(home)},
    )


def test_tool_admission_refuses_a_locked_tool(tmp_path: Path):
    _write_state(tmp_path, control={"enforce": True, "locked": ["tool.shell"]})
    registry = _registry(tmp_path, tmp_path)
    denial = registry._check_supervision_control_gate(
        "shell", {"command": "echo hi"}, tool_call_id="call_1"
    )
    assert denial is not None
    assert denial.is_error is True
    assert denial.details["reason"] == LOCKED_REASON
    assert denial.details["capability"] == "tool.shell"
    assert "supervision control denied" in denial.output


def test_tool_admission_allows_what_the_policy_does_not_name(tmp_path: Path):
    _write_state(tmp_path, control={"enforce": True, "locked": ["tool.shell"]})
    registry = _registry(tmp_path, tmp_path)
    assert (
        registry._check_supervision_control_gate(
            "file_read", {"path": "notes.txt"}, tool_call_id="call_2"
        )
        is None
    )
    assert (
        registry._check_supervision_control_gate(
            "memory_search", {"query": "x"}, tool_call_id="call_3"
        )
        is None
    )


def test_the_policy_and_its_credential_cannot_be_written_by_a_tool(tmp_path: Path):
    _write_state(tmp_path, control={"enforce": True, "locked": []})
    policy = load_policy(_config(tmp_path))
    state = tmp_path / "state"
    assert (
        protected_write_denial(
            policy, _config(tmp_path), "file_write", {"path": str(state / "supervision.json")}
        )
        == PROTECTED_REASON
    )
    assert (
        protected_write_denial(
            policy,
            _config(tmp_path),
            "apply_patch",
            {"path": "state/supervision_credential.json"},
            workspace=tmp_path,
        )
        == PROTECTED_REASON
    )
    assert (
        protected_write_denial(
            policy,
            _config(tmp_path),
            "shell",
            {"command": "powershell -c \"Set-Content state\\supervision.json {}\""},
        )
        == PROTECTED_REASON
    )
    assert (
        protected_write_denial(
            policy, _config(tmp_path), "file_write", {"path": str(tmp_path / "notes.txt")}
        )
        is None
    )


def test_a_standalone_instance_leaves_every_path_alone(tmp_path: Path):
    _write_state(tmp_path, role="standalone", control={"enforce": True, "locked": ["tool.shell"]})
    policy = load_policy(_config(tmp_path))
    assert policy.active is False
    assert (
        protected_write_denial(
            policy,
            _config(tmp_path),
            "file_write",
            {"path": str(tmp_path / "state" / "supervision.json")},
        )
        is None
    )


# ---- deliver, record, escape ---------------------------------------------


def _dispatch(store: SupervisionStore, changes: dict, *, version: int = 4) -> dict:
    from orchestrator.supervision import SupervisionService

    applied: list[dict] = []

    class _Application:
        def apply(self, changes):  # the runtime entries are covered by M1 tests
            applied.append(dict(changes))
            return lambda: None

    service = SupervisionService(
        store=store,
        instance="managed-one",
        application=_Application(),
    )
    result = service.peer_apply(
        "tok_self",
        {
            "administrator": "admin-one",
            "command_id": "cmd_" + str(version),
            "policy_version": version,
            "changes": changes,
        },
    )
    return {**result, "written": applied}


def test_a_dispatched_control_section_replaces_the_previous_policy(tmp_path: Path):
    store = _write_state(
        tmp_path,
        control={"enforce": True, "locked": ["agent.create", "tool.shell"]},
        switches={"control": True},
    )
    first = _dispatch(
        store,
        {"control": {"enforce": True, "locked": ["tool.shell"]}},
        version=4,
    )
    assert first["applied"] == ["control"]
    reset_policy_cache()
    policy = load_policy(_config(tmp_path))
    # agent.create must not survive the replacement just because it was there before
    assert policy.locked == frozenset({"tool.shell"})
    assert policy.denial("agent.create") is None
    assert policy.denial("tool.shell") == LOCKED_REASON


def test_an_unreadable_control_section_is_refused_before_anything_is_applied(tmp_path: Path):
    store = _write_state(tmp_path, control={"enforce": True, "locked": []}, switches={"control": True})
    from orchestrator.supervision import SupervisionError

    with pytest.raises(SupervisionError) as caught:
        _dispatch(store, {"control": {"enforce": True, "locked": ["agent.destroy"]}}, version=5)
    assert caught.value.code == "invalid_control"
    reset_policy_cache()
    assert load_policy(_config(tmp_path)).locked == frozenset()


def test_the_control_section_is_not_written_into_the_runtime_config(tmp_path: Path):
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "agents.json").write_text(json.dumps({"agents": []}), encoding="utf-8")
    application = OverlayApplication(bridge_home=tmp_path)
    undo = application.apply({"control": {"enforce": True, "locked": ["tool.shell"]}})
    undo()
    assert json.loads((tmp_path / "agents.json").read_text(encoding="utf-8")) == {"agents": []}


def test_an_administrator_records_a_clock_skew_event(tmp_path: Path):
    from orchestrator.supervision import SupervisionService

    home = tmp_path / "admin"
    (home / "state").mkdir(parents=True, exist_ok=True)
    store = SupervisionStore(home / "state")
    store.transaction(
        "admin-one",
        lambda doc: (
            doc.update(
                {
                    "role": "administrator",
                    "instance": "admin-one",
                    "switches": {"administration": True, "control": True, "supervision": True},
                    "managed": {
                        "beta": {
                            "instance": "beta",
                            "endpoint": "http://beta.local:1234",
                            "health": "online",
                        }
                    },
                }
            )
        ),
    )
    store.update_credentials(
        lambda cred: cred["peers"].update({"beta": {"token": "tok_beta"}})
    )
    service = SupervisionService(store=store, instance="admin-one")
    service.peer_report(
        "tok_beta",
        {
            "instance": "beta",
            "kind": "heartbeat",
            "report_id": "hb_1",
            "sent_at_epoch": clock_module.time() - 900,
            "payload": {"cpu": 12},
        },
    )
    document = store.load("admin-one")
    events = [entry for entry in document.get("events") or [] if entry.get("kind") == "clock_skew"]
    assert len(events) == 1
    assert events[0]["instance"] == "beta"
    assert events[0]["skew_seconds"] >= 899
    assert document["managed"]["beta"]["clock_skew_seconds"] >= 899


def test_a_heartbeat_inside_the_threshold_records_no_event(tmp_path: Path):
    from orchestrator.supervision import SupervisionService

    home = tmp_path / "admin"
    (home / "state").mkdir(parents=True, exist_ok=True)
    store = SupervisionStore(home / "state")
    store.transaction(
        "admin-one",
        lambda doc: doc.update(
            {
                "role": "administrator",
                "instance": "admin-one",
                "switches": {"administration": True, "control": True, "supervision": True},
                "managed": {"beta": {"instance": "beta", "endpoint": "http://beta.local:1234", "health": "online"}},
            }
        ),
    )
    store.update_credentials(lambda cred: cred["peers"].update({"beta": {"token": "tok_beta"}}))
    service = SupervisionService(store=store, instance="admin-one")
    service.peer_report(
        "tok_beta",
        {
            "instance": "beta",
            "kind": "heartbeat",
            "report_id": "hb_2",
            "sent_at_epoch": clock_module.time() + 5,
            "payload": {},
        },
    )
    document = store.load("admin-one")
    assert [entry for entry in document.get("events") or [] if entry.get("kind") == "clock_skew"] == []


def test_the_owner_escape_hatch_returns_standalone_with_an_audit_trail(tmp_path: Path):
    from orchestrator.supervision_cli import reset

    store = _write_state(
        tmp_path,
        control={"enforce": True, "locked": ["agent.create", "tool.shell"]},
    )
    result = reset(
        tmp_path, reason="administrator unreachable for a week", identity=OWNER_IDENTITY
    )
    assert result["ok"] is True
    assert result["role"] == "standalone"
    assert result["audit"]["action"] == "escape_hatch"
    assert result["audit"]["reason"] == "administrator unreachable for a week"
    assert result["audit"]["role_before"] == "managed"

    document = store.load("managed-one")
    assert document["role"] == "standalone"
    assert document["overlay"] == {}
    assert document["audit"][-1]["action"] == "escape_hatch"
    assert store.credential_token("admin-one") == ""
    reset_policy_cache()
    assert load_policy(_config(tmp_path)).active is False


def test_the_escape_hatch_is_a_no_op_on_a_standalone_instance(tmp_path: Path):
    from orchestrator.supervision_cli import reset

    _write_state(tmp_path, role="standalone")
    result = reset(tmp_path, reason="nothing to do", identity=OWNER_IDENTITY)
    assert result == {"ok": True, "role": "standalone", "changed": False, "audit": None}


# ---- round 2: the runtime entries, the whole surface, the boundary ---------


def _turn_runtime(
    home: Path,
    engine: str = "ollama-api",
    provider: str = "",
    saved_v3: str | None = None,
):
    # A real target type, not a stand-in: the adapter field name (``provider``,
    # not ``engine``) is exactly what the round-2 finding was about.  ``saved_v3``
    # is the target saved in the HER v3 configuration, which a turn on another
    # backend must never consult.
    from orchestrator.her_v2.v3_config import HERv3ModelTarget

    saved = provider if saved_v3 is None else saved_v3
    # A real target refuses an empty provider, so only build one where a provider
    # was declared -- the same shape the runtime has.
    target = HERv3ModelTarget(provider=saved, model="test-model") if saved else None
    # Only ``.provider`` is read from the HER v2 configuration here.
    her_v2 = SimpleNamespace(provider=provider)
    return SimpleNamespace(
        config=SimpleNamespace(active_backend=engine),
        backend_manager=SimpleNamespace(
            get_her_v3_target=lambda: target,
            get_her_v2_configuration=lambda: her_v2,
        ),
        global_config=_config(home),
    )


def _widen(path: Path) -> None:
    """Hand write access to everybody, the way an out-of-band edit would."""

    if os.name == "nt":
        from orchestrator.live_runtime_acl import _windows_set_sddl

        _windows_set_sddl(path, "O:BAG:SYD:(A;;FA;;;SY)(A;;FA;;;WD)")
    else:
        path.chmod(0o666)


def test_the_runtime_model_write_is_refused_by_the_policy(tmp_path: Path):
    home = tmp_path / "locked"
    _write_state(home, control={"enforce": True, "locked": ["model.modify"]})
    runtime = _turn_runtime(home)
    assert model_write_denial(runtime)
    with pytest.raises(ValueError, match="model configuration"):
        set_backend_model(runtime, "ollama-api", "any-model")

    open_home = tmp_path / "open"
    _write_state(open_home, control={"enforce": True, "locked": []})
    assert model_write_denial(_turn_runtime(open_home)) is None


def test_a_locked_locality_refuses_a_new_turn(tmp_path: Path):
    local_home = tmp_path / "no-local"
    _write_state(local_home, control={"enforce": True, "locked": ["model.local"]})
    refusal = turn_admission_refusal(_turn_runtime(local_home, "ollama-api"))
    assert refusal and "model.local" in refusal
    # the same switch says nothing about work that leaves the machine
    assert turn_admission_refusal(_turn_runtime(local_home, "claude-cli")) is None

    cloud_home = tmp_path / "no-cloud"
    _write_state(cloud_home, control={"enforce": True, "locked": ["model.cloud"]})
    assert "model.cloud" in (turn_admission_refusal(_turn_runtime(cloud_home, "claude-cli")) or "")
    # the provider behind HER decides where the work actually runs
    assert turn_admission_refusal(_turn_runtime(cloud_home, "her-v2", "ollama-api")) is None
    assert "model.cloud" in (
        turn_admission_refusal(_turn_runtime(cloud_home, "her-v2", "openrouter-api")) or ""
    )


def test_a_closed_usage_window_refuses_a_new_turn(tmp_path: Path):
    home = tmp_path / "window"
    now = datetime.now()
    start = (now - timedelta(hours=2)).strftime("%H:%M")
    end = (now - timedelta(hours=1)).strftime("%H:%M")
    _write_state(
        home,
        control={"enforce": True, "locked": [], "usage_window": {"start": start, "end": end}},
    )
    refusal = turn_admission_refusal(_turn_runtime(home))
    assert refusal and WINDOW_REASON in refusal


def test_windows_desktop_actions_belong_to_computer_use():
    assert tool_capability("desktop_click") == "tool.computer_use"
    assert tool_capability("windows_click") == "tool.computer_use"
    assert tool_capability("windows_window_focus") == "tool.computer_use"
    # a neighbouring capability is not swallowed by the prefix
    assert tool_capability("file_read") == "tool.file_access"


def test_the_activity_surface_covers_patch_and_delete():
    agent = "/api/v1/agents/alpha/settings/activity"
    assert route_capability("POST", agent) == "egress.automation"
    assert route_capability("PATCH", agent + "/jobs/j1") == "egress.automation"
    assert route_capability("DELETE", agent + "/jobs/j1") == "egress.automation"


def test_the_state_documents_are_owner_only(tmp_path: Path):
    home = tmp_path / "guarded"
    store = _write_state(home)
    report = supervision_guard.permissions(store.directory)
    assert report["owner_only"] is True, report
    assert supervision_guard.owner_authorised(
        store.directory, identity=OWNER_IDENTITY
    ) == (True, "")


def test_a_loosened_boundary_blocks_the_local_release(tmp_path: Path):
    home = tmp_path / "loose"
    store = _write_state(home)
    service = SupervisionService(store=store, instance="managed-one")
    _widen(store.credential_path)
    report = supervision_guard.permissions(store.directory)
    assert report["owner_only"] is False, report
    with pytest.raises(SupervisionError) as caught:
        service.escape_hatch(reason="owner reset", identity=OWNER_IDENTITY)
    assert caught.value.code == supervision_guard.WINDOW_REASON
    # nothing was released: the lock is still in force
    assert service.status()["role"] == "managed"


def test_a_local_release_keeps_the_real_instance_name(tmp_path: Path):
    home = tmp_path / "identity"
    store = _write_state(home)
    document = store.load("local")  # the CLI's placeholder, not the identity
    assert document["instance"] == "managed-one"
    service = SupervisionService(store=store, instance=str(document["instance"]))
    assert (
        service.escape_hatch(reason="owner reset", identity=OWNER_IDENTITY)["role"]
        == "standalone"
    )
    assert store.load("local")["instance"] == "managed-one"
    assert SupervisionService(store=store, instance="managed-one").status()["instance"] == (
        "managed-one"
    )


def test_a_real_herv3_target_decides_its_own_locality(tmp_path: Path):
    """The adapter field, not the engine name, says whether work stays on this box.

    ``HERv3ModelTarget`` names the inference adapter ``provider``; a local target
    behind HER must be local work, and a cloud one must not be.
    """

    local_home = tmp_path / "local"
    _write_state(local_home, control={"enforce": True, "locked": ["model.local"]})
    cloud_home = tmp_path / "cloud"
    _write_state(cloud_home, control={"enforce": True, "locked": ["model.cloud"]})

    # A local adapter behind HER is local work: model.local decides it, and the
    # cloud switch must not.
    assert turn_admission_refusal(_turn_runtime(local_home, "her-v3", "ollama-api")) is not None
    assert turn_admission_refusal(_turn_runtime(cloud_home, "her-v3", "ollama-api")) is None

    # A cloud adapter is the mirror image.
    assert turn_admission_refusal(_turn_runtime(cloud_home, "her-v3", "openrouter-api")) is not None
    assert turn_admission_refusal(_turn_runtime(local_home, "her-v3", "openrouter-api")) is None


def test_an_agent_session_cannot_release_the_lock(tmp_path: Path):
    """The service's own process is not the device owner, whatever the ACL says."""

    from orchestrator import supervision_guard as guard
    from orchestrator.supervision import SupervisionError

    store = _write_state(tmp_path, control={"enforce": True, "locked": ["tool.shell"]})
    service = SupervisionService(
        instance="managed-one", store=store, secrets_path=tmp_path / "secrets.json"
    )

    with pytest.raises(SupervisionError) as refused:
        service.escape_hatch(reason="agent tried", identity=SERVICE_IDENTITY)
    assert refused.value.code == guard.WINDOW_REASON
    assert store.load("managed-one")["role"] == "managed"

    # The device owner's own console still releases it.
    released = service.escape_hatch(reason="owner reset", identity=OWNER_IDENTITY)
    assert released["role"] == "standalone"


def test_a_same_principal_edit_shows_up_as_state_modified(
    tmp_path: Path, monkeypatch
):
    """An edit that leaves the ACL intact still changes the reported digest."""

    from orchestrator.supervision import SupervisionService

    home = tmp_path / "admin"
    (home / "state").mkdir(parents=True, exist_ok=True)
    store = SupervisionStore(home / "state")
    store.transaction(
        "admin-one",
        lambda doc: doc.update(
            {
                "role": "administrator",
                "instance": "admin-one",
                "switches": {
                    "administration": True,
                    "control": True,
                    "supervision": True,
                },
                "managed": {
                    "beta": {
                        "instance": "beta",
                        "endpoint": "http://beta.local:1234",
                        "health": "online",
                    }
                },
            }
        ),
    )
    store.update_credentials(
        lambda credentials: credentials["peers"].update({"beta": {"token": "tok_beta"}})
    )
    service = SupervisionService(store=store, instance="admin-one")

    def heartbeat(report_id: str, digest: str) -> None:
        service.peer_report(
            "tok_beta",
            {
                "instance": "beta",
                "kind": "heartbeat",
                "report_id": report_id,
                "sent_at_epoch": clock_module.time(),
                "payload": {
                    "policy_version": 3,
                    "role": "managed",
                    "state_digest": digest,
                },
            },
        )

    def edits():
        return [
            event
            for event in store.load("admin-one").get("events") or []
            if event.get("kind") == "state_modified"
        ]

    # The managed side really reports a digest of its own effective policy.
    managed = _write_state(
        tmp_path / "managed", control={"enforce": True, "locked": ["tool.shell"]}
    )
    other = _write_state(
        tmp_path / "managed-2",
        control={"enforce": True, "locked": ["tool.shell", "model.local"]},
    )
    managed_service = SupervisionService(store=managed, instance="managed-one")
    captured: dict = {}

    def capture(url, payload, **kwargs):
        captured.update(payload)
        return 200, {"ok": True, "instance": "admin-one"}

    managed.transaction(
        "managed-one",
        lambda doc: doc.update(
            {
                "trusted_endpoints": [
                    str((doc.get("administrator") or {}).get("endpoint") or "")
                ]
            }
        ),
    )
    monkeypatch.setattr(managed_service.transport, "post_json", capture)
    managed_service.report("heartbeat")
    body = captured.get("payload") if isinstance(captured.get("payload"), dict) else captured
    digest = str(body["state_digest"])
    assert len(digest) == 64 and digest == managed_service._state_digest()
    assert (
        SupervisionService(store=other, instance="managed-one")._state_digest() != digest
    )

    heartbeat("hb_one", "a" * 64)  # baseline
    heartbeat("hb_two", "a" * 64)  # unchanged
    assert edits() == []
    heartbeat("hb_three", "b" * 64)  # same version, different document
    assert len(edits()) == 1
    assert edits()[0]["instance"] == "beta"


# ---- round 3: the target of the turn that runs, and who may release ---------


def _locality(home: Path, **kwargs):
    from orchestrator.supervision_control import active_engines, load_policy, turn_denial

    runtime = _turn_runtime(home, **kwargs)
    policy = load_policy(runtime.global_config)
    engine, provider = active_engines(runtime)
    return turn_denial(policy, engine, provider)


def test_a_saved_herv3_target_never_decides_another_backends_locality(
    tmp_path: Path,
):
    """A turn on Ollama is local work even when the saved HERV3 target is cloud."""

    local_locked = tmp_path / "local-locked"
    _write_state(local_locked, control={"enforce": True, "locked": ["model.local"]})
    denial = _locality(local_locked, engine="ollama-api", saved_v3="hermes")
    # Judged by a target this turn does not use, the Ollama turn looked like
    # off-box work and the local lock let it through.
    assert denial is not None and denial[0] == "model.local"

    cloud_locked = tmp_path / "cloud-locked"
    _write_state(cloud_locked, control={"enforce": True, "locked": ["model.cloud"]})
    # ... and the cloud switch has nothing to say about local work.
    assert _locality(cloud_locked, engine="ollama-api", saved_v3="hermes") is None


def test_the_registered_her_backend_is_judged_by_the_target_it_runs(
    tmp_path: Path,
):
    """``her-v2`` runs the HERV3 adapter, so its target names the locality.

    The older HER v2 selection in the artifact is not what executes the turn:
    ``_build_adapter_config`` builds the adapter from ``get_her_v3_target()``.
    Reading the older selection let a saved on-box answer hide off-box work, and
    a saved off-box answer hide on-box work.
    """

    home = tmp_path / "herv2-cloud"
    _write_state(home, control={"enforce": True, "locked": ["model.cloud"]})
    # Saved selection says on-box; the target that runs is off-box.
    denial = _locality(home, engine="her-v2", provider="ollama-api", saved_v3="hermes")
    assert denial is not None and denial[0] == "model.cloud"

    local_locked = tmp_path / "herv2-local"
    _write_state(local_locked, control={"enforce": True, "locked": ["model.local"]})
    # Saved selection says off-box; the target that runs is on-box.
    denial = _locality(
        local_locked, engine="her-v2", provider="hermes", saved_v3="ollama-api"
    )
    assert denial is not None and denial[0] == "model.local"


def test_another_process_cannot_write_the_locked_documents(tmp_path: Path):
    """The write boundary is the kernel's, not the calling principal's.

    A same-principal Agent could otherwise rewrite the policy it is bound by. The
    hold is what stops it, so this runs a real second process rather than
    inspecting permissions.
    """

    import subprocess
    import sys as _sys

    home = tmp_path / "held"
    _write_state(home, control={"enforce": True, "locked": ["model.local"]})
    store = SupervisionStore(home / "state")
    script = "import sys; open(sys.argv[1], 'a').close()"

    def writer():
        return subprocess.run(
            [_sys.executable, "-c", script, str(store.state_path)],
            capture_output=True,
            text=True,
        )

    try:
        assert supervision_guard.permissions(store.directory)["write_denied"] is True
        denied = writer()
        assert denied.returncode != 0, "another process wrote the managed document"
        assert "PermissionError" in (denied.stderr or ""), denied.stderr

        # The denial comes from the hold, not from a mode bit: hand the service's
        # own access back and the same writer gets in.
        supervision_guard.release_write_denied(store.directory)
        assert supervision_guard.permissions(store.directory)["write_denied"] is False
        assert writer().returncode == 0
    finally:
        supervision_guard.release_write_denied()


def test_releasing_the_lock_needs_the_owners_account(tmp_path: Path):
    """Owner allowed, service subject and another account refused."""

    home = tmp_path / "authority"
    _write_state(home, control={"enforce": True, "locked": ["model.local"]})
    store = SupervisionStore(home / "state")

    authorised, detail = supervision_guard.owner_authorised(
        store.directory, identity=OWNER_IDENTITY
    )
    assert authorised is True, detail

    refused, detail = supervision_guard.owner_authorised(
        store.directory, identity=SERVICE_IDENTITY
    )
    assert refused is False
    assert "service session" in detail or "service subject" in detail, detail

    # Same account, but from inside the service: still not the console.
    refused, detail = supervision_guard.owner_authorised(
        store.directory, identity={**OWNER_IDENTITY, "session_id": 0}
    )
    assert refused is False and "session 0" in detail, detail

    # A different account in the console session is not the owner either.
    refused, detail = supervision_guard.owner_authorised(
        store.directory,
        identity={**OWNER_IDENTITY, "user_sid": "S-1-5-21-1-2-3-5555"},
    )
    assert refused is False and "console user" in detail, detail

    # ... and a boundary anybody can write is not the owner's either.
    _widen(store.state_path)
    refused, detail = supervision_guard.owner_authorised(
        store.directory, identity=OWNER_IDENTITY
    )
    assert refused is False and ("owner-only" in detail or "inherits" in detail), detail


def test_this_process_is_not_the_device_owner():
    """Read the kernel, not a fixture: what the service and its children are."""

    import os as _os

    authorised, detail, facts = supervision_guard.release_identity()
    if _os.name == "nt":
        assert facts["mechanism"] == "windows-token"
        assert facts["user_sid"], "the calling identity must be readable"
        if facts["user_sid"] in supervision_guard.SERVICE_SUBJECT_SIDS:
            # This is the real answer on a machine where the Agent runs as the
            # service: refused either for its session or for its subject.
            assert authorised is False
            assert "service" in detail, detail
        else:  # a machine whose runner is the owner's own account
            assert facts["session_id"] == facts["console_session_id"] or not authorised
    else:
        assert facts["mechanism"] == "posix-tty"
        if _os.geteuid() == 0:
            assert authorised is False and "root" in detail

# ---- round 4: the boundary a restart inherits, and releasing a held lock -----


def test_a_restarting_server_protects_the_lock_it_inherits(tmp_path: Path):
    """A process that loads managed state takes the boundary before publishing."""

    home = tmp_path / "restart"
    _write_state(home, control={"enforce": True, "locked": ["model.local"]})
    store = SupervisionStore(home / "state")
    # A fresh process holds nothing yet: this is the state right after a restart.
    supervision_guard.release_write_denied(store.directory)
    assert supervision_guard.write_denied(store.directory) is False

    from orchestrator import supervision

    server = SimpleNamespace(
        global_config=SimpleNamespace(
            bridge_home=home,
            config_path=None,
            secrets_path=None,
            instance_id="wired-one",
        ),
        app=web.Application(),
        _v1_owner_id=lambda request: "owner-one",
        _check_admin_auth=lambda request: True,
    )
    supervision.register_routes(server)

    assert getattr(server, "supervision_api", None) is not None
    assert supervision_guard.write_denied(store.directory) is True
    # The adopted state is still the managed one, not a fresh standalone.
    assert store.load("local")["role"] == "managed"


def test_a_standalone_process_adopts_nothing(tmp_path: Path):
    """A restart with no lock stays out of the way (control for the adopt path)."""

    home = tmp_path / "plain"
    store = SupervisionStore(home / "state")
    service = SupervisionService(store=store, instance="plain-one")
    assert service.adopt_boundary() == {"role": "standalone", "protected": False}
    assert supervision_guard.write_denied(store.directory) is False


_windows_only = pytest.mark.skipif(
    os.name != "nt", reason="only Windows keeps the documents open against writers"
)

_HOLDER = "\n".join(
    [
        "import json, sys, threading",
        "from pathlib import Path",
        "from orchestrator import supervision_guard",
        "from orchestrator.supervision import SupervisionService, SupervisionStore",
        "store = SupervisionStore(Path(sys.argv[1]) / 'state')",
        "service = SupervisionService(store=store, instance='managed-one')",
        "reported = json.loads(sys.argv[2])",
        "stop = threading.Event()",
        "def answer(reason, facts):",
        "    print('asked ' + json.dumps({'reason': reason, 'facts': dict(facts)}), flush=True)",
        "    result = service._answer_release(reason, facts)",
        "    print('answered ' + json.dumps(result), flush=True)",
        "    return result",
        "supervision_guard.hold_write_denied(store.directory)",
        "print('holding', flush=True)",
        "supervision_guard.serve_release_requests(",
        "    store.directory, answer, caller=lambda connection: reported, stop=stop",
        ")",
    ]
)


def _holder(home: Path, reported: dict):
    """A separate process that holds the documents and answers one request.

    ``reported`` stands in for what the operating system would report about the
    caller: a test cannot sign in as the machine's console user.
    """

    process = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(home), json.dumps(reported)],
        cwd=str(Path(__file__).resolve().parents[1]),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    started = process.stdout.readline().strip()
    assert started == "holding", (started, process.stderr.read())
    return process


def _release_from_another_process(directory: Path) -> dict:
    """Ask a holder from a child running in this service session."""

    script = "\n".join(
        [
            "import json, sys",
            "from pathlib import Path",
            "from orchestrator import supervision_guard",
            "answer = supervision_guard.request_release(",
            "    Path(sys.argv[1]), reason='owner request', timeout=30.0)",
            "print(json.dumps(answer))",
        ]
    )
    finished = subprocess.run(
        [sys.executable, "-c", script, str(directory)],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert finished.returncode == 0, finished.stderr[-1200:]
    return json.loads(finished.stdout.strip().splitlines()[-1])


@_windows_only
def test_the_owner_can_release_while_the_service_holds_the_documents(tmp_path: Path):
    """The holder answers the request: the owner never writes the documents."""

    from orchestrator.supervision_cli import reset as release_from_this_machine

    home = tmp_path / "held"
    _write_state(home, control={"enforce": True, "locked": ["model.local"]})
    store = SupervisionStore(home / "state")
    supervision_guard.release_write_denied(store.directory)

    holder = _holder(home, OWNER_IDENTITY)
    try:
        result = release_from_this_machine(
            home, reason="owner released the machine", identity=OWNER_IDENTITY
        )
        asked = holder.stdout.readline().strip()
        answered = holder.stdout.readline().strip()
    finally:
        if holder.poll() is None:
            holder.terminate()
        holder.wait(timeout=10)
        supervision_guard.release_write_denied(store.directory)

    assert asked.startswith("asked "), (asked, holder.stderr.read())
    assert json.loads(asked[len("asked ") :])["facts"] == supervision_guard.release_identity(**OWNER_IDENTITY)[2]
    assert answered.startswith("answered "), (answered, holder.stderr.read())
    assert result.get("ok") is True, result
    assert result.get("role") == "standalone"
    document = store.load("local")
    assert document["role"] == "standalone"
    assert document["audit"][-1]["action"] == "escape_hatch"
    assert document["audit"][-1]["actor"] == "local-owner"
    assert "release request from" in str(document["audit"][-1]["authority"])


def _raw_release_exchange(directory, payload):
    """Speak the release pipe by hand: identity is ours, the body is arbitrary."""

    import time
    import _winapi

    handle = supervision_guard._connect_release(
        supervision_guard.release_pipe_name(str(directory)), time.monotonic() + 10.0
    )
    try:
        if payload is not None:
            _winapi.WriteFile(handle, payload)
        try:
            return supervision_guard._receive_release(handle, time.monotonic() + 10.0)
        except (OSError, ValueError, TimeoutError):
            return {}
    finally:
        _winapi.CloseHandle(handle)


@_windows_only
def test_a_release_answers_before_its_departure_notice_finishes(tmp_path: Path):
    """The removal is the receipt; an owed notice cannot hold it."""

    home = tmp_path / "notice-behind"
    store = _write_state(home, control={"enforce": True, "locked": ["model.local"]})
    service = SupervisionService(store=store, instance="managed-one")
    entered: list = []
    let_notice = threading.Event()
    deliver = service._finish_rollback_notice

    def paused_notice():
        # An administrator that cannot be reached yet: the notice is still owed
        # while the owner's answer is already on its way back.
        entered.append(True)
        let_notice.wait(20)
        return deliver()

    service._finish_rollback_notice = paused_notice
    stop = threading.Event()
    thread = threading.Thread(
        target=supervision_guard.serve_release_requests,
        args=(store.directory, service._answer_release),
        kwargs={"caller": lambda process_id: dict(OWNER_IDENTITY), "stop": stop},
        daemon=True,
    )
    thread.start()
    try:
        started = clock_module.monotonic()
        answer = supervision_guard.request_release(
            store.directory, reason="owner asks", timeout=6.0
        )
        elapsed = clock_module.monotonic() - started
        assert entered, "the departure notice was never started"
        assert store.load("local")["role"] == "standalone"
        assert service._pending_notices(), "the notice is owed and must be recorded"
    finally:
        let_notice.set()
        stop.set()
        thread.join(10)

    assert answer.get("answered") is True, answer
    assert answer.get("ok") is True, answer
    assert answer.get("role") == "standalone", answer
    assert answer.get("notice_pending") is True, answer
    assert elapsed < 5.0, elapsed


@_windows_only
def test_a_caller_that_cannot_be_the_owner_is_refused_before_its_frame_is_read(
    tmp_path: Path,
):
    """The holder judges the caller first, so no body of theirs is decoded."""

    home = tmp_path / "before-decode"
    store = _write_state(home, control={"enforce": True, "locked": ["model.local"]})
    consulted: list = []

    def answer(reason, facts):
        consulted.append(reason)
        return {"ok": True, "role": "standalone"}

    stop = threading.Event()
    thread = threading.Thread(
        target=supervision_guard.serve_release_requests,
        args=(store.directory, answer),
        kwargs={"stop": stop},
        daemon=True,
    )
    thread.start()
    try:
        # A body no decoder could accept: a frame error here would mean the
        # holder read (and decoded) the request before judging the caller.
        refused = _raw_release_exchange(store.directory, b"not json at all")
        # A caller that sends nothing is judged on identity alone.
        silent = _raw_release_exchange(store.directory, None)
    finally:
        stop.set()
        thread.join(5)

    assert refused.get("error") == supervision_guard.WINDOW_REASON, refused
    assert silent.get("error") == supervision_guard.WINDOW_REASON, silent
    assert consulted == [], consulted
    assert store.load("local")["role"] == "managed"


@_windows_only
def test_an_agent_shaped_process_cannot_ask_the_holder_to_release(tmp_path: Path, monkeypatch):
    """The holder believes the system about the caller, never the request."""

    home = tmp_path / "service-caller"
    store = _write_state(home, control={"enforce": True, "locked": ["model.local"]})
    # An administrator that refuses the connection at once: an accepted release
    # must not wait on a network timeout for the red proof to stay fast.
    store.transaction(
        "managed-one",
        lambda doc: doc["administrator"].update(
            {"endpoint": "http://127.0.0.1:9/api/v1/supervision"}
        ),
    )
    service = SupervisionService(store=store, instance="managed-one")
    seen: list = []
    stop = threading.Event()

    def no_read(*args):
        seen.append("read")
        raise AssertionError("an unauthorised request reached the decoder")

    monkeypatch.setattr(supervision_guard, "_receive_release", no_read)

    def answer(reason, facts):
        seen.append("handler")
        return service._answer_release(reason, facts)

    thread = threading.Thread(
        target=supervision_guard.serve_release_requests,
        args=(store.directory, answer),
        kwargs={"stop": stop},
        daemon=True,
    )
    thread.start()
    try:
        refused = _release_from_another_process(store.directory)
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive()

    assert refused.get("ok") is False, refused
    assert refused.get("error") == supervision_guard.WINDOW_REASON, refused
    assert "device-owner" in str(refused.get("message") or ""), refused
    assert seen == [], "a caller refused by the OS identity gate cannot reach the release handler"
    assert store.load("local")["role"] == "managed"


def test_a_platform_without_the_hold_serves_no_request(tmp_path: Path, monkeypatch):
    """Where the owner can write for itself, nothing is served or asked."""

    monkeypatch.setattr(supervision_guard, "delegation_needed", lambda: False)
    called: list = []

    asked_to_stop = threading.Event()
    asked_to_stop.set()
    served = supervision_guard.serve_release_requests(
        tmp_path, lambda reason, facts: called.append(reason) or {}, stop=asked_to_stop
    )

    assert served is False
    assert called == []
    assert supervision_guard.request_release(tmp_path, reason="x", timeout=0.2) == {
        "ok": False,
        "answered": False,
        "error": "release_requires_delegation",
    }


@_windows_only
def test_stalled_owner_connection_does_not_block_the_next_release(tmp_path: Path, monkeypatch):
    import _winapi
    import time

    monkeypatch.setattr(supervision_guard, "RELEASE_WAIT_SECONDS", 1.0)
    stop = threading.Event()
    seen: list[str] = []

    def answer(reason, facts):
        seen.append(reason)
        return {"ok": True, "role": "standalone", "changed": False, "audit": None}

    thread = threading.Thread(
        target=supervision_guard.serve_release_requests,
        args=(tmp_path, answer),
        kwargs={"caller": lambda handle: OWNER_IDENTITY, "stop": stop},
        daemon=True,
    )
    thread.start()
    pipe = supervision_guard.release_pipe_name(tmp_path)
    try:
        deadline = time.monotonic() + 5
        handle = supervision_guard._connect_release(pipe, deadline)
        try:
            assert supervision_guard._receive_release(handle, deadline) == {"ready": True}
            with pytest.raises((OSError, ValueError)) as closed:
                supervision_guard._receive_release(handle, deadline)
            assert not isinstance(closed.value, TimeoutError), "the holder must close the stalled connection"
        finally:
            _winapi.CloseHandle(handle)

        deadline = time.monotonic() + 5
        handle = supervision_guard._connect_release(pipe, deadline)
        try:
            assert supervision_guard._receive_release(handle, deadline) == {"ready": True}
            supervision_guard._send_release(handle, {"reason": "check", "extra": True}, deadline)
            assert supervision_guard._receive_release(handle, deadline) == {
                "ok": False, "error": "release_request_unreadable",
            }
        finally:
            _winapi.CloseHandle(handle)

        result = supervision_guard.request_release(tmp_path, reason="owner retries", timeout=5)
        assert result.get("ok") is True, result
        assert seen == ["owner retries"]
        deadline = time.monotonic() + 5
        handle = supervision_guard._connect_release(pipe, deadline)
        try:
            assert supervision_guard._receive_release(handle, deadline) == {"ready": True}
            stop.set()
            thread.join(2)
            assert not thread.is_alive()
        finally:
            _winapi.CloseHandle(handle)
    finally:
        stop.set()
        thread.join(2)


@_windows_only
@pytest.mark.parametrize("silent", [True, False], ids=["silent", "invalid-reply"])
def test_release_client_reports_an_unknown_outcome_without_a_valid_reply(tmp_path: Path, silent: bool):
    import _winapi
    import time

    stop = threading.Event()
    read = threading.Event()
    handle = supervision_guard._listen_release(supervision_guard.release_pipe_name(tmp_path), first=True)

    def serve_once():
        try:
            operation = _winapi.ConnectNamedPipe(handle, overlapped=True)
            supervision_guard._wait_release_io(operation, None, stop)
            deadline = time.monotonic() + 3
            supervision_guard._send_release(handle, {"ready": True}, deadline, stop)
            if supervision_guard._receive_release(handle, deadline, stop) == {"reason": "owner request"}:
                read.set()
            if not silent:
                supervision_guard._send_release(handle, {"ok": True, "role": "standalone"}, deadline)
            stop.wait(3)
        finally:
            _winapi.CloseHandle(handle)

    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    try:
        result = supervision_guard.request_release(tmp_path, reason="owner request", timeout=0.5)
        assert read.is_set(), "the holder received the request before it stalled"
        assert result["ok"] is False
        assert result["answered"] is False
        assert result["error"] == "release_outcome_unknown"
        assert "check" in result["message"].lower()
        assert thread.is_alive()
    finally:
        stop.set()
        thread.join(3)
    assert not thread.is_alive()


@_windows_only
@pytest.mark.asyncio
@pytest.mark.parametrize("client_timeout", [0.75, 8.0], ids=["cli-timeout", "cli-receives-result"])
async def test_shutdown_waits_for_an_admitted_owner_release(
    tmp_path: Path, monkeypatch, client_timeout: float,
):
    from orchestrator.workbench_api import WorkbenchApiServer

    store = _write_state(tmp_path, control={"enforce": True, "locked": ["model.local"]})
    service = SupervisionService(store=store, instance="managed-one")
    config_path = tmp_path / "agents.json"
    config_path.write_text('{"agents": []}', encoding="utf-8")
    config = SimpleNamespace(bridge_home=str(tmp_path), api_host="127.0.0.1", workbench_port=0)
    api = WorkbenchApiServer(
        config_path=config_path, global_config=config, reconcile_session_runs=False,
    )
    admitted = threading.Event()
    finish = threading.Event()
    notices = []
    notice_attempted = threading.Event()

    def notify(endpoint, token, payload, **kwargs):
        delivered = bool(notices)
        notices.append((endpoint, payload["kind"]))
        notice_attempted.set()
        return delivered

    monkeypatch.setattr(service, "_notify_report", notify)

    def answer(reason, facts):
        admitted.set()
        assert finish.wait(20)
        return service._answer_release(reason, facts)

    def serve_holder(*, stop):
        return supervision_guard.serve_release_requests(
            store.directory, answer, caller=lambda handle: OWNER_IDENTITY, stop=stop,
        )

    api.supervision_api = SimpleNamespace(service=SimpleNamespace(serve_release_requests=serve_holder))
    await api.start()
    holder = api._supervision_release_thread
    stop = api._supervision_release_stop
    client = asyncio.create_task(asyncio.to_thread(
        supervision_guard.request_release, store.directory, reason="owner release",
        timeout=client_timeout,
    ))
    successor = None
    shutdown = None
    try:
        assert await asyncio.to_thread(admitted.wait, 5)
        shutdown = asyncio.create_task(api.shutdown())
        assert await asyncio.to_thread(stop.wait, 5)
        settle_window = 10.5 if client_timeout < 1 else 0.25
        done, _ = await asyncio.wait({shutdown}, timeout=settle_window)
        assert not done, "shutdown returned while an admitted release still owned writes"
        assert api._supervision_release_thread is holder
        assert not api.is_listener_alive()
        if client_timeout < 1:
            assert (await client)["error"] == "release_outcome_unknown"
            contended = threading.Event()
            listen = supervision_guard._listen_release

            def observe_listener(name, *, first=False):
                try:
                    return listen(name, first=first)
                except OSError:
                    contended.set()
                    raise

            monkeypatch.setattr(supervision_guard, "_listen_release", observe_listener)
            successor = WorkbenchApiServer(
                config_path=config_path,
                global_config=SimpleNamespace(
                    bridge_home=str(tmp_path), api_host="127.0.0.1", workbench_port=api.bound_port,
                ),
                reconcile_session_runs=False,
            )
            serve = service.serve_release_requests
            monkeypatch.setattr(service, "serve_release_requests", lambda *, stop: serve(
                stop=stop, caller=lambda handle: OWNER_IDENTITY,
            ))
            successor.supervision_api = SimpleNamespace(service=service)
            await successor.start()
            assert await asyncio.to_thread(contended.wait, 5)
        finish.set()
        await asyncio.wait_for(shutdown, 5)
        result = await client
        if successor is not None:
            recovered = await asyncio.to_thread(
                supervision_guard.request_release, store.directory, reason="confirm result", timeout=5,
            )
            assert recovered["ok"] is True, recovered
            assert (recovered["answered"], recovered["role"], recovered["changed"]) == (
                True, "standalone", False,
            )
    finally:
        finish.set()
        stop.set()
        await asyncio.to_thread(holder.join, 5)
        await asyncio.gather(client, *(task for task in (shutdown,) if task is not None))
        if successor is not None:
            await asyncio.wait_for(successor.shutdown(), 5)

    assert not holder.is_alive()
    assert api._supervision_release_thread is None
    if client_timeout > 1:
        assert (result["ok"], result["answered"], result["role"]) == (True, True, "standalone")
    document = store.load("managed-one")
    assert document["role"] == "standalone"
    assert [entry["reason"] for entry in document["audit"]] == ["owner release"]
    assert store.credential_token("admin-one") == ""
    assert await asyncio.to_thread(notice_attempted.wait, 5)
    assert service.flush_pending_notice()["delivered"] == 1
    assert notices == [(ADMINISTRATOR["endpoint"], "unpair")] * 2


@_windows_only
def test_release_transport_bounds_message_size_in_both_directions(monkeypatch):
    import _winapi
    import time

    requested = []

    def read_frame(handle, size, *, overlapped):
        requested.append(size)
        return object(), 0

    monkeypatch.setattr(_winapi, "ReadFile", read_frame)
    monkeypatch.setattr(
        supervision_guard, "_wait_release_io",
        lambda *args: (supervision_guard.RELEASE_FRAME_BYTES, _winapi.ERROR_MORE_DATA),
    )
    deadline = time.monotonic() + 2
    with pytest.raises(ValueError, match="oversized release frame"):
        supervision_guard._receive_release(0, deadline)
    assert requested == [supervision_guard.RELEASE_FRAME_BYTES]
    with pytest.raises(ValueError, match="oversized release frame"):
        supervision_guard._send_release(0, {"reason": "x" * supervision_guard.RELEASE_FRAME_BYTES}, deadline)


@_windows_only
def test_a_successor_listener_recovers_after_an_admitted_release_outlives_the_stop_wait(
    tmp_path: Path,
):
    """A release still settling at stop must not cost the owner its way back in."""

    store = _write_state(
        tmp_path / "successor", control={"enforce": True, "locked": ["model.local"]}
    )
    service = SupervisionService(store=store, instance="managed-one")
    entered = threading.Event()
    let_handler_finish = threading.Event()

    def slow_answer(reason, facts):
        entered.set()
        let_handler_finish.wait(20)
        return service._answer_release(reason, facts)

    first_stop = threading.Event()
    first = threading.Thread(
        target=supervision_guard.serve_release_requests,
        args=(store.directory, slow_answer),
        kwargs={"caller": lambda process_id: dict(OWNER_IDENTITY), "stop": first_stop},
        daemon=True,
    )
    first.start()

    first_answer: dict = {}

    def owner_asks():
        first_answer.update(
            supervision_guard.request_release(store.directory, reason="owner asks", timeout=10.0)
        )

    call = threading.Thread(target=owner_asks, daemon=True)
    call.start()
    assert entered.wait(5), "the admitted release never reached the handler"

    # The stop wait expires while the handler is still settling the release: the
    # retiring listener is alive and keeps the pipe name (reviewer's fixture).
    first_stop.set()
    first.join(0.5)
    assert first.is_alive(), "the fixture must keep the old listener past the stop wait"

    successor_stop = threading.Event()
    served: list = []

    def answer(reason, facts):
        served.append(reason)
        return {"ok": True, "role": "standalone", "changed": False, "audit": None}

    successor = threading.Thread(
        target=supervision_guard.serve_release_requests,
        args=(store.directory, answer),
        kwargs={"caller": lambda process_id: dict(OWNER_IDENTITY), "stop": successor_stop},
        daemon=True,
    )
    successor.start()
    try:
        let_handler_finish.set()
        call.join(15)
        deadline = clock_module.monotonic() + 15
        second: dict = {}
        while clock_module.monotonic() < deadline:
            second = supervision_guard.request_release(
                store.directory, reason="after restart", timeout=2.0
            )
            if second.get("answered"):
                break
    finally:
        let_handler_finish.set()
        successor_stop.set()
        first_stop.set()
        successor.join(15)
        first.join(15)

    assert first_answer.get("answered") is True, first_answer
    assert first_answer.get("ok") is True, first_answer
    assert second.get("answered") is True, second
    assert second.get("ok") is True, second
    assert served == ["after restart"], served
    assert not successor.is_alive()


def test_a_restart_keeps_the_retiring_listener_and_its_own_stop_event():
    """A successor must not adopt a settling listener or hand it the new event."""

    from orchestrator.workbench_api import WorkbenchApiServer

    api = WorkbenchApiServer.__new__(WorkbenchApiServer)
    retirement = threading.Event()
    retiring = threading.Thread(target=lambda: retirement.wait(20), daemon=True)
    retiring.start()
    api._supervision_release_thread = retiring
    api._supervision_release_stop = threading.Event()
    old_stop = api._supervision_release_stop
    try:
        api._start_supervision_release_listener(None)
        assert api._supervision_release_settling is retiring
        assert api._supervision_release_stop is not old_stop
        assert api._supervision_release_thread is None
        assert api.supervision_release_status() == {"listening": False, "settling": True}
        retirement.set()
        retiring.join(10)
        deadline = clock_module.monotonic() + 10
        while clock_module.monotonic() < deadline:
            if not api.supervision_release_status()["settling"]:
                break
            clock_module.sleep(0.02)
        assert api.supervision_release_status()["settling"] is False
    finally:
        retirement.set()
        retiring.join(10)
