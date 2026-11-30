"""Cross-transport behaviour of the three HChat reply modes.

The first review round found three broken links: a receipt never reached the
next turn's model input, an explicit policy was silently dropped on the
cross-instance routes, and the act-on-reply turn could still call the HChat
sender itself.  These tests drive the real code paths for all three.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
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


def test_enqueue_api_text_binds_the_fence_to_the_turns_own_entry(tmp_path):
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
    armed = fence_blocking(bridge_home, agent="yun", to_agent="yuhuan")
    assert armed is not None

    # The turn carries its own entry id, and the caller's dict is left alone.
    item_metadata = runtime.enqueue_request.await_args.kwargs["request_metadata"]
    assert item_metadata["_hchat_fence_id"] == armed["fence_id"]
    assert "_hchat_fence_id" not in metadata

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


def test_rejected_admission_releases_the_fence_immediately(tmp_path):
    runtime, bridge_home = _act_runtime(tmp_path, accepted=None)

    async def run_turn():
        return await runtime.enqueue_api_text(
            "act on the reply",
            source="hchat-reply:yuhuan",
            deliver_to_telegram=False,
            request_metadata=_act_metadata(),
        )

    assert asyncio.run(run_turn()) is None
    # Nothing will ever run to release it, so admission released it.
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None


def test_failed_admission_releases_the_fence_and_reraises(tmp_path):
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

    asyncio.run(run_turn(first))
    first_metadata = runtime.enqueue_request.await_args.kwargs["request_metadata"]
    asyncio.run(run_turn(second))
    second_metadata = runtime.enqueue_request.await_args.kwargs["request_metadata"]
    assert first_metadata["_hchat_fence_id"] != second_metadata["_hchat_fence_id"]

    from orchestrator import runtime_lifecycle

    runtime_lifecycle.release_hchat_egress_fence_for_request(
        runtime,
        SimpleNamespace(request_id="req-first", request_metadata=first_metadata),
    )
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
# HASHI-Fingerprint: hfp_59f1fc29b3b041e8b5510fb40604dab1
