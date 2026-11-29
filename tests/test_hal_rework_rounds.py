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
import sqlite3
import threading

import pytest

from hal import HALSyntaxError, compile_hal, event_availability, validate_script
from hal.dispatch import RecordingDispatchAdapter
from hal.runtime import rework_budget_exhausted, rework_budget_reason
from hal.service import HalService
from hal.store import HalStore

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

    async def post_comment(self, card_id: str, body: str, *, actor: str = "HAL"):
        self.comments.append((card_id, body))
        return True, "comment posted"


class FakeFeed:
    """Minimal Run feed: only the terminal events these tests need."""

    def __init__(self, instance_id=INSTANCE):
        self.instance_id = instance_id
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            """
            CREATE TABLE automation_event_index (
                feed_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT, run_id TEXT, session_id TEXT, kind TEXT,
                created_at TEXT, agent_id TEXT, owner_id TEXT
            );
            CREATE TABLE sessions (session_id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, idempotency_key TEXT, session_id TEXT);
            """
        )

    def _connection(self):
        class _Ctx:
            def __init__(self, conn):
                self.conn = conn

            def __enter__(self):
                return self.conn

            def __exit__(self, *exc):
                return False

        return _Ctx(self._conn)

    def add_event(self, *, agent_id: str, key: str, kind: str = "run.completed") -> None:
        run_id = f"run-{key}"
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id,status) VALUES('s1','idle')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO runs(run_id,idempotency_key,session_id) "
                "VALUES(?,?,'s1')",
                (run_id, key),
            )
            conn.execute(
                "INSERT INTO automation_event_index"
                "(event_id,run_id,session_id,kind,created_at,agent_id,owner_id) "
                "VALUES(?,?,'s1',?,'2026-11-30T00:00:00Z',?,?)",
                (f"evt-{key}", run_id, kind, agent_id, OWNER),
            )


def make_service(tmp_path, *, board, feed=None):
    store = HalStore(tmp_path / "hal" / "hal_v1.sqlite")
    adapter = RecordingDispatchAdapter()
    service = HalService(
        store=store,
        session_store=feed if feed is not None else FakeFeed(),
        dispatch=adapter,
        logger=logging.getLogger("hal.test"),
        whiteboard=board,
    )
    return service, adapter


def make_rule(service, script, name="rule"):
    return service.upsert_rule(owner_id=OWNER, name=name, script=script)[0]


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


def test_hal_own_dispatch_never_reopens_but_a_human_instruction_does(tmp_path):
    """An automation-origin Run is HAL's own traffic; a human Run is not."""
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = FakeFeed()
    service, adapter = make_service(tmp_path, board=board, feed=feed)
    enable(service, make_rule(service, REWORK_RULE))
    _exhaust_two_round_trips(board, service, adapter)

    # HAL's own dispatched Run completes: nothing is reopened.
    feed.add_event(agent_id="lily", key="hal:hx0123456789abcdef:0")
    run(service._process_owner(OWNER))
    assert service.store.get_card_rework(OWNER, CARD) is None

    # A human instruction reaches the card's current implementer: reopen.
    feed.add_event(agent_id="lily", key="session-run-20261130")
    run(service._process_owner(OWNER))

    record = service.store.get_card_rework(OWNER, CARD)
    assert record is not None and record["baseline"] == 4

    board.append(card_id=CARD, revision=8, to_stage="changes_requested", round=5, max_rounds=2)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily", "lily", "lily"]


def test_a_human_instruction_never_inflates_a_healthy_budget(tmp_path):
    """A card still inside its budget is not reopened by an unrelated chat."""
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = FakeFeed()
    service, adapter = make_service(tmp_path, board=board, feed=feed)
    enable(service, make_rule(service, REWORK_RULE))

    board.append(card_id=CARD, revision=1, to_stage="changes_requested", round=2, max_rounds=3)
    run(service._process_owner(OWNER))
    assert displaced(adapter) == ["lily"]

    feed.add_event(agent_id="lily", key="session-run-1")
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
# HASHI-Fingerprint: hfp_2be0a5252be64ab7926f74d559236846
