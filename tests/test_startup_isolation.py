"""Startup isolation: one broken Agent or optional service must not stop the rest.

The P0 defect these tests pin down: ``ConfigManager.load()`` validated every
entry of ``agents.json`` (including ``is_active: false`` rows) and raised on the
first defect, and ``ServiceManager.start_runtime_services()`` had no try/except
around the optional local services.  Either one aborted startup for every
healthy Agent.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

from orchestrator.agent_directory import AgentDirectory
from orchestrator.config import ConfigManager
from orchestrator.pcm import render_pcm_document
from orchestrator.service_manager import ServiceManager


def _pcm_document() -> str:
    return render_pcm_document(persona="Persona", system="System", memory="Memory")


def _agent_row(name: str, *, active: bool = True) -> dict:
    return {
        "name": name,
        "type": "flex",
        "workspace_dir": f"workspaces/{name}",
        "allowed_backends": ["ollama-api"],
        "active_backend": "ollama-api",
        "is_active": active,
    }


def _write_config(tmp_path, rows):
    config_path = tmp_path / "agents.json"
    secrets_path = tmp_path / "secrets.json"
    config_path.write_text(
        json.dumps(
            {
                "global": {
                    "authorized_id": 0,
                    "base_logs_dir": "logs",
                    "base_media_dir": "media",
                },
                "agents": rows,
            }
        ),
        encoding="utf-8",
    )
    secrets_path.write_text(
        json.dumps({"authorized_telegram_id": 0}), encoding="utf-8"
    )
    return config_path, secrets_path


def _workspace(tmp_path, name, agent_md):
    workspace = tmp_path / "workspaces" / name
    workspace.mkdir(parents=True, exist_ok=True)
    if agent_md is not None:
        (workspace / "agent.md").write_text(agent_md, encoding="utf-8")
    return workspace


def test_disabled_and_broken_agents_no_longer_abort_the_load(tmp_path):
    _workspace(tmp_path, "healthy", _pcm_document())
    _workspace(tmp_path, "broken_active", "this is not a PCM document\n")
    _workspace(tmp_path, "broken_inactive", None)
    config_path, secrets_path = _write_config(
        tmp_path,
        [
            _agent_row("healthy"),
            _agent_row("broken_active"),
            _agent_row("broken_inactive", active=False),
        ],
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["healthy"]
    isolated = dict(manager.isolated_agents)
    # A disabled Agent cannot start, so it is skipped without a report; the
    # enabled Agent with a corrupt document is skipped *and* reported.
    assert set(isolated) == {"broken_active"}
    assert "pcm" in isolated["broken_active"]
    assert (tmp_path / "workspaces" / "broken_inactive" / "agent.md").exists() is False


def test_missing_agent_md_of_an_enabled_agent_is_reported_not_fatal(tmp_path):
    _workspace(tmp_path, "healthy", _pcm_document())
    _workspace(tmp_path, "no_document", None)
    config_path, secrets_path = _write_config(
        tmp_path, [_agent_row("no_document"), _agent_row("healthy")]
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["healthy"]
    reason = dict(manager.isolated_agents)["no_document"]
    assert reason.startswith("pcm_migration_source_unreadable")


def test_one_agent_with_a_disallowed_backend_is_isolated(tmp_path):
    """A backend outside the row's own allow-list refuses only that Agent."""

    _workspace(tmp_path, "healthy", _pcm_document())
    _workspace(tmp_path, "misconfigured", _pcm_document())
    misconfigured = _agent_row("misconfigured")
    misconfigured["active_backend"] = "codex-cli"
    config_path, secrets_path = _write_config(
        tmp_path, [_agent_row("healthy"), misconfigured]
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["healthy"]
    reason = dict(manager.isolated_agents)["misconfigured"]
    assert reason.startswith("agent_config_invalid")
    assert "active_backend 'codex-cli' is not allowed" in reason
    # The refused row is left exactly as written for the operator to repair.
    persisted = json.loads(config_path.read_text(encoding="utf-8"))["agents"]
    assert persisted[1]["active_backend"] == "codex-cli"


def test_startup_still_starts_healthy_agents_when_one_is_isolated(monkeypatch):
    from orchestrator.startup_manager import StartupManager

    captured = {}

    async def _capture(self, names, global_cfg, wa_cfg, skipped, inactive, isolated=()):
        captured["names"] = list(names)
        captured["isolated"] = list(isolated)

    monkeypatch.setattr(StartupManager, "_run_startup_banner", _capture)
    kernel = SimpleNamespace(
        selected_agents=None,
        _allow_empty_start=False,
        runtimes=[object()],
        startup_status={},
        isolated_agents=[("broken", "pcm_invalid_utf8: damaged document")],
        _check_backend_availability=lambda *args, **kwargs: {},
        _partition_agents_by_availability=lambda configs, status: (list(configs), []),
        _load_whatsapp_cfg=lambda: ({}, {}),
    )

    ok, _wa_cfg = asyncio.run(
        StartupManager(kernel, None).start_initial_agents(
            None, [SimpleNamespace(name="healthy", is_active=True)], {}
        )
    )

    assert ok is True
    # Only the healthy Agent is offered for startup; the isolated row is
    # reported beside it instead of being started or taking it down.
    assert captured["names"] == ["healthy"]
    assert captured["isolated"] == [("broken", "pcm_invalid_utf8: damaged document")]


def test_agent_directory_degrades_on_a_corrupt_capabilities_file(tmp_path, caplog):
    config_path = tmp_path / "agents.json"
    config_path.write_text(
        json.dumps({"agents": [{"name": "healthy", "is_active": True}]}),
        encoding="utf-8",
    )
    capabilities_path = tmp_path / "agent_capabilities.json"
    capabilities_path.write_text("{ truncated", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="BridgeU.AgentDirectory"):
        directory = AgentDirectory(config_path, capabilities_path, [])

    assert directory.agent_exists("healthy") is True
    assert directory.get_capability("healthy") is None
    assert "Ignoring unreadable agent capabilities file" in caplog.text


def test_optional_services_degrade_instead_of_blocking_startup(tmp_path, monkeypatch):
    # Real failures: an unparseable agents.json breaks the directory build, and
    # a directory named jobs.db cannot be opened as a SQLite database.
    (tmp_path / "agents.json").write_text("{ not json", encoding="utf-8")
    job_dir = tmp_path / "state" / "background_jobs"
    job_dir.mkdir(parents=True)
    (job_dir / "jobs.db").mkdir()

    kernel = SimpleNamespace(
        paths=SimpleNamespace(bridge_home=tmp_path, config_path=tmp_path / "agents.json"),
        runtimes=[],
        startup_status={"issues": []},
        workbench_api=None,
        api_gateway=None,
        enable_api_gateway=False,
        background_job_manager=None,
        scheduler=None,
        scheduler_task=None,
    )

    async def _noop_async(self, *args, **kwargs):
        return None

    def _noop(self, *args, **kwargs):
        return None

    def _boom(self, *args, **kwargs):
        raise RuntimeError("scheduler storage is unavailable")

    monkeypatch.setattr(ServiceManager, "start_workbench_api", _noop_async)
    monkeypatch.setattr(ServiceManager, "start_api_gateway", _noop_async)
    monkeypatch.setattr(ServiceManager, "start_scheduler", _boom)
    monkeypatch.setattr(ServiceManager, "start_delivery_health_watcher", _noop)
    monkeypatch.setattr(ServiceManager, "start_autoupdate_watcher", _noop)

    # Must return instead of raising: the caller still publishes services_ready.
    asyncio.run(ServiceManager(kernel).start_runtime_services(global_cfg=None, secrets={}))

    status = kernel.startup_status
    assert [issue["code"] for issue in status["issues"]] == [
        "agent_directory_unavailable",
        "scheduler_unavailable",
        "background_jobs_unavailable",
    ]
    assert all(issue["severity"] == "warning" for issue in status["issues"])
    assert status["degraded"] is True


def test_a_read_only_canonical_document_is_used_exactly_as_written(tmp_path):
    import os
    import stat

    _workspace(tmp_path, "healthy", _pcm_document())
    read_only = _workspace(tmp_path, "read_only", None)
    document = read_only / "agent.md"
    # A canonical document that validates but lacks the trailing newline: it is
    # authoritative as written, so startup must not try to repair it.
    document.write_text(_pcm_document().rstrip("\n"), encoding="utf-8")
    before = document.read_bytes()
    os.chmod(document, stat.S_IREAD)
    config_path, secrets_path = _write_config(
        tmp_path, [_agent_row("healthy"), _agent_row("read_only")]
    )

    try:
        manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
        _, agents, _ = manager.load()
    finally:
        os.chmod(document, stat.S_IWRITE)

    assert [config.name for config in agents] == ["healthy", "read_only"]
    assert manager.isolated_agents == []
    assert document.read_bytes() == before


def test_a_disabled_legacy_fixed_row_cannot_abort_startup(tmp_path):
    _workspace(tmp_path, "healthy", _pcm_document())
    config_path, secrets_path = _write_config(
        tmp_path,
        [
            _agent_row("healthy"),
            {
                "name": "retired",
                "type": "fixed",
                "workspace_dir": "workspaces/retired",
                "is_active": False,
            },
        ],
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["healthy"]
    assert manager.isolated_agents == []


def test_one_unwritable_legacy_document_does_not_stop_the_other_agents(
    tmp_path, monkeypatch
):
    from orchestrator import config as config_module
    from orchestrator.pcm import convert_legacy_pcm_text, load_pcm_document

    healthy = _workspace(tmp_path, "healthy", None)
    (healthy / "AGENT.md").write_text("Healthy legacy persona", encoding="utf-8")
    blocked = _workspace(tmp_path, "blocked", None)
    (blocked / "legacy.md").write_text("Blocked legacy persona", encoding="utf-8")
    # The canonical target already holds the converted text but differs by its
    # trailing newline, so migration has to write there.
    document = blocked / "agent.md"
    document.write_text(
        convert_legacy_pcm_text("Blocked legacy persona").rstrip("\n"),
        encoding="utf-8",
    )
    before = document.read_bytes()
    config_path, secrets_path = _write_config(
        tmp_path,
        [
            dict(_agent_row("healthy"), system_md="workspaces/healthy/AGENT.md"),
            dict(_agent_row("blocked"), system_md="workspaces/blocked/legacy.md"),
        ],
    )

    real_atomic_write = config_module.atomic_write_pcm

    def _write_document(target, text):
        # The failure is injected at the write boundary rather than reproduced
        # with file attributes: a read-only file only blocks replacement on
        # Windows, while POSIX replaces it whenever the parent directory is
        # writable, so the chmod fixture could never fire there.
        if target == document:
            raise PermissionError(13, "Permission denied", str(target))
        return real_atomic_write(target, text)

    monkeypatch.setattr(config_module, "atomic_write_pcm", _write_document)

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()
    persisted = {
        row["name"]: row
        for row in json.loads(config_path.read_text(encoding="utf-8"))["agents"]
    }
    reasons = dict(manager.isolated_agents)

    assert [config.name for config in agents] == ["healthy"]
    assert reasons["blocked"].startswith("pcm_migration_write_failed")
    # The blocked Agent keeps its document and its legacy declaration; the
    # healthy Agent still migrated to the canonical document.
    assert document.read_bytes() == before
    assert persisted["blocked"]["system_md"] == "workspaces/blocked/legacy.md"
    assert "system_md" not in persisted["healthy"]
    assert load_pcm_document(healthy / "agent.md").persona == "Healthy legacy persona"


def test_a_row_without_a_usable_name_is_isolated_and_the_directory_survives(tmp_path):
    """A nameless enabled row must not take the healthy Agents down with it.

    Pre-validation used to fall back to a temporary name and continue, so
    loading reached ``row.pop("name")`` and raised KeyError; the directory build
    raised KeyError too.  Both documents here are valid, only the name is gone.
    """

    _workspace(tmp_path, "healthy", _pcm_document())
    _workspace(tmp_path, "nameless", _pcm_document())
    nameless = _agent_row("nameless")
    del nameless["name"]
    config_path, secrets_path = _write_config(
        tmp_path, [_agent_row("healthy"), nameless]
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["healthy"]
    # The row is reported under its position, never under a placeholder that a
    # healthy Agent could share.
    assert [label for label, _reason in manager.isolated_agents] == ["agents[1]"]
    assert manager.isolated_rows == {1}
    reason = dict(manager.isolated_agents)["agents[1]"]
    assert reason.startswith("agent_config_invalid")
    assert "no usable name" in reason

    directory = AgentDirectory(
        config_path, tmp_path / "agent_capabilities.json", []
    )
    assert directory.agent_exists("healthy") is True
    assert directory.agent_exists("agent-1") is False


def test_a_non_string_type_is_isolated_instead_of_escaping_as_typeerror(tmp_path):
    """``type`` must be checked for its type before set membership."""

    _workspace(tmp_path, "healthy", _pcm_document())
    _workspace(tmp_path, "bad_type", _pcm_document())
    bad_type = _agent_row("bad_type")
    bad_type["type"] = ["flex"]
    config_path, secrets_path = _write_config(
        tmp_path, [_agent_row("healthy"), bad_type]
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["healthy"]
    reason = dict(manager.isolated_agents)["bad_type"]
    assert reason.startswith("agent_config_invalid")
    assert "unsupported type" in reason
    # The refused row is left exactly as written for the operator to repair.
    persisted = json.loads(config_path.read_text(encoding="utf-8"))["agents"]
    assert persisted[1]["type"] == ["flex"]


def test_a_malformed_capability_entry_keeps_the_directory_usable(tmp_path, caplog):
    config_path = tmp_path / "agents.json"
    config_path.write_text(
        json.dumps({"agents": [{"name": "healthy", "is_active": True}]}),
        encoding="utf-8",
    )
    capabilities_path = tmp_path / "agent_capabilities.json"
    capabilities_path.write_text(
        json.dumps(
            {
                "agents": [
                    None,
                    42,
                    "not-an-object",
                    {"name": "healthy", "can_talk_to": ["luna"]},
                ]
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="BridgeU.AgentDirectory"):
        directory = AgentDirectory(config_path, capabilities_path, [])

    assert directory.agent_exists("healthy") is True
    assert directory.get_capability("healthy")["can_talk_to"] == ["luna"]
    assert "Ignoring malformed agent capability entry" in caplog.text

def test_a_nameless_row_cannot_shadow_a_healthy_agent_with_the_placeholder_name(
    tmp_path, monkeypatch
):
    """Isolation is keyed by row position, never by the placeholder label.

    The nameless row used to be reported as ``agent-<index>``; whenever a
    healthy Agent carried exactly that name, the loading loop dropped the healthy
    Agent and startup reported every Agent as isolated.
    """

    _workspace(tmp_path, "agent-1", _pcm_document())
    _workspace(tmp_path, "broken", _pcm_document())
    nameless = _agent_row("broken")
    del nameless["name"]
    config_path, secrets_path = _write_config(
        tmp_path, [_agent_row("agent-1"), nameless]
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["agent-1"]
    assert manager.isolated_rows == {1}
    assert [label for label, _reason in manager.isolated_agents] == ["agents[1]"]

    from orchestrator.startup_manager import StartupManager

    captured = {}

    async def _capture(self, names, global_cfg, wa_cfg, skipped, inactive, isolated=()):
        captured["names"] = list(names)
        captured["isolated"] = list(isolated)

    monkeypatch.setattr(StartupManager, "_run_startup_banner", _capture)
    kernel = SimpleNamespace(
        selected_agents=None,
        _allow_empty_start=False,
        runtimes=[object()],
        startup_status={},
        isolated_agents=list(manager.isolated_agents),
        _check_backend_availability=lambda *args, **kwargs: {},
        _partition_agents_by_availability=lambda configs, status: (list(configs), []),
        _load_whatsapp_cfg=lambda: ({}, {}),
    )
    ok, _wa_cfg = asyncio.run(
        StartupManager(kernel, None).start_initial_agents(None, agents, {})
    )

    assert ok is True
    # The healthy ``agent-1`` is still offered for startup on its own; the
    # bad row is reported separately under its own diagnostics.
    assert captured["names"] == ["agent-1"]
    assert [label for label, _reason in captured["isolated"]] == ["agents[1]"]
    assert captured["isolated"][0][1].startswith("agent_config_invalid")
    assert "no usable name" in captured["isolated"][0][1]


def test_a_numeric_row_name_cannot_shadow_the_agent_it_stringifies_to(tmp_path):
    """A non-string ``name`` must not be reported as the string it becomes."""

    _workspace(tmp_path, "42", _pcm_document())
    _workspace(tmp_path, "numeric", _pcm_document())
    numeric = _agent_row("numeric")
    numeric["name"] = 42
    config_path, secrets_path = _write_config(tmp_path, [_agent_row("42"), numeric])

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["42"]
    assert manager.isolated_rows == {1}
    assert [label for label, _reason in manager.isolated_agents] == ["agents[1]"]
    reason = dict(manager.isolated_agents)["agents[1]"]
    assert "no usable name (int)" in reason


def test_a_diagnostic_label_never_stops_a_same_named_agent_from_starting(
    tmp_path, monkeypatch
):
    """Worker tasks come from the real Agent list, not from report labels.

    Isolation is keyed by row position, but the label of a nameless row still
    reads ``agents[1]``.  Merging that label into the startup list made a healthy
    Agent called ``agents[1]`` indistinguishable from the bad row: its state was
    overwritten with ``failed`` and its Worker task was filtered out, so a single
    nameless row still took that Agent down.  This runs the real startup
    scheduling; only the terminal rendering is replaced.
    """

    _workspace(tmp_path, "agents[1]", _pcm_document())
    _workspace(tmp_path, "broken", _pcm_document())
    nameless = _agent_row("broken")
    del nameless["name"]
    config_path, secrets_path = _write_config(
        tmp_path, [_agent_row("agents[1]"), nameless]
    )

    manager = ConfigManager(config_path, secrets_path, bridge_home=tmp_path)
    _, agents, _ = manager.load()

    assert [config.name for config in agents] == ["agents[1]"]
    assert manager.isolated_rows == {1}
    assert [label for label, _reason in manager.isolated_agents] == ["agents[1]"]

    from orchestrator import banner as banner_module
    from orchestrator.banner import StartupAnimationResult
    from orchestrator.startup_manager import StartupManager

    started: list[str] = []

    async def _start_agent(name, **_kwargs):
        started.append(name)
        return True, "Agent ready"

    class _Workers:
        async def prepare_generation(self):
            return (
                SimpleNamespace(manifest=SimpleNamespace(generation_id="gen-test")),
                str(tmp_path),
            )

        def telegram_ingress_snapshot(self, _name):
            return {}

    kernel = SimpleNamespace(
        selected_agents=None,
        _allow_empty_start=False,
        runtimes=[object()],
        startup_status={},
        isolated_agents=list(manager.isolated_agents),
        function_workers=_Workers(),
        start_agent=_start_agent,
        enable_api_gateway=False,
        paths=SimpleNamespace(bridge_home=str(tmp_path)),
        _check_backend_availability=lambda *args, **kwargs: {},
        _partition_agents_by_availability=lambda configs, status: (list(configs), []),
        _load_whatsapp_cfg=lambda: ({}, {}),
    )
    global_cfg = SimpleNamespace(workbench_port=8765, instance_id="test")

    monkeypatch.setattr(
        banner_module,
        "show_startup_banner",
        lambda **_kwargs: StartupAnimationResult(
            completed=False, attempted=False, reason="test"
        ),
    )
    monkeypatch.setattr(StartupManager, "_show_startup_header", lambda *a, **k: None)

    ok, _wa_cfg = asyncio.run(
        StartupManager(kernel, None).start_initial_agents(global_cfg, agents, {})
    )

    assert ok is True
    # The real Agent still gets exactly one Worker call.
    assert started == ["agents[1]"]
    status = kernel.startup_status
    # The label never overwrote the Agent's own state.
    assert status["agent_states"]["agents[1]"] == "online"
    assert status["failed_agents"] == 0
    # The bad row is still reported, separately from the Agent list.
    isolated_issues = [
        issue for issue in status["issues"] if issue["code"] == "agent_config_isolated"
    ]
    assert len(isolated_issues) == 1
    assert isolated_issues[0]["details"]["agents"] == ["agents[1]"]
    assert "no usable name" in isolated_issues[0]["details"]["reasons"]["agents[1]"]
