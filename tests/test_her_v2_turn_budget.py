"""Task-layer convergence budget for scheduled HERV3 turns.

An open-ended cron job can keep producing new Tool results forever, so the
meaningful-progress liveness detector never fires and the session behind it
never starts. These tests pin the task-layer budget: it converges the turn, it
reports the work as incomplete, and it leaves ordinary turns untouched.
"""
from __future__ import annotations

import asyncio

import pytest

from adapters.her_v2_provider import _AdapterDelivery
from orchestrator.her_v2 import interfaces as her_interfaces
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
# --------------------------------------------------------------------------- #
# Round 2: a wall budget must fire while a Tool is still running
# --------------------------------------------------------------------------- #


class _HangingToolProvider:
    """A Tool call that never returns: only the wall clock can end the Turn."""

    def __init__(self) -> None:
        self.entered = False
        self.cancelled = False

    def tool_catalogue(self, *, allow_side_effects, delegated_tools=None):
        return ()

    async def invoke(self, profile, request):
        self.entered = True
        if request.progress_callback is not None:
            request.progress_callback("tool_start", "shell: long command", True)
        try:
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return StageResponse(
            data={"message": "unreachable"},
            provider=profile.engine,
            model=profile.model,
        )


@pytest.mark.asyncio
async def test_wall_budget_stops_a_turn_inside_a_running_tool(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """A Tool that is still waiting must not hold the session past the budget."""

    provider = _HangingToolProvider()
    runtime = _runtime(tmp_path, provider)
    budget = TurnBudget(max_tool_calls=60, max_wall_seconds=0.2)

    result = await asyncio.wait_for(
        runtime.run_turn("Check the mail", "request-wall-clock", turn_budget=budget),
        timeout=10,
    )

    assert provider.entered is True
    assert provider.cancelled is True, "the in-flight Tool call was never cancelled"
    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_WALL_BUDGET
    assert result.ledger["terminal_reason"] == REASON_WALL_BUDGET
    assert "incomplete" in result.text.casefold()


@pytest.mark.asyncio
async def test_an_unbudgeted_turn_keeps_no_wall_clock(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """The watchdog exists only for a supplied task-layer budget."""

    provider = _AlwaysNewResultProvider(tool_calls=3)

    result = await asyncio.wait_for(
        _runtime(tmp_path, provider).run_turn("Answer normally", "request-no-clock"),
        timeout=10,
    )

    assert result.terminal_state is TerminalState.COMPLETED


# --------------------------------------------------------------------------- #
# Round 2: the receipt of the budget message decides the delivery claim
# --------------------------------------------------------------------------- #


def _budget_runtime(tmp_path, delivery):
    return HERv2Runtime(
        config=HERv2Config.from_mapping(
            {"main": {"provider": "fake-api", "model": "main-model"}}
        ),
        provider=_AlwaysNewResultProvider(tool_calls=5),
        ledger_store=LedgerStore(tmp_path / "ledgers"),
        audit_log=DurableAuditLog(
            tmp_path / "audit.jsonl", tmp_path / "audit-fallback.jsonl"
        ),
        delivery=delivery,
    )


@pytest.mark.asyncio
async def test_a_rejected_budget_message_is_not_reported_as_delivered(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """The transport refused it, so the caller's terminal path must still run."""

    delivery = RecordingDelivery(fail_kinds={"final"})
    runtime = _budget_runtime(tmp_path, delivery)

    result = await runtime.run_turn(
        "Check the mail",
        "request-rejected",
        turn_budget=TurnBudget(max_tool_calls=2, max_wall_seconds=600.0),
    )

    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_TOOL_BUDGET
    assert result.final_already_delivered is False
    assert [record.kind for record in delivery.records] == []


@pytest.mark.asyncio
async def test_an_accepted_budget_message_is_reported_as_delivered(
    tmp_path: pytest.TempPathFactory,
) -> None:
    delivery = RecordingDelivery()
    runtime = _budget_runtime(tmp_path, delivery)

    result = await runtime.run_turn(
        "Check the mail",
        "request-accepted",
        turn_budget=TurnBudget(max_tool_calls=2, max_wall_seconds=600.0),
    )

    assert result.terminal_state is TerminalState.STOPPED
    assert result.final_already_delivered is True
    assert [record.kind for record in delivery.records] == ["final"]


# --------------------------------------------------------------------------- #
# Round 2: the managed (PAO) path must carry the same budget
# --------------------------------------------------------------------------- #


class _RecordingExecutor:
    """The managed executor, reduced to the one call the binding makes."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def run_her(self, runtime, prompt, request_id, **arguments):
        self.calls.append(
            {"runtime": runtime, "prompt": prompt, "request_id": request_id, **arguments}
        )
        return "managed-result"


class _RecordingRuntime:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def run_turn(self, prompt, request_id, **arguments):
        self.calls.append({"prompt": prompt, "request_id": request_id, **arguments})
        return "runtime-result"


def _binding(turn_id: str = "turn-managed"):
    from types import SimpleNamespace

    return SimpleNamespace(context=SimpleNamespace(turn_id=turn_id))


@pytest.mark.asyncio
async def test_the_managed_turn_forwards_the_budget_to_its_executor() -> None:
    from orchestrator.permissions.her_binding import ManagedHerTurn

    executor = _RecordingExecutor()
    turn = ManagedHerTurn(
        owner=object(), binding=_binding(), executor=executor
    )
    budget = TurnBudget(max_tool_calls=9, max_wall_seconds=90.0)

    result = await turn.run(
        _RecordingRuntime(), "Check the mail", "request-managed", turn_budget=budget
    )

    assert result == "managed-result"
    assert executor.calls[0]["turn_budget"] is budget


@pytest.mark.asyncio
async def test_the_managed_turn_forwards_the_budget_to_run_turn() -> None:
    from orchestrator.permissions.her_binding import ManagedHerTurn

    runtime = _RecordingRuntime()
    turn = ManagedHerTurn(
        owner=object(), binding=_binding(), executor=object()
    )
    budget = TurnBudget(max_tool_calls=9, max_wall_seconds=90.0)

    result = await turn.run(runtime, "Check the mail", "request-l1", turn_budget=budget)

    assert result == "runtime-result"
    assert runtime.calls[0]["turn_budget"] is budget


def test_the_host_command_budget_payload_round_trips() -> None:
    """The L2 path sends data, not an object; the host must rebuild it."""

    from orchestrator.her_v2.turn_budget import turn_budget_from_dict
    from orchestrator.permissions.restricted_her_host import _FIELDS

    budget = TurnBudget(max_tool_calls=7, max_wall_seconds=120.0, task_id="lulu-mail")
    rebuilt = turn_budget_from_dict(budget.as_dict())

    assert rebuilt == budget
    assert turn_budget_from_dict(None) is None
    # An ordinary turn sends no budget at all.
    assert turn_budget_from_dict({"max_tool_calls": 7}) is not None
    assert "turn_budget" in _FIELDS


# --------------------------------------------------------------------------- #
# Round 3: an unfinished teardown must not hold the Turn
# --------------------------------------------------------------------------- #


class _HangingCleanupProvider:
    """A cancelled call whose own cleanup does not return on its own."""

    def __init__(self) -> None:
        self.entered = False
        self.cancelled = False
        self.cleanup_finished = False
        self.cleanup_cancels = 0
        self.release = asyncio.Event()

    def tool_catalogue(self, *, allow_side_effects, delegated_tools=None):
        return ()

    async def invoke(self, profile, request):
        self.entered = True
        if request.progress_callback is not None:
            request.progress_callback("tool_start", "shell: long command", True)
        try:
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            self.cancelled = True
            # Cleanup of its own that keeps waiting through further
            # cancellation, exactly like a Provider still tearing its call
            # down: only this test's release lets it return.
            while not self.release.is_set():
                try:
                    await asyncio.shield(self.release.wait())
                except asyncio.CancelledError:
                    self.cleanup_cancels += 1
                    continue
            self.cleanup_finished = True
            raise
        return StageResponse(
            data={"message": "unreachable"},
            provider=profile.engine,
            model=profile.model,
        )


@pytest.mark.asyncio
async def test_a_teardown_that_never_returns_cannot_hold_the_turn(
    tmp_path: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wall clock ends the Turn even when cancellation cleanup hangs."""

    monkeypatch.setattr(
        her_interfaces, "CANCELLED_STAGE_TEARDOWN_GRACE_S", 0.2, raising=False
    )
    provider = _HangingCleanupProvider()
    runtime = _runtime(tmp_path, provider)

    result = await asyncio.wait_for(
        runtime.run_turn(
            "Check the mail",
            "request-hanging-cleanup",
            turn_budget=TurnBudget(max_tool_calls=60, max_wall_seconds=0.2),
        ),
        timeout=5,
    )

    assert provider.cancelled is True
    assert provider.cleanup_finished is False, "this test is about unfinished cleanup"
    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_WALL_BUDGET
    assert result.ledger["terminal_reason"] == REASON_WALL_BUDGET

    # Releasing the leftover cleanup only keeps the test loop tidy.
    provider.release.set()
    await asyncio.sleep(0.05)


# --------------------------------------------------------------------------- #
# Round 3: a deferred final receipt is not a delivery
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_a_deferred_budget_message_is_not_reported_as_delivered(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """The HASHI transport defers the final lane, so the caller still sends it."""

    async def router_accepts(event) -> bool:
        del event
        return True

    delivery = _AdapterDelivery(router_accepts, allow_immediate_response=False)
    runtime = _budget_runtime(tmp_path, delivery)

    result = await runtime.run_turn(
        "Check the mail",
        "request-deferred",
        turn_budget=TurnBudget(max_tool_calls=2, max_wall_seconds=600.0),
    )

    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_TOOL_BUDGET
    assert result.final_already_delivered is False

# --------------------------------------------------------------------------- #
# Round 4: a teardown that outlives the grace keeps its owner
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_a_lingering_teardown_stays_reachable_until_it_returns(
    tmp_path: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Turn ends, yet the still-cancelling stage keeps a stop handle."""

    monkeypatch.setattr(
        her_interfaces, "CANCELLED_STAGE_TEARDOWN_GRACE_S", 0.2, raising=False
    )
    provider = _HangingCleanupProvider()
    runtime = _runtime(tmp_path, provider)
    turn_id = "turn-lingering-teardown"

    result = await asyncio.wait_for(
        runtime.run_turn(
            "Check the mail",
            "request-lingering-teardown",
            turn_id=turn_id,
            turn_budget=TurnBudget(max_tool_calls=60, max_wall_seconds=0.2),
        ),
        timeout=5,
    )

    # The Run ends on its budget even though its cleanup is still unwinding.
    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_WALL_BUDGET
    assert provider.cleanup_finished is False

    # That unwinding stage keeps its owner: the existing stop path still
    # reaches it instead of reporting an unknown Turn.
    stop_reached_the_teardown = await runtime.stop_turn(
        turn_id, reason="USER_STOP"
    )
    try:
        assert stop_reached_the_teardown is True, "the Turn reported itself gone"
        for _ in range(100):
            if provider.cleanup_cancels:
                break
            await asyncio.sleep(0.01)
        assert provider.cleanup_cancels >= 1, "the stop never reached the teardown"
    finally:
        # Never leave a teardown running, even when an assertion fails.
        provider.release.set()

    # Once it really returns, the Turn's slot is released.
    for _ in range(100):
        if turn_id not in runtime._controls:
            break
        await asyncio.sleep(0.01)
    assert provider.cleanup_finished is True
    assert turn_id not in runtime._controls
    assert await runtime.stop_turn(turn_id) is False


# HASHI-Fingerprint: hfp_9af53b6aecd34d4297e0ef695c0b0347


# --------------------------------------------------------------------------- #
# Round 4: a budget stop must report the Tool calls it already made
# --------------------------------------------------------------------------- #


class _ProviderCounters:
    """The Provider's own Tool counters, which a CLI backend reports as zero."""

    def __init__(self, tool_call_count: int = 0, tool_loop_count: int = 0) -> None:
        self.tool_call_count = tool_call_count
        self.tool_loop_count = tool_loop_count


@pytest.mark.asyncio
async def test_a_budget_stop_carries_the_tool_calls_it_already_made(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """The result itself must carry the count, not only the stop reason."""

    provider = _AlwaysNewResultProvider(tool_calls=50)
    budget = TurnBudget(max_tool_calls=5, max_wall_seconds=600.0)

    result = await _runtime(tmp_path, provider, turn_budget=budget).run_turn(
        "Check the mail", "request-carried-count", turn_budget=budget
    )

    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_TOOL_BUDGET
    assert result.tool_call_count == 5


@pytest.mark.asyncio
async def test_a_budget_stop_reports_its_count_in_the_terminal_fields(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """The terminal report must not claim zero calls and no side effects."""

    from adapters.her_v2 import _turn_tool_evidence

    provider = _AlwaysNewResultProvider(tool_calls=50)
    budget = TurnBudget(max_tool_calls=5, max_wall_seconds=600.0)

    result = await _runtime(tmp_path, provider, turn_budget=budget).run_turn(
        "Check the mail", "request-reported-count", turn_budget=budget
    )

    assert result.terminal_state is TerminalState.STOPPED
    assert result.error == REASON_TOOL_BUDGET
    # The Turn's own counter is the only witness: the Provider reported none.
    tool_call_count, _, side_effects_possible = _turn_tool_evidence(
        result, _ProviderCounters(), result.primary_failure
    )
    assert tool_call_count == 5
    assert side_effects_possible is True


@pytest.mark.asyncio
async def test_an_unbudgeted_turn_reports_no_tool_evidence_of_its_own(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """A Turn without a budget has no counter, so nothing is invented."""

    from adapters.her_v2 import _turn_tool_evidence

    provider = _AlwaysNewResultProvider(tool_calls=3)

    result = await _runtime(tmp_path, provider).run_turn(
        "Answer normally", "request-no-count"
    )

    assert result.terminal_state is TerminalState.COMPLETED
    assert result.tool_call_count == 0
    assert _turn_tool_evidence(result, _ProviderCounters(), {}) == (0, 0, False)


@pytest.mark.asyncio
async def test_the_highest_reported_count_wins(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """A provider that does count its calls must never be reported lower."""

    from adapters.her_v2 import _turn_tool_evidence

    provider = _AlwaysNewResultProvider(tool_calls=50)
    budget = TurnBudget(max_tool_calls=4, max_wall_seconds=600.0)

    result = await _runtime(tmp_path, provider, turn_budget=budget).run_turn(
        "Check the mail", "request-max-count", turn_budget=budget
    )

    tool_call_count, _, side_effects_possible = _turn_tool_evidence(
        result, _ProviderCounters(tool_call_count=7, tool_loop_count=2), {}
    )
    assert tool_call_count == 7
    assert side_effects_possible is True


@pytest.mark.asyncio
async def test_a_budget_stop_is_never_offered_as_safe_to_replay(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """The same fields drive retry safety: counted calls must block replay."""

    from adapters.her_v2 import _turn_tool_evidence
    from orchestrator.runtime_debug_reporting import safe_retry_evidence

    provider = _AlwaysNewResultProvider(tool_calls=50)
    budget = TurnBudget(max_tool_calls=5, max_wall_seconds=600.0)

    result = await _runtime(tmp_path, provider, turn_budget=budget).run_turn(
        "Check the mail", "request-retry-safety", turn_budget=budget
    )
    tool_call_count, _, side_effects_possible = _turn_tool_evidence(
        result, _ProviderCounters(), result.primary_failure
    )

    evidence = safe_retry_evidence(
        {
            "success": False,
            "tool_call_count": tool_call_count,
            "side_effects_possible": side_effects_possible,
            "error_retryable": True,
        }
    )
    assert evidence["status"] == "absent"
    assert evidence["reasons"] == ["side_effects_possible"]
    # The pre-fix reading (zero calls, no side effects) offered a safe replay.
    assert safe_retry_evidence(
        {
            "success": False,
            "tool_call_count": 0,
            "side_effects_possible": False,
            "error_retryable": True,
        }
    )["status"] == "present"
