"""Agent-directory honesty: name the real fault instead of faking success.

Stage 2 of the remote-access theme: an unreadable agents.json must never be
reported as ``core_offline``, as an empty agent list, or as "no such agent".
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from remote.api.server import create_app
from remote.protocol_manager import ProtocolManager
from remote.security.pairing import PairingManager
from remote.security.shared_token import build_auth_headers
from remote.terminal.executor import TerminalExecutor
from tools import hchat_send

LOCAL_INSTANCE = "HASHI3"


def _bare_manager(tmp_path: Path, *, core_online: bool) -> ProtocolManager:
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": LOCAL_INSTANCE}
    manager._core_online = lambda: core_online
    return manager


def _deny_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(self, *args, **kwargs):
        raise PermissionError(13, "Access is denied", str(self))

    monkeypatch.setattr(Path, "read_bytes", _raise)


def _directory_state(manager: ProtocolManager) -> dict:
    return ProtocolManager.get_local_agent_directory_state(manager)


def test_permission_error_is_config_unreadable_not_core_offline(tmp_path, monkeypatch):
    (tmp_path / "agents.json").write_text(json.dumps({"agents": []}), encoding="utf-8")
    manager = _bare_manager(tmp_path, core_online=True)
    _deny_reads(monkeypatch)

    snapshot = ProtocolManager.get_local_agents_snapshot(manager)
    state = _directory_state(manager)

    assert snapshot == []
    assert state["directory_state"] == "config_unreadable"
    assert state["directory_state"] != "core_offline"
    assert state["error_code"] == "permission_denied"
    assert state["retryable"] is True


def test_missing_agents_json_is_config_missing_when_core_answers(tmp_path):
    manager = _bare_manager(tmp_path, core_online=True)

    ProtocolManager.get_local_agents_snapshot(manager)
    state = _directory_state(manager)

    assert state["directory_state"] == "config_missing"
    assert state["error_code"] == "missing"
    assert state["directory_state"] != "core_offline"


def test_core_offline_stays_reserved_for_no_data_at_all(tmp_path):
    manager = _bare_manager(tmp_path, core_online=False)

    ProtocolManager.get_local_agents_snapshot(manager)
    state = _directory_state(manager)

    assert state["directory_state"] == "core_offline"
    assert "error_code" not in state


def test_readable_directory_keeps_legacy_states_for_old_peers(tmp_path):
    (tmp_path / "agents.json").write_text(
        json.dumps({"agents": [{"name": "lily", "is_active": True}]}), encoding="utf-8"
    )

    fresh_manager = _bare_manager(tmp_path, core_online=True)
    ProtocolManager.get_local_agents_snapshot(fresh_manager)
    assert _directory_state(fresh_manager)["directory_state"] == "fresh"

    stale_manager = _bare_manager(tmp_path, core_online=False)
    ProtocolManager.get_local_agents_snapshot(stale_manager)
    assert _directory_state(stale_manager)["directory_state"] == "stale"


def test_directory_read_failure_warns_once_per_window(tmp_path, monkeypatch, caplog):
    (tmp_path / "agents.json").write_text(json.dumps({"agents": []}), encoding="utf-8")
    manager = _bare_manager(tmp_path, core_online=True)
    _deny_reads(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="remote.protocol_manager"):
        for _ in range(3):
            ProtocolManager.get_local_agents_snapshot(manager)

    warnings = [
        record for record in caplog.records if "Agent directory unreadable" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "permission_denied" in warnings[0].getMessage()

    for entry in manager._directory_alert_state.values():
        entry["last_logged_at"] = 0.0
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="remote.protocol_manager"):
        ProtocolManager.get_local_agents_snapshot(manager)

    warnings = [
        record for record in caplog.records if "Agent directory unreadable" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "suppressed_since_last_warning=2" in warnings[0].getMessage()


def _message_payload(*, to_agent: str = "ghost") -> dict:
    return {
        "message_type": "agent_message",
        "message_id": "wire-directory-1",
        "idempotency_key": "hchat:wire-directory-1",
        "originated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "conversation_id": "conv-directory-1",
        "from_instance": "HASHI1",
        "from_agent": "sender",
        "to_instance": LOCAL_INSTANCE,
        "to_agent": to_agent,
        "body": {"text": "hello"},
        "ttl": 8,
        "route_trace": ["HASHI1"],
    }


def _message_manager(tmp_path: Path, *, directory_state: str) -> ProtocolManager:
    (tmp_path / "agents.json").write_text(json.dumps({"agents": []}), encoding="utf-8")
    manager = ProtocolManager.__new__(ProtocolManager)
    manager._hashi_root = tmp_path
    manager._instance_info = {"instance_id": LOCAL_INSTANCE}
    manager._max_allowed_ttl = 8
    manager._inflight = {}
    manager._inflight_path = tmp_path / "inflight.json"
    manager._peer_registry = None
    manager.get_local_agents_snapshot = lambda: []
    manager._save_inflight = lambda: None
    manager._agent_snapshot_meta = {
        "version": "",
        "directory_state": directory_state,
        "updated_at": int(time.time()),
    }
    return manager


@pytest.mark.parametrize(
    "directory_state", ["config_unreadable", "config_missing", "core_offline"]
)
def test_protocol_message_reports_directory_fault_instead_of_404(
    tmp_path, directory_state
):
    manager = _message_manager(tmp_path, directory_state=directory_state)

    status, result = asyncio.run(manager.handle_protocol_message(_message_payload()))

    assert status == 503
    body = result["body"]
    assert body["code"] == "directory_unavailable"
    assert body["retryable"] is True
    assert body["details"]["directory_state"] == directory_state


def test_protocol_message_keeps_404_when_directory_is_readable(tmp_path):
    manager = _message_manager(tmp_path, directory_state="fresh")

    status, result = asyncio.run(manager.handle_protocol_message(_message_payload()))

    assert status == 404
    assert result["body"]["code"] == "target_agent_not_found"


class _DirectoryStub:
    def __init__(self, *, agents: list[dict], directory: dict):
        self._agents = agents
        self._directory = directory

    def get_local_agents_snapshot(self):
        return list(self._agents)

    def get_local_agent_directory_state(self):
        return dict(self._directory)

    def get_protocol_status(self):
        return {"protocol_version": "2.0", "capabilities": []}

    def get_peer_view(self, peer):
        return {"instance_id": peer.instance_id}

    def _local_network_profile(self):
        return {}

    def handle_handshake(self, payload: dict) -> dict:
        return {"status": "handshake_accept", "instance_id": "HASHI_LOCAL"}

    async def handle_protocol_message(self, payload: dict):
        return 202, {"ok": True}


class _PeerRegistryStub:
    def __init__(self):
        from types import SimpleNamespace

        self._peer = SimpleNamespace(instance_id="HASHI2")

    def get_peers(self):
        return [self._peer]


def _directory_client(tmp_path: Path, stub: _DirectoryStub) -> tuple[TestClient, str]:
    token = "shared-secret"
    (tmp_path / "secrets.json").write_text(
        json.dumps({"hashi_remote_shared_token": token}), encoding="utf-8"
    )
    app = create_app(
        {"instance_id": "HASHI_LOCAL", "display_name": "Local", "remote_port": 8766},
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=True),
        TerminalExecutor(),
        peer_registry=_PeerRegistryStub(),
        protocol_manager=stub,
        hashi_root=str(tmp_path),
        workbench_port=18800,
    )
    return TestClient(app), token


def _directory_headers(token: str) -> dict:
    return build_auth_headers(
        shared_token=token,
        method="GET",
        path="/protocol/directory",
        from_instance="HASHI2",
        body_bytes=b"",
        timestamp=int(time.time()),
        nonce="directory-honesty-1",
    )


def test_protocol_directory_returns_503_instead_of_empty_200(tmp_path):
    stub = _DirectoryStub(
        agents=[],
        directory={
            "version": "",
            "directory_state": "config_unreadable",
            "error_code": "permission_denied",
            "updated_at": 0,
        },
    )
    client, token = _directory_client(tmp_path, stub)

    response = client.get("/protocol/directory", headers=_directory_headers(token))

    assert response.status_code == 503
    body = response.json()
    assert body["ok"] is False
    assert body["error_code"] == "directory_unavailable"
    assert body["directory_state"] == "config_unreadable"
    assert body["directory_error_code"] == "permission_denied"
    assert body["retryable"] is True


def test_protocol_directory_marks_cached_answers_as_degraded(tmp_path):
    stub = _DirectoryStub(
        agents=[{"id": "local-agent"}],
        directory={
            "version": "v1",
            "directory_state": "stale",
            "error_code": "permission_denied",
            "updated_at": 0,
        },
    )
    client, token = _directory_client(tmp_path, stub)

    response = client.get("/protocol/directory", headers=_directory_headers(token))

    assert response.status_code == 200
    body = response.json()
    assert body["agents"] == [{"id": "local-agent"}]
    assert body["degraded"] is True
    assert body["agent_directory"]["error_code"] == "permission_denied"


class _FakeResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _http_error(url: str, status: int, payload: dict) -> HTTPError:
    return HTTPError(
        url,
        status,
        "error",
        {},
        io.BytesIO(json.dumps(payload).encode("utf-8")),
    )


def _install_token(monkeypatch):
    monkeypatch.setattr(hchat_send, "_shared_token_for_protocol", lambda: "token")
    monkeypatch.setattr(
        hchat_send,
        "_load_config",
        lambda: {"global": {"instance_id": "HASHI1"}},
    )


def test_hchat_marks_remote_directory_unavailable_and_explains(monkeypatch, capsys):
    _install_token(monkeypatch)

    def fake_urlopen(req, timeout=0):
        raise _http_error(
            req.full_url,
            503,
            {
                "ok": False,
                "error": "directory_unavailable",
                "error_code": "directory_unavailable",
                "directory_state": "config_unreadable",
                "directory_error_code": "permission_denied",
                "retryable": True,
            },
        )

    monkeypatch.setattr(hchat_send.urllib_request, "urlopen", fake_urlopen)
    diagnostics: list[dict] = []

    agents = hchat_send._load_remote_agents_live(
        {"remote_port": 8766, "host": "10.0.0.9"},
        instance_id="HASHI9",
        diagnostics=diagnostics,
    )

    assert agents == []
    assert diagnostics and diagnostics[0]["problem"] == "directory_unavailable"
    assert diagnostics[0]["directory_state"] == "config_unreadable"
    assert diagnostics[0]["error_code"] == "permission_denied"
    assert diagnostics[0]["instance_id"] == "HASHI9"

    assert hchat_send._report_remote_directory_faults("lily", diagnostics) is True
    err = capsys.readouterr().err
    assert "could not read its agent directory" in err
    assert "directory_state=config_unreadable" in err
    assert "error_code=permission_denied" in err
    assert "not 'agent not found'" in err


def test_hchat_keeps_legacy_peer_compatibility_when_directory_is_absent(monkeypatch):
    _install_token(monkeypatch)
    calls: list[str] = []

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        if req.full_url.endswith("/protocol/directory"):
            raise _http_error(req.full_url, 404, {"detail": "Not Found"})
        return _FakeResponse({"ok": True, "agents": [{"agent_name": "lily", "is_active": True}]})

    monkeypatch.setattr(hchat_send.urllib_request, "urlopen", fake_urlopen)
    diagnostics: list[dict] = []

    agents = hchat_send._load_remote_agents_live(
        {"remote_port": 8766, "host": "10.0.0.9"},
        instance_id="HASHI9",
        diagnostics=diagnostics,
    )

    assert agents == ["lily"]
    assert diagnostics == []
    assert any(url.endswith("/protocol/agents") for url in calls)


def test_hchat_records_degraded_directory_without_blocking_delivery(monkeypatch):
    _install_token(monkeypatch)

    def fake_urlopen(req, timeout=0):
        return _FakeResponse(
            {
                "ok": True,
                "agents": [{"agent_name": "Lily", "is_active": True}],
                "agent_directory": {
                    "directory_state": "stale",
                    "error_code": "permission_denied",
                },
            }
        )

    monkeypatch.setattr(hchat_send.urllib_request, "urlopen", fake_urlopen)
    diagnostics: list[dict] = []

    agents = hchat_send._load_remote_agents_live(
        {"remote_port": 8766, "host": "10.0.0.9"},
        instance_id="HASHI9",
        diagnostics=diagnostics,
    )

    assert agents == ["lily"]
    assert diagnostics and diagnostics[0]["problem"] == "directory_degraded"
    assert diagnostics[0]["error_code"] == "permission_denied"
