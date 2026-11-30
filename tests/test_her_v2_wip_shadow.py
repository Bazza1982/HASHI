"""Regression cover for the HERV3 WIP shadow comparison.

A long-lived HER Session can hold tens of megabytes of runtime payloads.
``compare_wip_shadow`` used to pull every historical payload into memory and
filter by ``turn_id`` in Python, which raised ``MemoryError`` inside a live
turn and (through the adapter) skipped durable turn closeout.
"""

from __future__ import annotations

import contextlib

from orchestrator.her_v2.backend_session import HerBackendSessionCoordinator


def _sections():
    return [
        {
            "key": "permanent_system",
            "title": "PERMANENT SYSTEM INSTRUCTIONS",
            "text": "Follow policy.",
            "authority": "permanent_system",
            "rank": 0,
            "protected": True,
            "metadata": {},
            "order": 0,
        },
        {
            "key": "current_user_request",
            "title": "CURRENT USER REQUEST",
            "text": "transport-owned current message",
            "authority": "current_user",
            "rank": 3,
            "protected": True,
            "metadata": {},
            "order": 1,
        },
    ]


def _prepare(coordinator, *, request_id: str, message: str):
    return coordinator.prepare_transport(
        session_id="her-session-shadow",
        sections=_sections(),
        resources=[],
        user_message=message,
        request_id=request_id,
        message_id=f"message-{request_id}",
        instance_id="HASHI7",
        agent_id="agent1",
        owner_id="owner-1",
        hashi_conversation_id="hashi-conversation-shadow",
        context_generation=1,
        workzone_identity="workzone-a",
        revoked_resource_ids=(),
    )


def _runtime_event(store, accepted, *, event_id, event, stage, blob=0):
    store.record_runtime_event(
        session_id=accepted.session_id,
        turn_id=accepted.turn_id,
        record={
            "event_id": event_id,
            "event": event,
            "stage": stage,
            "payload": {"blob": "x" * blob} if blob else {},
        },
    )


def test_compare_wip_shadow_filters_by_turn_in_sql(tmp_path, monkeypatch):
    coordinator = HerBackendSessionCoordinator(tmp_path / "state")
    store = coordinator.store

    first_transport, _ = _prepare(
        coordinator, request_id="turn-history", message="Old question"
    )
    first = coordinator.accept(first_transport)
    for index in range(4):
        _runtime_event(
            store,
            first,
            event_id=f"history-{index}",
            event="stage_started",
            stage="execution",
            blob=400_000,
        )
    coordinator.complete(first, assistant_text="Old answer")

    second_transport, _ = _prepare(
        coordinator, request_id="turn-current", message="Current question"
    )
    second = coordinator.accept(second_transport)
    _runtime_event(
        store,
        second,
        event_id="current-kept",
        event="stage_started",
        stage="execution",
    )
    _runtime_event(
        store,
        second,
        event_id="current-request-received",
        event="request_received",
        stage="intake",
    )
    _runtime_event(
        store,
        second,
        event_id="current-wip-journal",
        event="stage_completed",
        stage="wip_journal",
    )

    statements: list[str] = []
    original_connect = store._connect

    @contextlib.contextmanager
    def traced_connect():
        with original_connect() as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(store, "_connect", traced_connect)

    result = store.compare_wip_shadow(
        session_id=second.session_id,
        turn_id=second.turn_id,
        wip_event_ids=["current-kept", "current-extra"],
    )

    # Same parity semantics as the in-memory filter: request_received and
    # wip_journal projections stay excluded, other turns stay invisible.
    assert result["canonical_event_count"] == 1
    assert result["wip_event_count"] == 2
    assert result["missing_from_wip"] == []
    assert result["extra_in_wip"] == ["current-extra"]
    assert result["parity"] is False

    # The turn filter and the projection belong to SQL: no statement may
    # select the whole payload history any more.
    normalised = [" ".join(statement.split()) for statement in statements]
    history_scans = [
        statement
        for statement in normalised
        if "kind LIKE 'runtime_%'" in statement
    ]
    assert history_scans, "expected the parity comparison to query events"
    assert all(
        "json_extract(payload_json, '$.turn_id')" in statement
        for statement in history_scans
    )
    assert all(
        "json_extract(payload_json, '$.external_event_id')" in statement
        and "SELECT payload_json" not in statement
        for statement in history_scans
    )
# HASHI-Fingerprint: hfp_4b037531136848d8844d275612126c3d
