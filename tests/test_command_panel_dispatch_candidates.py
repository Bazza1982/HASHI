"""Two facts Workbench needs before it can offer a command panel.

1. Which Agent may carry an instance command.  ``supported_commands`` answers
   "is a handler bound", which is not the same question: an Agent whose own
   policy refuses a command must never be chosen to run it.  The per-Agent
   commands route therefore reports the policy-evaluated list beside the
   registry.

2. Whether the instance enforces the panel a command was declared for.  The
   catalog keeps its version-1 contract but now publishes a capability, so a
   client can tell "scopes are described here" from "scopes are judged here".
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from orchestrator import command_scopes
from orchestrator.command_registry import load_runtime_commands
from orchestrator.workbench_api import WorkbenchApiServer


class _WorkerProxy:
    """A Worker-hosted Agent as Core sees it: metadata, no policy method."""

    is_function_worker_proxy = True

    def __init__(self, supported, available):
        self._supported = list(supported)
        self.metadata = {"supported_commands": list(supported)}
        if available is not None:
            self.metadata["available_commands"] = list(available)

    def supported_commands(self):
        return list(self._supported)


class _InProcessRuntime:
    """An Agent running in this process: it answers with its own policy."""

    def __init__(self, allowed):
        self._allowed = set(allowed)
        # Bound handlers, so ``supported_commands`` offers these two and no
        # other name depends on the ambient runtime registry.
        self.cmd_status = lambda *_args, **_kwargs: None
        self.cmd_model = lambda *_args, **_kwargs: None

    def _is_command_allowed(self, name):
        return str(name).lstrip("/").casefold() in self._allowed


def _admin_commands(runtime):
    api = WorkbenchApiServer.__new__(WorkbenchApiServer)
    api._check_admin_auth = lambda request: True
    api._runtime_map = lambda: {"alpha": runtime}
    request = SimpleNamespace(match_info={"name": "alpha"})
    response = asyncio.run(api.handle_admin_commands(request))
    return response.status, json.loads(response.text)


def _catalog(panel=None):
    return command_scopes.build_command_catalog(
        panel=panel, runtime_commands=load_runtime_commands()
    )


def test_catalog_publishes_the_panel_scope_capability():
    payload = _catalog()

    assert payload["contract"] == {"type": "hashi.command-catalog", "version": 1}
    assert payload["capabilities"] == [command_scopes.CAPABILITY_PANEL_SCOPE]


@pytest.mark.parametrize("panel", ["agent", "global", None])
def test_every_panel_view_declares_the_capability(panel):
    payload = _catalog(panel)

    assert command_scopes.CAPABILITY_PANEL_SCOPE in payload["capabilities"]


def test_admin_commands_reports_the_policy_evaluated_list():
    runtime = _WorkerProxy(
        supported=["status", "model", "reboot", "sleep"],
        available=["status", "model"],
    )

    status, payload = _admin_commands(runtime)

    assert status == 200
    assert payload["commands"] == ["model", "reboot", "sleep", "status"]
    assert payload["available"] == ["model", "status"]


def test_admin_commands_uses_a_local_agents_own_policy():
    runtime = _InProcessRuntime(allowed={"status"})

    status, payload = _admin_commands(runtime)

    assert status == 200
    assert "status" in payload["available"]
    assert "model" not in payload["available"]


def test_admin_commands_omits_availability_when_nothing_is_known():
    runtime = SimpleNamespace(name="alpha", is_function_worker_proxy=False)

    status, payload = _admin_commands(runtime)

    assert status == 200
    # Silence is not a refusal: an Agent with no policy to evaluate keeps the
    # registry list as its answer instead of appearing to refuse everything.
    assert "available" not in payload


def test_admin_commands_falls_back_to_the_registry_when_the_worker_could_not_evaluate():
    runtime = _WorkerProxy(supported=["status", "model"], available=None)

    status, payload = _admin_commands(runtime)

    assert status == 200
    assert payload["available"] == ["model", "status"]
# HASHI-Fingerprint: hfp_eb2b89403aee4045a94454c8a646226d
