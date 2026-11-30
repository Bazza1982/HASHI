"""HAL Phase 3b: ``stage_count>=N`` batch aggregation and ``@idle(@@team)``.

Real compiler, real planner and the real SQLite ledger. No network and no
runtime loop, so every guarantee here is deterministic:

* the aggregate threshold is a positive integer, never a string compare;
* 1→2→3 cards do not fire, the 4th fires exactly once with the real count and
  card list, 5/6/7 stay silent, the 8th opens a second batch;
* the ledger is written per (rule, workflow, stage, card) and a new card
  revision counts again;
* ``@idle(@@team)`` keeps team order, skips a busy member, and returns nothing
  (queue) instead of routing outside the pool.
"""
from __future__ import annotations

import types

import pytest

from hal import HALSyntaxError, compile_hal
from hal.dispatch import RecordingDispatchAdapter
from hal.event_source import EVENT_WHITEBOARD_STAGE, SOURCE_WHITEBOARD, HalTrigger
from hal.runtime import plan_for_trigger
from hal.service import HalService
from hal.store import HalStore

BATCH = """define @@qa_pool = [@ajiao@HASHI4, @mimi@HASHI4].
if #whiteboard_stage where [project="Hashi", to_stage="merged", stage_count>=4] then @idle(@@qa_pool) $prompt "batch {stage_count} cards: {batch_cards}".
"""


def card(card_id: str, *, stage: str = "merged", project: str = "Hashi", revision: int = 1) -> dict:
    return {
        "id": card_id,
        "stage": stage,
        "project": project,
        "revision": revision,
        "work_key": f"wk/{card_id}",
        "pr_url": f"https://github.com/x/y/pull/{card_id}",
        "head_sha": f"{card_id}abcdef123456",
        "updated_at": f"2026-11-29T00:00:00Z#{card_id}",
    }


def stage_trigger(card_id: str = "c4", *, seq: int = 4, to_stage: str = "merged") -> HalTrigger:
    return HalTrigger(
        event=EVENT_WHITEBOARD_STAGE,
        agent_identity=None,
        feed_event_id=f"ev{seq}",
        feed_kind="whiteboard",
        run_idempotency_key=None,
        automation_origin=False,
        feed_cursor=seq,
        source=SOURCE_WHITEBOARD,
        context={
            "card_id": card_id,
            "project": "Hashi",
            "from_stage": "approved",
            "to_stage": to_stage,
            "revision": 1,
        },
    )


def rule_row(script: str = BATCH) -> dict:
    return {
        "rule_id": "rule-batch",
        "revision": 3,
        "name": "batch",
        "enabled": True,
        "program": compile_hal(script),
        "enable_cursor": None,
        "wb_enable_cursor": None,
    }


def plan(trigger, cards, receipts=(), rules=None, reserved=()):
    return plan_for_trigger(
        trigger,
        rules if rules is not None else [rule_row()],
        [],
        [],
        set(),
        cards=cards,
        batch_receipts=list(receipts),
        batch_reserved=list(reserved),
    )


def ledger_row(card_id: str, stage: str = "merged", *, rule_id: str = "rule-batch",
               workflow_index: int = 0, revision: int = 1) -> dict:
    """One stored batch receipt, exactly as the ledger returns it."""
    return {
        "rule_id": rule_id,
        "workflow_index": workflow_index,
        "card_id": card_id,
        "revision": revision,
        "stage": stage,
    }


# --- compile-time contract ---------------------------------------------------


def test_stage_count_operators_compile():
    for operator, expected in ((">=", "count_ge"), ("==", "count_eq"), (">", "count_gt")):
        program = compile_hal(
            'if #whiteboard_stage where [stage_count' + operator + '4] then @kqs $prompt "x".'
        )
        condition = program.workflows[0][0].conditions[0]
        assert (condition.key, condition.op, condition.value) == ("stage_count", expected, "4")


@pytest.mark.parametrize(
    "clause",
    [
        "stage_count>=0",       # threshold must be positive
        'stage_count="4"',      # string compare is refused, not silently false
        "stage_count in @@qa",  # team membership is not a count
        "stage_count=4",        # bare assignment is not a comparison
        "stage_count>=x",
    ],
)
def test_invalid_stage_count_forms_are_rejected(clause):
    with pytest.raises(HALSyntaxError):
        compile_hal(f'if #whiteboard_stage where [{clause}] then @kqs $prompt "x".')


def test_idle_target_requires_a_declared_team():
    with pytest.raises(HALSyntaxError) as excinfo:
        compile_hal('if #whiteboard_stage then @idle(@@ghost) $prompt "x".')
    assert "@@ghost" in str(excinfo.value)


def test_inline_idle_pool_compiles_and_freezes_its_members():
    """``@idle([@a, @b@HASHI4])`` is the card's original inline form."""
    program = compile_hal(
        'if #whiteboard_stage where [to_stage="merged", stage_count>=4] '
        'then @idle([@qa, @b@HASHI4]) $prompt "inline {stage_count}".'
    )
    action = program.workflows[0][0].action
    assert action.target == "@idle([@qa, @b@HASHI4])"
    assert action.idle_team is None
    assert action.idle_members == ("@qa", "@b@HASHI4")


@pytest.mark.parametrize("inner", ["", "@qa,", "qa", "@qa, qa b"])
def test_inline_idle_pool_rejects_invalid_members(inner):
    """The inline form shares the team form's member validation, not its own."""
    with pytest.raises(HALSyntaxError):
        compile_hal(
            'if #whiteboard_stage then @idle([' + inner + ']) $prompt "x".'
        )


def test_idle_target_freezes_team_members():
    program = compile_hal(BATCH)
    action = program.workflows[0][0].action
    assert action.target == "@idle(@@qa_pool)"
    assert action.idle_team == "@@qa_pool"
    assert action.idle_members == ("@ajiao@HASHI4", "@mimi@HASHI4")


# --- aggregation -------------------------------------------------------------


def test_third_card_does_not_fire_and_fourth_fires_once():
    cards = [card("c1"), card("c2"), card("c3")]
    creates, advances, _ = plan(stage_trigger("c3", seq=3), cards)
    assert creates == [] and advances == []

    cards.append(card("c4"))
    creates, _, _ = plan(stage_trigger("c4"), cards)
    assert len(creates) == 1
    intent = creates[0]
    assert intent.directive.payload.startswith("batch 4 cards:")
    assert all(cid in intent.directive.payload for cid in ("c1", "c2", "c3", "c4"))
    assert intent.directive.idle_members == ("@ajiao@HASHI4", "@mimi@HASHI4")
    assert dict(intent.batch) == {"c1": 1, "c2": 1, "c3": 1, "c4": 1}
    assert intent.context["stage_count"] == 4


def test_recorded_batch_stops_the_storm_and_the_eighth_card_opens_a_new_one():
    receipts = [ledger_row(cid) for cid in ("c1", "c2", "c3", "c4")]
    cards = [card(f"c{i}") for i in range(1, 8)]  # 4 counted + c5..c7 pending
    creates, _, _ = plan(stage_trigger("c7", seq=7), cards, receipts)
    assert creates == []  # three un-counted cards are below the threshold

    cards.append(card("c8"))
    creates, _, _ = plan(stage_trigger("c8", seq=8), cards, receipts)
    assert len(creates) == 1
    payload = creates[0].directive.payload
    assert "batch 4 cards:" in payload
    assert "c8" in payload and "c1 " not in payload.replace("c1 ", "", 0)


def test_only_the_target_stage_and_project_are_counted():
    cards = [
        card("c1"),
        card("c2", stage="in_review"),
        card("c3", project="Workbench"),
        card("c4"),
    ]
    creates, _, _ = plan(stage_trigger("c4"), cards)
    assert creates == []  # only c1 and c4 are in Hashi/merged

    cards.append(card("c5"))
    creates, _, _ = plan(stage_trigger("c5", seq=5), cards)
    assert creates == []  # c1, c4, c5 = 3 in scope, still below 4

    cards.append(card("c6"))
    creates, _, _ = plan(stage_trigger("c6", seq=6), cards)
    assert len(creates) == 1
    assert creates[0].context["stage_count"] == 4
    assert "c2" not in creates[0].directive.payload
    assert "c3" not in creates[0].directive.payload


def test_an_ordinary_edit_does_not_recount_a_dispatched_card():
    """Changing the next step raises the revision but never leaves the stage."""
    receipts = [ledger_row("c1")]
    cards = [card("c1", revision=2), card("c2"), card("c3"), card("c4")]
    creates, _, _ = plan(stage_trigger("c4"), cards, receipts)
    # c1 was already counted; only c2/c3/c4 are new, so the threshold is unmet.
    assert creates == []


def test_a_card_re_entering_the_stage_counts_again():
    """A real re-entry clears the ledger row, so the card counts a second time."""
    card_row = card("c1", revision=9)
    # The service clears the row when the board reports the card entering the
    # stage again, which is the only event that proves a re-entry.
    receipts = [ledger_row("c1", revision=1)]
    creates, _, _ = plan(stage_trigger("c4"), [card_row, card("c2"), card("c3"), card("c4")],
                         receipts)
    assert creates == []
    creates, _, _ = plan(stage_trigger("c4"), [card_row, card("c2"), card("c3"), card("c4")], [])
    assert len(creates) == 1
    assert dict(creates[0].batch)["c1"] == 9


def test_one_rule_s_batch_never_suppresses_another_rule_s_batch():
    """The ledger is scoped per rule/workflow/stage, not per card.

    Rule A having dispatched all four cards says nothing about rule B: B must
    still see its own four un-counted cards and fire. Reading the ledger without
    the rule scope made B believe it had already dispatched them.
    """
    rule_a = rule_row()
    rule_b = {**rule_row(), "rule_id": "rule-other", "name": "other"}
    cards = [card(f"c{i}") for i in range(1, 5)]
    receipts = [ledger_row(cid, rule_id="rule-batch") for cid in ("c1", "c2", "c3", "c4")]

    creates, _, _ = plan(stage_trigger("c4"), cards, receipts, rules=[rule_a])
    assert creates == []  # rule A really had dispatched them

    creates, _, _ = plan(stage_trigger("c4"), cards, receipts, rules=[rule_b])
    assert len(creates) == 1  # rule B's own batch is untouched by A's ledger
    assert creates[0].rule_id == "rule-other"
    assert creates[0].context["stage_count"] == 4


def test_the_same_stage_in_another_workflow_is_a_different_batch():
    script = """if #whiteboard_stage where [project="Hashi", to_stage="merged", stage_count>=4] then @kqs $prompt "A {stage_count}".
if #whiteboard_stage where [project="Hashi", to_stage="merged", stage_count>=4] then @mimi $prompt "B {stage_count}".
"""
    program = compile_hal(script)
    rule = {**rule_row(), "program": program}
    cards = [card(f"c{i}") for i in range(1, 5)]
    receipts = [ledger_row(cid, workflow_index=0) for cid in ("c1", "c2", "c3", "c4")]
    creates, _, _ = plan(stage_trigger("c4"), cards, receipts, rules=[rule])
    assert [intent.workflow_index for intent in creates] == [1]


def test_unreadable_board_never_guesses_a_batch():
    creates, _, _ = plan(stage_trigger(), None)
    assert creates == []


def test_a_waiting_batch_reserves_its_cards_from_a_new_batch():
    """A queued batch has no ledger rows yet; its cards still must not re-count.

    Without the reservation the fifth card sees five un-counted cards and opens
    a second, overlapping batch while the first is still waiting.
    """
    cards = [card(f"c{i}") for i in range(1, 6)]
    reserved = [ledger_row(cid) for cid in ("c1", "c2", "c3", "c4")]

    creates, _, _ = plan(stage_trigger("c5", seq=5), cards, reserved=reserved)
    assert creates == []  # c1..c4 are held by the waiting batch, leaving one

    # Once the waiting batch is accepted it becomes a ledger row; the held set
    # simply moves from reservation to ledger and the threshold is still unmet.
    creates, _, _ = plan(stage_trigger("c5", seq=5), cards, receipts=reserved)
    assert creates == []


# --- batch ledger ------------------------------------------------------------


def test_ledger_records_per_card_and_stage(tmp_path):
    store = HalStore(tmp_path / "hal.sqlite")
    try:
        written = store.record_batch(
            owner_id="lan-shared",
            rule_id="rule-batch",
            workflow_index=0,
            stage="merged",
            batch_id="hx1",
            cards=[("c1", 1), ("c2", 1)],
        )
        assert written == 2
        rows = store.list_batch_receipts("lan-shared", "rule-batch", 0)
        assert {row["card_id"] for row in rows} == {"c1", "c2"}
        assert {row["stage"] for row in rows} == {"merged"}

        # A new revision updates the same row instead of adding a second one.
        store.record_batch(
            owner_id="lan-shared",
            rule_id="rule-batch",
            workflow_index=0,
            stage="merged",
            batch_id="hx2",
            cards=[("c1", 2)],
        )
        rows = store.list_batch_receipts("lan-shared", "rule-batch", 0)
        assert len(rows) == 2
        assert {row["card_id"]: row["revision"] for row in rows}["c1"] == 2
        assert store.list_batch_receipts("lan-shared", "rule-batch", 0, "other") == []
    finally:
        store.close()


# --- idle pool routing -------------------------------------------------------


def test_idle_pool_keeps_team_order_and_skips_busy_members():
    pool = ("@ajiao@HASHI4", "@mimi@HASHI4", "@kqs@HASHI4")
    assert RecordingDispatchAdapter().pick_idle_member(pool) == "@ajiao@HASHI4"
    assert (
        RecordingDispatchAdapter(idle={"mimi", "kqs"}).pick_idle_member(pool)
        == "@mimi@HASHI4"
    )
    assert RecordingDispatchAdapter(idle=set()).pick_idle_member(pool) is None


def _service(dispatch, instance: str = "HASHI4"):
    stub = types.SimpleNamespace(
        dispatch=dispatch,
        session_store=types.SimpleNamespace(instance_id=instance),
    )
    stub._current_instance_id = HalService._current_instance_id.__get__(stub)
    stub._resolve_idle_target = HalService._resolve_idle_target.__get__(stub)
    return stub


def test_idle_resolution_ignores_unobservable_remote_members():
    svc = _service(RecordingDispatchAdapter(idle={"mimi"}))
    assert svc._resolve_idle_target(("@ajiao@HASHI4", "@mimi@HASHI4")) == "@mimi"
    # A pool made only of other instances cannot be observed: queue, never guess.
    assert svc._resolve_idle_target(("@ajiao@HASHI5", "@mimi@HASHI5")) is None


def test_idle_resolution_queues_when_every_member_is_busy():
    svc = _service(RecordingDispatchAdapter(idle=set()))
    assert svc._resolve_idle_target(("@ajiao@HASHI4", "@mimi@HASHI4")) is None


LANES = """define @@lane1 = [@kqs@HASHI5, @zhao_ling@HASHI5].
define @@lane2 = [@may@HASHI7, @lin_yueru@HASHI7].
define @@lane3 = [@yun@HASHI8, @zelda@HASHI8].
if #whiteboard_stage where [project="Hashi", to_stage="merged", stage_count>=4] then @idle(@@lane1) $prompt "L1 {stage_count}".
if #whiteboard_stage where [project="Workbench", to_stage="merged", stage_count>=4] then @idle(@@lane2) $prompt "L2 {stage_count}".
if #whiteboard_stage where [project="Whiteboard", to_stage="merged", stage_count>=4] then @idle(@@lane3) $prompt "L3 {stage_count}".
"""


def test_three_lanes_never_cross_route():
    program = compile_hal(LANES)
    members = [workflow[0].action.idle_members for workflow in program.workflows]
    assert members[0] == ("@kqs@HASHI5", "@zhao_ling@HASHI5")
    assert members[1] == ("@may@HASHI7", "@lin_yueru@HASHI7")
    assert members[2] == ("@yun@HASHI8", "@zelda@HASHI8")

    # Every lane's pool is disjoint: no member can ever be picked by two lanes.
    for left in range(3):
        for right in range(left + 1, 3):
            assert set(members[left]).isdisjoint(members[right])

    # Routing a Hashi batch on the HASHI5 lane resolves only lane 1 members.
    svc = _service(RecordingDispatchAdapter(idle={"zhao_ling"}), instance="HASHI5")
    targets = set()
    for pool in members:
        chosen = svc._resolve_idle_target(pool)
        if chosen:
            targets.add(chosen)
    assert targets == {"@zhao_ling"}

# HASHI-Fingerprint: hfp_7b140f2caae94b299133f3d08ca92054
