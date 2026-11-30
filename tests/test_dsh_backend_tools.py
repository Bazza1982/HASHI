"""DSH backends must receive the HASHI Tool Registry (and therefore HASHI MCP tools).

Lane 1 acceptance for the HASHI5 DSH deployment found that a ``dsh-cli`` agent
answered turns but was never offered a single ``hashi_*`` tool: the backend
manager only attached a ToolRegistry for a hard-coded list of engines that did
not include ``dsh-cli``. The adapter already knows how to mount the Run-scoped
HASHI MCP servers, so the only missing piece was the attachment guard.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from orchestrator.config import FlexibleAgentConfig, GlobalConfig
from orchestrator.flexible_backend_manager import FlexibleBackendManager


def _manager(tmp_path) -> tuple[FlexibleBackendManager, SimpleNamespace]:
    cfg = FlexibleAgentConfig(
        name="dsh-tools-test",
        workspace_dir=tmp_path,
        system_md=tmp_path / "AGENT.md",
        telegram_token_key="test",
        active_backend="dsh-cli",
        allowed_backends=[{"engine": "dsh-cli", "model": "deepseek-v4-flash"}],
        project_root=tmp_path,
    )
    global_cfg = GlobalConfig(
        authorized_id=1,
        base_logs_dir=tmp_path / "logs",
        base_media_dir=tmp_path / "media",
        project_root=tmp_path,
    )
    manager = FlexibleBackendManager(cfg, global_cfg, secrets={})
    original = SimpleNamespace(
        config=SimpleNamespace(engine="codex-cli", model="gpt-5.4"),
        _session_id="original-native-session",
        shutdown=AsyncMock(),
    )
    manager.current_backend = original
    candidate = SimpleNamespace(
        capabilities=SimpleNamespace(supports_sessions=True),
        initialize=AsyncMock(return_value=True),
        shutdown=AsyncMock(),
        set_session_mode=Mock(),
        handle_new_session=AsyncMock(return_value=True),
    )
    return manager, candidate


@pytest.mark.asyncio
async def test_dsh_backend_receives_tool_registry(tmp_path, monkeypatch):
    manager, candidate = _manager(tmp_path)

    def create(config, global_config, api_key):
        candidate.config = config
        return candidate

    monkeypatch.setattr("adapters.registry.get_backend_class", lambda _engine: create)

    assert await manager.switch_backend("dsh-cli") is True

    registry = getattr(candidate, "tool_registry", None)
    assert registry is not None, "dsh-cli backend was attached without a HASHI Tool Registry"
    # The adapter only mounts HASHI MCP tools when a registry is present, so the
    # wildcard policy must survive the attachment unchanged.
    names = list(registry.allowed_tool_names())
    assert "file_read" in names and "file_list" in names


@pytest.mark.asyncio
async def test_dsh_backend_respects_disabled_tools(tmp_path, monkeypatch):
    manager, candidate = _manager(tmp_path)
    manager.config.allowed_backends = [
        {"engine": "dsh-cli", "model": "deepseek-v4-flash", "tools": {"enabled": False}}
    ]

    def create(config, global_config, api_key):
        candidate.config = config
        return candidate

    monkeypatch.setattr("adapters.registry.get_backend_class", lambda _engine: create)

    assert await manager.switch_backend("dsh-cli") is True
    assert getattr(candidate, "tool_registry", None) is None
# HASHI-Fingerprint: hfp_6015c90eadf74e1ebe67e8e5060a5b0e
