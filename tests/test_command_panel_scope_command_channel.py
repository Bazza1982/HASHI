"""A declared panel scope is enforced on the command channels Workbench uses.

The per-Agent panel and the instance panel are driven by the Stage 2B catalog.
Declaring ``panel_scope`` on a command makes the backend judge the exact command
against that panel before anything runs, reusing the same scope and Agent-target
checks the typed Session boundary already uses.  Omitting the declaration keeps
every older caller unchanged.
"""

from __future__ import annotations

import base64
import json

import pytest

from orchestrator.admin_local_testing import try_execute_slash_command_text
from orchestrator.command_interaction_transport import TRANSPORT_PREFIX
from orchestrator.command_scopes import check_panel_scope_line
from orchestrator.workbench_api import declared_panel_scope, panel_scope_refusal


def _wire(op: str = "catalogue", **extra) -> str:
    payload = {
        "version": 1,
        "op": op,
        "client_id": "clientabcdefghijk",
        "request_id": "requestabcdefghijkl",
        "ui_locale": "en",
        "connection_binding": "bindingabcdefghijk",
        **extra,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return TRANSPORT_PREFIX + encoded


def _runtime():
    from types import SimpleNamespace as NS

    return NS(
        name="lily",
        global_config=NS(
            authorized_id=7, instance_id="HASHI8", deployment_profile="personal"
        ),
        _is_authorized_user=lambda actor: actor == 7,
    )


@pytest.mark.parametrize(
    ("line", "panel", "agent", "expected"),
    [
        # Inside the panel's own surface.
        ("/status", "agent", "lily", None),
        ("/status all", "global", "lily", None),
        ("/reboot min", "agent", "lily", None),
        ("/reboot max", "global", "lily", None),
        # The dual-scope variants may not cross over.
        ("/reboot max", "agent", "lily", "action_requires_global_panel"),
        ("/reboot min", "global", "lily", "action_requires_agent_panel"),
        # Instance-wide whitespace cannot hide the variant.
        ("/reboot    max", "agent", "lily", "action_requires_global_panel"),
        # One-sided commands are not in the other panel at all.
        ("/sleep", "agent", "lily", "command_not_in_panel"),
        ("/terminate", "global", "lily", "command_not_in_panel"),
        # An Agent-panel action may only name its own Agent.
        ("/clone lily", "agent", "lily", None),
        ("/clone mimi", "agent", "lily", "action_target_must_be_current_agent"),
        # Commands outside the authoritative table are not judged here.
        ("/localonly whatever", "agent", "lily", None),
    ],
)
def test_panel_scope_boundary_on_a_command_line(line, panel, agent, expected):
    assert check_panel_scope_line(line, panel, agent) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, None),
        ({"panel_scope": None}, None),
        ({"panel_scope": "agent"}, "agent"),
        ({"panel_scope": " GLOBAL "}, "global"),
        ({"panel_scope": "instance"}, ValueError),
        ({"panel_scope": ""}, ValueError),
        ({"panel_scope": 1}, ValueError),
        ({"panel_scope": ["agent"]}, ValueError),
    ],
)
def test_declared_panel_scope_validation(payload, expected):
    if expected is ValueError:
        with pytest.raises(ValueError):
            declared_panel_scope(payload)
        return
    assert declared_panel_scope(payload) == expected


def test_encoded_transport_is_judged_after_decoding_not_before():
    # The plain-line helper must not guess at the transport blob: the command
    # inside it is only known once decoded, and that path owns the judgement.
    assert panel_scope_refusal("agent", _wire("open", command="/reboot max"), "lily") is None
    assert panel_scope_refusal("agent", "/reboot max", "lily") == "action_requires_global_panel"
    assert panel_scope_refusal("global", "/status all", "lily") is None


async def _dispatch_with_panel_scope(monkeypatch, command, panel_scope):
    observed = []

    def current(runtime, **kwargs):
        return {"session_id": "session-a", "context_generation": 2}

    async def dispatch(runtime, payload, metadata):
        observed.append(payload.get("command"))
        return {"ok": True, "command_ui_version": 2, "messages": []}

    monkeypatch.setattr("orchestrator.runtime_session.current_session", current)
    monkeypatch.setattr(
        "orchestrator.command_interaction_bridge.dispatch_command_interaction",
        dispatch,
    )
    result = await try_execute_slash_command_text(
        _runtime(),
        _wire("open", command=command, session_id="session-a", context_generation=2),
        source_channel="workbench_api",
        session_metadata={
            "_hashi_owner_id": "owner",
            "_hashi_panel_scope": panel_scope,
        },
    )
    return result, observed


@pytest.mark.asyncio
async def test_agent_panel_cannot_run_a_global_variant(monkeypatch):
    result, observed = await _dispatch_with_panel_scope(monkeypatch, "/reboot max", "agent")
    assert result["ok"] is False
    assert result["error_code"] == "action_requires_global_panel"
    assert result["http_status"] == 400
    assert observed == [], "a refused command must never reach dispatch"


@pytest.mark.asyncio
async def test_global_panel_cannot_run_an_agent_variant(monkeypatch):
    result, observed = await _dispatch_with_panel_scope(monkeypatch, "/reboot min", "global")
    assert result["ok"] is False
    assert result["error_code"] == "action_requires_agent_panel"
    assert observed == []


@pytest.mark.asyncio
async def test_agent_panel_action_must_target_its_own_agent(monkeypatch):
    result, observed = await _dispatch_with_panel_scope(monkeypatch, "/clone mimi", "agent")
    assert result["ok"] is False
    assert result["error_code"] == "action_target_must_be_current_agent"
    assert observed == []


@pytest.mark.asyncio
async def test_commands_inside_the_declared_panel_still_dispatch(monkeypatch):
    result, observed = await _dispatch_with_panel_scope(monkeypatch, "/status", "agent")
    assert result["ok"] is True
    assert observed == ["/status"]


@pytest.mark.asyncio
async def test_omitting_the_declaration_changes_nothing(monkeypatch):
    result, observed = await _dispatch_with_panel_scope(monkeypatch, "/reboot max", None)
    assert result["ok"] is True
    assert observed == ["/reboot max"]
# HASHI-Fingerprint: hfp_5b4e160c3b4544fb9ea5cbd84f1568c0
