"""Contract tests for the optional ``allowed_backends`` creation field."""

from __future__ import annotations

import json

import pytest

from orchestrator.flexible_backend_registry import canonical_model_provider
from orchestrator.agent_creation import (
    AgentCreationService,
    AgentCreationSpec,
    InvalidBackendError,
)
from orchestrator.pathing import BridgePaths
from orchestrator.workbench_api import _creation_allowed_backends


def _paths_for_root(home):
    return BridgePaths(
        bridge_home=home,
        code_root=home / "code",
        instance_id="test",
        config_path=home / "agents.json",
        secrets_path=home / "secrets.json",
        tasks_path=home / "tasks.json",
        state_path=home / "scheduler_state.json",
        lock_path=home / "process.lock",
        pid_path=home / "process.pid",
        workspaces_root=home / "workspaces",
    )


def _paths(tmp_path):
    paths = _paths_for_root(tmp_path)
    (paths.bridge_home / "workspaces").mkdir(parents=True)
    paths.config_path.write_text('{"global": {}, "agents": []}\n', encoding="utf-8")
    return paths


def _provider_paths(tmp_path):
    """An instance whose creation catalogue offers HERV3 through one Provider."""

    paths = _paths_for_root(tmp_path)
    (paths.bridge_home / "workspaces").mkdir(parents=True)
    raw = {
        "global": {
            "her_providers": {
                "providers": {
                    "compute-a": {
                        "engine": "openrouter-api",
                        "api_key": "k",
                        "default_model": "m-a",
                        "models": ["m-a", "m-b"],
                        "label": "Compute A",
                    }
                }
            }
        },
        "agents": [],
    }
    paths.config_path.write_text(json.dumps(raw), encoding="utf-8")
    # The catalogue reads credentials from the secrets file, not inline keys.
    paths.secrets_path.write_text(json.dumps({"openrouter_key": "k"}), encoding="utf-8")
    return paths, raw["global"]


def _stored(paths, name):
    config = json.loads(paths.config_path.read_text(encoding="utf-8"))
    row = next(item for item in config["agents"] if item["name"] == name)
    return row, [entry["engine"] for entry in row["allowed_backends"]]


def _available(service):
    return list(service.creation_catalogue().get("allowed_backends") or [])


def _catalogue(service):
    return service.creation_catalogue().get("backends") or {}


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


def test_naming_backends_grants_exactly_them_with_the_catalogue_policy(tmp_path):
    paths = _paths(tmp_path)
    service = AgentCreationService(paths, global_config={})
    engines = _available(service)
    extra = next(engine for engine in engines if engine != engines[0])
    service.create(
        AgentCreationSpec(
            name="two-backends",
            backend=engines[0],
            allowed_backends=(engines[0], extra),
        )
    )
    row, granted = _stored(paths, "two-backends")
    assert granted == [engines[0], extra]
    catalogue = _catalogue(service)
    granted_row = next(item for item in row["allowed_backends"] if item["engine"] == extra)
    entry = catalogue[extra]
    # Every model the instance already allows stays reachable, with the
    # template's effort ranges and default model intact.
    models = [str(item) for item in entry.get("models") or () if str(item).strip()]
    if models:
        assert granted_row["models"] == models
    if entry.get("model_efforts"):
        assert granted_row["model_efforts"] == {
            key: list(value) for key, value in entry["model_efforts"].items()
        }
    if str(entry.get("default_model") or "").strip():
        assert granted_row["model"] == entry["default_model"]


def test_an_herv3_backend_can_be_granted_by_name(tmp_path):
    paths, global_config = _provider_paths(tmp_path)
    service = AgentCreationService(paths, global_config=global_config)
    engines = _available(service)
    assert "her-v3" in engines, "the fixture must offer HERV3 through a Provider"
    active = next(engine for engine in engines if engine != "her-v3")
    service.create(
        AgentCreationSpec(
            name="call-agent",
            backend=active,
            allowed_backends=(active, "her-v3"),
        )
    )
    row, granted = _stored(paths, "call-agent")
    assert granted == [active, "her-v2"]
    her = next(item for item in row["allowed_backends"] if item["engine"] == "her-v2")
    main = her["her_v2"]["main"]
    assert main, "HERV3 must resolve a Provider"
    assert main.get("provider") == "openrouter", "provider names the adapter"
    assert main.get("provider_id") == "compute-a", "provider_id names the configured Provider"
    assert main.get("model") == "m-a"


def test_an_unknown_backend_is_rejected_without_writing(tmp_path):
    paths = _paths(tmp_path)
    service = AgentCreationService(paths, global_config={})
    engines = _available(service)
    assert engines
    with pytest.raises(InvalidBackendError):
        service.create(
            AgentCreationSpec(
                name="bad-agent",
                backend=engines[0],
                allowed_backends=(engines[0], "no-such-backend"),
            )
        )
    config = json.loads(paths.config_path.read_text(encoding="utf-8"))
    assert config["agents"] == []


@pytest.mark.parametrize("value", ["codex-cli", [], [""], [None], [1]])
def test_shapes_the_endpoint_must_reject(value):
    with pytest.raises(ValueError):
        _creation_allowed_backends({"allowed_backends": value})


def test_the_admin_endpoint_accepts_and_forwards_the_field():
    import inspect

    from orchestrator import workbench_api

    source = inspect.getsource(workbench_api)
    assert '"allowed_backends",' in source
    assert '"allowed_backends": allowed_backends,' in source
def _mixed_provider_paths(tmp_path):
    """Two HERV3 Providers: the first has no credential, the second works."""

    paths = _paths_for_root(tmp_path)
    (paths.bridge_home / "workspaces").mkdir(parents=True)
    raw = {
        "global": {
            "her_providers": {
                "providers": {
                    "zz-no-key": {
                        "engine": "openrouter-api",
                        "default_model": "m-a",
                        "models": ["m-a"],
                        "label": "No credential",
                    },
                    "compute-b": {
                        "engine": "ollama-api",
                        "default_model": "llama",
                        "models": ["llama"],
                        "label": "Local",
                    },
                }
            }
        },
        "agents": [],
    }
    paths.config_path.write_text(json.dumps(raw), encoding="utf-8")
    return paths, raw["global"]


def test_the_granted_herv3_provider_is_one_the_catalogue_marks_available(tmp_path):
    """A Provider without credentials must not become the landed default."""

    paths, global_config = _mixed_provider_paths(tmp_path)
    service = AgentCreationService(paths, global_config=global_config)
    raw = json.loads(paths.config_path.read_text(encoding="utf-8"))
    _policy, _availability, view = service._creation_view(raw)
    providers = (view["backends"].get("her-v3") or {}).get("providers") or {}
    assert providers["zz-no-key"]["available"] is False
    assert providers["compute-b"]["available"] is True

    engines = _available(service)
    active = next(engine for engine in engines if engine != "her-v3")
    service.create(
        AgentCreationSpec(
            name="granted-agent",
            backend=active,
            allowed_backends=(active, "her-v3"),
        )
    )

    row, granted = _stored(paths, "granted-agent")
    assert granted == [active, "her-v2"]
    her = next(item for item in row["allowed_backends"] if item["engine"] == "her-v2")
    main = her["her_v2"]["main"]
    assert main["provider"] == "ollama", (
        "the adapter field must name the engine, not the Provider id"
    )
    assert main["provider_id"] == "compute-b", (
        "the landed default must follow the creation catalogue availability result"
    )
    assert main["model"] == "llama"

def _unauthenticated_provider_paths(tmp_path):
    """One HERV3 Provider, and it has no credential."""

    paths = _paths_for_root(tmp_path)
    (paths.bridge_home / "workspaces").mkdir(parents=True)
    raw = {
        "global": {
            "her_providers": {
                "providers": {
                    "zz-no-key": {
                        "engine": "openrouter-api",
                        "default_model": "m-a",
                        "models": ["m-a"],
                        "label": "No credential",
                    }
                }
            }
        },
        "agents": [],
    }
    paths.config_path.write_text(json.dumps(raw), encoding="utf-8")
    return paths, raw["global"]


def test_granting_herv3_without_an_authenticated_provider_is_rejected(tmp_path):
    """A Provider that cannot authenticate must fail the creation, not be stored."""

    paths, global_config = _unauthenticated_provider_paths(tmp_path)
    service = AgentCreationService(paths, global_config=global_config)
    with pytest.raises(InvalidBackendError) as caught:
        service.create(
            AgentCreationSpec(
                name="call-agent",
                backend="codex-cli",
                allowed_backends=("her-v3",),
            )
        )
    assert "Provider" in str(caught.value) or "provider" in str(caught.value)
    raw = json.loads(paths.config_path.read_text(encoding="utf-8"))
    assert raw["agents"] == [], "a refused grant must not write an Agent"


def _same_adapter_provider_paths(tmp_path):
    """Two Providers share the Ollama adapter; the template prefers the second."""

    paths = _paths_for_root(tmp_path)
    (paths.bridge_home / "workspaces").mkdir(parents=True)
    raw = {
        "global": {
            "agent_creation": {"template_agent": "seed", "grant_mode": "template"},
            "her_providers": {
                "providers": {
                    "compute-a": {
                        "engine": "ollama-api",
                        "default_model": "llama-a",
                        "models": ["llama-a"],
                        "label": "A",
                    },
                    "compute-b": {
                        "engine": "ollama-api",
                        "default_model": "llama-b",
                        "models": ["llama-b"],
                        "label": "B",
                    },
                }
            },
        },
        "agents": [
            {
                "name": "seed",
                "active_backend": "codex-cli",
                "allowed_backends": [
                    {
                        "engine": "codex-cli",
                        "default_model": "gpt-6-sol",
                        "models": ["gpt-6.1-sol"],
                    },
                    {
                        "engine": "her-v2",
                        "default_model": "llama-b",
                        "models": ["llama-a", "llama-b"],
                        "her_v2": {
                            "main": {
                                "provider": "ollama",
                                "provider_id": "compute-b",
                                "model": "llama-b",
                            }
                        },
                    },
                ],
            }
        ],
    }
    paths.config_path.write_text(json.dumps(raw), encoding="utf-8")
    return paths, raw["global"]


def test_a_same_adapter_template_default_keeps_the_landed_target(tmp_path):
    """The adapter field alone cannot tell two Providers of one adapter apart."""

    from orchestrator.her_v2.v3_config import HERv3ModelTarget

    paths, global_config = _same_adapter_provider_paths(tmp_path)
    service = AgentCreationService(paths, global_config=global_config)
    service.create(
        AgentCreationSpec(
            name="dual",
            backend="codex-cli",
            allowed_backends=["codex-cli", "her-v3"],
        )
    )
    row, _engines = _stored(paths, "dual")
    her = next(item for item in row["allowed_backends"] if item["engine"] == "her-v2")
    main = her["her_v2"]["main"]
    assert main["provider_id"] == "compute-b", (
        "the template default Provider must survive while the catalogue admits it"
    )
    assert main["provider"] == "ollama", "the adapter field names the engine"
    assert main["model"] == "llama-b", "the template default model must survive too"
    target = HERv3ModelTarget.from_mapping(main)
    assert target.provider == canonical_model_provider("ollama"), (
        "the runtime target resolves the adapter the row was checked against"
    )
    assert target.provider_id == "compute-b"
    assert target.model == "llama-b"
