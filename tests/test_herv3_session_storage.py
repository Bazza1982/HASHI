"""Storage regressions at the fixed Session boundary, using real SQLite files."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace

import pytest

from orchestrator.her_v2.backend_session import HerBackendSessionCoordinator
from orchestrator.her_v2.session_store import HerSessionStoreError


def begin(coordinator, name, session="one", message="question"):
    transport, _ = coordinator.prepare_transport(
        session_id=session,
        sections=[],
        resources=[],
        user_message=message,
        request_id=name,
        message_id=f"msg-{name}",
        instance_id="test",
        agent_id="agent",
        owner_id="owner",
        hashi_conversation_id=f"chat-{session}",
        context_generation=1,
        workzone_identity="test-zone",
    )
    return coordinator.accept(transport)


def checkpoint(coordinator, turn, messages, **extra):
    return coordinator.record_provider_context_checkpoint(
        turn,
        {
            "provider": "test",
            "model": "test",
            "stage": "execution",
            "boundary": "completed_provider_response",
            "messages": messages,
            **extra,
        },
    )


def request(turn, **facts):
    return {
        "event_id": f"{turn.turn_id}:request",
        "event": "request_received",
        "stage": "initial",
        "role": "primary",
        "payload": {"request": turn.materialized_prompt, **facts},
    }


def test_checkpoint_reuses_content_without_losing_positions_or_turns(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    shared = {"role": "assistant", "content": "answer 😀" * 8192}
    repeated = [shared, {"role": "user", "content": "again"}, shared]
    first = begin(c, "first")
    checkpoint(c, first, repeated)
    c.complete(first, assistant_text="done")
    second = begin(c, "second")
    checkpoint(c, second, repeated)
    checkpoint(c, second, [shared, {"role": "user", "content": "new"}])

    store = HerBackendSessionCoordinator(tmp_path).store
    assert store.provider_context_for_turn("one", first.turn_id)["messages"] == repeated
    assert store.provider_context_for_turn("one", second.turn_id)["messages"] == [
        shared,
        {"role": "user", "content": "new"},
    ]
    # Even after divergence there must be just one live copy of the large body.
    with closing(sqlite3.connect(store.path)) as db:
        assert sum(row.count(shared["content"]) for row in db.iterdump()) == 1


def test_request_history_is_stored_once_but_retries_compare_every_character(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    seed = begin(c, "seed")
    answer = 'first "answer"\n世界 😀' * 5000
    c.complete(seed, assistant_text=answer)
    for index in range(8):
        turn = begin(
            c, f"next-{index}", message=f"literal \\nExchange sequence={index}"
        )
        event = request(turn)
        sequence = c.record_runtime_event(turn, event)
        c.complete(turn, assistant_text="ok")

    reopened = HerBackendSessionCoordinator(tmp_path)
    assert reopened.record_runtime_event(turn, event) == sequence
    with pytest.raises(HerSessionStoreError) as exc:
        reopened.record_runtime_event(
            turn, request(turn, request=turn.materialized_prompt + "!")
        )
    assert exc.value.code == "event_id_conflict"
    with closing(sqlite3.connect(c.store.path)) as db:
        assert db.execute(
            "SELECT count(*) FROM her_session_events WHERE kind = 'runtime_request_received'"
        ).fetchone() == (8,)
        assert (
            db.execute(
                "SELECT sum(length(payload_json)) FROM her_session_events WHERE kind = 'runtime_request_received'"
            ).fetchone()[0]
            < 16_000
        )
        # Count the actual contents of the pool too, not only the event metadata.
        assert db.execute(
            "SELECT count(*) FROM her_session_bodies WHERE instr(body, ?) > 0",
            (answer,),
        ).fetchone() == (1,)


def test_tampered_body_cannot_be_read_or_reused_in_a_new_checkpoint(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    t = begin(c, "first")
    msg = [{"role": "assistant", "content": "saved"}]
    checkpoint(c, t, msg)
    c.complete(t, assistant_text="done")
    other = begin(c, "other")
    with closing(sqlite3.connect(c.store.path)) as db:
        db.execute(
            "UPDATE her_session_bodies SET body = '{}' WHERE item_kind = 'message'"
        )
        db.commit()
    with pytest.raises(HerSessionStoreError) as exc:
        c.store.provider_context_for_turn("one", t.turn_id)
    assert exc.value.code == "provider_context_digest_conflict"
    with pytest.raises(HerSessionStoreError) as exc:
        checkpoint(c, other, msg)
    assert exc.value.code == "body_conflict"
    assert c.store.provider_context_for_turn("one", other.turn_id) is None


def test_event_failure_leaves_no_fragments_or_sequence_gap(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    t = begin(c, "write")
    e = request(t, request="header\n\nExchange sequence=1\n" + "a" * 2048)
    with closing(sqlite3.connect(c.store.path)) as db:
        before = db.execute("SELECT canonical_sequence FROM her_sessions").fetchone()[0]
        db.execute("""
            CREATE TRIGGER interrupt_event BEFORE INSERT ON her_session_events
            WHEN NEW.kind = 'runtime_request_received'
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            c.record_runtime_event(t, e)
        assert db.execute("SELECT count(*) FROM her_session_bodies").fetchone() == (0,)
        db.execute("DROP TRIGGER interrupt_event")
    assert c.record_runtime_event(t, e) == before + 1


def test_session_and_kind_isolation_and_last_reference_cleanup(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    item = {"content": "identical"}
    first = begin(c, "first")
    second = begin(c, "second", session="two")
    for turn in (first, second):
        checkpoint(c, turn, [item, item], reasoning=[item], deferred_followups=[item])
    with closing(sqlite3.connect(c.store.path)) as db:
        assert db.execute("SELECT count(*) FROM her_session_bodies").fetchone() == (6,)
        # Even with identical digests, a foreign body must not be accepted.
        db.execute(
            "UPDATE her_provider_context_items SET body_id = ("
            "SELECT body_id FROM her_session_bodies WHERE session_id='two' AND item_kind='message'"
            ") WHERE session_id='one' AND item_kind='message' AND ordinal=0"
        )
        db.commit()
        with pytest.raises(HerSessionStoreError) as exc:
            c.store.provider_context_for_turn("one", first.turn_id)
        assert exc.value.code == "provider_context_digest_conflict"
        db.execute(
            "UPDATE her_provider_context_items SET body_id = ("
            "SELECT body_id FROM her_session_bodies WHERE session_id='one' AND item_kind='message'"
            ") WHERE session_id='one' AND item_kind='message' AND ordinal=0"
        )
        db.commit()
        checkpoint(c, first, [{"content": "replacement"}])
        assert db.execute(
            "SELECT count(*) FROM her_session_bodies WHERE session_id='one'"
        ).fetchone() == (1,)
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("DELETE FROM her_sessions WHERE session_id='one'")
        db.commit()
        assert db.execute(
            "SELECT DISTINCT session_id FROM her_session_bodies"
        ).fetchall() == [("two",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    context = c.store.provider_context_for_turn("two", second.turn_id)
    assert context["messages"] == [item, item]
    assert context["reasoning"] == context["deferred_followups"] == [item]


def test_divergent_checkpoint_rolls_back_bodies_and_positions_together(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    turn = begin(c, "turn")
    items = [{"content": str(i)} for i in range(405)]
    checkpoint(c, turn, items)
    with closing(sqlite3.connect(c.store.path)) as db:
        db.execute("""
            CREATE TRIGGER simulate_failure BEFORE INSERT ON her_provider_context_items
            BEGIN SELECT RAISE(ABORT, 'write interrupted'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="write interrupted"):
            checkpoint(c, turn, [{"content": "lost"}])
        assert db.execute("SELECT count(*) FROM her_session_bodies").fetchone() == (
            len(items),
        )
    reopened = HerBackendSessionCoordinator(tmp_path)
    assert (
        reopened.store.provider_context_for_turn("one", turn.turn_id)["messages"]
        == items
    )


@pytest.mark.parametrize(
    "damage", ["order", "missing", "foreign", "content", "invalid"]
)
def test_request_reassembly_fails_closed(tmp_path, damage):
    c = HerBackendSessionCoordinator(tmp_path)
    # Marker-like text and metadata supplied by the model or user stay literal.
    chunk = "\n\nExchange sequence=1\nUSER: " + '😀\x00\\"' * 300
    original = "prefix\r\n" + chunk * 2 + "\n\nExchange sequence=2\nend "
    for name in ("one", "two"):
        turn = begin(c, name, session=name)
        event = request(turn, request=original, _request_parts_v1=[42])
        sequence = c.record_runtime_event(turn, event)
    assert c.record_runtime_event(turn, event) == sequence
    with closing(sqlite3.connect(c.store.path)) as db:
        envelope = json.loads(
            db.execute(
                "SELECT payload_json FROM her_session_events "
                "WHERE session_id='two' AND kind='runtime_request_received'"
            ).fetchone()[0]
        )
        ids = envelope["_request_parts_v1"]
        assert ids[1] == ids[2]
        if damage == "missing":
            db.execute("DELETE FROM her_session_bodies WHERE body_id=?", (ids[0],))
        elif damage == "content":
            db.execute(
                "UPDATE her_session_bodies SET body='changed' WHERE body_id=?",
                (ids[1],),
            )
        elif damage == "order":
            ids.reverse()
        elif damage == "invalid":
            ids[0] = True
        else:
            ids[0] = db.execute(
                "SELECT body_id FROM her_session_bodies WHERE session_id='one' AND body='prefix' || char(13,10)"
            ).fetchone()[0]
        db.execute(
            "UPDATE her_session_events SET payload_json=? "
            "WHERE session_id='two' AND kind='runtime_request_received'",
            (json.dumps(envelope),),
        )
        db.commit()
    with pytest.raises(HerSessionStoreError) as exc:
        c.record_runtime_event(turn, event)
    assert exc.value.code == "event_digest_conflict"


@pytest.mark.parametrize("stale", [False, True])
def test_permission_resume_checks_parked_digest_and_restores_exact_batch(
    tmp_path, stale
):
    from orchestrator.permissions.models import RuntimeExecutionBinding
    from orchestrator.permissions.parking import PermissionParkingStore
    from orchestrator.runtime_common import QueuedRequest
    from tests.test_permission_pao_fence import setup_run

    pao, _, accepted, fence, context = setup_run(tmp_path)
    parking = PermissionParkingStore(pao)
    c = HerBackendSessionCoordinator(
        tmp_path, execution_owner={"owner_id": "worker", "pid": 1}
    )
    turn = begin(c, accepted.request_id)
    binding = RuntimeExecutionBinding(
        replace(context, turn_id=turn.turn_id),
        accepted.request_id,
        fence,
        "INSTANCE:agent",
    )
    run = pao.get_run(accepted.run_id)
    claim = {
        "run_id": accepted.run_id,
        "request_id": accepted.request_id,
        "attempt": run["attempt"],
        "attempt_id": f"{accepted.run_id}:attempt:{run['attempt']}",
        "state": run["state"],
        "state_revision": fence,
        "input_digest": run["request_digest"],
    }
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "call", "function": {"name": "lookup", "arguments": '{"x":1}'}}
            ],
        }
    ]
    metadata = checkpoint(
        c,
        turn,
        messages,
        boundary="pending_tool_batch",
        producer_run_claim=claim,
    )
    item = QueuedRequest(
        request_id=accepted.request_id,
        run_id=accepted.run_id,
        owner_id=context.owner_id,
        session_id=context.session_id,
        chat_id=1,
        prompt="write report",
        source="test",
        summary="test",
        created_at="2026-01-01T00:00:00Z",
    )
    parking.park(
        binding,
        item,
        request_id=accepted.request_id,
        operation_id="call",
        state="waiting",
        checkpoint_reference={
            "her_session_id": "one",
            "turn_id": turn.turn_id,
            "producer_run_claim": claim,
            "digest": "stale" if stale else metadata["digest"],
        },
    )
    c.store.mark_permission_waiting(
        session_id="one",
        turn_id=turn.turn_id,
        execution_owner_id="worker",
        expected_digest=metadata["digest"],
    )
    parking.claim_resume(binding)
    successor = replace(
        binding,
        fencing_token=pao.mark_request_running(
            accepted.request_id, worker_id=binding.worker_id
        ),
    )
    ticket = parking.resume_ticket(successor)
    store = HerBackendSessionCoordinator(tmp_path).store
    owner = {"owner_id": "successor", "pid": 2}
    if stale:
        with pytest.raises(HerSessionStoreError) as exc:
            store.adopt_permission_turn(ticket, execution_owner=owner)
        assert exc.value.code == "permission_resume_conflict"
    else:
        assert (
            store.adopt_permission_turn(ticket, execution_owner=owner)["messages"]
            == messages
        )


@pytest.mark.parametrize("legacy_followups", [False, True])
def test_legacy_inline_positions_survive_upgrade_and_incremental_append(
    tmp_path, legacy_followups
):
    c = HerBackendSessionCoordinator(tmp_path)
    turn = begin(c, "inline")
    items = [{"role": "user", "content": "retained"}]
    checkpoint(c, turn, items)
    # Model both previous item schemas, with their exact original inline values.
    with closing(sqlite3.connect(c.store.path)) as db:
        with db:
            db.execute("ALTER TABLE her_provider_context_items RENAME TO source_items")
            kinds = "'message', 'reasoning'" + (
                ", 'deferred_followup'" if legacy_followups else ""
            )
            db.execute(f"""
                CREATE TABLE her_provider_context_items(
                    session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                    item_kind TEXT NOT NULL CHECK(item_kind IN ({kinds})),
                    ordinal INTEGER NOT NULL, payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL,
                    PRIMARY KEY(session_id,turn_id,item_kind,ordinal),
                    FOREIGN KEY(session_id,turn_id) REFERENCES her_turns(session_id,turn_id) ON DELETE CASCADE
                )
            """)
            db.execute("""
                INSERT INTO her_provider_context_items
                SELECT i.session_id, i.turn_id, i.item_kind, i.ordinal, b.body, i.payload_digest
                FROM source_items i JOIN her_session_bodies b ON b.body_id=i.body_id
            """)
            db.execute("DROP TABLE source_items")
            db.execute("DROP TABLE her_session_bodies")

    def open_reader(_):
        store = HerBackendSessionCoordinator(tmp_path).store
        return store.provider_context_for_turn("one", turn.turn_id)["messages"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(open_reader, range(3))) == [items] * 3
    c = HerBackendSessionCoordinator(tmp_path)
    extended = items + [{"role": "assistant", "content": "new"}]
    checkpoint(c, turn, extended, deferred_followups=[{"text": "resume"}])
    assert open_reader(None) == extended
    with closing(sqlite3.connect(c.store.path)) as db:
        assert db.execute(
            "SELECT count(*),count(body_id) FROM her_provider_context_items"
        ).fetchone() == (3, 2)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_concurrent_delivery_does_not_duplicate_fragments_or_events(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    turn = begin(c, "request")
    long = "plain" * 500
    event = request(turn, request=long + "\n\nExchange sequence=1\n" + long)
    workers = [HerBackendSessionCoordinator(tmp_path) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        sequences = list(
            pool.map(lambda worker: worker.record_runtime_event(turn, event), workers)
        )
    assert len(set(sequences)) == 1
    with closing(sqlite3.connect(c.store.path)) as db:
        assert db.execute("SELECT count(*) FROM her_session_bodies").fetchone() == (2,)
        assert db.execute(
            "SELECT count(*) FROM her_session_events WHERE kind='runtime_request_received'"
        ).fetchone() == (1,)


def test_unexpanded_requests_and_other_event_facts_remain_inline(tmp_path):
    c = HerBackendSessionCoordinator(tmp_path)
    turn = begin(c, "plain")
    for name, text in [
        ("plain", "long text" * 600),
        ("small", "small\n\nExchange sequence=1"),
        ("other", "other\n\nExchange sequence=1" * 400),
    ]:
        event = request(turn, request=text)
        event["event_id"] = name
        if name == "other":
            event["event"] = "commentary"
        seq = c.record_runtime_event(turn, event)
        with closing(sqlite3.connect(c.store.path)) as db:
            row = db.execute(
                "SELECT payload_json FROM her_session_events WHERE canonical_sequence=?",
                (seq,),
            ).fetchone()
            assert json.loads(row[0])["facts"] == event["payload"]
            assert db.execute("SELECT count(*) FROM her_session_bodies").fetchone() == (
                0,
            )
