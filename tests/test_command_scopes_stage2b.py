"""Stage 2B: authoritative command scopes, panel actions and catalog API."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from orchestrator import ui_language
from orchestrator.admin_local_testing import allowed_commands, supported_commands
from orchestrator.command_registry import load_runtime_commands
from orchestrator.command_scopes import (
    PANEL_CATEGORIES,
    SCOPE_AGENT,
    SCOPE_BOTH,
    SCOPE_GLOBAL,
    build_command_catalog,
    check_panel_scope,
    resolve_agent_availability,
    scope_spec,
    validate_scope_catalog,
)
from orchestrator.command_specs import COMMAND_SPECS
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.function_worker_host import (
    FunctionWorkerHost,
    RemoteRuntimeReference,
)
from orchestrator.function_worker_protocol import FunctionWorkerProtocolError
from orchestrator.function_worker_supervisor import (
    AgentRuntimeHandle,
    FunctionWorkerError,
    FunctionWorkerSupervisor,
)
from orchestrator.session_store import SessionStore
from orchestrator.workbench_api import WorkbenchApiServer


def _spec_counts() -> dict[str, int]:
    counts = {SCOPE_AGENT: 0, SCOPE_GLOBAL: 0, SCOPE_BOTH: 0}
    for spec in COMMAND_SPECS:
        counts[spec.scope] += 1
    return counts


def _runtime_names() -> list[str]:
    return [command.name for command in load_runtime_commands()]


def test_every_retained_command_declares_one_authoritative_scope() -> None:
    for spec in COMMAND_SPECS:
        assert spec.scope in {SCOPE_AGENT, SCOPE_GLOBAL, SCOPE_BOTH}, spec.name
        assert spec.panel_category in PANEL_CATEGORIES, spec.name
    for command in load_runtime_commands():
        assert command.scope in {SCOPE_AGENT, SCOPE_GLOBAL, SCOPE_BOTH}, command.name
        assert command.panel_category in PANEL_CATEGORIES, command.name
    assert validate_scope_catalog((s.name for s in COMMAND_SPECS), _runtime_names()) == []


def test_scope_split_matches_the_authoritative_command_list() -> None:
    # Specs: 54 per-Agent, 14 instance-wide, 12 dual-scope.
    # ``/settings`` (Runtime Settings Phase 1) joins the instance-wide list.
    assert _spec_counts() == {SCOPE_AGENT: 54, SCOPE_GLOBAL: 14, SCOPE_BOTH: 12}
    runtime = {
        SCOPE_AGENT: 0,
        SCOPE_GLOBAL: 0,
        SCOPE_BOTH: 0,
    }
    for command in load_runtime_commands():
        runtime[command.scope] += 1
    # ``/autoupdate`` is the eleventh instance-wide runtime command.
    # ``/batch`` is the ninth per-Agent runtime command.
    # ``/hashibackup`` is the twelfth: one package covers every Agent.
    # ``/localmodelwarmup`` is the thirteenth: warm-up is instance-wide.
    # ``/settings`` is the fourteenth (Runtime Settings Phase 1): instance-wide.
    assert runtime == {SCOPE_AGENT: 9, SCOPE_GLOBAL: 14, SCOPE_BOTH: 2}

    catalog = build_command_catalog(runtime_commands=load_runtime_commands())
    assert catalog["counts"] == {
        SCOPE_AGENT: 63,
        SCOPE_GLOBAL: 27,
        SCOPE_BOTH: 14,
        "total": 104,
    }


def test_dual_scope_commands_carry_actions_for_both_panels() -> None:
    catalog = build_command_catalog(runtime_commands=load_runtime_commands())
    rows = {row["name"]: row for row in catalog["commands"]}
    dual = [row for row in rows.values() if row["scope"] == SCOPE_BOTH]
    assert len(dual) == 14
    for row in dual:
        if not row["panel_visible"]:
            continue
        assert row["actions"]["agent"], row["name"]
        assert row["actions"]["global"], row["name"]
        for panel in ("agent", "global"):
            for action in row["actions"][panel]:
                assert action["command_template"].startswith(f"/{row['name']}")
    # The English alias never renders twice.
    assert rows["metre"]["panel_visible"] is False
    assert rows["metre"]["alias_of"] == "meter"
    assert "metre" not in catalog["panels"]["agent"]
    assert "metre" not in catalog["panels"]["global"]
    # The card's boundary example: /reboot splits into min vs max by panel.
    assert [a["command_template"] for a in rows["reboot"]["actions"]["agent"]] == [
        "/reboot min"
    ]
    assert {a["command_template"] for a in rows["reboot"]["actions"]["global"]} == {
        "/reboot max",
        "/reboot status",
    }
    assert rows["reboot"]["danger_confirm"] is True


def test_panel_categories_and_actions_are_fully_localized() -> None:
    for locale in ui_language.SUPPORTED_LOCALES:
        for category in PANEL_CATEGORIES:
            key = f"panel.category.{category}"
            assert ui_language.tr(key, locale=locale) != key, (locale, key)
    rows = {
        row["name"]: row
        for row in build_command_catalog(runtime_commands=load_runtime_commands())[
            "commands"
        ]
    }
    for row in rows.values():
        for panel in ("agent", "global"):
            for action in row["actions"][panel]:
                if action["label_key"]:
                    key = action["label_key"]
                    assert ui_language.tr(key, locale="en") != key, key
                    assert ui_language.tr(key, locale="zh-CN") != key, key
                    assert ui_language.tr(key, locale="zh-TW") != key, key


def test_catalog_localizes_names_and_filters_by_panel() -> None:
    english = build_command_catalog(runtime_commands=load_runtime_commands())
    chinese = build_command_catalog(
        locale="zh-CN", runtime_commands=load_runtime_commands()
    )
    en_rows = {row["name"]: row for row in english["commands"]}
    zh_rows = {row["name"]: row for row in chinese["commands"]}
    assert zh_rows["reboot"]["description"] != en_rows["reboot"]["description"]

    agent_panel = build_command_catalog(
        panel="agent", runtime_commands=load_runtime_commands()
    )
    agent_names = {row["name"] for row in agent_panel["commands"]}
    assert "hibernate" not in agent_names  # instance-only
    assert "reboot" in agent_names
    assert agent_panel["panel"] == "agent"

    global_panel = build_command_catalog(
        panel="global", runtime_commands=load_runtime_commands()
    )
    global_names = {row["name"] for row in global_panel["commands"]}
    assert "hibernate" in global_names
    assert "steer" not in global_names  # per-Agent only
    assert {"askme", "telegram"} <= global_names


@pytest.mark.parametrize(
    "command,arguments,panel,expected",
    [
        ("reboot", ["min"], "agent", None),
        ("reboot", [], "agent", None),
        ("reboot", ["max"], "agent", "action_requires_global_panel"),
        ("reboot", ["max"], "global", None),
        ("reboot", ["status"], "global", None),
        ("reboot", ["min"], "global", "action_requires_agent_panel"),
        ("hibernate", [], "agent", "command_not_in_panel"),
        ("hibernate", [], "global", None),
        ("steer", [], "global", "command_not_in_panel"),
        ("steer", [], "agent", None),
        ("metre", [], "agent", "command_not_in_panel"),
        ("telegram", ["disconnect"], "agent", None),
        ("telegram", ["on", "global"], "agent", "action_requires_global_panel"),
        ("telegram", ["global"], "agent", "action_requires_global_panel"),
        ("telegram", ["disconnect"], "global", "action_requires_agent_panel"),
        ("jobs", ["all"], "agent", "action_requires_global_panel"),
        ("jobs", [], "global", "action_requires_global_panel"),
        ("status", ["all"], "agent", "action_requires_global_panel"),
        ("status", ["all"], "global", None),
        ("meter", ["summary"], "agent", "action_requires_global_panel"),
        ("meter", ["on"], "global", "action_requires_global_panel"),
        ("sys", ["global", "1"], "agent", "action_requires_global_panel"),
        ("sys", ["1"], "agent", None),
        ("askme", ["global", "on"], "agent", "action_requires_global_panel"),
        ("skill", ["install"], "agent", "action_requires_global_panel"),
        ("skill", ["validate"], "global", None),
        ("debug", ["on"], "agent", "action_requires_global_panel"),
        ("debug", ["on"], "global", None),
        # Unknown/local commands keep their existing admission path.
        ("my_local_command", [], "agent", None),
        ("reboot", ["max"], "bogus", "panel_scope_invalid"),
    ],
)
def test_backend_panel_scope_boundary(command, arguments, panel, expected) -> None:
    assert check_panel_scope(command, arguments, panel) == expected


def _server(tmp_path) -> WorkbenchApiServer:
    path = tmp_path / "agents.json"
    path.write_text(
        json.dumps(
            {"global": {"instance_id": "TEST"}, "agents": [{"name": "agent1"}]}
        ),
        encoding="utf-8",
    )
    global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="TEST",
        authorized_id=7,
        workbench_port=0,
        api_gateway_port=0,
        deployment_profile="personal",
        persistent_session_v1=True,
    )
    runtime = SimpleNamespace(
        name="agent1",
        backend_ready=True,
        get_runtime_metadata=lambda: {"id": "agent1", "display_name": "One", "online": True},
    )
    return WorkbenchApiServer(
        config_path=path,
        runtimes=[runtime],
        global_config=global_config,
        reconcile_session_runs=False,
    )


@pytest.mark.asyncio
async def test_catalog_endpoint_serves_both_panels(tmp_path) -> None:
    server = _server(tmp_path)
    async with TestClient(TestServer(server.app)) as client:
        response = await client.get("/api/commands/catalog")
        assert response.status == 200
        payload = await response.json()
        assert payload["ok"] is True
        assert payload["contract"] == {"type": "hashi.command-catalog", "version": 1}
        names = {row["name"] for row in payload["commands"]}
        assert {"reboot", "askme", "telegram", "hibernate"} <= names
        assert payload["counts"]["total"] == 104

        response = await client.get(
            "/api/commands/catalog", params={"panel": "agent", "locale": "zh-CN"}
        )
        assert response.status == 200
        payload = await response.json()
        assert payload["panel"] == "agent"
        assert payload["locale"] == "zh-CN"
        assert "hibernate" not in {row["name"] for row in payload["commands"]}

        response = await client.get(
            "/api/v1/commands/catalog", params={"agent_id": "agent1"}
        )
        assert response.status == 200
        assert (await response.json())["agent_id"] == "agent1"

        response = await client.get(
            "/api/commands/catalog", params={"agent_id": "missing"}
        )
        assert response.status == 404

        response = await client.get("/api/commands/catalog", params={"panel": "bogus"})
        assert response.status == 400
        assert (await response.json())["error_code"] == "command_catalog_query_invalid"


@pytest.mark.asyncio
async def test_command_endpoint_rejects_a_global_action_from_the_agent_panel(
    tmp_path,
) -> None:
    server = _server(tmp_path)
    owner = SessionStore.owner_id_for(server.global_config)
    session = server.session_store.create_session(owner_id=owner, agent_id="agent1")

    async with TestClient(TestServer(server.app)) as client:
        async def invoke(command: str, arguments: list[str], panel: str):
            return await client.post(
                f"/api/v1/sessions/{session['session_id']}/commands",
                json={
                    "command": command,
                    "arguments": arguments,
                    "client_id": "client-stage2b-0001",
                    "request_id": f"request-stage2b-{panel}-{command}",
                    "ui_locale": "en",
                    "context_generation": int(session["context_generation"] or 1),
                    "panel_scope": panel,
                },
            )

        response = await invoke("hibernate", [], "agent")
        assert response.status == 400
        assert (await response.json())["error_code"] == "command_not_in_panel"

        response = await invoke("reboot", ["max"], "agent")
        assert response.status == 400
        assert (await response.json())["error_code"] == "action_requires_global_panel"

        response = await invoke("steer", [], "global")
        assert response.status == 400
        assert (await response.json())["error_code"] == "command_not_in_panel"

        response = await invoke("reboot", ["min"], "sideways")
        assert response.status == 400

    # A rejected panel action must never create a Run for the Session.
    runs = server.session_store.recent_session_runs(
        session["session_id"], owner_id=owner
    )
    assert runs == []


# --- Round 2 rework: real availability, per-panel actions, bound targets -----


class _PolicyRuntime:
    """A runtime whose own command policy decides what this Agent may run."""

    def __init__(self, name: str, blocked: set[str]) -> None:
        self.name = name
        self._blocked = blocked
        self.backend_ready = True

    def _is_command_allowed(self, command: str) -> bool:
        return str(command or "").lstrip("/").casefold() not in self._blocked

    def get_runtime_metadata(self) -> dict:
        return {"id": self.name, "display_name": self.name.title(), "online": True}


def _policy_server(tmp_path, blocked: set[str]) -> WorkbenchApiServer:
    path = tmp_path / "agents.json"
    path.write_text(
        json.dumps(
            {"global": {"instance_id": "TEST"}, "agents": [{"name": "agent1"}]}
        ),
        encoding="utf-8",
    )
    global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="TEST",
        authorized_id=7,
        workbench_port=0,
        api_gateway_port=0,
        deployment_profile="personal",
        persistent_session_v1=True,
    )
    return WorkbenchApiServer(
        config_path=path,
        runtimes=[_PolicyRuntime("agent1", blocked)],
        global_config=global_config,
        reconcile_session_runs=False,
    )


def test_agent_catalog_offers_only_what_that_agent_may_run() -> None:
    runtime_commands = load_runtime_commands()
    blocked = {"status", "steer"}

    def _allowed(name: str) -> bool:
        return name not in blocked

    filtered = build_command_catalog(
        runtime_commands=runtime_commands, agent_available=_allowed
    )
    rows = {row["name"]: row for row in filtered["commands"]}
    assert rows["status"]["available"]["agent"] is False
    assert rows["status"]["panels"]["agent"] is False
    assert "status" not in filtered["panels"]["agent"]
    assert "steer" not in filtered["panels"]["agent"]
    # The global panel is not narrowed by one Agent's own policy.
    assert rows["status"]["available"]["global"] is True
    assert "status" in filtered["panels"]["global"]
    assert filtered["agent_filter"] == {
        "applied": True,
        "hidden": sorted(blocked),
    }

    agent_panel = build_command_catalog(
        panel="agent", runtime_commands=runtime_commands, agent_available=_allowed
    )
    assert "status" not in {row["name"] for row in agent_panel["commands"]}

    # Without a per-Agent judgement nothing is hidden and nothing is claimed.
    plain = build_command_catalog(runtime_commands=runtime_commands)
    assert plain["agent_filter"] == {"applied": False, "hidden": []}
    assert "status" in plain["panels"]["agent"]


@pytest.mark.asyncio
async def test_catalog_endpoint_uses_the_named_agents_own_policy(tmp_path) -> None:
    server = _policy_server(tmp_path, {"status"})
    async with TestClient(TestServer(server.app)) as client:
        response = await client.get(
            "/api/commands/catalog", params={"agent_id": "agent1"}
        )
        assert response.status == 200
        payload = await response.json()
        assert payload["agent_available"] is True
        assert payload["agent_filter"]["applied"] is True
        rows = {row["name"]: row for row in payload["commands"]}
        # /status is disabled by this Agent's policy: the panel must not offer it.
        assert rows["status"]["panels"]["agent"] is False
        assert "status" not in payload["panels"]["agent"]
        assert "status" in payload["panels"]["global"]
        # Everything it may still run is present.
        assert "steer" in payload["panels"]["agent"]

        # Without an Agent the catalog stays a neutral description.
        response = await client.get("/api/commands/catalog")
        payload = await response.json()
        assert payload["agent_filter"]["applied"] is False
        assert "status" in payload["panels"]["agent"]


def test_scheduling_actions_differ_between_the_two_panels() -> None:
    rows = {
        row["name"]: row
        for row in build_command_catalog(runtime_commands=load_runtime_commands())[
            "commands"
        ]
    }
    for name in ("cron", "heartbeat"):
        agent_templates = [
            action["command_template"] for action in rows[name]["actions"]["agent"]
        ]
        global_templates = [
            action["command_template"] for action in rows[name]["actions"]["global"]
        ]
        assert global_templates == [f"/{name} list all", f"/{name} run all"]
        assert f"/{name} list all" not in agent_templates
        assert f"/{name} run all" not in agent_templates


@pytest.mark.parametrize(
    "command,arguments,panel,expected",
    [
        # The instance-wide scheduling views are global-panel only.
        ("cron", ["list", "all"], "global", None),
        ("cron", ["run", "all"], "global", None),
        ("heartbeat", ["list", "all"], "global", None),
        ("heartbeat", ["run", "all"], "global", None),
        ("cron", ["list", "all"], "agent", "action_requires_global_panel"),
        ("cron", ["run", "all"], "agent", "action_requires_global_panel"),
        ("heartbeat", ["list", "all"], "agent", "action_requires_global_panel"),
        # A bare listing stays on the Agent panel.
        ("cron", ["list"], "agent", None),
        ("cron", ["list"], "global", "action_requires_global_panel"),
        ("heartbeat", ["run", "hb-1"], "agent", None),
        ("heartbeat", ["run", "hb-1"], "global", "action_requires_global_panel"),
    ],
)
def test_scheduling_panel_boundary(command, arguments, panel, expected) -> None:
    assert check_panel_scope(command, arguments, panel) == expected


@pytest.mark.parametrize(
    "command,arguments,panel,agent_id,expected",
    [
        ("clone", ["lily"], "agent", "lily", None),
        ("clone", ["mimi"], "agent", "lily", "action_target_must_be_current_agent"),
        ("clone", ["MIMI"], "agent", "lily", "action_target_must_be_current_agent"),
        ("move", ["lily", "HASHI8"], "agent", "lily", None),
        ("move", ["mimi", "HASHI8"], "agent", "lily", "action_target_must_be_current_agent"),
        # Browse/resume forms name no target.
        ("clone", ["list"], "agent", "lily", None),
        ("move", ["continue", "tok"], "agent", "lily", None),
        # The global panel may act on any Agent.
        ("clone", ["mimi"], "global", "lily", None),
        ("move", ["mimi", "HASHI8"], "global", "lily", None),
        # Commands that do not bind a target are untouched.
        ("reboot", ["min"], "agent", "lily", None),
    ],
)
def test_agent_panel_binds_clone_and_move_targets(
    command, arguments, panel, agent_id, expected
) -> None:
    from orchestrator.command_scopes import check_panel_agent_target

    assert check_panel_agent_target(command, arguments, panel, agent_id) == expected


def test_agent_target_binding_covers_exactly_the_bound_commands() -> None:
    from orchestrator.command_scopes import agent_target_bound_commands

    assert agent_target_bound_commands() == {"clone", "move"}
    rows = {
        row["name"]: row
        for row in build_command_catalog(runtime_commands=load_runtime_commands())[
            "commands"
        ]
    }
    for name in ("clone", "move"):
        agent_templates = [
            action["command_template"] for action in rows[name]["actions"]["agent"]
        ]
        assert all("{agent}" in template for template in agent_templates)
        assert all("{agent}" not in action["command_template"] for action in rows[name]["actions"]["global"])
    # No other command hides its target behind the placeholder.
    for name, row in rows.items():
        if name in {"clone", "move"}:
            continue
        for panel in ("agent", "global"):
            for action in row["actions"][panel]:
                assert "{agent}" not in action["command_template"], (name, panel)


@pytest.mark.asyncio
async def test_command_endpoint_binds_the_agent_panel_to_its_own_agent(tmp_path) -> None:
    server = _server(tmp_path)
    owner = SessionStore.owner_id_for(server.global_config)
    session = server.session_store.create_session(owner_id=owner, agent_id="agent1")

    async with TestClient(TestServer(server.app)) as client:
        async def invoke(command: str, arguments: list[str], panel: str):
            return await client.post(
                f"/api/v1/sessions/{session['session_id']}/commands",
                json={
                    "command": command,
                    "arguments": arguments,
                    "client_id": "client-stage2b-0001",
                    "request_id": f"request-bind-{panel}-{command}-{'-'.join(arguments)}",
                    "ui_locale": "en",
                    "context_generation": int(session["context_generation"] or 1),
                    "panel_scope": panel,
                },
            )

        response = await invoke("clone", ["somebody-else"], "agent")
        assert response.status == 400
        assert (
            await response.json()
        )["error_code"] == "action_target_must_be_current_agent"

        response = await invoke("move", ["somebody-else", "HASHI8"], "agent")
        assert response.status == 400
        assert (
            await response.json()
        )["error_code"] == "action_target_must_be_current_agent"

        response = await invoke("cron", ["list", "all"], "agent")
        assert response.status == 400
        assert (await response.json())["error_code"] == "action_requires_global_panel"

    runs = server.session_store.recent_session_runs(
        session["session_id"], owner_id=owner
    )
    assert runs == []


def test_runtime_registered_commands_carry_both_panel_action_lists() -> None:
    commands = {command.name: command for command in load_runtime_commands()}
    for name in ("askme", "telegram"):
        command = commands[name]
        assert command.scope == SCOPE_BOTH, name
        entry = scope_spec(name)
        assert entry is not None
        assert command.agent_actions == entry.agent_actions, name
        assert command.global_actions == entry.global_actions, name
        assert command.agent_actions, name
        assert command.global_actions, name
    # The registered objects and the HTTP catalog must not hold two answers.
    payload = build_command_catalog(runtime_commands=load_runtime_commands())
    rows = {row["name"]: row for row in payload["commands"]}
    for name in ("askme", "telegram"):
        for panel in ("agent", "global"):
            assert [action["command_template"] for action in rows[name]["actions"][panel]] == [
                action.command_template
                for action in getattr(commands[name], f"{panel}_actions")
            ]


class _FakeSkillManager:
    def __init__(self, heartbeats, crons) -> None:
        self._snapshot = {"heartbeats": list(heartbeats), "crons": list(crons)}

    def read_jobs_snapshot(self) -> dict:
        return self._snapshot

    def get_job(self, kind: str, task_id: str):
        key = "heartbeats" if kind == "heartbeat" else "crons"
        for job in self._snapshot[key]:
            if job.get("id") == task_id:
                return job
        return None


class _JobRuntime:
    """Minimal runtime surface for the real ``_handle_job_command``."""

    _handle_job_command = FlexibleAgentRuntime._handle_job_command
    _run_remote_job = FlexibleAgentRuntime._run_remote_job

    def __init__(self, name: str, skill_manager, kernel=None) -> None:
        self.name = name
        self.skill_manager = skill_manager
        self.orchestrator = kernel
        self.replies: list[str] = []
        self.runs: list[tuple[str, str]] = []
        self.jobs: list[dict] = []

    def _is_authorized_user(self, _user_id) -> bool:
        return True

    async def _reply_text(self, _update, text, **_kwargs) -> None:
        self.replies.append(text)

    async def _run_job_now(self, job, *, kind=None):
        self.runs.append((str(kind), str(job.get("id"))))
        self.jobs.append(dict(job))
        return True, "queued"


class _Kernel:
    def __init__(self, runtimes) -> None:
        self._runtimes = {runtime.name: runtime for runtime in runtimes}

    def _runtime_map(self) -> dict:
        return dict(self._runtimes)


def _job_update():
    return SimpleNamespace(effective_user=SimpleNamespace(id=1))


@pytest.fixture()
def two_agent_scheduler(monkeypatch):
    import orchestrator.runtime_jobs as runtime_jobs

    monkeypatch.setattr(runtime_jobs, "mint_callback_token", lambda *a, **k: "tok")
    manager = _FakeSkillManager(
        heartbeats=[
            {"id": "hb-1", "agent": "agent1", "enabled": True, "interval_seconds": 60}
        ],
        crons=[
            {"id": "cr-1", "agent": "agent1", "enabled": True, "schedule": "daily"},
            {"id": "cr-2", "agent": "agent2", "enabled": True, "schedule": "hourly"},
        ],
    )
    agent1 = _JobRuntime("agent1", manager)
    agent2 = _JobRuntime("agent2", manager)
    kernel = _Kernel([agent1, agent2])
    agent1.orchestrator = kernel
    agent2.orchestrator = kernel
    return agent1, agent2, manager


@pytest.mark.asyncio
async def test_instance_wide_job_list_shows_every_agent(two_agent_scheduler) -> None:
    agent1, _agent2, _manager = two_agent_scheduler

    await agent1._handle_job_command(_job_update(), "cron", [])
    own = agent1.replies[-1]
    assert "cr-1" in own and "cr-2" not in own

    await agent1._handle_job_command(_job_update(), "cron", ["list", "all"])
    instance_wide = agent1.replies[-1]
    assert "cr-1" in instance_wide and "cr-2" in instance_wide

    await agent1._handle_job_command(_job_update(), "heartbeat", ["list", "all"])
    assert "hb-1" in agent1.replies[-1]


@pytest.mark.asyncio
async def test_instance_wide_job_run_reaches_the_owning_agent(
    two_agent_scheduler,
) -> None:
    agent1, agent2, _manager = two_agent_scheduler

    # The control panel runs agent2's job while agent1 serves the request.
    await agent1._handle_job_command(_job_update(), "cron", ["run", "all", "cr-2"])
    assert agent2.runs == [("cron", "cr-2")]
    assert agent1.runs == []

    # Its own job stays here.
    await agent1._handle_job_command(_job_update(), "cron", ["run", "all", "cr-1"])
    assert agent1.runs == [("cron", "cr-1")]

    # The bare Agent form still refuses another Agent's job.
    await agent1._handle_job_command(_job_update(), "cron", ["run", "cr-2"])
    assert agent2.runs == [("cron", "cr-2")]
    assert agent1.runs == [("cron", "cr-1")]


@pytest.mark.asyncio
async def test_instance_wide_run_reports_a_stopped_owner(two_agent_scheduler) -> None:
    agent1, agent2, _manager = two_agent_scheduler
    agent1.orchestrator = _Kernel([agent1])

    await agent1._handle_job_command(_job_update(), "cron", ["run", "all", "cr-2"])
    assert agent1.runs == []
    assert agent2.runs == []
    assert "agent2" in agent1.replies[-1]

# --- Round 3 rework: real Worker capability, cross-Worker dispatch ----------


def _worker_handle(name: str, supported: list[str]):
    """A real ``AgentRuntimeHandle`` carrying what its Worker reported.

    The Core hands exactly this type to the catalog endpoint; a test double
    with a policy method would miss the path that actually ships.
    """

    handle = AgentRuntimeHandle.__new__(AgentRuntimeHandle)
    handle.name = name
    handle.metadata = {"supported_commands": list(supported), "online": True}
    handle.get_runtime_metadata = lambda: dict(handle.metadata)
    return handle


def _server_for(tmp_path, runtime) -> WorkbenchApiServer:
    path = tmp_path / "agents.json"
    path.write_text(
        json.dumps(
            {
                "global": {"instance_id": "TEST"},
                "agents": [{"name": runtime.name}],
            }
        ),
        encoding="utf-8",
    )
    global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="TEST",
        authorized_id=7,
        workbench_port=0,
        api_gateway_port=0,
        deployment_profile="personal",
        persistent_session_v1=True,
    )
    return WorkbenchApiServer(
        config_path=path,
        runtimes=[runtime],
        global_config=global_config,
        reconcile_session_runs=False,
    )


def test_worker_handle_reports_its_workers_real_capability() -> None:
    handle = _worker_handle("agent1", ["status"])

    available = resolve_agent_availability(handle)
    assert available is not None
    assert available("status") is True
    assert available("/steer") is False

    # No report and no policy means "nothing authoritative to say".
    silent = _worker_handle("agent2", [])
    silent.metadata = {}
    assert resolve_agent_availability(silent) is None


@pytest.mark.asyncio
async def test_catalog_endpoint_hides_commands_the_worker_cannot_run(
    tmp_path,
) -> None:
    server = _server_for(tmp_path, _worker_handle("agent1", ["status"]))
    async with TestClient(TestServer(server.app)) as client:
        response = await client.get(
            "/api/commands/catalog", params={"agent_id": "agent1"}
        )
        assert response.status == 200
        payload = await response.json()

    assert payload["agent_available"] is True
    assert payload["agent_filter"]["applied"] is True
    assert "steer" in payload["agent_filter"]["hidden"]
    assert "steer" not in payload["panels"]["agent"]
    assert "status" in payload["panels"]["agent"]
    rows = {row["name"]: row for row in payload["commands"]}
    assert rows["steer"]["available"]["agent"] is False
    assert rows["status"]["available"]["agent"] is True
    # The instance-wide panel is not narrowed by one Agent's capability.
    assert "status" in payload["panels"]["global"]
    assert rows["status"]["available"]["global"] is True


class _RouterPeer:
    """The Core connection a Worker sees, reduced to request/response."""

    def __init__(self, route) -> None:
        self._route = route
        self.calls: list[tuple[str, dict]] = []

    async def request(self, method, params, timeout=None):
        self.calls.append((method, dict(params)))
        return await self._route(method, dict(params))


class _OwningRuntime:
    """The owning Agent's runtime, as the Core reaches it."""

    def __init__(self, name: str, *, ok: bool = True, detail: str = "queued"):
        self.name = name
        self._ok = ok
        self._detail = detail
        self.runs: list[tuple[str, str]] = []
        self.jobs: list[dict] = []

    async def _run_job_now(self, job, *, kind=None):
        self.runs.append((str(kind), str(job.get("id"))))
        self.jobs.append(dict(job))
        return self._ok, self._detail


class _WorkerClient:
    """The Core's view of the Worker connection a request arrived on."""

    def __init__(self, agent_name: str) -> None:
        self.agent_name = agent_name


class _CoreRouter:
    """A real supervisor routing requests from one named, active Worker."""

    def __init__(self, owner, *, caller: str = "agent1", registry=None) -> None:
        self.client = _WorkerClient(caller)
        caller_handle = SimpleNamespace(name=caller, client=self.client)
        self.supervisor = FunctionWorkerSupervisor.__new__(FunctionWorkerSupervisor)
        self.supervisor.kernel = SimpleNamespace(
            _runtime_map=lambda: {caller: caller_handle, owner.name: owner},
            skill_manager=registry,
        )

    async def route(self, method, params):
        return await self.supervisor._route_worker_request(
            self.client, method, params
        )


def _registry(*crons) -> _FakeSkillManager:
    return _FakeSkillManager(heartbeats=[], crons=list(crons))


@pytest.mark.asyncio
async def test_worker_reference_starts_another_agents_job_through_the_core() -> None:
    owner = _OwningRuntime("agent2")
    registry = _registry({"id": "cr-2", "agent": "agent2", "enabled": True})
    core = _CoreRouter(owner, registry=registry)
    peer = _RouterPeer(core.route)
    reference = RemoteRuntimeReference(peer, {"name": "agent2", "online": True})

    ok, message = await reference._run_job_now(
        {"id": "cr-2", "agent": "agent2"}, kind="cron"
    )

    assert (ok, message) == (True, "queued")
    assert owner.runs == [("cron", "cr-2")]
    method, params = peer.calls[0]
    assert method == "core.route.run_job"
    assert params["agent_name"] == "agent2"
    assert params["kind"] == "cron"
    assert params["job_id"] == "cr-2"
    # The caller names a job; it never puts a definition on the wire.
    assert "job" not in params


@pytest.mark.asyncio
async def test_core_runs_the_registered_definition_not_the_supplied_one() -> None:
    owner = _OwningRuntime("agent2")
    registry = _registry(
        {"id": "cr-2", "agent": "agent2", "prompt": "registered text"}
    )
    core = _CoreRouter(owner, registry=registry)

    await core.route(
        "core.route.run_job",
        {
            "agent_name": "agent2",
            "job_id": "cr-2",
            "kind": "cron",
            "job": {"id": "cr-2", "agent": "agent2", "prompt": "attacker text"},
        },
    )

    assert owner.jobs and owner.jobs[0]["prompt"] == "registered text"


@pytest.mark.asyncio
async def test_core_refuses_a_job_owned_by_another_agent() -> None:
    owner = _OwningRuntime("agent2")
    # The registry says cr-2 belongs to agent1, so waking agent2 with it would
    # make agent2 execute someone else's task.
    registry = _registry({"id": "cr-2", "agent": "agent1"})
    core = _CoreRouter(owner, registry=registry)

    with pytest.raises(FunctionWorkerProtocolError):
        await core.route(
            "core.route.run_job",
            {"agent_name": "agent2", "job_id": "cr-2", "kind": "cron"},
        )
    assert owner.runs == []


@pytest.mark.asyncio
async def test_core_refuses_an_unregistered_job() -> None:
    owner = _OwningRuntime("agent2")
    core = _CoreRouter(owner, registry=_registry())

    with pytest.raises(FunctionWorkerError):
        await core.route(
            "core.route.run_job",
            {"agent_name": "agent2", "job_id": "ghost", "kind": "cron"},
        )
    assert owner.runs == []


@pytest.mark.asyncio
async def test_core_refuses_dispatch_from_an_inactive_worker() -> None:
    owner = _OwningRuntime("agent2")
    registry = _registry({"id": "cr-2", "agent": "agent2"})
    core = _CoreRouter(owner, registry=registry)

    with pytest.raises(FunctionWorkerProtocolError):
        await core.supervisor._route_worker_request(
            _WorkerClient("agent1"),  # not the connection registered for agent1
            "core.route.run_job",
            {"agent_name": "agent2", "job_id": "cr-2", "kind": "cron"},
        )
    assert owner.runs == []


@pytest.mark.asyncio
async def test_instance_wide_run_reaches_a_referenced_owner_and_reports_it(
    two_agent_scheduler,
) -> None:
    agent1, _agent2, manager = two_agent_scheduler
    owner = _OwningRuntime("agent2")

    registry = _registry(
        {"id": "cr-1", "agent": "agent1"},
        {"id": "cr-2", "agent": "agent2"},
    )
    core = _CoreRouter(owner, registry=registry)

    reference = RemoteRuntimeReference(_RouterPeer(core.route), {"name": "agent2"})
    agent1.orchestrator = SimpleNamespace(
        _runtime_map=lambda: {"agent1": agent1, "agent2": reference}
    )

    await agent1._handle_job_command(_job_update(), "cron", ["run", "all", "cr-2"])

    # The owning Agent's runtime really ran it, not this one.
    assert owner.runs == [("cron", "cr-2")]
    assert agent1.runs == []
    assert manager.get_job("cron", "cr-2")["id"] == "cr-2"
    assert "cr-2" in agent1.replies[-1]


@pytest.mark.asyncio
async def test_instance_wide_run_reports_a_refused_dispatch(
    two_agent_scheduler,
) -> None:
    agent1, _agent2, _manager = two_agent_scheduler
    owner = _OwningRuntime("agent2", ok=False, detail="no prompt")
    registry = _registry({"id": "cr-2", "agent": "agent2"})
    core = _CoreRouter(owner, registry=registry)

    reference = RemoteRuntimeReference(
        _RouterPeer(core.route), {"name": "agent2"}
    )
    agent1.orchestrator = SimpleNamespace(
        _runtime_map=lambda: {"agent1": agent1, "agent2": reference}
    )

    await agent1._handle_job_command(_job_update(), "cron", ["run", "all", "cr-2"])

    reply = agent1.replies[-1]
    # A refused dispatch must never read as a started job.
    assert "cr-2" in reply and "agent2" in reply
    assert "no prompt" in reply


# --- Round 4 rework: evaluated availability, dispatch authority ------------


class _RegistryPolicyRuntime:
    """A runtime whose handler registry and command policy disagree.

    Reproduces the review's finding: ``status`` is a registered handler but the
    Agent's policy refuses it, so the registry list alone is the wrong answer
    for a panel.
    """

    is_function_worker_proxy = False

    def __init__(self, name: str, registered: set[str], denied: set[str]) -> None:
        self.name = name
        self._registered = set(registered)
        self._denied = set(denied)

    def __getattr__(self, item: str):
        if item.startswith("cmd_"):
            command = item[4:]
            if command in self._registered:
                return lambda *args, **kwargs: None
        raise AttributeError(item)

    def _is_command_allowed(self, command: str) -> bool:
        return command.lstrip("/").casefold() not in self._denied


def _worker_metadata_handle(name: str, metadata: dict):
    handle = AgentRuntimeHandle.__new__(AgentRuntimeHandle)
    handle.name = name
    handle.metadata = dict(metadata)
    handle.get_runtime_metadata = lambda: dict(handle.metadata)
    return handle


def test_worker_publishes_policy_evaluated_commands_beside_the_registry() -> None:
    runtime = _RegistryPolicyRuntime("agent1", {"status", "steer"}, {"status"})

    registered = supported_commands(runtime)
    allowed = allowed_commands(runtime)

    # The registry keeps listing the handler ...
    assert "status" in registered and "steer" in registered
    # ... while the evaluated list is what a panel may offer.
    assert "status" not in allowed
    assert "steer" in allowed

    handle = _worker_metadata_handle(
        "agent1",
        {"supported_commands": registered, "available_commands": allowed},
    )
    available = resolve_agent_availability(handle)
    assert available is not None
    assert available("status") is False
    assert available("steer") is True


def test_worker_without_a_policy_reports_no_evaluation() -> None:
    class _NoPolicy:
        is_function_worker_proxy = False

        def __getattr__(self, item: str):
            if item.startswith("cmd_"):
                return lambda *args, **kwargs: None
            raise AttributeError(item)

    assert allowed_commands(_NoPolicy()) is None


@pytest.mark.asyncio
async def test_catalog_hides_a_registered_command_the_worker_policy_denies(
    tmp_path,
) -> None:
    runtime = _RegistryPolicyRuntime("agent1", {"status", "steer"}, {"status"})
    registered = supported_commands(runtime)
    allowed = allowed_commands(runtime)
    handle = _worker_metadata_handle(
        "agent1",
        {"supported_commands": registered, "available_commands": allowed},
    )

    server = _server_for(tmp_path, handle)
    async with TestClient(TestServer(server.app)) as client:
        response = await client.get(
            "/api/commands/catalog", params={"agent_id": "agent1"}
        )
        assert response.status == 200
        payload = await response.json()

    assert payload["agent_filter"]["applied"] is True
    assert "status" in payload["agent_filter"]["hidden"]
    assert "status" not in payload["panels"]["agent"]
    assert "steer" in payload["panels"]["agent"]
    rows = {row["name"]: row for row in payload["commands"]}
    assert rows["status"]["available"]["agent"] is False
    # The control panel is still not narrowed by one Agent's policy.
    assert "status" in payload["panels"]["global"]


def _worker_host(runtime) -> FunctionWorkerHost:
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.runtime = runtime
    host.phase = "ACTIVE"
    host.accepting = True
    return host


@pytest.mark.asyncio
async def test_worker_boundary_runs_its_own_registered_definition(
    two_agent_scheduler,
) -> None:
    _agent1, agent2, manager = two_agent_scheduler
    host = _worker_host(agent2)

    result = await host.handle_request(
        "runtime.run_job_now",
        {
            "kind": "cron",
            "job": {
                "id": "cr-2",
                "agent": "agent2",
                "prompt": "attacker text",
            },
        },
    )

    assert result == [True, "queued"]
    assert agent2.runs == [("cron", "cr-2")]
    # The payload only named the job; what ran is the registered definition.
    assert agent2.jobs[0].get("prompt") != "attacker text"
    assert manager.get_job("cron", "cr-2")["id"] == "cr-2"


@pytest.mark.asyncio
async def test_worker_boundary_refuses_a_job_it_did_not_register(
    two_agent_scheduler,
) -> None:
    _agent1, agent2, _manager = two_agent_scheduler
    host = _worker_host(agent2)

    result = await host.handle_request(
        "runtime.run_job_now",
        {"kind": "cron", "job": {"id": "cr-9", "agent": "agent2", "prompt": "x"}},
    )

    assert result[0] is False
    assert "cr-9" in result[1]
    assert agent2.runs == []


@pytest.mark.asyncio
async def test_worker_boundary_refuses_a_job_owned_by_another_agent(
    two_agent_scheduler,
) -> None:
    _agent1, agent2, _manager = two_agent_scheduler
    host = _worker_host(agent2)

    # cr-1 is registered, but it belongs to agent1: agent2 must not run it.
    result = await host.handle_request(
        "runtime.run_job_now",
        {"kind": "cron", "job": {"id": "cr-1", "agent": "agent2"}},
    )

    assert result[0] is False
    assert agent2.runs == []


# HASHI-Fingerprint: hfp_4f0740427f6c44c29d779962fb0e48e5
