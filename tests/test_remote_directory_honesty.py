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


def _directory_client(
    tmp_path: Path, stub, *, raise_server_exceptions: bool = True
) -> tuple[TestClient, str]:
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
    return (
        TestClient(app, raise_server_exceptions=raise_server_exceptions),
        token,
    )


def _directory_headers(token: str, *, nonce: str = "directory-honesty-1") -> dict:
    return build_auth_headers(
        shared_token=token,
        method="GET",
        path="/protocol/directory",
        from_instance="HASHI2",
        body_bytes=b"",
        timestamp=int(time.time()),
        nonce=nonce,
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


class _DelegatingDirectory:
    """Drive the real ProtocolManager through the app's protocol-manager seam."""

    def __init__(self, manager: ProtocolManager):
        self._manager = manager

    def get_local_agents_snapshot(self):
        return self._manager.get_local_agents_snapshot()

    def get_local_agent_directory_state(self):
        return self._manager.get_local_agent_directory_state()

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


def _deny_stat(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail stat() on one path the way a denied agents.json does on Windows."""

    real_stat = Path.stat

    def _stat(self, *args, **kwargs):
        if self == target:
            raise PermissionError(13, "Access is denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat)


def test_protocol_directory_answers_503_when_stat_is_denied(tmp_path, monkeypatch):
    (tmp_path / "agents.json").write_text(json.dumps({"agents": []}), encoding="utf-8")
    manager = _bare_manager(tmp_path, core_online=True)
    _deny_stat(tmp_path / "agents.json", monkeypatch)
    client, token = _directory_client(
        tmp_path, _DelegatingDirectory(manager), raise_server_exceptions=False
    )

    response = client.get("/protocol/directory", headers=_directory_headers(token))

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error_code"] == "directory_unavailable"
    assert body["directory_state"] == "config_unreadable"
    assert body["directory_error_code"] == "permission_denied"
    assert body["retryable"] is True


def _deny_reads_of(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail reading one path the way a denied agents.json does on Windows."""

    real_read_text = Path.read_text

    def _read_text(self, *args, **kwargs):
        if self == target:
            raise PermissionError(13, "Access is denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _read_text)


def test_startup_reports_denied_agents_json_instead_of_raising(
    tmp_path, monkeypatch, caplog
):
    from remote import main as remote_main

    path = tmp_path / "agents.json"
    path.write_text(json.dumps({"agents": [{"name": "lily"}]}), encoding="utf-8")
    _deny_reads_of(path, monkeypatch)
    remote_main._AGENTS_CONFIG_ALERTS.clear()

    with caplog.at_level(logging.WARNING):
        first = remote_main._load_agents_config(tmp_path)
        second = remote_main._load_agents_config(tmp_path)

    assert first == {}
    assert second == {}
    warnings = [
        record
        for record in caplog.records
        if "agents.json could not be read" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "PermissionError" in warnings[0].getMessage()


def test_startup_treats_an_absent_agents_json_as_a_normal_first_run(
    tmp_path, caplog
):
    from remote import main as remote_main

    remote_main._AGENTS_CONFIG_ALERTS.clear()

    with caplog.at_level(logging.WARNING):
        result = remote_main._load_agents_config(tmp_path)

    assert result == {}
    assert not [
        record
        for record in caplog.records
        if "agents.json could not be read" in record.getMessage()
    ]


def test_corrupt_directory_structure_is_never_cached_as_fresh(tmp_path):
    (tmp_path / "agents.json").write_text(
        json.dumps({"agents": None}), encoding="utf-8"
    )
    manager = _bare_manager(tmp_path, core_online=True)
    client, token = _directory_client(tmp_path, _DelegatingDirectory(manager))

    responses = [
        client.get(
            "/protocol/directory",
            headers=_directory_headers(token, nonce=f"corrupt-structure-{index}"),
        )
        for index in range(2)
    ]

    for response in responses:
        assert response.status_code == 503, response.text
        body = response.json()
        assert body["directory_state"] == "config_unreadable"
        assert body["directory_error_code"] == "invalid_json"
        assert body["agents"] == []
    assert manager._last_agent_file_signature is None
    assert not getattr(manager, "_last_agent_snapshot_version", "")


def test_corrupt_directory_structure_projects_the_last_good_snapshot_as_stale(
    tmp_path,
):
    path = tmp_path / "agents.json"
    path.write_text(
        json.dumps({"agents": [{"name": "lily", "is_active": True}]}),
        encoding="utf-8",
    )
    manager = _bare_manager(tmp_path, core_online=True)
    assert [item["agent_name"] for item in ProtocolManager.get_local_agents_snapshot(manager)] == [
        "lily"
    ]

    path.write_text(json.dumps({"agents": None}), encoding="utf-8")
    snapshot = ProtocolManager.get_local_agents_snapshot(manager)

    assert [item["agent_name"] for item in snapshot] == ["lily"]
    assert snapshot[0]["directory_state"] == "stale"
    state = _directory_state(manager)
    assert state["directory_state"] == "stale"
    assert state["error_code"] == "invalid_json"


def test_agent_entry_without_a_name_is_reported_as_a_directory_fault(tmp_path):
    (tmp_path / "agents.json").write_text(
        json.dumps({"agents": [{"display_name": "nameless"}]}), encoding="utf-8"
    )
    manager = _bare_manager(tmp_path, core_online=True)

    assert ProtocolManager.get_local_agents_snapshot(manager) == []

    state = _directory_state(manager)
    assert state["directory_state"] == "config_unreadable"
    assert state["error_code"] == "invalid_json"


def test_cached_directory_still_warns_when_reads_become_denied(
    tmp_path, monkeypatch, caplog
):
    """A degraded-but-usable cache must not silence a live permission fault."""

    (tmp_path / "agents.json").write_text(
        json.dumps({"agents": [{"name": "lily", "is_active": True}]}), encoding="utf-8"
    )
    manager = _bare_manager(tmp_path, core_online=True)
    assert [
        item["agent_name"] for item in ProtocolManager.get_local_agents_snapshot(manager)
    ] == ["lily"]

    _deny_reads(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="remote.protocol_manager"):
        snapshots = [
            ProtocolManager.get_local_agents_snapshot(manager, refresh=True)
            for _ in range(3)
        ]

    for snapshot in snapshots:
        assert [item["agent_name"] for item in snapshot] == ["lily"]
        assert snapshot[0]["directory_state"] == "stale"
    state = _directory_state(manager)
    assert state["directory_state"] == "stale"
    assert state["error_code"] == "permission_denied"

    warnings = [
        record for record in caplog.records if "Agent directory unreadable" in record.getMessage()
    ]
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    message = warnings[0].getMessage()
    assert "permission_denied" in message
    assert "state=stale" in message


def test_directory_vanishing_after_a_good_read_is_reported(tmp_path, caplog):
    """A directory that existed and then disappeared is news, not a first run."""

    path = tmp_path / "agents.json"
    path.write_text(
        json.dumps({"agents": [{"name": "lily", "is_active": True}]}), encoding="utf-8"
    )
    manager = _bare_manager(tmp_path, core_online=True)
    ProtocolManager.get_local_agents_snapshot(manager)

    path.unlink()
    with caplog.at_level(logging.WARNING, logger="remote.protocol_manager"):
        snapshot = ProtocolManager.get_local_agents_snapshot(manager)

    assert [item["agent_name"] for item in snapshot] == ["lily"]
    state = _directory_state(manager)
    assert state["directory_state"] == "stale"
    assert state["error_code"] == "missing"
    warnings = [
        record for record in caplog.records if "Agent directory unreadable" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_first_run_without_a_directory_stays_quiet(tmp_path, caplog):
    """Nothing was ever readable, so there is no fault to announce yet."""

    manager = _bare_manager(tmp_path, core_online=True)

    with caplog.at_level(logging.WARNING, logger="remote.protocol_manager"):
        ProtocolManager.get_local_agents_snapshot(manager)

    assert _directory_state(manager)["directory_state"] == "config_missing"
    assert not [
        record for record in caplog.records if "Agent directory unreadable" in record.getMessage()
    ]
