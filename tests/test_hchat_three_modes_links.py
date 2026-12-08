"""Cross-transport behaviour of the three HChat reply modes.

The first review round found three broken links: a receipt never reached the
next turn's model input, an explicit policy was silently dropped on the
cross-instance routes, and the act-on-reply turn could still call the HChat
sender itself.  These tests drive the real code paths for all three.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

from orchestrator.bridge_memory import BridgeContextAssembler, BridgeMemoryStore
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.hchat_egress_fence import arm_fence, fence_blocking, release_fence
from orchestrator.hchat_reply_policy import (
    ACT_ON_REPLY_INSTRUCTION,
    REPLY_POLICY_ACT_ON_REPLY,
    REPLY_POLICY_NO_REPLY,
    inbound_reply_policy,
)
from orchestrator.session_store import SessionStore
from remote.protocol_manager import ProtocolManager
from tests.test_session_store import _complete
from tools import hchat_send, protocol_send


def _archive_runtime(store: SessionStore, owner: str = "user:1") -> FlexibleAgentRuntime:
    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.name = "yun"
    runtime.logger = Mock()
    runtime.session_store = store
    runtime.global_config = SimpleNamespace(owner_scope_id=owner)
    return runtime


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------
# P1 1: the archived receipt is part of the next turn's real model input.
# --------------------------------------------------------------------------

def test_archived_receipt_reaches_the_next_turn_model_input(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    owner, agent = "user:1", "yun"
    store.ensure_default_session(owner_id=owner, agent_id=agent)
    session = store.resolve_primary_session(
        owner_id=owner, agent_id=agent, establish=True
    )
    _complete(
        store,
        session_id=session["session_id"],
        owner_id=owner,
        agent_id=agent,
        request_id="turn-1",
        key="turn-1",
        text="please merge the doc",
        answer="merged it",
    )
    runtime = _archive_runtime(store, owner)
    assert runtime.archive_hchat_reply(
        from_agent="yuhuan",
        from_instance="HASHI1",
        text="done, merged at noon",
        message_id="msg-42",
    )

    exchanges = store.recent_exchanges(session["session_id"])
    archived = [
        row for row in exchanges if str(row["exchange_id"]).startswith("message:")
    ]

    assert len(archived) == 1
    assert archived[0]["assistant_text"] == "done, merged at noon"
    assert archived[0]["hchat_reply_from_agent"] == "yuhuan"
    assert archived[0]["hchat_reply_from_instance"] == "HASHI1"

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assembler = BridgeContextAssembler(BridgeMemoryStore(workspace), None)
    prompt = assembler.build_prompt_payload(
        "and now?",
        "her-v2",
        recent_exchanges=exchanges,
    )["final_prompt"]

    assert "done, merged at noon" in prompt
    # The reply is somebody else's words, not this Agent's own answer.
    assert "HCHAT REPLY FROM yuhuan@HASHI1" in prompt
    assert "please merge the doc" in prompt


def test_archived_receipt_is_bounded_by_session_and_generation(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    owner, agent = "user:1", "yun"
    store.ensure_default_session(owner_id=owner, agent_id=agent)
    first = store.resolve_primary_session(
        owner_id=owner, agent_id=agent, establish=True
    )
    second = store.create_session(owner_id=owner, agent_id=agent)
    runtime = _archive_runtime(store, owner)
    assert runtime.archive_hchat_reply(
        from_agent="yuhuan",
        from_instance="HASHI1",
        text="only for the first conversation",
        message_id="msg-43",
    )

    other = store.recent_exchanges(second["session_id"])
    assert [row for row in other if row["exchange_id"].startswith("message:")] == []

    store.start_fresh_generation(first["session_id"], reason="user_fresh")
    after_fresh = store.recent_exchanges(first["session_id"])
    assert [row for row in after_fresh if row["exchange_id"].startswith("message:")] == []


def test_fixed_incremental_turns_get_pending_receipts_until_the_next_run(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    owner, agent = "user:1", "yun"
    store.ensure_default_session(owner_id=owner, agent_id=agent)
    session = store.resolve_primary_session(
        owner_id=owner, agent_id=agent, establish=True
    )
    runtime = _archive_runtime(store, owner)
    assert runtime.archive_hchat_reply(
        from_agent="yuhuan",
        from_instance="HASHI1",
        text="the peer answered while nothing was running",
        message_id="msg-44",
    )

    pending = store.pending_hchat_replies(session["session_id"])

    assert [item["text"] for item in pending] == [
        "the peer answered while nothing was running"
    ]

    _complete(
        store,
        session_id=session["session_id"],
        owner_id=owner,
        agent_id=agent,
        request_id="turn-2",
        key="turn-2",
        text="thanks for waiting",
        answer="noted",
    )

    assert store.pending_hchat_replies(session["session_id"]) == []


def test_transcript_projection_names_the_agent_that_answered(tmp_path):
    from orchestrator.chat_transcript_projection import build_chat_projection

    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    owner, agent = "user:1", "yun"
    store.ensure_default_session(owner_id=owner, agent_id=agent)
    runtime = _archive_runtime(store, owner)
    assert runtime.archive_hchat_reply(
        from_agent="Yuhuan",
        from_instance="hashi2",
        text="done, merged at noon",
        message_id="msg-45",
    )
    session = store.resolve_primary_session(
        owner_id=owner, agent_id=agent, establish=True
    )

    projection = build_chat_projection(
        store, session=session, owner_id=owner, limit=50
    )
    replies = [
        row for row in projection["messages"] if row.get("channel") == "hchat-reply"
    ]

    assert len(replies) == 1
    assert replies[0]["hchat_from_agent"] == "yuhuan"
    assert replies[0]["hchat_from_instance"] == "HASHI2"


# --------------------------------------------------------------------------
# P1 2: an explicit policy survives the LAN and Exchange routes, or is refused.
# --------------------------------------------------------------------------

def test_lan_frame_carries_the_explicit_policy():
    payload = protocol_send._build_message_payload(
        source_instance="HASHI1",
        from_agent="yun",
        to_agent="yuhuan",
        target_instance="HASHI2",
        text="nightly backup finished",
        ttl=60,
        conversation_id="conv-1",
        reply_policy=REPLY_POLICY_NO_REPLY,
    )

    assert payload["reply_policy"] == "no_reply"

    default_payload = protocol_send._build_message_payload(
        source_instance="HASHI1",
        from_agent="yun",
        to_agent="yuhuan",
        target_instance="HASHI2",
        text="ordinary message",
        ttl=60,
        conversation_id="conv-2",
    )
    assert "reply_policy" not in default_payload


def _lan_manager(tmp_path: Path) -> ProtocolManager:
    hashi_root = tmp_path / "hashi"
    hashi_root.mkdir()
    (hashi_root / "instances.json").write_text('{"instances": {}}', encoding="utf-8")
    (hashi_root / "secrets.json").write_text(
        json.dumps({"hashi_remote_shared_token": "test-shared-token"}),
        encoding="utf-8",
    )
    return ProtocolManager(
        hashi_root=hashi_root,
        instance_info={"instance_id": "HASHI1"},
        peer_registry=None,
        workbench_port=18800,
        use_tls=False,
    )


def test_lan_receive_hands_the_policy_to_the_local_turn(tmp_path, monkeypatch):
    manager = _lan_manager(tmp_path)
    captured: dict = {}

    monkeypatch.setattr(
        manager,
        "get_local_agents_snapshot",
        lambda: [{"agent_name": "yun"}],
    )
    monkeypatch.setattr(manager, "_save_inflight", lambda: None)
    monkeypatch.setattr(
        manager,
        "_frontend_session_store",
        lambda: SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1"),
    )
    monkeypatch.setattr(
        "orchestrator.hchat_freshness_gate.check_hchat_freshness_and_register",
        lambda **kwargs: (True, None),
    )

    async def fake_enqueue(*args, **kwargs):
        captured.update(kwargs)
        return {"request_id": "req-lan-1", "run_id": "run-1", "session_id": "sess-1"}

    monkeypatch.setattr(manager, "_enqueue_local_prompt", fake_enqueue)

    status, body = asyncio.run(
        manager.handle_protocol_message(
            {
                "message_type": "agent_message",
                "message_id": "msg-lan-1",
                "idempotency_key": "hchat:msg-lan-1",
                "conversation_id": "conv-1",
                "from_instance": "HASHI2",
                "from_agent": "yuhuan",
                "to_instance": "HASHI1",
                "to_agent": "yun",
                "originated_at": _now(),
                "ttl": 120,
                "route_trace": ["HASHI2"],
                "reply_policy": "no_reply",
                "body": {"text": "nightly backup finished"},
            }
        )
    )

    assert status == 202
    assert captured["reply_policy"] == "no_reply"
    assert body["state"] == "delivered_to_local_queue"


def test_lan_enqueue_seals_the_policy_for_the_local_workbench(tmp_path, monkeypatch):
    from orchestrator.message_context import (
        CONNECTOR_EVIDENCE_METADATA_KEY,
        verify_connector_evidence,
    )

    manager = _lan_manager(tmp_path)
    captured: dict = {}
    text = "[hchat from yuhuan@HASHI2] nightly backup finished"

    def fake_post(url, payload, timeout=10):
        captured.update(payload)
        return {"ok": True, "request_id": "req-1"}

    monkeypatch.setattr(manager, "_post_json", fake_post)
    monkeypatch.setattr(manager, "_probe_local_workbench", lambda host, port: True)
    monkeypatch.setattr(
        manager, "_local_workbench_routes", lambda: [("127.0.0.1", 18800)]
    )

    asyncio.run(
        manager._enqueue_local_prompt(
            "yun",
            text,
            exchange_kind="message",
            message_id="msg-1",
            conversation_id="conv-1",
            from_instance="HASHI2",
            from_agent="yuhuan",
            reply_policy="no_reply",
        )
    )

    claims = verify_connector_evidence(
        manager._hashi_root,
        evidence=captured["request_metadata"][CONNECTOR_EVIDENCE_METADATA_KEY],
        prompt=text,
    )
    assert claims is not None
    context = claims["_hchat_context"]
    assert context["reply_policy"] == "no_reply"
    assert inbound_reply_policy({"_hchat_context": context}) == REPLY_POLICY_NO_REPLY


def test_lan_receipt_reply_is_archived_without_a_turn(tmp_path, monkeypatch):
    manager = _lan_manager(tmp_path)
    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1")
    owner = "user:1"
    store.ensure_default_session(owner_id=owner, agent_id="yun")
    enqueued: list = []

    monkeypatch.setattr(
        manager, "get_local_agents_snapshot", lambda: [{"agent_name": "yun"}]
    )
    monkeypatch.setattr(manager, "_save_inflight", lambda: None)
    monkeypatch.setattr(manager, "_frontend_session_store", lambda: store)
    monkeypatch.setattr(
        manager, "_outbound_correlation_for", lambda _mid: {}
    )
    monkeypatch.setattr(
        manager,
        "_enqueue_local_prompt",
        lambda *args, **kwargs: enqueued.append(kwargs) or "req-should-not-run",
    )

    status, body = asyncio.run(
        manager.handle_protocol_message(
            {
                "message_type": "agent_reply",
                "message_id": "msg-lan-reply-1",
                "idempotency_key": "hchat:msg-lan-reply-1",
                "conversation_id": "conv-1",
                "from_instance": "HASHI2",
                "from_agent": "yuhuan",
                "to_instance": "HASHI1",
                "to_agent": "yun",
                "in_reply_to": "msg-original-1",
                "originated_at": _now(),
                "ttl": 120,
                "route_trace": ["HASHI2"],
                "body": {"text": "done, merged at noon"},
            }
        )
    )

    assert status == 202
    assert body["archived"] is True
    assert enqueued == []
    session = store.resolve_primary_session(owner_id=owner, agent_id="yun", establish=True)
    archived = [
        message
        for message in store.recent_messages(session["session_id"], owner_id=owner)
        if message.get("source") == "hchat-reply"
    ]
    assert [message["text"] for message in archived] == ["done, merged at noon"]


def test_lan_act_on_reply_is_decided_by_the_senders_own_record(tmp_path, monkeypatch):
    manager = _lan_manager(tmp_path)
    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1")
    store.ensure_default_session(owner_id="user:1", agent_id="yun")
    enqueued: list = []

    monkeypatch.setattr(
        manager, "get_local_agents_snapshot", lambda: [{"agent_name": "yun"}]
    )
    monkeypatch.setattr(manager, "_save_inflight", lambda: None)
    monkeypatch.setattr(manager, "_frontend_session_store", lambda: store)
    # The reply itself carries no field: only our own record says a turn is due.
    monkeypatch.setattr(
        manager,
        "_outbound_correlation_for",
        lambda _mid: {"reply_policy": REPLY_POLICY_ACT_ON_REPLY},
    )

    async def fake_enqueue(*args, **kwargs):
        enqueued.append({"args": args, "kwargs": kwargs})
        return {"request_id": "req-act-1", "session_id": "sess-1", "run_id": "run-1"}

    monkeypatch.setattr(manager, "_enqueue_local_prompt", fake_enqueue)

    status, body = asyncio.run(
        manager.handle_protocol_message(
            {
                "message_type": "agent_reply",
                "message_id": "msg-lan-reply-2",
                "idempotency_key": "hchat:msg-lan-reply-2",
                "conversation_id": "conv-2",
                "from_instance": "HASHI2",
                "from_agent": "yuhuan",
                "to_instance": "HASHI1",
                "to_agent": "yun",
                "in_reply_to": "msg-original-2",
                "originated_at": _now(),
                "ttl": 120,
                "route_trace": ["HASHI2"],
                "body": {"text": "I cannot finish this card today"},
            }
        )
    )

    assert status == 202
    assert len(enqueued) == 1
    kwargs = enqueued[0]["kwargs"]
    assert kwargs["act_on_reply"] is True
    prompt = enqueued[0]["args"][1]
    assert ACT_ON_REPLY_INSTRUCTION in prompt
    assert "I cannot finish this card today" in prompt
    assert body["state"] == "reply_delivered_locally"


def test_exchange_route_refuses_an_explicit_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(
        hchat_send,
        "_local_exchange_request",
        lambda *args, **kwargs: pytest.fail("the Exchange route must not be used"),
    )

    ok = hchat_send._send_via_exchange_transport(
        {"global": {"bridge_home": str(tmp_path)}},
        destination=hchat_send.PublicAddress.parse("yuhuan@lan.home"),
        from_agent="yun",
        source_instance="HASHI1",
        text="nightly backup finished",
        message_id="msg-exchange-1",
        conversation_id="conv-3",
        message_type="agent_message",
        in_reply_to=None,
        reply_policy=REPLY_POLICY_NO_REPLY,
    )

    assert ok is False


class _ExchangeRuntime:
    name = "reviewer"
    startup_success = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def enqueue_api_text(self, text, **kwargs):
        self.calls.append((text, kwargs))
        return "request_exchange_1"


def _exchange_service(tmp_path):
    from orchestrator.exchange_ingress import ExchangeIngressService

    runtime = _ExchangeRuntime()
    store = SessionStore(
        tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI2"
    )
    service = ExchangeIngressService(
        hashi_root=tmp_path,
        runtime_map=lambda: {"reviewer": runtime},
        session_store=store,
    )
    return service, runtime, store


def test_exchange_receipt_reply_is_archived_without_a_turn(tmp_path):
    from tests.test_exchange_ingress import (
        _configure,
        _evidence,
        _record_original_outbound,
        _reply_delivery,
    )

    _configure(tmp_path)
    delivery = _reply_delivery()
    _record_original_outbound(tmp_path, delivery)
    prompt, evidence = _evidence(tmp_path, delivery)
    service, runtime, store = _exchange_service(tmp_path)

    service.accept(evidence=evidence, prompt=prompt)
    scheduled = asyncio.run(service.schedule(evidence=evidence, prompt=prompt))

    assert scheduled.state == "displayed"
    assert runtime.calls == []
    with store._connection() as connection:
        rows = connection.execute(
            "SELECT text, source, run_id, history_eligible FROM messages "
            "WHERE source LIKE 'hchat-exchange%'"
        ).fetchall()
    assert [(row["text"], row["source"]) for row in rows] == [
        ("Review complete.", "hchat-exchange-reply")
    ]
    assert rows[0]["run_id"] is None
    assert rows[0]["history_eligible"] == 1


def test_exchange_reply_never_starts_a_turn_from_its_own_field(tmp_path):
    """A reply is decided by our own send record, never by the answer.

    Exchange v1 send frames cannot carry a policy and the sender refuses the
    explicit modes on that route, so our record is always the default receipt.
    A policy claimed by the answer itself therefore must not start a turn.
    """

    from tests.test_exchange_ingress import (
        _configure,
        _evidence,
        _record_original_outbound,
        _reply_delivery,
    )

    _configure(tmp_path)
    delivery = _reply_delivery()
    delivery["reply_policy"] = "act_on_reply"
    _record_original_outbound(tmp_path, delivery)
    prompt, evidence = _evidence(tmp_path, delivery)
    service, runtime, store = _exchange_service(tmp_path)

    service.accept(evidence=evidence, prompt=prompt)
    scheduled = asyncio.run(service.schedule(evidence=evidence, prompt=prompt))

    assert runtime.calls == []
    assert scheduled.state == "displayed"
    with store._connection() as connection:
        rows = connection.execute(
            "SELECT text, source, run_id FROM messages "
            "WHERE source LIKE 'hchat-exchange%'"
        ).fetchall()
    assert [(row["text"], row["source"]) for row in rows] == [
        ("Review complete.", "hchat-exchange-reply")
    ]
    assert rows[0]["run_id"] is None


def test_exchange_no_reply_message_reaches_the_turn_as_one_way(tmp_path):
    from tests.test_exchange_ingress import _configure, _delivery, _evidence

    _configure(tmp_path)
    delivery = _delivery()
    delivery["reply_policy"] = "no_reply"
    prompt, evidence = _evidence(tmp_path, delivery)
    service, runtime, _store = _exchange_service(tmp_path)

    service.accept(evidence=evidence, prompt=prompt)
    asyncio.run(service.schedule(evidence=evidence, prompt=prompt))

    assert len(runtime.calls) == 1
    _text, kwargs = runtime.calls[0]
    context = kwargs["request_metadata"]["_hchat_context"]
    assert inbound_reply_policy({"_hchat_context": context}) == REPLY_POLICY_NO_REPLY


# --------------------------------------------------------------------------
# P1 3: the act-on-reply turn cannot use the HChat sender against its peer.
# --------------------------------------------------------------------------

def test_act_on_reply_fence_blocks_the_real_send_entry(tmp_path, monkeypatch):
    bridge_home = tmp_path / "hashi"
    bridge_home.mkdir()
    monkeypatch.setattr(
        hchat_send,
        "_load_config",
        lambda: {"global": {"bridge_home": str(bridge_home)}, "agents": []},
    )
    cfg = hchat_send._load_config()

    assert arm_fence(
        bridge_home,
        agent="yun",
        peer_agent="yuhuan",
        peer_instance="HASHI2",
        request_id="msg-original-2",
    )

    assert fence_blocking(
        bridge_home,
        agent="yun",
        to_agent="yuhuan",
        target_instance="HASHI2",
    ) is not None
    assert (
        hchat_send._hchat_channel_egress_allowed(
            cfg,
            from_agent="yun",
            to_agent="yuhuan",
            target_instance="HASHI2",
            source_instance="HASHI1",
        )
        is False
    )

    # Another Agent, another peer, and the same peer on a different instance are
    # untouched.
    assert (
        hchat_send._hchat_channel_egress_allowed(
            cfg,
            from_agent="may",
            to_agent="yuhuan",
            target_instance="HASHI2",
            source_instance="HASHI1",
        )
        is True
    )
    assert (
        hchat_send._hchat_channel_egress_allowed(
            cfg,
            from_agent="yun",
            to_agent="lily",
            target_instance="HASHI2",
            source_instance="HASHI1",
        )
        is True
    )

    assert release_fence(bridge_home, agent="yun", peer_agent="yuhuan")
    assert (
        hchat_send._hchat_channel_egress_allowed(
            cfg,
            from_agent="yun",
            to_agent="yuhuan",
            target_instance="HASHI2",
            source_instance="HASHI1",
        )
        is True
    )


def test_expired_fence_stops_blocking(tmp_path):
    bridge_home = tmp_path / "hashi"
    bridge_home.mkdir()
    assert arm_fence(
        bridge_home,
        agent="yun",
        peer_agent="yuhuan",
        ttl_seconds=60,
    )
    path = bridge_home / "state" / "hchat_egress_fence.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for entry in data["fences"].values():
        entry["expires_at"] = 1
    path.write_text(json.dumps(data), encoding="utf-8")

    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None


def _act_metadata(message_id: str = "msg-original-2") -> dict:
    return {
        "hchat_act_on_reply": True,
        "_hchat_context": {
            "from_agent": "yuhuan",
            "from_instance": "HASHI2",
            "message_id": message_id,
        },
    }


def _act_runtime(tmp_path: Path, *, accepted: str | None = "req-act-1"):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    bridge_home = tmp_path / "hashi"
    bridge_home.mkdir(exist_ok=True)
    runtime = _archive_runtime(store)
    runtime.error_logger = Mock()
    runtime.global_config = SimpleNamespace(
        owner_scope_id="user:1", bridge_home=str(bridge_home)
    )
    runtime.enqueue_request = AsyncMock(return_value=accepted)
    runtime._primary_chat_id = Mock(return_value="chat-1")
    return runtime, bridge_home


def test_admission_arms_no_fence_and_the_turn_arms_its_own(tmp_path):
    runtime, bridge_home = _act_runtime(tmp_path)
    metadata = _act_metadata()

    async def run_turn():
        return await runtime.enqueue_api_text(
            "act on the reply",
            source="hchat-reply:yuhuan",
            deliver_to_telegram=False,
            request_metadata=metadata,
        )

    result = asyncio.run(run_turn())

    assert result == "req-act-1"
    item_metadata = runtime.enqueue_request.await_args.kwargs["request_metadata"]
    # Admission alone arms nothing, so a reused Run cannot leave an ownerless
    # entry behind.
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None
    assert "_hchat_fence_id" not in item_metadata
    assert "_hchat_fence_id" not in metadata

    # The turn that actually reads the reply arms its own entry, and arming it
    # again for the same turn keeps that one entry.
    from orchestrator import runtime_lifecycle

    turn = SimpleNamespace(request_id="req-act-1", request_metadata=item_metadata)
    runtime_lifecycle.arm_hchat_egress_fence_for_request(runtime, turn)
    armed = fence_blocking(bridge_home, agent="yun", to_agent="yuhuan")
    assert armed is not None
    assert item_metadata["_hchat_fence_id"] == armed["fence_id"]
    runtime_lifecycle.arm_hchat_egress_fence_for_request(runtime, turn)
    still = fence_blocking(bridge_home, agent="yun", to_agent="yuhuan")
    assert still is not None and still["fence_id"] == armed["fence_id"]

    # Suppressing the automatic reply is not the end of the turn, so it must
    # not release anything yet.
    asyncio.run(
        runtime._hchat_route_reply(
            SimpleNamespace(
                prompt="",
                request_id="req-act-1",
                request_metadata=item_metadata,
            ),
            "x",
        )
    )
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is not None

    from orchestrator import runtime_lifecycle

    runtime_lifecycle.release_hchat_egress_fence_for_request(
        runtime,
        SimpleNamespace(request_id="req-act-1", request_metadata=item_metadata),
    )

    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None


def test_rejected_admission_leaves_no_fence(tmp_path):
    runtime, bridge_home = _act_runtime(tmp_path, accepted=None)

    async def run_turn():
        return await runtime.enqueue_api_text(
            "act on the reply",
            source="hchat-reply:yuhuan",
            deliver_to_telegram=False,
            request_metadata=_act_metadata(),
        )

    assert asyncio.run(run_turn()) is None
    # Nothing will ever run, and nothing was armed for it to release.
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None


def test_replayed_admission_leaves_no_extra_fence(tmp_path):
    """A repeated delivery reuses the Run; it must not leave a second fence."""

    runtime, bridge_home = _act_runtime(tmp_path)

    async def run_turn():
        return await runtime.enqueue_api_text(
            "act on the reply",
            source="hchat-reply:yuhuan",
            deliver_to_telegram=False,
            request_metadata=_act_metadata(),
            idempotency_key="hchat:msg-original-2",
        )

    # First delivery admits the turn; the turn starts, is fenced, and finishes.
    assert asyncio.run(run_turn()) == "req-act-1"
    from orchestrator import runtime_lifecycle

    first_metadata = runtime.enqueue_request.await_args.kwargs["request_metadata"]
    first_turn = SimpleNamespace(
        request_id="req-act-1", request_metadata=first_metadata
    )
    runtime_lifecycle.arm_hchat_egress_fence_for_request(runtime, first_turn)
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is not None
    runtime_lifecycle.release_hchat_egress_fence_for_request(runtime, first_turn)
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None

    # The same delivery arrives again and admission hands back the existing
    # Run instead of queueing a new one.  Nothing starts, so nothing is armed.
    assert asyncio.run(run_turn()) == "req-act-1"
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None


def test_failed_admission_leaves_no_fence_and_reraises(tmp_path):
    runtime, bridge_home = _act_runtime(tmp_path)
    runtime.enqueue_request = AsyncMock(side_effect=RuntimeError("admission exploded"))

    async def run_turn():
        return await runtime.enqueue_api_text(
            "act on the reply",
            source="hchat-reply:yuhuan",
            deliver_to_telegram=False,
            request_metadata=_act_metadata(),
        )

    with pytest.raises(RuntimeError):
        asyncio.run(run_turn())

    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None


def test_two_turns_for_the_same_peer_do_not_release_each_other(tmp_path):
    runtime, bridge_home = _act_runtime(tmp_path)
    first = dict(_act_metadata("msg-a"))
    second = dict(_act_metadata("msg-b"))

    async def run_turn(metadata):
        return await runtime.enqueue_api_text(
            "act on the reply",
            source="hchat-reply:yuhuan",
            deliver_to_telegram=False,
            request_metadata=metadata,
        )

    from orchestrator import runtime_lifecycle

    asyncio.run(run_turn(first))
    first_turn = SimpleNamespace(
        request_id="req-first",
        request_metadata=runtime.enqueue_request.await_args.kwargs["request_metadata"],
    )
    runtime_lifecycle.arm_hchat_egress_fence_for_request(runtime, first_turn)
    asyncio.run(run_turn(second))
    second_turn = SimpleNamespace(
        request_id="req-second",
        request_metadata=runtime.enqueue_request.await_args.kwargs["request_metadata"],
    )
    runtime_lifecycle.arm_hchat_egress_fence_for_request(runtime, second_turn)
    first_metadata = first_turn.request_metadata
    second_metadata = second_turn.request_metadata
    assert first_metadata["_hchat_fence_id"] != second_metadata["_hchat_fence_id"]

    runtime_lifecycle.release_hchat_egress_fence_for_request(runtime, first_turn)
    # The second turn is still reading the same peer, so it is still fenced.
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is not None

    runtime_lifecycle.release_hchat_egress_fence_for_request(
        runtime,
        SimpleNamespace(request_id="req-second", request_metadata=second_metadata),
    )
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None


# --------------------------------------------------------------------------
# Round 2 P1 1: a one-way (DO NOT REPLY) message never answers at completion.
# --------------------------------------------------------------------------


def _lan_message(*, policy: str | None, message_id: str = "msg-oneway-1") -> dict:
    payload = {
        "message_type": "agent_message",
        "message_id": message_id,
        "idempotency_key": f"hchat:{message_id}",
        "conversation_id": "conv-oneway",
        "from_instance": "HASHI2",
        "from_agent": "yuhuan",
        "to_instance": "HASHI1",
        "to_agent": "yun",
        "originated_at": _now(),
        "ttl": 120,
        "route_trace": ["HASHI2"],
        "body": {"text": "nightly backup finished"},
    }
    if policy:
        payload["reply_policy"] = policy
    return payload


def _completed_lan_manager(tmp_path, monkeypatch, payload: dict):
    manager = _lan_manager(tmp_path)
    sent: list = []
    statuses: list = []

    monkeypatch.setattr(
        manager, "get_local_agents_snapshot", lambda: [{"agent_name": "yun"}]
    )
    monkeypatch.setattr(manager, "_save_inflight", lambda: None)
    monkeypatch.setattr(
        manager,
        "_frontend_session_store",
        lambda: SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1"),
    )
    monkeypatch.setattr(
        "orchestrator.hchat_freshness_gate.check_hchat_freshness_and_register",
        lambda **kwargs: (True, None),
    )

    async def fake_enqueue(*args, **kwargs):
        return {"request_id": "req-lan-9", "run_id": "run-9", "session_id": "sess-9"}

    async def fake_poll(*args, **kwargs):
        return {"state": "completed", "text": "backup result body"}

    async def fake_dispatch(item, reply_text):
        sent.append(reply_text)
        return {"sent": True, "known_failure": False, "state": "delivered"}

    async def fake_status(item, status, *, reason=None):
        statuses.append(status)
        return True

    monkeypatch.setattr(manager, "_enqueue_local_prompt", fake_enqueue)
    monkeypatch.setattr(manager, "_poll_session_result", fake_poll)
    monkeypatch.setattr(manager, "_dispatch_agent_reply", fake_dispatch)
    monkeypatch.setattr(manager, "_send_delivery_status", fake_status)

    status, _body = asyncio.run(manager.handle_protocol_message(dict(payload)))
    assert status == 202
    item = manager._inflight[payload["message_id"]]
    return manager, item, sent, statuses


def test_lan_one_way_message_sends_no_reply_at_completion(tmp_path, monkeypatch):
    manager, item, sent, statuses = _completed_lan_manager(
        tmp_path, monkeypatch, _lan_message(policy="no_reply")
    )

    # Reload the durable record the way a restarted sidecar would, so the
    # recovery path is the one under test.
    recovered = json.loads(json.dumps(item))
    assert asyncio.run(manager._advance_inflight_item(recovered, now=1_700_000_000.0))

    assert sent == []
    assert recovered["state"] == "reply_suppressed"
    assert statuses == ["executed"]
    assert item["reply_policy"] == "no_reply"


def test_lan_default_message_still_answers_at_completion(tmp_path, monkeypatch):
    manager, item, sent, _statuses = _completed_lan_manager(
        tmp_path, monkeypatch, _lan_message(policy=None)
    )

    assert item["reply_policy"] == "receipt"
    recovered = json.loads(json.dumps(item))
    assert asyncio.run(manager._advance_inflight_item(recovered, now=1_700_000_000.0))

    assert sent == ["backup result body"]
    assert recovered["state"] == "reply_sent"


# --------------------------------------------------------------------------
# Round 2 P1 2: a delayed reply keeps the decision our own record produced.
# --------------------------------------------------------------------------


def test_lan_reply_cannot_start_a_turn_from_its_own_field(tmp_path, monkeypatch):
    manager = _lan_manager(tmp_path)
    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1")
    store.ensure_default_session(owner_id="user:1", agent_id="yun")
    enqueued: list = []

    monkeypatch.setattr(
        manager, "get_local_agents_snapshot", lambda: [{"agent_name": "yun"}]
    )
    monkeypatch.setattr(manager, "_save_inflight", lambda: None)
    monkeypatch.setattr(manager, "_frontend_session_store", lambda: store)
    # Our own record is gone, so the answer is a receipt no matter what it says.
    monkeypatch.setattr(manager, "_outbound_correlation_for", lambda _mid: {})

    async def fake_enqueue(*args, **kwargs):
        enqueued.append(kwargs)
        return "req-should-not-run"

    monkeypatch.setattr(manager, "_enqueue_local_prompt", fake_enqueue)

    status, body = asyncio.run(
        manager.handle_protocol_message(
            {
                "message_type": "agent_reply",
                "message_id": "msg-lan-reply-9",
                "idempotency_key": "hchat:msg-lan-reply-9",
                "conversation_id": "conv-9",
                "from_instance": "HASHI2",
                "from_agent": "yuhuan",
                "to_instance": "HASHI1",
                "to_agent": "yun",
                "in_reply_to": "msg-original-9",
                "originated_at": _now(),
                "ttl": 120,
                "route_trace": ["HASHI2"],
                "reply_policy": "act_on_reply",
                "body": {"text": "I cannot finish this card today"},
            }
        )
    )

    assert status == 202
    assert enqueued == []
    assert body["archived"] is True


def test_lan_delayed_act_on_reply_keeps_its_decision_through_confirmation(
    tmp_path, monkeypatch
):
    """A delayed answer still starts the turn our own record asked for.

    The whole chain is real: the LAN frame is received, the freshness gate
    registers the confirmation because the answer is hours old, and releasing
    that confirmation starts exactly one act-on-reply turn.
    """

    from orchestrator.hchat_freshness_gate import execute_confirmed_hchat
    from orchestrator.ingress_confirmation import IngressConfirmationService

    manager = _lan_manager(tmp_path)
    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1")
    store.ensure_default_session(owner_id="user:1", agent_id="yun")

    monkeypatch.setattr(
        manager, "get_local_agents_snapshot", lambda: [{"agent_name": "yun"}]
    )
    monkeypatch.setattr(manager, "_save_inflight", lambda: None)
    monkeypatch.setattr(manager, "_frontend_session_store", lambda: store)
    # Our own record is what makes this answer a turn, not anything it carries.
    monkeypatch.setattr(
        manager,
        "_outbound_correlation_for",
        lambda _mid: {"reply_policy": REPLY_POLICY_ACT_ON_REPLY},
    )

    async def unexpected_enqueue(*args, **kwargs):
        pytest.fail("a stale answer must wait for confirmation, not run now")

    monkeypatch.setattr(manager, "_enqueue_local_prompt", unexpected_enqueue)

    two_hours_ago = (
        datetime.now(timezone.utc).replace(microsecond=0)
    ).timestamp() - 7200
    status, body = asyncio.run(
        manager.handle_protocol_message(
            {
                "message_type": "agent_reply",
                "message_id": "msg-lan-reply-11",
                "idempotency_key": "hchat:msg-lan-reply-11",
                "conversation_id": "conv-11",
                "from_instance": "HASHI2",
                "from_agent": "yuhuan",
                "to_instance": "HASHI1",
                "to_agent": "yun",
                "in_reply_to": "msg-original-11",
                "originated_at": datetime.fromtimestamp(
                    two_hours_ago, timezone.utc
                ).isoformat().replace("+00:00", "Z"),
                "ttl": 120,
                "route_trace": ["HASHI2"],
                "body": {"text": "I cannot finish this card today"},
            }
        )
    )

    assert status == 202
    assert body["confirmation_required"] is True
    confirmation_id = body["confirmation_id"]

    record = IngressConfirmationService(store).get(confirmation_id, owner_id="user:1")
    assert record["payload"]["reply_policy"] == REPLY_POLICY_ACT_ON_REPLY

    runtime = _ConfirmedReplyRuntime()
    asyncio.run(
        execute_confirmed_hchat(
            record,
            runtime_map_fn=lambda: {"yun": runtime},
            session_store=_ConfirmedReplyStore(),
        )
    )

    assert len(runtime.calls) == 1
    assert ACT_ON_REPLY_INSTRUCTION in runtime.calls[0][0]
    assert "I cannot finish this card today" in runtime.calls[0][0]


class _ConfirmedReplyRuntime:
    name = "yun"
    startup_success = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def enqueue_api_text(self, text, **kwargs):
        self.calls.append((text, kwargs))
        return "req-confirmed-1"


class _ConfirmedReplyStore:
    """A release that starts a turn must never fall through to the archive."""

    def get_run_by_request(self, request_id):
        return {"run_id": "run-confirmed-1", "request_id": request_id}

    def append_presentation_message(self, **_kwargs):
        raise AssertionError(
            "a confirmed act-on-reply reply must start a turn, not be archived"
        )


def _confirmed_reply_record(*, policy: str | None) -> dict:
    payload = {
        "is_reply": True,
        "to_agent": "yun",
        "text": "I cannot finish this card today",
        "from_agent": "yuhuan",
        "from_instance": "HASHI2",
        "message_id": "msg-original-10",
        "in_reply_to": "msg-original-10",
    }
    if policy:
        payload["reply_policy"] = policy
    return {
        "confirmation_id": "conf-10",
        "session_id": "sess-10",
        "owner_id": "user:1",
        "payload": payload,
    }


def test_confirmed_act_on_reply_starts_exactly_one_turn():
    from orchestrator.hchat_freshness_gate import execute_confirmed_hchat

    runtime = _ConfirmedReplyRuntime()
    run_id = asyncio.run(
        execute_confirmed_hchat(
            _confirmed_reply_record(policy=REPLY_POLICY_ACT_ON_REPLY),
            runtime_map_fn=lambda: {"yun": runtime},
            session_store=_ConfirmedReplyStore(),
        )
    )

    assert run_id == "run-confirmed-1"
    assert len(runtime.calls) == 1
    prompt, kwargs = runtime.calls[0]
    assert ACT_ON_REPLY_INSTRUCTION in prompt
    assert "I cannot finish this card today" in prompt
    assert kwargs["request_metadata"]["hchat_act_on_reply"] is True
    assert (
        kwargs["request_metadata"]["_hchat_context"]["reply_policy"]
        == REPLY_POLICY_ACT_ON_REPLY
    )
    # A replay of the same confirmation collapses onto the same turn.
    assert kwargs["idempotency_key"] == "hchat-act:msg-original-10"


def test_confirmed_receipt_reply_is_archived_without_a_turn(tmp_path):
    from orchestrator.hchat_freshness_gate import execute_confirmed_hchat

    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    session = store.ensure_default_session(owner_id="user:1", agent_id="yun")
    runtime = _ConfirmedReplyRuntime()
    record = _confirmed_reply_record(policy=None)
    record["session_id"] = session["session_id"]

    run_id = asyncio.run(
        execute_confirmed_hchat(
            record,
            runtime_map_fn=lambda: {"yun": runtime},
            session_store=store,
        )
    )

    assert run_id is None
    assert runtime.calls == []
    archived = [
        message
        for message in store.recent_messages(session["session_id"], owner_id="user:1")
        if message.get("source") == "hchat-reply"
    ]
    assert [message["text"] for message in archived] == [
        "I cannot finish this card today"
    ]


# --------------------------------------------------------------------------
# Round 3 P1 2: the running turn owns the fence, not the admission call.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_running_turn_arms_and_releases_its_own_fence(
    tmp_path, monkeypatch
):
    """The fence is live while the turn reads the reply, gone afterwards."""

    from types import MethodType
    from unittest.mock import AsyncMock

    from orchestrator import runtime_lifecycle
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.phone_context_handoff import PhoneContextError
    from orchestrator.request_activity import RequestActivityStore
    from tests.test_runtime_pipeline import _item, _runtime

    runtime = _runtime()
    bridge_home = tmp_path / "hashi"
    bridge_home.mkdir()
    runtime.global_config.bridge_home = str(bridge_home)
    runtime.session_store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    owner = "owner"
    session = runtime.session_store.create_session(
        owner_id=owner, agent_id=runtime.name, title="act on reply"
    )
    accepted = runtime.session_store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id=runtime.name,
        request_id="req-act-turn",
        text="act on the reply",
        source="hchat-reply:yuhuan",
        idempotency_key="hchat-act:msg-turn-1",
    )
    item = _item(
        request_id=accepted.request_id,
        session_id=session["session_id"],
        run_id=accepted.run_id,
        context_generation=1,
        owner_id=owner,
        source="hchat-reply:yuhuan",
        session_surface="workbench",
        session_channel_key="default",
    )
    item.request_metadata = {
        "hchat_act_on_reply": True,
        "_hchat_context": {
            "from_agent": "yuhuan",
            "from_instance": "HASHI2",
            "message_id": "msg-turn-1",
        },
    }
    runtime.request_activity = RequestActivityStore()
    runtime.request_activity.start(item.request_id)
    runtime.queue = asyncio.Queue()
    runtime._request_listeners = {}
    runtime._pending_request_results = {}
    runtime._notify_request_listeners = MethodType(
        FlexibleAgentRuntime._notify_request_listeners, runtime
    )
    for name in (
        "arm_hchat_egress_fence_for_turn",
        "release_hchat_egress_fence",
        "_arm_hchat_egress_fence",
        "_hchat_bridge_home",
    ):
        setattr(runtime, name, MethodType(getattr(FlexibleAgentRuntime, name), runtime))
    runtime._remote_backend_block_reason = lambda source: None
    runtime._notify_right_brain_interrupted = lambda *args, **kwargs: None
    runtime.error_logger.exception = lambda message: None
    monkeypatch.setattr(
        runtime_lifecycle.runtime_workzone, "activate_backend_state", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.runtime_media.finish_native_voice_transcript_path", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.frontend_whatsapp_mirror.deliver_whatsapp_mirror", AsyncMock()
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_terminal_diagnostic",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "orchestrator.runtime_debug_reporting.schedule_failure_report",
        lambda *args, **kwargs: None,
    )
    observed: list[dict | None] = []

    async def read_fence_then_fail(*args, **kwargs):
        observed.append(
            fence_blocking(bridge_home, agent=runtime.name, to_agent="yuhuan")
        )
        raise PhoneContextError("isolated turn stop", source=session["session_id"])

    monkeypatch.setattr(
        runtime_lifecycle.runtime_pipeline, "build_turn_prompt", read_fence_then_fail
    )

    await runtime.queue.put(item)
    await runtime_lifecycle._process_single_item(runtime, await runtime.queue.get())

    # Armed exactly while the turn is reading its reply, and released by the
    # lifecycle afterwards, so nothing is left blocking the peer.
    assert len(observed) == 1 and observed[0] is not None
    assert fence_blocking(bridge_home, agent=runtime.name, to_agent="yuhuan") is None


# --------------------------------------------------------------------------
# Round 3 P1 1: the Workbench fallback ingress applies the same decision rule.
#
# tools/hchat_send.py falls back to these two entries whenever the protocol
# route is unavailable, so a reply that returns there must still follow the
# choice this sender recorded when it sent the original message -- never a
# field carried by the answer itself.
# --------------------------------------------------------------------------


class _FallbackRequest:
    content_type = "application/json"

    def __init__(self, payload: dict):
        self._payload = payload
        self.headers: dict = {}
        self.path = "/api/chat"

    async def json(self):
        return self._payload


class _FallbackRuntime:
    name = "nana"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def enqueue_api_text(self, text, **kwargs):
        self.calls.append((text, kwargs))
        return "req-fallback-1"


def _fallback_server(tmp_path):
    from orchestrator.workbench_api import WorkbenchApiServer

    config_path = tmp_path / "agents.json"
    config_path.write_text(
        json.dumps(
            {
                "global": {
                    "deployment_profile": "personal",
                    "instance_id": "HASHI1",
                },
                "agents": [],
            }
        ),
        encoding="utf-8",
    )
    runtime = _FallbackRuntime()
    server = WorkbenchApiServer(
        config_path=config_path,
        global_config=SimpleNamespace(
            bridge_home=tmp_path,
            project_root=tmp_path,
            instance_id="HASHI1",
            workbench_port=18800,
            deployment_profile="personal",
        ),
        runtimes=[runtime],
    )
    server.session_store.ensure_default_session(
        owner_id="user:default", agent_id="nana"
    )
    return server, runtime


def _outbound_registry(tmp_path, monkeypatch) -> Path:
    from remote import protocol_outbound

    registry = tmp_path / "remote-state"
    registry.mkdir(exist_ok=True)
    monkeypatch.setattr(
        protocol_outbound,
        "outbound_state_path",
        lambda instance: registry
        / f"protocol_outbound_{str(instance or 'hashi').lower()}.json",
    )
    return registry


def _record_our_send(
    registry: Path, *, message_id: str, reply_policy: str | None = None
) -> None:
    from remote.protocol_outbound import register_outbound_correlation

    registration = register_outbound_correlation(
        {
            "message_id": message_id,
            "conversation_id": "conv-1",
            "from_instance": "HASHI1",
            "from_agent": "nana",
            "to_instance": "HASHI2",
            "to_agent": "zelda",
            "reply_policy": reply_policy,
            "state": "sending",
        },
        local_instance="HASHI1",
        state_path=registry / "protocol_outbound_hashi1.json",
    )
    assert registration["ok"], registration


def _exchange_reply(message_id: str, in_reply_to: str, **overrides) -> dict:
    payload = {
        "to_agent": "nana",
        "to_instance": "HASHI1",
        "from_agent": "zelda",
        "from_instance": "HASHI2",
        "text": "[hchat reply from zelda@HASHI2] I could not finish the card",
        "message_id": message_id,
        "originated_at": _now(),
        "idempotency_key": f"hchat:{message_id}",
        "message_type": "agent_reply",
        "in_reply_to": in_reply_to,
        "conversation_id": "conv-1",
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_exchange_fallback_reply_ignores_the_answers_own_claim(
    tmp_path, monkeypatch
):
    _outbound_registry(tmp_path, monkeypatch)
    server, runtime = _fallback_server(tmp_path)

    response = await server.handle_hchat_exchange(
        _FallbackRequest(
            _exchange_reply("reply-fb-1", "outbound-1", reply_policy="act_on_reply")
        )
    )

    assert response.status == 200, response.text
    body = json.loads(response.text)
    assert body["state"] == "displayed"
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_exchange_fallback_reply_with_a_lost_record_is_a_receipt(
    tmp_path, monkeypatch
):
    registry = _outbound_registry(tmp_path, monkeypatch)
    server, runtime = _fallback_server(tmp_path)
    _record_our_send(registry, message_id="outbound-2")

    response = await server.handle_hchat_exchange(
        _FallbackRequest(
            _exchange_reply("reply-fb-2", "outbound-2", reply_policy="act_on_reply")
        )
    )

    assert response.status == 200, response.text
    assert json.loads(response.text)["state"] == "displayed"
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_exchange_fallback_reply_starts_one_turn_from_our_own_record(
    tmp_path, monkeypatch
):
    registry = _outbound_registry(tmp_path, monkeypatch)
    server, runtime = _fallback_server(tmp_path)
    _record_our_send(registry, message_id="outbound-3", reply_policy="act_on_reply")

    response = await server.handle_hchat_exchange(
        _FallbackRequest(_exchange_reply("reply-fb-3", "outbound-3"))
    )

    assert response.status == 200, response.text
    body = json.loads(response.text)
    assert body["act_on_reply"] is True
    assert len(runtime.calls) == 1
    prompt, kwargs = runtime.calls[0]
    assert ACT_ON_REPLY_INSTRUCTION in prompt
    assert kwargs["request_metadata"]["hchat_act_on_reply"] is True

    unrelated = await server.handle_hchat_exchange(
        _FallbackRequest(
            _exchange_reply("reply-other-thread", "outbound-3", conversation_id="wrong-thread")
        )
    )
    assert unrelated.status == 200, unrelated.text
    assert json.loads(unrelated.text)["state"] == "displayed"
    assert len(runtime.calls) == 1


@pytest.mark.asyncio
async def test_workbench_chat_fallback_reply_ignores_the_answers_own_claim(
    tmp_path, monkeypatch
):
    from orchestrator.message_context import seal_connector_evidence

    (tmp_path / "secrets.json").write_text(
        json.dumps({"hashi_remote_shared_token": "test-network-secret"}),
        encoding="utf-8",
    )
    registry = _outbound_registry(tmp_path, monkeypatch)
    server, runtime = _fallback_server(tmp_path)
    text = "[hchat reply from zelda@HASHI2] I could not finish the card"
    message_id = "reply-chat-1"
    context = {
        "from_agent": "zelda",
        "from_instance": "HASHI2",
        "to_agent": "nana",
        "to_instance": "HASHI1",
        "message_id": message_id,
        "message_type": "agent_reply",
        "in_reply_to": "outbound-chat-1",
        "conversation_id": "conv-1",
        "originated_at": _now(),
        "reply_policy": "act_on_reply",
    }
    evidence = seal_connector_evidence(
        tmp_path, claims={"_hchat_context": context}, prompt=text
    )

    response = await server.handle_chat(
        _FallbackRequest(
            {
                "agent": "nana",
                "source": "hchat",
                "text": text,
                "message_id": message_id,
                "idempotency_key": f"hchat:{message_id}",
                "request_metadata": {"_connector_evidence": evidence},
            }
        )
    )

    assert response.status == 200, response.text
    assert json.loads(response.text)["state"] == "displayed"
    assert runtime.calls == []

    # With our own record saying act-on-reply, the same answer starts one turn.
    _record_our_send(
        registry, message_id="outbound-chat-2", reply_policy="act_on_reply"
    )
    second_text = "[hchat reply from zelda@HASHI2] I could not finish the card"
    second_context = dict(context)
    second_context.update(
        {"message_id": "reply-chat-2", "in_reply_to": "outbound-chat-2"}
    )
    second_context.pop("reply_policy")
    second_evidence = seal_connector_evidence(
        tmp_path, claims={"_hchat_context": second_context}, prompt=second_text
    )
    response = await server.handle_chat(
        _FallbackRequest(
            {
                "agent": "nana",
                "source": "hchat",
                "text": second_text,
                "message_id": "reply-chat-2",
                "idempotency_key": "hchat:reply-chat-2",
                "request_metadata": {"_connector_evidence": second_evidence},
            }
        )
    )

    assert response.status == 200, response.text
    assert json.loads(response.text)["act_on_reply"] is True
    assert len(runtime.calls) == 1
    prompt, kwargs = runtime.calls[0]
    assert ACT_ON_REPLY_INSTRUCTION in prompt
    assert kwargs["request_metadata"]["hchat_act_on_reply"] is True
    assert (
        kwargs["request_metadata"]["_hchat_context"]["reply_policy"]
        == REPLY_POLICY_ACT_ON_REPLY
    )
def _capture_workbench_fallback(tmp_path, monkeypatch, *, local_instance="HASHI2"):
    from io import BytesIO

    (tmp_path / "secrets.json").write_text(
        json.dumps({"hashi_remote_shared_token": "test-network-secret"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(hchat_send, "ROOT", tmp_path)
    monkeypatch.setattr(hchat_send, "_load_config", lambda: {})
    monkeypatch.setattr(hchat_send, "_get_instance_id", lambda _cfg: local_instance)
    monkeypatch.setattr(hchat_send, "_get_workbench_port", lambda _cfg: 18800)
    monkeypatch.setattr(hchat_send, "_build_reply_route", lambda _cfg: {})
    monkeypatch.setattr(hchat_send, "_hchat_channel_egress_allowed", lambda *a, **kw: True)
    monkeypatch.setattr(hchat_send, "_register_hchat_outbound_correlation", lambda *a, **kw: True)
    monkeypatch.setattr(hchat_send, "_send_via_protocol_transport", lambda *a, **kw: False)
    monkeypatch.setattr(hchat_send, "_load_instances", lambda: {})
    monkeypatch.setattr(hchat_send, "_configured_exchange_instance", lambda *_: None)
    monkeypatch.setattr(hchat_send, "_get_cached_route", lambda _agent: {
        "instance_id": "HASHI1", "host": "127.0.0.1", "wb_port": 18800,
    })
    monkeypatch.setattr(hchat_send, "_probe_workbench", lambda *_: True)
    monkeypatch.setattr(hchat_send, "_probe_workbench_health", lambda *_: True)
    monkeypatch.setattr(hchat_send, "_workbench_supports_message_freshness", lambda *_: True)
    monkeypatch.setattr(hchat_send, "update_contact", lambda *_args, **_kwargs: None)
    payloads = []

    def receive(request, **_kwargs):
        payloads.append(json.loads(request.data))
        return BytesIO(b'{"ok":true,"accepted":true,"state":"queued"}')

    monkeypatch.setattr(hchat_send.urllib_request, "urlopen", receive)
    return payloads


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [None, REPLY_POLICY_ACT_ON_REPLY])
async def test_real_reply_crosses_workbench_fallback_with_its_original_link(
    tmp_path, monkeypatch, policy
):
    registry = _outbound_registry(tmp_path, monkeypatch)
    _record_our_send(registry, message_id="outbound-real", reply_policy=policy)
    server, runtime = _fallback_server(tmp_path)
    payloads = _capture_workbench_fallback(tmp_path, monkeypatch)
    sender = _archive_runtime(server.session_store)
    sender.name = "zelda"
    work = SimpleNamespace(
        request_id="req-answer",
        prompt="[hchat from nana@HASHI1] Please review",
        request_metadata={"_hchat_context": {
            "from_agent": "nana",
            "from_instance": "HASHI1",
            "to_agent": "zelda",
            "to_instance": "HASHI2",
            "message_id": "outbound-real",
            "conversation_id": "conv-1",
            "message_type": "agent_message",
            "reply_policy": policy,
        }},
    )
    session = server.session_store.resolve_primary_session(owner_id="user:default", agent_id="nana")
    admissions = []

    async def admit(text, **kwargs):
        result = server.session_store.accept_run(
            session_id=session["session_id"], owner_id="user:default", agent_id="nana",
            request_id=f"req-admission-{len(admissions)}", text=text,
            source=kwargs["source"], idempotency_key=kwargs["idempotency_key"],
        )
        admissions.append(result)
        return result.request_id

    runtime.enqueue_api_text = admit
    outcome = await sender._hchat_route_reply(work, "I could not finish the card.")
    assert outcome["state"] == "queued"
    assert len(payloads) == 1
    payload = payloads[0]
    first = await server.handle_chat(_FallbackRequest(payload))
    repeat = await server.handle_chat(_FallbackRequest(payload))
    assert first.status == repeat.status == 200, (first.text, repeat.text)
    first_body, repeat_body = json.loads(first.text), json.loads(repeat.text)
    if policy == REPLY_POLICY_ACT_ON_REPLY:
        assert first_body["act_on_reply"] is True
        assert repeat_body["request_id"] == first_body["request_id"]
        assert [result.replayed for result in admissions] == [False, True]
    else:
        assert first_body["state"] == repeat_body["state"] == "displayed"
        assert repeat_body["message_id"] == first_body["message_id"]
        assert not admissions
    assert payload["message_type"] == "agent_reply"
    assert payload["in_reply_to"] == "outbound-real"
    assert payload["conversation_id"] == "conv-1"


@pytest.mark.asyncio
async def test_workbench_relay_keeps_no_reply_through_the_final_receiver(tmp_path, monkeypatch):
    destination, runtime = _fallback_server(tmp_path)
    payloads = _capture_workbench_fallback(tmp_path, monkeypatch, local_instance="HASHI3")
    relay, _ = _fallback_server(tmp_path)
    relay.global_config.instance_id = "HASHI3"
    forwarded = await relay.handle_hchat_exchange(_FallbackRequest({
        "to_agent": "nana", "to_instance": "HASHI1",
        "from_agent": "zelda", "from_instance": "HASHI2",
        "text": "Process this as a one-way request.",
        "message_id": "one-way-forwarded", "idempotency_key": "hchat:one-way-forwarded",
        "originated_at": _now(), "message_type": "agent_message", "conversation_id": "conv-1",
        "reply_policy": REPLY_POLICY_NO_REPLY,
    }))
    assert forwarded.status == 200, forwarded.text
    assert len(payloads) == 1
    response = await destination.handle_chat(_FallbackRequest(payloads[0]))
    assert response.status == 200, response.text
    [(prompt, kwargs)] = runtime.calls
    item = SimpleNamespace(prompt=prompt, request_metadata=kwargs["request_metadata"])
    receiver = _archive_runtime(destination.session_store)
    receiver.name = "nana"
    assert inbound_reply_policy(item.request_metadata) == REPLY_POLICY_NO_REPLY
    assert await receiver._hchat_route_reply(item, "Work is complete.") is None
    assert len(payloads) == 1
@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", [False, True])
async def test_local_workbench_exchange_preserves_policy_during_admission(
    tmp_path, monkeypatch, delayed
):
    from orchestrator.hchat_freshness_gate import execute_confirmed_hchat
    from orchestrator.message_context import apply_connector_evidence

    server, runtime = _fallback_server(tmp_path)
    wire = _capture_workbench_fallback(tmp_path, monkeypatch)
    originated_at = (
        (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        if delayed else _now()
    )
    response = await server.handle_hchat_exchange(_FallbackRequest({
        "to_agent": "nana", "to_instance": "HASHI1",
        "from_agent": "zelda", "from_instance": "HASHI2",
        "text": "Process this as a one-way request.",
        "message_id": "one-way-exchange", "idempotency_key": "hchat:one-way-exchange",
        "originated_at": originated_at, "message_type": "agent_message",
        "conversation_id": "test-conversation", "reply_policy": REPLY_POLICY_NO_REPLY,
    }))
    assert response.status in {200, 202}, response.text
    if delayed:
        assert runtime.calls == []
        confirmation = server.ingress_confirmation.get(
            json.loads(response.text)["confirmation_id"], owner_id="user:default",
        )
        await execute_confirmed_hchat(
            confirmation, runtime_map_fn=server._runtime_map,
            session_store=server.session_store, hashi_root=tmp_path,
        )

    [(prompt, kwargs)] = runtime.calls
    receiver = _archive_runtime(server.session_store)
    receiver.name = "nana"
    receiver.global_config = server.global_config
    metadata = apply_connector_evidence(
        receiver, metadata=kwargs["request_metadata"], prompt=prompt
    )
    context = metadata["_hchat_context"]
    assert context["message_id"] == "one-way-exchange"
    assert context["conversation_id"] == "test-conversation"
    assert inbound_reply_policy(metadata) == REPLY_POLICY_NO_REPLY
    assert await receiver._hchat_route_reply(
        SimpleNamespace(prompt=prompt, request_metadata=metadata), "Done."
    ) is None
    assert wire == []
# HASHI-Fingerprint: hfp_59f1fc29b3b041e8b5510fb40604dab1


def test_lan_enqueue_marks_an_enveloped_report_body(tmp_path, monkeypatch):
    """Remote's local queue entry records the report marker from the body."""

    from orchestrator.runtime_debug_reporting import (
        AUTOMATIC_REPORT_METADATA_KEY,
    )

    manager = _lan_manager(tmp_path)
    captured: dict = {}
    report_body = (
        "[hchat from angie@HASHI4] [HASHI AUTOMATED DEBUG REPORT]\n"
        "Evidence: diagnostic\n"
    )

    def fake_post(url, payload, timeout=10):
        captured.update(payload)
        return {"ok": True, "request_id": "req-1"}

    monkeypatch.setattr(manager, "_post_json", fake_post)
    monkeypatch.setattr(manager, "_probe_local_workbench", lambda host, port: True)
    monkeypatch.setattr(
        manager, "_local_workbench_routes", lambda: [("127.0.0.1", 18800)]
    )

    asyncio.run(
        manager._enqueue_local_prompt(
            "yun",
            report_body,
            exchange_kind="message",
            message_id="msg-report",
            conversation_id="conv-1",
            from_instance="HASHI4",
            from_agent="angie",
        )
    )

    assert captured["request_metadata"][AUTOMATIC_REPORT_METADATA_KEY] is True


def test_lan_enqueue_leaves_an_ordinary_message_unmarked(tmp_path, monkeypatch):
    from orchestrator.runtime_debug_reporting import (
        AUTOMATIC_REPORT_METADATA_KEY,
    )

    manager = _lan_manager(tmp_path)
    captured: dict = {}

    def fake_post(url, payload, timeout=10):
        captured.update(payload)
        return {"ok": True, "request_id": "req-2"}

    monkeypatch.setattr(manager, "_post_json", fake_post)
    monkeypatch.setattr(manager, "_probe_local_workbench", lambda host, port: True)
    monkeypatch.setattr(
        manager, "_local_workbench_routes", lambda: [("127.0.0.1", 18800)]
    )

    asyncio.run(
        manager._enqueue_local_prompt(
            "yun",
            "[hchat from yuhuan@HASHI2] nightly backup finished",
            exchange_kind="message",
            message_id="msg-2",
            conversation_id="conv-1",
            from_instance="HASHI2",
            from_agent="yuhuan",
        )
    )

    assert AUTOMATIC_REPORT_METADATA_KEY not in captured["request_metadata"]
