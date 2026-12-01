"""Host power commands: ``/pcreboot`` and ``/pcshutdown``.

Every OS call in this file is stubbed through the module's own ``_invoke_shutdown``
seam: nothing here restarts or shuts down the machine running the tests.  The
command surface itself (scope, catalog, panel boundary, localization, menu) is
exercised against the real registry, so those assertions are not simulations.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import ui_language
from orchestrator.command_registry import load_runtime_commands, runtime_command_map
from orchestrator.command_scopes import (
    SCOPE_GLOBAL,
    build_command_catalog,
    check_panel_scope,
)
from orchestrator.commands import pc_power

AUTHORIZED_ID = 7


class _FakeRuntime:
    def __init__(self, *, authorized_id: int = AUTHORIZED_ID) -> None:
        self.name = "pc-power-probe"
        self.authorized_id = authorized_id
        self.sent: list[str] = []

    async def send_long_message(self, chat_id, text, **_kwargs):  # noqa: ANN001
        self.sent.append(str(text))

    def _is_authorized_user(self, user_id):
        return user_id == self.authorized_id


def _update(*, user_id: int = AUTHORIZED_ID) -> SimpleNamespace:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=4242),
        effective_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(reply_text=_never),
    )


async def _never(*_args, **_kwargs):  # pragma: no cover - only if _send misses
    raise AssertionError("the fake runtime should capture replies itself")


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, D102
        base = datetime(2026, 12, 1, 12, 34, 46, tzinfo=timezone(timedelta(hours=11)))
        return base if tz is not None else base.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _fresh_host_state(tmp_path, monkeypatch):
    """The countdown belongs to the instance, so each case gets its own state dir.

    ``BRIDGE_HOME`` is what every Function Worker of an instance inherits, and it
    is where the shared record lives; pointing it at ``tmp_path`` keeps a test
    off the real instance directory.
    """

    monkeypatch.setenv("BRIDGE_HOME", str(tmp_path / "home"))
    pc_power._reset_host_state()
    yield
    pc_power._reset_host_state()


def _clock(monkeypatch, *, mono: float = 1_000_000.0, wall: float = 1_700_000_000.0):
    """Drive the two clocks the command reads.

    Decisions are made on the monotonic clock; the wall clock only feeds the
    ``effective_at`` display.  A test that wants "the countdown is over" moves
    the monotonic one, exactly like the host does.
    """

    state = {"mono": mono, "wall": wall}
    monkeypatch.setattr(pc_power, "_mono_clock", lambda: state["mono"])
    monkeypatch.setattr(pc_power, "_wall_clock", lambda: state["wall"])
    return state


@pytest.fixture()
def windows(monkeypatch):
    monkeypatch.setattr(pc_power, "_platform", lambda: "win32")
    monkeypatch.setattr(pc_power, "datetime", _FrozenDateTime)
    calls: list[list[str]] = []

    def _invoke(argv):
        calls.append(list(argv))
        return 0, ""

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _invoke)
    return calls


def _ctx(*args: str) -> SimpleNamespace:
    return SimpleNamespace(args=list(args))


async def _run(action: str, *args: str, runtime=None, user_id=AUTHORIZED_ID):
    runtime = runtime or _FakeRuntime()
    result = await (
        pc_power.pcreboot_command if action == "reboot" else pc_power.pcshutdown_command
    )(runtime, _update(user_id=user_id), _ctx(*args))
    return runtime, result


# --- platform and authorization gates ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["linux", "darwin", "freebsd12"])
@pytest.mark.parametrize("action", ["reboot", "shutdown"])
async def test_non_windows_is_refused_before_anything_runs(monkeypatch, platform, action):
    monkeypatch.setattr(pc_power, "_platform", lambda: platform)
    calls: list[list[str]] = []
    monkeypatch.setattr(pc_power, "_invoke_shutdown", lambda argv: calls.append(argv) or (0, ""))

    runtime, result = await _run(action)

    assert calls == [], "a non-Windows host must never reach shutdown.exe"
    assert result["ok"] is False
    assert result["error_code"] == "pc_power_windows_only"
    assert result["request_outcome"] == "rejected"
    assert "Windows" in runtime.sent[-1]
    assert platform in runtime.sent[-1]
    assert pc_power._pending() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reboot", "shutdown"])
async def test_unauthorized_actor_cannot_power_the_host(windows, action):
    runtime, result = await _run(action, user_id=999)

    assert windows == []
    assert result["error_code"] == "pc_power_unauthorized"
    assert "authorized" in runtime.sent[-1].lower()


# --- scheduling -------------------------------------------------------------


@pytest.mark.asyncio
async def test_pcreboot_schedules_one_cancellable_countdown(windows):
    runtime, result = await _run("reboot")

    assert windows == [[pc_power._shutdown_exe(), "/r", "/f", "/t", "10", "/c", "Hashi /pcreboot"]]
    assert result["ok"] is True
    assert result["seconds"] == 10
    assert result["effective_at"] == "12:34:56"
    assert result["cancel_command"] == "/pcreboot cancel"
    expected = ui_language.tr("pcpower.reboot.ack", seconds=10, when="12:34:56", command="pcreboot")
    assert runtime.sent[-1] == expected
    assert ui_language.tr("pcpower.action.reboot") in runtime.sent[-1] or "restart" in runtime.sent[-1]


@pytest.mark.asyncio
async def test_pcshutdown_uses_the_shutdown_flag(windows):
    runtime, result = await _run("shutdown")

    assert windows == [[pc_power._shutdown_exe(), "/s", "/f", "/t", "10", "/c", "Hashi /pcshutdown"]]
    assert result["ok"] is True
    assert result["action"] == "shutdown"
    assert "/pcshutdown cancel" in runtime.sent[-1]


@pytest.mark.asyncio
async def test_a_retried_invocation_never_reaches_the_os_twice(windows):
    runtime, first = await _run("reboot")
    _, second = await _run("reboot", runtime=runtime)

    assert first["ok"] is True
    assert len(windows) == 1, "a retry inside the window must not schedule a second restart"
    assert second["ok"] is False
    assert second["error_code"] == "pc_power_already_scheduled"
    assert second["remaining_seconds"] >= 1
    assert "cancel" in runtime.sent[-1]


@pytest.mark.asyncio
async def test_an_expired_countdown_does_not_block_a_fresh_request(windows, monkeypatch):
    clock = _clock(monkeypatch)
    runtime, _ = await _run("reboot")
    clock["mono"] += 11

    _, second = await _run("reboot", runtime=runtime)

    assert second["ok"] is True
    assert len(windows) == 2


@pytest.mark.asyncio
async def test_the_command_does_not_block_while_the_countdown_runs(windows):
    """The handler returns at once; the OS owns the countdown, not the session."""

    import time as _time

    started = _time.monotonic()
    runtime, result = await _run("reboot", "300")
    elapsed = _time.monotonic() - started

    assert result["ok"] is True
    assert elapsed < 1.0, "the handler must not wait out the buffer"
    # The countdown is still ahead of us: it has not fired inside the handler.
    pending = pc_power._pending()
    assert pending["state"] == pc_power.STATE_ACCEPTED
    assert pending["deadline_mono"] > pc_power._mono_clock()
    assert result["effective_at"] == "12:39:46"


@pytest.mark.asyncio
async def test_bad_arguments_are_refused_with_usage(windows):
    runtime, result = await _run("reboot", "tomorrow")

    assert windows == []
    assert result["error_code"] == "pc_power_bad_arguments"
    assert "cancel|status" in runtime.sent[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", ["1", "0", "301", "-5"])
async def test_buffer_outside_the_allowed_window_is_refused(windows, seconds):
    _, result = await _run("reboot", seconds)
    assert windows == []
    assert result["error_code"] == "pc_power_bad_arguments"


@pytest.mark.asyncio
async def test_explicit_buffer_seconds_are_honoured(windows):
    _, result = await _run("shutdown", "45")
    assert windows[0][4] == "45"
    assert result["seconds"] == 45


# --- cancellation and status ------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_aborts_the_pending_countdown_and_clears_it(windows, monkeypatch):
    runtime, _ = await _run("reboot")

    def _abort(argv):
        windows.append(list(argv))
        return 0, ""

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _abort)
    _, result = await _run("reboot", "cancel", runtime=runtime)

    assert windows[-1] == [pc_power._shutdown_exe(), "/a"]
    assert result["ok"] is True and result["cancelled"] is True
    assert pc_power._pending() is None
    assert "Cancelled" in runtime.sent[-1] or "å·²ä¸­æ­¢" in runtime.sent[-1]

    # After a cancel the next request really does schedule again.
    monkeypatch.setattr(pc_power, "_invoke_shutdown", lambda argv: windows.append(argv) or (0, ""))
    _, again = await _run("reboot", runtime=runtime)
    assert again["ok"] is True


@pytest.mark.asyncio
async def test_cancel_with_nothing_pending_never_touches_the_system(windows):
    """Windows' ``/a`` aborts *any* countdown, including one HASHI never made."""

    runtime, result = await _run("shutdown", "cancel")

    assert windows == [], "without HASHI's own record there is nothing safe to abort"
    assert result["ok"] is True
    assert result["cancelled"] is False
    assert "nothing to cancel" in runtime.sent[-1].lower()


@pytest.mark.asyncio
async def test_status_reports_the_live_countdown_and_idle_state(windows, monkeypatch):
    clock = _clock(monkeypatch)
    runtime, _ = await _run("reboot")

    _, pending = await _run("reboot", "status", runtime=runtime)
    assert pending["ok"] is True and pending["pending"] is True
    assert pending["remaining_seconds"] == 10

    # The countdown is host-wide: another Agent is told about the same one.
    _, other_agent = await _run("reboot", "status")
    assert other_agent["pending"] is True
    assert other_agent["action"] == "reboot"

    clock["mono"] += 11
    _, idle = await _run("reboot", "status")
    assert idle["pending"] is False


# --- truthful failures ------------------------------------------------------


@pytest.mark.asyncio
async def test_access_denied_names_the_permission_problem_and_the_next_step(windows, monkeypatch):
    monkeypatch.setattr(pc_power, "_invoke_shutdown", lambda argv: (5, "Access is denied."))
    runtime, result = await _run("reboot")

    assert result["ok"] is False
    assert result["error_code"] == "pc_power_permission_required"
    message = runtime.sent[-1]
    assert "administrator" in message.lower()
    assert "Next step" in message
    assert "Access is denied" in message
    assert pc_power._pending() is None


@pytest.mark.asyncio
async def test_a_missing_shutdown_exe_is_reported_as_such(windows, monkeypatch):
    def _boom(argv):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _boom)
    runtime, result = await _run("shutdown")

    assert result["error_code"] == "pc_power_shutdown_exe_missing"
    assert pc_power._shutdown_exe() in runtime.sent[-1]


@pytest.mark.asyncio
async def test_a_timeout_is_reported_as_unknown_not_as_done(windows, monkeypatch):
    """A timeout is not a refusal: Windows may have accepted just before."""

    def _slow(argv):
        raise subprocess.TimeoutExpired(argv, 15.0)

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _slow)
    runtime, result = await _run("reboot")

    assert result["error_code"] == "pc_power_outcome_unknown"
    assert result["request_outcome"] == "unknown", "a timeout must not be labelled rejected"
    assert "unknown" in runtime.sent[-1].lower()
    assert pc_power._pending()["state"] == pc_power.STATE_CLAIM, (
        "the attempt must stay on record, or the host looks clean while it may be"
        " counting down"
    )

    probe = _FakeRuntime()
    _, status = await _run("reboot", "status", runtime=probe)
    assert status["pending"] is False
    assert status["confirmed"] is False, "an unanswered request is not a countdown"
    assert "cannot confirm" in probe.sent[-1].lower()

    calls_before = len(windows)
    _, second = await _run("reboot", runtime=probe)
    assert second["error_code"] == "pc_power_schedule_unconfirmed"
    assert len(windows) == calls_before, "a possibly live countdown must not be doubled"


@pytest.mark.asyncio
async def test_windows_already_having_its_own_shutdown_is_not_claimed(windows, monkeypatch):
    monkeypatch.setattr(
        pc_power,
        "_invoke_shutdown",
        lambda argv: (1190, "A system shutdown has already been scheduled. (1190)"),
    )
    runtime, result = await _run("shutdown")

    assert result["ok"] is False
    assert result["error_code"] == "pc_power_already_scheduled_externally"
    assert "1190" in runtime.sent[-1]
    assert pc_power._pending() is None


@pytest.mark.asyncio
async def test_any_other_failure_carries_the_real_exit_code_and_text(windows, monkeypatch):
    monkeypatch.setattr(pc_power, "_invoke_shutdown", lambda argv: (87, "The parameter is incorrect."))
    runtime, result = await _run("reboot")

    assert result["error_code"] == "pc_power_failed"
    assert "87" in runtime.sent[-1]
    assert "parameter is incorrect" in runtime.sent[-1]


# --- argument sequence, cancel ownership, receipt delivery ------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        ("30", "garbage"),
        ("5", "now"),
        ("30", "60"),
        ("cancel", "extra"),
        ("status", "1"),
    ],
)
async def test_leftover_arguments_are_refused_before_anything_runs(windows, args):
    """A recognised first argument must not smuggle the rest past validation."""

    runtime, result = await _run("reboot", *args)

    assert windows == [], "a bad argument list must never reach shutdown.exe"
    assert result["ok"] is False
    assert result["error_code"] == "pc_power_bad_arguments"
    assert pc_power._pending() is None
    assert "Usage" in runtime.sent[-1]


@pytest.mark.asyncio
async def test_an_expired_record_is_not_cancelled_on_the_host(windows, monkeypatch):
    clock = _clock(monkeypatch)
    await _run("reboot")
    clock["mono"] += 11

    _, result = await _run("reboot", "cancel")

    assert len(windows) == 1, "only the original schedule; the stale record is not aborted"
    assert result["cancelled"] is False
    assert pc_power._pending() is None


@pytest.mark.asyncio
async def test_another_agent_cancels_the_record_itself(windows):
    """The countdown belongs to the host, so a second Agent can stop it."""

    scheduler = _FakeRuntime()
    other_agent = _FakeRuntime()
    await _run("reboot", runtime=scheduler)

    _, result = await _run("shutdown", "cancel", runtime=other_agent)

    assert windows[-1] == [pc_power._shutdown_exe(), "/a"]
    assert result["ok"] is True and result["cancelled"] is True
    assert result["action"] == "reboot", "the receipt names what was really cancelled"
    assert pc_power._pending() is None
    assert "restart" in other_agent.sent[-1].lower() or "é‡å¯" in other_agent.sent[-1]


@pytest.mark.asyncio
async def test_the_receipt_is_delivered_outside_the_host_lock(windows):
    class _LockProbe(_FakeRuntime):
        def __init__(self):
            super().__init__()
            self.lock_state_during_send: list[bool] = []

        async def send_long_message(self, chat_id, text, **kwargs):  # noqa: ANN001
            self.lock_state_during_send.append(pc_power._lock().locked())
            await super().send_long_message(chat_id, text, **kwargs)

    runtime = _LockProbe()
    await _run("reboot", runtime=runtime)
    await _run("reboot", "cancel", runtime=runtime)

    assert runtime.lock_state_during_send == [False, False]


@pytest.mark.asyncio
async def test_a_blocked_receipt_never_delays_a_cancel(windows):
    """A slow send must not hold the lock a cancel needs to reach Windows."""

    release = asyncio.Event()

    class _SlowRuntime(_FakeRuntime):
        async def send_long_message(self, chat_id, text, **kwargs):  # noqa: ANN001
            if "scheduled" in text:
                await release.wait()
            await super().send_long_message(chat_id, text, **kwargs)

    slow = _SlowRuntime()
    scheduling = asyncio.create_task(pc_power.pcreboot_command(slow, _update(), _ctx()))
    for _ in range(500):
        if pc_power._pending() is not None:
            break
        await asyncio.sleep(0.01)
    assert pc_power._pending() is not None

    cancel_runtime = _FakeRuntime()
    result = await asyncio.wait_for(
        pc_power.pcshutdown_command(cancel_runtime, _update(), _ctx("cancel")),
        timeout=5.0,
    )

    assert result["cancelled"] is True
    assert windows[-1] == [pc_power._shutdown_exe(), "/a"]

    release.set()
    await asyncio.wait_for(scheduling, timeout=5.0)


def test_each_command_invocation_gets_its_own_receipt_identity():
    first = pc_power._invocation_identity(SimpleNamespace(update_id=101))
    replay = pc_power._invocation_identity(SimpleNamespace(update_id=101))
    second = pc_power._invocation_identity(SimpleNamespace(update_id=102))

    assert first == replay, "replaying one update must still deduplicate"
    assert first != second, "two commands may never share one delivered receipt"


@pytest.mark.asyncio
async def test_receipts_carry_the_invocation_identity_as_request_and_publication(windows):
    class _Capture(_FakeRuntime):
        def __init__(self):
            super().__init__()
            self.calls: list[dict] = []

        async def send_long_message(self, chat_id, text, **kwargs):  # noqa: ANN001
            self.calls.append(dict(kwargs))
            await super().send_long_message(chat_id, text, **kwargs)

    runtime = _Capture()
    await _run("reboot", runtime=runtime)
    await _run("reboot", "cancel", runtime=runtime)

    request_ids = [call.get("request_id") for call in runtime.calls]
    assert all(request_ids), "every receipt needs a delivery identity"
    assert len(set(request_ids)) == len(request_ids)
    assert [call.get("publication_key") for call in runtime.calls] == request_ids


# --- one countdown shared by every Function Worker of the instance ----------

CODE_ROOT = Path(pc_power.__file__).resolve().parents[2]

# A stand-in for "the same command arriving at a different Agent's Worker": a
# separate process with its own module state and its own interpreter, sharing
# only the instance state directory.  Its OS call is a stub, so nothing here can
# restart or power off the machine.
_WORKER_DRIVER = r'''
import json
import sys

sys.path.insert(0, sys.argv[1])
from orchestrator.commands import pc_power

calls = []


def _fake(argv):
    calls.append(list(argv))
    return 0, ""


pc_power._invoke_shutdown = _fake

mode = sys.argv[2]
if mode == "schedule":
    _text, result = pc_power._schedule_with_host_lock("reboot", 30, "pcreboot", "child")
elif mode == "cancel":
    _text, result = pc_power._cancel_with_host_lock("reboot", "pcreboot")
else:
    raise SystemExit(2)

print(json.dumps({"result": result, "calls": calls, "pending": pc_power._pending()}, ensure_ascii=False))
'''


def _driver_path(tmp_path: Path) -> Path:
    path = tmp_path / "worker_driver.py"
    if not path.exists():
        path.write_text(_WORKER_DRIVER, encoding="utf-8")
    return path


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    env["BRIDGE_HOME"] = str(Path(os.environ["BRIDGE_HOME"]))
    return env


def _run_worker(tmp_path: Path, mode: str) -> dict:
    completed = subprocess.run(
        [sys.executable, "-B", str(_driver_path(tmp_path)), str(CODE_ROOT), mode],
        capture_output=True,
        text=True,
        timeout=180,
        env=_worker_env(),
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_an_independent_worker_cancels_the_countdown_another_worker_scheduled(tmp_path):
    """The record cannot live in one Worker's memory: Agents are separate processes."""

    scheduled = _run_worker(tmp_path, "schedule")
    assert scheduled["result"]["ok"] is True
    assert scheduled["result"]["seconds"] == 30

    cancelled = _run_worker(tmp_path, "cancel")

    assert cancelled["result"]["cancelled"] is True, "a second Worker must see the same countdown"
    assert cancelled["calls"] == [[pc_power._shutdown_exe(), "/a"]]
    assert cancelled["pending"] is None, "the shared record is cleared for everyone"


def test_two_independent_workers_never_schedule_twice(tmp_path):
    """Concurrent Workers must not each send their own restart to Windows."""

    driver = str(_driver_path(tmp_path))
    env = _worker_env()
    processes = [
        subprocess.Popen(
            [sys.executable, "-B", driver, str(CODE_ROOT), "schedule"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for _ in range(2)
    ]
    outputs = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=180)
        assert process.returncode == 0, stderr
        outputs.append(json.loads(stdout.strip().splitlines()[-1]))

    scheduled = [item for item in outputs if item["result"].get("ok") is True]
    already = [
        item
        for item in outputs
        if item["result"].get("error_code") == "pc_power_already_scheduled"
    ]
    assert len(scheduled) == 1, f"exactly one Worker may schedule: {outputs}"
    assert len(already) == 1, f"the other must be told it is already pending: {outputs}"
    assert sum(len(item["calls"]) for item in outputs) == 1, "Windows saw exactly one schedule"


# --- the recorded window starts when Windows accepted it --------------------


@pytest.mark.asyncio
async def test_a_slow_dispatch_does_not_expire_the_cancel_window(windows, monkeypatch):
    """A busy thread must not make HASHI believe the window closed early."""

    clock = _clock(monkeypatch)

    def _slow_schedule(argv):
        windows.append(list(argv))
        if "/t" in argv:
            # The call sat in the worker queue for 6s before Windows accepted a
            # 5s countdown: HASHI's own clock must not start before that point.
            clock["mono"] += 6.0
            clock["wall"] += 6.0
        return 0, ""

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _slow_schedule)

    _, result = await _run("reboot", "5")

    assert result["ok"] is True
    pending = pc_power._pending()
    assert pending["deadline_mono"] == pytest.approx(clock["mono"] + 5.0), (
        "the deadline must be measured from the moment Windows accepted the countdown"
    )

    _, cancel = await _run("reboot", "cancel")

    assert cancel["cancelled"] is True, "Windows is still counting down, so a cancel must reach it"
    assert windows[-1] == [pc_power._shutdown_exe(), "/a"]


@pytest.mark.asyncio
async def test_an_unavailable_host_lock_never_touches_the_system(windows, monkeypatch):
    """No lock means no proof about the host state, so nothing is attempted."""

    @contextmanager
    def _busy():
        raise pc_power._HostStateBusy("held by another Worker")
        yield  # pragma: no cover - unreachable

    monkeypatch.setattr(pc_power, "_host_state_lock", _busy)

    runtime, result = await _run("reboot")

    assert windows == [], "without the shared lock the OS must not be called"
    assert result["error_code"] == "pc_power_host_busy"
    assert pc_power._pending() is None
    assert "again" in runtime.sent[-1].lower() or "稍后" in runtime.sent[-1]


# --- the record is established before Windows is asked ----------------------


@pytest.mark.asyncio
async def test_an_unwritable_state_file_stops_the_request_before_windows(windows, monkeypatch):
    """Proving the record is writable belongs *before* scheduling, not after."""

    def _no_write(_record):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(pc_power, "_write_record", _no_write)

    runtime, result = await _run("reboot")

    assert windows == [], "nothing may be scheduled that HASHI cannot record"
    assert result["ok"] is False
    assert result["error_code"] == "pc_power_state_unwritable"
    assert "nothing" in runtime.sent[-1].lower()
    assert pc_power._pending() is None


@pytest.mark.asyncio
async def test_an_unrecordable_acceptance_is_aborted_in_the_same_operation(windows, monkeypatch):
    """Windows accepted, the accepted record did not land: never leave it running."""

    real_write = pc_power._write_record

    def _fail_accepted(record):
        if record.get("state") == pc_power.STATE_ACCEPTED:
            raise OSError(28, "No space left on device")
        return real_write(record)

    monkeypatch.setattr(pc_power, "_write_record", _fail_accepted)

    runtime, result = await _run("reboot", "30")

    assert windows == [
        [pc_power._shutdown_exe(), "/r", "/f", "/t", "30", "/c", "Hashi /pcreboot"],
        [pc_power._shutdown_exe(), "/a"],
    ], "the countdown HASHI could not record must not be left counting down"
    assert result["ok"] is False
    assert result["error_code"] == "pc_power_state_unrecorded_aborted"
    assert result["aborted"] is True
    assert pc_power._pending() is None
    assert "no restart or shutdown is counting down" in runtime.sent[-1].lower()


@pytest.mark.asyncio
async def test_a_failed_abort_is_reported_as_a_possibly_live_countdown(windows, monkeypatch):
    """If the abort does not take, say so and never pretend the host is clean."""

    real_write = pc_power._write_record

    def _fail_accepted(record):
        if record.get("state") == pc_power.STATE_ACCEPTED:
            raise OSError(28, "No space left on device")
        return real_write(record)

    monkeypatch.setattr(pc_power, "_write_record", _fail_accepted)

    def _os(argv):
        windows.append(list(argv))
        if "/a" in argv:
            return 5, "Access is denied."
        return 0, ""

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _os)

    runtime, result = await _run("reboot", "30")

    assert result["error_code"] == "pc_power_state_unrecorded_live"
    assert "shutdown /a" in runtime.sent[-1]
    # The claim stays behind: the host must not look clean to the next Worker.
    assert pc_power._pending()["state"] == pc_power.STATE_CLAIM

    probe = _FakeRuntime()
    _, status = await _run("reboot", "status", runtime=probe)
    assert status["pending"] is False, "an unproven attempt is not a countdown"
    assert status["confirmed"] is False

    calls_before = len(windows)
    _, cancel = await _run("reboot", "cancel", runtime=probe)
    assert cancel["cancelled"] is False
    assert cancel["error_code"] == "pc_power_state_unconfirmed"
    assert len(windows) == calls_before, "an unproven countdown must not be aborted blind"
    assert "shutdown /a" in probe.sent[-1]


@pytest.mark.asyncio
async def test_an_unproven_attempt_without_completion_keeps_protection(windows, monkeypatch):
    """A crashed Worker has no completion time from which to expire its claim."""

    clock = _clock(monkeypatch)
    now = clock["mono"]
    pc_power._write_record(
        {
            "version": pc_power.STATE_VERSION,
            "state": pc_power.STATE_CLAIM,
            "boot_id": pc_power._boot_identity(),
            "action": "reboot",
            "seconds": 30,
            "claimed_mono": now - 600.0,
            "claimed_wall": clock["wall"] - 600.0,
            "request_id": "crashed-worker",
            "worker_pid": 999999,
        }
    )

    runtime, status = await _run("reboot", "status")
    assert status["request_outcome"] == "unknown", "a write time cannot prove the countdown is over"
    _, result = await _run("reboot", runtime=runtime)
    assert result["error_code"] == "pc_power_schedule_unconfirmed"
    _, cancel = await _run("reboot", "cancel", runtime=runtime)
    assert cancel["request_outcome"] == "unknown"
    assert windows == [], "a possibly pending countdown must not be repeated or blindly cancelled"


# --- the window is measured on the monotonic clock --------------------------


@pytest.mark.asyncio
async def test_a_wall_clock_jump_forward_never_closes_the_cancel_window(windows, monkeypatch):
    """A clock correction is not evidence that Windows stopped counting down."""

    clock = _clock(monkeypatch)
    await _run("reboot", "300")

    clock["wall"] += 86400.0  # the host's wall clock jumps a day forward
    clock["mono"] += 5.0  # five real seconds pass

    _, result = await _run("reboot", "cancel")

    assert result["cancelled"] is True, "the window is still open, so a cancel must reach Windows"
    assert windows[-1] == [pc_power._shutdown_exe(), "/a"]
    assert pc_power._pending() is None


@pytest.mark.asyncio
async def test_a_record_from_a_previous_boot_is_not_a_live_countdown(windows):
    """The monotonic clock restarts at boot, so yesterday's record proves nothing."""

    now = pc_power._mono_clock()
    pc_power._write_record(
        {
            "version": pc_power.STATE_VERSION,
            "state": pc_power.STATE_ACCEPTED,
            "boot_id": pc_power._boot_identity(),
            "action": "reboot",
            "seconds": 300,
            "scheduled_mono": now + 5_000.0,  # written on an earlier boot
            "deadline_mono": now + 5_300.0,
            "scheduled_wall": pc_power._wall_clock(),
            "deadline_wall": pc_power._wall_clock() + 300.0,
            "effective_at": "00:00:00",
            "request_id": "previous-boot",
            "worker_pid": 1,
        }
    )

    runtime, status = await _run("reboot", "status")
    assert status["pending"] is False
    assert pc_power._pending() is None

    _, cancel = await _run("reboot", "cancel", runtime=runtime)
    assert cancel["cancelled"] is False
    assert windows == [], "a previous boot's record says nothing about this one"


# --- an unproven attempt covers its whole window ----------------------------


@pytest.mark.asyncio
async def test_an_unanswered_attempt_keeps_the_host_busy_for_its_whole_window(
    windows, monkeypatch
):
    """A 300s request that never answered cannot be forgotten after 25s."""

    clock = _clock(monkeypatch)

    def _slow(argv):
        raise subprocess.TimeoutExpired(argv, 15.0)

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _slow)
    await _run("reboot", "300")

    clock["mono"] += 60.0  # well past any short claim TTL
    probe = _FakeRuntime()
    _, status = await _run("reboot", "status", runtime=probe)
    assert status["confirmed"] is False, "the outcome is still unknown at 60s"

    calls_before = len(windows)
    _, blocked = await _run("reboot", runtime=probe)
    assert blocked["error_code"] == "pc_power_schedule_unconfirmed"
    assert len(windows) == calls_before, "a countdown may still be running"

    # Past the bounded OS call plus the whole window it could have started.
    clock["mono"] += 300.0 + pc_power.INVOKE_TIMEOUT_SECONDS + 5.0
    _, settled = await _run("reboot", "status", runtime=probe)
    assert settled["pending"] is False
    assert pc_power._pending() is None, "the attempt can no longer be running"

    monkeypatch.setattr(pc_power, "_invoke_shutdown", lambda argv: windows.append(list(argv)) or (0, ""))
    _, fresh = await _run("reboot")
    assert fresh["ok"] is True, "once the window is over a new command is allowed"
    assert windows, "and it reaches the OS"


@pytest.mark.asyncio
async def test_a_record_from_another_boot_is_never_cancelled(windows, monkeypatch):
    """Boot uptimes overlap, so monotonic age alone proves nothing."""

    clock = _clock(monkeypatch)
    # Previous boot: 60s of uptime, a 300s countdown recorded.  This boot is at
    # 90s, so the record looks 30s old if only the monotonic clock is consulted.
    pc_power._write_record(
        {
            "version": pc_power.STATE_VERSION,
            "state": pc_power.STATE_ACCEPTED,
            "boot_id": "win-boot:previous-boot",
            "action": "reboot",
            "seconds": 300,
            "scheduled_mono": clock["mono"] - 30.0,
            "deadline_mono": clock["mono"] + 270.0,
            "scheduled_wall": clock["wall"] - 30.0,
            "deadline_wall": clock["wall"] + 270.0,
            "effective_at": "00:00:00",
            "request_id": "previous-boot",
            "worker_pid": 1,
        }
    )

    runtime = _FakeRuntime()
    _, status = await _run("reboot", "status", runtime=runtime)
    assert status["pending"] is False, "another boot's countdown is not live here"

    _, cancel = await _run("reboot", "cancel", runtime=runtime)
    assert cancel["cancelled"] is False
    assert windows == [], "an unrelated record must never make HASHI send /a"


@pytest.mark.asyncio
async def test_a_record_without_a_boot_identity_is_unproven_not_live(windows, monkeypatch):
    """A record from an older build cannot prove which boot it belongs to."""

    clock = _clock(monkeypatch)
    now = pc_power._mono_clock()
    pc_power._write_record(
        {
            "version": pc_power.STATE_MONOTONIC_VERSION,
            "state": pc_power.STATE_ACCEPTED,
            "action": "reboot",
            "seconds": 300,
            "scheduled_mono": now - 30.0,
            "deadline_mono": now + 270.0,
            "scheduled_wall": clock["wall"] - 30.0,
            "deadline_wall": clock["wall"] + 270.0,
            "effective_at": "00:00:00",
            "request_id": "older-build",
            "worker_pid": 1,
        }
    )

    runtime = _FakeRuntime()
    _, status = await _run("reboot", "status", runtime=runtime)
    assert status["pending"] is False, "an unprovable record is not a countdown"
    assert status["confirmed"] is False
    assert windows == []

    _, blocked = await _run("reboot", runtime=runtime)
    assert blocked["error_code"] == "pc_power_schedule_unconfirmed"
    assert windows == [], "it may still be counting down, so nothing is sent"

    _, cancel = await _run("reboot", "cancel", runtime=runtime)
    assert cancel["cancelled"] is False
    assert windows == [], "and it is never aborted blind"

    clock["mono"] += 300.0 + pc_power.INVOKE_TIMEOUT_SECONDS + 5.0
    _, settled = await _run("reboot", "status", runtime=runtime)
    assert settled["pending"] is False
    assert pc_power._pending() is None, "once its whole window is over it is dropped"


@pytest.mark.asyncio
async def test_a_claim_from_another_boot_does_not_block_a_new_schedule(windows):
    """A claim is an in-flight attempt; a reboot proves it is not in flight."""

    now = pc_power._mono_clock()
    pc_power._write_record(
        {
            "version": pc_power.STATE_VERSION,
            "state": pc_power.STATE_CLAIM,
            "boot_id": "win-boot:previous-boot",
            "action": "reboot",
            "seconds": 300,
            "claimed_mono": now - 1.0,
            "claimed_wall": pc_power._wall_clock(),
            "request_id": "previous-boot",
            "worker_pid": 1,
        }
    )

    _, result = await _run("reboot")

    assert result["ok"] is True
    assert len(windows) == 1, "the stale claim must not block this boot's request"


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_write_fails", [False, True])
async def test_a_slow_pre_write_cannot_shorten_the_unresolved_window(
    windows, monkeypatch, completion_write_fails,
):
    clock = _clock(monkeypatch)
    real_write = pc_power._write_record

    def _stalling_write(record):
        if not windows:
            # Delay every pre-write, including the last write before dispatch.
            clock["mono"] += 30.0
        elif completion_write_fails:
            raise OSError("could not save the timeout result")
        return real_write(record)

    def _slow(argv):
        windows.append(list(argv))
        clock["mono"] += pc_power.INVOKE_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired(argv, pc_power.INVOKE_TIMEOUT_SECONDS)

    monkeypatch.setattr(pc_power, "_write_record", _stalling_write)
    monkeypatch.setattr(pc_power, "_invoke_shutdown", _slow)

    seconds = 300
    runtime, first = await _run("reboot", str(seconds))
    assert first["request_outcome"] == "unknown"
    finished = clock["mono"]

    # Windows could have accepted immediately before the timeout.
    clock["mono"] = finished + seconds - 1
    _, status = await _run("reboot", "status", runtime=runtime)
    assert status["request_outcome"] == "unknown"
    _, blocked = await _run("reboot", runtime=runtime)
    assert blocked["error_code"] == "pc_power_schedule_unconfirmed"
    assert len(windows) == 1

    clock["mono"] = finished + seconds + pc_power.UNCONFIRMED_SLACK_SECONDS + 1
    _, settled = await _run("reboot", "status", runtime=runtime)
    if completion_write_fails:
        assert settled["request_outcome"] == "unknown"
        assert pc_power._pending() is not None
    else:
        assert settled["pending"] is False
        assert "request_outcome" not in settled
        assert pc_power._pending() is None


@pytest.mark.asyncio
async def test_a_clock_correction_is_not_a_reboot(windows, monkeypatch):
    """An estimated boot identity may never discard a countdown as stale."""

    clock = _clock(monkeypatch)
    monkeypatch.setattr(
        pc_power,
        "_boot_identity",
        lambda: f"{pc_power.BOOT_ESTIMATE_PREFIX}{int(clock['wall'] - clock['mono'])}",
    )

    _, first = await _run("reboot", "300")
    assert first["ok"] is True
    assert pc_power._pending() is not None

    # The host clock is corrected forward by a day.  The estimate moves with it,
    # but nothing restarted and Windows is still counting that countdown down.
    clock["wall"] += 86_400.0
    clock["mono"] += 10.0

    runtime = _FakeRuntime()
    _, status = await _run("reboot", "status", runtime=runtime)
    assert status["pending"] is False
    assert status["confirmed"] is False, "an unprovable identity is not a reboot"
    assert pc_power._pending() is not None, "the countdown must not be dropped"

    _, blocked = await _run("reboot", runtime=runtime)
    assert blocked["error_code"] == "pc_power_schedule_unconfirmed"
    assert len(windows) == 1, "no second countdown on the host"

    _, cancel = await _run("reboot", "cancel", runtime=runtime)
    assert cancel["cancelled"] is False
    assert cancel["request_outcome"] == "unknown"
    assert len(windows) == 1, "and /a is never sent blind"


@pytest.mark.asyncio
async def test_a_kernel_identity_survives_a_reader_that_can_only_estimate(windows, monkeypatch):
    """Losing the kernel API must not turn a live countdown into a stale record."""

    clock = _clock(monkeypatch)
    now = pc_power._mono_clock()
    pc_power._write_record(
        {
            "version": pc_power.STATE_VERSION,
            "state": pc_power.STATE_ACCEPTED,
            "boot_id": "win-boot:133400000000000000",
            "action": "reboot",
            "seconds": 300,
            "scheduled_mono": now - 30.0,
            "deadline_mono": now + 270.0,
            "scheduled_wall": clock["wall"] - 30.0,
            "deadline_wall": clock["wall"] + 270.0,
            "effective_at": "00:00:00",
            "request_id": "kernel-boot",
            "worker_pid": 1,
        }
    )
    monkeypatch.setattr(
        pc_power,
        "_boot_identity",
        lambda: f"{pc_power.BOOT_ESTIMATE_PREFIX}1700000000",
    )

    runtime = _FakeRuntime()
    _, status = await _run("reboot", "status", runtime=runtime)
    assert status["pending"] is False
    assert status["confirmed"] is False
    assert pc_power._pending() is not None, "the countdown is kept, not ruled out"

    _, blocked = await _run("reboot", runtime=runtime)
    assert blocked["error_code"] == "pc_power_schedule_unconfirmed"
    assert windows == [], "a possibly live countdown is never doubled"


# --- discovery: catalogue, panel boundary, menu -----------------------------


def test_commands_are_registered_and_instance_wide_only():
    commands = runtime_command_map()
    for name in ("pcreboot", "pcshutdown"):
        assert name in commands, f"/{name} must be registered"
        assert commands[name].scope == SCOPE_GLOBAL
        assert commands[name].panel_category == "host"
        # Instance-wide commands carry no confirm dialog: the countdown is the
        # guard the card asked for.
        assert commands[name].danger_confirm is False
    assert check_panel_scope("pcreboot", [], "agent") == "command_not_in_panel"
    assert check_panel_scope("pcshutdown", [], "agent") == "command_not_in_panel"
    assert check_panel_scope("pcreboot", [], "global") is None
    assert check_panel_scope("pcshutdown", ["cancel"], "global") is None


def test_catalogue_exposes_them_with_localized_names_and_actions():
    english = build_command_catalog(runtime_commands=load_runtime_commands())
    chinese = build_command_catalog(locale="zh-CN", runtime_commands=load_runtime_commands())
    en_rows = {row["name"]: row for row in english["commands"]}
    zh_rows = {row["name"]: row for row in chinese["commands"]}

    for name in ("pcreboot", "pcshutdown"):
        assert name in en_rows, f"/{name} must be discoverable in the catalogue"
        assert en_rows[name]["scope"] == SCOPE_GLOBAL
        assert en_rows[name]["panel_category"] == "host"
        assert en_rows[name]["panels"]["global"] is True
        assert en_rows[name]["panels"]["agent"] is False
        assert en_rows[name]["menu_visible"] is True
        assert zh_rows[name]["description"] != en_rows[name]["description"]
        templates = {a["command_template"] for a in en_rows[name]["actions"]["global"]}
        assert f"/{name}" in templates
        assert f"/{name} cancel" in templates
        for action in en_rows[name]["actions"]["global"]:
            assert ui_language.tr(action["label_key"], locale="en") != action["label_key"]
            assert ui_language.tr(action["label_key"], locale="zh-CN") != action["label_key"]
            assert ui_language.tr(action["label_key"], locale="zh-TW") != action["label_key"]


def test_every_locale_names_both_commands_and_explains_the_scope():
    for locale in ("en", "zh-CN", "zh-TW"):
        for name in ("pcreboot", "pcshutdown"):
            text = ui_language.command_description(name, "fallback", locale=locale)
            assert text != "fallback", (locale, name)
            assert "HASHI" in text, (locale, name)


def test_telegram_menu_advertises_the_commands(monkeypatch, tmp_path):
    from orchestrator import runtime_command_binding

    monkeypatch.setattr(runtime_command_binding, "private_wol_available", lambda *_: False)
    runtime = SimpleNamespace(
        name="menu-probe",
        global_config=SimpleNamespace(project_root=tmp_path, instance_id="HASHI7"),
    )
    names = [c.command for c in runtime_command_binding.get_flexible_bot_commands(runtime)]
    assert "pcreboot" in names
    assert "pcshutdown" in names


def test_host_power_never_reuses_the_hashi_restart_commands():
    """``/pcreboot`` must not shadow, alias or replace ``/reboot`` / ``/restart``."""

    from orchestrator.command_specs import COMMAND_SPECS
    from orchestrator.runtime_command_binding import COMMAND_BINDINGS

    commands = runtime_command_map()
    assert commands["pcreboot"].callback is pc_power.pcreboot_command
    assert commands["pcshutdown"].callback is pc_power.pcshutdown_command

    # ``/reboot`` and ``/restart`` are native commands.  Host power must not
    # appear as a spec, a binding or a registry override of either name, which
    # is how "restart HASHI" and "restart this PC" stay tellable apart.
    spec_names = {spec.name for spec in COMMAND_SPECS}
    binding_names = {binding.name for binding in COMMAND_BINDINGS}
    assert not ({"pcreboot", "pcshutdown"} & spec_names)
    assert not ({"pcreboot", "pcshutdown"} & binding_names)
    # ``/restart`` is a registry command of its own; it must keep its callback.
    if "restart" in commands:
        assert commands["restart"].callback not in (
            pc_power.pcreboot_command,
            pc_power.pcshutdown_command,
        )
    assert "reboot" not in commands, "/reboot stays the native Agent reboot"
# HASHI-Fingerprint: hfp_194fc23dbf9c4f57a55e25e1404233db
