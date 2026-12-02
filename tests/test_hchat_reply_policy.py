"""Real behaviour for the three HChat reply modes.

Mode 1 (receipt, default): the answer is archived for the next turn and starts
no turn.  Mode 2 (no_reply / DO NOT REPLY): the peer may work but its runtime
suppresses the answer.  Mode 3 (act_on_reply): exactly one turn runs here, and
it can never answer the peer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.hchat_reply_policy import (
    ACT_ON_REPLY_INSTRUCTION,
    HCHAT_CONTEXT_KEY,
    REPLY_POLICY_ACT_ON_REPLY,
    REPLY_POLICY_NO_REPLY,
    REPLY_POLICY_RECEIPT,
    inbound_reply_policy,
    normalize_reply_policy,
    split_reply_policy_tag,
    wire_reply_policy,
)
from orchestrator.function_worker_host import RemoteRuntimeReference
from orchestrator.function_worker_supervisor import FunctionWorkerSupervisor
from orchestrator.session_store import SessionStore
from tools import hchat_send


# --------------------------------------------------------------------------
# Sender side: a leading bracketed tag becomes the policy; prose stays prose.
# --------------------------------------------------------------------------

def test_leading_english_tag_sets_policy_and_leaves_the_body():
    policy, body = split_reply_policy_tag("[DO NOT REPLY] deploy is done at noon")

    assert policy == REPLY_POLICY_NO_REPLY
    assert body == "deploy is done at noon"


def test_leading_chinese_tag_is_recognised():
    policy, body = split_reply_policy_tag("[收到后处理] 请读一下对方回的失败原因")

    assert policy == REPLY_POLICY_ACT_ON_REPLY
    assert body == "请读一下对方回的失败原因"


def test_prose_mention_without_a_leading_tag_stays_receipt():
    text = "请告诉对方不用回复也可以，我只是同步进度。"

    policy, body = split_reply_policy_tag(text)

    assert policy == REPLY_POLICY_RECEIPT
    assert body == text


def test_unknown_policy_falls_back_to_receipt():
    assert normalize_reply_policy("whatever") == REPLY_POLICY_RECEIPT
    assert wire_reply_policy(REPLY_POLICY_RECEIPT) is None
    assert wire_reply_policy(REPLY_POLICY_NO_REPLY) == "no_reply"


def test_no_reply_envelope_does_not_ask_for_an_answer():
    message = hchat_send.format_hchat_message(
        "may", "HASHI1", "nightly backup finished", reply_policy=REPLY_POLICY_NO_REPLY
    )

    parsed = hchat_send.parse_hchat_message(message)
    assert parsed is not None
    assert "answer this request directly" not in parsed["body"]
    assert "nightly backup finished" in parsed["body"]


def test_act_on_reply_terminal_reply_requests_action_not_a_repeat():
    reply = hchat_send.format_hchat_terminal_reply(
        "yun", "I cannot finish this card today",
        reply_policy=REPLY_POLICY_ACT_ON_REPLY,
    )

    assert reply.startswith("[hchat reply from yun] I cannot finish this card today")
    assert ACT_ON_REPLY_INSTRUCTION in reply
    assert "verbatim" not in reply


# --------------------------------------------------------------------------
# Runtime: the local (same-instance) path, which is the reported bug.
# --------------------------------------------------------------------------

class _PeerRuntime:
    def __init__(self, name: str) -> None:
        self.name = name
        self.enqueued: list[dict] = []
        self.archived: list[dict] = []

    async def enqueue_api_text(self, text, **kwargs):
        self.enqueued.append({"text": text, **kwargs})
        return "req-1"

    def archive_hchat_reply(self, **kwargs):
        self.archived.append(kwargs)
        return True


def _reply_runtime(peer: _PeerRuntime) -> FlexibleAgentRuntime:
    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.name = "yun"
    runtime.logger = Mock()
    runtime.orchestrator = SimpleNamespace(runtimes=[peer])
    return runtime


def _reply_item(prompt: str, metadata: dict | None = None):
    return SimpleNamespace(
        prompt=prompt,
        request_id="req-reply-1",
        request_metadata=metadata or {},
    )


@pytest.fixture()
def local_instance(monkeypatch):
    monkeypatch.setattr("tools.hchat_send._load_config", lambda: {})
    monkeypatch.setattr("tools.hchat_send._get_instance_id", lambda _cfg: "HASHI1")
    monkeypatch.setattr("tools.hchat_send.send_hchat", Mock(return_value=True))


def test_default_receipt_archives_the_reply_without_a_turn(local_instance):
    peer = _PeerRuntime("yuhuan")
    runtime = _reply_runtime(peer)

    outcome = asyncio.run(
        runtime._hchat_route_reply(
            _reply_item("[hchat from yuhuan@HASHI1] please merge the doc"),
            "done, merged at noon",
        )
    )

    assert peer.enqueued == []
    assert peer.archived == [
        {
            "from_agent": "yun",
            "from_instance": "HASHI1",
            "text": "done, merged at noon",
            "message_id": "req-reply-1",
        }
    ]
    assert outcome["disposition"] == "local_reply_archived"
    assert outcome["state"] == "delivered"


def test_archived_reply_receipt_is_stored_on_the_hchat_route(tmp_path, local_instance):
    """The archived outcome must be storable as a delivery receipt.

    Regression: every archive recorded
    ``ValueError: unsupported assistant delivery outcome state`` and the
    receipt was dropped, so the reply never showed up as delivered text.
    """

    from orchestrator import runtime_pipeline

    peer = _PeerRuntime("yuhuan")
    runtime = _reply_runtime(peer)
    runtime.session_store = SessionStore(
        tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1"
    )
    store = runtime.session_store
    session = store.ensure_default_session(owner_id="user:7", agent_id="yun")
    accepted = store.accept_run(
        session_id=session["session_id"],
        owner_id="user:7",
        agent_id="yun",
        request_id="req-reply-1",
        text="[hchat from yuhuan@HASHI1] please merge the doc",
        source="hchat",
        idempotency_key="hchat-req-reply-1",
    )
    assert store.mark_request_running("req-reply-1", worker_id="test-worker") == 1
    finished = store.finish_request(
        "req-reply-1",
        success=True,
        assistant_text="done, merged at noon",
        assistant_source="test-backend",
    )
    assert finished and finished["state"] == "completed"

    item = SimpleNamespace(
        prompt="[hchat from yuhuan@HASHI1] please merge the doc",
        request_id="req-reply-1",
        run_id=accepted.run_id,
        request_metadata={},
        session_surface="hchat",
        session_channel_key="yuhuan@HASHI1",
    )

    routed = asyncio.run(
        runtime_pipeline._route_hchat_reply_with_receipt(
            runtime, item, "done, merged at noon"
        )
    )

    assert routed is True
    refusal = [
        str(call)
        for call in runtime.logger.warning.call_args_list
        if "unsupported assistant delivery outcome state" in str(call)
    ]
    assert refusal == []
    assert (
        store.latest_delivered_assistant_text(
            session["session_id"],
            surface="hchat",
            channel_key="yuhuan@HASHI1",
        )
        == "done, merged at noon"
    )


def test_act_on_reply_starts_exactly_one_turn_that_cannot_answer(local_instance):
    peer = _PeerRuntime("yuhuan")
    runtime = _reply_runtime(peer)

    outcome = asyncio.run(
        runtime._hchat_route_reply(
            _reply_item(
                "[hchat from yuhuan@HASHI1] please merge the doc",
                {HCHAT_CONTEXT_KEY: {"reply_policy": REPLY_POLICY_ACT_ON_REPLY}},
            ),
            "I cannot finish this card today",
        )
    )

    assert peer.archived == []
    assert len(peer.enqueued) == 1
    request = peer.enqueued[0]
    assert request["request_metadata"]["hchat_act_on_reply"] is True
    assert "I cannot finish this card today" in request["text"]
    assert ACT_ON_REPLY_INSTRUCTION in request["text"]
    assert outcome["disposition"] == "local_agent_enqueued"


def test_no_reply_request_suppresses_the_answer(local_instance):
    peer = _PeerRuntime("yuhuan")
    runtime = _reply_runtime(peer)

    outcome = asyncio.run(
        runtime._hchat_route_reply(
            _reply_item(
                "[hchat from yuhuan@HASHI1] nightly backup finished",
                {HCHAT_CONTEXT_KEY: {"reply_policy": REPLY_POLICY_NO_REPLY}},
            ),
            "got it",
        )
    )

    assert peer.enqueued == []
    assert peer.archived == []
    assert outcome is None


def test_an_act_on_reply_turn_can_never_answer_the_peer(local_instance):
    peer = _PeerRuntime("yuhuan")
    runtime = _reply_runtime(peer)

    outcome = asyncio.run(
        runtime._hchat_route_reply(
            _reply_item(
                "[hchat from yuhuan@HASHI1] please merge the doc",
                {"hchat_act_on_reply": True},
            ),
            "reply text that must never be sent",
        )
    )

    assert outcome is None
    assert peer.enqueued == []
    assert peer.archived == []


# --------------------------------------------------------------------------
# Archive target: visible as its own bubble, readable by the next turn.
# --------------------------------------------------------------------------

def test_archived_reply_is_history_eligible_and_keeps_its_source(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI9")
    owner = "user:1"
    store.ensure_default_session(owner_id=owner, agent_id="yun")

    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.name = "yun"
    runtime.logger = Mock()
    runtime.session_store = store
    runtime.global_config = SimpleNamespace(owner_scope_id=owner)

    assert runtime.archive_hchat_reply(
        from_agent="yuhuan",
        from_instance="HASHI9",
        text="done, merged at noon",
        message_id="msg-42",
    )

    session = store.resolve_primary_session(owner_id=owner, agent_id="yun", establish=True)
    messages = store.recent_messages(session["session_id"], owner_id=owner)
    archived = [m for m in messages if m.get("source") == "hchat-reply"]

    assert len(archived) == 1
    entry = archived[0]
    assert entry["text"] == "done, merged at noon"
    assert entry["history_eligible"] is True
    assert entry["message_context"]["presentation_channel"] == "hchat-reply"
    assert entry["message_context"]["hchat_reply_archived"] is True
    assert entry["message_context"]["hchat_from_agent"] == "yuhuan"


def test_archiving_is_idempotent_for_the_same_message(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI9")
    owner = "user:1"
    store.ensure_default_session(owner_id=owner, agent_id="yun")

    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.name = "yun"
    runtime.logger = Mock()
    runtime.session_store = store
    runtime.global_config = SimpleNamespace(owner_scope_id=owner)

    for _ in range(2):
        assert runtime.archive_hchat_reply(
            from_agent="yuhuan",
            from_instance="HASHI9",
            text="done, merged at noon",
            message_id="msg-43",
        )

    session = store.resolve_primary_session(owner_id=owner, agent_id="yun", establish=True)
    archived = [
        m for m in store.recent_messages(session["session_id"], owner_id=owner)
        if m.get("source") == "hchat-reply"
    ]
    assert len(archived) == 1


# --------------------------------------------------------------------------
# Cross-Worker: the reply owner runs in another Function Worker, so the
# archive call travels through Core instead of failing on its proxy object.
# --------------------------------------------------------------------------

class _ReplyOwnerRuntime:
    """The receiving Agent's runtime, as its own Worker reaches it."""

    def __init__(self, name: str, *, stored: bool = True) -> None:
        self.name = name
        self._stored = stored
        self.archived: list[dict] = []

    def archive_hchat_reply(self, **kwargs):
        self.archived.append(kwargs)
        return self._stored


class _CorePeer:
    """The Core connection a Worker sees, routed by the real supervisor."""

    def __init__(self, supervisor, caller: str = "yun") -> None:
        self._supervisor = supervisor
        self._caller = caller
        self.calls: list[tuple[str, dict]] = []

    async def request(self, method, params, timeout=None):
        self.calls.append((method, dict(params)))
        return await self._supervisor._route_worker_request(
            SimpleNamespace(agent_name=self._caller), method, dict(params)
        )


def _core_reaching(owner: _ReplyOwnerRuntime):
    supervisor = FunctionWorkerSupervisor.__new__(FunctionWorkerSupervisor)
    supervisor.kernel = SimpleNamespace(_runtime_map=lambda: {owner.name: owner})
    return supervisor


def test_remote_reference_stores_the_reply_in_the_owner_worker(local_instance):
    owner = _ReplyOwnerRuntime("yuhuan")
    peer = _CorePeer(_core_reaching(owner))
    reference = RemoteRuntimeReference(peer, {"name": "yuhuan", "online": True})
    runtime = _reply_runtime(reference)

    outcome = asyncio.run(
        runtime._hchat_route_reply(
            _reply_item("[hchat from yuhuan@HASHI1] please merge the doc"),
            "done, merged at noon",
        )
    )

    assert peer.calls[0][0] == "core.route.archive_hchat_reply"
    # The write lands in the owner's own runtime, not in the proxy.
    assert owner.archived == [
        {
            "from_agent": "yun",
            "from_instance": "HASHI1",
            "text": "done, merged at noon",
            "message_id": "req-reply-1",
        }
    ]
    # A coroutine must never be mistaken for a stored reply.
    assert outcome["disposition"] == "local_reply_archived"
    assert outcome["state"] == "delivered"


def test_remote_reference_reports_a_refused_archive_instead_of_claiming_it(
    local_instance,
):
    owner = _ReplyOwnerRuntime("yuhuan", stored=False)
    peer = _CorePeer(_core_reaching(owner))
    runtime = _reply_runtime(
        RemoteRuntimeReference(peer, {"name": "yuhuan", "online": True})
    )

    outcome = asyncio.run(
        runtime._hchat_route_reply(
            _reply_item("[hchat from yuhuan@HASHI1] please merge the doc"),
            "done, merged at noon",
        )
    )

    assert owner.archived  # the owner was asked
    assert outcome["disposition"] == "local_agent_not_admitted"
    assert outcome["state"] == "failed"


def test_inbound_policy_prefers_the_frame_field():
    metadata = {
        HCHAT_CONTEXT_KEY: {"reply_policy": "no_reply"},
        "message_context_snapshot": {"exchange_message": {"reply_policy": "act_on_reply"}},
    }

    assert inbound_reply_policy(metadata) == REPLY_POLICY_NO_REPLY
    assert inbound_reply_policy({}) == REPLY_POLICY_RECEIPT
# HASHI-Fingerprint: hfp_84948b01c9624d17b234da987c1a3e4b
