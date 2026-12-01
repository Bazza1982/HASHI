from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import hashlib

import pytest

from orchestrator.api_gateway import _gateway_body_evidence
from orchestrator.runtime_command_binding import (
    get_flexible_picker_commands,
    register_flexible_bot_commands,
)
from remote.restart_receipts import project_restart
from tools import desktop


@pytest.mark.asyncio
@pytest.mark.parametrize('wol', [False, True])
async def test_telegram_menu_cap_applies_only_to_telegram_registration_not_workbench_picker(monkeypatch, wol):
    monkeypatch.setattr('orchestrator.runtime_command_binding.private_wol_available', lambda *_: wol)
    monkeypatch.setattr('orchestrator.runtime_command_binding.ui_language.configured_default_locale', lambda *_: 'en')
    monkeypatch.setattr('orchestrator.runtime_command_binding.ui_language.saved_user_locales', lambda *_: {})
    registered = []

    class _FakeBot:
        async def set_my_commands(self, commands, **kwargs):
            registered.append((list(commands), kwargs))

    runtime = SimpleNamespace(
        name='test-agent',
        global_config=SimpleNamespace(project_root=Path.cwd(), instance_id='HASHI4'),
        app=SimpleNamespace(bot=_FakeBot()),
    )

    # Workbench picker preserves the full valid command catalog (never truncated by Telegram's 100-item cap).
    picker_names = [command.command for command in get_flexible_picker_commands(runtime)]
    assert len(set(picker_names)) == len(picker_names)
    assert {'start', 'language', 'restart', 'help'} <= set(picker_names)
    assert 'fresh' not in picker_names
    assert ('wol' in picker_names) == wol

    # Actual Telegram menu registration is bounded to <=100 commands.
    await register_flexible_bot_commands(runtime)
    assert len(registered) == 1
    tg_names = [command.command for command in registered[0][0]]
    assert len(tg_names) <= 100
    assert len(set(tg_names)) == len(tg_names)
    assert {'language', 'restart', 'help'} <= set(tg_names)
    assert ('wol' in tg_names) == wol


def test_gateway_caps_large_body_and_preserves_full_digest():
    body = b'x' * 20000
    evidence = _gateway_body_evidence(body)
    assert len(evidence['body']) == 16384
    assert evidence['body_bytes'] == len(body)
    assert evidence['body_truncated'] is True
    assert evidence['body_sha256'] == hashlib.sha256(body).hexdigest()


def test_vector_dependency_warning_is_attributed_and_sampled(tmp_path, monkeypatch, caplog):
    import builtins
    import os

    from orchestrator import bridge_memory

    (tmp_path / "model.onnx").touch()
    original_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "numpy":
            raise ModuleNotFoundError("PRIVATE-IMPORT-ERROR", name="numpy")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    monkeypatch.setattr(bridge_memory, "_BGE_DIAGNOSTIC_SUPPRESSED", {})
    request_id = "request-20261127"
    for _ in range(2):
        encoder = bridge_memory.BgeM3Encoder.cached(
            model_dir=tmp_path, diagnostic_workspace="test-workspace"
        )
        assert encoder.ready is False
    warnings = [x.message for x in caplog.records if x.name == "hashi.bridge_memory"]
    assert len(warnings) == 1
    assert f"pid={os.getpid()}" in warnings[0]
    assert f"workspace=test-workspace request_id={request_id}" in warnings[0]
    assert "dependency=numpy" in warnings[0]
    assert "test_vector_dependency_warning_is_attributed_and_sampled" in warnings[0]
    assert "PRIVATE-IMPORT-ERROR" not in warnings[0]


def test_old_restart_projects_a_terminal_unconfirmed_result():
    record = {
        'restart_id': 'rst_20261115T135747Z_93c38ad2a401',
        'requester_agent': 'arale', 'target_instance': 'HASHI4',
        'controlled_instance': 'HASHI4',
        'notify_origin': {'owner_id': 'owner', 'agent_id': 'arale', 'instance_id': 'HASHI4'},
        'state': 'verifying', 'phase': 'terminal_verification',
        'updated_at': (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
        'lifecycle_timing': {'stages': [{}, {}, {}, {}]},
    }
    projected = project_restart(record, instance_id='HASHI4', owner_id='owner', agent_id='arale')
    assert projected['terminal'] is True
    assert projected['status'] == 'failed'
    assert projected['reason'] == 'restart_observation_expired'
    assert projected['latest_sequence'] == 6
    assert record['state'] == 'verifying'


@pytest.mark.asyncio
async def test_windows_without_native_binary_reports_unavailable(monkeypatch):
    monkeypatch.setattr(desktop.os, 'name', 'nt')
    monkeypatch.delenv('HASHI_USECOMPUTER_BIN', raising=False)
    monkeypatch.setattr(desktop.shutil, 'which', lambda _: None)
    desktop._find_usecomputer.cache_clear()
    try:
        result = await desktop.execute_desktop_screenshot({})
        assert 'unavailable on Windows' in result
    finally:
        desktop._find_usecomputer.cache_clear()
# HASHI-Fingerprint: hfp_50ce6f26e088465f8f9b58d3932da562
