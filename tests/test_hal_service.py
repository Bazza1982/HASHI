"""HAL service end-to-end: real feed SQL projection + recording dispatcher.

These tests run the actual ``orchestrator.automation_events.terminal_events_page``
SQL against a minimal in-memory Session schema, so cursor handling, owner scope,
automation-origin filtering and correlation behave exactly as in production.
Dispatch is recorded (never executed) — live dispatch is exercised in the
non-production PIT acceptance.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hal import service as hal_service_mod
from hal import compile_hal
from hal.dispatch import DispatchResult, RecordingDispatchAdapter
from hal.event_source import HalTrigger
from hal.runtime import DispatchDirective
from hal.service import (
    HalService,
    handle_hal_canvas_activate,
    handle_hal_canvas_close,
    handle_hal_canvas_delete,
    handle_hal_canvas_open,
    handle_hal_canvases_get,
    handle_hal_rule_delete,
    handle_hal_rule_disable,
    handle_hal_rule_enable,
    handle_hal_rules_get,
    handle_hal_rules_post,
    handle_hal_runs_get,
    handle_hal_status,
    handle_hal_validate,
)
from hal.store import HalStore, HalStoreError

SCHEMA = """
CREATE TABLE automation_event_index (
    feed_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT, run_id TEXT, session_id TEXT, kind TEXT,
    created_at TEXT, agent_id TEXT, owner_id TEXT
);
CREATE TABLE sessions (session_id TEXT PRIMARY KEY, status TEXT);
CREATE TABLE runs (run_id TEXT PRIMARY KEY, idempotency_key TEXT, session_id TEXT, source TEXT DEFAULT '', message_context_json TEXT DEFAULT '{}');
"""


class FakeSessionStore:
    """Minimal SessionStore surface the real feed projection needs."""

    def __init__(self, instance_id="TESTINST"):
        self.instance_id = instance_id
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self.active_rows: list = []
        self.list_active_runs_calls = 0
        self._seq = 0

    @contextmanager
    def _connection(self):
        yield self._conn

    def add_event(
        self,
        *,
        owner_id="user:7",
        agent_id="lily",
        kind="run.completed",
        key=None,
        session_id=None,
    ):
        self._seq += 1
        session_id = session_id or f"sess-{self._seq}"
        run_id = f"run-{self._seq}"
        self._conn.execute(
            "INSERT OR IGNORE INTO sessions (session_id, status) VALUES (?, 'active')",
            (session_id,),
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO runs (run_id, idempotency_key, session_id) VALUES (?,?,?)",
            (run_id, key or "", session_id),
        )
        self._conn.execute(
            "INSERT INTO automation_event_index (event_id, run_id, session_id, kind, "
            "created_at, agent_id, owner_id) VALUES (?,?,?,?,?,?,?)",
            (
                f"evt-{self._seq}",
                run_id,
                session_id,
                kind,
                "2026-11-23T00:00:00Z",
                agent_id,
                owner_id,
            ),
        )
        self._conn.commit()
        return f"evt-{self._seq}"

    def list_active_runs(self, *, owner_id, session_id=None):
        self.list_active_runs_calls += 1
        return self.active_rows


def make_service(tmp_path, feed, clock=None):
    store = HalStore(tmp_path / "hal" / "hal_v1.sqlite")
    adapter = RecordingDispatchAdapter()
    service = HalService(
        store=store, session_store=feed, dispatch=adapter,
        logger=logging.getLogger("hal.test"), clock=clock,
    )
    return service, adapter


class FakeClock:
    """Deterministic clock for the bounded-retry backoff."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


TEST_CANVAS_ID = "test-canvas"


def make_rule(
    service, owner_id, script, name="rule", rule_id=None, canvas_id=TEST_CANVAS_ID,
):
    """Create a rule on a Canvas and make that Canvas active.

    HAL no longer enables a rule outside an open, active Canvas, so the
    service-level tests must create their rules the same way the Canvas does.
    """
    rule = service.upsert_rule(
        owner_id=owner_id,
        name=name,
        script=script,
        rule_id=rule_id,
        canvas_id=canvas_id,
        node_id=f"node-{canvas_id}",
    )[0]
    service.activate_canvas(owner_id, canvas_id)
    return rule


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ service


def test_entry_prompt_dispatch_binds_trigger_agent(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service, "user:7",
        'if @agent_any #turn_finish then @alice $prompt "hi @agent_trigger".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")

    run(service._process_owner("user:7"))

    assert len(adapter.prompt_calls) == 1
    call = adapter.prompt_calls[0]
    assert call["target_agent"] == "alice"
    assert call["text"] == "hi @lily@TESTINST"
    assert call["idempotency_key"].startswith("hal:hx")
    execs = service.store.list_execs("user:7")
    assert len(execs) == 1
    assert execs[0]["state"] == "completed"
    assert execs[0]["stage"] == 1
    # Second cycle must not re-dispatch.
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1


def test_feed_waits_for_committed_worker_routes_and_dispatches_once(tmp_path):
    from types import SimpleNamespace
    from hal.dispatch import GatewayDispatchAdapter

    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    application = SimpleNamespace(_shared_committed=False, _handoff_draining=False)
    adapter.ready_for_events = GatewayDispatchAdapter(
        SimpleNamespace(orchestrator=application)
    ).ready_for_events
    rule = make_rule(service, "user:7", 'if @lily@testinst #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    before = service.store.get_cursor("user:7")
    feed.add_event(agent_id="lily")

    run(service._process_owner("user:7"))
    assert service.store.get_cursor("user:7") == before
    assert service.store.list_execs("user:7") == []
    assert adapter.prompt_calls == []

    application._shared_committed = True
    run(service._process_owner("user:7"))
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1
    assert service.store.list_execs("user:7")[0]["state"] == "completed"


def test_automation_origin_event_never_starts_a_rule(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(key="hal:hx1:0")  # HAL-dispatched run completing

    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []


def test_bootstrap_adopts_cursor_without_replaying_history(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    feed.add_event()  # existed before HAL was enabled
    assert service.store.get_cursor("user:7") == -1

    # Enabling anchors the cursor: pre-enable history must never fire.
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    assert service.store.get_cursor("user:7") >= 1
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []
    # New events after enable do fire.
    feed.add_event()
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1


def test_dependent_chain_advances_only_on_correlated_run(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @alice $prompt "start"; '
        'if @agent_any #turn_finish then @bob $prompt "next".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(key="user-run-1")

    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1
    exec_id = adapter.prompt_calls[0]["idempotency_key"].split(":")[1]

    # Unrelated completion starts its own entry execution (correct semantics)
    # but must NOT advance the first workflow's dependent stage.
    feed.add_event(key="someone-else")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 2
    chain_exec = next(
        row for row in service.store.list_execs("user:7")
        if row["trigger_event_id"] == "evt-1"
    )
    assert chain_exec["stage"] == 1
    assert chain_exec["state"] == "active"

    # Correlated completion of the HAL-dispatched run: advance + complete.
    feed.add_event(key=f"hal:{exec_id}:0")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 3
    assert adapter.prompt_calls[2]["target_agent"] == "bob"
    updated = service.store.get_exec("user:7", chain_exec["exec_id"])
    assert updated["state"] == "completed"
    assert updated["stage"] == 2


def test_unavailable_dependent_stage_waits_honestly(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @alice $prompt "start"; '
        'if #reboot_ok then @bob $prompt "after reboot".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    run(service._process_owner("user:7"))
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "active"
    assert "no reboot-completion" in (execs[0]["detail"] or "")


def test_system_idle_is_unavailable_in_v01(tmp_path):
    """#system_idle keeps its vocabulary/compile support but has no reliable
    active->idle transition source in v0.1: enabling is refused and no idle
    edge is ever synthesized, so a terminal event never dispatches."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if #system_idle then @alice $prompt "cleanup".')
    with pytest.raises(HalStoreError):
        service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    assert service.store.get_rule("user:7", rule["rule_id"])["enabled"] == 0

    feed.active_rows = []
    feed.add_event()
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []
    assert adapter.command_calls == []


def test_transient_prompt_failure_retries_same_key(tmp_path):
    clock = FakeClock()
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed, clock=clock)
    calls = {"n": 0}

    def script(key):
        calls["n"] += 1
        if calls["n"] == 1:
            return DispatchResult(accepted=False, transient=True, detail="busy")
        return DispatchResult(accepted=True, transient=False, detail="ok")

    adapter._prompt_script = script
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    # First attempt is transient and enters the bounded backoff: no same-cycle
    # storm retry; the loop reports no activity (waiting), not a 0.1s spin.
    assert run(service._process_owner("user:7")) is False
    assert len(adapter.prompt_calls) == 1
    assert service.store.list_execs("user:7")[0]["state"] == "active"

    # Once the backoff elapses, recovery retries with the SAME idempotency key.
    clock.advance(3.0)
    assert run(service._process_owner("user:7")) is True
    assert len(adapter.prompt_calls) == 2
    assert adapter.prompt_calls[0]["idempotency_key"] == adapter.prompt_calls[1]["idempotency_key"]
    assert service.store.list_execs("user:7")[0]["state"] == "completed"


def test_command_rejection_fails_stage_honestly(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    adapter._command_results = {
        "/reboot max": DispatchResult(accepted=False, transient=False, detail="command not supported or disabled")
    }
    rule = make_rule(service, "user:7", 'if @lily@TESTINST #turn_finish then /reboot max.')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "failed"
    assert "not supported" in (execs[0]["detail"] or "")


def test_ambiguous_command_never_retries_after_interruption(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @lily #turn_finish then /reboot max.')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    # Simulate: receipt pre-written, crash before outcome recorded.
    service.store.create_exec(
        owner_id="user:7", rule_id=rule["rule_id"], rule_revision=rule["revision"],
        rule_name="rule", workflow_index=0, exec_id="hx1", trigger_event_id="evt-1",
        trigger_agent="@lily@TESTINST", trigger_kind="run.completed",
        program_blob=__import__("hal").compile_hal('if @lily #turn_finish then /reboot max.'),
    )
    service.store.upsert_receipt(
        exec_id="hx1", stage=0, idempotency_key="hal:hx1:0", kind="native_command",
        target=None, payload="/reboot max", state="unknown", detail=None,
    )
    run(service._recover_executions(
        "user:7", [rule], {"hx1": service.store.get_exec("user:7", "hx1")},
        {(("hx1", 0)): service.store.get_receipt("hx1", 0)},
    ))
    assert adapter.command_calls == []  # never re-executed
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "failed"
    assert "unknown after interruption" in (execs[0]["detail"] or "")


def test_enable_rejects_unavailable_entry_event(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if #turn_commentary then @alice $prompt "x".')
    with pytest.raises(HalStoreError):
        service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    assert service.store.get_rule("user:7", rule["rule_id"])["enabled"] == 0


# --- H1: multiple independent workflows -----------------------------------


def test_multi_workflow_rule_dispatches_both_entries(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @alice $prompt "a".\n'
        'if @agent_any #turn_finish then @bob $prompt "b".\n',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    run(service._process_owner("user:7"))
    assert sorted(c["target_agent"] for c in adapter.prompt_calls) == ["alice", "bob"]
    execs = service.store.list_execs("user:7")
    assert sorted(e["workflow_index"] for e in execs) == [0, 1]
    # Same event must not re-dispatch on the next (empty) page.
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 2


# --- H2: @agent_trigger target binding + instance identity -----------------


def test_agent_trigger_as_prompt_target_binds_runtime(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @agent_trigger $prompt "hello @agent_trigger".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1
    assert adapter.prompt_calls[0]["target_agent"] == "lily"
    assert adapter.prompt_calls[0]["text"] == "hello @lily@TESTINST"


def test_cross_instance_prompt_target_rejected(tmp_path):
    feed = FakeSessionStore()  # instance_id == TESTINST
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @alice@OTHER $prompt "hi".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "failed"
    assert "not this instance" in (execs[0]["detail"] or "")


# --- H4: retry without new events + settle on disable ----------------------


def test_pending_prompt_retries_without_new_event(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    clock = FakeClock()
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed, clock=clock)
    calls = {"n": 0}

    def script(key):
        calls["n"] += 1
        if calls["n"] <= 2:
            return DispatchResult(accepted=False, transient=True, detail="busy")
        return DispatchResult(accepted=True, transient=False, detail="ok")

    adapter._prompt_script = script
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    # Entry dispatch fails transient -> deferred (no same-cycle storm retry).
    assert run(service._process_owner("user:7")) is False
    assert len(adapter.prompt_calls) == 1
    assert service.store.list_execs("user:7")[0]["state"] == "active"

    # No new event: after the backoff elapses, recovery retries the SAME key.
    clock.advance(2.0)
    assert run(service._process_owner("user:7")) is True
    assert len(adapter.prompt_calls) == 2
    assert service.store.list_execs("user:7")[0]["state"] == "active"

    clock.advance(4.0)
    assert run(service._process_owner("user:7")) is True
    assert len(adapter.prompt_calls) == 3
    assert adapter.prompt_calls[0]["idempotency_key"] == adapter.prompt_calls[2]["idempotency_key"]
    assert service.store.list_execs("user:7")[0]["state"] == "completed"


def test_disabling_rule_settles_inflight_execs(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @alice $prompt "start"; '
        'if @agent_any #turn_finish then @bob $prompt "next".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    run(service._process_owner("user:7"))
    assert service.store.list_execs("user:7")[0]["state"] == "active"

    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=False)
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "disabled"
    assert "disabled while execution in progress" in (execs[0]["detail"] or "")


# --- H5: draft semantics + no history replay -------------------------------


def test_save_update_returns_rule_to_draft(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "a".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    assert service.store.get_rule("user:7", rule["rule_id"])["enabled"] == 1

    updated, created = service.upsert_rule(
        owner_id="user:7",
        name="rule",
        script='if @agent_any #turn_finish then @alice $prompt "b".',
        rule_id=rule["rule_id"],
        expected_revision=1,
    )
    assert created is False
    assert updated["enabled"] == 0
    assert service.store.get_rule("user:7", rule["rule_id"])["enabled"] == 0


def test_enable_rejects_any_unavailable_workflow_entry(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    # workflow[0] entry available, workflow[1] entry unavailable: must not enable.
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @alice $prompt "a".\n'
        'if #turn_commentary then @bob $prompt "b".\n',
    )
    with pytest.raises(HalStoreError):
        service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    assert service.store.get_rule("user:7", rule["rule_id"])["enabled"] == 0


def test_second_rule_does_not_replay_preenable_history(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule1 = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "one".')
    service.set_enabled(owner_id="user:7", rule_id=rule1["rule_id"], enabled=True)
    feed.add_event()
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1

    rule2 = make_rule(service, "user:7", 'if @agent_any #turn_finish then @bob $prompt "two".')
    service.set_enabled(owner_id="user:7", rule_id=rule2["rule_id"], enabled=True)
    run(service._process_owner("user:7"))  # no new events
    assert len(adapter.prompt_calls) == 1  # rule2 did NOT consume evt-1

    feed.add_event()
    run(service._process_owner("user:7"))
    assert sorted(c["target_agent"] for c in adapter.prompt_calls[1:]) == ["alice", "bob"]


# --- Round 2: idle loop, replay, per-rule baseline, command truth, UUID ------


def test_waiting_exec_reports_no_activity_not_fast_loop(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service,
        "user:7",
        'if @agent_any #turn_finish then @alice $prompt "start"; '
        'if @agent_any #turn_finish then @bob $prompt "next".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    assert run(service._process_owner("user:7")) is True  # stage 0 dispatched
    assert len(adapter.prompt_calls) == 1
    # Stage 1 now waits for a correlated #turn_finish. With no new event the
    # owner must report NO activity so the run loop sleeps POLL_INTERVAL rather
    # than the 0.1s fast loop.
    for _ in range(4):
        assert run(service._process_owner("user:7")) is False
    assert len(adapter.prompt_calls) == 1


def test_prompt_retry_limit_fails_permanently(tmp_path):
    from hal.service import MAX_RETRY_ATTEMPTS, _retry_backoff

    clock = FakeClock()
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed, clock=clock)
    adapter._prompt_script = lambda key: DispatchResult(accepted=False, transient=True, detail="busy")
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    assert run(service._process_owner("user:7")) is False  # first transient, deferred

    calls = 1
    while calls < MAX_RETRY_ATTEMPTS:
        clock.advance(_retry_backoff(calls) + 0.001)
        run(service._process_owner("user:7"))
        calls += 1
    clock.advance(999)
    run(service._process_owner("user:7"))  # attempts now at cap -> settle failed
    assert len(adapter.prompt_calls) == MAX_RETRY_ATTEMPTS
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "failed"
    assert "retry limit" in (execs[0]["detail"] or "")
    # The retry cap is context, not the cause: the last real error must survive.
    assert "last error: busy" in (execs[0]["detail"] or "")
    receipt = service.store.get_receipt(execs[0]["exec_id"], 0)
    assert "last error: busy" in (receipt["detail"] or "")


def test_replayed_unverified_command_never_redispatches(tmp_path):
    feed = FakeSessionStore()
    adapter = RecordingDispatchAdapter()
    path = tmp_path / "hal" / "hal_v1.sqlite"

    # First "process": dispatch the command once, then crash before the cursor
    # advances. The store keeps the accepted-but-unverified execution.
    store1 = HalStore(path)
    service1 = HalService(store=store1, session_store=feed, dispatch=adapter, logger=logging.getLogger("hal.test"))
    rule = make_rule(service1, "user:7", 'if @lily@TESTINST #turn_finish then /reboot max.')
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    trigger = HalTrigger(
        event="#turn_finish", agent_identity="@lily@TESTINST",
        feed_event_id="evt-1", feed_kind="run.completed",
        run_idempotency_key=None, automation_origin=False, feed_cursor=1,
    )
    rules1 = run(service1._load_enabled_rules("user:7"))
    run(service1._apply_trigger("user:7", trigger, rules1, {}, {}, {}))
    assert len(adapter.command_calls) == 1
    assert service1.store.list_execs("user:7")[0]["state"] == "unverified"
    store1.close()

    # "Process restart": reopen the same SQLite and replay the same event.
    store2 = HalStore(path)
    service2 = HalService(store=store2, session_store=feed, dispatch=adapter, logger=logging.getLogger("hal.test"))
    rules2 = run(service2._load_enabled_rules("user:7"))
    run(service2._apply_trigger("user:7", trigger, rules2, {}, {}, {}))
    assert len(adapter.command_calls) == 1  # still exactly one dispatch
    execs = service2.store.list_execs("user:7")
    assert execs[0]["state"] == "unverified"
    assert execs[0]["stage"] == 1
    assert "completion not verified" in (execs[0]["detail"] or "")
    store2.close()


def test_per_rule_enable_baseline_covers_unconsumed_events(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule_a = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "A".')
    service.set_enabled(owner_id="user:7", rule_id=rule_a["rule_id"], enabled=True)

    # Events committed before rule B is enabled, but not yet consumed.
    feed.add_event()
    feed.add_event()
    rule_b = make_rule(service, "user:7", 'if @agent_any #turn_finish then @bob $prompt "B".')
    service.set_enabled(owner_id="user:7", rule_id=rule_b["rule_id"], enabled=True)

    run(service._process_owner("user:7"))
    # Only A matches the two pre-enable events; B must not replay that history.
    assert sorted(c["target_agent"] for c in adapter.prompt_calls) == ["alice", "alice"]

    feed.add_event()
    run(service._process_owner("user:7"))
    assert sorted(c["target_agent"] for c in adapter.prompt_calls) == ["alice", "alice", "alice", "bob"]


def test_native_command_acceptance_is_unverified_not_completed(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @lily@TESTINST #turn_finish then /reboot max.')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.command_calls) == 1
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "unverified"
    assert "completion not verified" in (execs[0]["detail"] or "")


def test_new_rule_id_is_uuid(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    assert rule["rule_id"].startswith("hl")
    assert len(rule["rule_id"]) == 34  # "hl" + 32 hex chars


# ------------------------------------------------ A1/A2/A3 (Round 3 review)


def _prompt_exec(service, rule, exec_id="hx1"):
    service.store.create_exec(
        owner_id="user:7", rule_id=rule["rule_id"], rule_revision=rule["revision"],
        rule_name="rule", workflow_index=0, exec_id=exec_id, trigger_event_id="evt-1",
        trigger_agent="@lily@TESTINST", trigger_kind="run.completed",
        program_blob=__import__("hal").compile_hal('if @agent_any #turn_finish then @alice $prompt "hi".'),
    )


def test_dispatch_stage_refuses_rule_disabled_after_plan(tmp_path):
    """A plan produced before a disable must not admit a new side effect."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    _prompt_exec(service, rule)
    stale = {e["exec_id"]: e for e in service.store.list_active_execs("user:7")}
    # Disable after the plan/exec exists but before dispatch is applied.
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=False)
    directive = DispatchDirective(
        exec_id="hx1", stage=0, kind="prompt", target="@alice",
        payload='$prompt "hi"', idempotency_key="hal:hx1:0",
    )
    run(service._dispatch_stage("user:7", stale["hx1"], directive, [], {}))
    assert adapter.prompt_calls == []
    assert service.store.get_exec("user:7", "hx1")["state"] == "disabled"


def test_disable_during_prompt_dispatch_preserves_settlement(tmp_path):
    """A disable landing mid-dispatch must never overwrite the settlement."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    state = {"disabled": False}

    def script(idempotency_key):
        if not state["disabled"]:
            state["disabled"] = True
            service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=False)
        return DispatchResult(accepted=True, transient=False, detail="accepted")

    adapter._prompt_script = script
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))

    assert len(adapter.prompt_calls) == 1
    execs = service.store.list_execs("user:7")
    assert len(execs) == 1
    assert execs[0]["state"] == "disabled"  # not overwritten to completed
    receipt = service.store.get_receipt(execs[0]["exec_id"], 0)
    assert receipt["state"] == "dispatched"  # real receipt preserved


def test_disable_after_pending_receipt_blocks_recovery_redispatch(tmp_path):
    """Pre-dispatch (pending) receipt + disable: recovery must not re-dispatch."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    _prompt_exec(service, rule)
    service.store.upsert_receipt(
        exec_id="hx1", stage=0, idempotency_key="hal:hx1:0", kind="prompt",
        target="@alice", payload='$prompt "hi"', state="pending_retry", detail=None,
    )
    stale = {e["exec_id"]: e for e in service.store.list_active_execs("user:7")}
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=False)
    run(service._recover_executions(
        "user:7", [], stale, {("hx1", 0): service.store.get_receipt("hx1", 0)},
    ))
    assert adapter.prompt_calls == []
    assert service.store.get_exec("user:7", "hx1")["state"] == "disabled"


def test_disable_after_dispatch_receipt_does_not_complete_exec(tmp_path):
    """Dispatch completed but exec not yet advanced; a disable must not complete it."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    _prompt_exec(service, rule)
    service.store.upsert_receipt(
        exec_id="hx1", stage=0, idempotency_key="hal:hx1:0", kind="prompt",
        target="@alice", payload='$prompt "hi"', state="dispatched", detail=None,
    )
    stale = {e["exec_id"]: e for e in service.store.list_active_execs("user:7")}
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=False)
    run(service._recover_executions(
        "user:7", [], stale, {("hx1", 0): service.store.get_receipt("hx1", 0)},
    ))
    assert adapter.prompt_calls == []
    assert service.store.get_exec("user:7", "hx1")["state"] == "disabled"


def test_enable_fails_when_baseline_read_fails(tmp_path, monkeypatch):
    """A stale owner cursor is never an unsafe fallback for a rule baseline."""
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    rule1 = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "one".')
    service.set_enabled(owner_id="user:7", rule_id=rule1["rule_id"], enabled=True)
    service.store.set_cursor("user:7", 100)  # owner cursor deliberately behind
    rule2 = make_rule(service, "user:7", 'if @agent_any #turn_finish then @bob $prompt "two".')

    def boom(*args, **kwargs):
        raise RuntimeError("feed down")

    monkeypatch.setattr(hal_service_mod, "_feed_page", boom)
    with pytest.raises(HalStoreError) as excinfo:
        service.set_enabled(owner_id="user:7", rule_id=rule2["rule_id"], enabled=True)
    assert "baseline" in str(excinfo.value)

    # Rule stays disabled; no baseline was written; existing cursors untouched.
    assert service.store.get_rule("user:7", rule2["rule_id"])["enabled"] == 0
    assert service.store.get_rule("user:7", rule2["rule_id"])["enable_cursor"] is None
    assert service.store.get_cursor("user:7") == 100
    assert service.store.get_rule("user:7", rule1["rule_id"])["enabled"] == 1


def test_enable_revision_conflict_does_not_touch_baseline(tmp_path):
    """A revision conflict must fail before any baseline/enabled mutation."""
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    before = service.store.get_rule("user:7", rule["rule_id"])["enable_cursor"]
    # Save bumps revision to 2 (and disables). Stale enable must conflict first.
    service.upsert_rule(
        owner_id="user:7", rule_id=rule["rule_id"], name="rule",
        script='if @agent_any #turn_finish then @alice $prompt "hi".', expected_revision=1,
    )
    with pytest.raises(HalStoreError) as excinfo:
        service.set_enabled(
            owner_id="user:7", rule_id=rule["rule_id"], enabled=True, expected_revision=1,
        )
    assert "revision conflict" in str(excinfo.value)
    assert service.store.get_rule("user:7", rule["rule_id"])["enable_cursor"] == before


def test_backlog_pages_consumed_without_idling(tmp_path):
    """has_more keeps draining a backlog instead of idling POLL_INTERVAL/page."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @target@TESTINST #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    for _ in range(250):
        feed.add_event(agent_id="other")

    # Page 1 (100 events, has_more) -> fast (no idle).
    assert run(service._process_owner("user:7")) is True
    assert service.store.get_cursor("user:7") == 100
    # Page 2 (100 events, has_more) -> fast.
    assert run(service._process_owner("user:7")) is True
    assert service.store.get_cursor("user:7") == 200
    # Page 3 (50 events, drained) -> returns to low-frequency wait.
    assert run(service._process_owner("user:7")) is False
    assert service.store.get_cursor("user:7") == 250
    # No rule matched; nothing dispatched; idle now stays low-frequency.
    assert adapter.prompt_calls == []
    assert run(service._process_owner("user:7")) is False


# ------------------------------------------------------------------ API


class FakeServer:
    def __init__(self, service, admin=True):
        self.session_store = service.session_store
        self._hal_service = service
        self.global_config = SimpleNamespace(bridge_home=str(service.store.path.parent.parent))
        self.config_path = Path(service.store.path.parent.parent) / "config.json"
        self.logger = logging.getLogger("hal.test.api")
        self._admin = admin

    def _v1_owner_id(self, request):
        return "user:7"

    def _check_admin_auth(self, request):
        return self._admin


def api_client(server: FakeServer):
    app = web.Application()
    app.router.add_get("/hal/status", lambda r: handle_hal_status(server, r))
    app.router.add_post("/hal/validate", lambda r: handle_hal_validate(server, r))
    app.router.add_get("/hal/rules", lambda r: handle_hal_rules_get(server, r))
    app.router.add_post("/hal/rules", lambda r: handle_hal_rules_post(server, r))
    app.router.add_post("/hal/rules/{rule_id}/enable", lambda r: handle_hal_rule_enable(server, r))
    app.router.add_post("/hal/rules/{rule_id}/disable", lambda r: handle_hal_rule_disable(server, r))
    app.router.add_delete("/hal/rules/{rule_id}", lambda r: handle_hal_rule_delete(server, r))
    app.router.add_get("/hal/canvases", lambda r: handle_hal_canvases_get(server, r))
    app.router.add_post("/hal/canvases/{canvas_id}/activate", lambda r: handle_hal_canvas_activate(server, r))
    app.router.add_post("/hal/canvases/{canvas_id}/open", lambda r: handle_hal_canvas_open(server, r))
    app.router.add_post("/hal/canvases/{canvas_id}/close", lambda r: handle_hal_canvas_close(server, r))
    app.router.add_delete("/hal/canvases/{canvas_id}", lambda r: handle_hal_canvas_delete(server, r))
    app.router.add_get("/hal/runs", lambda r: handle_hal_runs_get(server, r))
    return TestClient(TestServer(app))


def test_api_status_and_validate(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    server = FakeServer(service)

    async def scenario():
        async with api_client(server) as client:
            response = await client.get("/hal/status")
            payload = await response.json()
            assert response.status == 200
            assert payload["schema"] == "hashi.hal/v1"
            assert payload["event_availability"]["#turn_commentary"]["available"] is False
            assert payload["event_availability"]["#turn_finish"]["available"] is True

            response = await client.post("/hal/validate", json={"script": 'if #system_idle then @a $prompt "x".'})
            payload = await response.json()
            assert response.status == 200
            assert payload["ok"] is True
            assert payload["workflows"][0]["entry_available"] is False

            response = await client.post("/hal/validate", json={"script": "if #system_idle then"})
            payload = await response.json()
            assert payload["ok"] is False

            response = await client.post("/hal/validate", data=b"x" * (64 * 1024 + 1), headers={"Content-Type": "application/json"})
            assert response.status == 413

    asyncio.run(scenario())


def test_api_rule_lifecycle_and_revision_conflict(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    server = FakeServer(service)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'

    async def scenario():
        async with api_client(server) as client:
            response = await client.post("/hal/rules", json={
                "name": "n1", "script": script,
                "canvas_id": TEST_CANVAS_ID, "node_id": "node-api-1",
            })
            payload = await response.json()
            assert response.status == 201
            rule_id = payload["rule"]["rule_id"]
            assert payload["rule"]["revision"] == 1
            assert payload["rule"]["enabled"] is False
            assert payload["rule"]["canvas_id"] == TEST_CANVAS_ID
            activated = await client.post(f"/hal/canvases/{TEST_CANVAS_ID}/activate", json={})
            assert activated.status == 200

            # Enable works for available entry events (script revision unchanged).
            response = await client.post(f"/hal/rules/{rule_id}/enable", json={})
            assert (await response.json())["rule"]["enabled"] is True

            # Valid edit with matching revision bumps it.
            response = await client.post(
                "/hal/rules",
                json={
                    "rule_id": rule_id, "name": "n1b", "script": script,
                    "expected_revision": 1, "save_id": "canvas-write-1",
                },
            )
            payload = await response.json()
            assert response.status == 200
            assert payload["rule"]["revision"] == 2
            assert payload["rule"]["save_id"] == "canvas-write-1"

            # A stale edit must not overwrite proof of the winning save.
            response = await client.post(
                "/hal/rules",
                json={
                    "rule_id": rule_id, "name": "n1c", "script": script,
                    "expected_revision": 1, "save_id": "stale-write",
                },
            )
            assert response.status == 409

            response = await client.get("/hal/rules")
            payload = await response.json()
            assert len(payload["rules"]) == 1
            assert payload["rules"][0]["validation"]["ok"] is True
            assert payload["rules"][0]["save_id"] == "canvas-write-1"

            # An ordinary editor writing the same content still owns the next
            # revision. It cannot inherit the preceding Canvas save's ID.
            response = await client.post(
                "/hal/rules",
                json={"rule_id": rule_id, "name": "n1b", "script": script, "expected_revision": 2},
            )
            assert response.status == 200
            listed = await client.get("/hal/rules")
            latest = (await listed.json())["rules"][0]
            assert latest["revision"] == 3
            assert latest["save_id"] is None

            response = await client.post(f"/hal/rules/{rule_id}/disable", json={})
            assert (await response.json())["rule"]["enabled"] is False

    asyncio.run(scenario())


def test_api_requires_admin_auth(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    server = FakeServer(service, admin=False)

    async def scenario():
        async with api_client(server) as client:
            response = await client.get("/hal/status")
            assert response.status == 401

    asyncio.run(scenario())


def test_api_runs_listing(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    server = FakeServer(service)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event()
    asyncio.run(service._process_owner("user:7"))

    async def scenario():
        async with api_client(server) as client:
            response = await client.get("/hal/runs")
            payload = await response.json()
            assert response.status == 200
            assert len(payload["runs"]) == 1
            assert payload["runs"][0]["state"] == "completed"
            assert payload["runs"][0]["trigger_agent"] == "@lily@TESTINST"

    asyncio.run(scenario())


def test_api_runs_filters_by_rule_before_the_limit(tmp_path):
    """A rule's own history must survive other rules' newer runs."""
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    server = FakeServer(service)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'
    quiet = make_rule(service, "user:7", script, name="quiet")
    noisy = make_rule(service, "user:7", script, name="noisy")

    # The quiet rule runs once, then the noisy rule produces enough runs to
    # fill a newest-first limit=8 window all by itself.
    service.set_enabled(owner_id="user:7", rule_id=quiet["rule_id"], enabled=True)
    feed.add_event()
    run(service._process_owner("user:7"))
    service.set_enabled(owner_id="user:7", rule_id=quiet["rule_id"], enabled=False)
    service.set_enabled(owner_id="user:7", rule_id=noisy["rule_id"], enabled=True)
    for _ in range(9):
        feed.add_event()
    run(service._process_owner("user:7"))

    # Timestamps are second-granular, so pin the ordering explicitly instead of
    # depending on which row happened to be inserted first within a second.
    rows = service.store.list_execs("user:7")
    assert len(rows) == 10
    for index, row in enumerate(reversed(rows)):
        service.store._conn.execute(
            "UPDATE hal_workflow_execs SET created_at=? WHERE exec_id=?",
            (f"2026-01-01T00:00:{index:02d}Z", row["exec_id"]),
        )
    service.store._conn.commit()

    async def scenario():
        async with api_client(server) as client:
            response = await client.get("/hal/runs?limit=8")
            payload = await response.json()
            assert response.status == 200
            assert quiet["rule_id"] not in {row["rule_id"] for row in payload["runs"]}

            # Filtering happens in SQL, before the limit: the single quiet run
            # is still returned even though it is older than eight noisy runs.
            response = await client.get(f"/hal/runs?limit=8&rule_id={quiet['rule_id']}")
            payload = await response.json()
            assert response.status == 200
            assert [row["rule_id"] for row in payload["runs"]] == [quiet["rule_id"]]

            response = await client.get(f"/hal/runs?limit=8&rule_id={noisy['rule_id']}")
            payload = await response.json()
            assert len(payload["runs"]) == 8
            assert {row["rule_id"] for row in payload["runs"]} == {noisy["rule_id"]}

            # An absent or blank filter keeps the old all-rules behaviour.
            for query in ("/hal/runs?limit=8", "/hal/runs?limit=8&rule_id="):
                response = await client.get(query)
                payload = await response.json()
                assert len(payload["runs"]) == 8
                assert {row["rule_id"] for row in payload["runs"]} == {noisy["rule_id"]}

    asyncio.run(scenario())


# --- Round 4: A1 atomic enable ----------------------------------------------


def test_enable_after_edit_with_stale_revision_conflicts(tmp_path):
    """Enable racing an edit must never leave the old script enabled."""
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    rule = make_rule(
        service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "v1".'
    )
    # An edit bumps revision 1 -> 2 and returns the rule to draft.
    service.upsert_rule(
        owner_id="user:7", rule_id=rule["rule_id"], name="rule",
        script='if @agent_any #turn_finish then @alice $prompt "v2".',
        expected_revision=1,
    )
    # A stale enable (expects revision 1) must conflict, never enable v1.
    with pytest.raises(HalStoreError):
        service.set_enabled(
            owner_id="user:7", rule_id=rule["rule_id"], enabled=True,
            expected_revision=1,
        )
    r = service.store.get_rule("user:7", rule["rule_id"])
    assert r["enabled"] == 0
    assert '"v2"' in r["script"]
    assert r["enable_cursor"] is None


# --- Round 5: A2 continuous workflow recovery ---------------------------------


def test_continuous_workflow_recovers_before_matching_correlated_event(tmp_path):
    """Crash after the stage-0 receipt write but before the stage advance:
    recovery repairs the stage first, then the persisted correlated completion
    event advances stage 1 exactly once — never re-dispatching stage 0."""
    feed = FakeSessionStore()
    path = tmp_path / "hal" / "hal_v1.sqlite"

    store1 = HalStore(path)
    service1 = HalService(
        store=store1, session_store=feed, dispatch=RecordingDispatchAdapter(),
        logger=logging.getLogger("hal.test.crash1"),
    )
    script = (
        'if @agent_any #turn_finish then @lily $prompt "start"; '
        'if @alice@TESTINST #turn_finish then @bob $prompt "next".'
    )
    rule = make_rule(service1, "user:7", script)
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)

    # Simulate the crash window: stage-0 receipt persisted (dispatched) but the
    # execution stage was never advanced.
    store1.create_exec(
        owner_id="user:7",
        rule_id=rule["rule_id"],
        rule_revision=rule["revision"],
        rule_name="rule",
        workflow_index=0,
        exec_id="hx1",
        trigger_event_id="evt-1",
        trigger_agent="@lily@TESTINST",
        trigger_kind="run.completed",
        program_blob=compile_hal(script),
    )
    store1.upsert_receipt(
        exec_id="hx1",
        stage=0,
        idempotency_key="hal:hx1:0",
        kind="prompt",
        target="@lily",
        payload='$prompt "start"',
        state="dispatched",
        detail=None,
    )
    assert store1.get_exec("user:7", "hx1")["stage"] == 0
    store1.close()

    # The correlated completion event (from @alice@TESTINST) is already persisted.
    feed.add_event(agent_id="alice", key="hal:hx1:0")

    adapter2 = RecordingDispatchAdapter()
    store2 = HalStore(path)
    service2 = HalService(
        store=store2, session_store=feed, dispatch=adapter2,
        logger=logging.getLogger("hal.test.crash2"),
    )
    run(service2._process_owner("user:7"))

    # Stage 0 was NOT re-dispatched; stage 1 fired exactly once.
    assert len(adapter2.prompt_calls) == 1
    assert adapter2.prompt_calls[0]["target_agent"] == "bob"
    execs = service2.store.list_execs("user:7")
    assert execs[0]["stage"] == 2
    assert execs[0]["state"] == "completed"
    store2.close()
def test_pending_receipt_with_completed_run_recovers_once(tmp_path):
    """The stage-0 prompt was accepted and its Run completed, but HAL crashed
    before writing the 'dispatched' receipt (receipt stuck in pending_retry).
    Recovery must honour the persisted completion: do NOT re-dispatch stage 0,
    preserve the correlation key, and advance stage 1 exactly once."""
    feed = FakeSessionStore()
    path = tmp_path / "hal" / "hal_v1.sqlite"
    script = (
        'if @agent_any #turn_finish then @lily $prompt "start"; '
        'if @alice@TESTINST #turn_finish then @bob $prompt "next".'
    )

    store1 = HalStore(path)
    service1 = HalService(
        store=store1, session_store=feed, dispatch=RecordingDispatchAdapter(),
        logger=logging.getLogger("hal.test.pending1"),
    )
    rule = make_rule(service1, "user:7", script)
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    store1.create_exec(
        owner_id="user:7",
        rule_id=rule["rule_id"],
        rule_revision=rule["revision"],
        rule_name="rule",
        workflow_index=0,
        exec_id="hx1",
        trigger_event_id="evt-1",
        trigger_agent="@lily@TESTINST",
        trigger_kind="run.completed",
        program_blob=compile_hal(script),
    )
    # Crash window: the pre-dispatch 'pending_retry' receipt was written but the
    # 'dispatched' write never happened, even though the prompt was accepted.
    store1.upsert_receipt(
        exec_id="hx1",
        stage=0,
        idempotency_key="hal:hx1:0",
        kind="prompt",
        target="@lily",
        payload='$prompt "start"',
        state="pending_retry",
        detail=None,
        attempts=0,
        next_retry_at=None,
    )
    assert store1.get_exec("user:7", "hx1")["stage"] == 0
    store1.close()

    # The correlated completion evidence is already persisted (the prompt's Run
    # finished under the same idempotency key).
    feed.add_event(agent_id="alice", key="hal:hx1:0")

    adapter2 = RecordingDispatchAdapter()
    store2 = HalStore(path)
    service2 = HalService(
        store=store2, session_store=feed, dispatch=adapter2,
        logger=logging.getLogger("hal.test.pending2"),
    )
    run(service2._process_owner("user:7"))

    # Stage 0 must NOT be re-dispatched: the only dispatch is stage 1 ("next").
    assert [c["target_agent"] for c in adapter2.prompt_calls] == ["bob"]
    assert adapter2.prompt_calls[0]["idempotency_key"] == "hal:hx1:1"
    execs = service2.store.list_execs("user:7")
    assert execs[0]["stage"] == 2
    assert execs[0]["state"] == "completed"
    store2.close()


def test_pending_receipt_with_failed_run_recovers_turn_error_once(tmp_path):
    """The stage-0 prompt was accepted and its Run FAILED, but HAL crashed
    before writing the 'dispatched' receipt (receipt stuck in pending_retry).
    Recovery must NOT fail the whole execution: the dispatch receipt and the
    Run outcome are separate signals. Do NOT re-dispatch stage 0 (Alice),
    preserve the correlation key, and let the terminal event drive the legal
    dependent #turn_error stage so Bob is dispatched exactly once."""
    feed = FakeSessionStore()
    path = tmp_path / "hal" / "hal_v1.sqlite"
    script = (
        'if @agent_any #turn_finish then @alice $prompt "work"; '
        'if @alice@TESTINST #turn_error then @bob $prompt "review failure".'
    )

    store1 = HalStore(path)
    service1 = HalService(
        store=store1, session_store=feed, dispatch=RecordingDispatchAdapter(),
        logger=logging.getLogger("hal.test.failed1"),
    )
    rule = make_rule(service1, "user:7", script)
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    store1.create_exec(
        owner_id="user:7",
        rule_id=rule["rule_id"],
        rule_revision=rule["revision"],
        rule_name="rule",
        workflow_index=0,
        exec_id="hx1",
        trigger_event_id="evt-1",
        trigger_agent="@lily@TESTINST",
        trigger_kind="run.completed",
        program_blob=compile_hal(script),
    )
    # Crash window: the pre-dispatch 'pending_retry' receipt was written but the
    # 'dispatched' write never happened, even though Alice accepted the prompt.
    store1.upsert_receipt(
        exec_id="hx1",
        stage=0,
        idempotency_key="hal:hx1:0",
        kind="prompt",
        target="@alice",
        payload='$prompt "work"',
        state="pending_retry",
        detail=None,
        attempts=0,
        next_retry_at=None,
    )
    assert store1.get_exec("user:7", "hx1")["stage"] == 0
    store1.close()

    # Alice's Run FAILED and that terminal evidence is already persisted under
    # the same idempotency key.
    feed.add_event(agent_id="alice", kind="run.failed", key="hal:hx1:0")

    adapter2 = RecordingDispatchAdapter()
    store2 = HalStore(path)
    service2 = HalService(
        store=store2, session_store=feed, dispatch=adapter2,
        logger=logging.getLogger("hal.test.failed2"),
    )
    run(service2._process_owner("user:7"))

    # Stage 0 must NOT be re-dispatched (Alice accepted already): the only
    # dispatch is stage 1 (#turn_error -> Bob "review failure").
    assert [c["target_agent"] for c in adapter2.prompt_calls] == ["bob"]
    assert adapter2.prompt_calls[0]["text"] == "review failure"
    assert adapter2.prompt_calls[0]["idempotency_key"] == "hal:hx1:1"
    execs = service2.store.list_execs("user:7")
    assert execs[0]["stage"] == 2
    assert execs[0]["state"] == "completed"

    # Replay must NOT re-dispatch Bob (idempotent).
    run(service2._process_owner("user:7"))
    assert len(adapter2.prompt_calls) == 1
    store2.close()


def test_terminal_evidence_read_failure_keeps_loop_alive(tmp_path, monkeypatch):
    """A transient failure reading terminal evidence must neither kill the HAL
    runtime loop nor be treated as "no related Run" (which would re-dispatch an
    already-accepted prompt). The receipt stays pending and the loop survives."""
    import orchestrator.automation_events as automation_events

    feed = FakeSessionStore()
    path = tmp_path / "hal" / "hal_v1.sqlite"
    script = (
        'if @agent_any #turn_finish then @alice $prompt "work"; '
        'if @alice@TESTINST #turn_error then @bob $prompt "review failure".'
    )

    store1 = HalStore(path)
    service1 = HalService(
        store=store1, session_store=feed, dispatch=RecordingDispatchAdapter(),
        logger=logging.getLogger("hal.test.evfail1"),
    )
    rule = make_rule(service1, "user:7", script)
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    store1.create_exec(
        owner_id="user:7",
        rule_id=rule["rule_id"],
        rule_revision=rule["revision"],
        rule_name="rule",
        workflow_index=0,
        exec_id="hx1",
        trigger_event_id="evt-1",
        trigger_agent="@lily@TESTINST",
        trigger_kind="run.completed",
        program_blob=compile_hal(script),
    )
    store1.upsert_receipt(
        exec_id="hx1",
        stage=0,
        idempotency_key="hal:hx1:0",
        kind="prompt",
        target="@alice",
        payload='$prompt "work"',
        state="pending_retry",
        detail=None,
        attempts=0,
        next_retry_at=None,
    )
    store1.close()

    feed.add_event(agent_id="alice", kind="run.failed", key="hal:hx1:0")

    def _raise(*args, **kwargs):
        raise RuntimeError("transient terminal feed read failure")

    monkeypatch.setattr(automation_events, "terminal_event_for_key", _raise)

    adapter2 = RecordingDispatchAdapter()
    store2 = HalStore(path)
    service2 = HalService(
        store=store2, session_store=feed, dispatch=adapter2,
        logger=logging.getLogger("hal.test.evfail2"),
    )
    # Must not raise: the loop survives a transient evidence read failure.
    run(service2._process_owner("user:7"))

    # No re-dispatch of the already-accepted prompt.
    assert adapter2.prompt_calls == []
    # The execution is still active with the receipt pending for a later retry.
    exec_row = store2.get_exec("user:7", "hx1")
    assert exec_row["state"] == "active"
    assert exec_row["stage"] == 0
    assert store2.get_receipt("hx1", 0)["state"] == "pending_retry"
    store2.close()


@pytest.mark.parametrize(
    "alice_kind, dependent_event, bob_text",
    [
        ("run.failed", "#turn_error", "review failure"),
        ("run.completed", "#turn_finish", "next"),
    ],
)
def test_correlated_terminal_event_survives_transient_lookup_failure(
    tmp_path, monkeypatch, alice_kind, dependent_event, bob_text
):
    """A transient terminal-evidence read failure must not consume the correlated
    terminal event out from under a pending execution. Once the lookup recovers,
    the persisted evidence still drives the dependent stage exactly once — no
    event is lost, the already-accepted prior stage is never re-sent, and
    unrelated rules keep firing normally."""
    import orchestrator.automation_events as automation_events

    feed = FakeSessionStore()
    path = tmp_path / "hal" / "hal_v1.sqlite"
    script = (
        'if @agent_any #turn_finish then @alice $prompt "work"; '
        f'if @alice@TESTINST {dependent_event} then @bob $prompt "{bob_text}".'
    )

    store1 = HalStore(path)
    service1 = HalService(
        store=store1, session_store=feed, dispatch=RecordingDispatchAdapter(),
        logger=logging.getLogger("hal.test.evfail-recover1"),
    )
    rule = make_rule(service1, "user:7", script)
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    # An unrelated rule that must keep firing normally throughout.
    other = make_rule(
        service1, "user:7",
        'if @carol@TESTINST #turn_error then @dave $prompt "independent".',
        name="other",
    )
    service1.set_enabled(owner_id="user:7", rule_id=other["rule_id"], enabled=True)
    store1.create_exec(
        owner_id="user:7",
        rule_id=rule["rule_id"],
        rule_revision=rule["revision"],
        rule_name="rule",
        workflow_index=0,
        exec_id="hx1",
        trigger_event_id="evt-1",
        trigger_agent="@lily@TESTINST",
        trigger_kind="run.completed",
        program_blob=compile_hal(script),
    )
    store1.upsert_receipt(
        exec_id="hx1",
        stage=0,
        idempotency_key="hal:hx1:0",
        kind="prompt",
        target="@alice",
        payload='$prompt "work"',
        state="pending_retry",
        detail=None,
        attempts=0,
        next_retry_at=None,
    )
    store1.close()

    # Alice's run already terminated (the correlated terminal event).
    feed.add_event(agent_id="alice", kind=alice_kind, key="hal:hx1:0")

    def _raise(*args, **kwargs):
        raise RuntimeError("transient terminal feed read failure")

    monkeypatch.setattr(automation_events, "terminal_event_for_key", _raise)

    adapter2 = RecordingDispatchAdapter()
    store2 = HalStore(path)
    service2 = HalService(
        store=store2, session_store=feed, dispatch=adapter2,
        logger=logging.getLogger("hal.test.evfail-recover2"),
    )
    # Cycle with the lookup failing: the loop survives, nothing is dispatched,
    # but the correlated event is now behind the cursor (the bug window).
    run(service2._process_owner("user:7"))
    assert adapter2.prompt_calls == []
    assert store2.get_exec("user:7", "hx1")["stage"] == 0
    assert store2.get_receipt("hx1", 0)["state"] == "pending_retry"

    # Restore the lookup; add an unrelated event for the same recovery cycle.
    monkeypatch.undo()
    feed.add_event(agent_id="carol", kind="run.failed", key="user-run-9")

    run(service2._process_owner("user:7"))

    bob_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "bob"]
    assert len(bob_calls) == 1
    alice_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "alice"]
    assert alice_calls == []
    dave_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "dave"]
    assert len(dave_calls) == 1

    exec_row = store2.get_exec("user:7", "hx1")
    assert exec_row["state"] == "completed"
    assert exec_row["stage"] == 2

    # A further cycle must not re-dispatch the dependent stage.
    run(service2._process_owner("user:7"))
    assert len([c for c in adapter2.prompt_calls if c["target_agent"] == "bob"]) == 1
    store2.close()


@pytest.mark.parametrize(
    "alice_kind, dependent_event, bob_text",
    [
        ("run.failed", "#turn_error", "review failure"),
        ("run.completed", "#turn_finish", "next"),
    ],
)
def test_recovery_case1_dispatched_not_advanced_terminal_behind_cursor(
    tmp_path, alice_kind, dependent_event, bob_text
):
    """Case 1: receipt=dispatched but the execution was NOT yet advanced, and the
    correlated terminal event is already BEHIND the owner feed cursor. After a
    restart the prior prompt must never be re-sent, the dependent stage must fire
    exactly once, and unrelated rules must keep firing normally."""
    feed = FakeSessionStore()
    path = tmp_path / "hal" / "hal_v1.sqlite"
    script = (
        'if @agent_any #turn_finish then @alice $prompt "work"; '
        f'if @alice@TESTINST {dependent_event} then @bob $prompt "{bob_text}".'
    )

    store1 = HalStore(path)
    service1 = HalService(
        store=store1, session_store=feed, dispatch=RecordingDispatchAdapter(),
        logger=logging.getLogger("hal.test.case1"),
    )
    rule = make_rule(service1, "user:7", script)
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    # An unrelated rule that must keep firing normally throughout.
    other = make_rule(
        service1, "user:7",
        'if @carol@TESTINST #turn_error then @dave $prompt "independent".',
        name="other",
    )
    service1.set_enabled(owner_id="user:7", rule_id=other["rule_id"], enabled=True)
    store1.create_exec(
        owner_id="user:7",
        rule_id=rule["rule_id"],
        rule_revision=rule["revision"],
        rule_name="rule",
        workflow_index=0,
        exec_id="hx1",
        trigger_event_id="evt-0",
        trigger_agent="@alice@TESTINST",
        trigger_kind="run.completed",
        program_blob=compile_hal(script),
    )
    store1.upsert_receipt(
        exec_id="hx1",
        stage=0,
        idempotency_key="hal:hx1:0",
        kind="prompt",
        target="@alice",
        payload='$prompt "work"',
        state="dispatched",
        detail=None,
    )
    # Crash BEFORE the stage advance: receipt=dispatched, exec still at stage 0.
    assert store1.get_exec("user:7", "hx1")["stage"] == 0
    store1.close()

    # The correlated terminal evidence is persisted, then the cursor moves past it.
    feed.add_event(agent_id="alice", key="hal:hx1:0", kind=alice_kind)  # feed_id 1
    cursor_store = HalStore(path)
    cursor_store.set_cursor("user:7", 1)  # next feed page starts AFTER feed_id 1
    cursor_store.close()
    # An unrelated rule's event arrives after the cursor (still visible).
    feed.add_event(agent_id="carol", kind="run.failed", key="user-run-9")  # feed_id 2

    adapter2 = RecordingDispatchAdapter()
    store2 = HalStore(path)
    service2 = HalService(
        store=store2, session_store=feed, dispatch=adapter2,
        logger=logging.getLogger("hal.test.case1r"),
    )
    run(service2._process_owner("user:7"))

    alice_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "alice"]
    bob_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "bob"]
    dave_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "dave"]
    assert alice_calls == []  # prior prompt never re-sent
    assert len(bob_calls) == 1  # dependent stage fired exactly once
    assert len(dave_calls) == 1  # unrelated rule kept firing

    exec_row = store2.get_exec("user:7", "hx1")
    assert exec_row["state"] == "completed"
    assert exec_row["stage"] == 2

    # A further cycle must not re-dispatch the dependent stage.
    run(service2._process_owner("user:7"))
    assert len([c for c in adapter2.prompt_calls if c["target_agent"] == "bob"]) == 1
    store2.close()


@pytest.mark.parametrize(
    "alice_kind, dependent_event, bob_text",
    [
        ("run.failed", "#turn_error", "review failure"),
        ("run.completed", "#turn_finish", "next"),
    ],
)
def test_recovery_case2_advanced_dependent_receipt_absent_terminal_behind_cursor(
    tmp_path, alice_kind, dependent_event, bob_text
):
    """Case 2: the execution was already advanced to the dependent stage, its
    receipt is absent, and the correlated terminal event is BEHIND the cursor.
    A restart must re-derive the dependent trigger from the prior receipt and
    fire it exactly once, without re-sending the prior stage or blocking
    unrelated rules."""
    feed = FakeSessionStore()
    path = tmp_path / "hal" / "hal_v1.sqlite"
    script = (
        'if @agent_any #turn_finish then @alice $prompt "work"; '
        f'if @alice@TESTINST {dependent_event} then @bob $prompt "{bob_text}".'
    )

    store1 = HalStore(path)
    service1 = HalService(
        store=store1, session_store=feed, dispatch=RecordingDispatchAdapter(),
        logger=logging.getLogger("hal.test.case2"),
    )
    rule = make_rule(service1, "user:7", script)
    service1.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    other = make_rule(
        service1, "user:7",
        'if @carol@TESTINST #turn_error then @dave $prompt "independent".',
        name="other",
    )
    service1.set_enabled(owner_id="user:7", rule_id=other["rule_id"], enabled=True)
    store1.create_exec(
        owner_id="user:7",
        rule_id=rule["rule_id"],
        rule_revision=rule["revision"],
        rule_name="rule",
        workflow_index=0,
        exec_id="hx1",
        trigger_event_id="evt-0",
        trigger_agent="@alice@TESTINST",
        trigger_kind="run.completed",
        program_blob=compile_hal(script),
    )
    store1.upsert_receipt(
        exec_id="hx1",
        stage=0,
        idempotency_key="hal:hx1:0",
        kind="prompt",
        target="@alice",
        payload='$prompt "work"',
        state="dispatched",
        detail=None,
    )
    # Crash AFTER the stage advance, BEFORE the dependent-stage receipt exists.
    assert store1.advance_exec_if_active(
        owner_id="user:7", exec_id="hx1", stage=1, state="active"
    )
    assert store1.get_exec("user:7", "hx1")["stage"] == 1
    assert store1.get_receipt("hx1", 1) is None
    store1.close()

    feed.add_event(agent_id="alice", key="hal:hx1:0", kind=alice_kind)  # feed_id 1
    cursor_store = HalStore(path)
    cursor_store.set_cursor("user:7", 1)
    cursor_store.close()
    feed.add_event(agent_id="carol", kind="run.failed", key="user-run-9")  # feed_id 2

    adapter2 = RecordingDispatchAdapter()
    store2 = HalStore(path)
    service2 = HalService(
        store=store2, session_store=feed, dispatch=adapter2,
        logger=logging.getLogger("hal.test.case2r"),
    )
    run(service2._process_owner("user:7"))

    alice_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "alice"]
    bob_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "bob"]
    dave_calls = [c for c in adapter2.prompt_calls if c["target_agent"] == "dave"]
    assert alice_calls == []
    assert len(bob_calls) == 1
    assert len(dave_calls) == 1

    exec_row = store2.get_exec("user:7", "hx1")
    assert exec_row["state"] == "completed"
    assert exec_row["stage"] == 2

    run(service2._process_owner("user:7"))
    assert len([c for c in adapter2.prompt_calls if c["target_agent"] == "bob"]) == 1
    store2.close()


def test_migration_key_create_is_idempotent_and_non_destructive(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    key = "hea:legacy-1@TESTINST"
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'

    rule1, created1 = service.upsert_rule(
        owner_id="user:7", name="migrated", script=script, migration_key=key,
        canvas_id=TEST_CANVAS_ID, node_id="node-migration-key",
    )
    service.activate_canvas("user:7", TEST_CANVAS_ID)
    assert created1 is True
    assert rule1["migration_key"] == key
    assert rule1["enabled"] == 0

    # A repeated create with the same migration key returns the SAME draft:
    # no duplicate, no revision bump.
    rule2, created2 = service.upsert_rule(
        owner_id="user:7", name="migrated", script=script, migration_key=key,
    )
    assert created2 is False
    assert rule2["rule_id"] == rule1["rule_id"]
    assert rule2["revision"] == rule1["revision"]

    # A user edit + re-enable must not be clobbered by a later idempotent
    # create: script preserved, and the enabled rule is NOT silently disabled.
    edited = 'if @agent_any #turn_finish then @bob $prompt "review".'
    updated, _ = service.upsert_rule(
        owner_id="user:7", name="migrated", script=edited,
        rule_id=rule1["rule_id"], expected_revision=1,
    )
    assert updated["revision"] == 2
    service.set_enabled(owner_id="user:7", rule_id=rule1["rule_id"], enabled=True)

    rule3, created3 = service.upsert_rule(
        owner_id="user:7", name="whatever",
        script='if @agent_any #turn_finish then @carl $prompt "x".',
        migration_key=key,
    )
    assert created3 is False
    assert rule3["rule_id"] == rule1["rule_id"]
    assert rule3["script"] == edited
    assert rule3["enabled"] == 1

    # Exactly one rule was ever created for this migration key.
    matches = [
        r for r in service.store.list_rules("user:7")
        if r.get("migration_key") == key
    ]
    assert len(matches) == 1


def _state_server(tmp_path):
    return SimpleNamespace(global_config=SimpleNamespace(bridge_home=str(tmp_path)))


def test_hal_store_defaults_to_runtime_state_dir_not_the_source_tree(tmp_path):
    from hal.service import _default_store_path

    path = _default_store_path(_state_server(tmp_path))
    assert path == tmp_path / "state" / "hal" / "hal_v1.sqlite"
    assert path.parent.parent.name == "state"


def _write_store(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.executemany("INSERT INTO t (v) VALUES (?)", [(row,) for row in rows])
        conn.commit()
    finally:
        conn.close()


def _read_store(path):
    conn = sqlite3.connect(str(path))
    try:
        return [row[0] for row in conn.execute("SELECT v FROM t ORDER BY v")]
    finally:
        conn.close()


def test_legacy_in_tree_store_migrates_into_state_dir(tmp_path):
    from hal.service import _default_store_path, _legacy_store_path, _migrate_legacy_store

    server = _state_server(tmp_path)
    target = _default_store_path(server)
    legacy = _legacy_store_path(server)
    assert legacy == tmp_path / "hal" / "hal_v1.sqlite"
    _write_store(legacy, ["rule-1", "rule-2"])

    store_path = _migrate_legacy_store(legacy, target, logging.getLogger("hal.test"))

    assert store_path == target, "the migrated copy becomes the served store"
    assert _read_store(target) == ["rule-1", "rule-2"]
    assert not legacy.exists(), "the source tree must be left clean"
    assert not list(target.parent.glob("*.tmp")), "no partial copy is left behind"


def test_migration_keeps_rows_committed_in_the_source_wal(tmp_path):
    """Committed frames still sitting in the old -wal must reach the new store."""
    from hal.service import _default_store_path, _legacy_store_path, _migrate_legacy_store

    server = _state_server(tmp_path)
    target = _default_store_path(server)
    legacy = _legacy_store_path(server)
    legacy.parent.mkdir(parents=True)
    writer = sqlite3.connect(str(legacy))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE t (v TEXT)")
        writer.execute("INSERT INTO t (v) VALUES ('wal-only')")
        writer.commit()
        wal = legacy.with_name(legacy.name + "-wal")
        assert wal.is_file() and wal.stat().st_size > 0

        assert _migrate_legacy_store(legacy, target, logging.getLogger("hal.test")) == target

        assert _read_store(target) == ["wal-only"]
    finally:
        writer.close()


def test_migration_never_overwrites_an_existing_state_db(tmp_path):
    from hal.service import _default_store_path, _legacy_store_path, _migrate_legacy_store

    server = _state_server(tmp_path)
    target = _default_store_path(server)
    legacy = _legacy_store_path(server)
    _write_store(target, ["live-state"])
    _write_store(legacy, ["legacy-db"])

    store_path = _migrate_legacy_store(legacy, target, logging.getLogger("hal.test"))

    assert store_path == target
    assert _read_store(target) == ["live-state"]
    assert legacy.exists(), "the legacy store is the only untouched copy left"


def test_failed_migration_keeps_the_legacy_store(tmp_path):
    from hal.service import _default_store_path, _legacy_store_path, _migrate_legacy_store

    server = _state_server(tmp_path)
    target = _default_store_path(server)
    legacy = _legacy_store_path(server)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"not-a-database")

    store_path = _migrate_legacy_store(legacy, target, logging.getLogger("hal.test"))

    assert store_path == legacy, "a failed migration keeps serving the legacy store"
    assert legacy.read_bytes() == b"not-a-database"
    assert not target.exists(), "an unreadable legacy store must not become the state dir"
    assert not list(legacy.parent.glob("*.tmp"))


def test_failed_publish_keeps_serving_the_legacy_store(tmp_path, monkeypatch):
    """A publish failure must not leave an empty target that blocks migration."""
    from hal.service import _default_store_path, _legacy_store_path, _migrate_legacy_store

    server = _state_server(tmp_path)
    target = _default_store_path(server)
    legacy = _legacy_store_path(server)
    _write_store(legacy, ["rule-1"])

    def _fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("hal.service.os.replace", _fail)

    store_path = _migrate_legacy_store(legacy, target, logging.getLogger("hal.test"))

    assert store_path == legacy
    assert _read_store(legacy) == ["rule-1"]
    assert not target.exists()
    assert not list(target.parent.glob("*.tmp"))
# ------------------------------------------------ Canvas ownership (047ef2b1)


def test_enable_requires_an_open_active_canvas(tmp_path):
    """A rule outside a Canvas, or on a non-active/closed Canvas, cannot run."""
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'

    # No canvas at all: a draft may exist, but enabling is refused.
    bare, _ = service.upsert_rule(owner_id="user:7", name="bare", script=script)
    with pytest.raises(HalStoreError) as excinfo:
        service.set_enabled(owner_id="user:7", rule_id=bare["rule_id"], enabled=True)
    assert "no canvas binding" in str(excinfo.value)

    # Bound to a canvas that is not the active one: still refused.
    bound, _ = service.upsert_rule(
        owner_id="user:7", name="bound", script=script, rule_id=bare["rule_id"],
        expected_revision=1, canvas_id="canvas-b", node_id="node-b",
    )
    with pytest.raises(HalStoreError) as excinfo:
        service.set_enabled(owner_id="user:7", rule_id=bound["rule_id"], enabled=True)
    assert "not the active Canvas" in str(excinfo.value)

    # Activating its Canvas makes the very same rule enable-able.
    service.activate_canvas("user:7", "canvas-b")
    enabled = service.set_enabled(
        owner_id="user:7", rule_id=bound["rule_id"], enabled=True,
    )
    assert enabled["enabled"] == 1
    assert enabled["canvas_id"] == "canvas-b"


def test_only_the_active_canvas_dispatches(tmp_path):
    """Two canvases, two rules: switching the active Canvas switches dispatch."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'
    first = make_rule(service, "user:7", script, name="first", canvas_id="canvas-a")
    service.set_enabled(owner_id="user:7", rule_id=first["rule_id"], enabled=True)
    second = make_rule(service, "user:7", script, name="second", canvas_id="canvas-b")
    service.set_enabled(owner_id="user:7", rule_id=second["rule_id"], enabled=True)

    service.activate_canvas("user:7", "canvas-b")
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1
    execs = service.store.list_active_execs("user:7") + service.store.list_execs("user:7")
    assert {row["rule_id"] for row in execs} == {second["rule_id"]}

    service.activate_canvas("user:7", "canvas-a")
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 2
    all_execs = service.store.list_execs("user:7")
    assert {row["rule_id"] for row in all_execs} == {
        first["rule_id"], second["rule_id"],
    }


def test_close_canvas_stops_dispatch_and_settles_inflight(tmp_path):
    """Closing a Canvas stops its rules and never leaves an execution running."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    script = (
        'if @agent_any #turn_finish then @alice $prompt "start"; '
        'if @alice@TESTINST #turn_finish then @bob $prompt "next".'
    )
    rule = make_rule(service, "user:7", script, canvas_id="canvas-c")
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1
    execs = service.store.list_execs("user:7")
    assert execs[0]["state"] == "active"
    exec_id = execs[0]["exec_id"]

    service.close_canvas("user:7", "canvas-c")
    assert service.store.get_exec("user:7", exec_id)["state"] == "disabled"

    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1  # closed Canvas contributed nothing


def test_delete_rule_removes_it_and_settles_inflight(tmp_path):
    """Deleting a Canvas node's rule leaves no rule and no running execution."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    _prompt_exec(service, rule)

    with pytest.raises(HalStoreError):
        service.delete_rule("user:7", rule["rule_id"], canvas_id="another-canvas")

    removed = service.delete_rule("user:7", rule["rule_id"], canvas_id=TEST_CANVAS_ID)
    assert removed["rule_id"] == rule["rule_id"]
    assert service.store.get_rule("user:7", rule["rule_id"]) is None
    assert service.store.get_exec("user:7", "hx1")["state"] == "disabled"


def test_delete_canvas_removes_every_bound_rule(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'
    one = make_rule(service, "user:7", script, name="one", canvas_id="canvas-d")
    two = make_rule(service, "user:7", script, name="two", canvas_id="canvas-d")
    service.set_enabled(owner_id="user:7", rule_id=one["rule_id"], enabled=True)
    service.set_enabled(owner_id="user:7", rule_id=two["rule_id"], enabled=True)

    assert service.delete_canvas("user:7", "canvas-d") == 2
    assert service.store.get_rule("user:7", one["rule_id"]) is None
    assert service.store.get_rule("user:7", two["rule_id"]) is None
    assert service.store.get_canvas("user:7", "canvas-d") is None


def test_api_delete_rule_guards_the_canvas(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    server = FakeServer(service)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'

    async def scenario():
        async with api_client(server) as client:
            created = await client.post("/hal/rules", json={
                "name": "n1", "script": script,
                "canvas_id": TEST_CANVAS_ID, "node_id": "node-api-delete",
            })
            rule_id = (await created.json())["rule"]["rule_id"]
            wrong = await client.delete(f"/hal/rules/{rule_id}?canvas_id=other-canvas")
            assert wrong.status == 409
            still_there = await client.get("/hal/rules")
            assert len((await still_there.json())["rules"]) == 1
            deleted = await client.delete(f"/hal/rules/{rule_id}?canvas_id={TEST_CANVAS_ID}")
            assert deleted.status == 200
            gone = await client.get("/hal/rules")
            assert (await gone.json())["rules"] == []

    asyncio.run(scenario())


def test_api_activation_confirms_exact_saved_rule_bindings(tmp_path):
    """The activate endpoint requires exact bindings to verify legacy rules."""
    _write_legacy_canvas_store(tmp_path / "hal" / "hal_v1.sqlite")
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    server = FakeServer(service)

    async def scenario():
        async with api_client(server) as client:
            # A malformed node list is refused instead of being ignored.
            bad = await client.post("/hal/canvases/canvas-1/activate", json={"bindings": "nope"})
            assert bad.status == 400
            assert (await bad.json())["error_code"] == "canvas_bindings_invalid"

            # A legacy caller can activate a Canvas without verifying a rule.
            bare = await client.post("/hal/canvases/canvas-1/activate", json={"nodes": ["node-1"]})
            assert bare.status == 200
            pending = await client.get("/hal/rules")
            assert (await pending.json())["rules"][0]["node_verified"] is False

            # With the real node list the same rule is confirmed.
            ok = await client.post(
                "/hal/canvases/canvas-1/activate", json={"bindings": {"node-1": "hllegacy"}},
            )
            assert ok.status == 200
            payload = await ok.json()
            assert payload["canvas"]["verification"]["confirmed_rule_ids"] == ["hllegacy"]
            confirmed = await client.get("/hal/rules")
            assert (await confirmed.json())["rules"][0]["node_verified"] is True

    asyncio.run(scenario())
    run(service._process_owner("user:7"))  # adopt the live feed position
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1


def test_restart_keeps_a_closed_canvas_stopped(tmp_path):
    """Round-1 P1: reopening the store must not resume a closed Canvas."""
    path = tmp_path / "hal" / "hal_v1.sqlite"
    feed = FakeSessionStore()
    adapter = RecordingDispatchAdapter()
    logger = logging.getLogger("hal.test")
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'

    first_store = HalStore(path)
    try:
        first = HalService(
            store=first_store, session_store=feed, dispatch=adapter,
            logger=logger,
        )
        rule = make_rule(first, "user:7", script, canvas_id="canvas-z")
        first.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
        first.close_canvas("user:7", "canvas-z")
    finally:
        first_store.close()

    second_store = HalStore(path)
    try:
        assert second_store.get_canvas("user:7", "canvas-z")["state"] == "closed"
        assert second_store.active_canvas_id("user:7") is None
        second = HalService(
            store=second_store, session_store=feed, dispatch=adapter,
            logger=logger,
        )
        feed.add_event(agent_id="lily")
        run(second._process_owner("user:7"))
        assert adapter.prompt_calls == [], (
            "a restart silently re-adopted the closed Canvas and dispatched"
        )
    finally:
        second_store.close()


def test_open_canvas_reopens_without_activating(tmp_path):
    feed = FakeSessionStore()
    service, _ = make_service(tmp_path, feed)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'
    one = make_rule(service, "user:7", script, name="one", canvas_id="canvas-e")
    make_rule(service, "user:7", script, name="two", canvas_id="canvas-f")
    service.close_canvas("user:7", "canvas-e")

    reopened = service.open_canvas("user:7", "canvas-e")
    assert reopened["state"] == "open"
    assert int(reopened["active"]) == 0
    assert service.active_canvas("user:7") == "canvas-f"
    # It may be enabled again only after an explicit activation.
    with pytest.raises(HalStoreError) as excinfo:
        service.set_enabled(owner_id="user:7", rule_id=one["rule_id"], enabled=True)
    assert "not the active Canvas" in str(excinfo.value)


def test_canvas_switch_blocks_an_already_planned_dispatch(tmp_path, monkeypatch):
    """Round-1 P1: a plan built on Canvas A cannot dispatch after switching to B."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'
    first = make_rule(service, "user:7", script, name="first", canvas_id="canvas-g")
    service.set_enabled(owner_id="user:7", rule_id=first["rule_id"], enabled=True)
    make_rule(service, "user:7", script, name="second", canvas_id="canvas-h")
    # Load happens while Canvas G is active; the switch lands afterwards.
    service.activate_canvas("user:7", "canvas-g")

    original_load = service._load_enabled_rules
    switched = {"done": False}

    async def stale_load(owner_id):
        rules = await original_load(owner_id)
        if not switched["done"]:
            # The operator switches Canvas AFTER the rules were read: exactly
            # the window the round-1 review reproduced.
            switched["done"] = True
            service.activate_canvas(owner_id, "canvas-h")
        return rules

    monkeypatch.setattr(service, "_load_enabled_rules", stale_load)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))

    assert switched["done"] is True
    assert adapter.prompt_calls == [], "Canvas A dispatched after the switch to B"
    execs = service.store.list_execs("user:7")
    assert execs and execs[0]["state"] == "active", "the paused run must stay resumable"


def test_rule_without_a_canvas_node_cannot_enable_or_dispatch(tmp_path):
    """Round-1 P1: an enabled rule with no visible node is never dispatched."""
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    script = 'if @agent_any #turn_finish then @alice $prompt "hi".'

    bare, _ = service.upsert_rule(
        owner_id="user:7", name="bare", script=script, canvas_id=TEST_CANVAS_ID,
    )
    service.activate_canvas("user:7", TEST_CANVAS_ID)
    with pytest.raises(HalStoreError) as excinfo:
        service.set_enabled(owner_id="user:7", rule_id=bare["rule_id"], enabled=True)
    assert "not bound to a Canvas node" in str(excinfo.value)

    # A legacy row enabled without a node (state the UI can no longer produce)
    # must not dispatch either.
    service.store.set_enabled("user:7", bare["rule_id"], True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []


def _write_legacy_canvas_store(path, *, rule_id="hllegacy", node_id="node-1",
                               canvas_id="canvas-1"):
    """Write a pre-Canvas store whose rule names its node only in the key."""
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE hal_rules (
            rule_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            name TEXT NOT NULL, script TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 0,
            enable_cursor INTEGER, wb_enable_cursor INTEGER,
            migration_key TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        """
    )
    now = "2026-11-29T00:00:00Z"
    conn.execute(
        "INSERT INTO hal_rules (rule_id, owner_id, name, script, revision, enabled, "
        "migration_key, created_at, updated_at) VALUES (?,?,?,?,1,1,?,?,?)",
        (
            rule_id, "user:7", "legacy",
            'if @agent_any #turn_finish then @alice $prompt "hi".',
            f"canvas:{canvas_id}:{node_id}", now, now,
        ),
    )
    conn.commit()
    conn.close()


def test_unconfirmed_legacy_binding_never_dispatches_before_the_canvas_opens(tmp_path):
    """Round-3 P1: an inferred node binding is a claim, not a live node.

    The upgrade backfills canvas_id/node_id from the migration key, but the
    node it names may already be deleted. Until a Canvas activation reports the
    Canvas's real nodes, that rule must not dispatch — and it must not be
    silently destroyed either: opening the Canvas with the node present brings
    it back.
    """
    _write_legacy_canvas_store(tmp_path / "hal" / "hal_v1.sqlite")
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)

    migrated = service.store.get_rule("user:7", "hllegacy")
    # The upgrade adopted canvas-1 as the active Canvas, so the rule looks
    # runnable from every older check — only the missing confirmation blocks it.
    assert service.store.active_canvas_id("user:7") == "canvas-1"

    # The upgrade happened on a running instance: one pass adopts the feed
    # position, and the next event is the first one a legacy rule could see.
    run(service._process_owner("user:7"))

    # The behaviour that matters first: no dispatch before the Canvas is opened.
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []
    assert service.store.list_execs("user:7") == []

    assert migrated["canvas_id"] == "canvas-1"
    assert migrated["node_id"] == "node-1"
    assert migrated["enabled"] == 1
    assert migrated["node_verified"] == 0

    with pytest.raises(HalStoreError) as excinfo:
        service.set_enabled(owner_id="user:7", rule_id="hllegacy", enabled=True)
    assert "not confirmed" in str(excinfo.value)

    # Opening the Canvas with its real nodes confirms the binding; dispatch
    # resumes for the same rule without recreating anything.
    activated = service.activate_canvas(
        "user:7", "canvas-1", node_bindings={"node-1": "hllegacy"},
    )
    verification = activated["verification"]
    assert verification["confirmed_rule_ids"] == ["hllegacy"]
    assert verification["stopped_rules"] == []
    assert service.store.get_rule("user:7", "hllegacy")["node_verified"] == 1

    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1


def test_activation_stops_a_rule_whose_node_is_gone(tmp_path):
    """Round-3 P1: opening the Canvas proves the node is gone and stops the rule."""
    _write_legacy_canvas_store(tmp_path / "hal" / "hal_v1.sqlite")
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)

    # One pass adopts the live feed position, as on the upgraded instance.
    run(service._process_owner("user:7"))

    # The reviewer's case: the node was deleted before the upgrade and the
    # Workbench never opened this Canvas. Nothing may dispatch.
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []

    activated = service.activate_canvas("user:7", "canvas-1", node_bindings={"node-1": "another-rule"})

    # The node is gone, so the rule must not run once the Canvas is open either.
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []

    verification = activated["verification"]
    assert verification["confirmed_rule_ids"] == []
    assert [item["rule_id"] for item in verification["stopped_rules"]] == ["hllegacy"]

    rule = service.store.get_rule("user:7", "hllegacy")
    assert rule["enabled"] == 0
    assert rule["node_verified"] == 0
    notices = service.store.list_notices("user:7")
    assert any(n["kind"] == "canvas_node_missing" for n in notices)

    # The rule is stopped, not deleted: restoring the node re-confirms it.
    service.activate_canvas("user:7", "canvas-1", node_bindings={"node-1": "hllegacy"})
    assert service.store.get_rule("user:7", "hllegacy")["node_verified"] == 1


def test_activation_without_a_node_list_does_not_confirm_anything(tmp_path):
    """A caller that sends no nodes cannot silently bless every binding."""
    _write_legacy_canvas_store(tmp_path / "hal" / "hal_v1.sqlite")
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)

    activated = service.activate_canvas("user:7", "canvas-1")
    assert "verification" not in activated
    assert service.store.get_rule("user:7", "hllegacy")["node_verified"] == 0
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []


def test_undo_disables_the_exact_binding_and_legacy_activation_cannot_restore_it(tmp_path):
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    server = FakeServer(service)
    rule = make_rule(service, "user:7", 'if @agent_any #turn_finish then @alice $prompt "hi".')
    rule_id = rule["rule_id"]
    service.set_enabled(owner_id="user:7", rule_id=rule_id, enabled=True)
    path = f"/hal/rules/{rule_id}/disable?canvas_id={rule['canvas_id']}&node_id="

    async def undo():
        async with api_client(server) as client:
            assert (await client.post(path + "other-node")).status == 404
            assert service.store.get_rule("user:7", rule_id)["enabled"] == 1
            assert (await client.post(path + rule["node_id"])).status == 200
            legacy = await client.post(
                f"/hal/canvases/{rule['canvas_id']}/activate", json={"nodes": [rule["node_id"]]},
            )
            assert legacy.status == 200

    run(undo())
    assert service.store.get_rule("user:7", rule_id)["node_verified"] == 0
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert adapter.prompt_calls == []

    service.activate_canvas("user:7", rule["canvas_id"], node_bindings={rule["node_id"]: rule_id})
    service.set_enabled(owner_id="user:7", rule_id=rule_id, enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert len(adapter.prompt_calls) == 1


# HASHI-Fingerprint: hfp_9717a97af9924e26925d98bfde62bb3d


def test_dispatch_follows_the_branch_edited_on_the_canvas(tmp_path):
    """A Canvas edit must change the path HAL actually dispatches along.

    The Canvas is the editing surface, HAL is the executor. Editing the rule
    returns it to draft; the existing enable action applies that exact revision.
    The isolated event after the edit must reach the NEW target and never the
    old one, which is what "visible workflow == real dispatch" means.
    """
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service, "user:7",
        'if @lily #turn_finish then @alice $prompt "first path".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["alice"]

    current = service.store.get_rule("user:7", rule["rule_id"])
    service.upsert_rule(
        owner_id="user:7",
        name="rule",
        script='if @lily #turn_finish then @bob $prompt "second path".',
        rule_id=rule["rule_id"],
        expected_revision=current["revision"],
        canvas_id=TEST_CANVAS_ID,
        node_id=f"node-{TEST_CANVAS_ID}",
    )
    # Saving returns the rule to draft; the Canvas "Enable" action re-applies it.
    edited = service.store.get_rule("user:7", rule["rule_id"])
    assert edited["enabled"] == 0
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)

    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["alice", "bob"]
    assert "second path" in adapter.prompt_calls[-1]["text"]
    assert adapter.prompt_calls[-1]["target_agent"] != "alice"


# HASHI-Fingerprint: hfp_5f7c3d1a9be24d18a6c70e2b4d9f8a13


def test_a_canvas_route_rewrite_keeps_the_binding_and_moves_dispatch(tmp_path):
    """The Canvas edge save is the HAL route, end to end.

    Workbench rewrites only the target token of a single prompt route (its
    ``retargetHalScript``) and saves it with the revision it read, keeping the
    canvas/node binding, then re-enables. This test uses exactly that rewritten
    script, so the two repositories are pinned to the same contract: the
    binding survives the save, and the next isolated event goes to the new
    Agent and never back to the old one.
    """
    feed = FakeSessionStore()
    service, adapter = make_service(tmp_path, feed)
    rule = make_rule(
        service, "user:7",
        'if @lily #turn_finish then @alice $prompt "first path".',
    )
    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))
    assert [call["target_agent"] for call in adapter.prompt_calls] == ["alice"]

    current = service.store.get_rule("user:7", rule["rule_id"])
    # Byte-for-byte the Canvas rewrite of the script above.
    rewritten = 'if @lily #turn_finish then @bob $prompt "first path".'
    saved, created = service.upsert_rule(
        owner_id="user:7",
        name=current["name"],
        script=rewritten,
        rule_id=rule["rule_id"],
        expected_revision=current["revision"],
        canvas_id=TEST_CANVAS_ID,
        node_id=current["node_id"],
    )
    assert created is False
    assert saved["script"] == rewritten
    # Saving returns the rule to draft; the binding it was saved with is still
    # confirmed, so the Canvas re-enable can actually start it again.
    assert saved["enabled"] == 0
    assert int(saved["node_verified"]) == 1
    assert saved["canvas_id"] == TEST_CANVAS_ID
    assert saved["node_id"] == current["node_id"]

    service.set_enabled(owner_id="user:7", rule_id=rule["rule_id"], enabled=True)
    feed.add_event(agent_id="lily")
    run(service._process_owner("user:7"))

    assert [call["target_agent"] for call in adapter.prompt_calls] == ["alice", "bob"]
    assert adapter.prompt_calls[-1]["text"] == "first path"
