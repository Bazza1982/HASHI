"""Targeted regression: /resend replays the persisted Agent reply of one Session.

The command must not depend on volatile memory or on a state file that a Worker
restart discards: the canonical Session record is the source of truth, and the
attachments the reply carried come back with it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import runtime_control, runtime_session
from orchestrator.session_store import SessionStore

OWNER = "user:1"
AGENT = "may"
INSTANCE = "HASHI7"


class _Logger:
    def warning(self, *_args, **_kwargs) -> None:
        return None

    def exception(self, *_args, **_kwargs) -> None:
        return None


def _store(root: Path) -> SessionStore:
    return SessionStore(root / "state" / "sessions.sqlite3", instance_id=INSTANCE)


def _runtime(root: Path, store: SessionStore):
    sent: list[dict] = []
    replies: list[str] = []

    async def send_long_message(**kwargs):
        sent.append(kwargs)

    async def _reply_text(_update, text, **_kwargs):
        replies.append(text)

    runtime = SimpleNamespace(
        name=AGENT,
        workspace_dir=root,
        session_store=store,
        global_config=SimpleNamespace(
            bridge_home=root, project_root=root, owner_scope_id=OWNER
        ),
        config=SimpleNamespace(workspace_dir=root, bridge_home=root, project_root=root),
        send_long_message=send_long_message,
        _reply_text=_reply_text,
        current_request_meta=None,
        is_generating=False,
        backend_manager=SimpleNamespace(current_proc=None),
        _session_executions={},
        logger=_Logger(),
    )
    return runtime, sent, replies


def _update(chat_id: int = 42, *, update_id: int = 901, **extra):
    message = SimpleNamespace(text="/resend", message_id=901)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=message,
        message=message,
        callback_query=None,
        update_id=update_id,
        _hashi_session_surface="telegram",
        _hashi_session_channel_key=str(chat_id),
    )
    for key, value in extra.items():
        setattr(update, key, value)
    return update


def _session(store: SessionStore) -> dict:
    session = store.create_session(owner_id=OWNER, agent_id=AGENT, is_default=True)
    store.bind_channel(
        owner_id=OWNER,
        agent_id=AGENT,
        surface="telegram",
        channel_key="42",
        session_id=session["session_id"],
    )
    return session


def _turn(store: SessionStore, session_id: str, *, request_id: str, text: str, content=None):
    store.accept_run(
        session_id=session_id,
        owner_id=OWNER,
        agent_id=AGENT,
        request_id=request_id,
        text="please summarise",
        source="text",
        idempotency_key=f"idem-{request_id}",
    )
    store.finish_request(
        request_id,
        success=True,
        assistant_text=text,
        assistant_content=content,
        assistant_source="text",
    )


@pytest.fixture()
def bound_store(tmp_path, monkeypatch):
    store = _store(tmp_path)
    session = _session(store)
    original = runtime_session.current_session_for_update
    monkeypatch.setattr(
        runtime_session,
        "current_session_for_update",
        lambda _runtime, _update: store.get_session(session["session_id"]),
    )
    try:
        yield store, session["session_id"]
    finally:
        runtime_session.current_session_for_update = original


@pytest.mark.asyncio
async def test_resend_replays_persisted_reply_after_worker_restart(tmp_path, bound_store):
    store, session_id = bound_store
    _turn(store, session_id, request_id="req-1", text="Deploy finished cleanly.")

    # A restart keeps the Session record and loses every in-process cache.
    runtime, sent, replies = _runtime(tmp_path, store)
    assert getattr(runtime, "last_response", None) is None
    assert not (tmp_path / "state" / "retry_state.json").exists()

    await runtime_control.cmd_resend(runtime, _update(), SimpleNamespace(args=[]))

    assert replies == []
    assert [item["text"] for item in sent] == ["Deploy finished cleanly."]
    assert sent[0]["purpose"] == "resend-output"
    assert sent[0]["chat_id"] == 42
    # The replay keeps the source Run's identity for the text, but the delivery
    # itself is bound to this command invocation.
    assert sent[0]["request_id"] == "req-1"
    assert str(sent[0]["publication_key"]).startswith("resend:901:")


@pytest.mark.asyncio
async def test_resend_uses_the_newest_reply_of_the_current_context(tmp_path, bound_store):
    store, session_id = bound_store
    _turn(store, session_id, request_id="req-1", text="First answer.")
    _turn(
        store,
        session_id,
        request_id="req-2",
        text="Para one.\n\nPara two.",
        content=[
            {"type": "text", "text": "Para one."},
            {"type": "text", "text": "Para two."},
        ],
    )

    runtime, sent, _replies = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(runtime, _update(), SimpleNamespace(args=[]))
    assert [item["text"] for item in sent] == ["Para one.\n\nPara two."]

    # A new context generation must not resend the previous context's answer,
    # even when the pre-existing volatile caches still hold it.
    from orchestrator import runtime_retry

    legacy, _legacy_sent, _legacy_replies = _runtime(tmp_path, store)
    runtime_retry.remember_output(
        legacy,
        SimpleNamespace(
            session_id=session_id, chat_id=42, request_id="req-2", source="text"
        ),
        "Para one.\n\nPara two.",
    )
    assert (tmp_path / "state" / "retry_state.json").exists()

    store.start_fresh_generation(session_id, reason="fresh")
    runtime2, sent2, replies2 = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(runtime2, _update(), SimpleNamespace(args=[]))
    assert sent2 == []
    assert len(replies2) == 1


@pytest.mark.asyncio
async def test_two_deliberate_resends_are_two_deliveries(tmp_path, bound_store):
    store, session_id = bound_store
    _turn(store, session_id, request_id="req-1", text="Same answer.")

    first, sent_first, _ = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(
        first, _update(update_id=1001), SimpleNamespace(args=[])
    )
    second, sent_second, _ = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(
        second, _update(update_id=1002), SimpleNamespace(args=[])
    )

    assert len(sent_first) == 1 and len(sent_second) == 1
    assert sent_first[0]["publication_key"] != sent_second[0]["publication_key"]

    # The same update redelivered keeps one identity.
    again, sent_again, _ = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(
        again, _update(update_id=1002), SimpleNamespace(args=[])
    )
    assert sent_again[0]["publication_key"] == sent_second[0]["publication_key"]


@pytest.mark.asyncio
async def test_resend_reports_empty_history_without_sending(tmp_path, bound_store):
    store, _session_id = bound_store
    runtime, sent, replies = _runtime(tmp_path, store)

    await runtime_control.cmd_resend(runtime, _update(), SimpleNamespace(args=[]))

    assert sent == []
    assert len(replies) == 1
    assert "resend" in replies[0].casefold() or "重发" in replies[0]


def _seed_attachment_turn(store: SessionStore, session_id: str) -> bytes:
    """Store one reply that carried a document, as the delivery path does."""

    payload = b"%PDF-1.7 canonical report bytes"
    attachment = store.stage_attachment(
        session_id=session_id,
        owner_id=OWNER,
        filename="report.pdf",
        media_type="application/pdf",
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    store.upload_attachment_bytes(
        session_id=session_id,
        owner_id=OWNER,
        attachment_id=attachment["attachment_id"],
        payload=payload,
    )
    store.commit_attachment(
        session_id=session_id, owner_id=OWNER, attachment_id=attachment["attachment_id"]
    )
    store.accept_run(
        session_id=session_id,
        owner_id=OWNER,
        agent_id=AGENT,
        request_id="req-file",
        text="please produce the report",
        source="text",
        idempotency_key="idem-req-file",
    )
    store.mark_request_running("req-file", worker_id="worker-resend-test")
    store.bind_run_output_attachments(
        request_id="req-file",
        session_id=session_id,
        owner_id=OWNER,
        agent_id=AGENT,
        idempotency_key="bind-req-file",
        request_digest=hashlib.sha256(b"req-file").hexdigest(),
        attachments=[{"attachment_id": attachment["attachment_id"]}],
    )
    store.finish_request("req-file", success=True, assistant_text="Report attached.")
    return payload


@pytest.mark.asyncio
async def test_resend_replays_persisted_attachment_bytes(tmp_path, bound_store):
    store, session_id = bound_store
    payload = _seed_attachment_turn(store, session_id)

    runtime, sent, replies = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(
        runtime,
        _update(_hashi_session_id=session_id, _hashi_session_context_generation=1),
        SimpleNamespace(args=[]),
    )

    assert [item["text"] for item in sent] == ["Report attached."]
    assert replies == []
    resent = [
        row
        for row in store.recent_visible_messages(session_id)
        if str(row.get("source") or "").endswith(".explicit-media")
    ]
    assert resent, "the stored attachment was not re-published"
    part = store.visible_message_attachment(
        session_id,
        owner_id=OWNER,
        message_id=resent[-1]["message_id"],
        attachment_id=str(resent[-1]["content"][0]["attachment_id"]),
    )
    assert Path(part["local_ref"]).read_bytes() == payload
    # The user must see the name they saw the first time, not att_<id>.pdf.
    assert part["filename"] == "report.pdf"


@pytest.mark.asyncio
async def test_resend_attachment_is_dispatched_to_the_origin_chat(
    tmp_path, bound_store, monkeypatch
):
    """A published attachment is not delivered until the origin claim is sent."""

    import orchestrator.runtime_delivery as runtime_delivery

    store, session_id = bound_store
    _seed_attachment_turn(store, session_id)

    dispatched = []

    async def fake_dispatch(runtime, **kwargs):
        dispatched.append(kwargs)

    monkeypatch.setattr(
        runtime_delivery, "dispatch_claimed_telegram_event", fake_dispatch, raising=True
    )

    runtime, sent, _replies = _runtime(tmp_path, store)
    runtime.telegram_connected = True
    await runtime_control.cmd_resend(
        runtime,
        _update(_hashi_session_id=session_id, _hashi_session_context_generation=1),
        SimpleNamespace(args=[]),
    )

    assert [item["text"] for item in sent] == ["Report attached."]
    assert len(dispatched) == 1, "the re-published attachment was not dispatched"
    assert dispatched[0]["chat_id"] == 42
    assert dispatched[0]["purpose"] == "explicit-media-notification"

    # Without a live connector nothing is claimed, so nothing is pretended.
    dispatched.clear()
    offline, _sent, _replies = _runtime(tmp_path, store)
    offline.telegram_connected = False
    await runtime_control.cmd_resend(
        offline,
        _update(update_id=902, _hashi_session_id=session_id, _hashi_session_context_generation=1),
        SimpleNamespace(args=[]),
    )
    assert dispatched == []


@pytest.mark.asyncio
async def test_resend_through_the_workbench_command_entry_replays_the_persisted_reply(
    tmp_path,
):
    from orchestrator import runtime_session as rs
    from orchestrator.admin_local_testing import capture_local_command_output, execute_local_command

    store = _store(tmp_path)
    session = store.create_session(owner_id=OWNER, agent_id=AGENT, is_default=True)
    store.bind_channel(
        owner_id=OWNER,
        agent_id=AGENT,
        surface="workbench",
        channel_key="1",
        session_id=session["session_id"],
    )
    _turn(store, session["session_id"], request_id="req-wb", text="Workbench answer.")

    class _Runtime:
        name = AGENT
        workspace_dir = tmp_path
        session_store = store
        global_config = SimpleNamespace(
            authorized_id=1, bridge_home=tmp_path, project_root=tmp_path,
            owner_scope_id=OWNER,
        )
        config = SimpleNamespace(
            workspace_dir=tmp_path, bridge_home=tmp_path, project_root=tmp_path
        )
        current_request_meta = None
        is_generating = False
        backend_manager = SimpleNamespace(current_proc=None)
        _session_executions = {}
        logger = _Logger()

        def _is_authorized_user(self, user_id):
            return user_id == 1

        async def send_long_message(self, chat_id, text, **kwargs):
            if await capture_local_command_output(self, chat_id, text, **kwargs):
                return None
            raise AssertionError("local command capture did not accept the replay")

        async def cmd_resend(self, update, context):
            await runtime_control.cmd_resend(self, update, context)

    runtime = _Runtime()
    if hasattr(rs, "initialize_runtime_sessions"):
        rs.initialize_runtime_sessions(runtime)

    result = await execute_local_command(
        runtime,
        "/resend",
        chat_id=1,
        source_channel="workbench_command_ui",
    )

    assert result["ok"] is True
    texts = [item["text"] for item in result.get("messages") or []]
    assert any("Workbench answer." in text for text in texts), result


@pytest.mark.asyncio
async def test_resend_ignores_presentation_cards_and_honours_no_arguments(tmp_path, bound_store):
    store, session_id = bound_store
    _turn(store, session_id, request_id="req-1", text="Real answer.")
    store.append_presentation_message(
        session_id=session_id,
        owner_id=OWNER,
        agent_id=AGENT,
        role="assistant",
        text="Session card text",
        source="command-card",
        idempotency_key="card-1",
    )

    runtime, sent, replies = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(runtime, _update(), SimpleNamespace(args=[]))
    assert [item["text"] for item in sent] == ["Real answer."]

    runtime2, sent2, replies2 = _runtime(tmp_path, store)
    await runtime_control.cmd_resend(runtime2, _update(), SimpleNamespace(args=["response"]))
    assert sent2 == []
    assert len(replies2) == 1
    assert "/resend" in replies2[0]
# HASHI-Fingerprint: hfp_97c69964deb645a0904dfb381e704612
