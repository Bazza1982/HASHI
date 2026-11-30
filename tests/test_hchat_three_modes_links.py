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


def test_exchange_act_on_reply_starts_one_turn(tmp_path):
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
    service, runtime, _store = _exchange_service(tmp_path)

    service.accept(evidence=evidence, prompt=prompt)
    asyncio.run(service.schedule(evidence=evidence, prompt=prompt))

    assert len(runtime.calls) == 1
    queued_prompt, kwargs = runtime.calls[0]
    assert kwargs["request_metadata"]["hchat_act_on_reply"] is True
    assert ACT_ON_REPLY_INSTRUCTION in queued_prompt
    assert "Review complete." in queued_prompt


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


def test_act_on_reply_turn_arms_and_releases_the_fence(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    bridge_home = tmp_path / "hashi"
    bridge_home.mkdir()
    runtime = _archive_runtime(store)
    runtime.global_config = SimpleNamespace(
        owner_scope_id="user:1", bridge_home=str(bridge_home)
    )
    metadata = {
        "hchat_act_on_reply": True,
        "_hchat_context": {
            "from_agent": "yuhuan",
            "from_instance": "HASHI2",
            "message_id": "msg-original-2",
        },
    }

    async def run_turn():
        return await runtime.enqueue_api_text(
            "act on the reply",
            source="hchat-reply:yuhuan",
            deliver_to_telegram=False,
            request_metadata=metadata,
        )

    runtime.enqueue_request = AsyncMock(return_value="req-act-1")
    runtime._primary_chat_id = Mock(return_value="chat-1")
    result = asyncio.run(run_turn())

    assert result == "req-act-1"
    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is not None

    asyncio.run(runtime._hchat_route_reply(SimpleNamespace(prompt="", request_id="req-act-1", request_metadata=metadata), "x"))

    assert fence_blocking(bridge_home, agent="yun", to_agent="yuhuan") is None
# HASHI-Fingerprint: hfp_59f1fc29b3b041e8b5510fb40604dab1
