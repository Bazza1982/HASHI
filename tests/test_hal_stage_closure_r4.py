"""Round-4 review regressions: the claim entry must be judged against the board.

The third round taught the dispatcher to compare a start-work entry against the
ledger of stage entries it had recorded. That ledger is only as fresh as the
transitions this process has already read, and the reviewer reproduced two ways
to be handed the same claim twice anyway:

1. A claim held back because the implementer was busy is resumed by the Run
   feed, which runs BEFORE the board page is consumed. The card had already
   moved on (working, then claimed again by the same person); the resume found
   nothing newer in the ledger, dispatched, and the re-claim dispatched again.
2. One board page carries ``MAX_PAGE_EVENTS`` transitions. With the old claim
   on page one and the re-claim on page two, the first page dispatched before
   the second page had ever been read, and the re-claim dispatched on its own
   turn: two executions, both "completed".

Both are judged from the same question — "has THIS card entered THIS stage
again?" — and the board answers it per card, server-side, independently of where
the global cursor stands. An ordinary field edit still emits no transition, so
the entry it belongs to stays dispatchable; a queued takeover keeps its own
queue identity.

The board is faked; the compiler, planner, SQLite store and the runtime pass
are real.
"""
from __future__ import annotations

from hal.dispatch import RecordingDispatchAdapter

from tests.test_hal_stage_closure import CLAIMED_RULE
from tests.test_hal_whiteboard import (
    CARD,
    OWNER,
    FakeBoard,
    enable,
    make_rule,
    make_service,
    run,
)


def test_a_queued_claim_is_not_started_again_by_the_claim_that_replaced_it(tmp_path):
    """The resume runs first; the re-claim is already on the board. One start."""
    board = FakeBoard()
    adapter = RecordingDispatchAdapter(idle={"someone-else"})
    service, _adapter = make_service(tmp_path, board=board, adapter=adapter)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    # One claim arrives while the implementer is busy: held, not sent.
    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    run(service._process_owner(OWNER))
    assert adapter.prompt_calls == []

    # The card goes on to working and the SAME person claims it again. Both
    # transitions are on the board; HAL has read neither, because the feed pass
    # (which resumes the held execution) runs before the board pass.
    board.append(card_id=CARD, revision=4, to_stage="working", implementer="may")
    board.append(card_id=CARD, revision=5, to_stage="claimed", implementer="may")
    adapter._idle = None

    run(service._process_owner(OWNER))

    # Exactly ONE start-work prompt, for the claim the card now stands on...
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    execs = {row["trigger_event_id"]: row for row in service.store.list_execs(OWNER)}
    # ...and the resumed execution says why it never sent anything.
    superseded = execs[f"{CARD}:rev:3"]
    assert superseded["state"] == "failed"
    assert "superseded" in str(superseded["detail"] or "")
    # The held execution never reached the Agent: its only receipt says failed.
    assert [r["state"] for r in service.store.list_receipts(superseded["exec_id"])] == [
        "failed"
    ]

    # A further pass adds nothing (the re-claim already dispatched once).
    run(service._process_owner(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]


def test_a_claim_beyond_the_first_board_page_is_not_started_twice(tmp_path):
    """100 transitions fit one page: the re-claim on page two still wins alone."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    # Unrelated traffic fills the rest of the first page...
    for index in range(100):
        board.append(
            card_id="other-card",
            revision=10 + index,
            to_stage="in_review",
            implementer="lily",
            reviewer="may",
        )
    # ...so the re-claim by the same person lands on the SECOND page.
    board.append(card_id=CARD, revision=5, to_stage="claimed", implementer="may")

    run(service._process_owner(OWNER))  # page one: the old claim is judged
    run(service._process_owner(OWNER))  # page two: the new claim is judged

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    execs = {row["trigger_event_id"]: row for row in service.store.list_execs(OWNER)}
    assert sorted(execs) == [f"{CARD}:rev:3", f"{CARD}:rev:5"]
    assert execs[f"{CARD}:rev:3"]["state"] == "failed"
    assert "superseded" in str(execs[f"{CARD}:rev:3"]["detail"] or "")
    assert execs[f"{CARD}:rev:5"]["state"] == "completed"


def test_an_ordinary_edit_does_not_close_the_entry_it_belongs_to(tmp_path):
    """The card revision runs ahead of the entry; no transition, no supersession."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    # A person edits next_step / PR fields: revision rises, no transition.
    board.set_card(
        CARD, stage="claimed", revision=9, project="Hashi", implementer="may",
        round=1, max_rounds=3,
    )

    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert service.store.list_execs(OWNER)[0]["state"] == "completed"


def test_another_cards_claim_is_not_read_as_this_card_entering_again(tmp_path):
    """The history is read PER CARD: a neighbour's claim proves nothing here."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    board.append(card_id="other-card", revision=77, to_stage="claimed", implementer="may")

    run(service._process_owner(OWNER))

    # Two cards, two starts: neither entry is suppressed by the other's claim.
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may", "may"]
    assert all(row["state"] == "completed" for row in service.store.list_execs(OWNER))


class _HistoryRefuses(FakeBoard):
    """The board answers the page but not the per-card question."""

    async def fetch_events(self, after: int, limit: int = 200, *, card_id: str = ""):
        if card_id:
            raise RuntimeError("board exploded reading one card's history")
        return await super().fetch_events(after, limit)


def test_unreadable_card_history_never_invents_a_suppression(tmp_path):
    """Unreadable evidence is not evidence: the start still goes out once."""
    board = _HistoryRefuses()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")

    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert service.store.list_execs(OWNER)[0]["state"] == "completed"
# HASHI-Fingerprint: hfp_ccea635bae674110b079a55d899043a3
