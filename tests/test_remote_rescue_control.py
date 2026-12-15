from __future__ import annotations

import json
import os
import threading

import pytest
from fastapi.testclient import TestClient

from remote.api import server as remote_server
from remote.api.server import _request_workbench_reboot, create_app
from remote.local_http import local_http_url
from remote.protocol_manager import ProtocolManager, build_default_capabilities
from remote.security.pairing import PairingManager
from remote.security.shared_token import build_auth_headers
from remote.terminal.executor import AuthLevel, TerminalExecutor
from orchestrator.pathing import instance_runtime_dir


def _write_hashi_pid(root, value: str) -> None:
    path = instance_runtime_dir(root) / "process.pid"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def _client(tmp_path, *, max_level=AuthLevel.L2_WRITE):
    app = create_app(
        {"instance_id": "HASHI_TEST"},
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=True),
        TerminalExecutor(max_allowed_level=max_level),
        hashi_root=str(tmp_path),
        workbench_port=1,
    )
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ["/control/hashi/status", "/control/hashi/qualification"])
def test_hashi_rescue_status_requires_auth_when_lan_mode_off(tmp_path, endpoint):
    app = create_app(
        {"instance_id": "HASHI_TEST"},
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=False),
        TerminalExecutor(),
        hashi_root=str(tmp_path),
        workbench_port=1,
    )
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get(endpoint)

    assert response.status_code == 401


def test_hashi_rescue_status_accepts_shared_token_hmac_when_lan_mode_off(tmp_path):
    (tmp_path / "secrets.json").write_text('{"hashi_remote_shared_token":"test-secret"}', encoding="utf-8")
    app = create_app(
        {"instance_id": "HASHI_TEST"},
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=False),
        TerminalExecutor(),
        hashi_root=str(tmp_path),
        workbench_port=1,
    )
    client = TestClient(app, raise_server_exceptions=False)
    headers = build_auth_headers(
        shared_token="test-secret",
        method="GET",
        path="/control/hashi/status",
        from_instance="HASHI1",
        body_bytes=b"",
    )

    response = client.get("/control/hashi/status", headers=headers)

    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_hashi_rescue_start_accepts_shared_token_hmac_when_lan_mode_off(tmp_path):
    (tmp_path / "secrets.json").write_text('{"hashi_remote_shared_token":"test-secret"}', encoding="utf-8")
    _write_hashi_pid(tmp_path, str(os.getpid()))
    app = create_app(
        {"instance_id": "HASHI_TEST"},
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=False),
        TerminalExecutor(max_allowed_level=AuthLevel.L3_RESTART),
        hashi_root=str(tmp_path),
        workbench_port=1,
    )
    client = TestClient(app, raise_server_exceptions=False)
    body = b'{"reason":"shared token"}'
    headers = build_auth_headers(
        shared_token="test-secret",
        method="POST",
        path="/control/hashi/start",
        from_instance="HASHI1",
        body_bytes=body,
    )
    headers["Content-Type"] = "application/json"

    response = client.post("/control/hashi/start", content=body, headers=headers)

    assert response.status_code == 200
    assert response.json()["already_running"] is True
    audit_path = tmp_path / "logs" / "remote_rescue_audit.jsonl"
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["requester"] == "HASHI1"


def test_hashi_rescue_status_reports_offline_when_workbench_missing(tmp_path):
    client = _client(tmp_path)

    response = client.get("/control/hashi/status")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["hashi_running"] is False
    assert body["pid_alive"] is False
    assert body["pid_file_exists"] is False
    assert body["state"] == "offline"
    assert body["workbench_url"] == local_http_url(1, "/api/health")


def test_hashi_rescue_status_distinguishes_stale_pid(tmp_path):
    _write_hashi_pid(tmp_path, "99999999")
    client = _client(tmp_path)

    response = client.get("/control/hashi/status")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "stale_pid"
    assert body["pid_file_exists"] is True
    assert body["pid"] == 99999999
    assert body["pid_alive"] is False


def test_fixed_start_works_with_default_terminal_policy(tmp_path):
    client = _client(tmp_path, max_level=AuthLevel.L2_WRITE)
    _write_hashi_pid(tmp_path, str(os.getpid()))

    response = client.post("/control/hashi/start", json={"reason": "test"})

    assert response.status_code == 200
    assert response.json()["already_running"] is True
    assert remote_server._terminal_executor.is_allowed("kill 99999999")[0] is False


def test_hashi_rescue_logs_returns_bounded_fixed_log_tail(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "remote_rescue_hashi_start.log").write_text("one\ntwo\nthree\n", encoding="utf-8")
    client = _client(tmp_path)

    response = client.get("/control/hashi/logs?name=start&tail=2")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["name"] == "start"
    assert body["exists"] is True
    assert body["requested_tail"] == 2
    assert body["effective_tail"] == 2
    assert body["tail_truncated"] is False
    assert body["lines"] == ["two", "three"]


def test_hashi_rescue_logs_caps_tail_at_1000(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    payload = "".join(f"line-{idx}\n" for idx in range(1205))
    (log_dir / "remote_rescue_hashi_start.log").write_text(payload, encoding="utf-8")
    client = _client(tmp_path)

    response = client.get("/control/hashi/logs?name=start&tail=5000")

    assert response.status_code == 200
    body = response.json()
    assert body["requested_tail"] == 5000
    assert body["effective_tail"] == 1000
    assert body["tail_truncated"] is True
    assert len(body["lines"]) == 1000
    assert body["lines"][0] == "line-205"
    assert body["lines"][-1] == "line-1204"


def test_hashi_rescue_logs_rejects_non_positive_tail(tmp_path):
    client = _client(tmp_path)

    response = client.get("/control/hashi/logs?name=start&tail=0")

    assert response.status_code == 400
    assert "positive integer" in response.json()["error"]


def test_hashi_rescue_logs_rejects_unknown_log_name(tmp_path):
    client = _client(tmp_path)

    response = client.get("/control/hashi/logs?name=../../secrets")

    assert response.status_code == 400
    assert response.json()["ok"] is False


def test_hashi_rescue_start_writes_audit_when_already_running(tmp_path):
    _write_hashi_pid(tmp_path, str(os.getpid()))
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)

    response = client.post("/control/hashi/start", json={"reason": "already alive"})

    assert response.status_code == 200
    body = response.json()
    assert body["started"] is False
    audit_path = tmp_path / "logs" / "remote_rescue_audit.jsonl"
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["requester"] == "lan-client"
    assert record["reason"] == "already alive"
    assert record["reason_truncated"] is False
    assert record["outcome"] == "already_running"
    assert record["pid"] == os.getpid()


def test_hashi_rescue_start_failure_writes_structured_audit(tmp_path):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)

    response = client.post("/control/hashi/start", json={"reason": "missing launcher"})

    assert response.status_code == 500
    audit_path = tmp_path / "logs" / "remote_rescue_audit.jsonl"
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["requester"] == "lan-client"
    assert record["reason"] == "missing launcher"
    assert record["outcome"] == "failed"
    assert record["status_state"] == "offline"
    assert "launcher" in record["error"]


def test_hashi_rescue_start_sanitizes_and_truncates_reason_in_audit(tmp_path):
    _write_hashi_pid(tmp_path, str(os.getpid()))
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    reason = ("first line\nsecond line\r\n" + ("x" * 600))

    response = client.post("/control/hashi/start", json={"reason": reason})

    assert response.status_code == 200
    body = response.json()
    assert body["started"] is False
    assert body["reason_truncated"] is True
    assert "\n" not in body["reason"]
    assert len(body["reason"]) == 500
    audit_path = tmp_path / "logs" / "remote_rescue_audit.jsonl"
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["requester"] == "lan-client"
    assert record["reason_truncated"] is True
    assert record["reason_original_length"] > 500
    assert "\n" not in record["reason"]
    assert "\r" not in record["reason"]
    assert len(record["reason"]) == 500


def test_hashi_rescue_start_returns_structured_windows_launcher_fields(tmp_path, monkeypatch):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    sleep_calls = {"count": 0}
    status_calls = {"count": 0}

    monkeypatch.setattr("remote.api.server.platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "remote.api.server._start_hashi_process",
        lambda: {
            "pid": 4242,
            "command": [
                "cmd.exe",
                "/c",
                str(tmp_path / "bin" / "bridge-u.bat"),
                "--resume-last",
                "--no-pause",
            ],
            "log_path": str(tmp_path / "logs" / "remote_rescue_hashi_start.log"),
            "launcher_kind": "cmd.exe",
            "platform": "windows",
        },
    )
    def fake_status():
        status_calls["count"] += 1
        running = status_calls["count"] >= 3
        return {
            "ok": True,
            "state": "online" if running else "offline",
            "hashi_running": running,
            "pid_file_exists": False,
            "pid": None,
            "pid_alive": False,
            "workbench_url": "http://127.0.0.1:1/api/health",
            "workbench_health": None,
        }

    monkeypatch.setattr("remote.api.server._hashi_control_status", fake_status)

    async def fake_sleep(*_args, **_kwargs):
        sleep_calls["count"] += 1
        return None

    monkeypatch.setattr("remote.api.server.asyncio.sleep", fake_sleep)

    response = client.post("/control/hashi/start", json={"reason": "windows start"})

    assert response.status_code == 200
    body = response.json()
    assert body["started"] is True
    assert body["pid"] == 4242
    assert body["launcher_kind"] == "cmd.exe"
    assert body["platform"] == "windows"
    assert body["command"][:2] == ["cmd.exe", "/c"]
    assert "bridge-u.bat" in " ".join(body["command"])
    assert sleep_calls["count"] == 1


def test_fixed_lifecycle_capabilities_are_available_without_terminal_opt_in(tmp_path, monkeypatch):
    assert "rescue_control" in build_default_capabilities(rescue_start_enabled=False)
    assert "rescue_start" not in build_default_capabilities(rescue_start_enabled=False)
    enabled = build_default_capabilities()
    assert "rescue_start" in enabled
    assert "rescue_restart" in enabled
    assert "rescue_reboot" in enabled
    from types import SimpleNamespace
    client = _client(tmp_path)
    monkeypatch.setattr(remote_server, "_protocol_manager",
                        SimpleNamespace(get_protocol_status=lambda: {"capabilities": enabled}))
    body = client.get("/protocol/status").json()
    assert body["rescue_restart_enabled"] is True


def test_hashi_rescue_restart_uses_fixed_out_of_process_launcher(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, max_level=AuthLevel.L2_WRITE)
    states = iter(
        (
            {
                "ok": True,
                "state": "running",
                "hashi_running": True,
                "pid": 4141,
                "pid_alive": True,
                "workbench_health": {
                    "ok": True,
                    "ready": True,
                    "instance_id": "HASHI_TEST",
                    "runtime": {"core_api": "4", "function_api": "4"},
                    "shared_functions": {"generation_id": "sha256:abc"},
                },
            },
            {
                "ok": True,
                "state": "running",
                "hashi_running": True,
                "pid": 6161,
                "pid_alive": True,
                "workbench_health": {
                    "ok": True,
                    "ready": True,
                    "instance_id": "HASHI_TEST",
                    "runtime": {"core_api": "4", "function_api": "4"},
                    "shared_functions": {"generation_id": "sha256:abc"},
                },
            },
        )
    )
    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: {
            "pid": 5252,
            "command": [str(tmp_path / "bin" / "bridge-u.sh"), "--force"],
            "log_path": str(tmp_path / "logs" / "remote_rescue_hashi_restart.log"),
            "launcher_kind": "bridge-u.sh",
            "platform": "linux",
        },
    )
    monkeypatch.setattr("remote.api.server._hashi_control_status", lambda: next(states))
    monkeypatch.setattr("remote.api.server._process_exists", lambda pid: pid == 6161)

    response = client.post(
        "/control/hashi/restart",
        json={
            "reason": "stuck provider loop",
            "target_instance": "HASHI_TEST",
            "requester_agent": "hashiko",
            "request_source": "telegram",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "completed"
    assert body["target_instance"] == "HASHI_TEST"
    assert body["evidence"]["old_pid"] == 4141
    assert body["evidence"]["old_pid_exited"] is True
    assert body["evidence"]["new_pid"] == 6161
    assert body["evidence"]["new_pid_differs"] is True
    assert body["evidence"]["backend_health_ok"] is True
    assert body["evidence"]["instance_matches"] is True
    assert body["evidence"]["runtime_version_verified"] is True
    assert body["evidence"]["generation_verified"] is True

    receipt = client.get(f"/control/hashi/restarts/{body['restart_id']}")
    assert receipt.status_code == 200
    assert receipt.json()["restart_id"] == body["restart_id"]
    assert receipt.json()["state"] == "completed"

    audit_path = tmp_path / "logs" / "remote_rescue_audit.jsonl"
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["operation"] == "restart"
    assert record["outcome"] == "completed"
    assert record["restart_id"] == body["restart_id"]


def test_legacy_restart_evidence_accepts_dependency_and_generation_adoption_with_local_services_ready(
    monkeypatch,
):
    expected_runtime = {
        "python": "3.12.13",
        "platform_abi": ".cp312-win_amd64.pyd",
        "core_api": 3,
        "function_api": 3,
        "worker_model": "per-agent-process",
        "worker_protocol": 1,
        "generation_schema": 2,
        "dependency_digest": "sha256:before",
        "core_source_digest": "sha256:core",
    }
    actual_runtime = {**expected_runtime, "dependency_digest": "sha256:after"}
    status = {
        "hashi_running": True,
        "pid": 6161,
        "workbench_health": {
            "ok": True,
            "ready": False,
            "degraded": True,
            "status": "degraded",
            "instance_id": "HASHI_TEST",
            "runtime": actual_runtime,
            "shared_functions": {"generation_id": "sha256:new-generation"},
            "startup": {
                "services_ready": True,
                "failed_agents": 0,
                "issues": [
                    {
                        "code": "remote_already_running_degraded",
                        "summary": "Remote/HChat is unavailable; local startup will continue.",
                        "unaffected": ["local agents", "Workbench", "API"],
                    }
                ],
            },
        },
    }
    monkeypatch.setattr(remote_server, "_process_exists", lambda pid: pid == 6161)

    evidence = remote_server._restart_evidence(
        status,
        old_pid=4141,
        target_instance="HASHI_TEST",
        expected_runtime=expected_runtime,
        expected_generation="sha256:old-generation",
    )

    assert evidence["backend_health_ok"] is True
    assert evidence["backend_health_state"] == "degraded_local_services_ready"
    assert evidence["runtime_version_verified"] is True
    assert evidence["runtime_version_changed"] is True
    assert evidence["generation_verified"] is True
    assert evidence["generation_changed"] is True
    assert evidence["warning_codes"] == ["remote_already_running_degraded"]


def test_restart_evidence_rejects_unexpected_core_contract_change(monkeypatch):
    before = {
        "python": "3.12.13",
        "platform_abi": ".cp312-win_amd64.pyd",
        "core_api": 3,
        "function_api": 3,
        "worker_model": "per-agent-process",
        "worker_protocol": 1,
        "generation_schema": 2,
        "dependency_digest": "sha256:before",
        "core_source_digest": "sha256:core-before",
    }
    after = {**before, "core_source_digest": "sha256:core-after"}
    status = {
        "hashi_running": True,
        "pid": 6161,
        "workbench_health": {
            "ok": True,
            "ready": True,
            "instance_id": "HASHI_TEST",
            "runtime": after,
            "shared_functions": {"generation_id": "sha256:new-generation"},
        },
    }
    monkeypatch.setattr(remote_server, "_process_exists", lambda pid: pid == 6161)

    evidence = remote_server._restart_evidence(
        status,
        old_pid=4141,
        target_instance="HASHI_TEST",
        expected_runtime=before,
        expected_generation="sha256:old-generation",
    )

    assert evidence["runtime_version_verified"] is False
    assert evidence["runtime_contract_mismatches"] == ["core_source_digest"]


def test_hashi_rescue_restart_keeps_remote_health_responsive(
    tmp_path,
    monkeypatch,
):
    before = {
        "ok": True,
        "state": "running",
        "hashi_running": True,
        "pid": 4141,
        "pid_alive": True,
        "workbench_health": {
            "ok": True,
            "ready": True,
            "instance_id": "HASHI_TEST",
            "runtime": {"core_api": "4", "function_api": "4"},
            "shared_functions": {"generation_id": "sha256:abc"},
        },
    }
    after = {
        **before,
        "pid": 6161,
    }
    poll_started = threading.Event()
    release_poll = threading.Event()
    calls = 0

    def blocking_status():
        nonlocal calls
        calls += 1
        if calls == 1:
            return before
        poll_started.set()
        release_poll.wait(timeout=2.0)
        return after

    monkeypatch.setattr(remote_server, "_hashi_control_status", blocking_status)
    monkeypatch.setattr(remote_server, "_process_exists", lambda pid: pid == 6161)
    monkeypatch.setattr(
        remote_server,
        "_restart_hashi_process",
        lambda: {
            "pid": 5252,
            "command": ["fixed-launcher", "--force"],
            "log_path": str(tmp_path / "logs" / "restart.log"),
            "launcher_kind": "fixed-launcher",
            "platform": "windows",
        },
    )
    response_holder = {}

    with _client(tmp_path, max_level=AuthLevel.L3_RESTART) as client:
        restart_thread = threading.Thread(
            target=lambda: response_holder.setdefault(
                "response",
                client.post(
                    "/control/hashi/restart",
                    json={"reason": "test", "target_instance": "HASHI_TEST"},
                ),
            )
        )
        restart_thread.start()
        assert poll_started.wait(timeout=1.0)

        release_timer = threading.Timer(2.0, release_poll.set)
        release_timer.start()
        health_response = client.get("/health")
        poll_released_before_health = release_poll.is_set()
        release_poll.set()
        release_timer.cancel()
        restart_thread.join(timeout=3.0)

    assert health_response.status_code == 200
    assert poll_released_before_health is False
    assert not restart_thread.is_alive()
    assert response_holder["response"].status_code == 200


def test_windows_restart_does_not_route_from_protected_service_targets(
    tmp_path,
    monkeypatch,
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bridge_ctl.ps1").write_text("# fallback\n", encoding="utf-8")
    (bin_dir / "hashi_service_ctl.ps1").write_text("# service\n", encoding="utf-8")
    (bin_dir / "hashi_restart_ctl.ps1").write_text("# actuator\n", encoding="utf-8")
    policy = tmp_path / "state" / "platform" / "live-runtime-protection.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps({"schema": 1, "service_targets": ["HASHI_TEST"]}),
        encoding="utf-8",
    )
    _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server.platform, "system", lambda: "Windows")

    command = remote_server._hashi_restart_command()

    assert "hashi_service_ctl.ps1" not in " ".join(command)
    assert "hashi_restart_ctl.ps1" in " ".join(command)


def test_windows_restart_uses_fixed_actuator_without_service_target(
    tmp_path,
    monkeypatch,
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bridge_ctl.ps1").write_text("# fallback\n", encoding="utf-8")
    (bin_dir / "hashi_restart_ctl.ps1").write_text("# actuator\n", encoding="utf-8")
    (bin_dir / "hashi_service_ctl.ps1").write_text("# service\n", encoding="utf-8")
    _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server.platform, "system", lambda: "Windows")

    command = remote_server._hashi_restart_command()

    assert "hashi_restart_ctl.ps1" in " ".join(command)
    assert "trigger" in command
    assert command[command.index("-HashiRoot") + 1] == str(tmp_path)
    assert command[command.index("-CodeRoot") + 1] == str(tmp_path)
    assert "hashi_service_ctl.ps1" not in " ".join(command)


def test_windows_restart_keeps_bridge_controller_as_legacy_fallback(
    tmp_path,
    monkeypatch,
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bridge_ctl.ps1").write_text("# fallback\n", encoding="utf-8")
    _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server.platform, "system", lambda: "Windows")

    command = remote_server._hashi_restart_command()

    assert "bridge_ctl.ps1" in " ".join(command)
    assert "-ApiGateway" in command


def test_windows_service_restart_launcher_avoids_detached_process(
    tmp_path,
    monkeypatch,
):
    _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    captured = {}

    class FakeProcess:
        pid = 9191

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(remote_server.platform, "system", lambda: "Windows")
    monkeypatch.setattr(remote_server.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        remote_server.subprocess,
        "CREATE_NEW_PROCESS_GROUP",
        0x00000200,
        raising=False,
    )
    monkeypatch.setattr(
        remote_server.subprocess,
        "DETACHED_PROCESS",
        0x00000008,
        raising=False,
    )
    monkeypatch.setattr(
        remote_server.subprocess,
        "CREATE_NO_WINDOW",
        0x08000000,
        raising=False,
    )

    remote_server._launch_hashi_process(
        ["powershell.exe", "-File", "hashi_service_ctl.ps1"],
        log_name="service-restart.log",
        detach_on_windows=False,
    )

    assert captured["kwargs"]["creationflags"] == 0x08000000


@pytest.mark.parametrize(
    ("command", "expected_detached"),
    [
        (
            ["powershell.exe", "-File", "C:/HASHI/bin/hashi_service_ctl.ps1"],
            False,
        ),
        (
            ["powershell.exe", "-File", "C:/HASHI/bin/hashi_restart_ctl.ps1"],
            False,
        ),
        (
            ["powershell.exe", "-File", "C:/HASHI/bin/bridge_ctl.ps1"],
            True,
        ),
    ],
)
def test_restart_process_selects_launch_mode_for_service_or_development(
    command,
    expected_detached,
    monkeypatch,
):
    captured = {}
    monkeypatch.setattr(remote_server, "_hashi_restart_command", lambda: command)

    def fake_launch(value, *, log_name, detach_on_windows):
        captured.update(
            command=value,
            log_name=log_name,
            detach_on_windows=detach_on_windows,
        )
        return {"pid": 9292}

    monkeypatch.setattr(remote_server, "_launch_hashi_process", fake_launch)

    assert remote_server._restart_hashi_process() == {"pid": 9292}
    assert captured["command"] == command
    assert captured["detach_on_windows"] is expected_detached


def test_hashi_rescue_restart_rejects_wrong_target_before_launch(tmp_path, monkeypatch):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: pytest.fail("wrong target must be rejected before launch"),
    )

    response = client.post(
        "/control/hashi/restart",
        json={"reason": "wrong target", "target_instance": "HASHI_OTHER"},
    )

    assert response.status_code == 409
    assert response.json()["error"] == "restart_target_mismatch"


@pytest.mark.parametrize("authenticated_instance, expected_status", [("HASHI1", 409), ("HASHI3", 403)])
def test_session_restart_origin_is_authenticated_once_and_saved_before_launch(tmp_path, monkeypatch, authenticated_instance, expected_status):
    (tmp_path / "secrets.json").write_text('{"hashi_remote_shared_token":"test-secret"}', encoding="utf-8")
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server, "_restart_hashi_process", lambda: pytest.fail("no restart allowed"))
    origin = {"instance_id": "HASHI1", "agent_id": "agent1", "surface": "workbench", "owner_id": "user:7",
              "session_id": "ses_selected", "context_generation": 1, "notice_id": "restart:cmd_1"}
    body = json.dumps({"target_instance": "HASHI_OTHER", "requester_agent": "agent1",
                       "notify_origin": origin, "notify_locale": "zh-CN"}).encode()
    headers = build_auth_headers(shared_token="test-secret", method="POST", path="/control/hashi/restart",
                                 from_instance=authenticated_instance, body_bytes=body)
    headers["Content-Type"] = "application/json"
    response = client.post("/control/hashi/restart", content=body, headers=headers)
    assert response.status_code == expected_status, response.text
    if expected_status == 409:
        persisted = remote_server._read_restart_record(response.json()["restart_id"])
        assert persisted["notify_origin"] == origin
        assert persisted["notify_locale"] == "zh-CN"


@pytest.mark.parametrize("stop_seconds", [0.1, 30.441, 37.478, 91.0])
def test_windows_restart_budget_covers_stop_and_launch(tmp_path, monkeypatch, stop_seconds):
    """Exercise the route through the actual fixed-task command and receipt reader."""
    from pathlib import Path
    from types import SimpleNamespace

    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    (tmp_path / "bin").mkdir(exist_ok=True)
    (tmp_path / "bin" / "hashi_restart_ctl.ps1").touch()
    monkeypatch.delenv("HASHI_SERVICE_SOCKET", raising=False)
    monkeypatch.setattr(remote_server.platform, "system", lambda: "Windows")
    monkeypatch.setattr(remote_server, "_precheck_hashi_restart", lambda: {
        "python_executable": "python.exe", "runtime_data_root": str(tmp_path),
    })
    runtime = {"core_api": "4", "function_api": "4"}
    monkeypatch.setattr(remote_server, "_qualified_restart_runtime", lambda **kw: None)
    monkeypatch.setattr(remote_server, "_process_exists", lambda pid: pid == 6161)
    current_pid = 4141

    def status():
        return {
            "hashi_running": True, "pid": current_pid, "pid_alive": True,
            "workbench_health": {
                "ok": True, "ready": True, "instance_id": "HASHI_TEST",
                "runtime": runtime, "shared_functions": {"generation_id": "sha256:abc"},
            },
        }

    def controller(command, **kwargs):
        def wait(timeout):
            nonlocal current_pid
            budget = int(command[command.index("-TimeoutSeconds") + 1])
            accepted = stop_seconds + 5 <= min(budget, timeout)
            if accepted:
                current_pid = 6161
            Path(command[command.index("-ReceiptPath") + 1]).write_text(json.dumps({
                "operation_id": command[command.index("-OperationId") + 1],
                "state": "launch_accepted" if accepted else "failed",
                "evidence": {"core_pid": current_pid} if accepted else {},
            }), encoding="utf-8")
            return 0 if accepted else 1
        return SimpleNamespace(pid=5252, wait=wait)

    monkeypatch.setattr(remote_server, "_hashi_control_status", status)
    monkeypatch.setattr(remote_server.subprocess, "Popen", controller)
    response = client.post("/control/hashi/restart", json={"target_instance": "HASHI_TEST"})
    body = response.json()
    if stop_seconds > 90:
        assert response.status_code == 500
        assert body["reason_code"] == "launch_rejected"
    else:
        assert response.status_code == 200, body
        assert body["state"] == "completed"
        assert body["evidence"]["new_pid"] == 6161


def test_windows_restart_refuses_short_budget_before_stopping(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_SERVICE_SOCKET", raising=False)
    monkeypatch.setattr(remote_server.platform, "system", lambda: "Windows")
    monkeypatch.setattr(remote_server, "_control_hashi_root", str(tmp_path))
    monkeypatch.setattr(remote_server, "_restart_launch_request", {
        "operation_id": "a" * 32,
        "transaction_deadline": remote_server.time.monotonic() + 30,
    })
    monkeypatch.setattr(
        remote_server, "_hashi_restart_command",
        lambda **kw: pytest.fail("must not attempt a short restart"),
    )
    with pytest.raises(remote_server.RestartLaunchError) as error:
        remote_server._restart_hashi_process()
    assert error.value.reason_code == "restart_deadline_expired"


@pytest.mark.parametrize("outcome", ["ready", "wrong-runtime", "never-ready"])
def test_cold_restart_allows_slow_qualified_start_but_keeps_terminal_checks(
    tmp_path, monkeypatch, outcome,
):
    import asyncio
    import time

    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    elapsed = [0.0]
    launched = [False]

    class Clock:
        def monotonic(self):
            return elapsed[0]

        def __getattr__(self, name):
            return getattr(time, name)

    class Asyncio:
        async def sleep(self, delay):
            elapsed[0] += 30.0
            await asyncio.sleep(0)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    target = {
        "python": "3.12.13", "platform_abi": ".cp312-test",
        "core_api": 3, "function_api": 3, "worker_model": "per-agent-process",
        "worker_protocol": 1, "generation_schema": 2,
        "dependency_digest": "sha256:qualified-dependencies",
        "core_source_digest": "sha256:qualified-core",
    }
    before = {
        "hashi_running": True, "pid": 4141, "pid_alive": True,
        "workbench_health": {
            "ok": True, "ready": True, "instance_id": "HASHI_TEST",
            "runtime": target, "shared_functions": {"generation_id": "sha256:old"},
        },
    }

    def status():
        if not launched[0]:
            return before
        after = {"hashi_running": True, "pid": 6161, "pid_alive": True,
                 "workbench_health": None}
        if elapsed[0] >= 270.0 and outcome != "never-ready":
            actual = {**target}
            if outcome == "wrong-runtime":
                actual["dependency_digest"] = "sha256:unexpected"
            after["workbench_health"] = {
                **before["workbench_health"], "runtime": actual,
                "shared_functions": {"generation_id": "sha256:new"},
            }
        return after

    def launch():
        launched[0] = True
        return {"pid": 5252, "command": ["fixed-launcher"], "log_path": "restart.log"}

    monkeypatch.setattr(remote_server, "time", Clock())
    monkeypatch.setattr(remote_server, "asyncio", Asyncio())
    monkeypatch.setattr(remote_server, "_hashi_control_status", status)
    monkeypatch.setattr(remote_server, "_qualified_restart_runtime", lambda: target)
    monkeypatch.setattr(remote_server, "_restart_hashi_process", launch)
    monkeypatch.setattr(remote_server, "_process_exists", lambda pid: pid == 6161)
    response = client.post("/control/hashi/restart", json={"target_instance": "HASHI_TEST"})
    body = response.json()
    assert response.status_code == (200 if outcome == "ready" else 503)
    assert body["state"] == ("completed" if outcome == "ready" else "failed")
    assert body["evidence"]["old_pid_exited"] is True
    assert elapsed[0] <= 600.0  # Unready and unexpected targets still have a bound.
    if outcome == "ready":
        assert body["evidence"]["runtime_version_verified"] is True
    elif outcome == "wrong-runtime":
        assert body["evidence"]["runtime_contract_mismatches"] == ["dependency_digest"]
    else:
        assert body["evidence"]["backend_health_ok"] is False
    assert client.get("/control/hashi/restarts/" + body["restart_id"]).json()["state"] == body["state"]


def test_hashi_rescue_restart_fails_when_terminal_evidence_is_incomplete(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    before = {
        "ok": True,
        "state": "running",
        "hashi_running": True,
        "pid": 4141,
        "pid_alive": True,
        "workbench_health": {
            "ok": True,
            "ready": True,
            "instance_id": "HASHI_TEST",
            "runtime": {"core_api": "4"},
            "shared_functions": {"generation_id": "sha256:abc"},
        },
    }
    after = {
        "ok": True,
        "state": "starting_or_stuck",
        "hashi_running": False,
        "pid": 6161,
        "pid_alive": True,
        "workbench_health": None,
    }
    states = iter((before, after))
    monkeypatch.setattr("remote.api.server._hashi_control_status", lambda: next(states))
    monkeypatch.setattr("remote.api.server.RESTART_VERIFICATION_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr("remote.api.server._process_exists", lambda pid: pid == 6161)
    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: {
            "pid": 5252,
            "command": ["fixed-launcher", "--force"],
            "log_path": str(tmp_path / "logs" / "restart.log"),
            "launcher_kind": "fixed-launcher",
            "platform": "windows",
        },
    )

    response = client.post(
        "/control/hashi/restart",
        json={"reason": "test", "target_instance": "HASHI_TEST"},
    )

    assert response.status_code == 503
    body = response.json()
    assert body["state"] == "failed"
    assert body["phase"] == "terminal_verification"
    assert body["evidence"]["backend_health_ok"] is False
    receipt = client.get(f"/control/hashi/restarts/{body['restart_id']}")
    assert receipt.json()["state"] == "failed"


def test_hashi_restart_receipt_rejects_path_traversal(tmp_path):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)

    response = client.get("/control/hashi/restarts/not-a-restart-id")

    assert response.status_code == 400


def test_request_workbench_reboot_uses_authenticated_admin_endpoint(monkeypatch):
    captured = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def read():
            return b'{"ok":true,"action":"reboot_min"}'

    def urlopen(request, *, timeout):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["headers"] = {
            key.casefold(): value for key, value in request.header_items()
        }
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(
        "remote.api.server.local_http_hosts", lambda: ["127.0.0.1"]
    )
    monkeypatch.setattr(
        "remote.api.server._workbench_admin_token", lambda: "admin-secret"
    )
    monkeypatch.setattr("remote.api.server.urllib_request.urlopen", urlopen)

    status, payload = _request_workbench_reboot(
        agent="zhaojun", mode="min", timeout=2.5
    )

    assert status == 200
    assert payload["ok"] is True
    assert captured["url"].endswith("/api/admin/command")
    assert captured["body"] == {
        "agent": "zhaojun",
        "command": "/reboot min",
    }
    assert captured["headers"]["x-workbench-token"] == "admin-secret"
    assert captured["timeout"] == 2.5


@pytest.mark.parametrize(
    ("state", "expected_key"),
    [
        ("completed", "api.restart.completed"),
        ("failed", "api.restart.failed_detail"),
    ],
)
def test_restart_result_notification_sends_user_facing_message_key(
    monkeypatch, state, expected_key
):
    captured = {}

    def forward(**kwargs):
        captured.update(json.loads(kwargs["body_bytes"].decode("utf-8")))
        return 200, b'{"ok":true}', {}

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)

    result = remote_server._notify_restart_result(
        agent="agent1",
        record={
            "state": state,
            "target_instance": "HASHI3",
            "phase": "terminal_verification",
            "restart_id": "rst_internal",
            "evidence": {
                "old_pid": 123,
                "new_pid": 456,
                "generation_id": "sha256:internal",
            },
        },
    )

    assert result["state"] == "delivered"
    expected_args = {"instance": "HASHI3"}
    if state == "failed":
        expected_args.update(
            stage="terminal verification",
            reason="restart verification did not confirm the new process",
        )
    assert captured == {
        "agent": "agent1",
        "message_key": expected_key,
        "message_args": expected_args,
    }


@pytest.mark.parametrize("issue", [
    {"code": "agent_telegram_unavailable",
     "summary": "22 agent(s) have no active Telegram connection.",
     "details": {"agents": ["temp"]}},
    {"code": "remote_already_running_degraded",
     "summary": "Remote/HChat is unavailable; local startup will continue."},
])
def test_restart_success_notice_keeps_connector_warnings_in_diagnostics(
    monkeypatch, issue
):
    captured = {}

    def forward(**kwargs):
        captured.update(json.loads(kwargs["body_bytes"].decode("utf-8")))
        return 200, b'{"ok":true}', {}

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)
    record = {
        "state": "completed",
        "target_instance": "HASHI4",
        "status": {"workbench_health": {"degraded": True, "issues": [issue]}},
    }
    before = json.loads(json.dumps(record))

    result = remote_server._notify_restart_result(agent="agent1", record=record)

    assert result["state"] == "delivered"
    assert captured == {
        "agent": "agent1",
        "message_key": "api.restart.completed",
        "message_args": {"instance": "HASHI4"},
    }
    assert record == before, "connection diagnostics must remain available in the receipt"


def test_restart_early_failure_notifies_immediately_without_inventing_process_checks(tmp_path, monkeypatch):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server, "_hashi_control_status", lambda: {
        "hashi_running": True, "pid": 4141, "pid_alive": True,
        "workbench_health": {"ok": True, "instance_id": "HASHI_TEST"},
    })
    def fail():
        raise ValueError("selector failed at /private/path")
    monkeypatch.setattr(remote_server, "_qualified_restart_runtime", fail)
    monkeypatch.setattr(remote_server, "_restart_hashi_process", lambda: pytest.fail("unexpected launch"))
    notices = []
    def notify(*, agent, record):
        notices.append((agent, remote_server._restart_failure_notice(record)))
        return {"state": "delivered"}
    monkeypatch.setattr(remote_server, "_notify_restart_result", notify)
    response = client.post("/control/hashi/restart", json={
        "target_instance": "HASHI_TEST", "notify_agent": "agent1"})
    assert response.status_code == 500
    assert notices == [("agent1", ("runtime qualification", "the installed runtime could not be verified; no restart was attempted"))]
    assert remote_server._read_restart_record(response.json()["restart_id"])["notification"]["state"] == "delivered"


def test_restart_result_notification_preserves_frozen_session_and_locale(monkeypatch):
    captured = {}
    def forward(**kwargs):
        captured.update(json.loads(kwargs["body_bytes"].decode("utf-8")))
        return 200, b'{"ok":true}', {}
    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)
    monkeypatch.setattr(remote_server, "_instance_info", {"instance_id": "HASHI1"})
    origin = {"instance_id": "HASHI1", "surface": "workbench", "owner_id": "user:7",
              "session_id": "ses_selected", "context_generation": 1, "notice_id": "restart:cmd_1"}
    remote_server._notify_restart_result(agent="agent1", record={"state": "completed",
        "target_instance": "HASHI1", "notify_origin": origin, "notify_locale": "zh-CN"})
    assert captured["origin"] == origin
    assert captured["ui_locale"] == "zh-CN"
    assert captured["publication_id"] == "restart:cmd_1"


def test_terminal_restart_notice_recovers_after_caller_exit_without_restarting_again(tmp_path, monkeypatch):
    _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server, "_restart_hashi_process", lambda: pytest.fail("notice recovery cannot restart"))
    requests = []
    def forward(**kwargs):
        requests.append(json.loads(kwargs["body_bytes"].decode()))
        if len(requests) == 1:
            raise TimeoutError("publication ACK lost")
        return 200, b'{"ok":true}', {}
    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)
    origin = {"instance_id": "HASHI_TEST", "surface": "workbench", "owner_id": "user:7",
              "session_id": "ses_selected", "context_generation": 1, "notice_id": "restart:stable"}
    record = remote_server._write_restart_record({"restart_id": remote_server._new_restart_id(),
        "state": "completed", "target_instance": "HASHI_TEST", "notify_origin": origin,
        "notify_agent": "agent1", "notify_locale": "zh-CN"})
    remote_server._recover_restart_notifications()
    pending = remote_server._read_restart_record(record["restart_id"])
    assert pending["state"] == "completed"
    assert pending["notification"]["state"] == "failed"
    pending["notification"]["next_attempt_at"] = 0
    remote_server._write_restart_record(pending)
    remote_server._recover_restart_notifications()
    remote_server._recover_restart_notifications()
    assert remote_server._read_restart_record(record["restart_id"])["notification"]["state"] == "delivered"
    assert len(requests) == 2 and requests[0] == requests[1]
    assert "duration_ms" not in requests[0]["message_args"]  # No final measurement in this record.


def test_restart_notice_recovery_pages_past_512_completed_records(tmp_path, monkeypatch):
    _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server, "_restart_hashi_process",
                        lambda: pytest.fail("notification recovery cannot restart"))
    origin = {"instance_id": "HASHI_TEST", "surface": "session-api", "owner_id": "user:7",
              "session_id": "ses_selected", "context_generation": 1, "notice_id": "restart:pending"}
    for index in range(513):
        remote_server._write_restart_record({
            "restart_id": f"rst_20261029T000000Z_{index:012x}",
            "state": "completed", "notify_origin": origin,
            "notification": {"state": "delivered"},
        })
    pending = remote_server._write_restart_record({
        "restart_id": "rst_20261029T000000Z_ffffffffffff", "state": "completed",
        "notify_agent": "agent1", "target_instance": "HASHI_TEST", "notify_origin": origin,
    })
    directory = remote_server._restart_records_dir()
    # File enumeration order is not portable. Keep real files/JSON/atomic writes,
    # but put the pending record after historical records on every platform.
    original_glob = type(directory).glob

    def ordered_glob(path, pattern, **kwargs):
        found = original_glob(path, pattern, **kwargs)
        return iter(sorted(found)) if path == directory else found

    monkeypatch.setattr(type(directory), "glob", ordered_glob)
    reads, requests = [], []
    original_read = remote_server._read_restart_record

    def read_record(restart_id):
        reads.append(restart_id)
        return original_read(restart_id)

    def forward(**kwargs):
        requests.append(json.loads(kwargs["body_bytes"].decode()))
        return 200, b'{"ok":true}', {}

    monkeypatch.setattr(remote_server, "_read_restart_record", read_record)
    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)
    for _ in range(3):
        reads.clear()
        remote_server._recover_restart_notifications()
        assert len(reads) <= 512, "the per-pass record-read budget must remain bounded"
    result = original_read(pending["restart_id"])
    assert result["state"] == "completed"
    assert result["notification"]["state"] == "delivered"
    assert len(requests) == 1
    assert requests[0]["publication_id"] == "restart:pending"


def test_restart_result_notification_falls_back_for_older_workbench(monkeypatch):
    captured = []

    def forward(**kwargs):
        payload = json.loads(kwargs["body_bytes"].decode("utf-8"))
        captured.append(payload)
        if len(captured) == 1:
            return 400, b'{"ok":false,"error":"message_key is not supported"}', {}
        return 200, b'{"ok":true,"chat_id":123}', {}

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)

    result = remote_server._notify_restart_result(
        agent="agent1",
        record={
            "state": "failed",
            "target_instance": "HASHI4",
            "phase": "terminal_verification",
            "evidence": {"old_pid_exited": True, "new_pid_alive": False},
        },
    )

    assert result == {"state": "delivered", "agent": "agent1", "chat_id": 123}
    assert captured[0]["message_key"] == "api.restart.failed_detail"
    assert "text" in captured[1]
    assert "HASHI4" in captured[1]["text"]
    assert "new process is not alive" in captured[1]["text"]


def test_hashi_rescue_reboot_prefers_hot_reboot_without_fallback(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(
        "remote.api.server._request_workbench_reboot",
        lambda **_kwargs: (200, {"ok": True, "action": "reboot_min"}),
    )
    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: pytest.fail("healthy Workbench must not trigger hard recovery"),
    )

    response = client.post(
        "/control/hashi/reboot",
        json={"agent": "zhaojun", "mode": "min", "reason": "test"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["hot_reboot_requested"] is True
    assert body["fallback_restart_launched"] is False


def test_hashi_rescue_reboot_can_recover_when_workbench_is_unreachable(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)

    def unavailable(**_kwargs):
        raise ConnectionError("Workbench timed out")

    monkeypatch.setattr("remote.api.server._request_workbench_reboot", unavailable)
    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: {
            "pid": 6262,
            "command": [str(tmp_path / "bin" / "bridge-u.sh"), "--force"],
            "log_path": str(tmp_path / "logs" / "remote_rescue_hashi_restart.log"),
            "launcher_kind": "bridge-u.sh",
            "platform": "linux",
        },
    )

    response = client.post(
        "/control/hashi/reboot",
        json={"agent": "zhaojun", "mode": "min", "reason": "stuck core"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["hot_reboot_requested"] is False
    assert body["fallback_restart_launched"] is True
    assert body["pid"] == 6262
    audit_path = tmp_path / "logs" / "remote_rescue_audit.jsonl"
    record = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["operation"] == "reboot"
    assert record["agent"] == "zhaojun"
    assert record["mode"] == "min"
    assert record["fallback_used"] is True


def test_protocol_status_reports_dynamic_rescue_capabilities(tmp_path):
    protocol = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={
            "instance_id": "HASHI_TEST",
            "remote_supervisor": {"mode": "supervised", "source": "test"},
        },
        peer_registry=None,
        workbench_port=1,
        local_capabilities=build_default_capabilities(rescue_start_enabled=True),
    )
    app = create_app(
        {"instance_id": "HASHI_TEST"},
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=True),
        TerminalExecutor(max_allowed_level=AuthLevel.L3_RESTART),
        protocol_manager=protocol,
        hashi_root=str(tmp_path),
        workbench_port=1,
    )
    client = TestClient(app)

    response = client.get("/protocol/status")

    assert response.status_code == 200
    body = response.json()
    assert "rescue_control" in body["capabilities"]
    assert "rescue_start" in body["capabilities"]
    assert body["rescue_start_enabled"] is True
    assert body["remote_supervisor"]["mode"] == "supervised"


def test_protocol_status_reports_fixed_lifecycle_available_at_l2(tmp_path):
    protocol = ProtocolManager(
        hashi_root=tmp_path,
        instance_info={"instance_id": "HASHI_TEST"},
        peer_registry=None,
        workbench_port=1,
        local_capabilities=build_default_capabilities(rescue_start_enabled=False),
    )
    app = create_app(
        {"instance_id": "HASHI_TEST"},
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=True),
        TerminalExecutor(max_allowed_level=AuthLevel.L2_WRITE),
        protocol_manager=protocol,
        hashi_root=str(tmp_path),
        workbench_port=1,
    )
    client = TestClient(app)

    response = client.get("/protocol/status")

    assert response.status_code == 200
    body = response.json()
    assert body["rescue_start_enabled"] is True
    assert body["rescue_start_requirement"] == "authenticated_instance_control"
    assert "rescue_start" not in body["capabilities"]

@pytest.mark.parametrize("system", ["Windows", "Linux"])
def test_restart_launch_fences_inherited_instance_and_closes_stdin(tmp_path, monkeypatch, system):
    _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    monkeypatch.setattr(remote_server.platform, "system", lambda: system)
    monkeypatch.setenv("BRIDGE_HOME", "/another-instance")
    monkeypatch.setenv("BRIDGE_CODE_ROOT", "/another-program")
    monkeypatch.setenv("PYTHONPATH", "/another-runtime")
    captured = {}

    def launch(command, **kwargs):
        captured.update(kwargs)
        return type("Process", (), {"pid": 123})()

    monkeypatch.setattr(remote_server.subprocess, "Popen", launch)
    remote_server._launch_hashi_process(["fixed-launcher"], log_name="restart.log")
    assert captured["env"]["BRIDGE_HOME"] == str(tmp_path)
    assert captured["env"]["BRIDGE_CODE_ROOT"] == str(tmp_path)
    assert captured["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert "PYTHONPATH" not in captured["env"]
    assert captured["stdin"] == remote_server.subprocess.DEVNULL
    assert captured["close_fds"] is True
    if system == "Linux":
        assert captured["start_new_session"] is True


@pytest.mark.parametrize(
    "qualified,observed_digest,observe_in_poll",
    [(True, digest, polling) for digest in
     ("sha256:new-dependencies", "sha256:unexpected-dependencies", None)
     for polling in (False, True)] + [(False, None, False)],
)
def test_restart_qualifies_target_before_cutover_and_verifies_that_contract(tmp_path, monkeypatch, qualified, observed_digest, observe_in_poll):
    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    target = {
        "python": "3.12.13", "platform_abi": ".cp312-test",
        "core_api": 3, "function_api": 3, "worker_model": "per-agent-process",
        "worker_protocol": 1, "generation_schema": 2,
        "dependency_digest": "sha256:new-dependencies", "core_source_digest": "sha256:qualified-core",
    }
    before = {
        "hashi_running": True, "pid": 4141, "pid_alive": True,
        "workbench_health": {"ok": True, "ready": True, "instance_id": "HASHI_TEST",
                            "runtime": {**target, "core_source_digest": "sha256:old-core",
                                        "dependency_digest": "sha256:old-dependencies"},
                            "shared_functions": {"generation_id": "sha256:old"}},
    }
    actual = {**target, "dependency_digest": observed_digest}
    if observed_digest is None:
        actual.pop("dependency_digest")
    after = {
        **before, "pid": 6161,
        "workbench_health": {**before["workbench_health"], "runtime": actual,
                            "shared_functions": {"generation_id": "sha256:new"}},
    }
    launches = []
    def qualify():
        if not qualified:
            raise ValueError("Selected runtime failed qualification")
        return target
    def launch():
        # Expectation must already be durable before any stop/start action.
        receipts = list((tmp_path / "state" / "restarts").glob("*.json"))
        record = json.loads(receipts[0].read_text(encoding="utf-8"))
        launches.append(record["expected"]["runtime_version"])
        return {"pid": 5252, "command": ["fixed-launcher"], "log_path": "restart.log"}
    states = iter([before, before, after] if observe_in_poll else [before, after])
    monkeypatch.setattr(remote_server, "_hashi_control_status", lambda: next(states, after))
    monkeypatch.setattr(remote_server, "_qualified_restart_runtime", qualify, raising=False)
    monkeypatch.setattr(remote_server, "_restart_hashi_process", launch)
    monkeypatch.setattr(remote_server, "_process_exists", lambda pid: pid == 6161)
    monkeypatch.setattr(remote_server, "RESTART_VERIFICATION_TIMEOUT_SECONDS", 1 if observe_in_poll else 0)
    response = client.post("/control/hashi/restart", json={"target_instance": "HASHI_TEST"})
    body = response.json()
    if qualified:
        matches = observed_digest == target["dependency_digest"]
        assert response.status_code == (200 if matches else 503)
        assert launches == [target]
        assert body["expected"]["runtime_version"] == target
        evidence = body["evidence"]
        assert evidence["runtime_version_verified"] is matches
        assert body["state"] == ("completed" if matches else "failed")
        assert evidence["runtime_contract_mismatches"] == ([] if matches else ["dependency_digest"])
        assert all(evidence[key] is True for key in [
            "old_pid_exited", "new_pid_alive", "new_pid_differs", "backend_health_ok",
            "instance_matches", "generation_verified",
        ])
        durable = client.get(f"/control/hashi/restarts/{body['restart_id']}").json()
        assert durable["state"] == body["state"]
        assert durable["expected"]["runtime_version"] == target
        assert durable["evidence"] == evidence
        assert body["evidence"]["runtime_version_changed"] is True
        assert body["status_before"]["workbench_health"]["runtime"]["core_source_digest"] == "sha256:old-core"
    else:
        assert response.status_code == 500
        assert launches == []
        assert body["phase"] == "runtime_qualification"
        assert body["state"] == "failed"
# HASHI-Fingerprint: hfp_7dd00655d44449dcbb5b515413342b48


DEGRADED_STARTUP = {
    "phase": "degraded",
    "ready": False,
    "degraded": True,
    "services_ready": True,
    "ready_agents": 1,
    "failed_agents": 1,
    "total": 2,
    "agent_states": {"haruka": "online", "hashiko": "failed"},
    "issues": [{"code": "agent_startup_failed", "severity": "warning"}],
}

READY_STARTUP = {
    "phase": "ready",
    "ready": True,
    "degraded": False,
    "services_ready": True,
    "ready_agents": 2,
    "failed_agents": 0,
    "total": 2,
    "agent_states": {"haruka": "online", "hashiko": "online"},
}


def _health(startup, *, instance="HASHI_TEST"):
    return {
        "ok": True,
        "ready": bool(startup.get("ready")),
        "degraded": bool(startup.get("degraded")),
        "status": startup["phase"],
        "instance_id": instance,
        "runtime": {"core_api": "4", "function_api": "4"},
        "shared_functions": {"generation_id": "sha256:abc"},
        "startup": dict(startup),
    }


def _running_status(pid, health):
    return {
        "ok": True,
        "state": "running",
        "hashi_running": True,
        "pid": pid,
        "pid_alive": True,
        "workbench_health": health,
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (_running_status(6161, _health(READY_STARTUP)), (True, "ready")),
        (
            _running_status(6161, _health(DEGRADED_STARTUP)),
            (True, "degraded_agents_failed"),
        ),
        (
            _running_status(
                6161,
                _health({**READY_STARTUP, "phase": "starting_services", "ready": False,
                         "services_ready": False}),
            ),
            (False, "local_services_not_ready"),
        ),
        (
            {"ok": True, "state": "offline", "hashi_running": False, "pid": None,
             "pid_alive": False, "workbench_health": None},
            (False, "backend_unavailable"),
        ),
        (
            _running_status(6161, {"ok": False, "ready": False}),
            (False, "backend_unhealthy"),
        ),
    ],
)
def test_restart_backend_health_accepts_every_finished_startup_state(status, expected):
    assert remote_server._restart_backend_health(status) == expected


def test_degraded_cold_restart_completes_without_waiting_for_failed_agents(
    tmp_path, monkeypatch
):
    """A finished startup with one failed Agent is a restart, not a timeout.

    Regression for HASHI6 2026-12-04: the new process was serving within 5.8s
    (Backend API 200 OK, one Agent degraded) yet terminal_verification waited
    the full 300s and then reported that the Backend API never became ready.
    """

    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    before = _running_status(4141, _health(READY_STARTUP))
    after = _running_status(6161, _health(DEGRADED_STARTUP))
    calls = {"count": 0}

    def status():
        # The first read is the pre-restart baseline; every later poll sees the
        # finished degraded startup, exactly like a real restart observer.
        calls["count"] += 1
        return before if calls["count"] == 1 else after
    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: {
            "pid": 6161,
            "command": [str(tmp_path / "bin" / "bridge-u.sh"), "--force"],
            "log_path": str(tmp_path / "logs" / "remote_rescue_hashi_restart.log"),
            "launcher_kind": "bridge-u.sh",
            "platform": "linux",
        },
    )
    monkeypatch.setattr("remote.api.server._hashi_control_status", status)
    monkeypatch.setattr("remote.api.server._process_exists", lambda pid: pid == 6161)
    # Bound the wait so a regression fails in this test instead of stalling it
    # for the production 300s verification timeout.
    monkeypatch.setattr("remote.api.server.RESTART_VERIFICATION_TIMEOUT_SECONDS", 0.2)
    sleep_calls = []

    async def fake_sleep(*args, **_kwargs):
        sleep_calls.append(args)

    monkeypatch.setattr("remote.api.server.asyncio.sleep", fake_sleep)

    response = client.post(
        "/control/hashi/restart",
        json={
            "reason": "cold restart of a degraded instance",
            "target_instance": "HASHI_TEST",
            "requester_agent": "haruka",
            "request_source": "telegram",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "completed"
    assert body["ok"] is True
    assert body["error"] is None
    assert body["evidence"]["backend_health_ok"] is True
    assert body["evidence"]["backend_health_state"] == "degraded_agents_failed"
    assert body["degraded"] == {"ready": "1", "total": "2", "failed": "hashiko"}
    # The terminal state ends the wait; no verification polls and no 300s stall.
    assert sleep_calls == []
    _stage, reason = remote_server._restart_failure_notice(body)
    assert "did not become ready" not in reason

    receipt = client.get(f"/control/hashi/restarts/{body['restart_id']}")
    assert receipt.status_code == 200
    assert receipt.json()["state"] == "completed"
    assert receipt.json()["degraded"]["failed"] == "hashiko"


def test_cold_restart_still_reports_a_real_readiness_failure(tmp_path, monkeypatch):
    """An unreachable Backend API keeps the honest readiness failure."""

    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    before = _running_status(4141, _health(READY_STARTUP))
    unreachable = {
        "ok": True,
        "state": "offline",
        "hashi_running": False,
        "pid": None,
        "pid_alive": False,
        "workbench_health": None,
    }
    calls = {"count": 0}

    def status():
        calls["count"] += 1
        return before if calls["count"] == 1 else unreachable
    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: {
            "pid": 5252,
            "command": [str(tmp_path / "bin" / "bridge-u.sh"), "--force"],
            "log_path": str(tmp_path / "logs" / "remote_rescue_hashi_restart.log"),
            "launcher_kind": "bridge-u.sh",
            "platform": "linux",
        },
    )
    monkeypatch.setattr("remote.api.server._hashi_control_status", status)
    monkeypatch.setattr("remote.api.server._process_exists", lambda pid: False)
    monkeypatch.setattr("remote.api.server.RESTART_VERIFICATION_TIMEOUT_SECONDS", 0.0)

    response = client.post(
        "/control/hashi/restart",
        json={
            "reason": "cold restart with an unreachable Backend API",
            "target_instance": "HASHI_TEST",
            "requester_agent": "haruka",
            "request_source": "telegram",
        },
    )

    assert response.status_code == 503
    body = response.json()
    assert body["state"] == "failed"
    assert body["ok"] is False
    assert body["error"] == "restart_terminal_verification_failed"
    assert body["evidence"]["backend_health_ok"] is False
    assert body["evidence"]["backend_health_state"] == "backend_unavailable"
    assert "degraded" not in body
    stage, reason = remote_server._restart_failure_notice(body)
    assert stage == "terminal verification"
    assert "the local Backend API and services did not become ready" in reason


def test_degraded_restart_notice_names_the_agents_that_failed(monkeypatch):
    captured = {}

    def forward(**kwargs):
        captured.update(json.loads(kwargs["body_bytes"].decode("utf-8")))
        return 200, b'{"ok":true}', {}

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)
    record = {
        "state": "completed",
        "target_instance": "HASHI6",
        "phase": "completed",
        "evidence": {"backend_health_ok": True, "new_pid": 6161},
        "lifecycle_timing": {"total_ms": 73250.0, "finished": True},
        "status": {"workbench_health": {"startup": dict(DEGRADED_STARTUP)}},
    }

    result = remote_server._notify_restart_result(agent="haruka", record=record)

    assert result["state"] == "delivered"
    assert captured["message_key"] == "api.restart.completed_degraded"
    assert captured["message_args"] == {
        "instance": "HASHI6",
        "duration_ms": 73250.0,
        "ready": "1",
        "total": "2",
        "failed": "hashiko",
    }
    text = remote_server._restart_notice_fallback_text(
        captured["message_key"], captured["message_args"]
    )
    assert "1m 13s" in text and "1/2" in text and "hashiko" in text
    assert "degraded" not in record, "a notice must not rewrite the receipt"


def test_connector_warnings_without_a_failed_agent_keep_the_plain_success_notice(
    monkeypatch,
):
    captured = {}

    def forward(**kwargs):
        captured.update(json.loads(kwargs["body_bytes"].decode("utf-8")))
        return 200, b'{"ok":true}', {}

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)
    record = {
        "state": "completed",
        "target_instance": "HASHI6",
        "evidence": {"backend_health_ok": True, "new_pid": 6161},
        "status": {
            "workbench_health": {
                "startup": {
                    "phase": "degraded",
                    "services_ready": True,
                    "ready_agents": 2,
                    "failed_agents": 0,
                    "total": 2,
                    "issues": [{"code": "remote_already_running_degraded"}],
                }
            }
        },
    }

    remote_server._notify_restart_result(agent="haruka", record=record)

    assert captured["message_key"] == "api.restart.completed"
    assert captured["message_args"] == {"instance": "HASHI6", "ready": "2", "total": "2"}


# The backend preflight can refuse an Agent before any Worker starts (missing
# CLI, unusable provider credentials).  StartupManager records those in
# `skipped_agents` and keeps them out of `agent_states`/`failed_agents`/`total`,
# so the cold-restart verification has to count them itself or it reports a
# complete roster while an Agent stays unavailable.
SKIPPED_STARTUP = {
    "phase": "agents_degraded",
    "ready": False,
    "degraded": True,
    "services_ready": True,
    "ready_agents": 1,
    "failed_agents": 0,
    "total": 1,
    "agent_states": {"haruka": "online"},
    "skipped_agents": [
        ["hashiko", "backend transport unavailable: CLI missing"],
    ],
    "issues": [{"code": "agent_backend_unavailable", "severity": "warning"}],
}


def test_restart_backend_health_counts_backend_preflight_skips():
    status = _running_status(6161, _health(SKIPPED_STARTUP))

    # A finished startup whose only missing Agent was skipped by the preflight
    # is a degraded restart, not a connector-warning-only one.
    assert remote_server._restart_backend_health(status) == (
        True,
        "degraded_agents_failed",
    )


def test_cold_restart_reports_an_agent_skipped_by_the_backend_preflight(
    tmp_path, monkeypatch
):
    """The skipped Agent is named in the receipt and in the notice.

    Round-2 review regression: `/api/health` served a degraded startup with
    `skipped_agents=[hashiko]`, `failed_agents=0` and `total=1`, so the old
    summary returned None, the receipt carried no `degraded`, and the notice
    fell back to the plain success copy.
    """

    client = _client(tmp_path, max_level=AuthLevel.L3_RESTART)
    before = _running_status(4141, _health(READY_STARTUP))
    after = _running_status(6161, _health(SKIPPED_STARTUP))
    calls = {"count": 0}

    def status():
        calls["count"] += 1
        return before if calls["count"] == 1 else after

    monkeypatch.setattr(
        "remote.api.server._restart_hashi_process",
        lambda: {
            "pid": 6161,
            "command": [str(tmp_path / "bin" / "bridge-u.sh"), "--force"],
            "log_path": str(tmp_path / "logs" / "remote_rescue_hashi_restart.log"),
            "launcher_kind": "bridge-u.sh",
            "platform": "linux",
        },
    )
    monkeypatch.setattr("remote.api.server._hashi_control_status", status)
    monkeypatch.setattr("remote.api.server._process_exists", lambda pid: pid == 6161)
    monkeypatch.setattr("remote.api.server.RESTART_VERIFICATION_TIMEOUT_SECONDS", 0.2)
    sleep_calls = []

    async def fake_sleep(*args, **_kwargs):
        sleep_calls.append(args)

    monkeypatch.setattr("remote.api.server.asyncio.sleep", fake_sleep)
    captured = {}

    def forward(**kwargs):
        captured.update(json.loads(kwargs["body_bytes"].decode("utf-8")))
        return 200, b'{"ok":true}', {}

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)

    response = client.post(
        "/control/hashi/restart",
        json={
            "reason": "cold restart with a preflight-skipped agent",
            "target_instance": "HASHI_TEST",
            "requester_agent": "haruka",
            "notify_agent": "haruka",
            "request_source": "telegram",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "completed"
    assert body["ok"] is True
    assert body["evidence"]["backend_health_ok"] is True
    assert body["evidence"]["backend_health_state"] == "degraded_agents_failed"
    assert body["degraded"] == {"ready": "1", "total": "2", "failed": "hashiko"}
    # The finished startup ends the wait: no response found the Agent missing
    # late, so nothing we would report as "did not become ready".
    assert sleep_calls == []
    assert body["notification"]["state"] == "delivered"
    assert captured["message_key"] == "api.restart.completed_degraded"
    assert captured["message_args"] == {
        "instance": "HASHI_TEST",
        "duration_ms": body["lifecycle_timing"]["total_ms"],
        "ready": "1",
        "total": "2",
        "failed": "hashiko",
    }

    receipt = client.get(f"/control/hashi/restarts/{body['restart_id']}")
    assert receipt.status_code == 200
    assert receipt.json()["state"] == "completed"
    assert receipt.json()["degraded"] == {
        "ready": "1",
        "total": "2",
        "failed": "hashiko",
    }


def test_a_skipped_agent_already_in_the_roster_is_not_counted_twice():
    startup = {
        **SKIPPED_STARTUP,
        "agent_states": {"haruka": "online", "hashiko": "failed"},
        "failed_agents": 1,
        "total": 2,
    }
    record = {
        "state": "completed",
        "target_instance": "HASHI6",
        "evidence": {"backend_health_ok": True, "new_pid": 6161},
        "status": {"workbench_health": {"startup": startup}},
    }

    assert remote_server._restart_degraded_summary(record) == {
        "ready": "1",
        "total": "2",
        "failed": "hashiko",
    }
