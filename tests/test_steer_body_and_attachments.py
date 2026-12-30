"""``/steer`` carries any sentence AND its attachments into the steered turn."""
from __future__ import annotations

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
