"""Targeted regression: /resend replays the persisted Agent reply of one Session.

The command must not depend on volatile memory or on a state file that a Worker
restart discards: the canonical Session record is the source of truth, and the
attachments the reply carried come back with it.

Every case below runs the *real* ``FlexibleAgentRuntime.send_long_message``
entry and the real publication/outbox layer; only the Telegram transport at the
bottom (``runtime_delivery._send_long_message_transport`` and the media
dispatch) is doubled.  A double placed at the entry would hide the very break
this file exists to catch: a Runtime method that does not accept the command's
delivery identity.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import runtime_control, runtime_delivery, runtime_session
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from orchestrator.session_store import SessionStore

OWNER = "user:1"
AGENT = "may"
INSTANCE = "HASHI7"


class _Logger:
    def warning(self, *_args, **_kwargs) -> None:
        return None

    def exception(self, *_args, **_kwargs) -> None:
        return None


class _Bot:
    """Telegram bot double: records what would reach the chat."""

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.documents: list[dict] = []
        self.photos: list[dict] = []
        self._next_message_id = 900

    def _capture(self, kwargs: dict) -> dict:
        record = {key: value for key, value in kwargs.items()
                  if key not in {"document", "photo", "video", "audio", "voice"}}
        for field in ("document", "photo", "video", "audio", "voice"):
            handle = kwargs.get(field)
            if handle is None:
                continue
            record["field"] = field
            record["handle_name"] = getattr(handle, "name", None)
            try:
                handle.seek(0)
                record["payload"] = handle.read()
            except (AttributeError, OSError):
                record["payload"] = None
        self._next_message_id += 1
        record["message_id"] = self._next_message_id
        return record

    async def send_message(self, **kwargs):
        self.messages.append(kwargs)
        return SimpleNamespace(message_id=self._next_message_id)

    async def send_document(self, **kwargs):
        self.documents.append(self._capture(kwargs))
        return SimpleNamespace(message_id=self._next_message_id)

    async def send_photo(self, **kwargs):
        self.photos.append(self._capture(kwargs))
        return SimpleNamespace(message_id=self._next_message_id)


def _store(root: Path) -> SessionStore:
    return SessionStore(root / "state" / "sessions.sqlite3", instance_id=INSTANCE)


def _runtime(
    root: Path,
    store: SessionStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    telegram_connected: bool = True,
):
    """Return a runtime whose send path is the real Runtime method.

    Only the Telegram transport below the publication layer is doubled, so a
    changed signature on the real entry fails here instead of being swallowed
    by a permissive ``**kwargs`` stand-in.
    """

    sent: list[dict] = []
    replies: list[str] = []

    async def transport(_runtime_obj, **kwargs):
        sent.append(kwargs)
        return 0.1, 1

    monkeypatch.setattr(
        runtime_delivery, "_send_long_message_transport", transport, raising=True
    )

    async def _reply_text(_update, text, **_kwargs):
        replies.append(text)

    runtime = SimpleNamespace(
        name=AGENT,
        workspace_dir=root,
        session_store=store,
        global_config=SimpleNamespace(
            bridge_home=root, project_root=root, owner_scope_id=OWNER, authorized_id=1
        ),
        config=SimpleNamespace(workspace_dir=root, bridge_home=root, project_root=root),
        telegram_connected=telegram_connected,
        app=SimpleNamespace(bot=_Bot()),
        _request_meta_by_id={},
        _reply_text=_reply_text,
        current_request_meta=None,
        is_generating=False,
        backend_manager=SimpleNamespace(current_proc=None),
        _session_executions={},
        logger=_Logger(),
    )
    runtime.send_long_message = FlexibleAgentRuntime.send_long_message.__get__(
        runtime, FlexibleAgentRuntime
    )
    return runtime, sent, replies


def _run_metadata(session_id: str, request_id: str) -> dict:
    return {
        "request_id": request_id,
        "owner_id": OWNER,
        "hashi_session_id": session_id,
    }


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
async def test_resend_replays_persisted_reply_after_worker_restart(
    tmp_path, bound_store, monkeypatch
):
    store, session_id = bound_store
    _turn(store, session_id, request_id="req-1", text="Deploy finished cleanly.")

    # A restart keeps the Session record and loses every in-process cache.
    runtime, sent, replies = _runtime(tmp_path, store, monkeypatch)
    assert getattr(runtime, "last_response", None) is None
    assert not (tmp_path / "state" / "retry_state.json").exists()

    await runtime_control.cmd_resend(runtime, _update(), SimpleNamespace(args=[]))

    assert replies == []
    assert [item["text"] for item in sent] == ["Deploy finished cleanly."]
    assert sent[0]["purpose"] == "resend-output"
    assert sent[0]["chat_id"] == 42
    # The replay keeps the source Run's identity for the text, but the delivery
    # itself is bound to this command invocation, not to the finished Run.
    assert sent[0]["request_id"] == "req-1"


@pytest.mark.asyncio
async def test_resend_uses_the_newest_reply_of_the_current_context(
    tmp_path, bound_store, monkeypatch
):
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

    runtime, sent, _replies = _runtime(tmp_path, store, monkeypatch)
    await runtime_control.cmd_resend(runtime, _update(), SimpleNamespace(args=[]))
    assert [item["text"] for item in sent] == ["Para one.\n\nPara two."]

    # A new context generation must not resend the previous context's answer,
    # even when the pre-existing volatile caches still hold it.
    from orchestrator import runtime_retry

    legacy, _legacy_sent, _legacy_replies = _runtime(tmp_path, store, monkeypatch)
    runtime_retry.remember_output(
        legacy,
        SimpleNamespace(
            session_id=session_id, chat_id=42, request_id="req-2", source="text"
        ),
        "Para one.\n\nPara two.",
    )
    assert (tmp_path / "state" / "retry_state.json").exists()

    store.start_fresh_generation(session_id, reason="fresh")
    runtime2, sent2, replies2 = _runtime(tmp_path, store, monkeypatch)
    await runtime_control.cmd_resend(runtime2, _update(), SimpleNamespace(args=[]))
    assert sent2 == []
    assert len(replies2) == 1


@pytest.mark.asyncio
async def test_two_deliberate_resends_are_two_deliveries(tmp_path, bound_store, monkeypatch):
    """Two independent commands deliver twice; one redelivered update does not."""

    store, session_id = bound_store
    _turn(store, session_id, request_id="req-1", text="Same answer.")
    meta = _run_metadata(session_id, "req-1")

    first, sent_first, _ = _runtime(tmp_path, store, monkeypatch)
    first._request_meta_by_id = dict(meta)
    await runtime_control.cmd_resend(
        first, _update(update_id=1001), SimpleNamespace(args=[])
    )

    second, sent_second, _ = _runtime(tmp_path, store, monkeypatch)
    second._request_meta_by_id = dict(meta)
    await runtime_control.cmd_resend(
        second, _update(update_id=1002), SimpleNamespace(args=[])
    )

    assert [item["text"] for item in sent_first] == ["Same answer."]
    assert [item["text"] for item in sent_second] == ["Same answer."]
    assert len(sent_first) == 1 and len(sent_second) == 1

    # The same update redelivered is the same delivery, so nothing is sent twice.
    again, sent_again, _ = _runtime(tmp_path, store, monkeypatch)
    again._request_meta_by_id = dict(meta)
    await runtime_control.cmd_resend(
        again, _update(update_id=1002), SimpleNamespace(args=[])
    )
    assert sent_again == []


@pytest.mark.asyncio
async def test_resend_reports_empty_history_without_sending(tmp_path, bound_store, monkeypatch):
    store, _session_id = bound_store
    runtime, sent, replies = _runtime(tmp_path, store, monkeypatch)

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
async def test_resend_replays_persisted_attachment_bytes(tmp_path, bound_store, monkeypatch):
    store, session_id = bound_store
    payload = _seed_attachment_turn(store, session_id)

    runtime, sent, replies = _runtime(tmp_path, store, monkeypatch)
    await runtime_control.cmd_resend(
        runtime,
        _update(_hashi_session_id=session_id, _hashi_session_context_generation=1),
        SimpleNamespace(args=[]),
    )

    assert [item["text"] for item in sent] == ["Report attached."]
    assert replies == []
    # The attachment reaches the chat as a document, not as a text stand-in.
    documents = runtime.app.bot.documents
    assert len(documents) == 1, "the stored attachment was not sent to the chat"
    assert documents[0]["chat_id"] == 42
    assert documents[0]["caption"] == "report.pdf"
    assert documents[0]["payload"] == payload
    # Telegram names the download after the uploaded handle, so the SDK must
    # receive the name the user saw rather than the opaque storage name.
    assert documents[0].get("filename") == "report.pdf", (
        "the SDK received the opaque storage name, so Telegram would download "
        "the file as att_<id>.pdf instead of the name the user saw"
    )
    assert Path(documents[0]["handle_name"]).name.startswith("att_")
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

    store, session_id = bound_store
    _seed_attachment_turn(store, session_id)

    runtime, sent, _replies = _runtime(tmp_path, store, monkeypatch)
    await runtime_control.cmd_resend(
        runtime,
        _update(_hashi_session_id=session_id, _hashi_session_context_generation=1),
        SimpleNamespace(args=[]),
    )

    assert [item["text"] for item in sent] == ["Report attached."]
    documents = runtime.app.bot.documents
    assert len(documents) == 1, "the re-published attachment was not dispatched"
    assert documents[0]["chat_id"] == 42
    # Only the attachment is posted here; the reply's words were sent above.
    assert runtime.app.bot.messages == []

    # Without a live connector nothing is claimed, so nothing is pretended.
    offline, sent_offline, _replies = _runtime(
        tmp_path, store, monkeypatch, telegram_connected=False
    )
    await runtime_control.cmd_resend(
        offline,
        _update(update_id=902, _hashi_session_id=session_id, _hashi_session_context_generation=1),
        SimpleNamespace(args=[]),
    )
    assert offline.app.bot.documents == []
    assert sent_offline == []


@pytest.mark.asyncio
async def test_resend_through_the_workbench_command_entry_replays_the_persisted_reply(
    tmp_path,
):
    from orchestrator import runtime_session as rs
    from orchestrator.admin_local_testing import execute_local_command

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
        telegram_connected = True
        app = SimpleNamespace(bot=SimpleNamespace())
        _request_meta_by_id = {}
        current_request_meta = None
        is_generating = False
        backend_manager = SimpleNamespace(current_proc=None)
        _session_executions = {}
        logger = _Logger()

        def _is_authorized_user(self, user_id):
            return user_id == 1

        async def cmd_resend(self, update, context):
            await runtime_control.cmd_resend(self, update, context)

    runtime = _Runtime()
    # The real entry, so a signature mismatch cannot hide behind a stand-in.
    runtime.send_long_message = FlexibleAgentRuntime.send_long_message.__get__(
        runtime, FlexibleAgentRuntime
    )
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
async def test_resend_ignores_presentation_cards_and_honours_no_arguments(
    tmp_path, bound_store, monkeypatch
):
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

    runtime, sent, replies = _runtime(tmp_path, store, monkeypatch)
    await runtime_control.cmd_resend(runtime, _update(), SimpleNamespace(args=[]))
    assert [item["text"] for item in sent] == ["Real answer."]

    runtime2, sent2, replies2 = _runtime(tmp_path, store, monkeypatch)
    await runtime_control.cmd_resend(runtime2, _update(), SimpleNamespace(args=["response"]))
    assert sent2 == []
    assert len(replies2) == 1
    assert "/resend" in replies2[0]


@pytest.mark.asyncio
async def test_function_worker_send_route_carries_the_delivery_identity():
    """The Function layer must forward the identity, not only accept it."""

    from orchestrator.function_worker_host import RemoteRuntimeReference

    calls: list[tuple[str, dict]] = []

    class _Peer:
        async def request(self, method, params):
            calls.append((method, params))
            return [0.0, 1]

    reference = RemoteRuntimeReference(_Peer(), {"name": AGENT})

    await reference.send_long_message(
        42,
        "Same answer.",
        request_id="req-1",
        purpose="resend-output",
        publication_key="resend:1001:msg-1",
    )
    assert calls[0][0] == "core.route.send_long_message"
    assert calls[0][1]["publication_key"] == "resend:1001:msg-1"

    # An ordinary send keeps the untouched payload.
    await reference.send_long_message(42, "Same answer.", request_id="req-1")
    assert "publication_key" not in calls[1][1]
# HASHI-Fingerprint: hfp_97c69964deb645a0904dfb381e704612
