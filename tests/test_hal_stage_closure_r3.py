"""Round-3 review regressions for the ``claimed`` stage closure.

Three defects were reproduced against ``b50e32de`` and are pinned here:

1. The SAME person claiming the card again produced TWO start-work prompts
   when one pass saw "claimed -> working -> claimed": the stage/role check
   cannot tell one claim round from the next. Only the entry that owns the
   stage now may dispatch, and a plain field edit must not close it.
2. A notice comment the board WROTE but whose answer was lost was posted a
   second time on the retry, because every call minted a fresh idempotency
   key. The notice row is the identity of that one comment.
3. Every owner shared one redelivery clock, so an owner with an empty queue
   could spend the interval that belonged to an owner whose gap was waiting:
   the second owner's comment was never even attempted.

The board is faked; the compiler, planner, SQLite store and runtime pass are
real.
"""
from __future__ import annotations

from tests.test_hal_whiteboard import CARD, OWNER, FakeBoard, make_rule, enable, make_service, run

from tests.test_hal_stage_closure import CLAIMED_RULE, Clock


def test_re_claim_by_the_same_implementer_dispatches_once(tmp_path):
    """"claimed -> working -> claimed" in ONE pass is one claim round."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    board.append(card_id=CARD, revision=4, to_stage="working", implementer="may")
    board.append(card_id=CARD, revision=5, to_stage="claimed", implementer="may")

    run(service._process_owner(OWNER))

    # Exactly ONE start-work prompt reaches the person who claimed it...
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    # ...and the execution left behind by the superseded claim says so.
    execs = {row["trigger_event_id"]: row for row in service.store.list_execs(OWNER)}
    assert len(execs) == 2
    assert execs[f"{CARD}:rev:5"]["state"] == "completed"
    superseded = execs[f"{CARD}:rev:3"]
    assert superseded["state"] == "failed"
    assert "superseded" in str(superseded["detail"] or "")


def test_field_edit_keeps_the_current_entry_dispatchable(tmp_path):
    """An ordinary edit raises the revision but is NOT a new entry."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    # The card is edited (next_step/PR fields) with no transition at all.
    board.set_card(
        CARD, stage="claimed", revision=9, project="Hashi", implementer="may",
        round=1, max_rounds=3,
    )

    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert service.store.list_execs(OWNER)[0]["state"] == "completed"


def test_lost_comment_receipt_does_not_post_the_notice_twice(tmp_path):
    """The board wrote the comment; the answer was lost. One comment total."""
    clock = Clock()
    board = FakeBoard()
    service, _adapter = make_service(tmp_path, board=board, clock=clock)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=9, to_stage="claimed", implementer="")
    board.lose_next_receipts(1)

    run(service._process_owner(OWNER))

    assert len(board.comments) == 1
    notice = service.store.list_notices(OWNER)[0]
    assert str(notice["delivered"] or "").startswith("not delivered")

    # The retry re-offers the SAME notice row under the SAME key.
    clock.advance(60)
    run(service._process_owner(OWNER))

    assert len(service.store.list_notices(OWNER)) == 1
    assert len(board.comments) == 1, board.comments
    assert board.comment_keys[0] is not None
    assert len(set(board.comment_keys)) == 1
    assert service.store.list_notices(OWNER)[0]["delivered"] == "comment posted"

    # Delivered stays delivered.
    clock.advance(60)
    run(service._process_owner(OWNER))
    assert len(board.comments) == 1


def test_one_owner_without_notices_cannot_mute_another_owners_retry(tmp_path):
    """The retry clock belongs to an owner, not to the whole process."""
    clock = Clock()
    board = FakeBoard(comment_ok=False)
    service, _adapter = make_service(tmp_path, board=board, clock=clock)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))
    # An owner with a rule of its own but nothing waiting: the loop visits it
    # FIRST on every pass, which is exactly how it used to starve the others.
    quiet_owner = "owner-with-nothing-pending"

    board.append(card_id=CARD, revision=9, to_stage="claimed", implementer="")
    run(service._process_owner(OWNER))

    assert len(service.store.list_notices(OWNER)) == 1
    assert board.comments == []

    board.set_comment_ok(True)
    for _ in range(3):
        clock.advance(60)
        run(service._process_owner(quiet_owner))
        run(service._process_owner(OWNER))
        if board.comments:
            break

    assert len(board.comments) == 1, board.comment_calls
    assert "implementer" in board.comments[0][1]
    assert service.store.list_notices(OWNER)[0]["delivered"] == "comment posted"
# HASHI-Fingerprint: hfp_11a7e5a688a24463b2fc4540e61367b9
