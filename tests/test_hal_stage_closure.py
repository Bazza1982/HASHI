"""HAL stage closure: the ``claimed`` start-work rule, the unroutable notice
and the honest ``initiated`` limitation.

The board is faked; everything else is real (compiler, planner, SQLite store,
idempotency keys, the runtime pass). Each test pins one line of the card:

1. A card moving to ``claimed`` reaches its implementer with a start-work
   prompt, and a re-delivered transition dispatches exactly once.
2. A rule whose target comes from an EMPTY card role is not dropped silently:
   it leaves a durable ``unroutable`` notice and a card comment naming the field.
3. A ``to_stage="initiated"`` entry is diagnosed honestly: creating a card is
   not a stage transition, so that rule only fires on a move BACK into the
   stage. Measured on the live board: 614 transitions, none produced by a card
   creation.
"""
from __future__ import annotations

from hal.runtime import validate_script

from tests.test_hal_whiteboard import (
    CARD,
    OWNER,
    REVIEW_RULE,
    FakeBoard,
    enable,
    make_rule,
    make_service,
    run,
)

# The rule the card asks for, verbatim in shape: the card's own implementer is
# the target, and the prompt tells that Agent what to do next.
CLAIMED_RULE = (
    'if #whiteboard_stage where [to_stage="claimed"] then '
    '@{implementer} $prompt "开工：卡片 {card_id}（{project}）已由你认领，'
    '请立刻开始；开工后把阶段切到 working，完成后推 PR 并把 pr_url/head_sha 写回卡片、'
    '阶段切到 in_review；若无法开工则切 blocked 并写明原因。'
    '第 {round}/{max_rounds} 轮，下一步：{next_step}" .'
)

INITIATED_RULE = (
    'if #whiteboard_stage where [to_stage="initiated"] then '
    '@{implementer} $prompt "新卡 {card_id} 待认领".'
)


def test_claimed_transition_reaches_the_implementer(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CLAIMED_RULE, name="claimed")
    enable(service, rule)

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")

    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    call = adapter.prompt_calls[0]
    assert call["target_agent"] == "may"
    # The prompt is the real instruction, not a placeholder.
    assert "开工" in call["text"] and CARD in call["text"]
    assert "in_review" in call["text"]
    # A real execution row exists for the card, so the work is traceable.
    execs = service.store.list_execs(OWNER)
    assert len(execs) == 1
    # One stage, accepted once: the execution is closed, not left waiting.
    assert execs[0]["state"] == "completed"
    assert execs[0]["trigger_event_id"] == f"{CARD}:rev:3"


def test_re_delivered_claimed_transition_dispatches_once(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CLAIMED_RULE, name="claimed")
    enable(service, rule)
    board.append(card_id=CARD, revision=4, to_stage="claimed", implementer="may")

    run(service._process_owner(OWNER))
    # Rewind the board cursor: the same transition is delivered again.
    service.store.set_wb_cursor(OWNER, 0)
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    assert len(service.store.list_execs(OWNER)) == 1


def test_empty_implementer_is_reported_instead_of_silently_dropped(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CLAIMED_RULE, name="claimed")
    enable(service, rule)

    board.append(card_id=CARD, revision=5, to_stage="claimed", implementer="")

    run(service._process_owner(OWNER))

    # Nothing is mailed to a guessed Agent...
    assert adapter.prompt_calls == []
    execs = service.store.list_execs(OWNER)
    assert execs[0]["state"] == "failed"
    # ...but the gap is no longer invisible: one notice names card and field.
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    notice = notices[0]
    assert notice["kind"] == "unroutable"
    assert notice["card_id"] == CARD
    assert "implementer" in notice["detail"]
    assert CARD in notice["detail"]
    # And it is put where the work is, not only in HAL's own table.
    assert board.comment_calls == 1
    assert "HAL 无法路由" in board.comments[0][1]
    assert "implementer" in board.comments[0][1]


def test_unroutable_notice_is_reported_once_per_card_revision_and_role(tmp_path):
    board = FakeBoard()
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CLAIMED_RULE, name="claimed")
    enable(service, rule)
    board.append(card_id=CARD, revision=6, to_stage="claimed", implementer="")

    run(service._process_owner(OWNER))
    # Same transition delivered again (cursor rewind), plus a full recovery
    # pass: neither may post a second complaint.
    service.store.set_wb_cursor(OWNER, 0)
    run(service._process_owner(OWNER))
    run(service._process_owner(OWNER))

    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    assert board.comment_calls == 1


def test_missing_reviewer_is_named_as_reviewer_not_as_a_generic_failure(tmp_path):
    board = FakeBoard()
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE, name="review")
    enable(service, rule)
    board.append(card_id=CARD, revision=7, to_stage="in_review", reviewer="")

    run(service._process_owner(OWNER))

    notice = service.store.list_notices(OWNER)[0]
    assert notice["kind"] == "unroutable"
    assert "reviewer" in notice["detail"]


def test_claimed_and_review_rules_stay_independent(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))
    enable(service, make_rule(service, REVIEW_RULE, name="review"))

    board.append(card_id=CARD, revision=8, to_stage="claimed", implementer="lily")
    run(service._process_owner(OWNER))
    assert [c["target_agent"] for c in adapter.prompt_calls] == ["lily"]

    board.append(card_id=CARD, revision=9, to_stage="in_review", reviewer="may")
    run(service._process_owner(OWNER))
    # The existing review chain still fires, and the claimed rule stays quiet
    # on a stage it does not declare.
    assert [c["target_agent"] for c in adapter.prompt_calls] == ["lily", "may"]


def test_initiated_rule_fires_on_a_move_back_but_not_on_creation(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, INITIATED_RULE, name="initiated")
    enable(service, rule)

    # A newly created card: the board's projection holds it, but no transition
    # was written, so the feed has nothing to deliver.
    board.set_card(CARD, stage="initiated", revision=1, project="Hashi")
    run(service._process_owner(OWNER))
    assert adapter.prompt_calls == []

    # An existing card moved back into the stage DOES produce a transition.
    board.append(card_id=CARD, revision=2, from_stage="claimed", to_stage="initiated")
    run(service._process_owner(OWNER))
    assert len(adapter.prompt_calls) == 1
    assert adapter.prompt_calls[0]["target_agent"] == "lily"


def test_initiated_entry_is_diagnosed_instead_of_authoring_a_dead_rule():
    result = validate_script(INITIATED_RULE)

    # Still a valid script: the diagnostic informs, it does not block.
    assert result["ok"] is True
    kinds = [d["kind"] for d in result["diagnostics"]]
    assert "creation_is_not_a_transition" in kinds
    message = next(
        d["message"] for d in result["diagnostics"]
        if d["kind"] == "creation_is_not_a_transition"
    )
    assert "initiated" in message and "creation" in message


class Clock:
    """A hand-cranked clock: the notice retry interval is time, not a counter."""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_late_claimed_replay_does_not_start_work_on_an_advanced_card(tmp_path):
    """The card left ``claimed``; the replayed transition is not work to do."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    # The card moved on (same person) before HAL's pass ran.
    board.set_card(CARD, stage="working", revision=4, project="Hashi", max_rounds=3, round=1)

    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    execs = service.store.list_execs(OWNER)
    assert execs[0]["state"] == "failed"
    assert "stale" in str(execs[0]["detail"] or "")


def test_late_claimed_replay_never_reaches_the_replaced_implementer(tmp_path):
    """The card was handed to another person: the old owner is not dispatched to."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=5, to_stage="claimed", implementer="may")
    # Re-claimed by someone else while still in ``claimed``.
    board.set_card(
        CARD, stage="claimed", revision=6, project="Hashi", implementer="lily",
        round=1, max_rounds=3,
    )

    run(service._process_owner(OWNER))

    # Nothing went to the person the card no longer names...
    assert adapter.prompt_calls == []
    stale = service.store.list_execs(OWNER)[0]
    assert stale["state"] == "failed"
    assert "lily" in str(stale["detail"])

    # ...and the NEW claim dispatches to the new implementer, exactly once.
    board.append(card_id=CARD, revision=7, to_stage="claimed", implementer="lily")
    run(service._process_owner(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["lily"]


def test_busy_implementer_is_queued_then_reached_when_free(tmp_path):
    """A busy recipient queues the start-work prompt instead of stacking a turn."""
    from hal.dispatch import RecordingDispatchAdapter

    board = FakeBoard()
    adapter = RecordingDispatchAdapter(idle={"someone-else"})
    service, _adapter = make_service(tmp_path, board=board, adapter=adapter)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=8, to_stage="claimed", implementer="may")
    run(service._process_owner(OWNER))

    # Busy: held, not failed, and no receipt was burned.
    assert adapter.prompt_calls == []
    held = service.store.list_execs(OWNER)[0]
    assert held["state"] == "active"
    assert not service.store.list_receipts(held["exec_id"])

    # The Agent finishes its other turn: the same execution is dispatched once.
    adapter._idle = None
    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert service.store.list_execs(OWNER)[0]["state"] == "completed"


def test_queued_dispatch_is_rechecked_before_it_resumes(tmp_path):
    """The wait path re-reads the card too: a queued start-work cannot go stale silent."""
    from hal.dispatch import RecordingDispatchAdapter

    board = FakeBoard()
    adapter = RecordingDispatchAdapter(idle={"someone-else"})
    service, _adapter = make_service(tmp_path, board=board, adapter=adapter)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=10, to_stage="claimed", implementer="may")
    run(service._process_owner(OWNER))
    assert adapter.prompt_calls == []

    # While it waited, the card was handed to someone else and moved on.
    board.set_card(
        CARD, stage="working", revision=11, project="Hashi", implementer="lily",
        round=1, max_rounds=3,
    )
    adapter._idle = None
    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    settled = service.store.list_execs(OWNER)[0]
    assert settled["state"] == "failed"
    assert "stale" in str(settled["detail"] or "")


def test_unroutable_notice_is_redelivered_when_the_board_recovers(tmp_path):
    """The gap is recorded once and STILL reaches the card once the board is back."""
    clock = Clock()
    board = FakeBoard(comment_ok=False)
    service, adapter = make_service(tmp_path, board=board, clock=clock)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=9, to_stage="claimed", implementer="")
    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    assert str(notices[0]["delivered"] or "").startswith("not delivered")
    assert board.comments == []

    # The board answers again: the SAME notice is put on the card.
    board.set_comment_ok(True)
    clock.advance(60)
    run(service._process_owner(OWNER))

    assert len(service.store.list_notices(OWNER)) == 1
    assert len(board.comments) == 1
    assert "implementer" in board.comments[0][1]
    assert service.store.list_notices(OWNER)[0]["delivered"] == "comment posted"

    # Delivered means delivered: a later pass does not post it again.
    clock.advance(60)
    run(service._process_owner(OWNER))
    assert len(board.comments) == 1


def test_shipped_claimed_rule_example_compiles():
    """The example shipped with the docs is the one that was tested."""
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "docs" / "hal-rules" / "claimed-start-work.hal"
    script = example.read_text(encoding="utf-8")

    result = validate_script(script)

    assert result["ok"] is True, result["error"]
    assert result["diagnostics"] == []
    assert result["workflows"][0]["entry_available"] is True


def test_claimed_entry_is_not_diagnosed_as_a_dead_rule():
    result = validate_script(CLAIMED_RULE)

    assert result["ok"] is True
    assert result["diagnostics"] == []
# HASHI-Fingerprint: hfp_bd553f32c4954bdcb6a672ae24e0f457
