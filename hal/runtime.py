"""HAL v0.1 runtime engine: deterministic matching and execution intents.

Pure planning layer. It never touches aiohttp, SQLite, commands or agents:
the owning service applies the returned intents to durable state and asks the
injected dispatch adapter to execute actions. Keeping this layer free of I/O
makes every semantics decision unit-testable with real compiled programs.

Author boundary: no new vocabulary, keywords or semantics are invented here.
Anything the author reserved (else, $stop, alias mapping) is already rejected
by ``hal.language`` and is never re-interpreted at runtime.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace as dataclass_replace
from typing import Any, Mapping, Sequence

from hal import compile_hal, entry_matches, HALSyntaxError
from hal.language import resolve_prompt, resolve_role_target, source_matches
from hal.event_source import (
    EVENT_REWORK_EXHAUSTED,
    EVENT_SYSTEM_IDLE,
    EVENT_WHITEBOARD_STAGE,
    SOURCE_WHITEBOARD,
    HalTrigger,
    event_availability,
)

# Exec states.
EXEC_ACTIVE = "active"
EXEC_COMPLETED = "completed"
EXEC_FAILED = "failed"
EXEC_DISABLED = "disabled"
# A native command was accepted but its real completion cannot be observed:
# accepting a reboot/deploy request does not mean the reboot/deploy finished.
EXEC_UNVERIFIED = "unverified"

# Receipt states.
RECEIPT_DISPATCHED = "dispatched"
RECEIPT_FAILED = "failed"


@dataclass(frozen=True)
class DispatchDirective:
    """One action the service must execute through the dispatch adapter."""

    exec_id: str
    stage: int
    kind: str  # "prompt" | "native_command"
    target: str | None
    payload: str
    idempotency_key: str
    # Set when the action cannot be rendered (e.g. unbound @agent_trigger on a
    # system event). The service fails the stage honestly instead of dispatching.
    unbound_reason: str | None = None
    # The card role whose empty value made a role target unroutable
    # (implementer/reviewer/tester). Kept as its own field so the service can say
    # WHICH field is missing instead of only reporting that the stage failed.
    unbound_role: str | None = None
    # The card role this target was READ FROM (``implementer``/``reviewer``/
    # ``tester``), set whenever the action target is ``@{role}``. A role target
    # is quoted from the transition snapshot, so a late (or retried) dispatch
    # must re-check the card before mailing: the card may have moved on or been
    # handed to another person in the meantime.
    role_target: str | None = None
    # ``@idle(@@team)`` candidates in team order. The service picks the first
    # one that is live and idle; it never falls back to an Agent outside this
    # tuple, so a busy pool queues instead of leaking work.
    idle_members: tuple[str, ...] = ()


@dataclass(frozen=True)
class CreateIntent:
    """Start a new workflow execution from an entry match."""

    rule_id: str
    rule_revision: int
    rule_name: str
    workflow_index: int
    exec_id: str
    trigger_event_id: str
    trigger_agent: str | None
    trigger_kind: str
    directive: DispatchDirective
    # (rule_id, workflow_index, trigger_event_id) — service enforces uniqueness
    # for idempotency, so two workflows of the same rule and event stay distinct.
    dedupe_key: tuple[str, int, str]
    # Event context frozen onto the execution so later stages render the same
    # card data and role routing as the entry stage.
    context: Mapping[str, Any] | None = None
    # ``(card_id, revision)`` already counted into this batch. The service
    # records them only after the dispatch is accepted, so a failed dispatch
    # does not silently burn four cards.
    batch: tuple[tuple[str, int | None], ...] = ()


@dataclass(frozen=True)
class AdvanceIntent:
    """Advance an active workflow one stage from a correlated trigger."""

    exec_id: str
    stage: int
    trigger_event_id: str
    directive: DispatchDirective
    dedupe_key: tuple[str, str]


@dataclass(frozen=True)
class Hint:
    """Truthful status hint; never changes execution semantics."""

    exec_id: str
    detail: str


def validate_script(script: str) -> dict[str, Any]:
    """Compile + map every event to its real availability. Never persists."""
    try:
        program = compile_hal(script)
    except HALSyntaxError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "line": exc.line,
            "column": exc.column,
            "workflows": [],
            "teams": [],
            "diagnostics": [],
        }
    workflows = []
    diagnostics: list[dict[str, Any]] = []
    for index, workflow in enumerate(program.workflows):
        stages = []
        for stage_index, rule in enumerate(workflow):
            available, reason = event_availability(rule.event)
            stages.append(
                {
                    "stage": stage_index,
                    "line": rule.line,
                    "event": rule.event,
                    "source_agent": rule.source_agent,
                    "action_kind": rule.action.kind,
                    "action_target": rule.action.target,
                    "conditions": [condition_summary(item) for item in rule.conditions],
                    "entry": stage_index == 0,
                    "event_available": available,
                    "event_source": reason,
                }
            )
        entry_ok = stages[0]["event_available"]
        if not entry_ok:
            diagnostics.append(
                {
                    "workflow": index,
                    "kind": "entry_event_unavailable",
                    "message": (
                        f"workflow entry event {stages[0]['event']} has no real "
                        f"source yet ({stages[0]['event_source']}); this workflow "
                        "cannot start"
                    ),
                }
            )
        # The board writes a transition only when a card MOVES into a stage.
        # Creating a card is not a move, so a rule that waits for
        # ``to_stage="initiated"`` is only reachable by moving a card BACK into
        # that stage — never by the new cards it was written for. Measured on
        # the live board (614 transitions): card creation produced no event at
        # all. This is said out loud instead of authoring a silently dead rule.
        if workflow[0].event == EVENT_WHITEBOARD_STAGE:
            _project, entry_to_stage = _stage_filters(workflow[0])
            if entry_to_stage == "initiated":
                diagnostics.append(
                    {
                        "workflow": index,
                        "kind": "creation_is_not_a_transition",
                        "message": (
                            "workflow entry waits for to_stage=\"initiated\", but "
                            "creating a card is not a stage transition: the board "
                            "emits no event on creation, so this rule only fires "
                            "when an existing card is moved back into that stage. "
                            "New cards are not picked up"
                        ),
                    }
                )
        for stage in stages:
            if not stage["entry"] and not stage["event_available"]:
                diagnostics.append(
                    {
                        "workflow": index,
                        "kind": "stage_event_unavailable",
                        "stage": stage["stage"],
                        "message": (
                            f"stage {stage['stage']} waits for {stage['event']} "
                            f"({stage['event_source']}); the workflow will stop "
                            "waiting there honestly"
                        ),
                    }
                )
        workflows.append(
            {
                "index": index,
                "entry_available": entry_ok,
                "stages": stages,
            }
        )
    return {
        "ok": True,
        "error": None,
        "line": None,
        "column": None,
        "workflows": workflows,
        "teams": [
            {"name": name, "members": list(members)}
            for name, members in getattr(program, "teams", ())
        ],
        "diagnostics": diagnostics,
    }


def _exec_still_waiting(exec_row: Mapping[str, Any], stage: int) -> bool:
    return str(exec_row.get("state")) == EXEC_ACTIVE and int(exec_row.get("stage")) == stage


def plan_for_trigger(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    execs: Sequence[Mapping[str, Any]],
    receipts: Sequence[Mapping[str, Any]],
    consumed: set[tuple[str, str]],
    *,
    current_instance: str | None = None,
    cards: Sequence[Mapping[str, Any]] | None = None,
    batch_receipts: Sequence[Mapping[str, Any]] | None = None,
    batch_reserved: Sequence[Mapping[str, Any]] | None = None,
    only_workflows: Mapping[str, set[int]] | None = None,
) -> tuple[list[CreateIntent], list[AdvanceIntent], list[Hint]]:
    """Compute deterministic intents for one trigger. No side effects.

    ``cards`` is the board's live card list and ``batch_receipts`` the cards
    already counted into earlier batches of this rule. Both are only needed for
    ``stage_count`` aggregation; without them such a rule cannot match, because
    the count would be a guess.

    ``batch_reserved`` are cards held by a batch that is still waiting (its
    dispatch was queued, not accepted). Counting only accepted batches let a
    fifth card build a second, overlapping batch while the first was still
    queued; a reservation keeps those cards out of any new batch until the
    waiting one is accepted (ledger) or terminates (released).

    ``only_workflows`` restricts ENTRY matching to the given
    ``{rule_id: {workflow_index}}`` set. The service uses it to run just the
    observing workflows of a mixed script past a human gate, while the advancing
    workflows of that same script stay blocked. Indices are kept as declared,
    so batch ledger rows written from this plan still match later plans.
    """
    creates: list[CreateIntent] = []
    advances: list[AdvanceIntent] = []
    hints: list[Hint] = []

    receipt_by_exec_stage = {(str(r["exec_id"]), int(r["stage"])): r for r in receipts}

    # --- Entry matching: automation-origin runs never start a workflow again.
    if not trigger.automation_origin:
        for rule_row in rules:
            if not rule_row.get("enabled"):
                continue
            # Per-rule enable baseline: a rule only matches events committed
            # AFTER the moment it was enabled, so a newly enabled rule never
            # replays history that predates its enablement. Each source keeps
            # its own baseline: the two cursors are unrelated sequences.
            if trigger.source == SOURCE_WHITEBOARD:
                enable_cursor = rule_row.get("wb_enable_cursor")
            else:
                enable_cursor = rule_row.get("enable_cursor")
            if (
                enable_cursor is not None
                and trigger.feed_cursor is not None
                and int(trigger.feed_cursor) <= int(enable_cursor)
            ):
                continue
            program = rule_row["program"]
            allowed = None
            if only_workflows is not None:
                allowed = only_workflows.get(str(rule_row.get("rule_id") or ""), set())
            for workflow_index, workflow in enumerate(program.workflows):
                if allowed is not None and workflow_index not in allowed:
                    continue
                entry = workflow[0]
                entry_context = trigger.context
                batch: tuple[tuple[str, int | None], ...] = ()
                if _batch_conditions(entry) and trigger.event in (
                    EVENT_WHITEBOARD_STAGE,
                    EVENT_REWORK_EXHAUSTED,
                ):
                    if cards is None:
                        # The board could not be read: a count would be a guess,
                        # and guessing here would either storm or silently drop.
                        continue
                    project, to_stage = _stage_filters(entry)
                    if to_stage is None:
                        to_stage = str((trigger.context or {}).get("to_stage") or "") or None
                    already = _counted_cards(
                        batch_receipts,
                        rule_id=str(rule_row.get("rule_id") or ""),
                        workflow_index=workflow_index,
                        stage=to_stage,
                    )
                    already |= _counted_cards(
                        batch_reserved,
                        rule_id=str(rule_row.get("rule_id") or ""),
                        workflow_index=workflow_index,
                        stage=to_stage,
                    )
                    counted = _collect_batch(
                        project=project, to_stage=to_stage, cards=cards, already=already
                    )
                    merged = dict(trigger.context or {})
                    merged["stage_count"] = len(counted)
                    merged["batch_cards"] = _readable_batch(counted)
                    # An aggregate rule only OBSERVES the cards standing in a
                    # stage: it advances nothing, so running it cannot jump a
                    # human gate that governs who may MOVE a card there. The
                    # service keeps such a rule out of the gate's stop, and this
                    # flag is what lets its dispatch pass the same gate later.
                    merged["gate_observer"] = True
                    entry_context = merged
                    batch = tuple(
                        (str(card.get("id")), _revision_of(card)) for card in counted
                    )
                if not entry_matches(
                    entry,
                    _trigger_as_hal_event(trigger, entry_context),
                    current_instance=current_instance,
                ):
                    continue
                if trigger.event == EVENT_SYSTEM_IDLE and entry.source_agent is not None:
                    continue  # compiler guarantees this, but stay explicit
                exec_id = _next_exec_id(
                    rule_row["rule_id"], workflow_index, trigger.feed_event_id
                )
                directive = _directive_for(
                    exec_id=exec_id,
                    stage=0,
                    action=entry.action,
                    agent_trigger=trigger.agent_identity,
                    context=entry_context,
                )
                creates.append(
                    CreateIntent(
                        rule_id=str(rule_row["rule_id"]),
                        rule_revision=int(rule_row["revision"]),
                        rule_name=str(rule_row.get("name") or ""),
                        workflow_index=workflow_index,
                        exec_id=exec_id,
                        trigger_event_id=str(trigger.feed_event_id or ""),
                        trigger_agent=trigger.agent_identity,
                        trigger_kind=_trigger_kind(trigger),
                        directive=directive,
                        dedupe_key=(
                            str(rule_row["rule_id"]),
                            workflow_index,
                            str(trigger.feed_event_id or ""),
                        ),
                        context=entry_context,
                        batch=batch,
                    )
                )

    # --- Dependent matching: only correlated triggers advance a stage.
    for exec_row in execs:
        if str(exec_row.get("state")) != EXEC_ACTIVE:
            continue
        rule_program = exec_row.get("program")
        if rule_program is None:
            continue
        stage = int(exec_row["stage"])
        workflows = rule_program.workflows
        workflow_index = int(exec_row.get("workflow_index") or 0)
        if workflow_index >= len(workflows):
            continue
        workflow = workflows[workflow_index]
        if stage >= len(workflow):
            continue
        rule = workflow[stage]
        if rule.event != trigger.event:
            # Correlated failure hint: a run dispatched by this workflow died.
            if (
                trigger.event == "#turn_error"
                and rule.event == "#turn_finish"
                and _correlates_with_previous_stage(exec_row, stage, trigger, receipt_by_exec_stage)
            ):
                hints.append(
                    Hint(
                        exec_id=str(exec_row["exec_id"]),
                        detail=f"correlated run failed at stage {stage - 1}; still waiting for {rule.event}",
                    )
                )
            continue
        if trigger.event in _AGENT_EVENTS:
            if not _correlates_with_previous_stage(exec_row, stage, trigger, receipt_by_exec_stage):
                continue
            if not _dependent_source_matches(
                rule,
                trigger,
                current_instance=current_instance,
            ):
                continue
        else:
            # System events carry no per-workflow correlation evidence; an
            # unrelated deployment/reboot must never advance this workflow.
            continue
        dedupe = (str(exec_row["exec_id"]), str(trigger.feed_event_id or ""))
        if dedupe in consumed:
            continue
        directive = _directive_for(
            exec_id=str(exec_row["exec_id"]),
            stage=stage,
            action=rule.action,
            agent_trigger=exec_row.get("trigger_agent"),
            context=exec_context(exec_row),
        )
        advances.append(
            AdvanceIntent(
                exec_id=str(exec_row["exec_id"]),
                stage=stage,
                trigger_event_id=str(trigger.feed_event_id or ""),
                directive=directive,
                dedupe_key=dedupe,
            )
        )

    return creates, advances, hints


_AGENT_EVENTS = frozenset({"#turn_finish", "#turn_error"})

# Aggregate comparison operators understood by the matcher / serializer.
_COUNT_OPS = frozenset({"count_ge", "count_gt", "count_eq"})


def _trigger_as_hal_event(trigger: HalTrigger, context: Mapping[str, Any] | None = None):
    from hal.language import HALEvent

    return HALEvent(
        name=trigger.event,
        agent_identity=trigger.agent_identity,
        context=trigger.context if context is None else context,
    )


def _batch_conditions(rule) -> tuple[Any, ...]:
    """The numeric aggregate conditions of one rule (empty for all others)."""
    from hal.language import COUNT_CONDITION_KEYS, _as_conditions

    return tuple(
        condition
        for condition in _as_conditions(rule.conditions)
        if condition.key in COUNT_CONDITION_KEYS
    )


def _stage_filters(rule) -> tuple[str | None, str | None]:
    """The ``project`` / ``to_stage`` the batch is counted from, if declared."""
    from hal.language import _as_conditions

    project: str | None = None
    to_stage: str | None = None
    for condition in _as_conditions(rule.conditions):
        if condition.op != "equals":
            continue
        if condition.key == "project":
            project = condition.value
        elif condition.key == "to_stage":
            to_stage = condition.value
    return project, to_stage


def _revision_of(card: Mapping[str, Any]) -> int | None:
    try:
        return int(card.get("revision"))
    except (TypeError, ValueError):
        return None


def _counted_cards(
    batch_receipts: Sequence[Mapping[str, Any]] | None,
    *,
    rule_id: str,
    workflow_index: int,
    stage: str | None,
) -> set[str]:
    """Cards THIS rule/workflow/stage already holds: counted or still waiting.

    The ledger is read for every rule, so the scope must be applied here: one
    rule's dispatched cards never satisfy another rule's threshold, and the same
    stage reached by a different workflow is a different batch. Waiting batches
    arrive in the same shape (they are built from the active executions' frozen
    context), so one filter serves both.
    """
    counted: set[str] = set()
    for row in batch_receipts or ():
        if str(row.get("rule_id") or "") != rule_id:
            continue
        try:
            if int(row.get("workflow_index")) != int(workflow_index):
                continue
        except (TypeError, ValueError):
            continue
        if stage is not None and str(row.get("stage") or "") not in ("", stage):
            continue
        card_id = str(row.get("card_id") or "")
        if card_id:
            counted.add(card_id)
    return counted


def _collect_batch(
    *,
    project: str | None,
    to_stage: str | None,
    cards: Sequence[Mapping[str, Any]],
    already: set[str],
) -> list[Mapping[str, Any]]:
    """Cards waiting in the target stage that no earlier batch counted.

    Counting is by the card ENTERING the stage, never by its revision: an
    ordinary edit (a new ``next_step``, a new comment) raises the revision while
    the card never left the stage, and must not make it count a second time.
    The service clears a card's ledger row when the board reports it entering
    the stage again, so a genuine re-entry does count again.
    """
    batch: list[Mapping[str, Any]] = []
    for card in cards:
        card_id = str(card.get("id") or "")
        if not card_id:
            continue
        if to_stage and str(card.get("stage") or "") != to_stage:
            continue
        if project and str(card.get("project") or "") != project:
            continue
        if card_id in already:
            continue
        batch.append(card)
    batch.sort(key=lambda item: (str(item.get("updated_at") or ""), str(item.get("id"))))
    return batch


def _readable_batch(batch: Sequence[Mapping[str, Any]]) -> str:
    """One compact line per card: id, work key, PR and short HEAD."""
    lines: list[str] = []
    for card in batch:
        head = str(card.get("head_sha") or "")
        parts = [
            str(card.get("id") or ""),
            str(card.get("work_key") or ""),
            str(card.get("pr_url") or ""),
            head[:12],
        ]
        lines.append(" | ".join(part for part in parts if part))
    return "; ".join(lines)


def _trigger_kind(trigger: HalTrigger) -> str:
    if trigger.event == EVENT_SYSTEM_IDLE:
        return "system_idle"
    return trigger.feed_kind or "feed"


def _next_exec_id(rule_id: str, workflow_index: int, feed_event_id: str | None) -> str:
    """Deterministic, collision-free exec identity for one (rule, workflow, event)."""
    import hashlib

    material = f"{rule_id}|{workflow_index}|{feed_event_id or ''}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
    return f"hx{digest}"


def exec_context(exec_row: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The card context frozen on an execution, if any."""
    context = exec_row.get("context")
    if isinstance(context, Mapping):
        return context
    blob = exec_row.get("context_blob")
    if isinstance(blob, str) and blob:
        try:
            loaded = json.loads(blob)
        except (ValueError, TypeError):
            return None
        if isinstance(loaded, dict):
            return loaded
    return None


def _directive_for(
    *,
    exec_id: str,
    stage: int,
    action,
    agent_trigger: str | None,
    context: Mapping[str, Any] | None = None,
) -> DispatchDirective:
    payload = action.value
    target = action.target
    unbound_reason = None
    unbound_role = None
    role_target = None
    if action.kind == "prompt":
        # A role target is data, not a guess: no card value means this stage
        # cannot be routed, and the receipt says so instead of mailing a random
        # Agent.
        if target is not None and target.startswith("@{"):
            # The compiler only accepts @{role} with a known role name, so the
            # name is read from the target as written.
            role_target = target[2:-1] or None
            resolved = resolve_role_target(action, context=context)
            if not resolved:
                unbound_role = role_target
                unbound_reason = (
                    f"prompt target {target} has no value on card "
                    f"{(context or {}).get('card_id') or 'unknown'}"
                )
            target = resolved or target
        try:
            payload = resolve_prompt(action, agent_trigger=agent_trigger, context=context)
        except ValueError as exc:
            payload = action.value
            unbound_reason = unbound_reason or str(exc)
    return DispatchDirective(
        exec_id=exec_id,
        stage=stage,
        kind=action.kind,
        target=target,
        payload=payload,
        idempotency_key=f"hal:{exec_id}:{stage}",
        unbound_reason=unbound_reason,
        unbound_role=unbound_role,
        role_target=role_target,
        idle_members=tuple(getattr(action, "idle_members", ()) or ()),
    )


def directive_for_exec_stage(exec_row: Mapping[str, Any]) -> DispatchDirective | None:
    """Reconstruct the dispatch directive for an execution's current stage.

    Used for crash recovery when the receipt for the current stage was never
    written. Deterministic: the same exec_id + stage always yields the same
    idempotency key and resolved payload, so a reconstructed dispatch never
    double-executes a side effect that was already recorded.
    """
    program = exec_row.get("program")
    if program is None:
        program_blob = exec_row.get("program_blob")
        if program_blob:
            try:
                program = program_from_json(json.loads(program_blob))
            except (ValueError, KeyError, TypeError):
                program = None
    if program is None:
        return None
    workflow_index = int(exec_row.get("workflow_index") or 0)
    stage = int(exec_row.get("stage"))
    if workflow_index >= len(program.workflows):
        return None
    workflow = program.workflows[workflow_index]
    if stage >= len(workflow):
        return None
    return _directive_for(
        exec_id=str(exec_row["exec_id"]),
        stage=stage,
        action=workflow[stage].action,
        agent_trigger=exec_row.get("trigger_agent"),
        context=exec_context(exec_row),
    )


def _correlates_with_previous_stage(
    exec_row: Mapping[str, Any],
    stage: int,
    trigger: HalTrigger,
    receipts: dict[tuple[str, int], Mapping[str, Any]],
) -> bool:
    """A dependent stage only advances when its run matches the previous dispatch."""
    if stage < 1:
        return False
    prior = receipts.get((str(exec_row["exec_id"]), stage - 1))
    if prior is None:
        return False
    if not trigger.run_idempotency_key or trigger.run_idempotency_key != prior.get("idempotency_key"):
        return False
    target = str(prior.get("target") or "").lower()
    if target.startswith("@") and "@" in target[1:]:
        return target == str(trigger.agent_identity or "").lower()
    return True


def _dependent_source_matches(
    rule,
    trigger: HalTrigger,
    *,
    current_instance: str | None = None,
) -> bool:
    """A dependent stage's declared source Agent must match the correlated run.

    A declared source uses the same matching rules as an entry stage.
    The caller independently verifies the previous stage's correlation key.
    """
    return source_matches(
        rule.source_agent,
        trigger.agent_identity,
        current_instance=current_instance,
    )


@dataclass(frozen=True)
class HaltIntent:
    """Stop an execution because the board says the work must not continue."""

    exec_id: str
    card_id: str
    reason: str


def whiteboard_halt_reason(trigger: HalTrigger) -> str | None:
    """Why this transition must not start or continue automation, or None.

    The board is the authority: a fused card, a halted-category stage, an
    exhausted round budget or a human-gated stage all stop the chain. Nothing
    here invents a stage name; the values come from the event document.
    """
    if trigger.source != SOURCE_WHITEBOARD:
        return None
    context = trigger.context or {}
    if bool(context.get("fused")):
        return str(context.get("reason") or "whiteboard circuit breaker fired")
    category = str(context.get("category") or "")
    if category == "halted":
        return f"transition into halted stage {context.get('to_stage')}"
    if bool(context.get("human_gate")):
        return f"stage {context.get('to_stage')} requires a human decision"
    # The round budget is deliberately NOT re-derived from round/max_rounds here:
    # the board already fuses (``fused``) only when a rework move would exceed
    # the budget, and a plain forward move at the boundary is legal. Counting
    # rounds locally would block that legal move. The service applies the budget
    # to rework destinations from the board's own stage table instead.
    return None


def rework_round_trips_spent(round_no: Any, baseline: Any) -> int | None:
    """How many COMPLETE rework round trips this batch has already spent.

    The board's ``round`` starts at 1 and rises by one every time a card enters
    a stage the definition marks ``counts_round``. So ``round == 1`` means "no
    rework yet", ``round == 2`` means "one complete round trip is behind us".
    A budget of N therefore buys round 2..N+1, and only the transition that
    would land on ``round == N+2`` is over budget.

    ``baseline`` is the round this batch started at. HAL keeps its own baseline
    per card so a trusted human intervention can open a NEW batch without
    touching the board's historical ``round`` (which stays the audit record).
    Without a stored baseline the card's own start (1) applies, so history
    still counts: a card already at round 9 with a budget of 3 is over budget
    before HAL ever dispatches anything.
    """
    # ``bool`` is an ``int``; a JSON true/false is never a round number.
    if isinstance(round_no, bool) or isinstance(baseline, bool):
        return None
    if not isinstance(round_no, int):
        return None
    start = baseline if isinstance(baseline, int) else 1
    return round_no - start


def rework_budget_exhausted(
    round_no: Any, max_rounds: Any, baseline: Any = None
) -> bool:
    """True when the whole budget is spent: the NEXT round trip is refused.

    ``spent == max_rounds`` already means "the fuse is closed", because the
    next return would be trip N+1. This is the predicate a human intervention
    is judged by (a stopped card is the one worth reopening), while
    ``rework_budget_reason`` judges an ALREADY SPENT transition and therefore
    refuses only at ``spent > max_rounds``.
    """
    if isinstance(max_rounds, bool) or not isinstance(max_rounds, int):
        return False
    if max_rounds <= 0:
        return False  # a non-positive budget means "no cap", never "closed"
    spent = rework_round_trips_spent(round_no, baseline)
    if spent is None:
        return False
    return spent >= max_rounds


def rework_budget_reason(
    stage: str,
    entry: Mapping[str, Any] | None,
    round_no: Any,
    max_rounds: Any,
    baseline: Any = None,
) -> str | None:
    """The board's rework budget for ONE stage/round/max triple, or None.

    ONE judgement for every path that must decide "may this card continue":
    the transition-event guard, the pre-dispatch card check and the resync
    after a pruned event window all call this. Only a stage the board's own
    table marks ``counts_round`` spends a rework round, so a forward move at
    the budget boundary still dispatches; an exhausted rework stage stops the
    chain from whichever path notices it first.

    ``max_rounds = N`` buys N COMPLETE round trips: the first N ``changes
    requested -> rework -> resubmit`` cycles all dispatch, and only the
    (N+1)-th return is refused. Counting raw ``round`` against the budget is
    the off-by-one this replaced (with ``round`` starting at 1, ``round >=
    max_rounds`` threw away the last two trips).
    """
    if not entry or not entry.get("counts_round"):
        return None
    if isinstance(max_rounds, bool) or not isinstance(max_rounds, int):
        return None
    if max_rounds <= 0:
        return None  # a non-positive budget means "no cap", never "closed"
    spent = rework_round_trips_spent(round_no, baseline)
    if spent is None or spent <= max_rounds:
        return None
    return (
        f"rework stage {stage} spent {spent} complete round trip(s) of "
        f"max_rounds {max_rounds} at round {round_no}; "
        "refusing another rework cycle"
    )


def whiteboard_stop_is_exceptional(trigger: HalTrigger) -> bool:
    """True when the board itself took a protective action.

    A fused card, a halted-category move or an exhausted round budget is an
    exception the humans must hear about even if no rule was going to fire. A
    plain human-gated move is ordinary workflow traffic, not an automation stop.
    """
    if trigger.source != SOURCE_WHITEBOARD:
        return False
    context = trigger.context or {}
    return bool(context.get("fused")) or str(context.get("category") or "") == "halted"


def entry_rules_match(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    *,
    current_instance: str | None = None,
) -> bool:
    """Would any enabled rule have started from this trigger?

    Used to decide whether a stop is worth reporting: a human-gated transition
    nobody was going to automate is not an automation stop.
    """
    event = _trigger_as_hal_event(trigger)
    for rule_row in rules:
        if not rule_row.get("enabled"):
            continue
        program = rule_row.get("program")
        if program is None:
            continue
        for workflow in program.workflows:
            if not workflow:
                continue
            entry = workflow[0]
            if entry.event != trigger.event:
                continue
            if entry_matches(entry, event, current_instance=current_instance):
                return True
    return False


def escalation_rules_for(rules: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The rules that hold at least one ``#rework_exhausted`` workflow.

    Kept separate so the service can decide "an automatic takeover is
    configured" before it touches any state, and so the same rule set is then
    used for the dispatch plan.
    """
    selected: list[Mapping[str, Any]] = []
    for rule_row in rules:
        program = rule_row.get("program")
        if program is None:
            continue
        if any(workflow and workflow[0].event == EVENT_REWORK_EXHAUSTED for workflow in program.workflows):
            selected.append(rule_row)
    return selected


def escalation_creates(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    *,
    current_instance: str | None = None,
    cards: Sequence[Mapping[str, Any]] | None = None,
    batch_receipts: Sequence[Mapping[str, Any]] | None = None,
    batch_reserved: Sequence[Mapping[str, Any]] | None = None,
) -> list[CreateIntent]:
    """The takeover workflows that would REALLY start from this exhausted card.

    This is not a second, weaker matcher: it runs the very same
    :func:`plan_for_trigger` the dispatcher runs, with the same aggregated
    context (``stage_count`` included) and the same batch ledger. That is the
    only way a pre-check and the dispatch can never disagree about a condition
    — a rule the planner would refuse can no longer look "matching" here, and a
    ``stage_count`` takeover can no longer be planned but never dispatched.

    The result is ordered by rule load order and then workflow index, so the
    caller that dispatches the FIRST intent picks the same takeover every time,
    and one card never receives two competing rescues.
    """
    creates, _advances, _hints = plan_for_trigger(
        trigger,
        rules,
        (),
        (),
        set(),
        current_instance=current_instance,
        cards=cards,
        batch_receipts=batch_receipts,
        batch_reserved=batch_reserved,
    )
    return creates


def escalation_workflows_match(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    *,
    current_instance: str | None = None,
    cards: Sequence[Mapping[str, Any]] | None = None,
    batch_receipts: Sequence[Mapping[str, Any]] | None = None,
    batch_reserved: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    """Would an enabled takeover workflow start from this exhausted card?"""
    return bool(
        escalation_creates(
            trigger,
            rules,
            current_instance=current_instance,
            cards=cards,
            batch_receipts=batch_receipts,
            batch_reserved=batch_reserved,
        )
    )


def entry_rule_observers(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    *,
    current_instance: str | None = None,
) -> tuple[bool, bool]:
    """``(observer_matched, other_matched)`` for this trigger's entry rules.

    An observer rule carries an aggregate (``stage_count``) condition: it counts
    cards the board already holds and advances none of them. Such a rule cannot
    jump a human gate, so the gate must not stop it — otherwise "after N cards
    were merged, run the batch tests" can never fire on a gated ``merged`` stage.
    Every other rule keeps the gate's full stop.
    """
    from hal.language import COUNT_CONDITION_KEYS, _as_conditions

    observers = observer_rules_for(trigger, rules, current_instance=current_instance)
    observer_ids = {id(rule) for rule in observers}
    other = False
    event = _trigger_as_hal_event(trigger)
    for rule_row in rules:
        if not rule_row.get("enabled") or id(rule_row) in observer_ids:
            continue
        program = rule_row.get("program")
        if program is None:
            continue
        for workflow in program.workflows:
            if not workflow:
                continue
            entry = workflow[0]
            if entry.event != trigger.event:
                continue
            if entry_matches(entry, event, current_instance=current_instance):
                other = True
    return bool(observers), other


def observer_workflows_for(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    *,
    current_instance: str | None = None,
) -> dict[str, set[int]]:
    """The aggregate WORKFLOWS this trigger matches, judged WITHOUT their count.

    An observer counts cards the board already holds, so the gate cannot stop it
    — but neither can a same-stage ordinary rule sharing the event suppress it.
    The unit of that exemption is the WORKFLOW, not the rule: one script may hold
    both an advancing workflow and a counting one, and only the counting one may
    pass the gate. Returning ``{rule_id: {workflow_index, ...}}`` lets the
    service hand exactly those workflows to the planner while the advancing
    workflow in the same script keeps the gate's full stop.
    """
    from hal.language import COUNT_CONDITION_KEYS, _as_conditions

    event = _trigger_as_hal_event(trigger)
    observers: dict[str, set[int]] = {}
    for rule_row in rules:
        if not rule_row.get("enabled"):
            continue
        program = rule_row.get("program")
        if program is None:
            continue
        for index, workflow in enumerate(program.workflows):
            if not workflow:
                continue
            entry = workflow[0]
            if entry.event != trigger.event:
                continue
            if not _batch_conditions(entry):
                continue  # only a counting workflow observes; others still move
            # The aggregate is computed by the planner, from the board's own
            # cards, so it cannot be evaluated here. Judge the workflow by every
            # OTHER condition: an observer is "this entry, minus its count".
            probe = dataclass_replace(
                entry,
                conditions=tuple(
                    condition
                    for condition in _as_conditions(entry.conditions)
                    if condition.key not in COUNT_CONDITION_KEYS
                ),
            )
            if entry_matches(probe, event, current_instance=current_instance):
                observers.setdefault(str(rule_row.get("rule_id") or ""), set()).add(index)
    return observers


def observer_rules_for(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    *,
    current_instance: str | None = None,
) -> list[Mapping[str, Any]]:
    """The rules carrying at least one observing workflow, in declared order."""
    workflows = observer_workflows_for(
        trigger, rules, current_instance=current_instance
    )
    return [
        rule_row
        for rule_row in rules
        if str(rule_row.get("rule_id") or "") in workflows
    ]


def advancing_workflows_match(
    trigger: HalTrigger,
    rules: Sequence[Mapping[str, Any]],
    observer_workflows: Mapping[str, set[int]],
    *,
    current_instance: str | None = None,
) -> bool:
    """Would any enabled NON-observing workflow start from this trigger?

    A mixed script can hold an advancing workflow beside a counting one. The
    counting workflow passes the gate; the advancing workflow in the same script
    still does not, so it is what decides whether the gate has something to stop.
    """
    event = _trigger_as_hal_event(trigger)
    for rule_row in rules:
        if not rule_row.get("enabled"):
            continue
        program = rule_row.get("program")
        if program is None:
            continue
        observing = observer_workflows.get(str(rule_row.get("rule_id") or ""), set())
        for index, workflow in enumerate(program.workflows):
            if not workflow or index in observing:
                continue
            entry = workflow[0]
            if entry.event != trigger.event:
                continue
            if entry_matches(entry, event, current_instance=current_instance):
                return True
    return False


def halted_execs_for(
    trigger: HalTrigger,
    execs: Sequence[Mapping[str, Any]],
    *,
    reason: str | None = None,
) -> list[HaltIntent]:
    """Active executions on the halted card that must be settled now.

    ``reason`` exists because the stop is not always visible in the event
    document: an exhausted rework budget and an unreadable stage table are
    decided from the board's stage table by the service. Passing the resolved
    reason here keeps ONE halt judgement — the service's — instead of letting
    this helper silently drop stops it cannot re-derive.
    """
    if reason is None:
        reason = whiteboard_halt_reason(trigger)
    if not reason:
        return []
    card_id = str((trigger.context or {}).get("card_id") or "")
    if not card_id:
        return []
    halts: list[HaltIntent] = []
    for exec_row in execs:
        if str(exec_row.get("state")) != EXEC_ACTIVE:
            continue
        context = exec_context(exec_row) or {}
        if str(context.get("card_id") or "") != card_id:
            continue
        halts.append(
            HaltIntent(exec_id=str(exec_row["exec_id"]), card_id=card_id, reason=reason)
        )
    return halts


def stage_after_dispatch(stage: int, workflow_length: int) -> tuple[int, str]:
    """Advance stage, or complete the workflow."""
    next_stage = stage + 1
    if next_stage >= workflow_length:
        return next_stage, EXEC_COMPLETED
    return next_stage, EXEC_ACTIVE


def unavailable_wait_detail(event_name: str) -> str | None:
    available, reason = event_availability(event_name)
    if available:
        return None
    return f"waiting for {event_name} ({reason})"


def rule_waits_for_whiteboard(program) -> bool:
    """True when any entry rule of this program starts on a board transition.

    The derived ``#rework_exhausted`` entry counts too: it is raised by HAL on a
    board transition, so the rule needs the same board endpoint and the same
    per-rule board enable baseline as a ``#whiteboard_stage`` entry.
    """
    if program is None:
        return False
    for workflow in program.workflows:
        if workflow and workflow[0].event in (EVENT_WHITEBOARD_STAGE, EVENT_REWORK_EXHAUSTED):
            return True
    return False


def condition_summary(condition) -> dict[str, Any]:
    """One condition for the validate response; ``in`` keeps its members."""
    return {
        "key": condition.key,
        "op": condition.op,
        "value": condition.value,
        "team": condition.team,
        "members": list(condition.members),
    }


def condition_to_json(condition) -> list[Any]:
    """Frozen shape: ``key="value"`` keeps the legacy [key, value] pair."""
    if condition.op == "equals":
        return [condition.key, condition.value]
    if condition.op in _COUNT_OPS:
        # Numeric threshold kept explicitly: a frozen execution must not lose
        # the aggregate it was created with.
        return [condition.key, condition.op, "", [], condition.value]
    return [condition.key, condition.op, condition.team or "", list(condition.members)]


def condition_from_json(item) -> Any:
    from hal.language import HALCondition

    if isinstance(item, (list, tuple)) and len(item) == 2:
        return HALCondition(key=str(item[0]), op="equals", value=str(item[1]))
    value = str(item[4]) if len(item) > 4 and item[4] is not None else ""
    return HALCondition(
        key=str(item[0]),
        op=str(item[1]),
        value=value,
        team=str(item[2]) or None,
        members=tuple(str(member) for member in item[3]) if len(item) > 3 else (),
    )


def program_to_json(program) -> list[Any]:
    """Freeze a compiled program so an execution keeps its creating revision."""
    return [
        [
            {
                "source_agent": rule.source_agent,
                "event": rule.event,
                "action_kind": rule.action.kind,
                "action_target": rule.action.target,
                "action_value": rule.action.value,
                "action_idle_team": getattr(rule.action, "idle_team", None),
                "action_idle_members": list(getattr(rule.action, "idle_members", ()) or ()),
                "terminator": rule.terminator,
                "line": rule.line,
                "conditions": [condition_to_json(item) for item in rule.conditions],
            }
            for rule in workflow
        ]
        for workflow in program.workflows
    ]


def program_from_json(blob: Any):
    """Rebuild the frozen program of one workflow execution."""
    from hal.language import HALAction, HALProgram, HALRule

    workflows = []
    for workflow in blob:
        rules = [
            HALRule(
                source_agent=item["source_agent"],
                event=item["event"],
                action=HALAction(
                    kind=item["action_kind"],
                    target=item["action_target"],
                    value=item["action_value"],
                    idle_team=item.get("action_idle_team"),
                    idle_members=tuple(item.get("action_idle_members") or ()),
                ),
                terminator=item["terminator"],
                line=int(item["line"]),
                conditions=tuple(
                    condition_from_json(entry)
                    for entry in item.get("conditions") or ()
                ),
            )
            for item in workflow
        ]
        workflows.append(tuple(rules))
    return HALProgram(tuple(workflows))
# HASHI-Fingerprint: hfp_5b372bf9a11a4b429bb29caf7ea11771
