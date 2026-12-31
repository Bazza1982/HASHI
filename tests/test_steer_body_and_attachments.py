"""``/steer`` carries any sentence AND its attachments into the steered turn."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import runtime_control
from orchestrator.admin_local_testing import execute_local_command
from orchestrator.command_interactions import InteractionError, validate_operation
from orchestrator.frontend_contracts import normalize_frontend_operation
from orchestrator.slash_command_audit import parse_slash_command_text
from orchestrator.steer_command_contract import (
    MAX_STEER_DIRECTION_CHARS,
    SteerCommandContractError,
)
from orchestrator.sys_command_contract import validate_command_line_length
from tests.test_session_api import _MultipartPart, _MultipartRequest, _server

LONG_BODY = " ".join(f"requirement number {index} must hold" for index in range(180))
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


class _FakeMessage:
    def __init__(self, text: str):
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(str(text))
        return SimpleNamespace(message_id=len(self.replies))


class _SteerRuntime:
    """Only the surface ``cmd_steer`` and local command execution touch."""

    name = "lily"

    def __init__(self, tmp_path, *, busy: bool = False, authorized_id: int = 7):
        self.config = SimpleNamespace(active_backend="her-v2")
        self.global_config = SimpleNamespace(
            authorized_id=authorized_id,
            bridge_home=tmp_path,
            project_root=tmp_path,
        )
        self.logger = logging.getLogger("test.steer")
        self.media_dir = tmp_path / "media"
        self.media_dir.mkdir(exist_ok=True)
        self.workspace_dir = tmp_path / "workspace"
        self.workspace_dir.mkdir(exist_ok=True)
        self.enqueued: list[dict] = []
        self.is_generating = False
        self.queue = SimpleNamespace(empty=lambda: True, qsize=lambda: 0)
        self.current_request_meta = (
            {"request_id": "req-active", "chat_id": 42, "prompt": "original task"}
            if busy
            else None
        )

    def _is_authorized_user(self, user_id):
        return user_id == self.global_config.authorized_id

    async def cmd_steer(self, update, context):
        return await runtime_control.cmd_steer(self, update, context)

    async def enqueue_request(self, chat_id, prompt, source, summary, **options):
        self.enqueued.append(
            {
                "chat_id": chat_id,
                "prompt": prompt,
                "source": source,
                "summary": summary,
                **options,
            }
        )
        return f"req-steer-{len(self.enqueued)}"


def _busy_runtime(tmp_path):
    """An active turn in the same Session the /steer command addresses."""

    from orchestrator import runtime_session

    runtime = _SteerRuntime(tmp_path, busy=True)
    session = runtime_session.current_session_for_update(runtime, _update("/steer"))
    runtime.current_request_meta = {
        "request_id": "req-active",
        "chat_id": 42,
        "prompt": "original task",
        "session_id": session["session_id"],
    }
    return runtime


def _update(text: str, *, chat_id: int = 42, user_id: int = 7):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id),
        message=_FakeMessage(text),
    )


def _png(runtime, name: str = "screenshot.png"):
    """Save an upload where the connector keeps its downloads."""

    path = runtime.media_dir / name
    path.write_bytes(PNG_BYTES)
    return path


def _context(*, media=None, args=None):
    return SimpleNamespace(args=list(args or []), steer_media=list(media or []))


def _media_part(request_content):
    return next(
        part for part in request_content["parts"] if part.get("type") == "media"
    )


def _screenshot_media(runtime, name: str = "screenshot.png"):
    return [
        {
            "local_path": str(_png(runtime, name)),
            "media_kind": "photo",
            "filename": name,
            "mime_type": "image/png",
        }
    ]


def test_steer_body_is_one_opaque_sentence_without_word_or_short_argument_limits():
    assert len(LONG_BODY.split()) > 64 and len(LONG_BODY) > 4096

    command, args = parse_slash_command_text(f"/steer {LONG_BODY}")
    assert (command, args) == ("steer", [LONG_BODY])

    # A command picker may still send the sentence split into words.
    normalized = normalize_frontend_operation(
        {"kind": "command", "name": "steer", "arguments": LONG_BODY.split()}
    )
    assert normalized["arguments"] == [LONG_BODY]
    validate_command_line_length(f"/steer {LONG_BODY}")


def test_other_commands_keep_their_argument_limits():
    with pytest.raises(ValueError):
        validate_command_line_length("/model " + "x" * 20_000)
    with pytest.raises(ValueError):
        normalize_frontend_operation(
            {"kind": "command", "name": "model", "arguments": ["x"] * 65}
        )


def test_steer_oversize_and_invalid_bodies_are_typed_rejections():
    command_line = "/steer " + "x" * (MAX_STEER_DIRECTION_CHARS + 1)
    with pytest.raises(SteerCommandContractError) as oversized:
        validate_command_line_length(command_line)
    assert oversized.value.error_code == "steer_direction_too_large"
    assert oversized.value.status == 413

    with pytest.raises(SteerCommandContractError) as control:
        validate_command_line_length("/steer wipe\x00the slate")
    assert control.value.status == 400

    # The command interaction transport reports the same rejection instead of
    # letting a validation error surface as an unknown (502) outcome.
    with pytest.raises(InteractionError) as interaction:
        validate_operation(
            {
                "version": 1,
                "op": "open",
                "client_id": "clientabcdefghijkl",
                "request_id": "steerrequestabcdefgh",
                "command": command_line,
            }
        )
    assert interaction.value.status == 413


@pytest.mark.asyncio
async def test_long_steer_body_reaches_the_handler_unchanged(tmp_path):
    runtime = _SteerRuntime(tmp_path)

    result = await execute_local_command(runtime, f"/steer {LONG_BODY}", chat_id=42)

    assert result["ok"] is True, result
    assert len(runtime.enqueued) == 1
    assert runtime.enqueued[0]["prompt"] == LONG_BODY
    assert runtime.enqueued[0]["source"] == "text"


@pytest.mark.asyncio
async def test_steer_with_a_sentence_and_a_screenshot_delivers_both(tmp_path):
    runtime = _SteerRuntime(tmp_path)
    screenshot = _png(runtime)
    context = _context(media=_screenshot_media(runtime))

    receipt = await runtime_control.cmd_steer(
        runtime, _update("/steer look at this screenshot and fix the spacing"), context
    )

    assert receipt["ok"] is True, receipt
    enqueued = runtime.enqueued[-1]
    part = _media_part(enqueued["request_content"])
    assert part["filename"] == "screenshot.png"
    assert part["modality"] == "image"
    # The upload was admitted into the Session attachment store.
    assert part["local_ref"] != str(screenshot)
    assert Path(part["local_ref"]).read_bytes() == PNG_BYTES
    assert "{local_path}" not in enqueued["prompt"]
    assert part["local_ref"] in enqueued["prompt"]
    assert "look at this screenshot and fix the spacing" in enqueued["prompt"]


@pytest.mark.asyncio
async def test_bare_steer_with_a_screenshot_is_not_a_usage_error(tmp_path):
    runtime = _SteerRuntime(tmp_path)
    context = _context(media=_screenshot_media(runtime))

    update = _update("/steer")
    receipt = await runtime_control.cmd_steer(runtime, update, context)

    assert receipt["ok"] is True, receipt
    enqueued = runtime.enqueued[-1]
    assert _media_part(enqueued["request_content"])["filename"] == "screenshot.png"
    assert "Usage: /steer" not in "\n".join(update.message.replies)


@pytest.mark.asyncio
async def test_busy_steer_with_a_screenshot_interrupts_and_forwards_the_attachment(
    tmp_path, monkeypatch
):
    runtime = _busy_runtime(tmp_path)
    context = _context(media=_screenshot_media(runtime))
    events: list[str] = []

    async def native_steer_active(*args, **kwargs):
        events.append("native_steer")
        return {"status": "accepted", "method": "turn/steer"}

    async def interrupt_active_backend(runtime, *, reason):
        events.append(f"interrupt:{reason}")
        return reason

    async def continuation_evidence(runtime, request_id):
        return {"evidence_ref": "steer-evidence"}

    async def clear_request_queue(runtime, *, session_id=None):
        events.append("clear_queue")
        return 0

    async def delayed_count(runtime, *, session_id=None):
        return 0

    original_enqueue = runtime.enqueue_request

    async def enqueue_request(*args, **kwargs):
        events.append("enqueue")
        return await original_enqueue(*args, **kwargs)

    monkeypatch.setattr(runtime_control, "_native_steer_active", native_steer_active)
    monkeypatch.setattr(
        runtime_control, "_interrupt_active_backend", interrupt_active_backend
    )
    monkeypatch.setattr(
        runtime_control, "_steer_continuation_evidence", continuation_evidence
    )
    monkeypatch.setattr(runtime_control, "_clear_request_queue", clear_request_queue)
    monkeypatch.setattr(runtime_control.runtime_pending, "delayed_count", delayed_count)
    monkeypatch.setattr(runtime, "enqueue_request", enqueue_request)

    receipt = await runtime_control.cmd_steer(
        runtime, _update("/steer focus on the header instead"), context
    )

    assert receipt["ok"] is True, receipt
    # Native turn/steer only carries text, so an attachment must take the
    # interrupt path and still land in the new turn.
    assert "native_steer" not in events
    assert events.index("interrupt:STEERED") < events.index("enqueue")
    enqueued = runtime.enqueued[-1]
    assert enqueued["source"] == "steer"
    assert _media_part(enqueued["request_content"])["filename"] == "screenshot.png"
    assert "focus on the header instead" in enqueued["prompt"]


@pytest.mark.asyncio
async def test_busy_text_only_steer_still_prefers_native_steer(tmp_path, monkeypatch):
    runtime = _busy_runtime(tmp_path)

    async def native_steer_active(runtime, direction, *, request_id):
        return {
            "status": "accepted",
            "method": "turn/steer",
            "evidence_ref": "steer-evidence",
        }

    async def clear_request_queue(runtime, *, session_id=None):
        return 0

    async def delayed_count(runtime, *, session_id=None):
        return 0

    async def interrupt_active_backend(runtime, *, reason):
        raise AssertionError("native steer must not interrupt the backend")

    monkeypatch.setattr(runtime_control, "_native_steer_active", native_steer_active)
    monkeypatch.setattr(runtime_control, "_clear_request_queue", clear_request_queue)
    monkeypatch.setattr(runtime_control.runtime_pending, "delayed_count", delayed_count)
    monkeypatch.setattr(
        runtime_control, "_interrupt_active_backend", interrupt_active_backend
    )

    receipt = await runtime_control.cmd_steer(
        runtime, _update("/steer keep going but change the title"), _context()
    )

    assert receipt["status"] == "accepted"
    assert runtime.enqueued == []


def _steer_api_runtime(tmp_path):
    """A /api/chat server whose runtime runs the real ``cmd_steer``."""

    server, runtime = _server(tmp_path)
    runtime.cmd_steer = lambda update, context: runtime_control.cmd_steer(
        runtime, update, context
    )
    runtime.config = SimpleNamespace(active_backend="her-v2")
    runtime.global_config = server.global_config
    runtime.logger = logging.getLogger("test.steer.api")
    runtime._is_authorized_user = lambda user_id: True
    runtime.queue = SimpleNamespace(empty=lambda: True, qsize=lambda: 0)
    runtime.current_request_meta = None
    enqueued: list[dict] = []

    async def enqueue_request(chat_id, prompt, source, summary, **options):
        enqueued.append(
            {
                "chat_id": chat_id,
                "prompt": prompt,
                "source": source,
                "summary": summary,
                **options,
            }
        )
        return f"req-steer-{len(enqueued)}"

    runtime.enqueue_request = enqueue_request
    return server, runtime, enqueued


@pytest.mark.asyncio
async def test_api_chat_json_attachment_steer_also_routes_to_the_command(tmp_path):
    import base64
    import hashlib

    from orchestrator.frontend_delivery import tui_run_delivery_policy
    from tests.test_session_api import _Request

    server, runtime, enqueued = _steer_api_runtime(tmp_path)
    request = _Request(
        {
            "agent": "lily",
            "text": "/steer check this screenshot",
            "source": "tui",
            "client_id": "tui-steer-7",
            "delivery_policy": tui_run_delivery_policy(
                telegram_mirror=False, client_id="tui-steer-7"
            ),
            "attachment": {
                "filename": "image.png",
                "media_type": "image/png",
                "content_b64": base64.b64encode(PNG_BYTES).decode("ascii"),
                "size_bytes": len(PNG_BYTES),
                "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
            },
        }
    )
    request.content_type = "application/json"

    response = await server.handle_chat(request)

    assert response.status == 200, response.text
    payload = json.loads(response.text)
    assert payload["ok"] is True and payload["slash_command"] is True
    assert runtime.api_media_calls == []
    assert len(enqueued) == 1
    part = _media_part(enqueued[0]["request_content"])
    assert part["filename"] == "image.png"
    assert "check this screenshot" in enqueued[0]["prompt"]


@pytest.mark.asyncio
async def test_api_chat_multipart_steer_with_a_screenshot_delivers_the_upload(tmp_path):
    server, runtime, enqueued = _steer_api_runtime(tmp_path)

    response = await server.handle_chat(
        _MultipartRequest(
            {"agent": "lily", "text": "/steer fix the header with this screenshot"},
            [
                _MultipartPart(
                    "files",
                    filename="screenshot.png",
                    payload=PNG_BYTES,
                    content_type="image/png",
                )
            ],
        )
    )

    assert response.status == 200, response.text
    payload = json.loads(response.text)
    assert payload["ok"] is True and payload["slash_command"] is True
    # The command, never a plain media caption, owns the upload.
    assert runtime.api_media_calls == []
    assert len(enqueued) == 1
    part = _media_part(enqueued[0]["request_content"])
    assert part["filename"] == "screenshot.png"
    assert part["modality"] == "image"
    assert "fix the header with this screenshot" in enqueued[0]["prompt"]


def _session_steer_runtime(tmp_path):
    """A Session API server whose runtime runs the real ``cmd_steer``."""

    server, runtime = _server(tmp_path)
    runtime.cmd_steer = lambda update, context: runtime_control.cmd_steer(
        runtime, update, context
    )
    runtime.config = SimpleNamespace(active_backend="her-v2")
    runtime.global_config = server.global_config
    runtime.logger = logging.getLogger("test.steer.session")
    runtime._is_authorized_user = lambda user_id: True
    runtime.queue = SimpleNamespace(empty=lambda: True, qsize=lambda: 0)
    runtime.current_request_meta = None
    runtime.session_store = server.session_store
    steered: list[dict] = []

    async def enqueue_request(chat_id, prompt, source, summary, **options):
        steered.append(
            {
                "chat_id": chat_id,
                "prompt": prompt,
                "source": source,
                "summary": summary,
                **options,
            }
        )
        request_metadata = dict(options.get("request_metadata") or {})
        request_id = f"req-steer-{len(steered)}"
        server.session_store.accept_run(
            session_id=request_metadata["session_id"],
            owner_id=request_metadata["owner_id"],
            agent_id=runtime.name,
            request_id=request_id,
            text=str(request_metadata.get("session_message_text", prompt)),
            source=source,
            idempotency_key=str(options.get("idempotency_key") or request_id),
            content=request_metadata.get("session_message_content"),
        )
        return request_id

    runtime.enqueue_request = enqueue_request
    return server, runtime, steered


async def _session_with_a_committed_screenshot(server):
    """The real Workbench intake: stage, upload, then commit a screenshot."""

    import hashlib

    from tests.test_session_api import _Request

    created = json.loads(
        (
            await server.handle_v1_sessions_create(
                _Request({"agent_id": "lily", "title": "Steer"})
            )
        ).text
    )
    session_id = created["session"]["session_id"]
    staged = json.loads(
        (
            await server.handle_v1_attachment_stage(
                _Request(
                    {
                        "filename": "screenshot.png",
                        "media_type": "image/png",
                        "size_bytes": len(PNG_BYTES),
                        "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
                    },
                    match_info={"session_id": session_id},
                )
            )
        ).text
    )["attachment"]
    attachment_id = staged["attachment_id"]
    uploaded = await server.handle_v1_attachment_upload(
        _Request(
            match_info={"session_id": session_id, "attachment_id": attachment_id},
            headers={"Content-Type": "image/png"},
            body=PNG_BYTES,
        )
    )
    assert uploaded.status == 200
    committed = await server.handle_v1_attachment_commit(
        _Request(
            match_info={"session_id": session_id, "attachment_id": attachment_id}
        )
    )
    assert committed.status == 200
    return session_id, attachment_id


def _session_steer_run_request(
    session_id,
    command_text,
    attachment_id,
    *,
    idempotency_key="session-steer-with-screenshot",
    context_generation=None,
):
    from tests.test_session_api import _Request

    payload = {
        "idempotency_key": idempotency_key,
        "surface": "hashi-workbench-v2",
        "message": {
            "content": [
                {"type": "text", "text": command_text},
                {"type": "attachment", "attachment_id": attachment_id},
            ]
        },
    }
    if context_generation is not None:
        payload["session_context_generation"] = context_generation
    return _Request(
        payload,
        match_info={"session_id": session_id},
        headers={"X-Client-Id": "workbench-steer"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command_text", ["/steer", "/steer fix the header with this screenshot"]
)
async def test_session_api_steer_with_a_committed_screenshot_runs_the_steer_command(
    tmp_path, command_text
):
    server, runtime, steered = _session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)

    response = await server.handle_v1_session_runs_create(
        _session_steer_run_request(session_id, command_text, attachment_id)
    )
    payload = json.loads(response.text)

    assert response.status == 202, payload
    assert payload["ok"] is True and payload["state"] == "queued"
    assert runtime.api_media_calls == []
    assert len(steered) == 1
    assert steered[0]["source"] == "text"
    part = _media_part(steered[0]["request_content"])
    # The committed Session attachment rides into the steered turn unchanged.
    assert part["attachment_id"] == attachment_id
    assert part["filename"] == "screenshot.png"
    assert part["modality"] == "image"
    user_messages = [
        message
        for message in server.session_store.messages(session_id, owner_id="user:7")
        if message["role"] == "user"
    ]
    assert len(user_messages) == 1
    content = user_messages[0]["content"]
    assert [block["type"] for block in content] == ["text", "attachment"]
    assert content[1]["attachment_id"] == attachment_id


@pytest.mark.asyncio
async def test_session_api_busy_steer_interrupts_the_turn_and_forwards_the_screenshot(
    tmp_path, monkeypatch
):
    server, runtime, steered = _session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    runtime.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events: list[str] = []

    async def native_steer_active(*args, **kwargs):
        events.append("native_steer")
        return {"status": "accepted", "method": "turn/steer"}

    async def interrupt_active_backend(runtime_, *, reason):
        events.append(f"interrupt:{reason}")
        return reason

    async def continuation_evidence(runtime_, request_id):
        return {"evidence_ref": "steer-evidence"}

    async def clear_request_queue(runtime_, *, session_id=None):
        events.append("clear_queue")
        return 0

    async def delayed_count(runtime_, *, session_id=None):
        return 0

    monkeypatch.setattr(runtime_control, "_native_steer_active", native_steer_active)
    monkeypatch.setattr(
        runtime_control, "_interrupt_active_backend", interrupt_active_backend
    )
    monkeypatch.setattr(
        runtime_control, "_steer_continuation_evidence", continuation_evidence
    )
    monkeypatch.setattr(runtime_control, "_clear_request_queue", clear_request_queue)
    monkeypatch.setattr(runtime_control.runtime_pending, "delayed_count", delayed_count)

    response = await server.handle_v1_session_runs_create(
        _session_steer_run_request(
            session_id, "/steer focus on the header instead", attachment_id
        )
    )
    payload = json.loads(response.text)

    assert response.status == 202, payload
    # Native turn/steer carries text only, so the attachment interrupts first.
    assert "native_steer" not in events
    assert "interrupt:STEERED" in events
    assert len(steered) == 1 and steered[0]["source"] == "steer"
    assert runtime.current_request_meta.get("session_id") == session_id
    assert _media_part(steered[0]["request_content"])["attachment_id"] == attachment_id
    assert "focus on the header instead" in steered[0]["prompt"]


def _record_steer_interrupts(monkeypatch):
    """Record the interrupt path without a real backend to stop."""

    events: list[str] = []

    async def interrupt_active_backend(runtime_, *, reason):
        events.append(f"interrupt:{reason}")
        return reason

    async def continuation_evidence(runtime_, request_id):
        return {"evidence_ref": "steer-evidence"}

    async def clear_request_queue(runtime_, *, session_id=None):
        events.append("clear_queue")
        return 0

    async def delayed_count(runtime_, *, session_id=None):
        return 0

    monkeypatch.setattr(
        runtime_control, "_interrupt_active_backend", interrupt_active_backend
    )
    monkeypatch.setattr(
        runtime_control, "_steer_continuation_evidence", continuation_evidence
    )
    monkeypatch.setattr(runtime_control, "_clear_request_queue", clear_request_queue)
    monkeypatch.setattr(runtime_control.runtime_pending, "delayed_count", delayed_count)
    return events


@pytest.mark.asyncio
async def test_session_api_steer_retry_reuses_the_run_and_interrupts_once(
    tmp_path, monkeypatch
):
    server, runtime, steered = _session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    runtime.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events = _record_steer_interrupts(monkeypatch)

    first = await server.handle_v1_session_runs_create(
        _session_steer_run_request(
            session_id, "/steer focus on the header", attachment_id
        )
    )
    retry = await server.handle_v1_session_runs_create(
        _session_steer_run_request(
            session_id, "/steer focus on the header", attachment_id
        )
    )
    first_payload = json.loads(first.text)
    retry_payload = json.loads(retry.text)

    assert first.status == 202, first_payload
    assert retry.status == 202, retry_payload
    # The same Idempotency-Key returns the Run it already admitted: no second
    # Run, no second interrupt of the active turn.
    assert retry_payload["run_id"] == first_payload["run_id"]
    assert retry_payload["request_id"] == first_payload["request_id"]
    assert retry_payload["message_id"] == first_payload["message_id"]
    assert events.count("interrupt:STEERED") == 1
    assert len(steered) == 1
    assert (
        len(
            server.session_store.recent_session_runs(
                session_id, owner_id="user:7"
            )
        )
        == 1
    )


@pytest.mark.asyncio
async def test_session_api_steer_from_a_previous_generation_is_409_without_steering(
    tmp_path, monkeypatch
):
    server, runtime, steered = _session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    runtime.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events = _record_steer_interrupts(monkeypatch)
    server.session_store.start_fresh_generation(session_id, reason="test")

    response = await server.handle_v1_session_runs_create(
        _session_steer_run_request(
            session_id,
            "/steer focus on the header",
            attachment_id,
            context_generation=1,
        )
    )
    payload = json.loads(response.text)

    # The Session has moved to its next generation, so the old request is
    # refused exactly like an ordinary message instead of steering the new one.
    assert response.status == 409, payload
    assert payload["ok"] is False
    assert payload["error"] == "session_context_generation_changed"
    assert events == []
    assert steered == []
    assert (
        server.session_store.recent_session_runs(session_id, owner_id="user:7") == []
    )


@pytest.mark.asyncio
async def test_session_api_steer_waits_behind_an_unconfirmed_session_transfer(
    tmp_path, monkeypatch
):
    server, runtime, steered = _session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    runtime.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events = _record_steer_interrupts(monkeypatch)
    workspace = tmp_path / "lily"
    workspace.mkdir()
    runtime.workspace_dir = workspace
    (workspace / "active_transfer.json").write_text(
        json.dumps(
            {
                "status": "pending",
                "outcome_unknown": True,
                "transfer_id": "trf-steer-unknown",
                "target_agent": "akane",
                "target_instance": "HASHI2",
            }
        ),
        encoding="utf-8",
    )

    response = await server.handle_v1_session_runs_create(
        _session_steer_run_request(
            session_id, "/steer focus on the header", attachment_id
        )
    )
    payload = json.loads(response.text)

    # The Session's transfer outcome is unconfirmed: refuse the command before
    # it can interrupt the turn or mint a Run on this instance.
    assert response.status == 409, payload
    assert payload["accepted"] is False
    assert payload["error_code"] == "session_transfer_outcome_unknown"
    assert payload["transfer_id"] == "trf-steer-unknown"
    assert events == []
    assert steered == []
    assert (
        server.session_store.recent_session_runs(session_id, owner_id="user:7") == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command_text, expected_status, expected_code",
    [
        (
            "/steer " + "x" * (MAX_STEER_DIRECTION_CHARS + 1),
            413,
            "steer_direction_too_large",
        ),
        ("/steer fix\x00the header", 400, "steer_direction_invalid"),
    ],
)
async def test_api_chat_multipart_steer_rejections_are_typed_and_leave_no_upload(
    tmp_path, command_text, expected_status, expected_code
):
    from aiohttp import FormData
    from aiohttp.test_utils import TestClient, TestServer

    server, runtime, enqueued = _steer_api_runtime(tmp_path)
    async with TestClient(TestServer(server.app)) as client:
        form = FormData()
        form.add_field("agent", "lily")
        form.add_field("text", command_text)
        form.add_field(
            "files", PNG_BYTES, filename="screenshot.png", content_type="image/png"
        )
        response = await client.post("/api/chat", data=form)
        payload = await response.json()

    assert response.status == expected_status, payload
    assert payload["ok"] is False and payload["error_code"] == expected_code
    assert enqueued == []
    assert [path for path in runtime.media_dir.rglob("*") if path.is_file()] == []


@pytest.mark.asyncio
async def test_api_chat_json_attachment_steer_oversize_is_413_and_keeps_no_upload(
    tmp_path,
):
    import base64
    import hashlib

    from aiohttp.test_utils import TestClient, TestServer

    server, runtime, enqueued = _steer_api_runtime(tmp_path)
    async with TestClient(TestServer(server.app)) as client:
        response = await client.post(
            "/api/chat",
            json={
                "agent": "lily",
                "source": "api",
                "text": "/steer " + "x" * (MAX_STEER_DIRECTION_CHARS + 1),
                "attachment": {
                    "filename": "image.png",
                    "media_type": "image/png",
                    "content_b64": base64.b64encode(PNG_BYTES).decode("ascii"),
                    "size_bytes": len(PNG_BYTES),
                    "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
                },
            },
        )
        payload = await response.json()

    assert response.status == 413, payload
    assert payload["ok"] is False
    assert payload["error_code"] == "steer_direction_too_large"
    assert enqueued == []
    assert [path for path in runtime.media_dir.rglob("*") if path.is_file()] == []


@pytest.mark.asyncio
async def test_api_chat_text_only_steer_oversize_is_413(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    server, runtime, enqueued = _steer_api_runtime(tmp_path)
    async with TestClient(TestServer(server.app)) as client:
        response = await client.post(
            "/api/chat",
            json={
                "agent": "lily",
                "source": "api",
                "text": "/steer " + "x" * (MAX_STEER_DIRECTION_CHARS + 1),
            },
        )
        payload = await response.json()

    assert response.status == 413, payload
    assert payload["ok"] is False
    assert payload["error_code"] == "steer_direction_too_large"
    assert enqueued == []


@pytest.mark.asyncio
async def test_overlapping_steer_retries_admit_one_run_behind_the_command_lock(
    tmp_path, monkeypatch
):
    server, runtime, steered = _session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    runtime.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events = _record_steer_interrupts(monkeypatch)
    in_interrupt = asyncio.Event()
    release_interrupt = asyncio.Event()

    async def interrupt_holding_the_lock(runtime_, *, reason):
        events.append(f"interrupt:{reason}")
        in_interrupt.set()
        await release_interrupt.wait()
        return reason

    monkeypatch.setattr(
        runtime_control, "_interrupt_active_backend", interrupt_holding_the_lock
    )

    first = asyncio.create_task(
        server.handle_v1_session_runs_create(
            _session_steer_run_request(
                session_id, "/steer focus on the header", attachment_id
            )
        )
    )
    await asyncio.wait_for(in_interrupt.wait(), timeout=5)
    # The retry carries the same Idempotency-Key and passes the admission check
    # before the lock (no Run exists yet), then waits for the command lock.
    retry = asyncio.create_task(
        server.handle_v1_session_runs_create(
            _session_steer_run_request(
                session_id, "/steer focus on the header", attachment_id
            )
        )
    )
    await asyncio.sleep(0.1)
    assert not retry.done()
    release_interrupt.set()
    first_response, retry_response = await asyncio.gather(first, retry)
    first_payload = json.loads(first_response.text)
    retry_payload = json.loads(retry_response.text)

    assert first_response.status == 202, first_payload
    assert retry_response.status == 202, retry_payload
    assert retry_payload["run_id"] == first_payload["run_id"]
    assert retry_payload["request_id"] == first_payload["request_id"]
    # Re-checked under the command lock: the retry replays the Run the first
    # request admitted instead of interrupting and queueing a second time.
    assert events.count("interrupt:STEERED") == 1
    assert len(steered) == 1
    assert (
        len(server.session_store.recent_session_runs(session_id, owner_id="user:7"))
        == 1
    )


@pytest.mark.asyncio
async def test_a_steer_waiting_for_the_command_lock_refuses_a_new_generation(
    tmp_path, monkeypatch
):
    server, runtime, steered = _session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    runtime.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events = _record_steer_interrupts(monkeypatch)
    # Another command owns the lock while this request arrives in generation 1.
    lock = asyncio.Lock()
    await lock.acquire()
    runtime._local_admin_lock = lock
    pending = asyncio.create_task(
        server.handle_v1_session_runs_create(
            _session_steer_run_request(
                session_id,
                "/steer focus on the header",
                attachment_id,
                context_generation=1,
            )
        )
    )
    await asyncio.sleep(0.1)
    assert not pending.done()
    # The Session moves to its next generation while the request waits.
    server.session_store.start_fresh_generation(session_id, reason="test")
    lock.release()
    response = await pending
    payload = json.loads(response.text)

    assert response.status == 409, payload
    assert payload["ok"] is False
    assert payload["error"] == "session_context_generation_changed"
    assert events == []
    assert steered == []
    assert (
        server.session_store.recent_session_runs(session_id, owner_id="user:7") == []
    )


def _proxied_session_steer_runtime(tmp_path):
    """A Session API whose Agent runs commands in a real Function Worker.

    The Workbench holds a real ``AgentRuntimeHandle``: ``runtime.slash`` crosses
    a JSON-only RPC frame into a real ``FunctionWorkerHost`` that runs the
    command on the Worker runtime -- the process that owns the command lock.
    """

    from orchestrator.function_worker_host import FunctionWorkerHost
    from orchestrator.function_worker_protocol import (
        FunctionWorkerRemoteError,
        json_value,
    )
    from tests.test_function_worker_supervisor import _Client, _Kernel, _handle

    server, worker, steered = _session_steer_runtime(tmp_path)
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.agent_name = "lily"
    host.runtime = worker
    host.phase = "ACTIVE"
    host.accepting = True

    async def emit_metadata():
        return None

    host.emit_metadata = emit_metadata

    async def responder(method, params):
        # Only JSON crosses the private pipe, in both directions.
        frame = json.loads(json.dumps(json_value(params)))
        try:
            result = await host.handle_request(method, frame)
        except Exception as exc:
            raise FunctionWorkerRemoteError(
                method, {"type": type(exc).__name__, "message": str(exc)}
            ) from exc
        return json.loads(json.dumps(json_value(result)))

    kernel = _Kernel()
    kernel.global_cfg = server.global_config
    handle = _handle(kernel, _Client("lily", 101, responder=responder))
    server.runtimes = [handle]
    return server, worker, steered


@pytest.mark.asyncio
async def test_proxied_steer_retries_admit_one_run_behind_the_worker_lock(
    tmp_path, monkeypatch
):
    server, worker, steered = _proxied_session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    worker.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events = _record_steer_interrupts(monkeypatch)
    in_interrupt = asyncio.Event()
    release_interrupt = asyncio.Event()

    async def interrupt_holding_the_lock(runtime_, *, reason):
        events.append(f"interrupt:{reason}")
        in_interrupt.set()
        await release_interrupt.wait()
        return reason

    monkeypatch.setattr(
        runtime_control, "_interrupt_active_backend", interrupt_holding_the_lock
    )

    first = asyncio.create_task(
        server.handle_v1_session_runs_create(
            _session_steer_run_request(
                session_id, "/steer focus on the header", attachment_id
            )
        )
    )
    await asyncio.wait_for(in_interrupt.wait(), timeout=5)
    # The retry crosses the same Worker RPC and waits for the Worker's command
    # lock; no Run exists yet when it left the Workbench.
    retry = asyncio.create_task(
        server.handle_v1_session_runs_create(
            _session_steer_run_request(
                session_id, "/steer focus on the header", attachment_id
            )
        )
    )
    await asyncio.sleep(0.1)
    assert not retry.done()
    release_interrupt.set()
    first_response, retry_response = await asyncio.gather(first, retry)
    first_payload = json.loads(first_response.text)
    retry_payload = json.loads(retry_response.text)

    assert first_response.status == 202, first_payload
    assert retry_response.status == 202, retry_payload
    assert retry_payload["run_id"] == first_payload["run_id"]
    assert retry_payload["request_id"] == first_payload["request_id"]
    # The Worker judged admission under its own lock: the retry replays the Run
    # the first request admitted instead of interrupting a second time.
    assert events.count("interrupt:STEERED") == 1
    assert len(steered) == 1
    assert (
        len(server.session_store.recent_session_runs(session_id, owner_id="user:7"))
        == 1
    )


@pytest.mark.asyncio
async def test_a_proxied_steer_waiting_for_the_worker_lock_refuses_a_new_generation(
    tmp_path, monkeypatch
):
    server, worker, steered = _proxied_session_steer_runtime(tmp_path)
    session_id, attachment_id = await _session_with_a_committed_screenshot(server)
    worker.current_request_meta = {
        "request_id": "req-active",
        "session_id": session_id,
        "prompt": "original task",
    }
    events = _record_steer_interrupts(monkeypatch)
    # Another command owns the Worker's lock while this request arrives in
    # generation 1.
    lock = asyncio.Lock()
    await lock.acquire()
    worker._local_admin_lock = lock
    pending = asyncio.create_task(
        server.handle_v1_session_runs_create(
            _session_steer_run_request(
                session_id,
                "/steer focus on the header",
                attachment_id,
                context_generation=1,
            )
        )
    )
    await asyncio.sleep(0.1)
    assert not pending.done()
    # The Session moves to its next generation while the request waits.
    server.session_store.start_fresh_generation(session_id, reason="test")
    lock.release()
    response = await pending
    payload = json.loads(response.text)

    assert response.status == 409, payload
    assert payload["ok"] is False
    assert payload["error"] == "session_context_generation_changed"
    assert events == []
    assert steered == []
    assert (
        server.session_store.recent_session_runs(session_id, owner_id="user:7") == []
    )