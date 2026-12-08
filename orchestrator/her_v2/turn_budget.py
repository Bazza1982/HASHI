"""Task-scoped convergence budget for scheduled turns.

The engine deliberately refuses generic ceilings (see
``REMOVED_HER_V2_LIMIT_FIELDS`` in :mod:`orchestrator.her_v2.config`). A
scheduled job is a different thing from an ordinary conversational turn: the
task layer opens it, the task layer knows it is open-ended, and a job that keeps
producing new results never trips the meaningful-progress liveness detector.
Such a job can therefore occupy a session for hours while the next message for
the same session waits behind it.

The budget below belongs to the task layer:

* the defaults (and their environment overrides) live here, next to the
  scheduler policy, not in the HER v2 configuration;
* a job may narrow or widen them through its own record;
* the engine honours a budget only when one is supplied per request, so an
  ordinary turn keeps no ceiling at all.

When the budget is exhausted the turn stops with an explicit reason and reports
that the work is incomplete -- it never reports success.

A budget stop ends without any provider failure, so the Turn's own counter is
the only witness of the Tool calls it already made. The stopped result reports
that count, and a non-zero count means side effects are possible, so the
terminal diagnostic and the retry evidence describe the work that happened
rather than reading zero.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

# Terminal reasons. They are stable identifiers: the UI, the audit log and the
# scheduler all key off them.
REASON_TOOL_BUDGET = "turn_tool_budget_exhausted"
REASON_WALL_BUDGET = "turn_wall_budget_exhausted"

TASK_BUDGET_REASONS = frozenset({REASON_TOOL_BUDGET, REASON_WALL_BUDGET})

TOOL_BUDGET_ENV = "HASHI_HER_CRON_TOOL_BUDGET"
WALL_BUDGET_ENV = "HASHI_HER_CRON_WALL_BUDGET_S"

# A cron job gets 60 tool calls or 30 minutes, whichever comes first. Both are
# far above a normal scheduled report and far below the observed 113 calls /
# 80 minutes of shell time that motivated this budget.
DEFAULT_TASK_TOOL_BUDGET = 60
DEFAULT_TASK_WALL_BUDGET_S = 1800.0

# Only open-ended scheduled jobs carry a budget. Heartbeats are short, frequent
# and already bounded by their own managed loop.
BUDGETED_JOB_KINDS = frozenset({"cron"})


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _positive_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


@dataclass(frozen=True)
class TurnBudget:
    """One task-layer convergence budget, in tool calls and wall-clock time."""

    max_tool_calls: int = DEFAULT_TASK_TOOL_BUDGET
    max_wall_seconds: float = DEFAULT_TASK_WALL_BUDGET_S
    task_id: str = ""

    def describe(self) -> str:
        return (
            f"tool calls {self.max_tool_calls}, "
            f"wall clock {int(self.max_wall_seconds)}s"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_tool_calls": self.max_tool_calls,
            "max_wall_seconds": self.max_wall_seconds,
            "task_id": self.task_id,
        }


def configured_task_budget() -> TurnBudget:
    """Task-layer defaults, overridable through the environment."""

    return TurnBudget(
        max_tool_calls=_positive_int(
            os.environ.get(TOOL_BUDGET_ENV), DEFAULT_TASK_TOOL_BUDGET
        ),
        max_wall_seconds=_positive_float(
            os.environ.get(WALL_BUDGET_ENV), DEFAULT_TASK_WALL_BUDGET_S
        ),
    )


def _budget_from_job(
    context: Mapping[str, Any],
    defaults: TurnBudget,
) -> TurnBudget:
    """Let a job narrow or widen its own budget, keeping the task-layer floor."""

    return TurnBudget(
        max_tool_calls=_positive_int(
            context.get("turn_tool_budget"), defaults.max_tool_calls
        ),
        max_wall_seconds=_positive_float(
            context.get("turn_wall_budget_s"), defaults.max_wall_seconds
        ),
        task_id=str(context.get("task_id") or "").strip(),
    )


def resolve_task_turn_budget(
    request_meta: Mapping[str, Any] | None,
    *,
    defaults: TurnBudget | None = None,
) -> TurnBudget | None:
    """Resolve the budget for one request from its scheduler context.

    Returns ``None`` for anything that is not a budgeted scheduled job, so an
    ordinary conversation turn carries no engine-level ceiling.
    """

    meta = request_meta if isinstance(request_meta, Mapping) else {}
    raw_context = meta.get("scheduler_context")
    if not isinstance(raw_context, Mapping):
        return None
    kind = str(raw_context.get("kind") or "").strip().lower()
    if kind not in BUDGETED_JOB_KINDS:
        return None
    return _budget_from_job(raw_context, defaults or configured_task_budget())


def turn_budget_from_dict(payload: Any) -> TurnBudget | None:
    """Rebuild a budget that crossed the private managed-host boundary."""

    if not isinstance(payload, Mapping):
        return None
    return TurnBudget(
        max_tool_calls=_positive_int(
            payload.get("max_tool_calls"), DEFAULT_TASK_TOOL_BUDGET
        ),
        max_wall_seconds=_positive_float(
            payload.get("max_wall_seconds"), DEFAULT_TASK_WALL_BUDGET_S
        ),
        task_id=str(payload.get("task_id") or "").strip(),
    )


class TurnBudgetTracker:
    """Per-turn accounting for a task-layer budget."""

    def __init__(
        self,
        budget: TurnBudget,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.budget = budget
        self.clock = clock
        self.started_at = float(clock())
        self.tool_calls = 0
        self.exhausted_at_reason: str | None = None

    def note_tool_call(self) -> None:
        self.tool_calls += 1

    def elapsed_s(self) -> float:
        return max(0.0, float(self.clock()) - self.started_at)

    def exhausted_reason(self) -> str | None:
        """Return the terminal reason once a limit is reached, else ``None``."""

        if self.exhausted_at_reason is not None:
            return self.exhausted_at_reason
        reason: str | None = None
        if self.tool_calls >= int(self.budget.max_tool_calls):
            reason = REASON_TOOL_BUDGET
        elif self.elapsed_s() >= float(self.budget.max_wall_seconds):
            reason = REASON_WALL_BUDGET
        if reason is not None:
            self.exhausted_at_reason = reason
        return reason

    def snapshot(self) -> dict[str, Any]:
        return {
            "task_id": self.budget.task_id,
            "max_tool_calls": self.budget.max_tool_calls,
            "max_wall_seconds": self.budget.max_wall_seconds,
            "tool_calls": self.tool_calls,
            "elapsed_s": round(self.elapsed_s(), 3),
            "exhausted_reason": self.exhausted_at_reason,
        }


def budget_limited_message(budget: TurnBudget, reason: str) -> str:
    """Honest user-visible report: the work is incomplete, and why."""

    limit = (
        f"{budget.max_tool_calls} tool calls"
        if reason == REASON_TOOL_BUDGET
        else f"{int(budget.max_wall_seconds)} seconds"
    )
    return (
        "Stopped at the scheduled task budget: this turn reached "
        f"{limit} before finishing. The work is incomplete -- review what was "
        "done and rerun the task if it is still needed. "
        f"Reason: {reason}."
    )
# HASHI-Fingerprint: hfp_bda92292731a44d9aa1bfbeecd2f1849
