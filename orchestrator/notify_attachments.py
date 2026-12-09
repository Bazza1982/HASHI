"""File attachments for ``POST /api/admin/notify``.

Shadow Mode agents do not bind HASHI's model or inference loop, but they must be
able to hand a file to the user exactly like a native Agent does. The notify
endpoint only knew ``text`` and strict ``audio/*`` payloads, so a Shadow agent had
to shell out to ``/command /getfile`` (which only accepts files already inside a
workspace and hangs the HTTP call behind the inference loop).

This module turns a ``file`` / ``attachment`` object in the notify payload into
the same media publication the audio branch already uses. It is deliberately
narrow: one parser, one publisher, no new endpoint, no new state, and the audio
and text paths stay byte-identical (when no file is supplied this module is not
consulted).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

# Same order of magnitude as the other Workbench attachment caps; a notify file
# is a delivery payload, not a workspace copy.
MAX_NOTIFY_ATTACHMENT_BYTES = 32 * 1024 * 1024
_FALLBACK_MEDIA_TYPE = "application/octet-stream"
_FILENAME_LIMIT = 200

ATTACHMENT_KEYS = ("file", "attachment")


class NotifyAttachmentError(ValueError):
    """Rejecting a malformed attachment is a 400, never a 500."""


@dataclass(frozen=True)
class NotifyAttachment:
    filename: str
    media_type: str
    payload: bytes
    sha256: str
    caption: str


def _reject(message: str) -> NotifyAttachmentError:
    return NotifyAttachmentError(message)


def attachment_request(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return the attachment object when the caller supplied one."""
    for key in ATTACHMENT_KEYS:
        value = payload.get(key)
        if value is not None:
            return value
    return None


def _filename(raw: Mapping[str, Any]) -> str:
    name = raw.get("filename")
    if name is None:
        name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _reject("file.filename must be a non-empty string")
    # Only the leaf matters; a caller cannot address outside its own directory.
    leaf = Path(name.strip().replace("\\", "/")).name
    if not leaf or leaf in {".", ".."}:
        raise _reject("file.filename must name a file")
    if len(leaf) > _FILENAME_LIMIT:
        raise _reject("file.filename is too long")
    return leaf


def _media_type(raw: Mapping[str, Any], filename: str) -> str:
    declared = raw.get("media_type")
    if declared is None:
        declared = raw.get("mime_type")
    if declared is not None:
        if not isinstance(declared, str) or not declared.strip():
            raise _reject("file.media_type must be a string")
        value = declared.strip()
        if "/" not in value or len(value) > 200:
            raise _reject("file.media_type must be a MIME type")
        return value
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or _FALLBACK_MEDIA_TYPE


def _payload_bytes(raw: Mapping[str, Any]) -> bytes:
    encoded = raw.get("data_base64")
    if encoded is not None:
        if not isinstance(encoded, str) or not encoded.strip():
            raise _reject("file.data_base64 must be a base64 string")
        try:
            data = base64.b64decode(encoded.strip(), validate=True)
        except (binascii.Error, ValueError):
            raise _reject("file.data_base64 is not valid base64") from None
    else:
        raw_path = raw.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise _reject("file requires data_base64 or path")
        path = Path(raw_path.strip())
        if not path.is_absolute():
            raise _reject("file.path must be absolute")
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise _reject(f"file.path is not readable: {type(exc).__name__}") from None
    if not data:
        raise _reject("file payload is empty")
    if len(data) > MAX_NOTIFY_ATTACHMENT_BYTES:
        raise _reject("file payload exceeds %d bytes" % MAX_NOTIFY_ATTACHMENT_BYTES)
    return data


def build_attachment(raw: Any, *, caption: str = "") -> NotifyAttachment:
    """Validate one ``file`` object into an attachment ready to publish."""
    if not isinstance(raw, Mapping):
        raise _reject("file must be an object")
    filename = _filename(raw)
    media_type = _media_type(raw, filename)
    data = _payload_bytes(raw)
    declared_caption = raw.get("caption")
    text = declared_caption if isinstance(declared_caption, str) else caption
    return NotifyAttachment(
        filename=filename,
        media_type=media_type,
        payload=data,
        sha256=hashlib.sha256(data).hexdigest(),
        caption=(text or "").strip()[:500],
    )


def _surface_allowed(payload: Mapping[str, Any]) -> bool:
    requested = str(payload.get("surface") or "").strip().casefold()
    return requested in {"", "workbench"}


def publish_attachment(
    runtime: Any,
    attachment: NotifyAttachment,
    *,
    publication_id: str,
    publication_surface: str = "workbench",
    channel_key: str = "workbench",
) -> dict[str, Any]:
    """Publish through the same helper the audio branch uses."""
    from orchestrator import runtime_session

    return runtime_session.publish_frontend_media_notification(
        runtime,
        filename=attachment.filename,
        media_type=attachment.media_type,
        payload=attachment.payload,
        sha256=attachment.sha256,
        caption=attachment.caption,
        publication_id=publication_id,
        surface=publication_surface,
        channel_key=channel_key,
    )


def _receipt(published: Mapping[str, Any], attachment: NotifyAttachment) -> dict[str, Any]:
    return {
        "ok": True,
        "delivered": True,
        "message_id": published.get("message_id") or published.get("id"),
        "attachment_id": published.get("attachment_id"),
        "filename": attachment.filename,
        "media_type": attachment.media_type,
        "size_bytes": len(attachment.payload),
        "sha256": attachment.sha256,
    }


async def notify_attachment_response(api: Any, payload: Any, agent_name: str) -> Any:
    """Handle a ``file`` / ``attachment`` notify payload.

    Returns ``None`` when the caller did not send a file, so the text and audio
    paths of the handler stay untouched.
    """
    from aiohttp import web

    if not isinstance(payload, Mapping):
        return None
    raw = attachment_request(payload)
    if raw is None:
        return None
    if not _surface_allowed(payload):
        return web.json_response(
            {"ok": False, "error": "file notifications are workbench-only"},
            status=400,
        )
    caption = str(payload.get("text") or payload.get("caption") or "").strip()
    try:
        attachment = build_attachment(raw, caption=caption)
    except NotifyAttachmentError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    runtime = api._runtime_map().get(agent_name)
    if runtime is None:
        return web.json_response(
            {"ok": False, "error": "agent runtime is unavailable"}, status=404
        )
    publication_id = str(payload.get("publication_id") or "").strip() or (
        f"admin-notify-{uuid4().hex}"
    )
    try:
        published = publish_attachment(
            runtime, attachment, publication_id=publication_id
        )
    except Exception as exc:  # noqa: BLE001 - surfaced as a delivery failure
        return web.json_response(
            {"ok": False, "error": f"file delivery failed: {type(exc).__name__}"},
            status=502,
        )
    receipt = _receipt(published, attachment)
    receipt["agent"] = agent_name
    return web.json_response(receipt)
