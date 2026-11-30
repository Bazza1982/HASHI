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

from orchestrator.commands import telegram as telegram_command_module
from orchestrator.config_json import write_config_json
from orchestrator.function_worker_supervisor import (
    AgentRuntimeHandle,
    FunctionWorkerSupervisor,
)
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


class _FakeIngress:
    """Core ingress stand-in exposing only what the health view reads."""

    def __init__(self, token: str, *, running: bool = True) -> None:
        self.token = token
        self.is_running = running
        self.connected = running
        self.offset = None
        self.permanent_failure_reason = None

    async def stop(self, *, notify_status: bool = True) -> None:
        self.is_running = False
        self.connected = False


class _FakeDiagnostics:
    """Ingress diagnostics stand-in; only the snapshot reader is used."""

    def snapshot(self) -> dict:
        return {}


class _WorkerClient:
    """Worker stand-in that only has to confirm the connector stop."""

    def __init__(self, name: str, *, stop_confirmed: bool = True) -> None:
        self.agent_name = name
        self.pid = 101
        self.generation_id = "sha256:" + "a" * 64
        self.closed = False
        self.peer = None
        self.calls: list[str] = []
        self._stop_confirmed = stop_confirmed

    async def call(self, method, params=None, *, timeout=None):
        self.calls.append(method)
        assert method == "worker.telegram_disconnect"
        return {
            "ok": self._stop_confirmed,
            "telegram_stopped": self._stop_confirmed,
            "application_stopped": self._stop_confirmed,
        }


class _CommandUpdate:
    """Telegram update stand-in with a reply sink and a session owner."""

    def __init__(self, owner: str = "user:42") -> None:
        self.replies: list[str] = []
        self.effective_user = SimpleNamespace(id=42, full_name="Tester")
        self._hashi_session_owner_id = owner

    @property
    def message(self):
        return self

    async def reply_text(self, text, **_kwargs):
        self.replies.append(str(text))


def _supervisor_kernel(tmp_path: Path):
    """Real Supervisor + real StartupManager over real config and secrets."""
    config_path, secrets_path = _write_config(tmp_path)
    clients = {name: _WorkerClient(name) for name in ("lily", "momo")}
    handles = {
        name: AgentRuntimeHandle(
            None,
            client,
            {
                "name": name,
                "worker_pid": client.pid,
                "worker_phase": "ACTIVE",
                "worker_accepting": True,
                "startup_success": True,
                "backend_ready": True,
                "online": True,
                # A permanent failure only changes its reason, never these two
                # values, which is why metadata propagation cannot be the
                # trigger for this reconciliation.
                "telegram_connected": name == "lily",
                "telegram_connector_permanent_failure": name != "lily",
                "telegram_token_key": f"{name}.telegram",
            },
        )
        for name, client in clients.items()
    }
    renders: list = []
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
        secrets={"lily.telegram": LILY_TOKEN, "momo.telegram": MOMO_TOKEN},
        _shared_committed=True,
        _handoff_draining=False,
        _connector_activation_pending=False,
        runtimes=list(handles.values()),
        _runtime_map=lambda: dict(handles),
        paths=SimpleNamespace(config_path=config_path, secrets_path=secrets_path),
        _report_startup=lambda: renders.append(dict(kernel.startup_status)),
    )
    for handle in handles.values():
        handle.kernel = kernel
    supervisor = FunctionWorkerSupervisor(kernel)
    kernel.function_workers = supervisor
    kernel.startup_manager = StartupManager(kernel, None)
    # lily is connected; momo is genuinely disconnected and keeps its warning.
    supervisor._telegram_ingress["lily"] = _FakeIngress(LILY_TOKEN)
    supervisor._telegram_ingress_diagnostics["lily"] = _FakeDiagnostics()
    supervisor._telegram_ingress["momo"] = _FakeIngress(MOMO_TOKEN, running=False)
    return kernel, supervisor, handles, clients, renders


@pytest.mark.asyncio
async def test_disconnect_command_clears_only_the_removed_agent_warning(tmp_path):
    """The slash command shares the lifecycle that refreshes startup health."""
    kernel, supervisor, _handles, clients, renders = _supervisor_kernel(tmp_path)

    async def request_telegram_disconnect(agent_name, *, owner_id):
        return await supervisor.handle_worker_request(
            clients["lily"],
            "core.telegram.disconnect",
            {"agent_name": agent_name, "owner_id": owner_id},
        )

    runtime = SimpleNamespace(
        name="lily",
        global_config=SimpleNamespace(
            config_path=kernel.paths.config_path,
            secrets_path=kernel.paths.secrets_path,
            bridge_home=tmp_path,
            authorized_id=42,
        ),
        orchestrator=SimpleNamespace(
            request_telegram_disconnect=request_telegram_disconnect
        ),
    )
    update = _CommandUpdate()

    await telegram_command_module._disconnect_command(runtime, update, ["disconnect"])

    # The real command committed the removal, then stopped the Worker connector
    # through the same lifecycle the web removal uses.
    assert LILY_TOKEN not in kernel.paths.secrets_path.read_text(encoding="utf-8")
    assert clients["lily"].calls == ["worker.telegram_disconnect"]
    # The removed Agent stops being advertised as telegram-unavailable; the
    # Agent that is genuinely disconnected keeps its own warning.
    assert _telegram_unavailable_agents(kernel) == ["momo"]
    assert kernel.startup_status["agent_states"]["lily"] == "local"
    assert renders, "the startup summary must be re-rendered after the disconnect"


@pytest.mark.asyncio
async def test_web_removal_and_command_share_one_health_reconcile(tmp_path):
    """The web removal handler reaches the same lifecycle, not a private copy."""
    kernel, supervisor, _handles, clients, _renders = _supervisor_kernel(tmp_path)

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
    assert json.loads(response.text)["runtime_stopped"] is True
    assert clients["lily"].calls == ["worker.telegram_disconnect"]
    assert _telegram_unavailable_agents(kernel) == ["momo"]
    assert kernel.startup_status["agent_states"]["lily"] == "local"
    assert supervisor.telegram_ingress_running("lily") is False
