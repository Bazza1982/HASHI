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


def _grandchild_pipe_script(seconds: float = 5.0) -> str:
    """Child exits at once; a grandchild keeps the inherited pipe handles."""

    return (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({seconds})'],"
        " close_fds=False)\n"
        "print('parent-exited', flush=True)\n"
    )


def _reader_transport(reader):
    return getattr(reader, "_transport", None)


def _assert_pipe_readers_reclaimed(proc) -> None:
    transports = [_reader_transport(proc.stdout), _reader_transport(proc.stderr)]
    exposed = [transport for transport in transports if transport is not None]
    assert exposed, "asyncio did not expose the pipe read transports"
    assert all(transport.is_closing() for transport in exposed)


@pytest.mark.asyncio
async def test_disabled_smart_policy_keeps_the_foreground_fuse(tmp_path, monkeypatch):
    """The shell deadline must not depend on the smart-policy switch.

    Turning ``smart_registry.enabled`` off used to hand the executor a ``None``
    default, so a call that omitted ``timeout`` waited forever.
    """

    seen: dict = {}

    async def fake_shell(arguments, *, workspace_dir, timeout_max,
                         timeout_default, blocked_patterns):
        seen["timeout_default"] = timeout_default
        seen["arguments"] = dict(arguments)
        return "ok"

    monkeypatch.setattr("tools.builtins.execute_shell", fake_shell)

    from tools.registry import ToolRegistry

    registry = ToolRegistry(
        allowed_tools=["shell"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        tool_options={
            "smart_registry": {"enabled": False, "foreground_timeout_seconds": 45}
        },
    )

    await registry._dispatch("shell", {"command": "echo hi"})
    assert seen["timeout_default"] == 45.0

    # An explicit argument still travels untouched; the fuse only fills a gap.
    await registry._dispatch("shell", {"command": "echo hi", "timeout": 7})
    assert seen["arguments"]["timeout"] == 7


@pytest.mark.asyncio
async def test_exhausted_drain_grace_closes_the_local_pipe_transports():
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _grandchild_pipe_script(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    diagnostics: dict = {}
    await bounded_communicate(
        proc, drain_grace_seconds=0.3, diagnostics=diagnostics, counters={}
    )

    assert diagnostics.get("pipe_drain_timed_out") is True
    _assert_pipe_readers_reclaimed(proc)

    await asyncio.sleep(5.2)  # let the orphan release its inherited handles
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except (asyncio.TimeoutError, TimeoutError):
        pass


@pytest.mark.asyncio
async def test_cancelling_during_the_drain_grace_reclaims_the_readers():
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _grandchild_pipe_script(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    task = asyncio.create_task(
        bounded_communicate(proc, drain_grace_seconds=10.0, counters={})
    )
    deadline = time.monotonic() + 5
    while proc.returncode is None and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)  # we are now inside the drain grace
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_pipe_readers_reclaimed(proc)
    lingering = [
        pending
        for pending in asyncio.all_tasks()
        if pending is not asyncio.current_task()
        and getattr(getattr(pending, "get_coro", lambda: None)(), "cr_code", None)
        is not None
        and pending.get_coro().cr_code.co_name == "drain"
    ]
    assert lingering == []

    await asyncio.sleep(5.2)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except (asyncio.TimeoutError, TimeoutError):
        pass


@pytest.mark.asyncio
async def test_normal_exit_with_a_stuck_pipe_reports_the_incomplete_drain(tmp_path):
    """A completed call must not pass truncated output off as complete."""

    script_path = tmp_path / "grandchild_pipe.py"
    script_path.write_text(_grandchild_pipe_script(), encoding="utf-8")

    result = await execute_shell(
        {"command": f"{sys.executable} {script_path}"},
        workspace_dir=tmp_path,
    )
    details = result.details

    assert details["exit_code"] == 0
    assert details["stop_reason"] == "completed"
    assert details["pipe_drain_timed_out"] is True
    assert details["pipe_drain_grace_s"] >= 1.0
    assert "parent-exited" in (details.get("partial_output") or "")

    await asyncio.sleep(5.2)  # let the orphan release its inherited handles


def test_forced_cleanup_alone_is_not_a_retryable_timeout():
    """How the tree was cleaned up cannot decide the classification.

    A normal exit that sweeps a leftover child records ``forced`` too, so the
    old rule reported successful runs as retryable timeouts.
    """

    forced_only = {
        "exit_code": 0,
        "foreground_cleanup": {"forced": True, "status": "force_killed"},
    }
    _spec, outcome = adapt_legacy_result(
        "shell", output="done", raw_is_error=False, details=forced_only
    )
    assert outcome.error is None

    _spec, outcome = adapt_legacy_result(
        "shell",
        output="Error: command timed out after 1s",
        raw_is_error=True,
        details={**forced_only, "stop_reason": "timeout"},
    )
    assert outcome.error is not None
    assert outcome.error.code == "timeout"
    assert outcome.error.retryable is True


@pytest.mark.asyncio
async def test_stdout_text_cannot_rewrite_the_recorded_stop_reason(tmp_path):
    """The command's own output is data, not a verdict.

    A log dump that quotes "Error: command timed out" or "cancelled" used to make
    the classifier report a retryable timeout for a command that exited 0. The
    executor's receipt decides; historical lines are only read for a legacy
    result that carries no receipt at all.
    """

    from tools.registry import ToolRegistry

    quoting = {
        "timeout": (
            "Write-Output 'Error: command timed out after 300s'"
            if os.name == "nt"
            else "printf 'Error: command timed out after 300s\\n'"
        ),
        "cancelled": (
            "Write-Output \"Error: tool 'shell' cancelled\""
            if os.name == "nt"
            else "printf \"Error: tool 'shell' cancelled\\n\""
        ),
    }

    registry = ToolRegistry(
        allowed_tools=["shell"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        tool_options={"smart_registry": {"enabled": True}},
    )

    for label, command in quoting.items():
        result = await registry.execute("shell", {"command": command})
        details = result.details
        assert details["stop_reason"] == "completed", label
        assert details["exit_code"] == 0, label
        assert result.is_error is False, (label, details.get("smart_error"))
        assert details["smart_status"] == "success", label
        assert "smart_error" not in details, label


@pytest.mark.asyncio
async def test_deadline_that_only_cuts_the_drain_keeps_the_real_exit(tmp_path):
    """A child that already exited must not be reported as a retryable timeout.

    The deadline used to bound "wait for exit, then drain the pipes" as one
    unit, so an inherited pipe handle that outlived a finished child turned a
    zero exit into ``stop_reason=timeout`` and invited the caller to redo an
    action that had already run.
    """

    script_path = tmp_path / "grandchild_pipe.py"
    script_path.write_text(_grandchild_pipe_script(5.0), encoding="utf-8")

    result = await execute_shell(
        {"command": f"{sys.executable} {script_path}"},
        workspace_dir=tmp_path,
        timeout_default=1.0,
    )
    details = result.details

    assert details["exit_code"] == 0
    assert details["stop_reason"] == "completed"
    assert details["deadline_expired_after_exit"] is True
    assert details["pipe_drain_timed_out"] is True
    assert "parent-exited" in (details.get("partial_output") or "")
    # The call never waited out the orphan that was holding the pipe open.
    assert details["elapsed_ms"] < 4000

    _spec, outcome = adapt_legacy_result(
        "shell",
        output=result.output,
        raw_is_error=False,
        details=details,
    )
    assert outcome.error is None
    assert outcome.status != "failed"

    await asyncio.sleep(0.2)  # the deadline path swept the orphan with the tree


async def test_deadline_stops_reading_instead_of_waiting_for_late_bytes(tmp_path):
    """Output written after the deadline must not reach the receipt.

    Handing the still-reading task to the cleanup made the cleanup wait for the
    drain, so bytes a surviving grandchild printed later were collected and the
    capture looked complete - and on time - although the deadline had passed.
    """

    late_path = tmp_path / "late_writer.py"
    late_path.write_text(
        "import time\n"
        "time.sleep(1.6)\n"
        "print('late-output', flush=True)\n",
        encoding="utf-8",
    )
    parent_path = tmp_path / "parent_writer.py"
    parent_path.write_text(
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, {str(late_path)!r}], close_fds=False)\n"
        "print('early-output', flush=True)\n",
        encoding="utf-8",
    )

    started = time.monotonic()
    result = await execute_shell(
        {"command": f"{sys.executable} {parent_path}"},
        workspace_dir=tmp_path,
        timeout_default=1.0,
    )
    elapsed_ms = (time.monotonic() - started) * 1000
    details = result.details

    assert details["exit_code"] == 0
    assert details["stop_reason"] == "completed"
    assert details["deadline_expired_after_exit"] is True
    assert details["pipe_drain_timed_out"] is True
    assert "early-output" in (details.get("partial_output") or "")
    # The late byte never made it in, and the call did not wait for it.
    assert "late-output" not in (details.get("partial_output") or "")
    assert "late-output" not in result.output
    assert elapsed_ms < 2500


async def test_pipe_read_error_is_not_reported_as_a_clean_drain():
    """A read that raised ended the task, not the stream.

    ``return_exceptions`` keeps teardown from crashing; using it as the only
    evidence of a finished drain reported a broken read as a complete capture.
    """

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "print('hello', flush=True)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    original_read = proc.stdout.read
    calls = {"n": 0}

    async def failing_read(n=-1):
        calls["n"] += 1
        if calls["n"] == 1:
            return await original_read(n)
        raise OSError("simulated read failure")

    proc.stdout.read = failing_read

    diagnostics: dict = {}
    counters: dict = {}
    stdout, _stderr = await bounded_communicate(
        proc, drain_grace_seconds=5.0, diagnostics=diagnostics, counters=counters
    )

    assert diagnostics.get("drains_complete") is None
    assert diagnostics.get("pipe_drain_incomplete") is True
    errors = diagnostics.get("pipe_read_errors") or []
    assert [item["stream"] for item in errors] == ["stdout_bytes"]
    assert "simulated read failure" in errors[0]["error"]
    assert b"hello" in stdout  # the fragment that was read survives

    _assert_pipe_readers_reclaimed(proc)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except (asyncio.TimeoutError, TimeoutError):
        pass


async def test_completed_shell_reports_a_pipe_read_error_as_incomplete(tmp_path, monkeypatch):
    """The receipt must say a fragment is a fragment, not the whole output."""

    import tools.tool_activity as tool_activity

    real_communicate = tool_activity.bounded_communicate

    async def broken_stdout(proc, **kwargs):
        original_read = proc.stdout.read
        seen = {"reads": 0}

        async def failing_read(n=-1):
            seen["reads"] += 1
            if seen["reads"] == 1:
                return await original_read(n)
            raise OSError("simulated read failure")

        proc.stdout.read = failing_read
        return await real_communicate(proc, **kwargs)

    monkeypatch.setattr(tool_activity, "bounded_communicate", broken_stdout)

    result = await execute_shell(
        {"command": f'{sys.executable} -c "print(\'hello\')"'},
        workspace_dir=tmp_path,
        timeout_default=20.0,
    )
    details = result.details

    assert details["exit_code"] == 0
    assert details["stop_reason"] == "completed"
    assert details["pipe_drain_incomplete"] is True
    errors = details.get("pipe_read_errors") or []
    assert [item["stream"] for item in errors] == ["stdout_bytes"]
    assert "hello" in (details.get("partial_output") or "")
# HASHI-Fingerprint: hfp_7954c6a0189549e08c644e4e3ce9f694
