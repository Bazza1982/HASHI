"""Foreground shell must never hang a Run: default fuse, pipe drain, cancel truth.

Evidence basis: two HERV3 foreground shells stayed blocked for 52 and 77 minutes
until a human steered them. One exit was mis-recorded as ``timeout`` although the
call had been cancelled, and a grandchild that inherited the stdout/stderr pipes
kept the drain waiting for an EOF that never came.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import pytest

from tools.builtins import _bash_timeout, execute_shell
from tools.smart_tools import SmartToolRuntime, adapt_legacy_result
from tools.tool_activity import ToolActivity, bounded_communicate


def _long_command(seconds: int = 30) -> str:
    return (
        f"Start-Sleep -Seconds {seconds}"
        if os.name == "nt"
        else f"sleep {seconds}"
    )


def test_foreground_shell_has_a_builtin_five_minute_default():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        runtime = SmartToolRuntime(Path(tmp), {"enabled": True})
        # The instance did not configure anything: an explicit value stays absent
        # (search tools keep their previous behaviour) but the shell fuse applies.
        assert runtime.foreground_timeout_seconds is None
        assert runtime.shell_default_timeout_seconds == 300.0

        timeout, details, error = _bash_timeout(
            {}, None, runtime.shell_default_timeout_seconds
        )
        assert error is None
        assert timeout == 300.0
        assert details["timeout_explicit"] is False
        assert details["timeout_source"] == "instance_safety_default"

        configured = SmartToolRuntime(
            Path(tmp), {"enabled": True, "foreground_timeout_seconds": 45}
        )
        assert configured.shell_default_timeout_seconds == 45.0
        timeout, _details, error = _bash_timeout(
            {}, None, configured.shell_default_timeout_seconds
        )
        assert error is None
        assert timeout == 45.0


@pytest.mark.asyncio
async def test_cancelled_shell_is_cancelled_not_a_retryable_timeout(tmp_path):
    task = asyncio.create_task(
        execute_shell({"command": _long_command()}, workspace_dir=tmp_path)
    )
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as excinfo:
        await task

    details = getattr(excinfo.value, "hashi_tool_details", {})
    assert details["stop_reason"] == "cancelled"
    # The teardown is forced in both cases; only the recorded source tells them apart.
    assert details["foreground_cleanup"]["forced"] is True
    assert isinstance(details["elapsed_ms"], int)
    assert isinstance(details["stdout_bytes"], int)
    assert isinstance(details["stderr_bytes"], int)

    spec, outcome = adapt_legacy_result(
        "shell",
        output="Error: tool 'shell' cancelled; foreground cleanup: forced_stop",
        raw_is_error=True,
        details=details,
    )
    assert spec.name == "shell"
    assert outcome.status == "failed"
    assert outcome.error is not None
    assert outcome.error.code == "cancelled"
    assert outcome.error.retryable is False


@pytest.mark.asyncio
async def test_grandchild_holding_the_pipe_does_not_block_the_run():
    """The direct child exits, a grandchild keeps the pipe open, drains must stop."""

    script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1.5)'],"
        " close_fds=False)\n"
        "print('parent-exited', flush=True)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    diagnostics: dict = {}
    counters: dict = {}
    started = time.monotonic()
    stdout, _stderr = await bounded_communicate(
        proc, drain_grace_seconds=0.3, diagnostics=diagnostics, counters=counters
    )
    elapsed = time.monotonic() - started

    assert elapsed < 1.2
    assert diagnostics.get("pipe_drain_timed_out") is True
    assert diagnostics.get("pipe_drain_grace_s") == 0.3
    assert b"parent-exited" in stdout
    assert counters.get("stdout_bytes", 0) > 0

    # Let the orphan finish so its inherited pipe closes before the loop ends.
    await asyncio.sleep(1.8)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except (asyncio.TimeoutError, TimeoutError):
        pass


@pytest.mark.asyncio
async def test_timeout_receipt_records_elapsed_and_stream_bytes(tmp_path):
    command = (
        "Write-Output 'before-hang'; Start-Sleep -Seconds 30"
        if os.name == "nt"
        else "printf 'before-hang\\n'; sleep 30"
    )
    result = await execute_shell(
        {"command": command}, workspace_dir=tmp_path, timeout_default=0.5
    )
    assert result.output.startswith("Error: command timed out after 0.5s")
    details = result.details
    assert details["stop_reason"] == "timeout"
    assert isinstance(details["elapsed_ms"], int)
    assert details["elapsed_ms"] >= 300
    assert details["stdout_bytes"] > 0
    assert details["output_counters"]["stdout_bytes"] == details["stdout_bytes"]
    assert details["foreground_cleanup"]["process_reaped"] is True

    _spec, outcome = adapt_legacy_result(
        "shell", output=result.output, raw_is_error=True, details=details
    )
    assert outcome.error is not None
    assert outcome.error.code == "timeout"


@pytest.mark.asyncio
async def test_heartbeat_reports_seconds_since_last_output():
    events: list = []

    async def observer(event):
        events.append(event)

    activity = ToolActivity("shell", "call-1", {"tool_activity_observer": observer}, {})
    async with activity:
        activity.update(output=True, worker_response=True)
        await activity.emit(visible=False)
        await asyncio.sleep(0.05)
        await activity.emit(visible=False)

    assert events
    metadata = events[-1].metadata
    assert "seconds_since_last_output" in metadata
    assert isinstance(metadata["seconds_since_last_output"], float)
    assert metadata["seconds_since_last_output"] >= 0.0
    assert activity.snapshot["seconds_since_last_output"] >= 0.0
    json.dumps(metadata)  # the heartbeat payload stays JSON-serialisable
# HASHI-Fingerprint: hfp_7954c6a0189549e08c644e4e3ce9f694
