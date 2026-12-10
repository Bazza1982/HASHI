"""Agent subprocesses must never write bytecode into a sealed runtime."""
from __future__ import annotations

import sys

import pytest

from tools.builtins import _bash_process_kwargs, _child_process_environment


def test_agent_shell_children_do_not_write_bytecode(monkeypatch):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)

    kwargs = _bash_process_kwargs()

    assert kwargs["env"]["PYTHONDONTWRITEBYTECODE"] == "1"


def test_an_explicit_override_is_respected(monkeypatch):
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "0")

    assert _child_process_environment()["PYTHONDONTWRITEBYTECODE"] == "0"


@pytest.mark.asyncio
async def test_verification_children_do_not_write_bytecode(tmp_path, monkeypatch):
    from tools.her_verification import _run_workspace_command

    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    code = "import os;print(os.environ.get('PYTHONDONTWRITEBYTECODE'))"

    status, stdout, _, _, _ = await _run_workspace_command(
        [sys.executable, "-c", code], cwd=tmp_path, timeout_s=120
    )

    assert status == 0
    assert stdout.decode("utf-8").strip() == "1"
