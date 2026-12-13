"""Basic Connector JSONL projection; SessionStore remains the state owner."""
from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from orchestrator.command_interactions import ID_PATTERN, safe_url
from orchestrator.pcm_forget_session import transcript_blocked

if TYPE_CHECKING:
    from orchestrator.session_store import SessionStore


def build_chat_projection(
    store: SessionStore,
    *,
    session: dict,
    owner_id: str,
    offset: int | None = None,
    limit: int = 200,
    known_history_generation: int | None = None,
    after_message_ordinal: int | None = None,
    include_command_ui: bool = False,
) -> dict:
    """Project one already-resolved Session snapshot for HTTP and Worker reads."""
    limit = max(1, min(int(limit), 200))
    requests = store.recent_session_runs(
        session["session_id"], owner_id=owner_id,
        context_generation=session["context_generation"],
    )
    path = store.session_workspace(session["session_id"], session["context_generation"]) / "transcript.jsonl"
    history_generation = int(session.get("history_generation") or 1)
    history_reset = (
        known_history_generation is not None
        and int(known_history_generation) != history_generation
    )
    snapshot = offset is None or history_reset
    payload = read_chat_transcript(
        path,
        session=session,
        offset=None if history_reset else offset,
        limit=limit,
        forget_policy=store.pcm_forget_projection_policy(
            session["session_id"], owner_id=owner_id,
        ),
    )
    message_cursor = max(0, int(after_message_ordinal or 0))
    if snapshot:
        canonical = store.recent_visible_messages(
            session["session_id"],
            owner_id=owner_id,
            context_generation=int(session["context_generation"]),
            limit=limit + 1,
        )
        canonical_overflow = len(canonical) > limit
        if canonical_overflow:
            canonical = canonical[-limit:]
        canonical_rows = [
            _canonical_projection_row(
                store,
                item,
                owner_id=owner_id,
                include_command_ui=include_command_ui,
            )
            for item in canonical
        ]
        merged_rows = _merge_snapshot_rows(
            canonical_rows,
            payload["messages"],
            limit=len(canonical_rows) + len(payload["messages"]),
        )
        payload["messages"] = merged_rows[-limit:]
        payload["history_complete"] = bool(
            payload.get("history_complete") and not canonical_overflow
            and len(merged_rows) <= limit
        )
        # A snapshot may trim rows that are available only from SessionStore.
        # Never acknowledge a newer canonical row that the client did not get.
        message_cursor = max(
            (int(row.get("source_sequence") or 0) for row in payload["messages"]
             if row.get("canonical")), default=0,
        )
    elif after_message_ordinal is not None:
        canonical = store.visible_messages_after(
            session["session_id"],
            owner_id=owner_id,
            context_generation=int(session["context_generation"]),
            after_ordinal=message_cursor,
            limit=limit + 1,
        )
        canonical_overflow = len(canonical) > limit
        if canonical_overflow:
            canonical = canonical[:limit]
        canonical_rows = [
            _canonical_projection_row(
                store,
                item,
                owner_id=owner_id,
                include_command_ui=include_command_ui,
            )
            for item in canonical
        ]
        payload["messages"] = _merge_snapshot_rows(
            canonical_rows,
            payload["messages"],
            limit=max(limit, len(canonical_rows) + len(payload["messages"])),
        )
        payload["history_complete"] = bool(
            payload.get("history_complete") and not canonical_overflow
        )
        if canonical_rows:
            message_cursor = int(canonical_rows[-1].get("source_sequence") or 0)
    if history_reset:
        payload["cursor_reset"] = True
        payload["history_reset"] = True
    else:
        payload["history_reset"] = False
    payload["history_generation"] = history_generation
    payload["message_cursor"] = message_cursor
    payload["requests"] = requests
    payload["request_discovery_complete"] = len(requests) < 64
    if include_command_ui:
        payload["command_uis"] = [
            {
                "message_ref": str(item["message_ref"]),
                "command_ui": item["command_ui"],
            }
            for item in payload["messages"]
            if isinstance(item.get("command_ui"), dict)
        ]
    return payload


def build_agent_history_projection(
    store: SessionStore,
    *,
    messages: list[dict],
    owner_id: str,
) -> list[dict]:
    """Project durable cross-Session history without reviving live controls."""
    return list(iter_agent_history_projection(store, messages=messages, owner_id=owner_id))


def iter_agent_history_projection(
    store: SessionStore,
    *,
    messages: list[dict],
    owner_id: str,
    catalogue_snapshot: bool = False,
) -> Iterator[dict]:
    """Project rows in order, resolving attachments only as each row is consumed.

    The attachment catalogue has already selected visible, owner-scoped
    messages in one read snapshot. Their canonical media parts need no reread.
    """
    for message in messages:
        yield _canonical_projection_row(
            store,
            message,
            owner_id=owner_id,
            catalogue_snapshot=catalogue_snapshot,
        )


def _canonical_projection_row(
    store: SessionStore,
    message: dict,
    *,
    owner_id: str,
    include_command_ui: bool = False,
    catalogue_snapshot: bool = False,
) -> dict:
    run_id = str(message.get("run_id") or "")
    role = str(message.get("role") or "")
    message_id = str(message.get("message_id") or "")
    request_id = str(message.get("request_id") or "")
    context = message.get("message_context")
    context = dict(context) if isinstance(context, dict) else {}
    command_ui = (
        _project_command_ui(context.get("command_ui"))
        if include_command_ui
        else None
    )
    attachments = _project_message_attachments(
        store, message, owner_id=owner_id, catalogue_snapshot=catalogue_snapshot
    )
    has_display_text = message.get("display_text") is not None
    text = (
        str(message["display_text"])
        if has_display_text
        else str(message.get("text") or "")
    )
    projection_source = str(message.get("source") or "").strip().casefold()
    if (
        not has_display_text
        and attachments
        and projection_source
        in {
            "photo",
            "document",
            "video",
            "sticker",
            "multimodal",
            "workbench_ui_chat",
        }
    ):
        captions = [str(item.get("caption") or "").strip() for item in attachments]
        names = [str(item.get("filename") or "").strip() for item in attachments]
        text = next((value for value in captions if value), "") or ", ".join(
            value for value in names if value
        ) or text
    kind = str(context.get("kind") or "")
    if not kind and request_id:
        kind = (
            "final"
            if role == "assistant"
            and str(message.get("run_final_message_id") or "") == message_id
            else "message"
        )
    message_ref = f"run:{run_id}:{role}" if run_id else f"message:{message_id}"
    if role == "assistant" and kind == "deliverable":
        message_ref = f"message:{message_id}"
    if command_ui is not None:
        message_ref = "command-ui:" + command_ui["menu_id"]
    row = {
        "role": role,
        "text": text,
        "source": str(message.get("source") or "session_store"),
        "message_id": message_id,
        "message_ref": message_ref,
        "session_id": str(message.get("session_id") or ""),
        "context_generation": int(message.get("context_generation") or 1),
        "source_sequence": int(message.get("ordinal") or 0),
        "created_at": str(message.get("created_at") or ""),
        "ts": str(message.get("created_at") or ""),
        "request_id": request_id or None,
        "run_id": run_id or None,
        "kind": kind or None,
        "content_format": str(context.get("content_format") or "") or None,
        "channel": str(context.get("presentation_channel") or "") or None,
        "history_eligible": bool(message.get("history_eligible", True)),
        "attachments": attachments,
        "command_ui": command_ui,
        "canonical": True,
    }
    # An archived HChat reply is somebody else's answer.  The bubble must name
    # its actual sender instead of the Agent whose conversation shows it.
    reply_author = str(context.get("hchat_from_agent") or "").strip().lower()
    if reply_author:
        row["hchat_from_agent"] = reply_author
        row["hchat_from_instance"] = (
            str(context.get("hchat_from_instance") or "").strip().upper()
        )
    message_content = message.get("content")
    typed_reply_ids = {
        str(part.get("event_id") or "")
        for part in message_content
        if isinstance(part, dict)
        and str(part.get("type") or "").casefold() == "reply_ref"
        and str(part.get("event_id") or "")
    } if isinstance(message_content, list) else set()
    reply_reference = context.get("reply_reference")
    if isinstance(reply_reference, dict):
        event_id = str(reply_reference.get("event_id") or "").strip()
        quote_text = str(reply_reference.get("text") or "")[:4000]
        if event_id in typed_reply_ids and quote_text:
            row["reply_reference"] = {
                "event_id": event_id,
                "message_ref": event_id,
                "session_id": str(message.get("session_id") or ""),
                "context_generation": int(
                    reply_reference.get("context_generation")
                    or message.get("context_generation")
                    or 1
                ),
                "role": "assistant",
                "author": str(reply_reference.get("author") or ""),
                "timestamp": str(reply_reference.get("timestamp") or ""),
                "text": quote_text,
            }
    return {key: value for key, value in row.items() if value not in (None, [], "")}


def _project_command_ui(value: object) -> dict | None:
    """Allowlist persisted Connector state before returning it to Workbench."""

    if not isinstance(value, dict):
        return None
    version = value.get("version")
    menu_id = value.get("menu_id")
    revision = value.get("revision")
    expires_at = value.get("expires_at")
    rows = value.get("rows")
    if (
        type(version) is not int
        or version not in {1, 2}
        or not isinstance(menu_id, str)
        or not ID_PATTERN.fullmatch(menu_id)
        or type(revision) is not int
        or revision < 1
        or type(expires_at) is not int
        or not 0 <= expires_at <= 9007199254740991
        or not isinstance(rows, list)
        or len(rows) > 100
    ):
        return None
    projected_rows: list[list[dict]] = []
    button_count = 0
    for raw_row in rows:
        if not isinstance(raw_row, list):
            return None
        button_count += len(raw_row)
        if button_count > 100:
            return None
        projected_row = []
        for raw_button in raw_row:
            if not isinstance(raw_button, dict):
                return None
            text = str(raw_button.get("text") or "")[:256]
            button_id = raw_button.get("button_id")
            if not isinstance(button_id, str) or not ID_PATTERN.fullmatch(button_id):
                button_id = None
            url = safe_url(raw_button.get("url"))
            disabled = (
                raw_button.get("disabled") is not False
                or not text
                or bool(button_id) == bool(url)
            )
            button = {
                "text": text,
                "disabled": disabled,
            }
            if button_id is not None:
                button["button_id"] = button_id
            if url is not None:
                button["url"] = url
            field = raw_button.get("text_input")
            if (button_id is not None and not disabled and isinstance(field, dict)
                    and isinstance(field.get("label"), str)):
                button["text_input"] = {"label": field["label"][:100],
                    "value": str(field.get("value") or "")[:500], "max_length": 500}
            reason = raw_button.get("reason")
            if isinstance(reason, str) and reason:
                button["reason"] = reason[:100]
            projected_row.append(button)
        if projected_row:
            projected_rows.append(projected_row)
    closed = value.get("closed") is True
    return {
        "version": version,
        "menu_id": menu_id,
        "revision": revision,
        "expires_at": expires_at,
        "closed": closed,
        "rows": [] if closed else projected_rows,
    }


def _project_message_attachments(
    store: SessionStore, message: dict, *, owner_id: str, catalogue_snapshot: bool = False
) -> list[dict]:
    """Expose display metadata, never instance-local paths or asset secrets."""

    parts = message.get("content") or ()
    snapshot_parts = {}
    if catalogue_snapshot:
        for part in parts:
            if not isinstance(part, dict):
                continue
            kind = str(part.get("type") or "").casefold()
            if kind in {"attachment", "media", "audio"}:
                part_id = part.get("attachment_id") or (part.get("asset_id") if kind == "audio" else "")
                snapshot_parts.setdefault(str(part_id or ""), part)

    result: list[dict] = []
    for part in parts:
        if (
            not isinstance(part, dict)
            or str(part.get("type") or "").casefold()
            not in {"attachment", "media", "audio"}
        ):
            continue
        attachment_id = str(part.get("attachment_id") or "").strip()
        if not attachment_id:
            continue
        canonical = snapshot_parts.get(attachment_id)
        if canonical is None or str(canonical.get("type") or "").casefold() != "media":
            canonical = store.visible_message_attachment(
                str(message.get("session_id") or ""),
                owner_id=owner_id,
                message_id=str(message.get("message_id") or ""),
                attachment_id=attachment_id,
                context_generation=int(message.get("context_generation") or 1),
            )
        projected = {
            key: canonical[key]
            for key in (
                "attachment_id",
                "modality",
                "kind",
                "mime_type",
                "filename",
                "caption",
                "size_bytes",
                "duration_ms",
                "semantic_role",
            )
            if canonical.get(key) not in (None, "")
        }
        if projected and projected.get("attachment_id"):
            # The pair is an opaque lookup identity for the authenticated
            # Workbench media route.  It never reveals the instance-local
            # source path or content digest.
            projected["message_id"] = str(message.get("message_id") or "")
        if projected and not projected.get("modality"):
            # Unified attachment delivery contract: derive the presentation
            # modality from the MIME type when the stored row has none.
            mime_type = str(projected.get("mime_type") or "").casefold()
            if mime_type.startswith("image/"):
                projected["modality"] = "image"
            elif mime_type.startswith("audio/"):
                projected["modality"] = "audio"
            elif mime_type.startswith("video/"):
                projected["modality"] = "video"
            elif mime_type.startswith("text/") or mime_type == "application/pdf":
                projected["modality"] = "document"
            elif mime_type:
                projected["modality"] = "file"
        if projected:
            result.append(projected)
    return result


def _merge_snapshot_rows(
    canonical_rows: list[dict],
    transcript_rows: list[dict],
    *,
    limit: int,
) -> list[dict]:
    """Weave log-only events into canonical order before taking a page.

    SessionStore ordinals and JSONL byte offsets are different domains. Shared
    message identities anchor log events; explicit instants locate disjoint
    batches. Missing timestamps retain the order between the nearest anchors.
    """
    if not canonical_rows:
        return transcript_rows[-limit:] if limit else []

    def instant(row: dict) -> datetime | None:
        value = row.get("created_at") or row.get("ts")
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
        except ValueError:
            return None

    indices = {str(row["message_ref"]): index for index, row in enumerate(canonical_rows)}
    anchors = [indices.get(str(row.get("message_ref") or "")) for row in transcript_rows]
    next_anchor = len(canonical_rows)
    upper_bounds = [next_anchor] * len(transcript_rows)
    for index in range(len(transcript_rows) - 1, -1, -1):
        if anchors[index] is not None:
            next_anchor = anchors[index]
        upper_bounds[index] = next_anchor
    times = [instant(row) for row in canonical_rows]
    slots: list[list[dict]] = [[] for _ in range(len(canonical_rows) + 1)]
    lower = 0
    previous_anchor: int | None = None
    emitted = set(indices)
    for index, row in enumerate(transcript_rows):
        anchor = anchors[index]
        if anchor is not None:
            previous_anchor = anchor
            lower = anchor + 1
            continue
        ref = str(row.get("message_ref") or "")
        if ref and ref in emitted:
            continue
        upper = max(lower, upper_bounds[index])
        at = instant(row)
        slot = upper if previous_anchor is None else lower
        if at is not None:
            slot = next((candidate for candidate in range(lower, upper)
                         if times[candidate] is not None and at <= times[candidate]), upper)
        slots[slot].append(row)
        lower = slot
        if ref:
            emitted.add(ref)
    merged = []
    for index, row in enumerate(canonical_rows):
        merged.extend(slots[index])
        merged.append(row)
    merged.extend(slots[-1])
    return merged[-limit:] if limit else []


def _cursor_at_record_boundary(stream, offset: int, size: int) -> bool:
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= size:
        return False
    if offset == 0:
        return True
    stream.seek(offset - 1)
    return stream.read(1) == b"\n"


def read_chat_transcript(path: Path, *, session: dict, offset: int | None = None,
                         limit: int = 200, forget_policy: dict | None = None) -> dict:
    limit = max(1, min(int(limit), 200))
    messages, position, matched = deque(maxlen=limit), 0, 0
    epoch = hashlib.sha256(b'').hexdigest()[:24]
    cursor_reset = offset is not None and offset != 0
    generation = int(session["context_generation"])
    if path.exists():
        with path.open('rb') as stream:
            first = stream.readline()
            epoch = hashlib.sha256(first if first.endswith(b'\n') else b'').hexdigest()[:24]
            # Read size from this descriptor, not a potentially replaced path.
            stream.seek(0, 2)
            size = stream.tell()
            cursor_reset = offset is not None and not _cursor_at_record_boundary(stream, offset, size)
            safe_offset = offset if offset is not None and not cursor_reset else 0
            if offset is not None and not cursor_reset:
                messages = deque()
            stream.seek(safe_offset)
            position = safe_offset
            for line in stream:
                start = position
                if not line.endswith(b'\n'):
                    break  # Never acknowledge a half-written JSONL record.
                position += len(line)
                try:
                    item = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(item, dict) or item.get('role') not in {'user', 'assistant', 'thinking'} or not item.get('text'):
                    continue
                if forget_policy and transcript_blocked(item, forget_policy):
                    continue
                # The resolved path provides scope for untagged legacy rows;
                # it cannot override an explicitly different source identity.
                if item.get("session_id") not in (None, session["session_id"]):
                    continue
                declared_generation = item.get("context_generation")
                if declared_generation is not None and (
                    isinstance(declared_generation, bool) or str(declared_generation) != str(generation)
                ):
                    continue
                item = dict(item)
                if not item.get('message_ref'):
                    item['message_ref'] = item.get('message_id') or (
                        f"transcript:{session['session_id']}:{generation}:{epoch}:{start}"
                    )
                item['session_id'] = session['session_id']
                item['context_generation'] = generation
                item['source_sequence'] = start
                messages.append(item)
                matched += 1
    return {'messages': list(messages), 'offset': position,
            'session_id': session['session_id'], 'context_generation': generation,
            'transcript_generation': epoch, 'cursor_reset': cursor_reset,
            'history_complete': not cursor_reset and (offset is not None or matched <= limit),
            # The separate activity store is bounded and not durable.
            'activity_replay_durable': False}
