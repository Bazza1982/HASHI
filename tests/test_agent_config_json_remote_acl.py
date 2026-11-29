"""agents.json/secrets.json keep the Remote runtime as a declared principal."""
from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from orchestrator import workbench_auth
from orchestrator.agent_config_json import write_agent_config_json
from orchestrator.config_json import read_config_json

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows DACL publication")

REMOTE_SID = "S-1-5-21-1111111111-2222222222-3333333333-1004"
SERVICE_SID = "S-1-5-21-1111111111-2222222222-3333333333-1005"
EXTRA_READER_SID = "S-1-5-21-1111111111-2222222222-3333333333-1006"

ROOT = Path(__file__).resolve().parent.parent
ORCHESTRATOR = ROOT / "orchestrator"

# Modules that publish the root Agent declaration. They must keep using the
# declaration policy; a raw write_config_json call silently strips the Remote
# reader from the new DACL.
AGENTS_JSON_WRITERS = (
    "config.py",
    "config_admin.py",
    "agent_incarnation.py",
    "agent_directory.py",
    "agent_deletion.py",
    "telegram_access.py",
    "telegram_credential.py",
    "telegram_owner.py",
    "workbench_api.py",
    "exchange_config.py",
    "her_provider_admin.py",
    "post_turn_registry.py",
)


@pytest.fixture
def protect_calls(monkeypatch):
    calls: list[dict] = []

    def capture(path, **kwargs):
        calls.append({"path": Path(path), **kwargs})

    import tools.private_files as private_files

    monkeypatch.setattr(private_files, "protect_private_file", capture)
    return calls


@pytest.fixture
def remote_resolution(monkeypatch):
    recorded: dict = {}

    def resolve(root, *, instance_id=None):
        recorded["root"] = Path(root)
        recorded["instance_id"] = instance_id
        return (REMOTE_SID,)

    monkeypatch.setattr(workbench_auth, "resolve_remote_runtime_sids", resolve)
    return recorded


def _document(instance_id="hashi7"):
    return {
        "global": {
            "instance_id": instance_id,
            "permission_service": {"service_sid": SERVICE_SID},
        },
        "agents": [],
    }


def test_agents_json_publishes_remote_principal_as_read_only_reader(
    tmp_path, protect_calls, remote_resolution
):
    path = tmp_path / "agents.json"

    write_agent_config_json(path, _document())

    call = protect_calls[-1]
    assert call["additional_read_sids"] == (SERVICE_SID, REMOTE_SID)
    assert REMOTE_SID not in call["additional_full_control_sids"]
    assert read_config_json(path)["agents"] == []


def test_first_publication_names_the_instance_it_publishes_for(
    tmp_path, protect_calls, remote_resolution
):
    path = tmp_path / "agents.json"
    assert not path.exists()

    write_agent_config_json(path, _document(instance_id="hashi9"))

    assert remote_resolution["instance_id"] == "hashi9"
    assert remote_resolution["root"] == tmp_path.resolve()


def test_caller_supplied_readers_are_merged_not_replaced(
    tmp_path, protect_calls, remote_resolution
):
    path = tmp_path / "agents.json"

    write_agent_config_json(
        path, _document(), private_read_sids=(EXTRA_READER_SID,)
    )

    assert protect_calls[-1]["additional_read_sids"] == (
        SERVICE_SID,
        REMOTE_SID,
        EXTRA_READER_SID,
    )


def test_disabled_remote_connector_publishes_without_extra_readers(
    tmp_path, protect_calls, monkeypatch
):
    path = tmp_path / "agents.json"
    monkeypatch.setattr(
        workbench_auth,
        "resolve_remote_runtime_sids",
        lambda root, *, instance_id=None: (),
    )

    write_agent_config_json(path, _document())

    assert protect_calls[-1]["additional_read_sids"] == (SERVICE_SID,)


def test_exchange_publish_keeps_the_remote_reader(
    tmp_path, protect_calls, remote_resolution, monkeypatch
):
    from orchestrator import exchange_config

    path = tmp_path / "agents.json"
    write_agent_config_json(path, _document())

    class Replacement:
        @staticmethod
        def public_dict():
            return {"enabled": False}

    monkeypatch.setattr(
        exchange_config, "parse_exchange_config", lambda value: Replacement()
    )
    revision = read_config_json(path).revision
    exchange_config.update_exchange_config(path, {}, expected_revision=revision)

    assert protect_calls[-1]["additional_read_sids"] == (SERVICE_SID, REMOTE_SID)


def test_provider_admin_publish_keeps_the_remote_reader(
    tmp_path, protect_calls, remote_resolution
):
    from orchestrator.her_provider_admin import HerProviderAdminService

    path = tmp_path / "agents.json"
    write_agent_config_json(path, _document())
    document = read_config_json(path)

    service = HerProviderAdminService(
        path, tmp_path / "secrets.json", private_full_control_sids=()
    )
    service._publish(document)

    assert protect_calls[-1]["additional_read_sids"] == (SERVICE_SID, REMOTE_SID)


def test_agents_json_writers_keep_the_declaration_funnel():
    """A raw primitive call here would silently strand Remote again."""

    offenders = []
    for name in AGENTS_JSON_WRITERS:
        source = (ORCHESTRATOR / name).read_text(encoding="utf-8-sig")
        if "write_agent_config_json" not in source:
            offenders.append(name)
    assert offenders == []


def test_no_raw_primitive_call_targets_an_agents_json_literal():
    offenders = []
    for module in sorted(ORCHESTRATOR.glob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name != "write_config_json" or not node.args:
                continue
            target = ast.unparse(node.args[0])
            if target.rstrip("'\"").endswith("agents.json"):
                offenders.append(f"{module.name}:{node.lineno}: {target}")
    assert offenders == []


def test_media_setup_saves_secrets_with_the_remote_principal():
    """frontend_media_setup writes secrets.json; the publish must be bound."""

    tree = ast.parse(
        (ORCHESTRATOR / "frontend_media_setup.py").read_text(encoding="utf-8-sig")
    )
    save_key = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "save_key"
    )
    calls = [
        node
        for node in ast.walk(save_key)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "write_config_json"
    ]
    assert calls, "save_key must publish secrets.json"
    for call in calls:
        keywords = {keyword.arg for keyword in call.keywords}
        assert "private_full_control_sids" in keywords, (
            "secrets.json publish must carry the Remote runtime principal"
        )


# HASHI-Fingerprint: hfp_0c1b9b7f2ad24c6e9e0b6f0f5b2f9a31
