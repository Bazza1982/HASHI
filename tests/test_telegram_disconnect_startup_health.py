"""A committed Telegram removal must refresh startup health immediately.

The credential and ingress projections are refreshed by the disconnect path
itself, but the published startup issues are a separate projection owned by
``StartupManager.reconcile_connector_status``. Nothing used to call it after a
disconnect or a manual stop, so the Agent overview and the terminal summary
kept advertising a connector that no longer existed. These tests pin the
observable contract: after the same removal call, the affected Agent stops
being reported as telegram-unavailable while an Agent that is genuinely
disconnected keeps its warning.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.config_json import write_config_json
from orchestrator.startup_manager import StartupManager
from orchestrator.workbench_api import WorkbenchApiServer


ADMIN_TOKEN = "test-admin-token"
LILY_TOKEN = "123456:abcdefghijklmnopqrstuvwxyz_ABCDEFGHI"
MOMO_TOKEN = "654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghi"


class _Request:
    def __init__(self, *, agent_id="lily", payload=None, headers=None):
        self.match_info = {"agent_id": agent_id}
        self._payload = payload
        self.headers = headers or {}

    async def json(self):
        return self._payload


class _Handle:
    def __init__(self) -> None:
        self.telegram_connected = True
        self.metadata: dict[str, object] = {}


def _write_config(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    agents = [
        {
            "name": "lily",
            "workspace_dir": "workspaces/lily",
            "type": "flex",
            "telegram_token_key": "lily.telegram",
            "active_backend": "codex-cli",
            "allowed_backends": [{"engine": "codex-cli"}],
            "is_active": True,
        },
        {
            "name": "momo",
            "workspace_dir": "workspaces/momo",
            "type": "flex",
            "telegram_token_key": "momo.telegram",
            "active_backend": "codex-cli",
            "allowed_backends": [{"engine": "codex-cli"}],
            "is_active": True,
        },
    ]
    config_path = root / "agents.json"
    secrets_path = root / "secrets.json"
    write_config_json(
        config_path,
        {"global": {"authorized_id": 42}, "agents": agents},
    )
    write_config_json(
        secrets_path,
        {
            "workbench_admin_token": ADMIN_TOKEN,
            "lily.telegram": LILY_TOKEN,
            "momo.telegram": MOMO_TOKEN,
        },
    )
    return config_path, secrets_path


def _requires_telegram_never(*_args, **_kwargs):
    raise AssertionError("a committed removal must never call Telegram")


def _build_kernel(ingress: dict[str, dict], handles: dict[str, _Handle], renders: list) -> SimpleNamespace:
    kernel = SimpleNamespace(
        startup_status={
            "agent_order": ["lily", "momo"],
            "agent_states": {"lily": "online", "momo": "local"},
            "agent_reasons": {"momo": "Telegram unavailable"},
            "services_ready": True,
            "ready": True,
            "degraded": True,
            "phase": "degraded",
            "issues": [
                {
                    "code": "agent_telegram_unavailable",
                    "component": "telegram",
                    "severity": "warning",
                    "details": {"agents": ["lily", "momo"]},
                }
            ],
        },
        function_workers=SimpleNamespace(
            telegram_ingress_snapshot=lambda name: dict(ingress.get(name) or {}),
            _telegram_ingress=ingress,
        ),
        runtimes=[SimpleNamespace(name=name) for name in handles],
        _runtime_map=lambda: dict(handles),
        _report_startup=lambda: renders.append(dict(kernel.startup_status)),
    )
    kernel.startup_manager = StartupManager(kernel, None)
    return kernel


def _server(root: Path) -> WorkbenchApiServer:
    config_path, secrets_path = _write_config(root)
    global_config = SimpleNamespace(
        authorized_id=42,
        deployment_profile="personal",
        bridge_home=root,
        project_root=root,
        workbench_port=18800,
        secrets_path=secrets_path,
        instance_id="TEST",
        her_providers={},
    )
    return WorkbenchApiServer(
        config_path=config_path,
        global_config=global_config,
        secrets={"workbench_admin_token": ADMIN_TOKEN},
        orchestrator=None,
        reconcile_session_runs=False,
        telegram_bot_verifier=_requires_telegram_never,
    )


def _telegram_unavailable_agents(kernel: SimpleNamespace) -> list[str]:
    for issue in kernel.startup_status.get("issues") or []:
        if issue.get("code") == "agent_telegram_unavailable":
            return list((issue.get("details") or {}).get("agents") or [])
    return []


@pytest.mark.asyncio
async def test_disconnect_clears_only_the_removed_agent_startup_issue(tmp_path):
    ingress = {
        "lily": {"configured": True, "running": True, "connected": True},
        "momo": {"configured": True, "running": False, "connected": False},
    }
    handles = {"lily": _Handle(), "momo": _Handle()}
    renders: list = []
    kernel = _build_kernel(ingress, handles, renders)

    async def disconnect_agent_telegram(agent_id):
        ingress.pop(agent_id, None)
        return (True, "telegram disconnected")

    kernel.function_workers.disconnect_agent_telegram = disconnect_agent_telegram

    server = _server(tmp_path)
    server.orchestrator = kernel
    revision = server.telegram_credential_service.status("lily")["credential_revision"]

    response = await server.handle_admin_agent_telegram_disconnect(
        _Request(
            headers={"X-Workbench-Token": ADMIN_TOKEN},
            payload={"expected_revision": revision},
        )
    )

    assert response.status == 200
    result = json.loads(response.text)
    assert result["disconnected"] is True
    assert result["runtime_stopped"] is True

    # The removed Agent is no longer advertised as telegram-unavailable, but it
    # stays usable through the local surfaces.
    assert _telegram_unavailable_agents(kernel) == ["momo"]
    assert kernel.startup_status["agent_states"]["lily"] == "local"
    # A genuinely disconnected Agent keeps its own warning.
    assert kernel.startup_status["agent_states"]["momo"] == "local"
    # The summary was re-rendered so the terminal banner cannot stay stale.
    assert renders, "startup summary must be re-rendered after a committed disconnect"


@pytest.mark.asyncio
async def test_stopping_an_agent_refreshes_the_reported_health(tmp_path):
    ingress = {"lily": {"configured": True, "running": True, "connected": True}}
    handles = {"lily": _Handle()}
    kernel = _build_kernel(ingress, handles, [])
    kernel.startup_status["agent_order"] = ["lily"]
    kernel.startup_status["agent_states"] = {"lily": "online"}
    kernel.startup_status["agent_reasons"] = {}
    kernel.startup_status["issues"] = []

    async def stop_agent(agent_name, reason="manual-stop"):
        handles.pop(agent_name, None)
        kernel.runtimes[:] = [item for item in kernel.runtimes if item.name != agent_name]
        return (True, f"Stopped agent '{agent_name}'.")

    kernel.stop_agent = stop_agent

    server = _server(tmp_path)
    server.orchestrator = kernel

    response = await server.handle_admin_stop_agent(
        _Request(
            headers={"X-Workbench-Token": ADMIN_TOKEN},
            payload={"agent": "lily"},
        )
    )

    assert response.status == 200
    assert json.loads(response.text)["ok"] is True
    # A stopped Agent must stop being reported as a running Agent.
    assert "lily" not in kernel.startup_status["agent_states"]
    assert kernel.startup_status["total"] == 0
