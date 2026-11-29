"""HAL durable store: CRUD, revision conflicts, idempotent execution rows."""
import pytest

from hal import compile_hal
from hal.runtime import EXEC_ACTIVE, EXEC_FAILED
from hal.store import HalStore, HalStoreError


@pytest.fixture()
def store(tmp_path):
    s = HalStore(tmp_path / "hal" / "hal_v1.sqlite")
    yield s
    s.close()


SCRIPT = 'if @agent_any #turn_finish then @lily $prompt "hi".'


def test_upsert_creates_and_updates_with_revision(store):
    rule, created = store.upsert_rule(owner_id="user:7", name="n1", script=SCRIPT)
    assert created is True
    assert rule["revision"] == 1
    assert rule["enabled"] == 0

    updated, created = store.upsert_rule(
        owner_id="user:7", name="n1", script=SCRIPT, rule_id=rule["rule_id"],
        expected_revision=1,
    )
    assert created is False
    assert updated["revision"] == 2

    with pytest.raises(HalStoreError):
        store.upsert_rule(
            owner_id="user:7", name="n1", script=SCRIPT, rule_id=rule["rule_id"],
            expected_revision=1,
        )


def test_upsert_rejects_blank_fields(store):
    with pytest.raises(HalStoreError):
        store.upsert_rule(owner_id="user:7", name="", script=SCRIPT)
    with pytest.raises(HalStoreError):
        store.upsert_rule(owner_id="user:7", name="n", script="  ")


def test_enable_toggle_and_owner_scoping(store):
    rule, _ = store.upsert_rule(owner_id="user:7", name="n", script=SCRIPT)
    assert store.enabled_owner_ids() == []
    store.set_enabled("user:7", rule["rule_id"], True)
    assert store.enabled_owner_ids() == ["user:7"]
    assert store.enabled_rule_count() == 1
    # Another owner cannot see or flip it.
    assert store.get_rule("user:8", rule["rule_id"]) is None
    assert store.set_enabled("user:8", rule["rule_id"], False) is None
    store.set_enabled("user:7", rule["rule_id"], False)
    assert store.enabled_owner_ids() == []


def test_create_exec_is_unique_per_rule_and_event(store):
    program = compile_hal(SCRIPT)
    ok = store.create_exec(
        owner_id="user:7", rule_id="r1", rule_revision=1, rule_name="n",
        workflow_index=0, exec_id="hx1", trigger_event_id="evt-1",
        trigger_agent="@lily@hashi4", trigger_kind="run.completed",
        program_blob=program,
    )
    assert ok is True
    dup = store.create_exec(
        owner_id="user:7", rule_id="r1", rule_revision=1, rule_name="n",
        workflow_index=0, exec_id="hx2", trigger_event_id="evt-1",
        trigger_agent="@lily@hashi4", trigger_kind="run.completed",
        program_blob=program,
    )
    assert dup is False
    row = store.get_exec("user:7", "hx1")
    assert row["state"] == EXEC_ACTIVE
    assert row["stage"] == 0


def test_exec_lifecycle_and_receipts(store):
    program = compile_hal(SCRIPT)
    store.create_exec(
        owner_id="user:7", rule_id="r1", rule_revision=1, rule_name="n",
        workflow_index=0, exec_id="hx1", trigger_event_id="evt-1",
        trigger_agent="@lily@hashi4", trigger_kind="run.completed",
        program_blob=program,
    )
    store.upsert_receipt(
        exec_id="hx1", stage=0, idempotency_key="hal:hx1:0", kind="prompt",
        target="@lily", payload="hi", state="dispatched", detail="accepted",
    )
    assert store.get_receipt("hx1", 0)["state"] == "dispatched"
    store.update_exec("hx1", stage=1, state=EXEC_FAILED, detail="boom")
    assert store.get_exec("user:7", "hx1")["state"] == EXEC_FAILED
    assert store.list_active_execs("user:7") == []
    assert len(store.list_execs("user:7")) == 1


def test_consumed_events_are_once_only(store):
    assert store.mark_exec_event_consumed("hx1", "evt-9") is True
    assert store.mark_exec_event_consumed("hx1", "evt-9") is False
    assert store.mark_exec_event_consumed("hx1", "evt-10") is True


def test_cursor_defaults_and_advances(store):
    assert store.get_cursor("user:7") == -1
    store.set_cursor("user:7", 12)
    assert store.get_cursor("user:7") == 12
    store.set_cursor("user:7", 15)
    assert store.get_cursor("user:7") == 15


def _new_exec(store, rule, exec_id="hx1"):
    program = compile_hal(SCRIPT)
    store.create_exec(
        owner_id="user:7", rule_id=rule["rule_id"], rule_revision=rule["revision"],
        rule_name="n", workflow_index=0, exec_id=exec_id, trigger_event_id="evt-1",
        trigger_agent="@lily@hashi4", trigger_kind="run.completed", program_blob=program,
    )


def test_enable_rule_atomic_conflict_writes_nothing(store):
    rule, _ = store.upsert_rule(owner_id="user:7", name="n", script=SCRIPT)
    store.set_cursor("user:7", 100)
    with pytest.raises(HalStoreError):
        store.enable_rule(
            owner_id="user:7", rule_id=rule["rule_id"],
            expected_revision=99, baseline_cursor=150,
        )
    r = store.get_rule("user:7", rule["rule_id"])
    assert r["enabled"] == 0
    assert r["enable_cursor"] is None
    assert store.get_cursor("user:7") == 100  # owner cursor untouched on conflict


def test_enable_rule_anchors_owner_cursor_only_when_absent(store):
    rule_a, _ = store.upsert_rule(owner_id="user:7", name="a", script=SCRIPT)
    rule_b, _ = store.upsert_rule(owner_id="user:7", name="b", script=SCRIPT)
    store.enable_rule(
        owner_id="user:7", rule_id=rule_a["rule_id"],
        expected_revision=None, baseline_cursor=42,
    )
    assert store.get_cursor("user:7") == 42
    # A second enable must not move the shared owner cursor (that would drop
    # already-consumed history for rule A).
    store.enable_rule(
        owner_id="user:7", rule_id=rule_b["rule_id"],
        expected_revision=None, baseline_cursor=99,
    )
    assert store.get_cursor("user:7") == 42
    assert store.get_rule("user:7", rule_a["rule_id"])["enable_cursor"] == 42
    assert store.get_rule("user:7", rule_b["rule_id"])["enable_cursor"] == 99


def _canvas_rule(store, name="n", canvas_id="canvas-1", node_id="node-1"):
    """A rule on an open, active Canvas node: the only dispatchable shape."""
    rule, _ = store.upsert_rule(
        owner_id="user:7", name=name, script=SCRIPT,
        canvas_id=canvas_id, node_id=node_id,
    )
    store.activate_canvas("user:7", canvas_id)
    return rule


def test_admit_stage_dispatch_atomic(store):
    rule = _canvas_rule(store)
    store.set_enabled("user:7", rule["rule_id"], True)
    _new_exec(store, rule)
    res = store.admit_stage_dispatch(
        owner_id="user:7", rule_id=rule["rule_id"], exec_id="hx1", stage=0,
        idempotency_key="hal:hx1:0", kind="prompt", target="@lily", payload="hi",
        pre_state="pending",
    )
    assert res == "admitted"
    assert store.get_receipt("hx1", 0)["state"] == "pending"


def test_admit_stage_dispatch_refuses_disabled_rule(store):
    rule = _canvas_rule(store)
    _new_exec(store, rule)  # rule never enabled
    res = store.admit_stage_dispatch(
        owner_id="user:7", rule_id=rule["rule_id"], exec_id="hx1", stage=0,
        idempotency_key="hal:hx1:0", kind="prompt", target="@lily", payload="hi",
        pre_state="pending",
    )
    assert res == "rule_disabled"
    assert store.get_receipt("hx1", 0) is None


def test_admit_stage_dispatch_refuses_settled_exec(store):
    rule = _canvas_rule(store)
    store.set_enabled("user:7", rule["rule_id"], True)
    _new_exec(store, rule)
    store.update_exec("hx1", state="disabled", detail="rule disabled")
    res = store.admit_stage_dispatch(
        owner_id="user:7", rule_id=rule["rule_id"], exec_id="hx1", stage=0,
        idempotency_key="hal:hx1:0", kind="prompt", target="@lily", payload="hi",
        pre_state="pending",
    )
    assert res == "exec_not_active"
    assert store.get_receipt("hx1", 0) is None


def test_admit_stage_dispatch_never_overwrites_terminal_receipt(store):
    rule = _canvas_rule(store)
    store.set_enabled("user:7", rule["rule_id"], True)
    _new_exec(store, rule)
    store.upsert_receipt(
        exec_id="hx1", stage=0, idempotency_key="hal:hx1:0", kind="prompt",
        target="@lily", payload="hi", state="dispatched", detail="accepted",
    )
    res = store.admit_stage_dispatch(
        owner_id="user:7", rule_id=rule["rule_id"], exec_id="hx1", stage=0,
        idempotency_key="hal:hx1:0", kind="prompt", target="@lily", payload="hi",
        pre_state="pending",
    )
    assert res == "already_terminal"
    assert store.get_receipt("hx1", 0)["state"] == "dispatched"


def test_closed_canvas_stays_closed_across_a_restart(tmp_path):
    """Reopening the store must not resurrect a Canvas the operator closed."""
    path = tmp_path / "hal" / "hal_v1.sqlite"
    first = HalStore(path)
    try:
        rule = _canvas_rule(first)
        first.set_enabled("user:7", rule["rule_id"], True)
        first.close_canvas("user:7", "canvas-1")
        assert first.active_canvas_id("user:7") is None
    finally:
        first.close()

    second = HalStore(path)
    try:
        canvas = second.get_canvas("user:7", "canvas-1")
        assert canvas["state"] == "closed"
        assert int(canvas["active"]) == 0
        assert second.active_canvas_id("user:7") is None, (
            "a restart re-adopted the closed Canvas"
        )
    finally:
        second.close()


def test_open_reopens_a_closed_canvas_without_taking_over(store):
    """Explicit open clears `closed` but never steals the active slot."""
    _canvas_rule(store)  # canvas-1 becomes active
    store.upsert_rule(
        owner_id="user:7", name="m", script=SCRIPT,
        canvas_id="canvas-2", node_id="node-2",
    )
    store.activate_canvas("user:7", "canvas-2")
    store.close_canvas("user:7", "canvas-1")

    reopened = store.open_canvas("user:7", "canvas-1")
    assert reopened["state"] == "open"
    assert int(reopened["active"]) == 0
    assert store.active_canvas_id("user:7") == "canvas-2"


def test_admit_stage_dispatch_refuses_a_canvas_that_is_no_longer_active(store):
    """A dispatch already planned for Canvas A cannot land after switching to B."""
    rule = _canvas_rule(store)
    store.set_enabled("user:7", rule["rule_id"], True)
    _new_exec(store, rule)
    store.activate_canvas("user:7", "canvas-2")
    res = store.admit_stage_dispatch(
        owner_id="user:7", rule_id=rule["rule_id"], exec_id="hx1", stage=0,
        idempotency_key="hal:hx1:0", kind="prompt", target="@lily", payload="hi",
        pre_state="pending",
    )
    assert res == "canvas_inactive"
    assert store.get_receipt("hx1", 0) is None


def test_admit_stage_dispatch_refuses_a_rule_without_a_node(store):
    """An enabled rule with no Canvas node is invisible data and never runs."""
    rule, _ = store.upsert_rule(
        owner_id="user:7", name="n", script=SCRIPT, canvas_id="canvas-1",
    )
    store.activate_canvas("user:7", "canvas-1")
    store.set_enabled("user:7", rule["rule_id"], True)
    _new_exec(store, rule)
    res = store.admit_stage_dispatch(
        owner_id="user:7", rule_id=rule["rule_id"], exec_id="hx1", stage=0,
        idempotency_key="hal:hx1:0", kind="prompt", target="@lily", payload="hi",
        pre_state="pending",
    )
    assert res == "canvas_inactive"
    assert store.get_receipt("hx1", 0) is None


def test_advance_and_fail_never_overwrite_disabled(store):
    rule, _ = store.upsert_rule(owner_id="user:7", name="n", script=SCRIPT)
    _new_exec(store, rule)
    store.update_exec("hx1", state="disabled", detail="rule disabled")
    assert store.advance_exec_if_active(
        owner_id="user:7", exec_id="hx1", stage=1, state="completed"
    ) is False
    assert store.fail_exec_if_active(
        owner_id="user:7", exec_id="hx1", detail="boom"
    ) is False
    assert store.get_exec("user:7", "hx1")["state"] == "disabled"


def test_concurrent_enable_rule_does_not_corrupt_baselines(store):
    from concurrent.futures import ThreadPoolExecutor

    rule_a, _ = store.upsert_rule(owner_id="user:7", name="a", script=SCRIPT)
    rule_b, _ = store.upsert_rule(owner_id="user:7", name="b", script=SCRIPT)

    def enable(rid):
        store.enable_rule(
            owner_id="user:7", rule_id=rid, expected_revision=None, baseline_cursor=42
        )

    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(enable, [rule_a["rule_id"], rule_b["rule_id"]]))

    assert store.get_rule("user:7", rule_a["rule_id"])["enable_cursor"] == 42
    assert store.get_rule("user:7", rule_b["rule_id"])["enable_cursor"] == 42
    # The shared owner cursor is anchored exactly once, never clobbered.
    assert store.get_cursor("user:7") == 42


def test_migration_key_schema_migration_on_existing_store(tmp_path):
    import sqlite3

    path = tmp_path / "hal" / "hal_v1.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Simulate a pre-migration_key store: hal_rules without the new column.
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE hal_rules (
            rule_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            name TEXT NOT NULL, script TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 0,
            enable_cursor INTEGER,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_hal_rules_owner ON hal_rules(owner_id);
        """
    )
    conn.commit()
    conn.close()

    # Opening the pre-existing store must add the column + unique index without
    # crashing, and the create/find contract must work on the migrated schema.
    s = HalStore(path)
    try:
        rule, created = s.upsert_rule(
            owner_id="user:7", name="n1", script=SCRIPT, migration_key="hea:1@A",
        )
        assert created is True
        assert rule["migration_key"] == "hea:1@A"
        found = s.find_rule_by_migration_key("user:7", "hea:1@A")
        assert found is not None
        assert found["rule_id"] == rule["rule_id"]

        # Reopen to prove the migrated schema (column + index) persists.
        s.close()
        s = HalStore(path)
        found2 = s.find_rule_by_migration_key("user:7", "hea:1@A")
        assert found2 is not None
        assert found2["rule_id"] == rule["rule_id"]
    finally:
        s.close()
def test_canvas_migration_disables_orphans_and_backfills_bindings(tmp_path):
    """Opening an old store enforces: no enabled rule outside a Canvas.

    A rule with a Canvas migration key keeps running and gains canvas_id/node_id;
    an enabled rule with no Canvas provenance is stopped (not deleted) and a
    notice explains why. The active Canvas is adopted once from the surviving
    enabled rule.
    """
    import sqlite3

    path = tmp_path / "hal" / "hal_v1.sqlite"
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
        ("hlkept", "user:7", "kept", SCRIPT, "canvas:canvas-1:node-1", now, now),
    )
    conn.execute(
        "INSERT INTO hal_rules (rule_id, owner_id, name, script, revision, enabled, "
        "migration_key, created_at, updated_at) VALUES (?,?,?,?,1,1,?,?,?)",
        ("hlorphan", "user:7", "orphan", SCRIPT, None, now, now),
    )
    conn.commit()
    conn.close()

    s = HalStore(path)
    try:
        kept = s.get_rule("user:7", "hlkept")
        orphan = s.get_rule("user:7", "hlorphan")
        assert kept["canvas_id"] == "canvas-1"
        assert kept["node_id"] == "node-1"
        assert kept["enabled"] == 1
        assert orphan["enabled"] == 0
        assert orphan["canvas_id"] is None
        assert s.active_canvas_id("user:7") == "canvas-1"
        assert s.list_canvases("user:7")[0]["canvas_id"] == "canvas-1"
        notices = s.list_notices("user:7")
        assert any(n["kind"] == "canvas_orphan_disabled" for n in notices)
    finally:
        s.close()


def test_node_verification_migration_distrusts_existing_canvas_bindings(tmp_path):
    """An instance that already ran the Canvas migration must not trust it.

    That build backfilled ``canvas_id``/``node_id`` from the migration key
    without ever seeing the node, so the upgrade to this version has to mark
    every one of those bindings unconfirmed — including the ones that already
    look fully bound.
    """
    import sqlite3

    path = tmp_path / "hal" / "hal_v1.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE hal_rules (
            rule_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            name TEXT NOT NULL, script TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 1,
            enable_cursor INTEGER, wb_enable_cursor INTEGER,
            migration_key TEXT, canvas_id TEXT, node_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE hal_canvases (
            owner_id TEXT NOT NULL, canvas_id TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'open', active INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL, PRIMARY KEY (owner_id, canvas_id)
        );
        """
    )
    now = "2026-11-29T00:00:00Z"
    conn.execute(
        "INSERT INTO hal_rules (rule_id, owner_id, name, script, revision, enabled, "
        "migration_key, canvas_id, node_id, created_at, updated_at) "
        "VALUES (?,?,?,?,1,1,?,?,?,?,?)",
        ("hlbound", "user:7", "bound", SCRIPT, "canvas:canvas-1:node-1",
         "canvas-1", "node-1", now, now),
    )
    conn.execute(
        "INSERT INTO hal_canvases (owner_id, canvas_id, state, active, updated_at) "
        "VALUES ('user:7','canvas-1','open',1,?)",
        (now,),
    )
    conn.commit()
    conn.close()

    s = HalStore(path)
    try:
        rule = s.get_rule("user:7", "hlbound")
        assert rule["canvas_id"] == "canvas-1"
        assert rule["node_id"] == "node-1"
        assert rule["node_verified"] == 0, "an inherited binding must not be trusted"
        # Confirming it is an explicit, separate act.
        s.activate_canvas("user:7", "canvas-1", node_bindings={"node-1": rule["rule_id"]})
        assert s.get_rule("user:7", "hlbound")["node_verified"] == 1
    finally:
        s.close()


# HASHI-Fingerprint: hfp_1a8547dce6b446f69a5d6009ef471ff1

def test_card_rework_batch_is_created_updated_and_cleared(store):
    """The per-card batch: baseline moves, the escalation latch is one-shot."""
    assert store.get_card_rework("user:7", "card-1") is None

    store.open_rework_batch(owner_id="user:7", card_id="card-1", baseline=1)
    record = store.get_card_rework("user:7", "card-1")
    assert record["baseline"] == 1 and record["escalated"] is False

    # An escalation sets the latch and opens the rescuer's batch.
    store.open_rework_batch(owner_id="user:7", card_id="card-1", baseline=4, escalated=True)
    record = store.get_card_rework("user:7", "card-1")
    assert record["baseline"] == 4 and record["escalated"] is True
    assert record["escalated_at"]

    # A plain reopen keeps the latch unless it is explicitly cleared, and an
    # owner intervention clears both the baseline and the latch.
    store.open_rework_batch(owner_id="user:7", card_id="card-1", baseline=5)
    assert store.get_card_rework("user:7", "card-1")["escalated"] is True
    store.open_rework_batch(owner_id="user:7", card_id="card-1", baseline=6, escalated=False)
    record = store.get_card_rework("user:7", "card-1")
    assert record["baseline"] == 6 and record["escalated"] is False

    # Cards are scoped per owner and an empty id never becomes a row.
    assert store.get_card_rework("user:8", "card-1") is None
    store.open_rework_batch(owner_id="user:7", card_id="  ", baseline=1)
    assert store.get_card_rework("user:7", "  ") is None


def test_a_human_reopen_retires_the_queued_takeover_in_one_step(store):
    """The new batch and the old rescue never exist side by side."""
    store.open_rework_batch(owner_id="user:7", card_id="card-1", baseline=3, escalated=True)
    store.mark_card_escalation_pending(
        owner_id="user:7", card_id="card-1", exec_id="hx-queued"
    )

    retired = store.reopen_rework_batch(owner_id="user:7", card_id="card-1", baseline=7)

    assert retired == "hx-queued"
    record = store.get_card_rework("user:7", "card-1")
    assert record["baseline"] == 7 and record["escalated"] is False
    assert record["escalated_at"] is None
    assert store.get_card_escalation("user:7", "card-1") is None

    # Nothing queued: the reopen is still a plain reopen of the batch.
    assert store.reopen_rework_batch(owner_id="user:7", card_id="card-1", baseline=9) is None
    assert store.get_card_rework("user:7", "card-1")["baseline"] == 9


def test_a_takeover_commits_only_from_its_accepted_dispatch_receipt(store):
    """An attempt cannot reopen the budget before the Run confirms acceptance."""
    rule, _ = store.upsert_rule(
        owner_id="user:7", name="n", script=SCRIPT, canvas_id="rework", node_id="node-1",
    )
    store.activate_canvas("user:7", "rework")
    store.set_enabled("user:7", rule["rule_id"], True)
    _new_exec(store, rule)
    store.mark_card_escalation_pending(owner_id="user:7", card_id="card-1", exec_id="hx1")

    # Accepted, but nothing recorded WHERE it started: refuse, write nothing.
    assert (
        store.commit_card_escalation(owner_id="user:7", card_id="card-1", exec_id="hx1")
        == "unbound"
    )
    assert store.get_card_rework("user:7", "card-1") is None
    assert (store.get_card_escalation("user:7", "card-1") or {}).get("exec_id") == "hx1"

    # The pending receipt alone cannot reopen the budget.
    assert store.admit_stage_dispatch(
        owner_id="user:7", rule_id=rule["rule_id"], exec_id="hx1", stage=0,
        idempotency_key="hal:hx1:0", kind="prompt", target="@mimi", payload="hi",
        pre_state="pending",
    ) == "admitted"
    assert (
        store.commit_card_escalation(owner_id="user:7", card_id="card-1", exec_id="hx1")
        == "unbound"
    )
    for round_number in (4, 5):
        store.upsert_receipt(
            exec_id="hx1", stage=0, idempotency_key="hal:hx1:0", kind="prompt",
            target="@mimi", payload="hi", state="dispatched", detail="accepted",
            accepted_round=round_number,
        )
    assert store.get_receipt("hx1", 0)["accepted_round"] == 4

    # A different execution can never spend it.
    assert (
        store.commit_card_escalation(owner_id="user:7", card_id="card-1", exec_id="hx-other")
        == "stale"
    )

    assert (
        store.commit_card_escalation(owner_id="user:7", card_id="card-1", exec_id="hx1")
        == "committed"
    )
    record = store.get_card_rework("user:7", "card-1")
    assert record["baseline"] == 4 and record["escalated"] is True
    assert store.get_card_escalation("user:7", "card-1") is None

    # Re-queueing another execution never inherits the previous start line.
    store.mark_card_escalation_pending(owner_id="user:7", card_id="card-1", exec_id="hx2")
    assert (
        store.commit_card_escalation(owner_id="user:7", card_id="card-1", exec_id="hx2")
        == "unbound"
    )
