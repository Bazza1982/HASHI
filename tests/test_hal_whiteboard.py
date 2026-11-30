"""HAL v2 whiteboard stage-transition source.

The board is faked (no network, no live board) but everything else is real: the
compiler, the planner, the SQLite store, the idempotency keys and the runtime
loop. Each test pins one guarantee from the Phase 2 card.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time

import pytest

from hal import compile_hal, HALEvent, entry_matches, resolve_prompt, resolve_role_target
from hal.dispatch import RecordingDispatchAdapter
from hal.event_source import (
    EVENT_WHITEBOARD_STAGE,
    HalTrigger,
    SOURCE_WHITEBOARD,
    whiteboard_event_trigger,
)
from hal.runtime import halted_execs_for, plan_for_trigger, whiteboard_halt_reason
from hal.service import HalService
from hal.store import HalStore

OWNER = "user:7"
CARD = "card-1"


class FakeBoard:
    """Stand-in for :class:`hal.whiteboard.WhiteboardClient`."""

    base_url = "http://board.test"

    def __init__(
        self, stages=None, *, comment_ok=True, stages_error=None,
        comment_raises=False, card_raises=False,
    ):
        self.events: list[dict] = []
        self.head = 0
        self.comments: list[tuple[str, str]] = []
        self.comment_calls = 0
        self.stage_calls = 0
        self.card_calls = 0
        self.gap = None
        self._cards: dict[str, dict] = {}
        self._stages = stages or {}
        self._comment_ok = comment_ok
        self._stages_error = stages_error
        self._comment_raises = comment_raises
        self._card_raises = card_raises
        # The real board dedupes comments on the idempotency key it is given.
        self.comment_keys: list[str | None] = []
        self._seen_comment_keys: set[str] = set()
        # Number of upcoming comments whose answer is lost AFTER the board
        # already wrote them (the write succeeded, the response did not).
        self._lost_receipts = 0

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
            "at": "2026-11-28T00:00:00Z",
        }
        event.update(fields)
        self.events.append(event)
        # The card's own current projection, exactly like the board's decorated
        # card: a fused transition lands on a halted-category stage.
        self._cards[event["card_id"]] = {
            "id": event["card_id"],
            "project": event.get("project") or "Hashi",
            "stage": event.get("to_stage") or "",
            "stage_category": event.get("category") or "active",
            "round": event.get("round"),
            "max_rounds": event.get("max_rounds"),
            "status": event.get("status") or "",
            # The real board decorates every card with its own revision.
            "revision": event.get("revision"),
            # ...and with the divider fields, so a role target can be re-checked
            # against the card that exists NOW (not only the snapshot).
            "implementer": event.get("implementer") or "",
            "reviewer": event.get("reviewer") or "",
            "tester": event.get("tester") or "",
        }
        return event

    async def fetch_events(self, after: int, limit: int = 200, *, card_id: str = ""):
        pending = [
            e
            for e in self.events
            if e["seq"] > after and (not card_id or e["card_id"] == card_id)
        ]
        page = pending[:limit]
        return {
            "events": page,
            "next_cursor": page[-1]["seq"] if page else after,
            "has_more": len(pending) > limit,
            "gap": self.gap,
        }

    def set_card(self, card_id: str, **fields) -> None:
        """Set the card's current projection without emitting a transition.

        This is what a pruned event window looks like to a consumer: the card
        moved, but the transition document is gone.
        """
        card = self._cards.setdefault(card_id, {"id": card_id, "project": "Hashi"})
        card.update(fields)

    async def head_seq(self) -> int:
        return self.head

    async def card(self, card_id: str):
        self.card_calls += 1
        if self._card_raises:
            raise RuntimeError("board exploded reading a card")
        card = self._cards.get(card_id)
        if card is None:
            raise RuntimeError(f"card {card_id} not found")
        return dict(card)

    async def cards(self):
        return {card_id: dict(card) for card_id, card in self._cards.items()}

    async def stages(self, project: str = ""):
        self.stage_calls += 1
        if self._stages_error is not None:
            raise self._stages_error
        return self._stages

    def set_comment_ok(self, ok: bool) -> None:
        """Let a test model the board refusing and then answering again."""
        self._comment_ok = ok

    def lose_next_receipts(self, count: int = 1) -> None:
        """Write the next comment(s) but throw the ANSWER away.

        This is the failure the notice retry exists for: the board committed
        the comment, the caller never learned it, and a retry must land on the
        SAME key so the board drops the duplicate.
        """
        self._lost_receipts = int(count)

    async def post_comment(
        self, card_id: str, body: str, *, actor: str = "HAL",
        idempotency_key: str | None = None,
    ):
        self.comment_calls += 1
        if self._comment_raises:
            raise RuntimeError("board exploded")
        if not self._comment_ok:
            return False, "board unreachable"
        self.comment_keys.append(idempotency_key)
        if idempotency_key is not None:
            if idempotency_key in self._seen_comment_keys:
                # Same key, same comment: the board answers success and writes
                # nothing new, exactly like the real idempotency table.
                return True, "comment posted"
            self._seen_comment_keys.add(idempotency_key)
        self.comments.append((card_id, body))
        if self._lost_receipts > 0:
            self._lost_receipts -= 1
            return False, "timed out waiting for the board"
        return True, "comment posted"


class FakeFeed:
    """The Run feed is not under test here; it stays empty."""

    def __init__(self, instance_id="TESTINST"):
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
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, idempotency_key TEXT, session_id TEXT, source TEXT DEFAULT '', message_context_json TEXT DEFAULT '{}');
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
        """Commit one real terminal Run event for the given idempotency key."""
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
                "VALUES(?,?,'s1',?,'2026-11-28T00:00:00Z',?,?)",
                (f"evt-{key}", run_id, kind, agent_id, OWNER),
            )


class FakePeer:
    def __init__(self):
        self.prompts: list[tuple[str, str, str, str]] = []

    async def dispatch_prompt(self, instance, agent, text, key):
        from hal.dispatch import DispatchResult

        self.prompts.append((instance, agent, text, key))
        return DispatchResult(True, False, f"Run accepted on @{instance.upper()}")

    async def terminal_event(self, instance, agent, key):
        return None


class ManualClock:
    """Deterministic clock for the bounded prompt-retry backoff."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_service(tmp_path, *, board=None, peer=None, feed=None, clock=None, adapter=None):
    store = HalStore(tmp_path / "hal" / "hal_v1.sqlite")
    adapter = adapter if adapter is not None else RecordingDispatchAdapter()
    service = HalService(
        store=store,
        session_store=feed if feed is not None else FakeFeed(),
        dispatch=adapter,
        logger=logging.getLogger("hal.test"),
        peer=peer,
        whiteboard=board,
        clock=clock,
    )
    return service, adapter


TEST_CANVAS = "test-canvas"


def make_rule(service, script, name="rule"):
    rule = service.upsert_rule(
        owner_id=OWNER, name=name, script=script,
        canvas_id=TEST_CANVAS, node_id=f"node-{name}",
    )[0]
    service.activate_canvas(OWNER, TEST_CANVAS)
    return rule


def enable(service, rule):
    """Enable through the async path: the board baseline read is awaited."""
    return run(service.enable_rule(owner_id=OWNER, rule_id=rule["rule_id"]))


def run(coro):
    return asyncio.run(coro)


REVIEW_RULE = (
    'if #whiteboard_stage where [project="Hashi", to_stage="in_review"] then '
    '@{reviewer} $prompt "PR {pr_url} HEAD {head_sha} on {card_id} '
    'round {round}/{max_rounds} ({from_stage}->{to_stage}) next: {next_step}".'
)

# One two-stage chain: the board transition asks the reviewer, and the
# reviewer's Run completion asks the implementer to fix what came back.
CHAIN_RULE = (
    'if #whiteboard_stage where [to_stage="in_review"] then '
    '@{reviewer} $prompt "review {card_id}";'
    'if @agent_any #turn_finish then @{implementer} $prompt "fix {card_id}".'
)


# --------------------------------------------------------------- language


def test_custom_stage_names_need_no_code_change():
    """A board that invents stage keys still matches: they are author data."""
    program = compile_hal(
        'if #whiteboard_stage where [to_stage="waiting_for_legal_review"] then '
        '@{tester} $prompt "please test {card_id}".'
    )
    rule = program.workflows[0][0]
    event = HALEvent(
        EVENT_WHITEBOARD_STAGE,
        context={"to_stage": "waiting_for_legal_review", "card_id": "c9"},
    )
    assert entry_matches(rule, event)
    assert not entry_matches(
        rule, HALEvent(EVENT_WHITEBOARD_STAGE, context={"to_stage": "in_review"})
    )
    # A declared condition the event does not carry never matches.
    assert not entry_matches(rule, HALEvent(EVENT_WHITEBOARD_STAGE, context={}))


def test_role_target_and_variables_render_from_the_card():
    rule = compile_hal(REVIEW_RULE).workflows[0][0]
    context = {
        "card_id": CARD,
        "reviewer": "yun@hashi6",
        "pr_url": "https://x/1",
        "head_sha": "abc123",
        "round": 2,
        "max_rounds": 3,
        "from_stage": "working",
        "to_stage": "in_review",
        "next_step": "review it",
    }
    assert resolve_role_target(rule.action, context=context) == "@yun@hashi6"
    assert resolve_prompt(rule.action, agent_trigger=None, context=context) == (
        "PR https://x/1 HEAD abc123 on card-1 round 2/3 (working->in_review) next: review it"
    )
    # A bare name is qualified as an @name spec; an empty role is not invented.
    assert resolve_role_target(
        rule.action, context={"reviewer": "may"}
    ) == "@may"
    assert resolve_role_target(rule.action, context={}) == ""


@pytest.mark.parametrize(
    "script",
    [
        'if #whiteboard_stage where [nonsense="x"] then /x.',
        'if #whiteboard_stage where [project=Hashi] then /x.',
        'if #reboot_ok where [project="Hashi"] then /x.',
        'if #whiteboard_stage then @{boss} $prompt "x".',
        'if #whiteboard_stage then @{reviewer} $prompt "{unknown_var}".',
        'if @lily #whiteboard_stage then @lily $prompt "x".',
        'if #reboot_ok then @{reviewer} $prompt "x".',
    ],
)
def test_whiteboard_syntax_errors_are_explicit(script):
    from hal import HALSyntaxError

    with pytest.raises(HALSyntaxError):
        compile_hal(script)


def test_non_context_prompts_keep_braces_literal():
    """v0.1 rules are unchanged: braces are text when there is no card."""
    program = compile_hal('if #reboot_ok then @lily $prompt "template {literal} stays".')
    action = program.workflows[0][0].action
    assert resolve_prompt(action, agent_trigger=None) == "template {literal} stays"


# ----------------------------------------------------------------- runtime


def test_halt_reasons_cover_fuse_gate_budget_and_category():
    def trigger(**context):
        return HalTrigger(
            event=EVENT_WHITEBOARD_STAGE,
            agent_identity=None,
            feed_event_id="c:rev:1",
            feed_kind="whiteboard.stage",
            run_idempotency_key=None,
            automation_origin=False,
            feed_cursor=1,
            source=SOURCE_WHITEBOARD,
            context={"card_id": CARD, **context},
        )

    assert whiteboard_halt_reason(trigger(fused=True, reason="round fuse")) == "round fuse"
    assert "halted" in whiteboard_halt_reason(trigger(category="halted", to_stage="blocked"))
    assert "human decision" in whiteboard_halt_reason(trigger(human_gate=True, to_stage="merged"))
    # A bare round/max_rounds pair is NOT a stop by itself: the board decides
    # whether a move spends a rework round, and a forward move at the boundary
    # is legal.
    assert whiteboard_halt_reason(trigger(round=3, max_rounds=3)) is None
    # A feed trigger is never halted by board rules.
    feed = HalTrigger(
        event="#turn_finish", agent_identity="@lily@x", feed_event_id="e1",
        feed_kind="run.completed", run_idempotency_key=None, automation_origin=False,
    )
    assert whiteboard_halt_reason(feed) is None


def test_whiteboard_baseline_uses_the_board_cursor_not_the_feed_cursor():
    rule_row = {
        "rule_id": "r1",
        "revision": 1,
        "name": "r",
        "enabled": True,
        "enable_cursor": 100,     # feed baseline is far ahead
        "wb_enable_cursor": 5,    # board baseline is behind the event
        "program": compile_hal(REVIEW_RULE),
    }
    trigger = whiteboard_event_trigger(
        {"card_id": CARD, "revision": 1, "seq": 6, "to_stage": "in_review", "project": "Hashi"}
    )
    creates, _, _ = plan_for_trigger(trigger, [rule_row], [], [], set())
    assert len(creates) == 1  # 6 > 5 even though 6 <= 100

    older = whiteboard_event_trigger(
        {"card_id": CARD, "revision": 1, "seq": 5, "to_stage": "in_review", "project": "Hashi"}
    )
    creates, _, _ = plan_for_trigger(older, [rule_row], [], [], set())
    assert creates == []  # at or below the board baseline never replays


def test_halted_execs_only_match_the_same_card():
    execs = [
        {"exec_id": "e1", "state": "active", "context_blob": '{"card_id": "card-1"}'},
        {"exec_id": "e2", "state": "active", "context_blob": '{"card_id": "card-2"}'},
        {"exec_id": "e3", "state": "completed", "context_blob": '{"card_id": "card-1"}'},
    ]
    trigger = whiteboard_event_trigger(
        {"card_id": "card-1", "revision": 2, "seq": 9, "fused": True, "to_stage": "blocked"}
    )
    halts = halted_execs_for(trigger, execs)
    assert [halt.exec_id for halt in halts] == ["e1"]


# ----------------------------------------------------------------- service


def test_enable_never_replays_board_history(tmp_path):
    board = FakeBoard()
    board.append(card_id=CARD, revision=1)  # happened before HAL was enabled
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)

    enable(service, rule)
    assert service.store.get_wb_cursor(OWNER) >= 1
    run(service._process_owner(OWNER))
    assert adapter.prompt_calls == []

    board.append(card_id=CARD, revision=2)
    run(service._process_owner(OWNER))
    assert len(adapter.prompt_calls) == 1


def test_rule_enabled_later_uses_its_own_board_baseline(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    first = make_rule(service, REVIEW_RULE, name="first")
    enable(service, first)
    board.append(card_id=CARD, revision=1)  # committed BEFORE the second rule

    second = make_rule(
        service,
        'if #whiteboard_stage where [to_stage="in_review"] then @lily $prompt "second {card_id}".',
        name="second",
    )
    enable(service, second)
    run(service._process_owner(OWNER))

    # Only the rule that saw the transition after its own enable fires.
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]

    board.append(card_id=CARD, revision=2)
    run(service._process_owner(OWNER))

    targets = [call["target_agent"] for call in adapter.prompt_calls]
    assert targets.count("lily") == 1
    assert targets == ["may", "may", "lily"]


def test_same_card_revision_dispatches_once(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=3)

    run(service._process_owner(OWNER))
    run(service._process_owner(OWNER))
    # Re-deliver the very same transition by rewinding the cursor: the
    # (rule, card, revision) identity must swallow it.
    service.store.set_wb_cursor(OWNER, 0)
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    assert len(service.store.list_execs(OWNER)) == 1


def test_prompt_carries_card_context_and_routes_to_the_reviewer(tmp_path):
    board = FakeBoard()
    peer = FakePeer()
    service, adapter = make_service(tmp_path, board=board, peer=peer)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(
        card_id=CARD, revision=4, round=2, pr_url="https://x/9",
        head_sha="deadbeef", reviewer="yun@hashi6",
    )

    run(service._process_owner(OWNER))

    # The card names a remote instance, so the existing peer channel carries it.
    assert adapter.prompt_calls == []
    assert len(peer.prompts) == 1
    instance, agent, text, key = peer.prompts[0]
    assert (instance, agent) == ("hashi6", "yun")
    assert "https://x/9" in text and "deadbeef" in text and "round 2/3" in text
    assert key.startswith("hal:")


def test_local_reviewer_uses_the_local_dispatch_path(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=5, reviewer="may")

    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    assert adapter.prompt_calls[0]["target_agent"] == "may"


def test_missing_reviewer_fails_honestly_instead_of_guessing(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=6, reviewer="")

    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    execs = service.store.list_execs(OWNER)
    assert execs[0]["state"] == "failed"
    assert "no value on card" in (execs[0]["detail"] or "")


def test_fused_transition_stops_the_chain_and_notifies(tmp_path):
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    # Two stages: the first dispatch leaves the execution waiting for the
    # implementer's turn, so there is a live chain for the fuse to stop.
    rule = make_rule(
        service,
        'if #whiteboard_stage where [to_stage="in_review"] then '
        '@{reviewer} $prompt "review {card_id}";'
        'if @agent_any #turn_finish then @{implementer} $prompt "fix {card_id}".',
        name="chain",
    )
    enable(service, rule)
    board.append(card_id=CARD, revision=1)
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))

    board.append(
        card_id=CARD, revision=2, fused=True,
        reason="Round 4 exceeded max_rounds 3; the card was fused into blocked.",
    )
    run(service._process_owner(OWNER))

    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    assert notices[0]["kind"] == "halted"
    assert "max_rounds" in notices[0]["detail"]
    assert board.comments and "HAL" in board.comments[0][1]
    # The stop is reported once, not once per pass.
    run(service._process_owner(OWNER))
    assert len(service.store.list_notices(OWNER)) == 1


def test_human_gate_stage_stops_and_notifies(tmp_path):
    board = FakeBoard(
        stages={"merged": {"key": "merged", "human_gate": True}, "in_review": {"key": "in_review"}}
    )
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(
        service,
        'if #whiteboard_stage where [to_stage="merged"] then @{reviewer} $prompt "merge it".',
    )
    enable(service, rule)
    board.append(card_id=CARD, revision=7, to_stage="merged", status="done")

    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1 and "human decision" in notices[0]["detail"]


def test_human_gate_move_without_automation_is_silent(tmp_path):
    """A gated transition no rule would automate must not raise a stop notice."""
    board = FakeBoard(stages={"merged": {"key": "merged", "human_gate": True}})
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)  # only matches to_stage=in_review
    enable(service, rule)
    board.append(card_id=CARD, revision=20, to_stage="merged")

    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    assert service.store.list_notices(OWNER) == []
    assert board.comments == []


def test_fuse_without_a_live_chain_is_still_reported(tmp_path):
    """The board fusing a card is always worth telling the humans about."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(
        card_id=CARD, revision=21, fused=True, to_stage="blocked", category="halted",
        reason="Round 4 exceeded max_rounds 3; the card was fused into blocked.",
    )

    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1 and "max_rounds" in notices[0]["detail"]


def test_exhausted_rework_budget_stops_but_a_forward_move_is_legal(tmp_path):
    board = FakeBoard(
        stages={
            "in_review": {"key": "in_review", "counts_round": False},
            "changes_requested": {"key": "changes_requested", "counts_round": True},
        }
    )
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(
        service,
        'if #whiteboard_stage where [to_stage="in_review"] then @lily $prompt "review {card_id}".'
        'if #whiteboard_stage where [to_stage="changes_requested"] then '
        '@lily $prompt "rework {card_id}".',
    )
    enable(service, rule)

    # A forward move into review at the budget boundary is legal and dispatches.
    board.append(card_id=CARD, revision=30, to_stage="in_review", round=1, max_rounds=1)
    run(service._process_owner(OWNER))
    assert len(adapter.prompt_calls) == 1
    assert service.store.list_notices(OWNER) == []

    # max_rounds=1 buys ONE complete round trip: the first return (round 2)
    # still dispatches the remediation.
    board.append(card_id=CARD, revision=31, to_stage="changes_requested", round=2, max_rounds=1)
    run(service._process_owner(OWNER))
    assert len(adapter.prompt_calls) == 2
    assert service.store.list_notices(OWNER) == []

    # Only the SECOND return (round 3, trip 2 of a 1-trip budget) is refused.
    board.append(card_id=CARD, revision=32, to_stage="changes_requested", round=3, max_rounds=1)
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 2
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1 and "refusing another rework cycle" in notices[0]["detail"]


def test_unreadable_stage_table_refuses_to_auto_advance(tmp_path):
    board = FakeBoard(stages_error=RuntimeError("board down"))
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=9)

    run(service._process_owner(OWNER))

    assert adapter.prompt_calls == []
    assert "stage table unavailable" in service.store.list_notices(OWNER)[0]["detail"]


def test_notice_delivery_failure_is_recorded_not_hidden(tmp_path):
    board = FakeBoard(comment_ok=False)
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=10, fused=True)

    run(service._process_owner(OWNER))

    notices = service.store.list_notices(OWNER)
    assert notices and notices[0]["delivered"].startswith("not delivered")


def test_a_broken_comment_endpoint_cannot_hide_the_stop(tmp_path):
    """The stop is recorded first; only delivery is allowed to fail."""
    board = FakeBoard(comment_raises=True)
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=40, fused=True)

    run(service._process_owner(OWNER))

    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    assert notices[0]["delivered"].startswith("not delivered: RuntimeError")


def test_status_reports_the_board_event_unavailable_without_a_board(tmp_path):
    service, _adapter = make_service(tmp_path, board=None)
    availability = service.status()["event_availability"]["#whiteboard_stage"]
    assert availability["available"] is False
    assert "no whiteboard endpoint" in availability["source"]

    with_board, _ = make_service(tmp_path / "b", board=FakeBoard())
    assert with_board.status()["event_availability"]["#whiteboard_stage"]["available"] is True


def test_a_board_outage_must_not_block_disabling_a_rule(tmp_path):
    """Stopping automation has to work even when the board is unreachable."""
    board = FakeBoard()
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)

    async def unreachable():
        raise RuntimeError("board is down")

    board.head_seq = unreachable  # type: ignore[assignment]
    service.set_enabled(owner_id=OWNER, rule_id=rule["rule_id"], enabled=False)

    # SQLite stores the flag as 0/1, so compare truthiness rather than identity.
    assert not service.store.get_rule(OWNER, rule["rule_id"])["enabled"]
    # Re-enabling during the same outage still fails honestly (no baseline).
    with pytest.raises(Exception):
        enable(service, rule)


def test_whiteboard_rule_refuses_enable_without_a_board(tmp_path):
    service, _adapter = make_service(tmp_path, board=None)
    rule = make_rule(service, REVIEW_RULE)
    with pytest.raises(Exception) as excinfo:
        enable(service, rule)
    assert "whiteboard" in str(excinfo.value)


def test_whiteboard_cursor_does_not_move_the_run_feed_cursor(tmp_path):
    board = FakeBoard()
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)
    enable(service, rule)
    feed_cursor = service.store.get_cursor(OWNER)
    board.append(card_id=CARD, revision=11)

    run(service._process_owner(OWNER))

    assert service.store.get_cursor(OWNER) == feed_cursor
    assert service.store.get_wb_cursor(OWNER) == board.head
# HASHI-Fingerprint: hfp_7dd66c5efd3d4871b17aabe563f385ae

# ------------------------------------------- the board's stop beats the feed


def test_a_finished_reviewer_cannot_dispatch_into_a_card_the_board_froze(tmp_path):
    """The Run feed is read first; the board's stop must still win.

    Reproduces the review's case: one pass carries the reviewer's completion
    (Run feed) AND the board fusing the card. Before the dispatch choke point
    the remediation went out first and the stop was only processed afterwards.
    """
    board = FakeBoard()
    feed = FakeFeed()
    service, adapter = make_service(tmp_path, board=board, feed=feed)
    rule = make_rule(service, CHAIN_RULE)
    enable(service, rule)

    board.append(card_id=CARD, revision=1)
    run(service._process_owner(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))

    # The board fuses the card, and the reviewer's Run finishes, before the
    # next pass reads either source.
    board.append(
        card_id=CARD, revision=2, fused=True, to_stage="blocked", category="halted",
        reason="Round 4 exceeded max_rounds 3; the card was fused into blocked.",
    )
    feed.add_event(agent_id="may", key=adapter.prompt_calls[0]["idempotency_key"])

    run(service._process_owner(OWNER))

    # No remediation was dispatched after the stop.
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))


def test_a_pruned_window_resumes_from_the_card_not_the_feed(tmp_path):
    """A missed stop cannot be replayed: the card's current state governs."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CHAIN_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=1)
    run(service._process_owner(OWNER))
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))

    # The fuse happened inside the pruned window: no transition document is
    # deliverable any more, only the card's current stage.
    board.set_card(CARD, stage="blocked", stage_category="halted")
    board.gap = {"after": 1, "until": 1, "skipped": 1}

    run(service._process_owner(OWNER))

    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    notices = service.store.list_notices(OWNER)
    assert notices and "halted stage" in notices[0]["detail"]


def test_an_exhausted_rework_budget_settles_the_live_chain(tmp_path):
    """A stop judged from the stage table must settle executions, not only notify."""
    board = FakeBoard(
        stages={
            "in_review": {"key": "in_review", "counts_round": False},
            "changes_requested": {"key": "changes_requested", "counts_round": True},
        }
    )
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CHAIN_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=1, round=1, max_rounds=1, to_stage="in_review")
    run(service._process_owner(OWNER))
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))

    # The one complete round trip this budget buys is dispatched normally.
    board.append(
        card_id=CARD, revision=2, to_stage="changes_requested", round=2, max_rounds=1,
    )
    run(service._process_owner(OWNER))
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))
    assert service.store.list_notices(OWNER) == []

    # The return after it is over budget and settles the live chain.
    board.append(
        card_id=CARD, revision=3, to_stage="changes_requested", round=3, max_rounds=1,
    )
    run(service._process_owner(OWNER))

    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1 and "refusing another rework cycle" in notices[0]["detail"]


BUDGET_STAGES = {
    "in_review": {"key": "in_review", "counts_round": False},
    "changes_requested": {"key": "changes_requested", "counts_round": True},
}


def test_a_reviewer_finish_cannot_dispatch_into_an_exhausted_rework_card(tmp_path):
    """The review's first case: the Run feed is read before the board.

    The reviewer completes in the same pass in which the board records the
    rework move that spends one trip TOO MANY. Before the pre-dispatch check
    used the SAME budget rule as the transition guard, the remediation reached
    the implementer and only then did the stop appear. Now nothing is
    dispatched, the live chain is settled and the stop is reported exactly once.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = FakeFeed()
    service, adapter = make_service(tmp_path, board=board, feed=feed)
    rule = make_rule(service, CHAIN_RULE)
    enable(service, rule)

    # Round 3 of max_rounds=2: both complete round trips are already spent, so
    # this forward move is at the budget boundary and still legal.
    board.append(
        card_id=CARD, revision=1, to_stage="in_review", round=3, max_rounds=2,
    )
    run(service._process_owner(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]

    # Same pass: the reviewer finishes AND the board records the THIRD return,
    # which is one round trip past what a budget of 2 buys.
    board.append(
        card_id=CARD, revision=2, from_stage="in_review",
        to_stage="changes_requested", round=4, max_rounds=2, category="active",
    )
    feed.add_event(agent_id="may", key=adapter.prompt_calls[0]["idempotency_key"])

    run(service._process_owner(OWNER))

    # No remediation was dispatched after the budget ran out.
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1
    assert "refusing another rework cycle" in notices[0]["detail"]
    # The humans hear it on the card, and the same stop seen later by the
    # event is not reported a second time.
    assert len(board.comments) == 1
    assert "refusing another rework cycle" in board.comments[0][1]


def test_a_pruned_budget_transition_stops_from_the_card(tmp_path):
    """The review's second case: the budget move fell out of the window.

    Only the card's current projection is readable. The post-gap resync must
    apply the same rework-budget rule, settle the chain and report the stop
    instead of walking on and dispatching the remediation.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CHAIN_RULE)
    enable(service, rule)
    board.append(
        card_id=CARD, revision=1, to_stage="in_review", round=1, max_rounds=2,
    )
    run(service._process_owner(OWNER))
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))

    # The board recorded a return PAST the budget inside the pruned window:
    # no transition document is deliverable any more (round 4 is the third
    # round trip, one more than a budget of 2 buys).
    board.set_card(
        CARD, stage="changes_requested", stage_category="active",
        round=4, max_rounds=2,
    )
    board.gap = {"after": 1, "until": 1, "skipped": 1}

    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]
    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1 and "refusing another rework cycle" in notices[0]["detail"]


def test_a_forward_stage_at_the_budget_boundary_still_dispatches(tmp_path):
    """The budget rule must not be a blanket ``round >= max_rounds``.

    A card sitting on a forward stage at the boundary spends no round, so the
    reviewer's completion still reaches the implementer. Only a rework stage
    the board marks ``counts_round`` stops the chain.
    """
    board = FakeBoard(stages=BUDGET_STAGES)
    feed = FakeFeed()
    service, adapter = make_service(tmp_path, board=board, feed=feed)
    rule = make_rule(service, CHAIN_RULE)
    enable(service, rule)
    board.append(
        card_id=CARD, revision=1, to_stage="in_review", round=1, max_rounds=1,
    )
    run(service._process_owner(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]

    feed.add_event(agent_id="may", key=adapter.prompt_calls[0]["idempotency_key"])
    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may", "lily"]
    assert service.store.list_notices(OWNER) == []


def test_an_unreadable_stage_table_settles_the_live_chain(tmp_path):
    """Not knowing whether a gate applies must stop the chain, not leave it live."""
    board = FakeBoard()
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CHAIN_RULE)
    enable(service, rule)
    board.append(card_id=CARD, revision=1)
    run(service._process_owner(OWNER))
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))

    board._stages_error = RuntimeError("board down")
    board.append(card_id=CARD, revision=2)
    run(service._process_owner(OWNER))

    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    notices = service.store.list_notices(OWNER)
    assert notices and "stage table unavailable" in notices[0]["detail"]


def test_a_hot_added_human_gate_is_never_served_from_a_stale_table():
    """Gates are decided from the live table; a cached copy would bypass one."""
    from hal.whiteboard import WhiteboardClient

    client = WhiteboardClient("http://board.test")
    calls = {"n": 0}

    async def fake_request(method, path, **kwargs):
        calls["n"] += 1
        return {
            "workflow": {
                "stages": [
                    {"key": "merged", "human_gate": calls["n"] > 1},
                    {"key": "in_review", "human_gate": False},
                ]
            }
        }

    client._request = fake_request  # type: ignore[assignment]
    first = asyncio.run(client.stages("Hashi"))
    second = asyncio.run(client.stages("Hashi"))

    assert first["merged"]["human_gate"] is False
    assert second["merged"]["human_gate"] is True
    assert calls["n"] == 2


def test_enabling_a_whiteboard_rule_never_blocks_the_event_loop(tmp_path):
    """The board baseline read is awaited, so other loop work keeps running."""
    board = FakeBoard()
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_head_seq():
        started.set()
        await release.wait()
        return 0

    board.head_seq = slow_head_seq  # type: ignore[assignment]

    async def scenario():
        began = time.monotonic()
        task = asyncio.create_task(
            service.enable_rule(owner_id=OWNER, rule_id=rule["rule_id"])
        )
        await asyncio.wait_for(started.wait(), timeout=8)
        # Reaching the board at all proves the read was awaited: a synchronous
        # read would have held the loop for its whole duration first.
        reached_after = time.monotonic() - began
        progressed = asyncio.Event()

        async def other_work():
            progressed.set()

        await asyncio.wait_for(asyncio.create_task(other_work()), timeout=1)
        assert progressed.is_set()      # the loop is free mid-read
        assert not task.done()          # the enable really is waiting on the board
        release.set()
        await task
        return reached_after, service.store.get_rule(OWNER, rule["rule_id"])["enabled"]

    reached_after, enabled = asyncio.run(scenario())
    assert enabled
    assert reached_after < 2.0


def test_a_sync_enable_refuses_to_read_the_board(tmp_path):
    """The blocking path is gone: callers must use the async enable."""
    board = FakeBoard()
    service, _adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, REVIEW_RULE)

    with pytest.raises(Exception) as excinfo:
        service.set_enabled(owner_id=OWNER, rule_id=rule["rule_id"], enabled=True)

    assert "enable_rule" in str(excinfo.value)
    assert not service.store.get_rule(OWNER, rule["rule_id"])["enabled"]
# ------------------------------------------------ Phase 3b review regressions

BATCH_RULE = (
    "define @@qa = [@ajiao, @mimi].\n"
    'if #whiteboard_stage where [project="Hashi", to_stage="merged", stage_count>=4] '
    'then @idle(@@qa) $prompt "batch {stage_count}: {batch_cards}".'
)

GATED_STAGES = {"merged": {"key": "merged", "human_gate": True}}


def merged_batch_service(tmp_path, *, adapter=None, clock=None):
    board = FakeBoard(stages=GATED_STAGES)
    service, adapter = make_service(
        tmp_path,
        board=board,
        clock=clock,
        adapter=adapter if adapter is not None else RecordingDispatchAdapter(),
    )
    rule = make_rule(service, BATCH_RULE, name="batch")
    enable(service, rule)
    return board, service, adapter, rule


def enter_merged(board, service, *card_ids, start=1):
    """Move each card into merged and let HAL process that transition."""
    for offset, card_id in enumerate(card_ids):
        board.append(
            card_id=card_id,
            revision=start + offset,
            to_stage="merged",
            status="done",
        )
        run(service._process_owner(OWNER))


def batch_receipts(service, rule):
    return service.store.list_batch_receipts(OWNER, rule["rule_id"], 0)


def test_a_batch_rule_observes_a_human_gated_stage_and_still_dispatches(tmp_path):
    """Four merged cards must reach the batch test, gate or no gate.

    The gate governs who may MOVE a card into ``merged``; a rule that only counts
    the cards already standing there advances nothing, so it cannot jump it.
    """
    board, service, adapter, _rule = merged_batch_service(tmp_path)

    enter_merged(board, service, "c1", "c2", "c3")
    assert adapter.prompt_calls == []

    enter_merged(board, service, "c4", start=4)

    assert len(adapter.prompt_calls) == 1
    call = adapter.prompt_calls[0]
    assert call["target_agent"] == "ajiao"
    assert "batch 4:" in call["text"]
    assert service.store.list_notices(OWNER) == []  # observing is not a stop


def test_a_gated_stage_still_stops_a_live_chain(tmp_path):
    """The observer exemption never turns the gate off for advancing rules."""
    board = FakeBoard(
        stages={"merged": {"key": "merged", "human_gate": True},
                "in_review": {"key": "in_review"}}
    )
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(service, CHAIN_RULE, name="chain")
    enable(service, rule)
    board.append(card_id=CARD, revision=1, to_stage="in_review")
    run(service._process_owner(OWNER))
    assert len(adapter.prompt_calls) == 1
    assert any(row["state"] == "active" for row in service.store.list_execs(OWNER))

    board.append(card_id=CARD, revision=2, to_stage="merged", status="done")
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1  # nothing new was dispatched
    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    notices = service.store.list_notices(OWNER)
    assert len(notices) == 1 and "human decision" in notices[0]["detail"]


def test_a_queued_idle_pool_keeps_its_candidates_and_dispatches_on_retry(tmp_path):
    """A busy pool queues; when a member frees up the retry must route to it."""
    clock = ManualClock()
    adapter = RecordingDispatchAdapter(idle=set())  # whole pool busy
    board, service, adapter, _rule = merged_batch_service(
        tmp_path, adapter=adapter, clock=clock
    )

    enter_merged(board, service, "c1", "c2", "c3", "c4")

    execs = service.store.list_execs(OWNER)
    assert len(execs) == 1 and execs[0]["state"] == "active"  # queued, not failed
    assert adapter.prompt_calls == []

    adapter._idle = None  # ajiao is free again
    clock.advance(2.0)
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    assert adapter.prompt_calls[0]["target_agent"] == "ajiao"
    # Accepted on the retry, so the one-stage workflow completed normally.
    assert service.store.list_execs(OWNER)[0]["state"] == "completed"


def test_a_batch_is_counted_only_once_a_queued_dispatch_succeeds(tmp_path):
    """The ledger follows the ACCEPTED dispatch, even when it lands on a retry."""
    clock = ManualClock()
    adapter = RecordingDispatchAdapter(idle=set())
    board, service, adapter, rule = merged_batch_service(
        tmp_path, adapter=adapter, clock=clock
    )

    enter_merged(board, service, "c1", "c2", "c3", "c4")
    assert batch_receipts(service, rule) == []  # nothing accepted yet

    adapter._idle = None
    clock.advance(2.0)
    run(service._process_owner(OWNER))
    assert len(adapter.prompt_calls) == 1
    assert {row["card_id"] for row in batch_receipts(service, rule)} == {
        "c1", "c2", "c3", "c4",
    }

    # The fifth card must not re-open a batch over the four already counted.
    enter_merged(board, service, "c5", start=5)
    assert len(adapter.prompt_calls) == 1


def test_a_page_of_transitions_never_deletes_the_batch_it_just_wrote(tmp_path):
    """Four transitions in one page: the later three are not re-entries.

    The batch is computed from the board's snapshot, which already shows every
    card in the stage, so each row carries the revision the older events in the
    same page also describe. Clearing on any transition deleted three rows and
    let the fifth card open a second batch over c2..c5.
    """
    board, service, adapter, rule = merged_batch_service(tmp_path)

    for offset, card_id in enumerate(("c1", "c2", "c3", "c4"), start=1):
        board.append(card_id=card_id, revision=offset, to_stage="merged", status="done")
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    assert {row["card_id"] for row in batch_receipts(service, rule)} == {
        "c1", "c2", "c3", "c4",
    }

    board.append(card_id="c5", revision=5, to_stage="merged", status="done")
    run(service._process_owner(OWNER))
    assert len(adapter.prompt_calls) == 1  # one new card is below the threshold


def test_a_waiting_batch_holds_its_cards_so_a_fifth_cannot_open_a_second(tmp_path):
    """While the pool is busy the queued batch owns its four cards."""
    clock = ManualClock()
    adapter = RecordingDispatchAdapter(idle=set())  # whole pool busy
    board, service, adapter, rule = merged_batch_service(
        tmp_path, adapter=adapter, clock=clock
    )

    enter_merged(board, service, "c1", "c2", "c3", "c4")
    assert batch_receipts(service, rule) == []  # queued, not accepted

    enter_merged(board, service, "c5", start=5)

    execs = service.store.list_execs(OWNER)
    assert len(execs) == 1, "the fifth card must not build a second batch"
    assert execs[0]["state"] == "active"
    assert adapter.prompt_calls == []

    adapter._idle = None  # the pool frees up
    clock.advance(2.0)
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 1
    assert "batch 4:" in adapter.prompt_calls[0]["text"]
    assert {row["card_id"] for row in batch_receipts(service, rule)} == {
        "c1", "c2", "c3", "c4",
    }


def test_a_settled_batch_stops_reserving_its_cards(tmp_path):
    """Reservations are derived from live batches; a failed one releases them."""
    from hal.service import _batch_reservations

    clock = ManualClock()
    adapter = RecordingDispatchAdapter(idle=set())
    board, service, adapter, _rule = merged_batch_service(
        tmp_path, adapter=adapter, clock=clock
    )
    enter_merged(board, service, "c1", "c2", "c3", "c4")

    active = service.store.list_active_execs(OWNER)
    assert {row["card_id"] for row in _batch_reservations(active)} == {
        "c1", "c2", "c3", "c4",
    }

    assert service.store.fail_exec_if_active(
        owner_id=OWNER, exec_id=active[0]["exec_id"], detail="pool never freed"
    )
    assert _batch_reservations(service.store.list_active_execs(OWNER)) == []


def test_a_same_stage_ordinary_rule_never_suppresses_the_batch_test(tmp_path):
    """The gate blocks the advancing rule, not the rule that only counts."""
    board = FakeBoard(stages=GATED_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    ordinary = make_rule(
        service,
        'if #whiteboard_stage where [project="Hashi", to_stage="merged"] '
        'then @mimi $prompt "advance {card_id}".',
        name="ordinary",
    )
    enable(service, ordinary)
    batch = make_rule(service, BATCH_RULE, name="batch")
    enable(service, batch)

    for offset, card_id in enumerate(("c1", "c2", "c3", "c4"), start=1):
        board.append(card_id=card_id, revision=offset, to_stage="merged", status="done")
    run(service._process_owner(OWNER))

    # Exactly the batch test ran; the ordinary rule was held by the gate.
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["ajiao"]
    assert "batch 4:" in adapter.prompt_calls[0]["text"]
    notices = service.store.list_notices(OWNER)
    assert notices and all("human decision" in row["detail"] for row in notices)
    assert service.store.list_batch_receipts(OWNER, batch["rule_id"], 0)


def test_only_a_newer_entry_clears_a_counted_card(tmp_path):
    """Re-entry is proven by a newer revision, not by any transition."""
    board, service, adapter, rule = merged_batch_service(tmp_path)

    enter_merged(board, service, "c1", "c2", "c3", "c4")
    assert len(batch_receipts(service, rule)) == 4

    # The same revision re-delivered is not a new entry.
    run(
        service._apply_whiteboard_trigger(
            OWNER,
            whiteboard_event_trigger(
                {
                    "card_id": "c1",
                    "revision": 1,
                    "to_stage": "merged",
                    "project": "Hashi",
                    "seq": 99,
                }
            ),
            [],
        )
    )
    assert len(batch_receipts(service, rule)) == 4

    # A genuinely newer entry clears only that card's row.
    run(
        service._apply_whiteboard_trigger(
            OWNER,
            whiteboard_event_trigger(
                {
                    "card_id": "c1",
                    "revision": 80,
                    "to_stage": "merged",
                    "project": "Hashi",
                    "seq": 100,
                }
            ),
            [],
        )
    )
    assert {row["card_id"] for row in batch_receipts(service, rule)} == {
        "c2", "c3", "c4",
    }


def test_an_ordinary_edit_never_re_counts_a_dispatched_card(tmp_path):
    """A new next_step raises the revision; it is not a re-entry into the stage."""
    board, service, adapter, _rule = merged_batch_service(tmp_path)

    enter_merged(board, service, "c1", "c2", "c3", "c4")
    assert len(adapter.prompt_calls) == 1

    # Two already-counted cards are edited: revision rises, stage unchanged.
    board.set_card("c1", revision=41, next_step="edited")
    board.set_card("c2", revision=42, next_step="edited")
    enter_merged(board, service, "c5", "c6", start=5)

    # Two genuinely new cards are below the threshold: no premature second batch.
    assert len(adapter.prompt_calls) == 1


def test_a_card_that_re_enters_the_stage_counts_again(tmp_path):
    """Leaving and coming back is new work: the transition clears its row."""
    board, service, adapter, _rule = merged_batch_service(tmp_path)

    enter_merged(board, service, "c1", "c2", "c3", "c4")
    assert len(adapter.prompt_calls) == 1

    enter_merged(board, service, "c5", "c6", "c7", start=5)
    assert len(adapter.prompt_calls) == 1  # three un-counted cards: below 4

    board.append(card_id="c1", revision=50, from_stage="merged", to_stage="in_review")
    run(service._process_owner(OWNER))
    board.append(card_id="c1", revision=51, from_stage="in_review", to_stage="merged",
                 status="done")
    run(service._process_owner(OWNER))

    assert len(adapter.prompt_calls) == 2
    second = adapter.prompt_calls[1]["text"]
    assert "batch 4:" in second
    for card_id in ("c1", "c5", "c6", "c7"):
        assert card_id in second


def test_a_halted_live_chain_never_suppresses_the_batch_test(tmp_path):
    """Card 4 still running its old review flow must not hide its own batch.

    The gate stopping that live chain and the batch test starting are two
    separate judgments made from the same event: keeping the stop must never
    swallow the observer's dispatch, or the merged cards wait for a later
    board change that may never come.
    """
    board = FakeBoard(
        stages={
            "merged": {"key": "merged", "human_gate": True},
            "in_review": {"key": "in_review"},
        }
    )
    service, adapter = make_service(tmp_path, board=board)
    enable(service, make_rule(service, CHAIN_RULE, name="chain"))
    batch = make_rule(service, BATCH_RULE, name="batch")
    enable(service, batch)

    for offset, card_id in enumerate(("c1", "c2", "c3"), start=1):
        board.append(card_id=card_id, revision=offset, to_stage="merged", status="done")
        run(service._process_owner(OWNER))
    assert adapter.prompt_calls == []

    # Card 4 enters review: its reviewer run is the "old review flow" still live.
    board.append(card_id="c4", revision=4, to_stage="in_review")
    run(service._process_owner(OWNER))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may"]

    # It then moves to the gated stage: the chain stops, the batch starts.
    board.append(card_id="c4", revision=5, to_stage="merged", status="done")
    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["may", "ajiao"]
    assert "batch 4:" in adapter.prompt_calls[-1]["text"]
    assert service.store.list_batch_receipts(OWNER, batch["rule_id"], 0)
    assert all(row["state"] != "active" for row in service.store.list_execs(OWNER))
    notices = service.store.list_notices(OWNER)
    assert notices and any("human decision" in row["detail"] for row in notices)


def test_the_stop_comment_is_readable_chinese(tmp_path):
    """The comment posted to the board must carry the real copy, not mojibake."""
    board = FakeBoard(stages={"merged": {"key": "merged", "human_gate": True}})
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(
        service,
        'if #whiteboard_stage where [to_stage="merged"] then @{reviewer} $prompt "merge it".',
    )
    enable(service, rule)
    board.append(
        card_id=CARD, revision=7, from_stage="in_review", to_stage="merged",
        status="done", round=2, max_rounds=3,
    )

    run(service._process_owner(OWNER))

    assert len(board.comments) == 1
    body = board.comments[0][1]
    assert body == (
        "**HAL 停止自动接力**：自动接力已停止："
        "stage merged requires a human decision。"
        f"卡片 {CARD}（Hashi，in_review → merged，第 2/3 轮）"
    )
    assert "\ufffd" not in body
    assert "è‡" not in body
    assert "â€" not in body


def test_a_mixed_script_blocks_its_advancing_workflow_but_runs_its_batch(tmp_path):
    """The exemption is per workflow: one script, one blocked, one dispatched.

    Running the whole script through the observer path dispatched the advancing
    workflow past the gate and left a FAILED execution behind for a card the gate
    had just refused. Only the counting workflow may pass here.
    """
    board = FakeBoard(stages=GATED_STAGES)
    service, adapter = make_service(tmp_path, board=board)
    rule = make_rule(
        service,
        'define @@qa = [@ajiao, @mimi].\n'
        'if #whiteboard_stage where [project="Hashi", to_stage="merged"] '
        'then @may $prompt "advance {card_id}".\n'
        'if #whiteboard_stage where [project="Hashi", to_stage="merged", '
        'stage_count>=4] then @idle(@@qa) $prompt "batch {stage_count}: {batch_cards}".',
        name="mixed",
    )
    enable(service, rule)

    for offset, card_id in enumerate(("c1", "c2", "c3", "c4"), start=1):
        board.append(card_id=card_id, revision=offset, to_stage="merged", status="done")
    run(service._process_owner(OWNER))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["ajiao"]
    assert "batch 4:" in adapter.prompt_calls[0]["text"]
    execs = service.store.list_execs(OWNER)
    assert execs and all(row["state"] == "completed" for row in execs)
    assert all("board" not in (row.get("detail") or "") for row in execs)
    notices = service.store.list_notices(OWNER)
    assert notices and any("human decision" in row["detail"] for row in notices)
