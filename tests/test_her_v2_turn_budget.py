"""Task-layer convergence budget for scheduled HERV3 turns.

An open-ended cron job can keep producing new Tool results forever, so the
meaningful-progress liveness detector never fires and the session behind it
never starts. These tests pin the task-layer budget: it converges the turn, it
reports the work as incomplete, and it leaves ordinary turns untouched.
"""
from __future__ import annotations

import asyncio

import pytest

from orchestrator.her_v2.audit import DurableAuditLog
from orchestrator.her_v2.config import HERv2Config
from orchestrator.her_v2.interfaces import RecordingDelivery
from orchestrator.her_v2.ledger import LedgerStore
from orchestrator.her_v2.models import StageResponse, TerminalState
from orchestrator.her_v2.request_policy import build_scheduler_request_context
from orchestrator.her_v2.runtime import HERv2Runtime
from orchestrator.her_v2.turn_budget import (
    DEFAULT_TASK_TOOL_BUDGET,
    DEFAULT_TASK_WALL_BUDGET_S,
    REASON_TOOL_BUDGET,
    REASON_WALL_BUDGET,
    TurnBudget,
    TurnBudgetTracker,
    configured_task_budget,
    resolve_task_turn_budget,
)


class _AlwaysNewResultProvider:
    """One model call whose Tool loop always returns different content."""

    def __init__(self, tool_calls: int = 50, *, pause: bool = True):
        self.tool_calls = tool_calls
        self.pause = pause
        self.invoked = 0
        self.completed_tool_calls = 0

    def tool_catalogue(self, *, allow_side_effects, delegated_tools=None):
        return ()

    async def invoke(self, profile, request):
        self.invoked += 1
        if request.progress_callback is not None:
            for index in range(1, self.tool_calls + 1):
                request.progress_callback("tool_end", f"result-{index}", True)
                self.completed_tool_calls += 1
                if self.pause:
                    await asyncio.sleep(0)
        return StageResponse(
            data={"message": "Final answer."},
            provider=profile.engine,
            model=profile.model,
        )


def _runtime(tmp_path, provider, *, turn_budget=None):
    return HERv2Runtime(
        config=HERv2Config.from_mapping(
            {"main": {"provider": "fake-api", "model": "main-model"}}
        ),
        provider=provider,
        ledger_store=LedgerStore(tmp_path / "ledgers"),
        audit_log=DurableAuditLog(
            tmp_path / "audit.jsonl", tmp_path / "audit-fallback.jsonl"
        ),
        delivery=RecordingDelivery(),
    )


# --------------------------------------------------------------------------- #
# Task-layer policy
# --------------------------------------------------------------------------- #


def test_defaults_are_task_layer_values(monkeypatch):
    monkeypatch.delenv("HASHI_HER_CRON_TOOL_BUDGET", raising=False)
    monkeypatch.delenv("HASHI_HER_CRON_WALL_BUDGET_S", raising=False)
    budget = configured_task_budget()
    assert budget.max_tool_calls == DEFAULT_TASK_TOOL_BUDGET
    assert budget.max_wall_seconds == DEFAULT_TASK_WALL_BUDGET_S


def test_defaults_are_environment_overridable(monkeypatch):
    monkeypatch.setenv("HASHI_HER_CRON_TOOL_BUDGET", "12")
    monkeypatch.setenv("HASHI_HER_CRON_WALL_BUDGET_S", "90")
    budget = configured_task_budget()
    assert budget.max_tool_calls == 12
    assert budget.max_wall_seconds == 90.0


def test_only_scheduled_cron_jobs_carry_a_budget():
    assert resolve_task_turn_budget(None) is None
    assert resolve_task_turn_budget({}) is None
    # An ordinary conversation turn has no scheduler context at all.
    assert resolve_task_turn_budget({"request_mode": "text"}) is None
    # Heartbeats are already bounded by their own managed loop.
    heartbeat = {"scheduler_context": {"kind": "heartbeat", "task_id": "hb-1"}}
    assert resolve_task_turn_budget(heartbeat) is None


def test_cron_turn_resolves_the_task_layer_default():
    meta = {"scheduler_context": {"kind": "cron", "task_id": "lulu-mail"}}
    budget = resolve_task_turn_budget(meta)
    assert budget is not None
    assert budget.max_tool_calls == DEFAULT_TASK_TOOL_BUDGET
    assert budget.task_id == "lulu-mail"


def test_a_job_may_narrow_its_own_budget():
    context = build_scheduler_request_context(
        {"id": "lulu-mail", "turn_budget": {"max_tool_calls": 7, "max_wall_seconds": 120}},
        kind="cron",
        trigger="scheduled",
    )
    budget = resolve_task_turn_budget({"scheduler_context": context})
    assert budget is not None
    assert budget.max_tool_calls == 7
    assert budget.max_wall_seconds == 120.0


def test_budget_tracker_reports_the_limit_it_reached():
    now = {"value": 0.0}
    tracker = TurnBudgetTracker(
        TurnBudget(max_tool_calls=3, max_wall_seconds=100.0),
        clock=lambda: now["value"],
    )
    for _ in range(2):
        tracker.note_tool_call()
    assert tracker.exhausted_reason() is None
    tracker.note_tool_call()
    assert tracker.exhausted_reason() == REASON_TOOL_BUDGET

    wall = TurnBudgetTracker(
        TurnBudget(max_tool_calls=1000, max_wall_seconds=10.0),
        clock=lambda: now["value"],
    )
    now["value"] = 11.0
    assert wall.exhausted_reason() == REASON_WALL_BUDGET


# --------------------------------------------------------------------------- #
# Runtime convergence
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_turn_converges_at_the_tool_budget_instead_of_running_on(
    tmp_path: pytest.TempPathFactory,
) -> None:
    provider = _AlwaysNewResultProvider(tool_calls=50)
    runtime = _runtime(
        tmp_path, provider, turn_budget=TurnBudget(max_tool_calls=5, max_wall_seconds=600.0)
    )

    result = await runtime.run_turn(
        "Check the mail",
        "request-budget",
        turn_budget=TurnBudget(max_tool_calls=5, max_wall_seconds=600.0),
    )

    # The loop stopped at the budget instead of running all fifty calls.
    assert provider.completed_tool_calls == 5
    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_TOOL_BUDGET
    # It reports an incomplete turn with the reason, never a silent success.
    assert "incomplete" in result.text.casefold()
    assert REASON_TOOL_BUDGET in result.text
    assert result.ledger["terminal_reason"] == REASON_TOOL_BUDGET


@pytest.mark.asyncio
async def test_a_turn_without_a_budget_keeps_no_ceiling(tmp_path: pytest.TempPathFactory) -> None:
    provider = _AlwaysNewResultProvider(tool_calls=400)

    result = await _runtime(tmp_path, provider).run_turn(
        "Answer normally", "request-unbudgeted"
    )

    assert provider.completed_tool_calls == 400
    assert result.terminal_state is TerminalState.COMPLETED


@pytest.mark.asyncio
async def test_a_long_task_under_its_budget_is_not_killed(tmp_path: pytest.TempPathFactory) -> None:
    provider = _AlwaysNewResultProvider(tool_calls=40)

    result = await _runtime(tmp_path, provider).run_turn(
        "Write the long report",
        "request-under-budget",
        turn_budget=TurnBudget(max_tool_calls=60, max_wall_seconds=1800.0),
    )

    assert provider.completed_tool_calls == 40
    assert result.terminal_state is TerminalState.COMPLETED


@pytest.mark.asyncio
async def test_the_session_is_free_for_the_next_turn(tmp_path: pytest.TempPathFactory) -> None:
    """A budget stop must release the turn so the queued message can start."""

    provider = _AlwaysNewResultProvider(tool_calls=50)
    runtime = _runtime(tmp_path, provider)
    budget = TurnBudget(max_tool_calls=4, max_wall_seconds=600.0)

    stopped = await runtime.run_turn("Check the mail", "request-first", turn_budget=budget)
    assert stopped.terminal_state is TerminalState.STOPPED

    provider.tool_calls = 0
    following = await runtime.run_turn("Next question", "request-second", turn_budget=budget)

    # Nothing from the stopped turn still holds the runtime: the next request
    # runs to its own completion instead of waiting behind it.
    assert following.terminal_state is TerminalState.COMPLETED
# HASHI-Fingerprint: hfp_9af53b6aecd34d4297e0ef695c0b0347
