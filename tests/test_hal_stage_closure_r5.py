"""Round-5 review regression: an unanswered question is not a "no".

Round four taught the dispatcher to judge a claim entry against the board's own
per-card history instead of the ledger it happened to have read. That closed the
resume-outruns-the-page and re-claim-on-page-two holes, but it rounded one
answer down: "the board said nothing newer" and "the board could not be asked"
were both returned as *no supersession*, so an entry whose history read failed
was dispatched exactly as if it had been confirmed current.

The reviewer's repro is three transitions — a claim held back because the
implementer was busy, the card moving on to working, and the same person
claiming it again — with only ONE thing changed: whether the first per-card
history read answers. Readable: one start-work, the old execution voided.
Unreadable: two starts, both "completed".

Distinguishing the two verdicts is the whole fix:

* confirmed current (the card never entered the stage again)  -> dispatch;
* confirmed stale (a newer entry exists, board or ledger)     -> settle, send
  nothing;
* evidence missing AND the card has moved past the entry      -> hold. The
  execution keeps its receiptless pending state, so a later pass on which the
  history answers (or the ledger has caught up) reaches the verdict with
  evidence. A field edit and a re-claim are indistinguishable from here, and
  only the second one supersedes.

The board is faked; the compiler, planner, SQLite store and the runtime pass are
real.
"""
from __future__ import annotations

from hal.dispatch import RecordingDispatchAdapter

from tests.test_hal_stage_closure import CLAIMED_RULE
from tests.test_hal_stage_closure_r4 import _HistoryRefuses
from tests.test_hal_whiteboard import (
    CARD,
    OWNER,
    FakeBoard,
    enable,
    make_rule,
    make_service,
    run,
)


class _HistoryHiccups(FakeBoard):
    """The board answers every request but the next N per-card questions."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_next_card_reads = 0
        self.card_read_attempts = 0

    async def fetch_events(self, after: int, limit: int = 200, *, card_id: str = ""):
        if card_id:
            self.card_read_attempts += 1
            if self.fail_next_card_reads > 0:
                self.fail_next_card_reads -= 1
                raise RuntimeError("board hiccup reading one card's history")
        return await super().fetch_events(after, limit)


def test_one_failed_card_history_read_does_not_start_the_claim_twice(tmp_path):
    """The reviewer's exact repro: same three transitions, one read fails."""
    board = _HistoryHiccups()
    adapter = RecordingDispatchAdapter(idle={"someone-else"})  # "may" is busy
    service, _adapter = make_service(tmp_path, board=board, adapter=adapter)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    run(service._process_owner(OWNER))  # held: the implementer is busy
    assert adapter.prompt_calls == []

    # The card moves on and the SAME person claims it again — both transitions
    # are on the board, and HAL has read neither.
    board.append(card_id=CARD, revision=4, to_stage="working", implementer="may")
    board.append(card_id=CARD, revision=5, to_stage="claimed", implementer="may")
    adapter._idle = None
    # The resume pass asks first, and that ONE question goes unanswered.
    board.fail_next_card_reads = 1

    run(service._process_owner(OWNER))

    execs = {row["trigger_event_id"]: row for row in service.store.list_execs(OWNER)}
    # The unanswered question HELD the old entry instead of releasing it: no
    # prompt for it, no receipt, still active and retried on a later pass.
    assert execs[f"{CARD}:rev:3"]["state"] == "active"
    assert service.store.list_receipts(execs[f"{CARD}:rev:3"]["exec_id"]) == []
    # Only the claim the card actually stands on started work.
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]

    # Next pass the history answers: the held entry is now provably stale, so it
    # is closed with a reason and still sends nothing.
    run(service._process_owner(OWNER))
    execs = {row["trigger_event_id"]: row for row in service.store.list_execs(OWNER)}
    assert execs[f"{CARD}:rev:3"]["state"] == "failed"
    assert "superseded" in str(execs[f"{CARD}:rev:3"]["detail"] or "")
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]

    # And nothing further is ever added.
    run(service._process_owner(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert board.card_read_attempts >= 2


def test_a_card_that_never_moved_past_the_entry_is_not_held(tmp_path):
    """Evidence missing, but the card proves the entry is current: dispatch."""
    board = _HistoryHiccups()
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))
    board.fail_next_card_reads = 1

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    run(service._process_owner(OWNER))

    # Card revision == entered revision: the entry provably still owns the stage,
    # so an unreadable history delays nothing.
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert service.store.list_execs(OWNER)[0]["state"] == "completed"


def test_a_newer_ledger_entry_still_settles_while_the_board_is_unreadable(tmp_path):
    """The ledger is evidence too: its newer entry closes the old one alone."""
    board = _HistoryRefuses()  # every per-card history question raises
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CLAIMED_RULE, name="claimed"))

    board.append(card_id=CARD, revision=3, to_stage="claimed", implementer="may")
    # A newer arrival is already recorded in HAL's own ledger, and the card shows
    # it; the board cannot be asked at all.
    service.store.record_stage_entry(OWNER, CARD, "claimed", 7)
    board.set_card(
        CARD, stage="claimed", revision=7, project="Hashi", implementer="may",
        round=1, max_rounds=3,
    )

    run(service._process_owner(OWNER))

    execs = service.store.list_execs(OWNER)
    assert [call["target_agent"] for call in adapter.prompt_calls] == []
    assert [row["state"] for row in execs] == ["failed"]
    assert "superseded" in str(execs[0]["detail"] or "")
# HASHI-Fingerprint: hfp_1c584803e722461eb3428ab00440e79d
