"""Host power commands: ``/pcreboot`` and ``/pcshutdown``.

Every OS call in this file is stubbed through the module's own ``_invoke_shutdown``
seam: nothing here restarts or shuts down the machine running the tests.  The
command surface itself (scope, catalog, panel boundary, localization, menu) is
exercised against the real registry, so those assertions are not simulations.
"""

from __future__ import annotations

import asyncio
import subprocess
from datetime import datetime, timedelta, timezone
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
def _fresh_host_state():
    """The live countdown belongs to the host, so each case starts without one."""

    pc_power._reset_host_state()
    yield
    pc_power._reset_host_state()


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
    runtime, _ = await _run("reboot")
    later = pc_power._monotonic() + 11
    monkeypatch.setattr(pc_power, "_monotonic", lambda: later)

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
    assert pc_power._pending()["deadline"] > pc_power._monotonic()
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
    assert "Cancelled" in runtime.sent[-1] or "已中止" in runtime.sent[-1]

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
    runtime, _ = await _run("reboot")

    _, pending = await _run("reboot", "status", runtime=runtime)
    assert pending["ok"] is True and pending["pending"] is True
    assert pending["remaining_seconds"] == 10

    # The countdown is host-wide: another Agent is told about the same one.
    _, other_agent = await _run("reboot", "status")
    assert other_agent["pending"] is True
    assert other_agent["action"] == "reboot"

    later = pc_power._monotonic() + 11
    monkeypatch.setattr(pc_power, "_monotonic", lambda: later)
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
    def _slow(argv):
        raise subprocess.TimeoutExpired(argv, 15.0)

    monkeypatch.setattr(pc_power, "_invoke_shutdown", _slow)
    runtime, result = await _run("reboot")

    assert result["error_code"] == "pc_power_outcome_unknown"
    assert "unknown" in runtime.sent[-1].lower()
    assert pc_power._pending() is None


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
    await _run("reboot")
    later = pc_power._monotonic() + 11
    monkeypatch.setattr(pc_power, "_monotonic", lambda: later)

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
    assert "restart" in other_agent.sent[-1].lower() or "重启" in other_agent.sent[-1]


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
