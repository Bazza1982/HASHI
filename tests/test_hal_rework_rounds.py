"""HAL rework round-trip accounting, human intervention and takeover escalation.

The board is faked; everything else is real (compiler, planner, SQLite store,
idempotency keys, the runtime pass). Each test pins one rule from the card:

1. ``max_rounds = N`` buys N COMPLETE round trips — the (N+1)-th return stops.
2. A trusted human intervention reopens a budget the board has closed, and HAL's
   own traffic never does.
3. ``#rework_exhausted`` dispatches ONE automatic takeover, opens a new batch for
   the rescuer, and a second exhaustion stops instead of escalating again.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from hal import HALSyntaxError, compile_hal, event_availability, validate_script
from hal.dispatch import DispatchResult, GatewayDispatchAdapter, RecordingDispatchAdapter
from hal.runtime import rework_budget_exhausted, rework_budget_reason
from hal.service import HalService, _feed_page, trusted_human_run
from hal.store import HalStore
from orchestrator.message_context import (
    AGENTPRESENCE_AUTHENTICATED_METADATA_KEY,
    MESSAGE_SOURCE_CLAIM_METADATA_KEY,
    MESSAGE_SOURCE_RESERVED_METADATA_KEY,
    build_message_context_snapshot,
)
from orchestrator.runtime_session import accept_request

OWNER = "user:7"
CARD = "card-1"
INSTANCE = "HASHI4"

BUDGET_STAGES = {
    "working": {"key": "working", "counts_round": False},
    "in_review": {"key": "in_review", "counts_round": False},
    "changes_requested": {"key": "changes_requested", "counts_round": True},
}

REWORK_RULE = (
    'if #whiteboard_stage where [to_stage="changes_requested"] then '
    '@{implementer} $prompt "rework {card_id}".'
)

TAKEOVER_RULE = (
    'if #rework_exhausted where [project="Hashi"] then @mimi@HASHI4 '
    '$prompt "take over {card_id} (implementer {implementer}, reviewer {reviewer})".'
)

RESCUE_RULE = (
    'if #rework_exhausted where [project="Hashi"] then @rescue@HASHI4 '
    '$prompt "rescue {card_id}".'
)

# A takeover that only fires when the board's own aggregate is satisfied. The
# ordinary board rules use the same ``stage_count``; the exhausted rule must
# judge it identically or it silently never fires.
STAGE_COUNT_TAKEOVER_RULE = (
    'if #rework_exhausted where [project="Hashi", stage_count>=1] then @mimi@HASHI4 '
    '$prompt "batch rescue {stage_count} for {card_id}".'
)


class TimingOutTakeoverAdapter(RecordingDispatchAdapter):
    """Records every dispatch, but the FIRST rescue attempt times out on the wire.

    The prompt may still have landed (that is the point of the timeout), so the
    retry carries the same idempotency key and later attempts are accepted.
    """

    def __init__(self, target: str):
        super().__init__()
        self.target = str(target).casefold().lstrip("@")
        self.timed_out = False

    async def dispatch_prompt(
        self, *, target_agent, text, idempotency_key, exec_id, stage, takeover_round=None,
    ):
        result = await super().dispatch_prompt(
            target_agent=target_agent,
            text=text,
            idempotency_key=idempotency_key,
            exec_id=exec_id,
            stage=stage,
            takeover_round=takeover_round,
        )
        if not self.timed_out and str(target_agent).casefold().lstrip("@") == self.target:
            self.timed_out = True
            return DispatchResult(
                accepted=False, transient=True, detail="response timed out"
            )
        return result


class RefusingTakeoverAdapter(RecordingDispatchAdapter):
    """Records every dispatch, but permanently refuses one target."""

    def __init__(self, refused: str):
        super().__init__()
        self.refused = str(refused).casefold()

    async def dispatch_prompt(
        self, *, target_agent, text, idempotency_key, exec_id, stage, takeover_round=None,
    ):
        result = await super().dispatch_prompt(
            target_agent=target_agent,
            text=text,
            idempotency_key=idempotency_key,
            exec_id=exec_id,
            stage=stage,
            takeover_round=takeover_round,
        )
        if str(target_agent).casefold() == self.refused:
            return DispatchResult(
                accepted=False, transient=False, detail="no live runtime for the rescuer"
            )
        return result


class BoardBlinkOnAcceptanceAdapter(TimingOutTakeoverAdapter):
    """First rescue attempt times out; the accepted retry arms ONE board blink.

    The armed read is exactly the one the old commit made to date the new batch.
    Reproducing "the acceptance landed, then the board blinked" proves the batch
    already owns its start round: nothing it needs is read after acceptance.
    """

    def __init__(self, target: str, board: BlinkingBoard):
        super().__init__(target)
        self.board = board
        self.armed = False

    async def dispatch_prompt(
        self, *, target_agent, text, idempotency_key, exec_id, stage, takeover_round=None,
    ):
        result = await super().dispatch_prompt(
            target_agent=target_agent,
            text=text,
            idempotency_key=idempotency_key,
            exec_id=exec_id,
            stage=stage,
            takeover_round=takeover_round,
        )
        if (
            result.accepted
            and not self.armed
            and str(target_agent).casefold().lstrip("@") == self.target
        ):
            self.armed = True
            self.board.fail_next_card_read = True
        return result


# --------------------------------------------------------------------- harness


class FakeBoard:
    """Stand-in for :class:`hal.whiteboard.WhiteboardClient`."""

    base_url = "http://board.test"

    def __init__(self, stages=None):
        self.events: list[dict] = []
        self.head = 0
        self.comments: list[tuple[str, str]] = []
        self._cards: dict[str, dict] = {}
        self._stages = stages or {}

    def append(self, **fields) -> dict:
        self.head += 1
        event = {
            "seq": self.head,
            "event_id": f"{fields.get('card_id', CARD)}:{fields.get('revision', self.head)}",
            "card_id": CARD,
            "work_key": "hashi/x",
            "project": "Hashi",
            "revision": self.head,
            "from_stage": "working",
            "to_stage": "in_review",
            "category": "active",
            "round": 1,
            "max_rounds": 3,
            "status": "in_progress",
            "implementer": "lily",
            "reviewer": "may",
            "tester": "",
            "pr_url": "https://github.com/x/y/pull/1",
            "head_sha": "abc123",
            "last_verdict": "",
            "test_env": "",
            "next_step": "review it",
            "actor": "lan-shared",
            "at": "2026-11-30T00:00:00Z",
        }
        event.update(fields)
        self.events.append(event)
        self._cards[event["card_id"]] = {
            "id": event["card_id"],
            "project": event.get("project") or "Hashi",
            "stage": event.get("to_stage") or "",
            "stage_category": event.get("category") or "active",
            "round": event.get("round"),
            "max_rounds": event.get("max_rounds"),
            "implementer": event.get("implementer") or "",
            "reviewer": event.get("reviewer") or "",
            "status": event.get("status") or "",
            "revision": event.get("revision"),
        }
        return event

    async def fetch_events(self, after: int, limit: int = 200):
        pending = [e for e in self.events if e["seq"] > after]
        page = pending[:limit]
        return {
            "events": page,
            "next_cursor": page[-1]["seq"] if page else after,
            "has_more": len(pending) > limit,
            "gap": None,
        }

    async def head_seq(self) -> int:
        return self.head

    async def card(self, card_id: str):
        return dict(self._cards[card_id])

    async def cards(self):
        return {card_id: dict(card) for card_id, card in self._cards.items()}

    async def stages(self, project: str = ""):
        return self._stages

    async def post_comment(
        self, card_id: str, body: str, *, actor: str = "HAL",
        idempotency_key: str | None = None,
    ):
        self.comments.append((card_id, body))
        return True, "comment posted"


class BlinkingBoard(FakeBoard):
    """A board whose NEXT single card read fails — a momentary outage."""

    def __init__(self, stages=None):
        super().__init__(stages=stages)
        self.fail_next_card_read = False

    async def card(self, card_id: str):
        if self.fail_next_card_read:
            self.fail_next_card_read = False
            raise RuntimeError("board read timed out")
        return await super().card(card_id)


class RealFeed:
    """The REAL SessionStore and the REAL terminal-event projection.

    Provenance tests must not be judged by a stand-in that "looks like" a feed:
    the Scheduler negative control and the human positive control both go
    through HAL's real terminal-event projection here.
    """

    def __init__(self, path):
        from orchestrator.session_store import SessionStore

        self.store = SessionStore(path, instance_id=INSTANCE)
        self._sessions: dict[str, str] = {}

    def _session(self, agent: str) -> str:
        if agent not in self._sessions:
            session = self.store.resolve_primary_session(
                owner_id=OWNER, agent_id=agent, establish=True
            )
            self._sessions[agent] = session["session_id"]
        return self._sessions[agent]

    def add_event(
        self,
        *,
        agent_id: str,
        key: str,
        source: str = "telegram",
        sender_kind: str | None = "human_or_client",
        kind: str = "run.completed",
        takeover_round: int | None = None,
        metadata=None,
    ) -> None:
        session_id = self._session(agent_id)
        context = build_message_context_snapshot(
            SimpleNamespace(),
            source=source,
            chat_id=7 if source == "telegram" else None,
            prompt="do the thing",
            metadata=metadata,
        )
        if sender_kind is None:
            context.pop("sender")
        elif sender_kind != "human_or_client":
            context["sender"]["kind"] = sender_kind
        if takeover_round is not None:
            assert source == "hal"
            context["hal_takeover_round"] = takeover_round
        accepted = self.store.accept_run(
            session_id=session_id,
            owner_id=OWNER,
            agent_id=agent_id,
            request_id=f"req-{key}",
            text="do the thing",
            source=source,
            idempotency_key=key,
            message_context=context,
        )
        with self.store._lock, self.store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.store._append_event(
                connection,
                session_id=session_id,
                run_id=accepted.run_id,
                kind=kind,
                status="completed" if kind == "run.completed" else "failed",
                phase="terminal",
            )


def make_service(tmp_path, *, board, feed=None, adapter=None, clock=None):
    store = HalStore(tmp_path / "hal" / "hal_v1.sqlite")
    adapter = adapter or RecordingDispatchAdapter()
    service = HalService(
        store=store,
        session_store=feed if feed is not None else RealFeed(tmp_path / "sessions.db").store,
        dispatch=adapter,
        logger=logging.getLogger("hal.test"),
        whiteboard=board,
        clock=clock,
    )
    service.activate_canvas(OWNER, "rework-fixture")
    return service, adapter


def make_rule(service, script, name="rule"):
    return service.upsert_rule(
        owner_id=OWNER, name=name, script=script,
        canvas_id="rework-fixture", node_id=f"node-{name}",
    )[0]


def enable(service, rule):
    return run(service.enable_rule(owner_id=OWNER, rule_id=rule["rule_id"]))


def run(coro):
    return asyncio.run(coro)


def displaced(adapter):
    """Targets of every prompt the adapter actually received, in order."""
    return [call["target_agent"] for call in adapter.prompt_calls]


# ------------------------------------------------------- the counting contract


def test_a_budget_buys_exactly_n_complete_round_trips():
    """max_rounds=N allows trips 1..N and refuses only trip N+1.

    ``round`` starts at 1 and rises by one per rework entry, so the k-th
    ``changes_requested`` transition carries ``round == k + 1``. The old rule
    (``round >= max_rounds``) threw away two of the three trips a budget of 3
    was supposed to buy.
    """
    entry = {"key": "changes_requested", "counts_round": True}
    for budget in (1, 3, 5):
        for trip in range(1, budget + 1):
            assert rework_budget_reason("changes_requested", entry, 1 + trip, budget) is None
            # "exhausted" means the NEXT trip would be refused, i.e. the fuse
            # is closed once the last allowed trip has been spent.
            assert rework_budget_exhausted(1 + trip, budget) is (trip == budget)
        refused = rework_budget_reason("changes_requested", entry, budget + 2, budget)
        assert refused is not None and "refusing another rework cycle" in refused
        # One trip past the budget stays refused, never silently allowed.
        assert rework_budget_reason("changes_requested", entry, budget + 3, budget)


def test_a_default_five_round_budget_needs_the_sixth_return_to_stop():
    entry = {"key": "changes_requested", "counts_round": True}
    for trip in range(1, 6):
        assert rework_budget_reason("changes_requested", entry, trip + 1, 5) is None
    assert rework_budget_reason("changes_requested", entry, 7, 5)


def test_a_forward_stage_is_never_budgeted_and_zero_means_no_cap():
    assert rework_budget_reason("in_review", {"counts_round": False}, 99, 3) is None
    entry = {"key": "changes_requested", "counts_round": True}
    assert rework_budget_reason("changes_requested", entry, 99, 0) is None
    # A malformed event never becomes a stop by accident.
    assert rework_budget_reason("changes_requested", entry, True, 3) is None
    assert rework_budget_reason("changes_requested", entry, 9, "3") is None


def test_three_round_trips_dispatch_and_the_fourth_stops(tmp_path):
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE))

    for trip, round_no in ((1, 2), (2, 3), (3, 4)):
        board.append(card_id=CARD, revision=round_no, to_stage="changes_requested",
                     round=round_no, max_rounds=3)
        run(service._process_owner(OWNER))
        assert displaced(adapter) == ["lily"] * trip

    board.append(card_id=CARD, revision=9, to_stage="changes_requested", round=5, max_rounds=3)
    run(service._process_owner(OWNER))

    assert displaced(adapter) == ["lily"] * 3
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    assert "max_rounds 3" in notices[0]["detail"]


# ------------------------------------------------- intervention reopens the fuse


def _exhaust_two_round_trips(board, service, adapter):
    """Drive a max_rounds=2 card until the third return is refused."""
    board.append(card_id=CARD, revision=1, to_stage="in_review", round=1, max_rounds=2)
    run(service._process_owner(OWNER))
    for round_no in (2, 3):
        board.append(card_id=CARD, revision=round_no, to_stage="changes_requested",
                     round=round_no, max_rounds=2)
        run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "lily"]
    board.append(card_id=CARD, revision=4, to_stage="changes_requested", round=4, max_rounds=2)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "lily"]
    assert len(service.store.list_notices(OWNER)) == 1


def test_the_verified_owner_reopens_a_full_batch(tmp_path):
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE))
    _exhaust_two_round_trips(board, service, adapter)

    # The board's own human owner pushes the stopped card back to work.
    board.append(
        card_id=CARD, revision=5, from_stage="changes_requested", to_stage="working",
        round=4, max_rounds=2, actor="human-owner",
    )
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["baseline"] == 4 and record["escalated"] is False

    # A fresh batch of TWO complete round trips: rounds 5 and 6 dispatch,
    # round 7 is the third return and stops again.
    for round_no in (5, 6):
        board.append(card_id=CARD, revision=round_no, to_stage="changes_requested",
                     round=round_no, max_rounds=2)
        run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "lily", "lily", "lily"]

    board.append(card_id=CARD, revision=7, to_stage="changes_requested", round=7, max_rounds=2)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "lily", "lily", "lily"]
    assert len(service.store.list_notices(OWNER)) == 2


def test_an_unverified_lan_label_never_reopens_the_batch(tmp_path):
    """A self-declared display name on the shared LAN account is not a person."""
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE))
    _exhaust_two_round_trips(board, service, adapter)

    board.append(
        card_id=CARD, revision=5, from_stage="changes_requested", to_stage="working",
        round=4, max_rounds=2, actor="lan-shared", actor_display="boss@HASHI4",
    )
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None

    board.append(card_id=CARD, revision=6, to_stage="changes_requested", round=5, max_rounds=2)
    run(service._process_owner(OWNER))

    assert displaced(adapter) == ["lily", "lily"]
    assert len(service.store.list_notices(OWNER)) == 2


@pytest.mark.parametrize("source", ["telegram", "agentpresence", "new-client"])
def test_hal_own_dispatch_never_reopens_but_a_human_instruction_does(tmp_path, source):
    """An automation-origin Run is HAL's own traffic; a person's run is not."""
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = RealFeed(tmp_path / "sessions.db")
    service, adapter = make_service(tmp_path, board=board, feed=feed.store)
    enable(service, make_rule(service, REWORK_RULE))
    _exhaust_two_round_trips(board, service, adapter)

    # HAL's own dispatched Run completes: nothing is reopened.
    feed.add_event(agent_id="lily", key="hal:hx0123456789abcdef:0", source="hal")
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None

    # The ingress source fact, including an authenticated Agent Presence
    # connector or a declared external one, comes from the real PAO snapshot.
    metadata = None
    if source == "agentpresence":
        metadata = {
            MESSAGE_SOURCE_RESERVED_METADATA_KEY: "agentpresence",
            AGENTPRESENCE_AUTHENTICATED_METADATA_KEY: True,
            "session_surface": "agentpresence",
        }
    elif source == "new-client":
        metadata = {MESSAGE_SOURCE_CLAIM_METADATA_KEY: {"id": source}}
    feed.add_event(agent_id="lily", key=f"{source}:20261130-1", source=source, metadata=metadata)
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["baseline"] == 4

    board.append(card_id=CARD, revision=8, to_stage="changes_requested", round=5, max_rounds=2)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "lily", "lily"]


def test_a_human_instruction_never_inflates_a_healthy_budget(tmp_path):
    """A card still inside its budget is not reopened by an unrelated chat."""
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = RealFeed(tmp_path / "sessions.db")
    service, adapter = make_service(tmp_path, board=board, feed=feed.store)
    enable(service, make_rule(service, REWORK_RULE))

    board.append(card_id=CARD, revision=1, to_stage="changes_requested", round=2, max_rounds=3)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily"]

    feed.add_event(agent_id="lily", key="telegram:1", source="telegram")
    run(service._process_owner(OWNER))

    assert service.store.get_card_rework(OWNER, CARD) is None


# ------------------------------------------------------- provenance of a Run


def test_the_real_projection_labels_who_asked(tmp_path):
    """The feed HAL reads projects the Run's source AND its sender kind."""
    feed = RealFeed(tmp_path / "sessions.db")
    feed.add_event(
        agent_id="lily",
        key="scheduler-recovery-question:batch-1",
        source="scheduler:recovery-conversation",
        sender_kind="system",
    )
    feed.add_event(agent_id="lily", key="telegram:11", source="telegram")
    feed.add_event(agent_id="lily", key="mystery:3", source="mystery-service", sender_kind=None)

    page = _feed_page(feed.store, OWNER, after=0, limit=10)
    scheduler_event, human_event, unknown_event = page["events"]

    assert scheduler_event["run_source"] == "scheduler:recovery-conversation"
    assert scheduler_event["sender_kind"] == "system"
    assert scheduler_event["message_source_id"] == "hashi.internal"
    assert human_event["run_source"] == "telegram"
    assert human_event["message_source_id"] == "telegram"
    assert human_event["sender_kind"] == "human_or_client"
    # A Run admitted without a readable sender keeps an EMPTY kind: unknown.
    assert unknown_event["sender_kind"] == ""
    assert unknown_event["message_source_id"] == "unknown"

    assert trusted_human_run(scheduler_event) is False
    assert trusted_human_run(human_event) is True
    assert trusted_human_run(unknown_event) is False
    assert trusted_human_run({**scheduler_event, "sender_kind": "human_or_client"}) is False
    # ... and an unregistered SENDER on a registered source is still unknown.
    assert trusted_human_run({**human_event, "sender_kind": ""}) is False
    # HAL's own traffic stays excluded even when everything else lines up.
    assert trusted_human_run({**human_event, "automation_origin": True}) is False


def test_a_scheduler_recovery_question_never_reopens_the_fuse(tmp_path):
    """The Scheduler's recovery prompt is automation, not a person.

    Its Run carries ``scheduler-recovery-question:`` as the idempotency key and
    no ``hal:``/``hea:`` prefix, which is exactly why "no automation prefix
    means human" cleared a closed fuse. The fuse must hold.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = RealFeed(tmp_path / "sessions.db")
    service, adapter = make_service(tmp_path, board=board, feed=feed.store)
    enable(service, make_rule(service, REWORK_RULE))
    _exhaust_two_round_trips(board, service, adapter)

    feed.add_event(
        agent_id="lily",
        key="scheduler-recovery-question:batch-1",
        source="scheduler:recovery-conversation",
        sender_kind="system",
    )
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None

    # The chain is still fused: the next return is not sent to the implementer.
    board.append(card_id=CARD, revision=5, to_stage="changes_requested", round=5, max_rounds=2)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "lily"]
    assert len(service.store.list_notices(OWNER)) == 2


def test_an_unknown_source_never_reopens_the_fuse(tmp_path):
    """An unresolved source or absent sender does not prove human input."""
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = RealFeed(tmp_path / "sessions.db")
    service, adapter = make_service(tmp_path, board=board, feed=feed.store)
    enable(service, make_rule(service, REWORK_RULE))
    _exhaust_two_round_trips(board, service, adapter)

    feed.add_event(
        agent_id="lily", key="future-automation:1", source="future-automation"
    )
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None

    # A registered surface with no readable sender is still not evidence.
    feed.add_event(agent_id="lily", key="telegram:999", source="telegram", sender_kind=None)
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None


# ------------------------------------------------------------------ escalation


def test_an_exhausted_card_escalates_once_and_the_rescuer_gets_a_full_batch(tmp_path):
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    # Budget of ONE: round 2 is the single complete trip, round 3 is over budget.
    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily"]

    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))

    # The takeover went out exactly once, and the batch was reopened for it.
    assert displaced(adapter) == ["lily", "mimi"]
    assert "take over card-1" in adapter.prompt_calls[1]["text"]
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True and record["baseline"] == 3
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    assert "one automatic escalation was dispatched" in notices[0]["detail"]

    # The rescuer now owns the card and gets its own complete round trip.
    board.append(card_id=CARD, revision=4, from_stage="changes_requested",
                 to_stage="in_review", round=3, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=5, to_stage="changes_requested",
                 round=4, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "mimi", "mimi"]

    # A SECOND exhaustion never escalates again: it stops for a human.
    board.append(card_id=CARD, revision=6, to_stage="changes_requested",
                 round=5, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))

    assert displaced(adapter) == ["lily", "mimi", "mimi"]
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 2
    assert any("already used" in notice["detail"] for notice in notices)


def test_the_owner_intervention_restores_the_one_shot_escalation(tmp_path):
    """The final brake holds until the OWNER steps in, then both reset.

    A takeover is spent for the whole unattended stretch, so a card mid-batch
    keeps its ``escalated`` flag even when a human moves it. Once the rescuer's
    batch ALSO runs out the chain stops for good — and only then does the
    owner's intervention reopen the budget AND re-arm the takeover.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "mimi"]

    # Mid-batch the card is NOT over budget, so a human move changes nothing.
    board.append(
        card_id=CARD, revision=4, from_stage="changes_requested", to_stage="working",
        round=3, max_rounds=1, actor="human-owner", implementer="mimi",
    )
    run(service._process_owner(OWNER))
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True and record["baseline"] == 3

    # The rescuer's own batch runs out: a second exhaustion stops for good.
    board.append(card_id=CARD, revision=5, to_stage="changes_requested",
                 round=4, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=6, to_stage="changes_requested",
                 round=5, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "mimi", "mimi"]

    # The owner intervenes on the stopped card: budget AND takeover re-armed.
    board.append(
        card_id=CARD, revision=7, from_stage="changes_requested", to_stage="working",
        round=5, max_rounds=1, actor="human-owner", implementer="mimi",
    )
    run(service._process_owner(OWNER))
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is False and record["baseline"] == 5

    board.append(card_id=CARD, revision=8, to_stage="changes_requested",
                 round=6, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=9, to_stage="changes_requested",
                 round=7, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))

    takeovers = [call for call in adapter.prompt_calls if "take over" in call["text"]]
    assert len(takeovers) == 2


def test_no_takeover_rule_means_the_stop_is_just_a_stop(tmp_path):
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE))

    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))

    assert displaced(adapter) == ["lily"]
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1 and "escalation" not in notices[0]["detail"]


def test_a_card_gets_exactly_one_takeover_when_two_rules_match(tmp_path):
    """Two matching takeover workflows must never both grab the same card.

    They would edit the same branch in parallel, so the service dispatches the
    FIRST match in a defined order and nothing else.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover-mimi"))
    enable(service, make_rule(service, RESCUE_RULE, name="takeover-rescue"))

    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))

    rescue_calls = [
        call for call in adapter.prompt_calls
        if "take over" in call["text"] or "rescue" in call["text"]
    ]
    assert len(rescue_calls) == 1
    assert displaced(adapter) == ["lily", rescue_calls[0]["target_agent"]]


def test_a_stage_count_takeover_is_matched_by_the_planner_that_dispatches_it(tmp_path):
    """``stage_count`` works on ``#rework_exhausted`` exactly as on the board.

    The old pre-check matched the raw event with no aggregate, so the same
    condition that a board rule honours found nothing here and the takeover
    never fired.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, STAGE_COUNT_TAKEOVER_RULE, name="takeover"))

    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily"]

    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))

    assert displaced(adapter) == ["lily", "mimi"]
    assert "batch rescue 1" in adapter.prompt_calls[1]["text"]


def test_a_refused_takeover_spends_nothing_and_keeps_the_fuse_closed(tmp_path):
    """A takeover that never landed must not look like one that did.

    The old code opened the new batch and set ``escalated`` BEFORE dispatching,
    so a permanently refused takeover left the card with a spent one-shot and a
    reopened lane. Now nothing is committed until a receipt proves acceptance.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = RefusingTakeoverAdapter("mimi")
    service, _adapter = make_service(tmp_path, board=board, adapter=adapter)
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily"]

    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))

    # The rescue was attempted and refused: no batch, no spent one-shot, and no
    # queue row left behind.
    assert displaced(adapter) == ["lily", "mimi"]
    assert service.store.get_card_rework(OWNER, CARD) is None
    assert service.store.get_card_escalation(OWNER, CARD) is None
    detail = service.store.list_notices(OWNER)[-1]["detail"]
    assert "dispatch failed" in detail
    assert "will not be retried" in detail

    # The original lane stays closed: another return never reaches the
    # implementer again.
    board.append(card_id=CARD, revision=4, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter).count("lily") == 1

    # A person intervening still recovers the card.
    board.append(
        card_id=CARD, revision=5, from_stage="changes_requested", to_stage="working",
        round=4, max_rounds=1, actor="human-owner",
    )
    run(service._process_owner(OWNER))
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["baseline"] == 4

    board.append(card_id=CARD, revision=6, to_stage="changes_requested", round=5, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter).count("lily") == 2


def _queue_a_timed_out_takeover(board, service):
    """Exhaust a one-trip budget so ONE rescue is queued, its first attempt
    timing out on the wire. Returns ``(exec_id, idempotency_key)``."""
    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))
    queued = service.store.get_card_escalation(OWNER, CARD)
    assert queued is not None, "a timed-out takeover must stay queued for retry"
    exec_id = str(queued["exec_id"])
    receipt = service.store.get_receipt(exec_id, 0)
    assert receipt is not None and receipt["state"] == "pending_retry"
    return exec_id, str(receipt["idempotency_key"])


def test_a_takeover_first_seen_on_the_durable_feed_commits_its_batch(tmp_path):
    """A rescue that timed out on the wire but really landed is not reordered.

    The durable Run receipt proves the acceptance. Recovered acceptances must
    go through the SAME idempotent commit as live ones: otherwise the batch
    stays closed, the queue row stays alive, and the rescuer's very first
    return orders a SECOND takeover for the same exhaustion.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = TimingOutTakeoverAdapter("mimi")
    feed = RealFeed(tmp_path / "sessions.db")
    service, _adapter = make_service(tmp_path, board=board, feed=feed.store, adapter=adapter)
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    exec_id, key = _queue_a_timed_out_takeover(board, service)

    # The Run behind that timeout DID complete: the feed is the proof.
    feed.add_event(agent_id="mimi", key=key, source="hal", takeover_round=3)
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True and record["baseline"] == 3
    assert service.store.get_card_escalation(OWNER, CARD) is None
    assert service.store.get_exec(OWNER, exec_id)["state"] == "completed"

    # The rescuer resubmits, gets one more return, and gets the REWORK prompt —
    # not a second rescue for an exhaustion that was already answered.
    board.append(card_id=CARD, revision=4, from_stage="changes_requested",
                 to_stage="in_review", round=3, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=5, to_stage="changes_requested",
                 round=4, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))

    takeovers = [call for call in adapter.prompt_calls if "take over" in call["text"]]
    assert len(takeovers) == 1
    assert adapter.prompt_calls[-1]["target_agent"] == "mimi"
    assert "rework card-1" in adapter.prompt_calls[-1]["text"]


def test_a_later_return_never_strands_the_queued_takeover(tmp_path):
    """The retry the closed budget waits for must survive the next return.

    A later return on the same card settled EVERY live execution — including
    the queued rescue — and then reported "awaiting a receipt" from the
    pre-stop snapshot. Nothing was left to retry, so the card sat waiting for a
    prompt that could never come.
    """
    now = [1000.0]
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = TimingOutTakeoverAdapter("mimi")
    service, _adapter = make_service(
        tmp_path, board=board, adapter=adapter, clock=lambda: now[0]
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    exec_id, _key = _queue_a_timed_out_takeover(board, service)

    board.append(card_id=CARD, revision=4, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))

    # Still alive and still the one execution the fused budget holds the card
    # for: the retry is merely waiting for its backoff.
    assert service.store.get_exec(OWNER, exec_id)["state"] == "active"
    assert (service.store.get_card_escalation(OWNER, CARD) or {}).get("exec_id") == exec_id

    now[0] += 120
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True
    assert service.store.get_card_escalation(OWNER, CARD) is None
    assert service.store.get_exec(OWNER, exec_id)["state"] == "completed"


def test_a_receipt_that_outlived_the_crash_still_commits_the_takeover(tmp_path):
    """A crash between the receipt and the commit must not cost a second rescue.

    The dispatched receipt and the batch/one-shot are two writes. If the
    process dies in between, the restart used to advance the already dispatched
    stage and never commit the takeover — leaving a live queue row and an
    unspent one-shot, so the rescuer's very first return ordered ANOTHER rescue
    for the same exhaustion.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = TimingOutTakeoverAdapter("mimi")
    feed = RealFeed(tmp_path / "sessions.db")
    service, _adapter = make_service(
        tmp_path, board=board, feed=feed.store, adapter=adapter
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    exec_id, key = _queue_a_timed_out_takeover(board, service)

    # The Run completed and the recovery pass wrote the dispatched receipt —
    # then the process died BEFORE the batch and the one-shot were committed.
    pending = service.store.get_receipt(exec_id, 0)
    service.store.upsert_receipt(
        exec_id=exec_id,
        stage=0,
        idempotency_key=key,
        kind=pending["kind"],
        target=pending["target"],
        payload=pending["payload"],
        state="dispatched",
        detail="prompt accepted (completed run observed)",
        accepted_round=3,
    )
    assert service.store.get_card_rework(OWNER, CARD) is None
    assert (service.store.get_card_escalation(OWNER, CARD) or {}).get("exec_id") == exec_id

    # Restart on the SAME databases: the dispatched receipt must first repair
    # the takeover it proves, and only then advance the execution.
    feed.add_event(agent_id="mimi", key=key, source="hal", takeover_round=3)
    restarted, _ = make_service(tmp_path, board=board, feed=feed.store, adapter=adapter)
    run(restarted._process_owner(OWNER))

    record = restarted.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True and record["baseline"] == 3
    assert restarted.store.get_card_escalation(OWNER, CARD) is None
    assert restarted.store.get_exec(OWNER, exec_id)["state"] == "completed"

    # The rescuer's first return is ordinary rework, never a second rescue.
    board.append(card_id=CARD, revision=4, from_stage="changes_requested",
                 to_stage="in_review", round=3, max_rounds=1, implementer="mimi")
    run(restarted._process_owner(OWNER))
    board.append(card_id=CARD, revision=5, to_stage="changes_requested",
                 round=4, max_rounds=1, implementer="mimi")
    run(restarted._process_owner(OWNER))

    takeovers = [call for call in adapter.prompt_calls if "take over" in call["text"]]
    assert len(takeovers) == 1
    assert adapter.prompt_calls[-1]["target_agent"] == "mimi"
    assert "rework card-1" in adapter.prompt_calls[-1]["text"]


def test_a_retry_accepted_later_opens_the_batch_where_the_takeover_started(tmp_path):
    """The rescuer's batch starts when the takeover REALLY starts.

    A rescue can sit in backoff while the card takes further returns. Those
    rounds are history the rescuer never lived through; charging them to the
    new batch fused it BEFORE its first remediation shipped (N=1: the first
    return already spent 2 of 1). The start line is the round the card stands
    at when the acceptance lands, not the round frozen when it was queued.
    """
    now = [1000.0]
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = TimingOutTakeoverAdapter("mimi")
    service, _adapter = make_service(
        tmp_path, board=board, adapter=adapter, clock=lambda: now[0]
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    exec_id, _key = _queue_a_timed_out_takeover(board, service)  # queued at round 3

    # While the rescue waits out its backoff, the card takes one more return.
    board.append(card_id=CARD, revision=4, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None
    assert (service.store.get_card_escalation(OWNER, CARD) or {}).get("exec_id") == exec_id

    # The backoff elapses: the retry is accepted while the card stands at 4.
    now[0] += 120
    run(service._process_owner(OWNER))
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True and record["baseline"] == 4

    # The rescuer resubmits and takes its FIRST return: it must receive the
    # rework prompt, not the second-stage fuse.
    board.append(card_id=CARD, revision=5, from_stage="changes_requested",
                 to_stage="in_review", round=4, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=6, to_stage="changes_requested",
                 round=5, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))

    assert adapter.prompt_calls[-1]["target_agent"] == "mimi"
    assert "rework card-1" in adapter.prompt_calls[-1]["text"]
    # ONE takeover execution (its first wire attempt timed out and was retried
    # with the same idempotency key — that is the same rescue, not a second).
    takeover_execs = {
        call["exec_id"] for call in adapter.prompt_calls if "take over" in call["text"]
    }
    assert len(takeover_execs) == 1


@pytest.mark.parametrize("first_landed", [True, False])
def test_same_key_retry_uses_the_run_that_first_accepted(tmp_path, first_landed):
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = RealFeed(tmp_path / "sessions.db")
    now = [1000.0]
    admissions = []

    class Runtime:
        name = "mimi"
        global_config = SimpleNamespace(owner_scope_id=OWNER)
        session_store = feed.store

        async def enqueue_api_text(self, text, *, source, chat_id, idempotency_key,
                                   request_metadata, **_):
            attempt = len(admissions) + 1
            if first_landed or attempt > 1:
                _, accepted, *_ = accept_request(
                    self, request_id=f"rescue-{attempt}", chat_id=chat_id, prompt=text,
                    source=source, request_metadata=request_metadata, request_content=None,
                    idempotency_key=idempotency_key,
                )
            else:
                accepted = None
            admissions.append((request_metadata["hal_takeover_round"], accepted))
            if attempt == 1:
                raise TimeoutError("takeover dispatch timed out")
            return accepted.request_id

    gateway = GatewayDispatchAdapter(SimpleNamespace(
        _runtime_map=lambda: {"mimi": Runtime()}, session_store=feed.store,
    ))

    class TakeoverAdapter(RecordingDispatchAdapter):
        async def dispatch_prompt(self, *, target_agent, text, idempotency_key, exec_id,
                                  stage, takeover_round=None):
            kwargs = dict(target_agent=target_agent, text=text, idempotency_key=idempotency_key,
                          exec_id=exec_id, stage=stage, takeover_round=takeover_round)
            if takeover_round is not None:
                return await gateway.dispatch_prompt(**kwargs)
            return await super().dispatch_prompt(**kwargs)

    adapter = TakeoverAdapter()
    service, _ = make_service(
        tmp_path, board=board, feed=feed.store, adapter=adapter, clock=lambda: now[0],
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))
    exec_id, key = _queue_a_timed_out_takeover(board, service)

    board.append(card_id=CARD, revision=4, to_stage="changes_requested", round=4,
                 max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    now[0] += 120
    run(service._process_owner(OWNER))

    (first_round, first), (retry_round, retry) = admissions
    assert (first_round, retry_round) == (3, 4)
    assert retry.replayed is first_landed
    if first_landed:
        assert first.run_id == retry.run_id
    stored_run = feed.store.get_run_by_request(retry.request_id, owner_id=OWNER, agent_id="mimi")
    assert stored_run["idempotency_key"] == key
    baseline = 3 if first_landed else 4
    assert stored_run["message_context"]["hal_takeover_round"] == baseline
    assert service.store.get_receipt(exec_id, 0)["accepted_round"] == baseline
    assert service.store.get_card_rework(OWNER, CARD)["baseline"] == baseline

    for revision, round_number in enumerate((baseline + 1, baseline + 2), start=5):
        board.append(card_id=CARD, revision=2 * revision, from_stage="changes_requested",
                     to_stage="in_review", round=round_number - 1, max_rounds=1, implementer="mimi")
        run(service._process_owner(OWNER))
        board.append(card_id=CARD, revision=2 * revision + 1, to_stage="changes_requested",
                     round=round_number, max_rounds=1, implementer="mimi")
        run(service._process_owner(OWNER))

    assert [c["target_agent"] for c in adapter.prompt_calls if "rework " in c["text"]] == [
        "lily", "mimi",
    ]
    assert len(admissions) == 2


def test_a_late_receipt_opens_the_batch_where_the_prompt_was_sent(tmp_path):
    """A rescue sent at round 3 keeps round 3 as its start line, however late
    HAL learns that it landed.

    The prompt timed out on the wire but its Run completed; the rescuer
    resubmitted and took its first return before HAL read the receipt. Dating
    the batch from that read handed the rescuer rounds it never lived through:
    with N=1 it received TWO rework prompts (rounds 4 and 5) instead of one.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = TimingOutTakeoverAdapter("mimi")
    feed = RealFeed(tmp_path / "sessions.db")
    service, _adapter = make_service(
        tmp_path, board=board, feed=feed.store, adapter=adapter
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    exec_id, key = _queue_a_timed_out_takeover(board, service)  # sent at round 3

    # The rescuer works, resubmits and takes its first return — all BEFORE HAL
    # reads the terminal receipt of the rescue prompt.
    board.append(card_id=CARD, revision=4, from_stage="changes_requested",
                 to_stage="in_review", round=3, max_rounds=1, implementer="mimi")
    board.append(card_id=CARD, revision=5, to_stage="changes_requested",
                 round=4, max_rounds=1, implementer="mimi")

    feed.add_event(agent_id="mimi", key=key, source="hal", takeover_round=3)
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True
    # The round the prompt was SENT at, not the round the receipt was read at.
    assert record["baseline"] == 3
    assert service.store.get_card_escalation(OWNER, CARD) is None

    # Exactly ONE rework reaches the rescuer: its round-4 return. ("lily" is
    # the single ordinary rework dispatched BEFORE the fuse closed.)
    reworks = [call for call in adapter.prompt_calls if "rework card-1" in call["text"]]
    assert [call["target_agent"] for call in reworks] == ["lily", "mimi"]

    # Its next return is over budget: one complete trip, no more.
    board.append(card_id=CARD, revision=6, to_stage="changes_requested",
                 round=5, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    reworks = [call for call in adapter.prompt_calls if "rework card-1" in call["text"]]
    assert [call["target_agent"] for call in reworks] == ["lily", "mimi"]
    # And the exhaustion produced exactly one rescue in total.
    takeovers = [call for call in adapter.prompt_calls if "take over" in call["text"]]
    assert len({call["exec_id"] for call in takeovers}) == 1


def test_the_accepted_batch_keeps_its_round_through_a_board_blink(tmp_path):
    """Acceptance must not need another board read to know where it starts.

    The retry is accepted while the card stands at round 4, and the very next
    card read blinks. The old commit re-read the card at that moment and, on a
    timeout, permanently pinned the batch to the round it was QUEUED at (3):
    the rescuer's first return at round 5 was then counted as trip 2 and fused
    before a single remediation shipped.
    """
    now = [1000.0]
    board = BlinkingBoard(stages=BUDGET_STAGES)
    adapter = BoardBlinkOnAcceptanceAdapter("mimi", board)
    service, _adapter = make_service(
        tmp_path, board=board, adapter=adapter, clock=lambda: now[0]
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    exec_id, _key = _queue_a_timed_out_takeover(board, service)  # queued at round 3

    # While the rescue waits out its backoff the card takes one more return.
    board.append(card_id=CARD, revision=4, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None

    # The retry is accepted at round 4; the read that follows blinks.
    now[0] += 120
    run(service._process_owner(OWNER))
    board.fail_next_card_read = False  # the outage was momentary

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True
    assert record["baseline"] == 4  # the round the ACCEPTED prompt was sent at

    # The rescuer resubmits and takes its FIRST return at round 5: exactly one
    # rework must reach it, never the second-stage fuse.
    board.append(card_id=CARD, revision=5, from_stage="changes_requested",
                 to_stage="in_review", round=4, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    board.append(card_id=CARD, revision=6, to_stage="changes_requested",
                 round=5, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))

    # "lily" is the single ordinary rework dispatched BEFORE the fuse closed;
    # the rescuer's first return must add exactly one more.
    reworks = [call for call in adapter.prompt_calls if "rework card-1" in call["text"]]
    assert [call["target_agent"] for call in reworks] == ["lily", "mimi"]
    takeovers = [call for call in adapter.prompt_calls if "take over" in call["text"]]
    assert len({call["exec_id"] for call in takeovers}) == 1


@pytest.mark.parametrize("settlement", ["live", "terminal", "previously-settled"])
def test_a_legacy_takeover_opens_the_budget_without_dispatching_twice(tmp_path, settlement):
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = RealFeed(tmp_path / "sessions.db")
    now = [1000.0]

    class LegacyAdapter(TimingOutTakeoverAdapter):
        async def dispatch_prompt(self, **kwargs):
            result = await super().dispatch_prompt(**kwargs)
            if kwargs.get("takeover_round") is not None and result.accepted:
                return DispatchResult(True, False, "old endpoint accepted the Run")
            return result

    adapter = LegacyAdapter("mimi")
    service, _adapter = make_service(
        tmp_path, board=board, feed=feed.store, adapter=adapter, clock=lambda: now[0],
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))
    exec_id, key = _queue_a_timed_out_takeover(board, service)

    revision = 4
    if settlement == "terminal":
        feed.add_event(agent_id="mimi", key=key, source="hal")
        run(service._process_owner(OWNER))
    elif settlement == "live":
        board.append(card_id=CARD, revision=revision, from_stage="changes_requested",
                     to_stage="in_review", round=4, max_rounds=1, implementer="mimi")
        run(service._process_owner(OWNER))
        revision += 1
        now[0] += 120
        run(service._process_owner(OWNER))
    else:
        receipt = service.store.get_receipt(exec_id, 0)
        service.store.upsert_receipt(
            exec_id=exec_id, stage=0, idempotency_key=key, kind="prompt",
            target=receipt["target"], payload=receipt["payload"],
            state="dispatched", detail="old endpoint accepted the Run",
        )
        service.store.advance_exec_if_active(
            owner_id=OWNER, exec_id=exec_id, stage=1, state="completed",
        )

    board.append(card_id=CARD, revision=revision, to_stage="changes_requested",
                 round=4, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["baseline"] == 3 and record["escalated"] is True
    assert service.store.get_card_escalation(OWNER, CARD) is None
    assert service.store.get_exec(OWNER, exec_id)["state"] == "completed"

    board.append(card_id=CARD, revision=revision + 1, to_stage="changes_requested",
                 round=5, max_rounds=1, implementer="mimi")
    run(service._process_owner(OWNER))
    takeovers = [call for call in adapter.prompt_calls if "take over" in call["text"]]
    assert [call["idempotency_key"] for call in takeovers] == [key] * (2 if settlement == "live" else 1)
    assert [call["target_agent"] for call in adapter.prompt_calls if "rework " in call["text"]] == [
        "lily", "mimi",
    ]


def test_a_human_reopen_retires_the_queued_takeover(tmp_path):
    """A human reopening the budget takes the old rescue down with it.

    The queue row belonged to the CLOSED fuse. Left alive, the already
    scheduled execution came back after its backoff, took the card away from
    the human and committed a baseline over the new batch.
    """
    now = [1000.0]
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = TimingOutTakeoverAdapter("mimi")
    service, _adapter = make_service(
        tmp_path, board=board, adapter=adapter, clock=lambda: now[0]
    )
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    exec_id, _key = _queue_a_timed_out_takeover(board, service)

    board.append(card_id=CARD, revision=4, from_stage="changes_requested",
                 to_stage="working", round=3, max_rounds=1, actor="human-owner")
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is False and record["baseline"] == 3
    assert service.store.get_card_escalation(OWNER, CARD) is None
    assert service.store.get_exec(OWNER, exec_id)["state"] == "failed"

    # Long after its backoff the retired rescue still never comes back.
    now[0] += 3600
    run(service._process_owner(OWNER))
    attempts = [call for call in adapter.prompt_calls if call["exec_id"] == exec_id]
    assert len(attempts) == 1
    assert service.store.get_exec(OWNER, exec_id)["state"] == "failed"

    # The human's batch is intact: the next return goes to the implementer and
    # does not re-arm the one-shot.
    board.append(card_id=CARD, revision=5, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))
    assert adapter.prompt_calls[-1]["target_agent"] == "lily"
    assert "rework card-1" in adapter.prompt_calls[-1]["text"]
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is False and record["baseline"] == 3


# --------------------------------------------------------------------- language


def test_the_rework_exhausted_condition_language_compiles():
    """Every board condition and card variable works on the derived event."""
    program = compile_hal(
        'define @@rescue_pool = [@mimi@HASHI4, @kqs@HASHI4].'
        'if #rework_exhausted where [project="Hashi", implementer in @@rescue_pool] then '
        '@mimi@HASHI4 $prompt "card {card_id} spent {round}/{max_rounds} implementer {implementer}".'
    )
    entry = program.workflows[0][0]
    assert entry.event == "#rework_exhausted"
    assert entry.conditions[0].value == "Hashi"
    assert entry.conditions[1].members == ("@mimi@HASHI4", "@kqs@HASHI4")


def test_a_takeover_may_route_to_an_idle_pool():
    program = compile_hal(
        'define @@rescue_pool = [@mimi@HASHI4].'
        'if #rework_exhausted then @idle(@@rescue_pool) $prompt "take over {card_id}".'
    )
    assert program.workflows[0][0].action.idle_team == "@@rescue_pool"


def test_the_derived_event_is_available_and_has_no_agent_source():
    available, reason = event_availability("#rework_exhausted")
    assert available is True and "rework budget" in reason

    result = validate_script(TAKEOVER_RULE)
    assert result["ok"] is True
    assert result["workflows"][0]["entry_available"] is True
    assert result["diagnostics"] == []

    with pytest.raises(HALSyntaxError):
        compile_hal('if @mimi #rework_exhausted then @mimi $prompt "x".')


def test_a_takeover_script_requires_the_board_before_enabling(tmp_path):
    service, _adapter = make_service(tmp_path, board=None)
    rule = make_rule(service, TAKEOVER_RULE)
    with pytest.raises(Exception) as excinfo:
        enable(service, rule)
    assert "whiteboard" in str(excinfo.value)


# --------------------------------------------- escalation state as a condition


# Plan A replacement for the "the rescuer rewrites implementer" convention: the
# lane rule stops matching once the ledger says the card was taken over, and the
# rescued-routing rule starts matching. No board field has to change.
ESCALATED_LANE_RULE = (
    'if #whiteboard_stage where [to_stage="changes_requested", escalated="false"] '
    'then @lily $prompt "rework {card_id}".'
)
ESCALATED_RESCUE_ROUTE_RULE = (
    'if #whiteboard_stage where [to_stage="changes_requested", escalated="true"] '
    'then @mimi@HASHI4 $prompt "the card is under automatic takeover: {card_id}".'
)


def _drive_until_taken_over(board, service, adapter):
    """One in-budget trip to the worker, then the exhaustion that escalates."""
    board.append(card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily"]

    board.append(card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "mimi"]
    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True


def test_escalated_routes_to_the_rescuer_without_rewriting_the_implementer(tmp_path):
    """The Plan A contract: the board keeps saying ``lily`` and mimi still wins.

    Plan B depends on mimi editing the card's ``implementer``. That edit is
    skipped silently if it is ever forgotten, and the card then goes back to the
    original Lane with no error. Here the implementer NEVER changes, yet the
    rework lands on the rescuer because HAL reads its own ledger instead.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, ESCALATED_LANE_RULE, name="lane"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))
    enable(service, make_rule(service, ESCALATED_RESCUE_ROUTE_RULE, name="rescue-route"))

    _drive_until_taken_over(board, service, adapter)

    # Round 4 is inside the rescuer's new batch. The card still names lily as
    # its implementer — the field Plan B would have relied on.
    board.append(card_id=CARD, revision=5, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))

    assert displaced(adapter) == ["lily", "mimi", "mimi"]
    assert "under automatic takeover" in adapter.prompt_calls[-1]["text"]
    assert service.store.list_notices(OWNER)[0]["detail"].count("escalation") == 1


def test_a_rule_that_never_asks_about_escalation_is_unaffected_by_the_key(tmp_path):
    """Compatibility: injecting the key changes nothing for existing scripts.

    The seven live rules do not mention ``escalated``; a takeover must not make
    one of them stop matching, or Plan B's routing would break the day this key
    starts being injected.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, REWORK_RULE, name="rework"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))

    _drive_until_taken_over(board, service, adapter)

    board.append(card_id=CARD, revision=5, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))

    # The untouched rule still fires for the same card, exactly as before.
    assert displaced(adapter) == ["lily", "mimi", "lily"]


def test_the_rescuer_batch_can_still_be_exhausted_and_then_stops(tmp_path):
    """The key never becomes a second fuse: the board's budget still decides."""
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, ESCALATED_LANE_RULE, name="lane"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))
    enable(service, make_rule(service, ESCALATED_RESCUE_ROUTE_RULE, name="rescue-route"))

    _drive_until_taken_over(board, service, adapter)

    board.append(card_id=CARD, revision=5, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "mimi", "mimi"]

    # One trip past the rescuer's batch: the chain stops, no second takeover.
    board.append(card_id=CARD, revision=6, to_stage="changes_requested", round=5, max_rounds=1)
    run(service._process_owner(OWNER))

    assert displaced(adapter) == ["lily", "mimi", "mimi"]
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 2
    assert any("already used" in notice["detail"] for notice in notices)


def test_a_batch_repaired_inside_the_event_routes_that_event_to_the_rescuer(tmp_path):
    """The budget guard may SETTLE a takeover mid-event; matching must see it.

    An older HAL wrote the dispatched receipt and died before committing the
    batch, so the ledger still answers "not taken over" when the card's next
    return arrives. The budget guard repairs that takeover (``escalated`` true,
    baseline 3) before it answers the budget — and the rules used to be matched
    against the state frozen BEFORE that repair. The very return that completed
    the takeover was therefore handed back to the Lane that had just lost the
    card, and the rescuer never received the card it had accepted.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    adapter = TimingOutTakeoverAdapter("mimi")
    feed = RealFeed(tmp_path / "sessions.db")
    service, _adapter = make_service(
        tmp_path, board=board, feed=feed.store, adapter=adapter
    )
    enable(service, make_rule(service, ESCALATED_LANE_RULE, name="lane"))
    enable(service, make_rule(service, TAKEOVER_RULE, name="takeover"))
    enable(service, make_rule(service, ESCALATED_RESCUE_ROUTE_RULE, name="rescue-route"))

    exec_id, key = _queue_a_timed_out_takeover(board, service)
    assert displaced(adapter) == ["lily", "mimi"]

    # The pre-round receipt settled its Run, but the batch was never committed.
    pending = service.store.get_receipt(exec_id, 0)
    service.store.upsert_receipt(
        exec_id=exec_id,
        stage=0,
        idempotency_key=key,
        kind="prompt",
        target=pending["target"],
        payload=pending["payload"],
        state="dispatched",
        detail="old endpoint accepted the Run",
    )
    service.store.advance_exec_if_active(
        owner_id=OWNER, exec_id=exec_id, stage=1, state="completed",
    )
    assert service.store.get_card_rework(OWNER, CARD) is None

    # No feed event replays the receipt: THIS return is what repairs the batch.
    board.append(card_id=CARD, revision=4, to_stage="changes_requested", round=4, max_rounds=1)
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["escalated"] is True and record["baseline"] == 3
    assert service.store.get_card_escalation(OWNER, CARD) is None
    # The repair was made for this event, so this event must route with it.
    assert displaced(adapter) == ["lily", "mimi", "mimi"]
    assert "under automatic takeover" in adapter.prompt_calls[-1]["text"]


# HASHI-Fingerprint: hfp_2be0a5252be64ab7926f74d559236846
