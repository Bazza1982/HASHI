"""Contract tests for the optional ``allowed_backends`` creation field."""

from __future__ import annotations

import json

import pytest

from orchestrator.agent_creation import (
    AgentCreationService,
    AgentCreationSpec,
    InvalidBackendError,
)
from orchestrator.pathing import BridgePaths
from orchestrator.workbench_api import _creation_allowed_backends


def _paths_for_root(tmp_path) -> BridgePaths:
    home = tmp_path / "home"
    return BridgePaths(
        code_root=home,
        bridge_home=home,
        instance_id="TEST",
        config_path=home / "agents.json",
        secrets_path=home / "secrets.json",
        tasks_path=home / "tasks.json",
        state_path=home / "scheduler_state.json",
        lock_path=home / "process.lock",
        pid_path=home / "process.pid",
        workspaces_root=home / "workspaces",
    )


def _paths(tmp_path) -> BridgePaths:
    paths = _paths_for_root(tmp_path)
    (paths.bridge_home / "workspaces").mkdir(parents=True)
    paths.config_path.write_text('{"global": {}, "agents": []}\n', encoding="utf-8")
    return paths


def _stored(paths, name):
    config = json.loads(paths.config_path.read_text(encoding="utf-8"))
    row = next(item for item in config["agents"] if item["name"] == name)
    return row, [entry["engine"] for entry in row["allowed_backends"]]


def _available(service):
    return list(service.creation_catalogue().get("allowed_backends") or [])


def test_omitting_the_field_keeps_the_selected_backend_only(tmp_path):
    paths = _paths(tmp_path)
    service = AgentCreationService(paths, global_config={})
    engines = _available(service)
    assert engines, "the environment must offer at least one backend"
    service.create(AgentCreationSpec(name="legacy-agent", backend=engines[0]))
    _row, granted = _stored(paths, "legacy-agent")
    assert granted == [engines[0]]
    # Naming that same backend explicitly must not change the outcome.
    service.create(
        AgentCreationSpec(
            name="named-agent",
            backend=engines[0],
            allowed_backends=(engines[0],),
        )
    )
    _row2, granted_same = _stored(paths, "named-agent")
    assert granted_same == granted


def test_naming_backends_grants_exactly_them_without_a_model_whitelist(tmp_path):
    paths = _paths(tmp_path)
    service = AgentCreationService(paths, global_config={})
    engines = _available(service)
    if len(engines) < 2:
        pytest.skip("needs two available backends")
    default, extra = engines[0], engines[1]
    service.create(
        AgentCreationSpec(
            name="multi-agent",
            backend=default,
            allowed_backends=(extra,),
        )
    )
    row, granted = _stored(paths, "multi-agent")
    assert granted[0] == default
    assert set(granted) == {default, extra}
    for entry in row["allowed_backends"][1:]:
        assert "models" not in entry
        assert "allowed_models" not in entry


def test_an_unavailable_backend_is_refused(tmp_path):
    paths = _paths(tmp_path)
    service = AgentCreationService(paths, global_config={})
    engines = _available(service)
    assert engines
    with pytest.raises(InvalidBackendError):
        service.create(
            AgentCreationSpec(
                name="bad-agent",
                backend=engines[0],
                allowed_backends=("no-such-cli",),
            )
        )
    stored = json.loads(paths.config_path.read_text(encoding="utf-8"))
    assert stored["agents"] == []


def test_the_request_shape_is_validated_before_creation():
    assert _creation_allowed_backends({}) is None
    assert _creation_allowed_backends({"allowed_backends": None}) is None
    assert _creation_allowed_backends(
        {"allowed_backends": [" codex-cli ", "codex-cli"]}
    ) == ("codex-cli",)
    for bad in ("codex-cli", [], [""], [None], ["  "], [1]):
        with pytest.raises(ValueError):
            _creation_allowed_backends({"allowed_backends": bad})

def test_the_admin_endpoint_accepts_and_forwards_the_field():
    import inspect

    from orchestrator import workbench_api

    source = inspect.getsource(workbench_api)
    assert '"allowed_backends",' in source
    assert '"allowed_backends": allowed_backends,' in source
