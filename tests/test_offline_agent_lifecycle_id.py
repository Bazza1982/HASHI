"""Offline Agent projections must publish the persisted lifecycle identity.

The Workbench roster matches saved grouping seats by ``agent_lifecycle_id``.
A running Agent gets it from the Function Worker host projection, but an Agent
without a runtime (offline / failed / inactive / stopped / starting) fell back
to a hand-built dict that omitted the field, so the seat degraded to
``@unverified/<id>``: the saved seat showed up as an unnamed member and the
Agent itself was pushed into "ungrouped".
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.agent_directory import AgentDirectory
from orchestrator.agent_incarnation import lifecycle_id_from_config
from orchestrator.workbench_api import WorkbenchApiServer

LIFECYCLE = "1b3647ae9c4d4f0a9b7f2d5c8e1a3b6d"


class _Request:
    def __init__(self, *, query=None, headers=None):
        self.query = query or {}
        self.headers = headers or {}


def _agent_row(**overrides):
    row = {
        "name": "lily",
        "display_name": "Lily",
        "emoji": "🌸",
        "workspace_dir": "workspaces/lily",
        "type": "flex",
        "active_backend": "codex-cli",
        "allowed_backends": [{"engine": "codex-cli", "model": "gpt-5.6"}],
        "is_active": True,
    }
    row.update(overrides)
    return row


def _write_config(tmp_path: Path, row: dict) -> Path:
    path = tmp_path / "agents.json"
    path.write_text(
        json.dumps({"global": {}, "agents": [row]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def _server(tmp_path: Path, row: dict, *, orchestrator=None) -> WorkbenchApiServer:
    config_path = _write_config(tmp_path, row)
    global_config = SimpleNamespace(
        deployment_profile="personal",
        bridge_home=tmp_path,
        workbench_port=18800,
        project_root=tmp_path,
    )
    return WorkbenchApiServer(
        config_path=config_path,
        global_config=global_config,
        orchestrator=orchestrator,
    )


def _directory(tmp_path: Path, row: dict) -> AgentDirectory:
    config_path = _write_config(tmp_path, row)
    return AgentDirectory(
        config_path=config_path,
        capabilities_path=tmp_path / "agent_capabilities.json",
        runtimes=[],
    )


def _orchestrator_for(status: str):
    if status == "offline":
        return SimpleNamespace(runtimes=[])
    if status == "failed":
        return SimpleNamespace(
            runtimes=[],
            startup_status={
                "agent_states": {"lily": "failed"},
                "agent_reasons": {"lily": "Worker exited"},
            },
        )
    if status == "stopped":
        return SimpleNamespace(
            runtimes=[],
            agent_lifecycle=SimpleNamespace(manually_stopped_agents={"lily"}),
        )
    raise AssertionError(status)


@pytest.mark.parametrize("status", ["offline", "failed", "stopped"])
def test_an_agent_without_runtime_still_publishes_the_persisted_id(tmp_path, status):
    row = _agent_row(agent_lifecycle_id=LIFECYCLE)
    server = _server(tmp_path, row, orchestrator=_orchestrator_for(status))

    metadata = server._metadata_for_agent(row, None)

    assert metadata["status"] == status
    assert metadata["online"] is False
    assert metadata["agent_lifecycle_id"] == LIFECYCLE


def test_an_inactive_agent_still_publishes_the_persisted_id(tmp_path):
    row = _agent_row(is_active=False, agent_lifecycle_id=LIFECYCLE)
    server = _server(tmp_path, row)

    metadata = server._metadata_for_agent(row, None)

    assert metadata["status"] == "inactive"
    assert metadata["agent_lifecycle_id"] == LIFECYCLE


def test_a_legacy_nested_id_is_published_and_normalised(tmp_path):
    row = _agent_row(extra={"agent_lifecycle_id": LIFECYCLE.upper()})
    server = _server(tmp_path, row)

    metadata = server._metadata_for_agent(row, None)

    assert metadata["agent_lifecycle_id"] == LIFECYCLE


@pytest.mark.parametrize(
    "row_overrides",
    [
        {},
        {"agent_lifecycle_id": ""},
        {"agent_lifecycle_id": "lily-lc-1"},
        {"agent_lifecycle_id": None},
        {"extra": {"agent_lifecycle_id": "not-hex"}},
    ],
)
def test_a_configuration_without_a_valid_id_publishes_no_field(tmp_path, row_overrides):
    row = _agent_row(**row_overrides)
    server = _server(tmp_path, row)

    metadata = server._metadata_for_agent(row, None)

    # Omitted, never an empty string: the roster must fall back on its own
    # unverified label rather than treating "" as an identity.
    assert "agent_lifecycle_id" not in metadata


def test_online_metadata_keeps_the_worker_projection_when_the_row_lacks_one(tmp_path):
    worker_id = "a" * 32
    runtime = SimpleNamespace(
        name="lily",
        get_runtime_metadata=lambda: {
            "id": "lily",
            "name": "lily",
            "display_name": "Lily",
            "emoji": "🌸",
            "online": True,
            "status": "online",
            "engine": "codex-cli",
            "model": "gpt-5.6",
            "agent_lifecycle_id": worker_id,
        },
    )
    row = _agent_row()
    server = _server(tmp_path, row, orchestrator=SimpleNamespace(runtimes=[runtime]))

    metadata = server._metadata_for_agent(row, runtime)

    assert metadata["agent_lifecycle_id"] == worker_id


@pytest.mark.asyncio
async def test_the_agents_endpoint_returns_the_id_for_an_offline_agent(tmp_path):
    row = _agent_row(agent_lifecycle_id=LIFECYCLE)
    server = _server(tmp_path, row, orchestrator=_orchestrator_for("offline"))

    response = await server.handle_agents(_Request())

    agents = json.loads(response.text)["agents"]
    assert [agent["id"] for agent in agents] == ["lily"]
    assert agents[0]["status"] == "offline"
    assert agents[0]["agent_lifecycle_id"] == LIFECYCLE


def test_the_directory_fallback_matches_the_api(tmp_path):
    directory = _directory(tmp_path, _agent_row(agent_lifecycle_id=LIFECYCLE))

    metadata = directory.runtime_metadata("lily")

    assert metadata["status"] == "offline"
    assert metadata["agent_lifecycle_id"] == LIFECYCLE


def test_the_directory_fallback_omits_an_absent_id(tmp_path):
    directory = _directory(tmp_path, _agent_row())

    metadata = directory.runtime_metadata("lily")

    assert "agent_lifecycle_id" not in metadata


def test_the_helper_accepts_both_config_objects_and_raw_rows(tmp_path):
    row = _agent_row(agent_lifecycle_id=LIFECYCLE)

    assert lifecycle_id_from_config(row) == LIFECYCLE
    assert lifecycle_id_from_config(SimpleNamespace(extra={"agent_lifecycle_id": LIFECYCLE})) == LIFECYCLE
    assert lifecycle_id_from_config(SimpleNamespace(extra=None)) is None
    assert lifecycle_id_from_config(_agent_row()) is None


OTHER_LIFECYCLE = "d357d49e1a2b3c4d5e6f708192a3b4c5"
WORKER_LIFECYCLE = "a" * 32


@pytest.mark.parametrize(
    "row_overrides",
    [
        # Two different top-level / nested identities: the loader refuses the
        # pair, so neither may be published as this Agent's identity.
        {"agent_lifecycle_id": LIFECYCLE, "extra": {"agent_lifecycle_id": OTHER_LIFECYCLE}},
        # A valid top-level value next to a malformed nested one is just as
        # unusable: the loader rejects the row.
        {"agent_lifecycle_id": LIFECYCLE, "extra": {"agent_lifecycle_id": "not-hex"}},
        # A non-object ``extra`` cannot be reconciled with a top-level value.
        {"agent_lifecycle_id": LIFECYCLE, "extra": "not-an-object"},
    ],
)
def test_an_identity_the_loader_rejects_is_never_published(tmp_path, row_overrides):
    row = _agent_row(**row_overrides)
    server = _server(tmp_path, row, orchestrator=_orchestrator_for("offline"))
    directory = _directory(tmp_path, row)

    assert lifecycle_id_from_config(row) is None
    assert "agent_lifecycle_id" not in server._metadata_for_agent(row, None)
    assert "agent_lifecycle_id" not in directory.runtime_metadata("lily")


@pytest.mark.asyncio
async def test_the_endpoint_stays_usable_while_omitting_a_rejected_id(tmp_path):
    row = _agent_row(
        agent_lifecycle_id=LIFECYCLE,
        extra={"agent_lifecycle_id": OTHER_LIFECYCLE},
    )
    server = _server(tmp_path, row, orchestrator=_orchestrator_for("offline"))

    response = await server.handle_agents(_Request())

    agents = json.loads(response.text)["agents"]
    assert response.status == 200
    assert [agent["id"] for agent in agents] == ["lily"]
    assert agents[0]["status"] == "offline"
    assert "agent_lifecycle_id" not in agents[0]


def test_the_online_worker_identity_wins_over_the_config_value(tmp_path):
    runtime = SimpleNamespace(
        name="lily",
        get_runtime_metadata=lambda: {
            "id": "lily",
            "name": "lily",
            "online": True,
            "status": "online",
            "engine": "codex-cli",
            "model": "gpt-5.6",
            "agent_lifecycle_id": WORKER_LIFECYCLE,
        },
    )
    row = _agent_row(agent_lifecycle_id=LIFECYCLE)
    config_path = _write_config(tmp_path, row)
    server = _server(tmp_path, row, orchestrator=SimpleNamespace(runtimes=[runtime]))
    directory = AgentDirectory(
        config_path=config_path,
        capabilities_path=tmp_path / "agent_capabilities.json",
        runtimes=[runtime],
    )

    # The Worker was started with its own identity; the configuration must not
    # relabel a running Agent, and both projections must agree.
    assert server._metadata_for_agent(row, runtime)["agent_lifecycle_id"] == WORKER_LIFECYCLE
    assert directory.runtime_metadata("lily")["agent_lifecycle_id"] == WORKER_LIFECYCLE


def test_the_config_value_fills_in_when_the_worker_projection_omits_it(tmp_path):
    runtime = SimpleNamespace(
        name="lily",
        get_runtime_metadata=lambda: {
            "id": "lily",
            "name": "lily",
            "online": True,
            "status": "online",
        },
    )
    row = _agent_row(agent_lifecycle_id=LIFECYCLE)
    server = _server(tmp_path, row, orchestrator=SimpleNamespace(runtimes=[runtime]))

    assert server._metadata_for_agent(row, runtime)["agent_lifecycle_id"] == LIFECYCLE
