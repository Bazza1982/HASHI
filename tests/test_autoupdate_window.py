"""``/autoupdate``: the window, the idle estimate, the ledger and the command.

Most of this file replaces the two side-effect seams (``read_head`` /
``target_commit_and_core_change`` and ``_prepare_release``) and records the
reboot with a fake.  The Core-crossing rule is also exercised against a real
temporary git repository, because the whole point of it is what git says about
two commits; nothing touches the release tool, Windows or a real reboot.  The
command surface itself (registry, scope table, catalog, panel boundary) is the
real one, so those assertions are not simulations.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import autoupdate_window as window
from orchestrator import checkout_lease
from orchestrator import ui_language
from telegram.error import BadRequest

from orchestrator.command_registry import load_runtime_commands
from orchestrator.command_scopes import SCOPE_GLOBAL, build_command_catalog
from orchestrator.commands import autoupdate as autoupdate_command

UTC = timezone.utc
AUTHORIZED_ID = 11


def _epoch(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()


# ── window arithmetic ────────────────────────────────────────────────────────


def test_parse_hhmm_accepts_real_times_only() -> None:
    assert window.parse_hhmm("0010") == 10
    assert window.parse_hhmm("0530") == 330
    assert window.parse_hhmm("2330") == 23 * 60 + 30
    assert window.parse_hhmm("010") == 10
    assert window.parse_hhmm("2400") is None
    assert window.parse_hhmm("0090") is None
    assert window.parse_hhmm("03:30") == 3 * 60 + 30
    assert window.parse_hhmm("3:30") == 3 * 60 + 30
    assert window.parse_hhmm("23:59") == 23 * 60 + 59
    assert window.parse_hhmm("3:5") is None       # a colon spells the minutes out
    assert window.parse_hhmm("24:00") is None
    # Full-width and Arabic-Indic digits are what ``int`` reads, so hand-typed
    # windows keep working; ``²`` is refused because ``int`` cannot read it.
    assert window.parse_hhmm("０２００") == 2 * 60
    assert window.parse_hhmm("٠٢٠٠") == 2 * 60
    assert window.parse_hhmm("０３:３０") == 3 * 60 + 30
    # ``²`` passes str.isdigit() but not int(); it must be a usage hint, not a crash.
    assert window.parse_hhmm("03:\u00b2\u00b2") is None
    assert window.parse_hhmm("0\u00b2:00") is None
    assert window.parse_hhmm("0\u00b200") is None
    assert window.parse_hhmm("") is None
    assert window.parse_hhmm(None) is None


def test_boundary_rule_is_start_inside_end_outside() -> None:
    start, end = window.parse_hhmm("0010"), window.parse_hhmm("0530")
    assert window.window_contains(start, end, 0) is False          # 00:00
    assert window.window_contains(start, end, 10) is True          # 00:10 exactly
    assert window.window_contains(start, end, 5 * 60 + 29) is True  # 05:29
    assert window.window_contains(start, end, 5 * 60 + 30) is False  # 05:30 exactly


def test_window_crossing_midnight_is_one_window() -> None:
    start, end = window.parse_hhmm("2330"), window.parse_hhmm("0130")
    assert window.window_contains(start, end, 23 * 60 + 30) is True   # 23:30
    assert window.window_contains(start, end, 30) is True             # 00:30
    assert window.window_contains(start, end, 60 + 29) is True        # 01:29
    assert window.window_contains(start, end, 60 + 30) is False       # 01:30
    assert window.window_contains(start, end, 12 * 60) is False       # 12:00


def test_zero_length_window_never_matches() -> None:
    start = end = window.parse_hhmm("0300")
    for minute in range(0, 24 * 60, 37):
        assert window.window_contains(start, end, minute) is False


def test_crossing_window_belongs_to_the_day_it_opened() -> None:
    start, end = window.parse_hhmm("2330"), window.parse_hhmm("0130")
    after_midnight = datetime(2026, 12, 2, 0, 30, tzinfo=UTC)
    before_midnight = datetime(2026, 12, 1, 23, 45, tzinfo=UTC)
    assert window.window_instance_key(start, end, after_midnight) == "2026-12-01"
    assert window.window_instance_key(start, end, before_midnight) == "2026-12-01"
    # The next night is a different window instance.
    next_night = datetime(2026, 12, 2, 23, 45, tzinfo=UTC)
    assert window.window_instance_key(start, end, next_night) == "2026-12-02"


def test_next_window_start_rolls_forward() -> None:
    start = window.parse_hhmm("0010")
    midday = _epoch(2026, 12, 1, 12, 0)
    assert window.next_window_start_epoch(start, midday, "UTC") == _epoch(
        2026, 12, 2, 0, 10
    )
    early = _epoch(2026, 12, 1, 0, 1)
    assert window.next_window_start_epoch(start, early, "UTC") == _epoch(
        2026, 12, 1, 0, 10
    )


def test_idle_gap_is_unbounded_without_a_scheduled_job() -> None:
    assert window.idle_gap_seconds(None, 1_000.0) == float("inf")
    assert window.idle_gap_seconds(1_600.0, 1_000.0) == 600.0
    assert window.idle_gap_seconds(900.0, 1_000.0) == 0.0


# ── the ledger ───────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _leased_checkouts(tmp_path, monkeypatch) -> None:
    """Keep each test's per-checkout lease out of the real user profile."""

    monkeypatch.setenv(checkout_lease.ENV_OVERRIDE, str(tmp_path / "leases"))


@pytest.fixture()
def home(tmp_path) -> Path:
    return tmp_path / "home"


def _checkout(home: Path) -> Path:
    """The worktree the fake kernel publishes from (see ``_Kernel``)."""

    return home / "code"


def test_settings_persist_and_survive_a_restart(home: Path) -> None:
    path = window.state_path(home)
    window.configure(path, start=10, end=330, timezone_name="UTC", actor="t")
    # A fresh read models the next process: the window is still there.
    settings = window.read_settings(path)
    assert settings["enabled"] is True
    assert (settings["start_text"], settings["end_text"]) == ("0010", "0530")
    assert settings["timezone"] == "UTC"
    assert window.read_settings(path)["raw"]["version"] == window.STATE_VERSION


def test_disabling_keeps_the_window_definition(home: Path) -> None:
    path = window.state_path(home)
    window.configure(path, start=23 * 60 + 30, end=90, timezone_name="UTC")
    window.disable(path)
    settings = window.read_settings(path)
    assert settings["enabled"] is False
    assert settings["start_text"] == "2330"
    assert settings["end_text"] == "0130"


def test_unreadable_ledger_is_absent_not_a_default_window(home: Path) -> None:
    path = window.state_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert window.read_settings(path)["enabled"] is False


# ── the decision ─────────────────────────────────────────────────────────────


class _Kernel:
    """The smallest Core surface ``tick`` is allowed to depend on."""

    def __init__(
        self,
        home: Path,
        *,
        next_start: float | None,
        busy: bool = False,
        request_accepted: bool = True,
        # The commit this Core is running; by default the checkout's base, so
        # an upgrade from "a"*40 to the target "b"*40 is the normal case.
        running_commit: str = "a" * 40,
        schedule_reliable: bool = True,
        operation_id: str = "op-1",
    ) -> None:
        self.global_config = SimpleNamespace(
            project_root=str(home / "code"),
            bridge_home=str(home),
            instance_id="probe",
            timezone="UTC",
        )
        reliable = schedule_reliable
        self.scheduler = SimpleNamespace(
            next_start_estimate=lambda now=None: next_start,
            idle_estimate=lambda now=None: (
                (next_start, True, "")
                if reliable
                else (None, False, "scheduler_unavailable")
            ),
            any_runtime_busy=lambda: busy,
        )
        self.reboot_manager = SimpleNamespace(active_operation=None)
        self.is_stopping = False
        self._restart_request = None
        self.reboots: list[dict] = []
        self._accepted = request_accepted
        self._operation = operation_id
        # The running Functions source commit, as the startup artifact knows it.
        self._startup_artifact = None
        if running_commit:
            self._startup_artifact = (
                SimpleNamespace(receipt=SimpleNamespace(source_commit=running_commit)),
                home,
            )

    async def request_reboot(self, **request: object) -> dict:
        self.reboots.append(dict(request))
        if not self._accepted:
            return {"accepted": False, "reason": "busy"}
        return {
            "accepted": True,
            "waiting": False,
            "record": {"id": self._operation},
            "operation": {"operation_id": self._operation},
        }


@pytest.fixture()
def seams(monkeypatch):
    """Replace the two side effects: source inspection and the release step."""

    calls: dict[str, list] = {"prepare": [], "target": []}
    state: dict[str, object] = {
        "head": "a" * 40,
        "target": "b" * 40,
        "core": (),
        "unknown": "",
        "prepare_error": None,
    }

    def _head(root):  # noqa: ANN001
        return str(state["head"])

    def _target(root, *, base_commit="", remote="origin", branch="main"):  # noqa: ANN001
        calls["target"].append((str(root), remote, branch))
        calls.setdefault("base_commit", []).append(str(base_commit))
        target = state["target"]
        return (
            None if target is None else str(target),
            tuple(state["core"]),
            str(state["unknown"]),
        )

    def _prepare(root, home, instance, *, expected_commit=""):  # noqa: ANN001
        calls["prepare"].append((str(root), str(home), instance))
        calls.setdefault("expected_commit", []).append(str(expected_commit))
        if state["prepare_error"] is not None:
            raise state["prepare_error"]
        commit = state.get("prepared_commit")
        target = str(commit if commit is not None else state["target"])
        moved = state.get("head_after_prepare")
        # A successful preparation leaves the checkout on the prepared commit;
        # ``head_after_prepare`` models a second preparation that then moves it.
        state["head"] = str(moved) if moved else target
        return {
            "target_commit": target,
            "state": "ready_to_reboot",
        }

    monkeypatch.setattr(window, "read_head", _head)
    monkeypatch.setattr(window, "target_commit_and_core_change", _target)
    monkeypatch.setattr(window, "_prepare_release", _prepare)
    return SimpleNamespace(calls=calls, state=state)


async def _tick(kernel, home: Path, at: float) -> dict | None:
    return await window.tick(kernel, clock=lambda: at)


def _enable(home: Path, *, start: str = "0010", end: str = "0530") -> Path:
    path = window.state_path(home)
    window.configure(
        path,
        start=window.parse_hhmm(start),
        end=window.parse_hhmm(end),
        timezone_name="UTC",
    )
    return path


@pytest.mark.asyncio
async def test_outside_the_window_nothing_happens(home: Path, seams) -> None:
    _enable(home)
    kernel = _Kernel(home, next_start=None)
    assert await _tick(kernel, home, _epoch(2026, 12, 2, 6, 0)) is None
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []


@pytest.mark.asyncio
async def test_agents_busy_are_waited_out_and_recorded(home: Path, seams) -> None:
    path = _enable(home)
    kernel = _Kernel(home, next_start=None, busy=True)
    assert await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0)) is None
    assert seams.calls["prepare"] == []
    assert window.read_settings(path)["pending"]["reason"] == window.SKIP_AGENTS_BUSY


@pytest.mark.asyncio
async def test_a_short_gap_is_not_an_upgrade_window(home: Path, seams) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    kernel = _Kernel(home, next_start=at + 5 * 60)
    assert await _tick(kernel, home, at) is None
    assert seams.calls["prepare"] == []
    assert window.read_settings(path)["pending"]["reason"] == window.SKIP_NO_IDLE_WINDOW


@pytest.mark.asyncio
async def test_a_heartbeat_every_20_minutes_still_leaves_a_gap(home: Path, seams) -> None:
    """The card's case: a 20-minute heartbeat must not veto a 15-minute gap."""

    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    heartbeat = at + 20 * 60
    kernel = _Kernel(home, next_start=heartbeat)
    detail = await _tick(kernel, home, at)
    assert detail is not None and detail["status"] == window.STATUS_REBOOT_PENDING
    assert seams.calls["prepare"] == [
        (str(home / "code"), str(home), "probe")
    ]
    # The preparation is pinned to the commit whose Core crossing was checked.
    assert seams.calls["expected_commit"] == ["b" * 40]
    assert kernel.reboots and kernel.reboots[0]["mode"] == "max"
    assert kernel.reboots[0]["agent_name"] == window.REBOOT_SOURCE
    assert "restart" not in kernel.reboots[0]
    record = window.read_settings(path)["raw"]["last_run"]
    assert (record["from_commit"], record["to_commit"]) == ("a" * 40, "b" * 40)
    assert record["operation_id"] == "op-1"
    assert record["status"] == window.STATUS_REBOOT_PENDING


@pytest.mark.asyncio
async def test_one_window_runs_at_most_one_upgrade(home: Path, seams) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    kernel = _Kernel(home, next_start=None)
    await _tick(kernel, home, at)
    await _tick(kernel, home, at + 60)
    await _tick(kernel, home, at + 600)
    assert len(seams.calls["prepare"]) == 1
    assert len(kernel.reboots) == 1

    # The next night is a new window instance and may run again.
    tomorrow = _epoch(2026, 12, 3, 1, 0)
    await _tick(kernel, home, tomorrow)
    assert len(seams.calls["prepare"]) == 2
    assert window.read_settings(path)["last_window"] == "2026-12-03"


@pytest.mark.asyncio
async def test_a_crossing_window_runs_once_across_midnight(home: Path, seams) -> None:
    _enable(home, start="2330", end="0130")
    kernel = _Kernel(home, next_start=None)
    await _tick(kernel, home, _epoch(2026, 12, 1, 23, 40))
    await _tick(kernel, home, _epoch(2026, 12, 2, 0, 40))
    assert len(seams.calls["prepare"]) == 1


@pytest.mark.asyncio
async def test_an_update_that_would_move_core_is_refused(home: Path, seams) -> None:
    path = _enable(home)
    seams.state["core"] = ("orchestrator/runtime_contract.py",)
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_REFUSED_CORE
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_REFUSED_CORE
    assert record["core_paths"] == ["orchestrator/runtime_contract.py"]


@pytest.mark.asyncio
async def test_already_current_source_does_not_deploy_or_restart(home: Path, seams) -> None:
    path = _enable(home)
    seams.state["target"] = seams.state["head"]
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_UP_TO_DATE
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert window.read_settings(path)["raw"]["last_run"]["status"] == (
        window.STATUS_UP_TO_DATE
    )


@pytest.mark.asyncio
async def test_an_unknown_target_is_a_failure_not_a_deploy(home: Path, seams) -> None:
    _enable(home)
    seams.state["target"] = None
    seams.state["unknown"] = "git fetch failed"
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "git fetch failed"
    assert seams.calls["prepare"] == []


@pytest.mark.asyncio
async def test_a_failed_preparation_is_reported_and_not_retried(home: Path, seams) -> None:
    path = _enable(home)
    error = RuntimeError("worktree dirty")
    error.phase = "stage_verify"  # type: ignore[attr-defined]
    seams.state["prepare_error"] = error
    kernel = _Kernel(home, next_start=None)
    at = _epoch(2026, 12, 2, 1, 0)
    detail = await _tick(kernel, home, at)
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "stage_verify"
    assert kernel.reboots == []
    # No retry loop inside the window, however long it stays open.
    await _tick(kernel, home, at + 300)
    assert len(seams.calls["prepare"]) == 1
    assert window.read_settings(path)["raw"]["last_run"]["status"] == (
        window.STATUS_DEPLOY_FAILED
    )


@pytest.mark.asyncio
async def test_a_refused_reboot_is_reported_as_such(home: Path, seams) -> None:
    path = _enable(home)
    kernel = _Kernel(home, next_start=None, request_accepted=False)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_REBOOT_FAILED
    assert detail["reason"] == "busy"
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_REBOOT_FAILED
    assert record["to_commit"] == "b" * 40


@pytest.mark.asyncio
async def test_a_window_that_closed_unused_is_recorded_and_not_made_up(
    home: Path, seams
) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    kernel = _Kernel(home, next_start=at + 60)  # never a 15-minute gap
    await _tick(kernel, home, at)
    assert window.read_settings(path)["pending"]["reason"] == window.SKIP_NO_IDLE_WINDOW

    # The window closes; the next tick after it records "not executed".
    after = _epoch(2026, 12, 2, 6, 0)
    assert await _tick(kernel, home, after) is None
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_SKIPPED
    assert record["reason"] == window.SKIP_NO_IDLE_WINDOW

    # Re-entering the same window instance later (clock correction) never
    # turns it into a late upgrade.
    await _tick(kernel, home, _epoch(2026, 12, 2, 5, 0))
    assert seams.calls["prepare"] == []


@pytest.mark.asyncio
async def test_a_claim_left_by_a_crash_is_not_replayed(home: Path, seams) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    window._write_last_run(
        path,
        window="2026-12-02",
        status=window.STATUS_RUNNING,
        detail={"started_at": at},
        now=at,
    )
    kernel = _Kernel(home, next_start=None)
    await _tick(kernel, home, at + 30)
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []


def _reboot_receipt(
    home: Path,
    *,
    request_key: str,
    status: str,
    phase: str = "finished",
    reason: str = "",
) -> str:
    """Publish the real reboot receipt this upgrade is attached to."""

    from orchestrator.reboot_receipts import RebootReceipts

    store = RebootReceipts(home)
    record = store.create(
        source=window.REBOOT_SOURCE,
        targets=("probe",),
        display_names={"probe": "Probe"},
        mode="max",
        origin={"surface": "system"},
        locale="en",
        request_key=request_key,
    )
    changes: dict[str, object] = {"status": status, "phase": phase}
    if reason:
        changes["reason"] = reason
    store.update(str(record["id"]), **changes)
    return str(record["id"])


def _pending_ledger(
    home: Path, *, at: float, request_key: str = "autoupdate:2026-12-02", pin_id: str = ""
) -> Path:
    path = window.state_path(home)
    window._write_last_run(
        path,
        window="2026-12-02",
        status=window.STATUS_REBOOT_PENDING,
        detail={
            "from_commit": "a" * 40,
            "to_commit": "b" * 40,
            "request_key": request_key,
            "operation_id": "op-9",
            "checkout_pin_id": pin_id,
            "accepted_at": at,
        },
        now=at,
    )
    return path


@pytest.mark.asyncio
async def test_an_unproven_core_check_is_never_a_pass(home: Path, seams) -> None:
    """``git diff`` failing must stop the upgrade, not be read as "no Core change"."""

    path = _enable(home)
    seams.state["unknown"] = "core source manifest unavailable"
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "core source manifest unavailable"
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert window.read_settings(path)["raw"]["last_run"]["core_check"] == "unproven"


@pytest.mark.asyncio
async def test_preparation_must_qualify_exactly_the_checked_commit(
    home: Path, seams
) -> None:
    path = _enable(home)
    seams.state["prepared_commit"] = "c" * 40  # main moved after the check
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "prepared_commit_mismatch"
    assert kernel.reboots == []
    assert window.read_settings(path)["raw"]["last_run"]["status"] == (
        window.STATUS_DEPLOY_FAILED
    )


@pytest.mark.asyncio
async def test_a_prepared_checkout_cannot_hide_a_core_crossing(home: Path, seams) -> None:
    """A checkout already prepared to a Core-moving main is still a refusal.

    The decision is taken against the running Core commit, not against the
    checkout, so a previous ``/hashideploy`` cannot make the crossing vanish.
    """

    path = _enable(home)
    running = "a" * 40
    seams.state["head"] = "b" * 40  # someone prepared the checkout to main
    seams.state["core"] = ("__main__.py",)
    kernel = _Kernel(home, next_start=None, running_commit=running)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_REFUSED_CORE
    assert seams.calls["base_commit"] == [running]
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert window.read_settings(path)["raw"]["last_run"]["status"] == (
        window.STATUS_REFUSED_CORE
    )


@pytest.mark.asyncio
async def test_a_running_core_that_cannot_be_proven_is_never_a_pass(
    home: Path, seams
) -> None:
    path = _enable(home)
    seams.state["unknown"] = "running_core_unverified"
    kernel = _Kernel(home, next_start=None, running_commit="")
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "running_core_unverified"
    assert detail["core_check"] == "unproven"
    assert seams.calls["base_commit"] == [""]
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert window.read_settings(path)["raw"]["last_run"]["core_check"] == "unproven"


@pytest.mark.asyncio
async def test_a_checkout_moved_after_preparation_is_not_rebooted(
    home: Path, seams
) -> None:
    """The preparation lock is gone by now: a newer checkout must stop us."""

    path = _enable(home)
    seams.state["head_after_prepare"] = "e" * 40  # another legit preparation
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "source_moved_before_reboot"
    assert kernel.reboots == []
    assert window.read_settings(path)["raw"]["last_run"]["status"] == (
        window.STATUS_DEPLOY_FAILED
    )


def _repo_with_prepared_core_main(tmp_path: Path) -> tuple[Path, str, str]:
    """A checkout prepared to a Core-moving main while Core runs an older code.

    Returns ``(root, running_commit, prepared_commit)``, with ``origin/main``
    pointing at the prepared commit.
    """

    root = tmp_path / "repo"
    root.mkdir()

    def run(*args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    run("init", "-q", "-b", "work")
    run("config", "user.email", "probe@example.invalid")
    run("config", "user.name", "Probe")
    (root / "orchestrator").mkdir()
    (root / "orchestrator" / "runtime_contract.py").write_text(
        "PATHS = ()\n", encoding="utf-8"
    )
    (root / "tools").mkdir()
    (root / "tools" / "release_update.py").write_text("VALUE = 1\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-q", "-m", "running source")
    running = run("rev-parse", "HEAD")
    (root / "tools" / "release_update.py").write_text("VALUE = 2\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-q", "-m", "functions only")
    (root / "orchestrator" / "runtime_contract.py").write_text(
        "PATHS = ('x',)\n", encoding="utf-8"
    )
    run("add", ".")
    run("commit", "-q", "-m", "core moves")
    prepared = run("rev-parse", "HEAD")
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True
    )
    run("remote", "add", "origin", str(bare))
    run("push", "-q", "origin", "HEAD:refs/heads/main")
    return root, running, prepared


def test_the_core_check_compares_the_running_commit_not_the_checkout(
    tmp_path: Path,
) -> None:
    root, running, prepared = _repo_with_prepared_core_main(tmp_path)
    assert window.read_head(root) == prepared  # the checkout is already prepared

    target, moved, unknown = window.target_commit_and_core_change(
        root, base_commit=running
    )
    assert (target, unknown) == (prepared, "")
    assert moved == ("orchestrator/runtime_contract.py",)

    # The checkout-based comparison is exactly what used to pass: no diff.
    same_target, nothing_moved, nothing_unknown = (
        window.target_commit_and_core_change(root, base_commit=prepared)
    )
    assert (same_target, nothing_moved, nothing_unknown) == (prepared, (), "")


def test_an_unprovable_running_commit_is_never_an_empty_diff(tmp_path: Path) -> None:
    root, running, prepared = _repo_with_prepared_core_main(tmp_path)
    assert running  # the repository does contain the running commit here

    target, moved, unknown = window.target_commit_and_core_change(
        root, base_commit=""
    )
    assert (target, moved, unknown) == (prepared, (), "running_core_unverified")

    target, moved, unknown = window.target_commit_and_core_change(
        root, base_commit="f" * 40
    )
    assert (target, moved, unknown) == (
        prepared,
        (),
        "running_core_commit_unknown",
    )


@pytest.mark.asyncio
async def test_acceptance_is_pending_not_completion(home: Path, seams) -> None:
    path = _enable(home)
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_REBOOT_PENDING
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_REBOOT_PENDING
    assert record["operation_id"] == "op-1"
    assert record["request_key"] == "autoupdate:2026-12-02"


@pytest.mark.asyncio
async def test_a_settled_reboot_is_reported_as_completed_with_its_version(
    home: Path, seams
) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    await _tick(_Kernel(home, next_start=None), home, at)
    _reboot_receipt(home, request_key="autoupdate:2026-12-02", status="succeeded")
    # The next Core, after the cutover, reads the same receipt.
    kernel = _Kernel(home, next_start=None, running_commit="b" * 40)
    await _tick(kernel, home, at + 120)
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_COMPLETED
    assert record["running_commit"] == "b" * 40


@pytest.mark.asyncio
async def test_a_rejected_reboot_is_not_reported_as_completed(
    home: Path, seams
) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    await _tick(_Kernel(home, next_start=None), home, at)
    _reboot_receipt(
        home, request_key="autoupdate:2026-12-02", status="rejected", reason="busy"
    )
    await _tick(_Kernel(home, next_start=None, running_commit="a" * 40), home, at + 120)
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_REBOOT_FAILED
    assert record["reason"] == "busy"


@pytest.mark.asyncio
async def test_success_without_a_verified_running_version_is_unconfirmed(
    home: Path, seams
) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    await _tick(_Kernel(home, next_start=None), home, at)
    _reboot_receipt(home, request_key="autoupdate:2026-12-02", status="succeeded")
    await _tick(_Kernel(home, next_start=None), home, at + 120)  # running unknown
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_REBOOT_UNCONFIRMED
    assert record["reason"] == "running_version_unverified"


@pytest.mark.asyncio
async def test_a_running_version_that_still_differs_is_unconfirmed(
    home: Path, seams
) -> None:
    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    await _tick(_Kernel(home, next_start=None), home, at)
    _reboot_receipt(home, request_key="autoupdate:2026-12-02", status="succeeded")
    kernel = _Kernel(home, next_start=None, running_commit="d" * 40)
    await _tick(kernel, home, at + 120)
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_REBOOT_UNCONFIRMED
    assert record["running_commit"] == "d" * 40


@pytest.mark.asyncio
async def test_a_missing_receipt_only_after_the_grace(home: Path, seams) -> None:
    at = _epoch(2026, 12, 2, 1, 0)
    path = _pending_ledger(home, at=at)
    kernel = _Kernel(home, next_start=None)
    await _tick(kernel, home, at + 60)
    assert window.read_settings(path)["raw"]["last_run"]["status"] == (
        window.STATUS_REBOOT_PENDING
    )
    await _tick(kernel, home, at + window.REBOOT_RECEIPT_GRACE_SECONDS + 60)
    record = window.read_settings(path)["raw"]["last_run"]
    assert record["status"] == window.STATUS_REBOOT_UNCONFIRMED
    assert record["reason"] == "reboot_receipt_missing"


@pytest.mark.asyncio
async def test_saving_the_same_window_again_does_not_reopen_it(home: Path, seams) -> None:
    """Re-typing the window, or off+on, must not hand the same day a second run."""

    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    kernel = _Kernel(home, next_start=None)
    await _tick(kernel, home, at)
    for _ in range(2):
        window.configure(
            path,
            start=window.parse_hhmm("0010"),
            end=window.parse_hhmm("0530"),
            timezone_name="UTC",
        )
        window.disable(path)
        window.configure(
            path,
            start=window.parse_hhmm("0010"),
            end=window.parse_hhmm("0530"),
            timezone_name="UTC",
        )
    await _tick(kernel, home, at + 60)
    assert len(seams.calls["prepare"]) == 1
    assert len(kernel.reboots) == 1


@pytest.mark.asyncio
async def test_an_unreadable_schedule_is_not_an_unlimited_gap(
    home: Path, seams
) -> None:
    path = _enable(home)
    kernel = _Kernel(home, next_start=None, schedule_reliable=False)
    assert await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0)) is None
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert window.read_settings(path)["pending"]["reason"] == "scheduler_unavailable"


@pytest.mark.asyncio
async def test_turning_the_window_off_after_the_judgement_stops_the_claim(
    home: Path, seams, monkeypatch
) -> None:
    """An ``off`` from another Worker lands between the estimate and the claim."""

    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)

    def _gap(kernel, *, now):  # noqa: ANN001
        window.disable(path)  # a different Worker's /autoupdate off
        assert window.read_settings(path)["enabled"] is False
        return (float("inf"), "")

    monkeypatch.setattr(window, "scheduler_ready_gap", _gap)
    kernel = _Kernel(home, next_start=None)
    assert await _tick(kernel, home, at) is None
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert window.read_settings(path)["last_window"] is None


@pytest.mark.asyncio
async def test_redefining_the_window_after_the_judgement_abandons_the_claim(
    home: Path, seams, monkeypatch
) -> None:
    path = _enable(home)  # 0010-0530
    at = _epoch(2026, 12, 2, 1, 0)

    def _gap(kernel, *, now):  # noqa: ANN001
        window.configure(
            path,
            start=window.parse_hhmm("0200"),
            end=window.parse_hhmm("0600"),
            timezone_name="UTC",
        )
        return (float("inf"), "")

    monkeypatch.setattr(window, "scheduler_ready_gap", _gap)
    kernel = _Kernel(home, next_start=None)
    assert await _tick(kernel, home, at) is None
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    settings = window.read_settings(path)
    assert settings["last_window"] is None
    assert (settings["start_text"], settings["end_text"]) == ("0200", "0600")


def test_the_scheduler_reports_an_unreadable_task_file(home: Path) -> None:
    """The real scheduler: a broken task file is "unknown", never "nothing due"."""

    from orchestrator.scheduler import TaskScheduler

    home.mkdir(parents=True, exist_ok=True)
    tasks_path = home / "tasks.json"
    tasks_path.write_text("{ this is not json", encoding="utf-8")
    scheduler = TaskScheduler(tasks_path, home / "state.json", [], 0, timezone_name="UTC")
    next_start, reliable, reason = scheduler.idle_estimate()
    assert (next_start, reliable) == (None, False)
    assert reason == "scheduler_unavailable"


def test_the_real_scheduler_distinguishes_empty_from_unreadable(home: Path) -> None:
    """The reviewer's case: a heartbeat two minutes out, then an unreadable file."""

    from orchestrator.scheduler import TaskScheduler

    home.mkdir(parents=True, exist_ok=True)
    now = window.time.time()
    tasks_path = home / "tasks.json"
    tasks_path.write_text(
        '{"heartbeats": [{"id": "probe", "agent": "probe", "interval_seconds": 180,'
        ' "enabled": true}], "crons": [], "nudges": []}',
        encoding="utf-8",
    )
    scheduler = TaskScheduler(tasks_path, home / "state.json", [], 0, timezone_name="UTC")
    scheduler._startup_recovery_pending = False
    scheduler.state.setdefault("heartbeats", {})["probe"] = now - 60
    next_start, reliable, reason = scheduler.idle_estimate(now=now)
    assert reliable is True and reason == ""
    assert next_start is not None and next_start > now + 60

    tasks_path.write_text("{ broken", encoding="utf-8")
    unread = scheduler.idle_estimate(now=now)
    assert unread == (None, False, "scheduler_unavailable")
    # The legacy estimate answers "nothing scheduled", which is exactly the
    # unlimited gap an automatic upgrade must never believe.
    assert scheduler.next_start_estimate(now=now) is None


def test_the_scheduler_reports_a_readable_schedule_as_reliable(home: Path) -> None:
    from orchestrator.scheduler import TaskScheduler

    home.mkdir(parents=True, exist_ok=True)
    scheduler = TaskScheduler(
        home / "tasks.json", home / "state.json", [], 0, timezone_name="UTC"
    )
    next_start, reliable, reason = scheduler.idle_estimate()
    assert reliable is True and reason == ""
    assert next_start is not None


@pytest.mark.asyncio
async def test_the_watcher_stops_when_cancelled(home: Path, seams, monkeypatch) -> None:
    task = asyncio.create_task(window.watch(_Kernel(home, next_start=None)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_the_core_service_manager_owns_the_watcher(home: Path) -> None:
    """The loop is started once, by the Core startup path, and cancels cleanly."""

    from orchestrator.service_manager import ServiceManager

    kernel = SimpleNamespace(
        global_config=SimpleNamespace(bridge_home=str(home), timezone="UTC"),
        scheduler=None,
    )
    manager = ServiceManager(kernel)
    manager.start_autoupdate_watcher()
    task = kernel.autoupdate_task
    assert task.get_name() == "autoupdate-window"
    manager.start_autoupdate_watcher()  # idempotent: one loop per instance
    assert kernel.autoupdate_task is task
    await asyncio.sleep(0)
    await manager.stop_autoupdate_watcher()
    assert task.cancelled() or task.done()
    assert kernel.autoupdate_task is None


# ── the command surface ──────────────────────────────────────────────────────


class _FakeRuntime:
    def __init__(self, *, authorized_id: int = AUTHORIZED_ID, home: Path) -> None:
        self.name = "autoupdate-probe"
        self.authorized_id = authorized_id
        self.global_config = SimpleNamespace(
            timezone="UTC", bridge_home=str(home), instance_id="probe"
        )
        self.sent: list[str] = []
        self.markups: list = []

    async def _reply_text(self, update, text, **kwargs):  # noqa: ANN001
        self.sent.append(str(text))
        self.markups.append(kwargs.get("reply_markup"))

    def _is_authorized_user(self, user_id) -> bool:  # noqa: ANN001
        return user_id == self.authorized_id


def _update(*, user_id: int = AUTHORIZED_ID) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=1),
    )


def _context(*args: str) -> SimpleNamespace:
    return SimpleNamespace(args=list(args))


def test_autoupdate_is_an_instance_wide_command_with_panel_actions() -> None:
    commands = {command.name: command for command in load_runtime_commands()}
    assert "autoupdate" in commands
    command = commands["autoupdate"]
    assert command.scope == SCOPE_GLOBAL
    assert command.panel_visible is True
    catalog = build_command_catalog(runtime_commands=load_runtime_commands())
    row = {item["name"]: item for item in catalog["commands"]}["autoupdate"]
    assert row["scope"] == SCOPE_GLOBAL
    assert [action["command_template"] for action in row["actions"]["global"]] == [
        "/autoupdate 0010 0530",
        "/autoupdate 0200 0500",
        "/autoupdate 0330 0500",
        "/autoupdate",
        "/autoupdate off",
    ]
    assert "autoupdate" not in catalog["panels"]["agent"]


@pytest.mark.asyncio
async def test_setting_the_window_states_what_was_set(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    result = await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("0010", "0530")
    )
    assert result["ok"] is True
    text = runtime.sent[-1]
    assert "0010" in text and "0530" in text and "UTC" in text
    assert "15" in text  # the free-gap rule travels with the receipt
    settings = window.read_settings(window.state_path(home))
    assert settings["enabled"] is True
    assert (settings["start_text"], settings["end_text"]) == ("0010", "0530")


@pytest.mark.asyncio
async def test_crossing_window_is_accepted(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("2330", "0130")
    )
    settings = window.read_settings(window.state_path(home))
    assert (settings["start_text"], settings["end_text"]) == ("2330", "0130")


@pytest.mark.asyncio
async def test_status_shows_window_timezone_and_last_result(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("0010", "0530")
    )
    runtime.sent.clear()
    await autoupdate_command.autoupdate_command(runtime, _update(), _context())
    text = runtime.sent[-1]
    assert "0010" in text and "UTC" in text
    assert "15" in text
    assert ui_language.tr("autoupdate.result.none", locale="en") in text


@pytest.mark.asyncio
async def test_status_shows_the_pending_reboot_and_its_live_phase(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("0010", "0530")
    )
    at = _epoch(2026, 12, 2, 1, 0)
    _pending_ledger(home, at=at)
    _reboot_receipt(
        home,
        request_key="autoupdate:2026-12-02",
        status="running",
        phase="stopping_targets",
    )
    runtime.sent.clear()
    await autoupdate_command.autoupdate_command(runtime, _update(), _context())
    text = runtime.sent[-1]
    assert ui_language.tr(
        "autoupdate.status.reboot_phase", locale="en", phase="stopping_targets"
    ) in text
    # The last result says "waiting", it does not claim the upgrade finished.
    assert "waiting for that reboot to finish" in text


@pytest.mark.asyncio
async def test_off_turns_it_off_and_keeps_the_window(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("0010", "0530")
    )
    await autoupdate_command.autoupdate_command(runtime, _update(), _context("off"))
    settings = window.read_settings(window.state_path(home))
    assert settings["enabled"] is False
    assert settings["start_text"] == "0010"


@pytest.mark.asyncio
async def test_the_off_view_keeps_the_last_result(home: Path) -> None:
    """Turning the window off must not hide what the last run did."""

    runtime = _FakeRuntime(home=home)
    await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("0010", "0530")
    )
    window._write_last_run(
        window.state_path(home),
        window="2026-12-02",
        status=window.STATUS_COMPLETED,
        detail={
            "from_commit": "a" * 40,
            "to_commit": "b" * 40,
            "running_commit": "b" * 40,
        },
        now=_epoch(2026, 12, 2, 1, 0),
    )
    window.disable(window.state_path(home))
    runtime.sent.clear()
    await autoupdate_command.autoupdate_command(runtime, _update(), _context())
    text = runtime.sent[-1]
    assert (
        ui_language.tr("autoupdate.status.disabled", locale="en").casefold()
        in text.casefold()
    )
    assert "b" * 12 in text  # the completed run's target is still reported
    # Turning it off does not claim a newer result than the ledger has.
    assert "waiting for that reboot to finish" not in text


@pytest.mark.asyncio
async def test_bad_arguments_change_nothing(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    for args in (
        ("0010",),
        ("0010", "9999"),
        ("0010", "0530", "extra"),
        ("zz",),
        ("03:5", "05:00"),
    ):
        await autoupdate_command.autoupdate_command(runtime, _update(), _context(*args))
    assert window.read_settings(window.state_path(home))["enabled"] is False


@pytest.mark.asyncio
async def test_a_zero_length_window_is_refused(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    result = await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("0300", "0300")
    )
    assert result["ok"] is False
    assert window.read_settings(window.state_path(home))["enabled"] is False


@pytest.mark.asyncio
async def test_only_the_owner_may_schedule(home: Path) -> None:
    runtime = _FakeRuntime(home=home, authorized_id=AUTHORIZED_ID)
    result = await autoupdate_command.autoupdate_command(
        runtime, _update(user_id=AUTHORIZED_ID + 1), _context("0010", "0530")
    )
    assert result["ok"] is False
    assert window.read_settings(window.state_path(home))["enabled"] is False
    assert runtime.sent and "🔒" in runtime.sent[-1]


class _FakeQuery:
    """A callback query: records the alert and the edited card."""

    def __init__(self, data: str) -> None:
        self.data = data
        self.alerts: list = []
        self.edits: list = []

    async def answer(self, text=None, show_alert: bool = False):  # noqa: ANN001
        self.alerts.append(text if show_alert else None)

    async def edit_message_text(self, text, **kwargs):  # noqa: ANN001
        self.edits.append((str(text), kwargs.get("reply_markup")))


class _UnchangedQuery(_FakeQuery):
    """Telegram refuses to rewrite a card with the text it already shows."""

    async def edit_message_text(self, text, **kwargs):  # noqa: ANN001
        raise BadRequest("Message is not modified: specified new message content ...")


class _UndeliverableQuery(_FakeQuery):
    """Any other transport error must still surface."""

    async def edit_message_text(self, text, **kwargs):  # noqa: ANN001
        raise BadRequest("Forbidden: bot was blocked by the user")


def _callback_update(data: str, *, user_id: int = AUTHORIZED_ID) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        callback_query=_FakeQuery(data),
    )


def _labels(keyboard) -> list[list[str]]:  # noqa: ANN001
    return [[button.text for button in row] for row in keyboard.inline_keyboard]


def _preset_templates() -> list[str]:
    return [
        f"/autoupdate {window.format_hhmm(start)} {window.format_hhmm(end)}"
        for _name, start, end in window.PRESET_WINDOWS
    ]


@pytest.mark.asyncio
async def test_the_status_card_teaches_the_syntax_and_offers_one_tap_windows(
    home: Path,
) -> None:
    """`/autoupdate` alone must answer "how do I use this", not just "nothing set"."""

    runtime = _FakeRuntime(home=home)
    await autoupdate_command.autoupdate_command(runtime, _update(), _context())
    usage = ui_language.tr("autoupdate.usage.line", locale="en")
    assert usage in runtime.sent[-1]
    assert "/autoupdate 02:00 05:00" in usage
    assert _labels(runtime.markups[-1]) == [
        ["00:10–05:30"],
        ["02:00–05:00"],
        ["03:30–05:00"],
        [
            ui_language.tr("autoupdate.button.status", locale="en"),
            ui_language.tr("autoupdate.button.off", locale="en"),
        ],
    ]

    await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("02:00", "05:00")
    )
    runtime.sent.clear()
    runtime.markups.clear()
    await autoupdate_command.autoupdate_command(runtime, _update(), _context())
    assert usage in runtime.sent[-1]  # the enabled card teaches it too
    # The saved window is ticked, so "which window am I on" needs no memory.
    assert _labels(runtime.markups[-1])[1] == ["✓ 02:00–05:00"]


def test_the_instance_panel_offers_the_same_windows_as_the_card() -> None:
    """Two one-click surfaces, one list: neither may drift from the other."""

    catalog = build_command_catalog(runtime_commands=load_runtime_commands())
    row = {item["name"]: item for item in catalog["commands"]}["autoupdate"]
    templates = [action["command_template"] for action in row["actions"]["global"]]
    assert templates == _preset_templates() + ["/autoupdate", "/autoupdate off"]
    # Not "the same values": the same object, so no second list can come back.
    assert autoupdate_command.PRESET_WINDOWS is window.PRESET_WINDOWS


@pytest.mark.asyncio
async def test_a_one_tap_window_sets_the_ledger_and_the_off_button_keeps_it(
    home: Path,
) -> None:
    runtime = _FakeRuntime(home=home)
    update = _callback_update("autoupdate:set:120:300")
    await autoupdate_command.autoupdate_callback(runtime, update, SimpleNamespace())

    settings = window.read_settings(window.state_path(home))
    assert (settings["enabled"], settings["start_text"], settings["end_text"]) == (
        True,
        "0200",
        "0500",
    )
    text, keyboard = update.callback_query.edits[-1]
    assert "0200" in text and keyboard is not None
    assert _labels(keyboard)[1] == ["✓ 02:00–05:00"]

    off = _callback_update("autoupdate:off")
    await autoupdate_command.autoupdate_callback(runtime, off, SimpleNamespace())
    settings = window.read_settings(window.state_path(home))
    assert settings["enabled"] is False
    assert (settings["start_text"], settings["end_text"]) == ("0200", "0500")
    assert off.callback_query.edits  # the card is redrawn, not left half-stale


@pytest.mark.asyncio
async def test_pressing_refresh_on_an_unchanged_card_is_not_an_error(home: Path) -> None:
    """A card that already says the right thing is the answer, not a failure."""

    runtime = _FakeRuntime(home=home)
    unchanged = SimpleNamespace(
        effective_user=SimpleNamespace(id=AUTHORIZED_ID),
        callback_query=_UnchangedQuery("autoupdate:status"),
    )
    await autoupdate_command.autoupdate_callback(runtime, unchanged, SimpleNamespace())
    assert len(unchanged.callback_query.alerts) == 1  # the press is acknowledged

    # Every other transport error still escapes instead of being swallowed.
    broken = SimpleNamespace(
        effective_user=SimpleNamespace(id=AUTHORIZED_ID),
        callback_query=_UndeliverableQuery("autoupdate:status"),
    )
    with pytest.raises(BadRequest):
        await autoupdate_command.autoupdate_callback(runtime, broken, SimpleNamespace())


@pytest.mark.asyncio
async def test_only_the_owner_can_use_the_buttons(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    update = _callback_update("autoupdate:off", user_id=AUTHORIZED_ID + 1)
    await autoupdate_command.autoupdate_callback(runtime, update, SimpleNamespace())
    assert update.callback_query.alerts[-1]  # the press says why it was refused
    assert update.callback_query.edits == []
    assert window.read_settings(window.state_path(home))["enabled"] is False


@pytest.mark.asyncio
async def test_a_window_can_be_typed_with_colons_or_as_one_range(home: Path) -> None:
    runtime = _FakeRuntime(home=home)
    for args in (
        # Full-width digits first: the ledger still has nothing, so a silently
        # rejected window cannot pass by matching an earlier write.
        ("０２００", "０５００"),
        ("02:00", "05:00"),
        ("2:00", "5:00"),
        ("0200", "0500"),
        ("02:00-05:00",),
    ):
        await autoupdate_command.autoupdate_command(runtime, _update(), _context(*args))
        settings = window.read_settings(window.state_path(home))
        assert (settings["start_text"], settings["end_text"]) == ("0200", "0500"), args

    # A Unicode "digit" is a typo, not a crash: the usage hint comes back and
    # nothing is written.  (``str.isdigit`` is true for ``\u00b2``.)
    before = window.read_settings(window.state_path(home))
    await autoupdate_command.autoupdate_command(
        runtime, _update(), _context("03:\u00b2\u00b2", "05:00")
    )
    assert runtime.sent[-1] == ui_language.tr(
        "autoupdate.error.bad_time", locale="en", value="03:\u00b2\u00b2 05:00"
    )
    assert window.read_settings(window.state_path(home)) == before


def test_receipt_text_exists_in_every_locale() -> None:
    keys = (
        "autoupdate.denied",
        "autoupdate.usage",
        "autoupdate.usage.line",
        "autoupdate.button.status",
        "autoupdate.button.off",
        "autoupdate.boundary",
        "autoupdate.result.completed",
        "autoupdate.result.reboot_pending",
        "autoupdate.result.reboot_unconfirmed",
        "autoupdate.result.up_to_date",
        "autoupdate.result.up_to_date_unconfirmed",
        "autoupdate.status.reboot_phase",
        "autoupdate.result.refused_core_version",
        "autoupdate.result.skipped",
        "autoupdate.skip.no_idle_window",
        "panel.action.autoupdate.global_status",
        "panel.action.autoupdate.global_off",
        "panel.action.autoupdate.night",
        "panel.action.autoupdate.standard",
        "panel.action.autoupdate.short",
    )
    for locale in ("en", "zh-CN", "zh-TW"):
        catalog = ui_language.load_catalog(locale)
        for key in keys:
            assert catalog.strings.get(key), (locale, key)

# ── checkout pin: the candidate the Kernel adopts is the checked commit ──────


def _pin(home: Path) -> dict | None:
    path = checkout_lease.checkout_pin_file(_checkout(home))
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_the_upgrade_pins_the_checkout_until_the_reboot_settles(
    home: Path, seams
) -> None:
    """The Kernel qualifies its candidate later, from the checkout."""

    path = _enable(home)
    at = _epoch(2026, 12, 2, 1, 0)
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, at)
    assert detail["status"] == window.STATUS_REBOOT_PENDING
    pin = _pin(home)
    assert pin is not None and pin["commit"] == "b" * 40
    # The reboot is over: the checkout may be prepared again.
    _reboot_receipt(
        home,
        request_key="autoupdate:2026-12-02",
        status="failed",
        reason="agent_busy",
    )
    await _tick(kernel, home, at + 60)
    assert _pin(home) is None
    assert window.read_settings(path)["raw"]["last_run"]["status"] == (
        window.STATUS_REBOOT_FAILED
    )


def test_a_pinned_checkout_refuses_every_other_preparation(home: Path) -> None:
    from tools import release_update as release

    window._hold_checkout(
        _checkout(home), commit="b" * 40, window="2026-12-02", instance="probe"
    )
    with pytest.raises(release.ReleaseUpdateError) as caught:
        release._refuse_pinned_checkout(_checkout(home), expected_commit=None)
    assert caught.value.phase == "source_checkout_pinned"
    assert caught.value.details["pinned_by"] == "probe"
    with pytest.raises(release.ReleaseUpdateError):
        release._refuse_pinned_checkout(_checkout(home), expected_commit="c" * 40)
    # The upgrade that wrote the pin is the one preparation allowed through.
    release._refuse_pinned_checkout(_checkout(home), expected_commit="b" * 40)


def test_an_expired_pin_does_not_hold_the_checkout(home: Path) -> None:
    from tools import release_update as release

    window._hold_checkout(
        _checkout(home), commit="b" * 40, window="2026-12-02", instance="probe", now=0.0
    )
    release._refuse_pinned_checkout(_checkout(home), expected_commit=None)


def test_an_unreadable_pin_still_holds_the_checkout(home: Path) -> None:
    from tools import release_update as release

    path = window._checkout_pin_file(_checkout(home))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(release.ReleaseUpdateError):
        release._refuse_pinned_checkout(_checkout(home), expected_commit="b" * 40)


@pytest.mark.asyncio
async def test_a_pin_that_cannot_be_written_stops_the_upgrade(
    home: Path, seams, monkeypatch
) -> None:
    """An unprovable pin is a veto, exactly like an unprovable Core check."""

    _enable(home)

    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise OSError("pinned state is read-only")

    monkeypatch.setattr(window, "_hold_checkout", _boom)
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "checkout_pin_unavailable"
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []


@pytest.mark.asyncio
async def test_a_failed_preparation_releases_the_pin(home: Path, seams) -> None:
    _enable(home)
    seams.state["prepare_error"] = RuntimeError("fetch failed")
    kernel = _Kernel(home, next_start=None)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert _pin(home) is None


@pytest.mark.asyncio
async def test_a_refused_reboot_releases_the_pin(home: Path, seams) -> None:
    _enable(home)
    kernel = _Kernel(home, next_start=None, request_accepted=False)
    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))
    assert detail["status"] == window.STATUS_REBOOT_FAILED
    assert _pin(home) is None


@pytest.mark.asyncio
async def test_the_pin_lasts_as_long_as_the_reboot_it_protects(
    home: Path, seams
) -> None:
    at = _epoch(2026, 12, 2, 1, 0)
    pin_id = window._hold_checkout(
        _checkout(home), commit="b" * 40, window="2026-12-02", instance="probe", now=at
    )
    _pending_ledger(home, at=at, pin_id=pin_id)
    first = _pin(home)["expires_at"]
    kernel = _Kernel(home, next_start=None)
    await _tick(kernel, home, at + 600)
    assert _pin(home)["expires_at"] > first


@pytest.mark.asyncio
async def test_a_tick_does_not_release_a_pin_while_preparation_is_in_flight(
    home: Path, seams
) -> None:
    checkout = _checkout(home)
    at = _epoch(2026, 12, 2, 1, 0)
    window._write_last_run(window.state_path(home), window="2026-12-02",
                           status=window.STATUS_RUNNING, now=at)
    window._hold_checkout(checkout, commit="b" * 40, window="2026-12-02",
                          instance="probe", now=at)
    kernel = _Kernel(home, next_start=None)

    await _tick(kernel, home, at + 60)

    assert checkout_lease.live_checkout_pin(checkout, now=at + 60)["commit"] == "b" * 40
    assert checkout_lease.live_checkout_pin(
        checkout, now=at + window.CHECKOUT_PIN_TTL_SECONDS
    ) is None


def test_the_pinned_guard_runs_before_any_git_work(home: Path, tmp_path: Path) -> None:
    """Both preparation entries refuse a pinned checkout before touching git."""

    import sys as _sys

    from tools import release_update as release

    checkout = tmp_path / "not-a-repo"
    window._hold_checkout(
        checkout, commit="b" * 40, window="2026-12-02", instance="probe"
    )
    with pytest.raises(release.ReleaseUpdateError) as staged:
        release.run_staged_source_release(
            code_root=checkout,
            bridge_home=home,
            instance_id="probe",
            runtime_command=[_sys.executable, "-B"],
            expected_commit="c" * 40,
        )
    assert staged.value.phase == "source_checkout_pinned"
    with pytest.raises(release.ReleaseUpdateError) as deployed:
        release.run_source_release(
            code_root=checkout,
            bridge_home=home,
            instance_id="probe",
            api_port=0,
            runtime_command=[_sys.executable, "-B"],
        )
    assert deployed.value.phase == "source_checkout_pinned"


def test_a_pin_installed_after_the_first_check_stops_the_full_release(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release that passed the early check still must not move a pinned checkout."""

    import sys as _sys

    from tools import release_update as release

    moved: list[str] = []

    class _Adapter:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def preflight(self) -> None:
            # The automatic upgrade pins the checkout while this release is
            # between its first check and its fast-forward.
            window._hold_checkout(
                tmp_path, commit="b" * 40, window="2026-12-02", instance="probe"
            )

    monkeypatch.setattr(release, "_require_clean_checkout", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(release, "LocalReleaseAdapter", _Adapter)
    monkeypatch.setattr(
        release,
        "fast_forward_checkout",
        lambda *a, **k: moved.append("fetch") or {"target_commit": "c" * 40},
    )
    with pytest.raises(release.ReleaseUpdateError) as caught:
        release.run_source_release(
            code_root=tmp_path,
            bridge_home=home,
            instance_id="probe",
            api_port=0,
            runtime_command=[_sys.executable, "-B"],
        )
    assert caught.value.phase == "source_checkout_pinned"
    assert moved == []


def test_the_checkout_move_runs_under_the_deployment_lock(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The move is serialised with the prepare-only entry, not raced by it."""

    import sys as _sys
    import threading

    from orchestrator.config_json import file_write_lock
    from tools import release_update as release

    lock_path = checkout_lease.deployment_lock_file(tmp_path)
    checkout_lease.ensure_lease_dir(tmp_path)
    seen: dict[str, bool] = {}

    def _fake_fast_forward(*args: object, **kwargs: object) -> dict[str, str]:
        def _probe() -> None:
            try:
                with file_write_lock(lock_path, timeout=0.2):
                    seen["free"] = True
            except TimeoutError:
                seen["blocked"] = True

        worker = threading.Thread(target=_probe)
        worker.start()
        worker.join()
        return {"target_commit": "c" * 40}

    class _Adapter:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def preflight(self) -> None:
            return None

    def _stop(*args: object, **kwargs: object) -> None:
        raise release.ReleaseUpdateError("probe", "stop after the move")

    monkeypatch.setattr(release, "_require_clean_checkout", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(release, "LocalReleaseAdapter", _Adapter)
    monkeypatch.setattr(release, "fast_forward_checkout", _fake_fast_forward)
    monkeypatch.setattr(release, "_verify_release_source", _stop)
    with pytest.raises(release.ReleaseUpdateError) as caught:
        release.run_source_release(
            code_root=tmp_path,
            bridge_home=home,
            instance_id="probe",
            api_port=0,
            runtime_command=[_sys.executable, "-B"],
        )
    assert caught.value.phase == "probe"
    assert seen.get("blocked") is True and "free" not in seen


def test_the_pin_becomes_visible_only_under_the_deployment_lock(
    home: Path,
) -> None:
    """A pin cannot appear in the middle of a release's check-and-move."""

    import threading

    from orchestrator.config_json import file_write_lock

    path = checkout_lease.deployment_lock_file(_checkout(home))
    checkout_lease.ensure_lease_dir(_checkout(home))
    worker = threading.Thread(
        target=lambda: window._hold_checkout(
            _checkout(home), commit="b" * 40, window="2026-12-02", instance="probe"
        )
    )
    with file_write_lock(path):
        worker.start()
        worker.join(0.3)
        assert worker.is_alive()
        assert _pin(home) is None
    worker.join(10)
    assert not worker.is_alive()
    assert _pin(home)["commit"] == "b" * 40


# ── one lease per checkout, not per instance ──────────────────────────────────


def test_two_instances_publishing_from_one_checkout_share_the_lease(
    tmp_path: Path,
) -> None:
    """Two registered instances may point at the same ``code_root``."""

    checkout = tmp_path / "shared-checkout"
    # Same worktree reached by a different spelling: same lease.
    assert checkout_lease.lease_dir(checkout) == checkout_lease.lease_dir(
        checkout.parent / "." / checkout.name
    )
    if os.name == "nt":  # Windows paths are case insensitive
        assert checkout_lease.lease_dir(checkout) == checkout_lease.lease_dir(
            Path(str(checkout).upper())
        )
    # An independent worktree keeps its own lease.
    assert checkout_lease.lease_dir(checkout) != checkout_lease.lease_dir(
        tmp_path / "other-checkout"
    )


def test_another_instances_full_release_cannot_move_a_pinned_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second instance holds its own lock, so the pin has to be shared."""

    import sys as _sys

    from tools import release_update as release

    checkout = tmp_path / "shared-checkout"
    home_b = tmp_path / "home-b"
    moved: list[str] = []

    class _Adapter:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def preflight(self) -> None:
            return None

    monkeypatch.setattr(release, "_require_clean_checkout", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(release, "LocalReleaseAdapter", _Adapter)
    monkeypatch.setattr(
        release,
        "fast_forward_checkout",
        lambda *a, **k: moved.append("fetch") or {"target_commit": "c" * 40},
    )
    # Instance ``alpha`` pins the checkout for the commit it already checked.
    window._hold_checkout(
        checkout, commit="b" * 40, window="2026-12-02", instance="alpha"
    )
    with pytest.raises(release.ReleaseUpdateError) as caught:
        release.run_source_release(
            code_root=checkout,
            bridge_home=home_b,
            instance_id="beta",
            api_port=0,
            runtime_command=[_sys.executable, "-B"],
        )
    assert caught.value.phase == "source_checkout_pinned"
    assert caught.value.details["pinned_by"] == "alpha"
    assert moved == []
    # The upgrade that wrote the pin is still allowed through on its commit.
    release._refuse_pinned_checkout(checkout, expected_commit="b" * 40)


def test_only_the_upgrade_that_wrote_the_pin_renews_or_drops_it(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "shared-checkout"
    at = 1_000.0
    pin_id = window._hold_checkout(
        checkout, commit="b" * 40, window="2026-12-02", instance="alpha", now=at
    )
    first = checkout_lease.checkout_pin_file(checkout).read_text(encoding="utf-8")

    pin_file = checkout_lease.checkout_pin_file(checkout)
    for owner, run in (("beta", "2026-12-02"), ("alpha", "2026-12-01")):
        window._extend_checkout(checkout, instance=owner, window=run, pin_id=pin_id, now=at + 600)
        window._release_checkout(checkout, instance=owner, window=run, pin_id=pin_id)
        assert pin_file.read_text(encoding="utf-8") == first

    window._extend_checkout(checkout, instance="alpha", window="2026-12-02",
                            pin_id=pin_id, now=at + 600)
    assert _expires_at(checkout) > at + window.CHECKOUT_PIN_TTL_SECONDS
    window._release_checkout(checkout, instance="alpha", window="2026-12-02", pin_id=pin_id)
    assert not pin_file.exists()


def test_expired_pin_cannot_be_renewed_by_its_previous_owner(tmp_path: Path) -> None:
    checkout = tmp_path / "shared-checkout"
    at = 1_000.0
    expires = at + window.CHECKOUT_PIN_TTL_SECONDS
    old_pin = window._hold_checkout(checkout, commit="b" * 40, window="2026-12-02",
                                    instance="alpha", now=at)

    window._extend_checkout(checkout, instance="alpha", window="2026-12-02",
                            pin_id=old_pin, now=expires)
    assert checkout_lease.live_checkout_pin(checkout, now=expires) is None

    new_pin = window._hold_checkout(checkout, commit="c" * 40, window="2026-12-02",
                                    instance="alpha", now=expires)
    assert new_pin != old_pin
    window._extend_checkout(checkout, instance="alpha", window="2026-12-02",
                            pin_id=old_pin, now=expires + 60)
    window._release_checkout(checkout, instance="alpha", window="2026-12-02", pin_id=old_pin)
    active = checkout_lease.live_checkout_pin(checkout, now=expires)
    assert active["commit"] == "c" * 40
    assert active["expires_at"] == expires + window.CHECKOUT_PIN_TTL_SECONDS


@pytest.mark.parametrize("action", ["renew", "release"])
def test_pin_maintenance_checks_ownership_after_taking_the_lock(tmp_path, monkeypatch, action):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from orchestrator import config_json

    checkout = tmp_path / "shared-checkout"
    at = 1_000.0
    pin_id = window._hold_checkout(checkout, commit="b" * 40, window="2026-12-02",
                                    instance="alpha", now=at)
    identity = {"instance": "alpha", "window": "2026-12-02", "pin_id": pin_id}
    waiting = Event()
    real_lock = config_json.file_write_lock

    @contextmanager
    def signal_before_lock(path):
        waiting.set()
        with real_lock(path):
            yield

    monkeypatch.setattr(config_json, "file_write_lock", signal_before_lock)
    replacement = {
        "schema": 3, "instance": "beta", "window": "2026-12-02", "pin_id": "other-claim",
        "commit": "c" * 40, "expires_at": at + window.CHECKOUT_PIN_TTL_SECONDS,
    }

    with ThreadPoolExecutor(max_workers=1) as pool:
        with real_lock(checkout_lease.deployment_lock_file(checkout)):
            if action == "renew":
                task = pool.submit(window._extend_checkout, checkout, now=at + 60, **identity)
            else:
                task = pool.submit(window._release_checkout, checkout, **identity)
            assert waiting.wait(timeout=5)
            window._write_checkout_pin(checkout, replacement)
        task.result(timeout=5)

    assert checkout_lease.read_checkout_pin(checkout) == replacement


def _expires_at(checkout: Path) -> float:
    payload = json.loads(
        checkout_lease.checkout_pin_file(checkout).read_text(encoding="utf-8")
    )
    return float(payload["expires_at"])


def test_an_upgrade_does_not_take_over_another_instances_pin(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "shared-checkout"
    window._hold_checkout(
        checkout, commit="b" * 40, window="2026-12-02", instance="alpha"
    )
    with pytest.raises(window.CheckoutPinnedByOther) as caught:
        window._hold_checkout(
            checkout, commit="c" * 40, window="2026-12-02", instance="beta"
        )
    assert caught.value.pinned_by == "alpha"
    assert _expires_at(checkout) > 0 and json.loads(
        checkout_lease.checkout_pin_file(checkout).read_text(encoding="utf-8")
    )["commit"] == "b" * 40


@pytest.mark.asyncio
async def test_a_second_instance_cannot_take_the_pin_for_the_same_target(
    tmp_path: Path, seams
) -> None:
    from tools import release_update as release

    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    _enable(home_a)
    _enable(home_b)
    first = _Kernel(home_a, next_start=None)
    first.global_config.instance_id = "alpha"
    second = _Kernel(home_b, next_start=None, request_accepted=False)
    second.global_config.project_root = first.global_config.project_root
    second.global_config.instance_id = "beta"
    at = _epoch(2026, 12, 2, 1, 0)

    accepted = await _tick(first, home_a, at)
    assert accepted["status"] == window.STATUS_REBOOT_PENDING
    original = _pin(home_a)
    assert original["instance"] == "alpha"

    declined = await _tick(second, home_b, at)
    assert declined["reason"] == "checkout_pinned_by_other"
    assert declined["pinned_by"] == "alpha"
    assert _pin(home_a) == original
    assert len(seams.calls["prepare"]) == 1
    assert second.reboots == []
    with pytest.raises(release.ReleaseUpdateError) as error:
        release._refuse_pinned_checkout(_checkout(home_a), expected_commit=None)
    assert error.value.phase == "source_checkout_pinned"


def test_parallel_pin_claims_choose_one_owner_under_the_worktree_lock(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Barrier

    from orchestrator import config_json

    checkout = tmp_path / "shared-checkout"
    barrier = Barrier(2)
    real_lock = config_json.file_write_lock

    @contextmanager
    def rendezvous(path):
        barrier.wait(timeout=5)
        with real_lock(path):
            yield

    monkeypatch.setattr(config_json, "file_write_lock", rendezvous)

    def claim(owner, commit):
        try:
            window._hold_checkout(checkout, commit=commit, window="2026-12-02", instance=owner)
        except window.CheckoutPinnedByOther as exc:
            return False, owner, exc.pinned_by
        return True, owner, commit

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(claim, "alpha", "b" * 40)
        second = pool.submit(claim, "beta", "c" * 40)
        results = [first.result(timeout=10), second.result(timeout=10)]

    assert sum(success for success, _, _ in results) == 1
    _, owner, commit = next(result for result in results if result[0])
    assert next(result[2] for result in results if not result[0]) == owner
    pin = checkout_lease.checkout_pin_file(checkout)
    payload = json.loads(pin.read_text(encoding="utf-8"))
    assert (payload["instance"], payload["commit"]) == (owner, commit)


# HASHI-Fingerprint: hfp_91a87c4bd6a3469d8a81725fd004f28b

# ── untracked litter before an upgrade ───────────────────────────────────────


def _repo(root: Path) -> Path:
    """A real checkout: what git says about litter is the whole point."""

    root.mkdir(parents=True)

    def run(*args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    run("init", "-q", "-b", "main")
    run("config", "user.email", "probe@example.invalid")
    run("config", "user.name", "Probe")
    (root / "orchestrator").mkdir()
    (root / "orchestrator" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-q", "-m", "source")
    return root


def _preflight_refusal(root: Path) -> str:
    """Ask the release tool itself whether it would accept this checkout."""

    from tools import release_update

    try:
        release_update._require_clean_checkout(root, phase="source_preflight")
    except release_update.ReleaseUpdateError as exc:
        return str(release_update.release_failure(exc).get("code") or "")
    return ""


def test_untracked_litter_is_parked_outside_the_checkout(home: Path) -> None:
    root = _repo(home / "code")
    (root / "backup-notes.md").write_text("keep me\n", encoding="utf-8")
    # A file inside a *tracked* directory is listed on its own, so the parked
    # location proves the relative path survived, not just the file name.
    (root / "orchestrator" / "hotfix.log").write_text("log line\n", encoding="utf-8")
    # Untracked litter is exactly what used to block the whole window.
    assert _preflight_refusal(root) == "untracked_only"

    parked = window.quarantine_untracked(root, home)

    assert parked is not None and parked["count"] == 2
    directory = Path(parked["directory"])
    assert directory.parent == home.parent / window.QUARANTINE_DIRNAME
    assert not directory.is_relative_to(root)  # outside the checkout
    # Nothing is deleted: both files are intact under their relative paths.
    parked_root = directory / "files"
    assert (parked_root / "backup-notes.md").read_text(encoding="utf-8") == "keep me\n"
    assert (
        parked_root / "orchestrator" / "hotfix.log"
    ).read_text(encoding="utf-8") == "log line\n"
    assert not (root / "backup-notes.md").exists()
    assert not (root / "orchestrator" / "hotfix.log").exists()
    manifest = Path(parked["manifest"]).read_text(encoding="utf-8")
    # The log is written beside the parked tree, never inside it.
    assert Path(parked["manifest"]) == directory / "manifest.txt"
    assert f"backup-notes.md -> {parked_root / 'backup-notes.md'}" in manifest
    assert (
        f"orchestrator/hotfix.log -> {parked_root / 'orchestrator' / 'hotfix.log'}"
    ) in manifest
    # The upgrade may now proceed: the release preflight accepts the checkout.
    assert _preflight_refusal(root) == ""


def test_a_name_git_reports_with_a_leading_space_is_parked_verbatim(home: Path) -> None:
    """``??  entry.txt`` is a *different* file from the tracked ``entry.txt``."""

    root = _repo(home / "code")
    (root / "entry.txt").write_text("tracked\n", encoding="utf-8")
    subprocess.run(["git", "add", "entry.txt"], cwd=root, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "track entry"], cwd=root, check=True
    )
    (root / " entry.txt").write_text("litter\n", encoding="utf-8")

    parked = window.quarantine_untracked(root, home)

    assert parked is not None and parked["count"] == 1
    # Stripping the reported path would have moved the clean tracked file.
    assert (root / "entry.txt").read_text(encoding="utf-8") == "tracked\n"
    assert not (root / " entry.txt").exists()
    parked_root = Path(parked["directory"]) / "files"
    assert (parked_root / " entry.txt").read_text(encoding="utf-8") == "litter\n"
    assert _preflight_refusal(root) == ""


def test_a_user_file_called_manifest_keeps_its_bytes(home: Path) -> None:
    root = _repo(home / "code")
    (root / "manifest.txt").write_text("user bytes\n", encoding="utf-8")

    parked = window.quarantine_untracked(root, home)

    assert parked is not None and parked["count"] == 1
    directory = Path(parked["directory"])
    # The parked copy is intact and the log never lands on top of it.
    assert (
        directory / "files" / "manifest.txt"
    ).read_text(encoding="utf-8") == "user bytes\n"
    assert Path(parked["manifest"]) == directory / "manifest.txt"
    assert "manifest.txt -> " in Path(parked["manifest"]).read_text(encoding="utf-8")


def test_an_ignored_local_config_stays_while_the_stray_moves(home: Path) -> None:
    root = _repo(home / "code")
    (root / ".gitignore").write_text("*.cfg\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=root, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "ignore local config"], cwd=root, check=True
    )
    scratch = root / "scratch"
    scratch.mkdir()
    (scratch / "local.cfg").write_text("secret\n", encoding="utf-8")
    (scratch / "backup.txt").write_text("park me\n", encoding="utf-8")

    parked = window.quarantine_untracked(root, home)

    assert parked is not None and parked["count"] == 1
    # Ignored local state is not litter: it keeps its exact place.
    assert (scratch / "local.cfg").read_text(encoding="utf-8") == "secret\n"
    assert not (scratch / "backup.txt").exists()
    parked_root = Path(parked["directory"]) / "files"
    assert (
        parked_root / "scratch" / "backup.txt"
    ).read_text(encoding="utf-8") == "park me\n"
    assert _preflight_refusal(root) == ""


def test_a_tracked_edit_still_refuses_the_upgrade_and_nothing_moves(home: Path) -> None:
    root = _repo(home / "code")
    (root / "orchestrator" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (root / "backup-notes.md").write_text("keep me\n", encoding="utf-8")

    assert window.quarantine_untracked(root, home) is None

    # The red line: a tracked edit is never moved, overwritten or parked.
    assert (root / "orchestrator" / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (root / "backup-notes.md").read_text(encoding="utf-8") == "keep me\n"
    assert not (home.parent / window.QUARANTINE_DIRNAME).exists()
    assert _preflight_refusal(root) == "local_changes"


@pytest.mark.asyncio
async def test_an_upgrade_parks_litter_and_records_where_it_went(
    home: Path, seams
) -> None:
    root = _repo(home / "code")
    (root / "notes.txt").write_text("keep me\n", encoding="utf-8")
    path = _enable(home)
    kernel = _Kernel(home, next_start=None)

    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))

    # The window still upgrades instead of stalling on the litter.
    assert detail["status"] == window.STATUS_REBOOT_PENDING
    assert detail["quarantine"]["count"] == 1
    assert not (root / "notes.txt").exists()
    # And the ledger says where it went, so it can be found again.
    recorded = window.read_settings(path)["last_run"]["quarantine"]
    assert recorded["count"] == 1
    assert Path(recorded["parked"][0]["parked_at"]).is_file()

@pytest.mark.asyncio
async def test_a_run_that_stands_down_at_the_pin_moves_nothing(
    tmp_path: Path, seams
) -> None:
    """Files are only parked once this run owns the checkout."""

    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    checkout = _repo(_checkout(home_a))
    _enable(home_a)
    _enable(home_b)
    first = _Kernel(home_a, next_start=None)
    first.global_config.instance_id = "alpha"
    second = _Kernel(home_b, next_start=None, request_accepted=False)
    second.global_config.project_root = first.global_config.project_root
    second.global_config.instance_id = "beta"
    at = _epoch(2026, 12, 2, 1, 0)

    accepted = await _tick(first, home_a, at)
    assert accepted["status"] == window.STATUS_REBOOT_PENDING
    # Litter appears while the other instance is mid-upgrade.
    litter = checkout / "late-notes.md"
    litter.write_text("hands off\n", encoding="utf-8")

    declined = await _tick(second, home_b, at)

    assert declined["reason"] == "checkout_pinned_by_other"
    # Nothing moved, and no receipt claims a move that did not happen.
    assert litter.read_text(encoding="utf-8") == "hands off\n"
    assert "quarantine" not in declined
    assert not (tmp_path / window.QUARANTINE_DIRNAME).exists()

def _nested_checkout(root: Path, name: str = "local-checkout") -> Path:
    """A checkout inside the checkout: git reports it as one directory."""

    inner = root / name
    inner.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "probe@example.invalid"],
        ["config", "user.name", "Probe"],
    ):
        subprocess.run(["git", *args], cwd=inner, check=True, capture_output=True)
    (inner / "tracked.py").write_text("INNER = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=inner, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "inner"],
        cwd=inner,
        check=True,
        capture_output=True,
    )
    return inner


def test_a_nested_checkout_is_never_parked(home: Path) -> None:
    """Git reports one directory; moving it would carry tracked source away."""

    root = _repo(home / "code")
    inner = _nested_checkout(root)
    (root / "notes.txt").write_text("keep me\n", encoding="utf-8")

    assert window.quarantine_untracked(root, home) is None

    # The inner repository keeps its source, its ``.git`` and its local config.
    assert (inner / "tracked.py").read_text(encoding="utf-8") == "INNER = 1\n"
    assert (inner / ".git" / "config").is_file()
    # Nothing else was parked either: the whole batch stands down, not half.
    assert (root / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert not (home.parent / window.QUARANTINE_DIRNAME).exists()
    # And the checkout still reads dirty, so the upgrade is refused as before.
    assert _preflight_refusal(root) == "untracked_only"


def test_an_occupied_quarantine_root_blocks_without_moving_anything(home: Path) -> None:
    root = _repo(home / "code")
    (root / "notes.txt").write_text("keep me\n", encoding="utf-8")
    occupied = home.parent / window.QUARANTINE_DIRNAME
    occupied.write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(window.QuarantineUnavailable) as raised:
        window.quarantine_untracked(root, home)

    assert "quarantine root unavailable" in str(raised.value)
    assert (root / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert occupied.read_text(encoding="utf-8") == "not a directory\n"
    assert _preflight_refusal(root) == "untracked_only"


def test_a_rename_across_volumes_keeps_the_source(home: Path, monkeypatch) -> None:
    """No copy-then-delete: another volume blocks the run, it does not move files."""

    root = _repo(home / "code")
    (root / "notes.txt").write_text("keep me\n", encoding="utf-8")

    def _cross_volume(source, dst_dir) -> None:  # noqa: ANN001
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    # The rename primitive itself fails: a copy-then-delete fallback would
    # still report success and hand back a half-moved user file.
    monkeypatch.setattr(window.os, "rename", _cross_volume)

    with pytest.raises(window.QuarantineUnavailable) as raised:
        window.quarantine_untracked(root, home)

    assert "notes.txt" in str(raised.value)
    assert (root / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    # No half-empty stamp directory and no quarantine root left behind.
    assert not (home.parent / window.QUARANTINE_DIRNAME).exists()
    assert _preflight_refusal(root) == "untracked_only"


@pytest.mark.asyncio
async def test_a_run_that_cannot_park_stands_down_and_frees_the_checkout(
    home: Path, seams
) -> None:
    """Parking is a prerequisite: failing it releases the pin with a receipt."""

    path = _enable(home)
    root = _repo(_checkout(home))
    (root / "notes.txt").write_text("keep me\n", encoding="utf-8")
    (home.parent / window.QUARANTINE_DIRNAME).write_text("busy\n", encoding="utf-8")
    kernel = _Kernel(home, next_start=None)

    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))

    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "quarantine_unavailable"
    assert "quarantine root unavailable" in detail["detail"]
    # Nothing was prepared, nothing rebooted, and the checkout is free again.
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert checkout_lease.read_checkout_pin(root) is None
    assert (root / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert window.read_settings(path)["last_run"]["status"] == window.STATUS_DEPLOY_FAILED


def _junction(link: Path, target: Path) -> None:
    """The one directory link Windows hands out without elevation."""

    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if made.returncode != 0:
        pytest.skip(f"junction unavailable: {made.stdout or made.stderr}")


@pytest.mark.skipif(os.name != "nt", reason="a junction is a Windows link")
def test_a_quarantine_root_linked_into_the_checkout_parks_nothing(
    tmp_path: Path,
) -> None:
    """The destination is checked as it really is, links included.

    The checkout and the state directory are siblings, so both candidate
    parking names are the same path - and that path is a link back into the
    checkout.  Parking there would make git report clean while the litter is
    still inside, and the upgrade would adopt a tree it was told was clean.
    """

    root = _repo(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir()
    (root / "notes.txt").write_text("keep me\n", encoding="utf-8")
    inside = root / "ignored-local"
    inside.mkdir()
    _junction(tmp_path / window.QUARANTINE_DIRNAME, inside)

    with pytest.raises(window.QuarantineUnavailable) as raised:
        window.quarantine_untracked(root, home)

    assert "outside the checkout" in str(raised.value)
    # Not one file was parked inside the checkout, and none left it either.
    assert list(inside.iterdir()) == []
    assert (root / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert _preflight_refusal(root) == "untracked_only"


def _refuse_the_log(monkeypatch) -> None:
    """Fault injection: only ``manifest.txt`` cannot be written."""

    real_write_text = Path.write_text

    def _write(self, *args, **kwargs):  # noqa: ANN001
        if self.name == "manifest.txt":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _write)


def test_a_manifest_that_cannot_be_written_keeps_every_path_and_stops(
    home: Path, monkeypatch
) -> None:
    """No receipt names a log that is not there, and no moved file goes missing."""

    root = _repo(home / "code")
    strays = [f"stray-{index:02d}.txt" for index in range(12)]
    for name in strays:
        (root / name).write_text(f"{name}\n", encoding="utf-8")
    _refuse_the_log(monkeypatch)

    with pytest.raises(window.QuarantineUnavailable) as raised:
        window.quarantine_untracked(root, home)

    record = raised.value.record
    assert record is not None
    # The receipt does not point at a manifest that could not be written ...
    assert "manifest" not in record
    assert record["manifest_error"]
    # ... because the record itself is now the only way back to every file.
    assert record["count"] == len(strays)
    assert [item["path"] for item in record["parked"]] == strays
    for item in record["parked"]:
        assert Path(item["parked_at"]).is_file()
    assert not (Path(record["directory"]) / "manifest.txt").exists()
    # Parked, never deleted: the checkout is empty of strays, nothing is lost.
    assert [name for name in strays if (root / name).exists()] == []


@pytest.mark.asyncio
async def test_a_run_whose_map_cannot_be_written_stands_down(
    home: Path, seams, monkeypatch
) -> None:
    """An untraceable batch stops the upgrade; the receipt lists all of it."""

    path = _enable(home)
    root = _repo(_checkout(home))
    (root / "notes.txt").write_text("keep me\n", encoding="utf-8")
    (root / "orchestrator" / "hotfix.log").write_text("log line\n", encoding="utf-8")
    kernel = _Kernel(home, next_start=None)
    _refuse_the_log(monkeypatch)

    detail = await _tick(kernel, home, _epoch(2026, 12, 2, 1, 0))

    assert detail["status"] == window.STATUS_DEPLOY_FAILED
    assert detail["reason"] == "quarantine_unavailable"
    parked = detail["quarantine"]
    assert "manifest" not in parked and parked["count"] == 2
    assert all(Path(item["parked_at"]).is_file() for item in parked["parked"])
    # Nothing was prepared, nothing rebooted, and the checkout is free again.
    assert seams.calls["prepare"] == []
    assert kernel.reboots == []
    assert checkout_lease.read_checkout_pin(root) is None
    # The ledger carries the same complete map back to the parked files.
    recorded = window.read_settings(path)["last_run"]["quarantine"]
    assert {item["path"] for item in recorded["parked"]} == {
        "notes.txt",
        "orchestrator/hotfix.log",
    }
    assert "manifest" not in recorded
