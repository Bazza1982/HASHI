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

import asyncio
import base64
import binascii
import hashlib
import mimetypes
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from uuid import uuid4

from orchestrator.pathing import resolve_bridge_home, resolve_path_value

# Same order of magnitude as the other Workbench attachment caps; a notify file
# is a delivery payload, not a workspace copy.
# Fallback only: the live ceiling comes from the instance's Session attachment
# policy, the same document the standard Session upload path reads.
_FALLBACK_ATTACHMENT_BYTES = 32 * 1024 * 1024
MAX_NOTIFY_ATTACHMENT_BYTES = _FALLBACK_ATTACHMENT_BYTES


def attachment_limit_bytes() -> int:
    """The per-attachment ceiling a standard Session upload honours."""

    try:
        from orchestrator.session_attachment_limits import (
            load_session_attachment_limits,
        )

        limit = int(load_session_attachment_limits().attachment_bytes)
    except Exception:  # noqa: BLE001 - an unreadable policy must not break notify
        return _FALLBACK_ATTACHMENT_BYTES
    return limit if limit > 0 else _FALLBACK_ATTACHMENT_BYTES


def _workspace_root(api: Any, agent_name: str) -> Path | None:
    """The agent's own workspace, resolved the way the rest of the API does."""

    try:
        rows = api._load_agent_rows(include_inactive=True)
    except Exception:  # noqa: BLE001 - unresolved config means no local source
        return None
    for row in rows or []:
        if not isinstance(row, Mapping) or str(row.get("name") or "") != agent_name:
            continue
        raw = str(row.get("workspace_dir") or "").strip()
        if not raw:
            return None
        # ``@home/...`` and plain relative values both mean "inside this
        # instance", and the loader/AgentDirectory resolve the same row through
        # this helper. Joining a relative value onto the config directory by hand
        # turned the canonical ``@home/workspaces/<agent>`` form into
        # ``<root>/@home/...`` and rejected the agent's own files.
        config_dir = Path(str(getattr(api, "config_path", "") or ".")).parent
        try:
            bridge_home = resolve_bridge_home(config_dir)
            return resolve_path_value(raw, config_dir=config_dir, bridge_home=bridge_home)
        except OSError:
            return None
    return None


def _agent_known(api: Any, agent_name: str) -> bool:
    """Whether an Agent by that name exists in the loaded configuration."""

    try:
        rows = api._load_agent_rows(include_inactive=True)
    except Exception:  # noqa: BLE001 - unresolved config means unknown
        return False
    for row in rows or []:
        if isinstance(row, Mapping) and str(row.get("name") or "") == agent_name:
            return True
    return False


def _local_path_guard(api: Any, agent_name: str):
    """A local path may only read a file inside the sender's own workspace."""

    root = _workspace_root(api, agent_name)

    def guard(raw: Path) -> Path:
        if root is None:
            raise _reject("file.path is not allowed: the agent workspace is unknown")
        try:
            resolved = raw.expanduser().resolve(strict=True)
        except OSError as exc:
            raise _reject(
                f"file.path is not readable: {type(exc).__name__}"
            ) from None
        try:
            inside = os.path.commonpath([str(resolved), str(root)]) == str(root)
        except ValueError:
            inside = False
        if not inside:
            raise _reject("file.path must be inside the agent workspace")
        return resolved

    return guard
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
        if value is None:
            continue
        if not isinstance(value, Mapping):
            # Shape is judged here, before any caller touches the object: reading
            # ``raw.get`` on a malformed ``file`` turned a 400 into a 500.
            raise _reject("file must be an object")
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


def _payload_bytes(
    raw: Mapping[str, Any], *, limit: int, path_guard: Any = None
) -> bytes:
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
        if path_guard is not None:
            path = path_guard(path)
        try:
            info = path.stat()
        except OSError as exc:
            raise _reject(f"file.path is not readable: {type(exc).__name__}") from None
        if not stat.S_ISREG(info.st_mode):
            raise _reject("file.path is not a regular file")
        if info.st_size > limit:
            raise _reject(f"file.path is over the {limit} byte limit")
        data = _read_authorized(path, info, limit)
    if not data:
        raise _reject("file payload is empty")
    if len(data) > limit:
        raise _reject("file payload exceeds %d bytes" % limit)
    return data


def _read_authorized(path: Path, authorized: os.stat_result, limit: int) -> bytes:
    """Read the file the guard authorised, not whatever the path names now.

    The workspace and file-type checks run on a path; the bytes must come from
    the very object that passed them.  Open once, then decide on ``fstat`` of
    that descriptor, so a path swapped between the checks and the open (symlink
    swap, rename race) is refused instead of read.
    """

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        handle = os.open(path, flags)
    except OSError as exc:
        raise _reject(f"file.path is not readable: {type(exc).__name__}") from None
    stream = None
    try:
        opened = os.fstat(handle)
        if not stat.S_ISREG(opened.st_mode):
            raise _reject("file.path is not a regular file")
        if (opened.st_dev, opened.st_ino) != (authorized.st_dev, authorized.st_ino):
            raise _reject("file.path changed while it was being opened")
        if opened.st_size > limit:
            raise _reject(f"file.path is over the {limit} byte limit")
        stream = os.fdopen(handle, "rb")
        handle = -1
        data = stream.read(limit + 1)
    finally:
        if stream is not None:
            stream.close()
        elif handle >= 0:
            os.close(handle)
    if len(data) > limit:
        raise _reject(f"file.path is over the {limit} byte limit")
    return data


def build_attachment(
    raw: Any, *, caption: str = "", limit: int | None = None, path_guard: Any = None
) -> NotifyAttachment:
    """Validate one ``file`` object into an attachment ready to publish."""
    if not isinstance(raw, Mapping):
        raise _reject("file must be an object")
    filename = _filename(raw)
    media_type = _media_type(raw, filename)
    data = _payload_bytes(
        raw,
        limit=attachment_limit_bytes() if limit is None else limit,
        path_guard=path_guard,
    )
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
    explicit_owner_id: Any = None,
    explicit_session_id: Any = None,
    expected_context_generation: Any = None,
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
        explicit_owner_id=explicit_owner_id,
        explicit_session_id=explicit_session_id,
        expected_context_generation=expected_context_generation,
        # A notify file is Workbench-only, exactly like the audio branch: no
        # configured mirror may enter the delivery path.
        origin_only=True,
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


async def notify_attachment_response(
    api: Any,
    payload: Any,
    agent_name: str,
    *,
    owner: Any = None,
    origin: Any = None,
) -> Any:
    """Handle a ``file`` / ``attachment`` notify payload.

    Returns ``None`` when the caller did not send a file, so the text and audio
    paths of the handler stay untouched.
    """
    from aiohttp import web

    if not isinstance(payload, Mapping):
        return None
    caption = str(payload.get("text") or payload.get("caption") or "").strip()
    guard = _local_path_guard(api, agent_name)
    try:
        raw = attachment_request(payload)
        if raw is None:
            return None
        if not _surface_allowed(payload):
            return web.json_response(
                {"ok": False, "error": "file notifications are workbench-only"},
                status=400,
            )
        if raw.get("data_base64") is None:
            # A local path read touches the disk: keep it off the event loop.
            attachment = await asyncio.to_thread(
                build_attachment, raw, caption=caption, path_guard=guard
            )
        else:
            attachment = build_attachment(raw, caption=caption, path_guard=guard)
    except NotifyAttachmentError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    runtime = api._runtime_map().get(agent_name)
    if runtime is None:
        # Shadow Agents never own a Worker, so a missing runtime is their normal
        # state. Publish through the same stand-in the text and audio branches
        # of /api/admin/notify use instead of refusing the delivery.
        if not _agent_known(api, agent_name):
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        runtime = SimpleNamespace(
            global_config=getattr(api, "global_config", None),
            session_store=getattr(api, "session_store", None),
            name=agent_name,
        )
    publication_id = str(payload.get("publication_id") or "").strip() or (
        f"admin-notify-{uuid4().hex}"
    )
    from orchestrator.session_attachment_limits import AttachmentSizeExceeded
    from orchestrator.session_store import IdempotencyConflict, SessionConflict

    try:
        published = publish_attachment(
            runtime,
            attachment,
            publication_id=publication_id,
            explicit_owner_id=owner,
            explicit_session_id=(origin or {}).get("session_id"),
            expected_context_generation=(origin or {}).get("context_generation"),
        )
    except (SessionConflict, IdempotencyConflict) as exc:
        # Same contract as the audio branch: the same publication_id carrying
        # different content is a conflict, never a delivery failure.
        return web.json_response({"ok": False, "error": str(exc)}, status=409)
    except AttachmentSizeExceeded as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    except Exception as exc:  # noqa: BLE001 - surfaced as a delivery failure
        return web.json_response(
            {"ok": False, "error": f"file delivery failed: {type(exc).__name__}"},
            status=502,
        )
    receipt = _receipt(published, attachment)
    receipt["agent"] = agent_name
    return web.json_response(receipt)
