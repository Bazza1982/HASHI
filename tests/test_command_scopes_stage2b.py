"""Stage 2B: authoritative command scopes, panel actions and catalog API."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from orchestrator import ui_language
from orchestrator.command_registry import load_runtime_commands
from orchestrator.command_scopes import (
    PANEL_CATEGORIES,
    SCOPE_AGENT,
    SCOPE_BOTH,
    SCOPE_GLOBAL,
    build_command_catalog,
    check_panel_scope,
    validate_scope_catalog,
)
from orchestrator.command_specs import COMMAND_SPECS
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
    # Specs: 54 per-Agent, 13 instance-wide, 12 dual-scope.
    assert _spec_counts() == {SCOPE_AGENT: 54, SCOPE_GLOBAL: 13, SCOPE_BOTH: 12}
    runtime = {
        SCOPE_AGENT: 0,
        SCOPE_GLOBAL: 0,
        SCOPE_BOTH: 0,
    }
    for command in load_runtime_commands():
        runtime[command.scope] += 1
    assert runtime == {SCOPE_AGENT: 8, SCOPE_GLOBAL: 8, SCOPE_BOTH: 2}

    catalog = build_command_catalog(runtime_commands=load_runtime_commands())
    assert catalog["counts"] == {
        SCOPE_AGENT: 62,
        SCOPE_GLOBAL: 21,
        SCOPE_BOTH: 14,
        "total": 97,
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
        assert payload["counts"]["total"] == 97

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
# HASHI-Fingerprint: hfp_4f0740427f6c44c29d779962fb0e48e5
