from __future__ import annotations

import asyncio
import contextvars
import hashlib
import inspect
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from orchestrator import (
    reboot_capture,
    runtime_execution,
    runtime_pending,
    runtime_retry,
    runtime_session,
    ui_language,
)
from orchestrator.agent_stop_fence import (
    advance_runtime_fence,
    lock_for as stop_fence_lock_for,
)
from orchestrator.runtime_execution import session_control

_STEER_CMD_RE = re.compile(r"^/steer(?:@\w+)?\s*(.*)$", re.IGNORECASE | re.DOTALL)

# Intentional user-driven interrupts that kill the active backend process.
# Exit codes such as -9 (SIGKILL) are expected and must not surface as Backend errors.
_USER_INTERRUPT_REASONS = frozenset(
    {"user_stop", "user_steer", "user_focus", "user_retry"}
)

_FOCUS_DIRECTION = (
    "Continue working on the original user task. /focus is a scope correction, not a "
    "stop, pause, cancellation, completion signal, or request for a status-only reply. "
    "Apply this reminder once and keep working:\n"
    "1. Treat the original user task shown below as the complete source of authority.\n"
    "2. Preserve its exact requested outcome and stated boundaries. Do not reinterpret "
    "/focus as a replacement task or permission to reduce the requested outcome.\n"
    "3. Resume immediately from the progress already made. Take the next concrete, "
    "in-scope action; do not merely explain a plan, summarize progress, or wrap up unless "
    "the original task itself requested that.\n"
    "4. Discontinue only actions that are outside the original scope. If the previous "
    "approach was too broad, choose a narrower in-scope path and continue the task.\n"
    "5. Do not treat earlier plans, recommendations, memories, open items, or model "
    "preferences as user authorization.\n"
    "6. Preserve all in-scope progress, files, artefacts, tool results, and session state. "
    "Do not reset, revert, delete, or clean up anything unless the user requested it.\n"
    "7. If unrequested work has already started, do not extend it. Mention it briefly; "
    "do not repair or remove it without permission.\n"
    "8. Continue autonomously through the smallest sufficient set of actions and "
    "proportionate verification until the original requested outcome is genuinely complete.\n"
    "9. Do not create extra branches, documents, refactors, audits, deployments, "
    "synchronisations, or follow-up improvements unless explicitly requested or "
    "technically unavoidable.\n"
    "10. Do not stop merely because the task is difficult, slow, uncertain, or partially "
    "complete. Stop only when the original outcome is complete or a genuine blocker "
    "requires new user authority or an external state change.\n"
    "11. If additional authority is genuinely required, ask the user before expanding scope. "
    "Otherwise, continue working without asking for confirmation.\n"
    "12. Once the original requested outcome is complete, report it concisely."
)


def _background_request_ids(runtime: Any) -> set[str]:
    """Return request IDs whose detached generations are still being handled."""
    raw_ids = getattr(runtime, "_background_request_ids", None)
    if not isinstance(raw_ids, (set, frozenset, list, tuple)):
        return set()
    return {str(request_id) for request_id in raw_ids if str(request_id or "").strip()}


def _active_request_meta(runtime: Any) -> dict[str, Any] | None:
    """Resolve foreground metadata, then the newest detached request metadata."""
    current = getattr(runtime, "current_request_meta", None)
    if isinstance(current, dict) and current.get("request_id"):
        return current

    background_ids = _background_request_ids(runtime)
    if not background_ids:
        return None

    registry = getattr(runtime, "_request_meta_by_id", None)
    if isinstance(registry, dict):
        # Request metadata is inserted in start order. Prefer the most recently
        # started detached generation when more than one is still outstanding.
        for request_id, candidate in reversed(tuple(registry.items())):
            if (
                str(request_id) in background_ids
                and isinstance(candidate, dict)
                and candidate.get("request_id")
            ):
                return candidate

    # Runtimes without a metadata registry may retain the request as last_prompt.
    last_prompt = getattr(runtime, "last_prompt", None)
    last_request_id = str(getattr(last_prompt, "request_id", None) or "")
    if last_prompt is not None and last_request_id in background_ids:
        return {
            "request_id": last_request_id,
            "chat_id": getattr(last_prompt, "chat_id", None),
            "prompt": str(getattr(last_prompt, "prompt", "") or ""),
            "source": str(getattr(last_prompt, "source", "text") or "text"),
            "summary": str(getattr(last_prompt, "summary", "") or ""),
        }
    return None


def _active_request_metas(runtime: Any) -> list[dict[str, Any]]:
    """Return every known active foreground or detached request exactly once."""

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    state = object.__getattribute__(runtime, "__dict__")
    registry = state.get("_request_meta_by_id")
    executions = state.get("_session_executions")
    if isinstance(executions, dict):
        for execution in executions.values():
            active_request = str(getattr(execution, "active_request", "") or "")
            if not active_request:
                continue
            candidate = getattr(execution, "values", {}).get("current_request_meta")
            if not isinstance(candidate, dict) and isinstance(registry, dict):
                candidate = registry.get(active_request)
            if isinstance(candidate, dict) and candidate.get("request_id"):
                request_id = str(candidate["request_id"])
                if request_id not in seen:
                    seen.add(request_id)
                    result.append(candidate)
    current = state.get("current_request_meta")
    if isinstance(current, dict) and current.get("request_id"):
        request_id = str(current["request_id"])
        if request_id not in seen:
            seen.add(request_id)
            result.append(current)
    if isinstance(registry, dict):
        for request_id in _background_request_ids(runtime):
            candidate = registry.get(request_id)
            if (
                request_id not in seen
                and isinstance(candidate, dict)
                and candidate.get("request_id")
            ):
                seen.add(request_id)
                result.append(candidate)
    return result


def _active_executions(runtime: Any) -> tuple[Any, ...]:
    """Snapshot active Session executions without inheriting one Session context."""

    state = object.__getattribute__(runtime, "__dict__")
    executions = state.get("_session_executions")
    if not isinstance(executions, dict):
        return ()
    return tuple(
        execution
        for execution in executions.values()
        if str(getattr(execution, "active_request", "") or "")
    )


def mark_user_interrupt(
    runtime: Any,
    reason: str,
    *,
    request_meta: dict[str, Any] | None = None,
) -> None:
    """Record that the active turn is being intentionally stopped by the user."""
    reason = str(reason or "").strip()
    if reason not in _USER_INTERRUPT_REASONS:
        return
    meta = request_meta if isinstance(request_meta, dict) else _active_request_meta(runtime)
    request_id = None
    if isinstance(meta, dict):
        rid = meta.get("request_id")
        if rid:
            request_id = str(rid)
    interrupt = {
        "reason": reason,
        "request_id": request_id,
        "at": time.time(),
    }
    interrupts = getattr(runtime, "_user_interrupts", None)
    if not isinstance(interrupts, dict):
        interrupts = {}
        runtime._user_interrupts = interrupts
    interrupts[request_id or "*"] = interrupt
    # Retain the legacy single value for compatibility and operator inspection.
    runtime._user_interrupt = interrupt


def peek_user_interrupt(runtime: Any, request_id: str | None = None) -> str | None:
    """Return interrupt reason if one is pending for this turn, without consuming it."""
    interrupts = getattr(runtime, "_user_interrupts", None)
    if isinstance(interrupts, dict):
        candidate = interrupts.get(str(request_id)) if request_id else None
        if candidate is None:
            candidate = interrupts.get("*")
        if isinstance(candidate, dict):
            reason = str(candidate.get("reason") or "").strip()
            if reason in _USER_INTERRUPT_REASONS:
                return reason
    data = getattr(runtime, "_user_interrupt", None)
    if not isinstance(data, dict):
        return None
    reason = str(data.get("reason") or "").strip()
    if reason not in _USER_INTERRUPT_REASONS:
        return None
    marked_id = data.get("request_id")
    if request_id and marked_id and str(request_id) != str(marked_id):
        return None
    return reason


def consume_user_interrupt(runtime: Any, request_id: str | None = None) -> str | None:
    """Consume a matching intentional user interrupt; return reason or None."""
    reason = peek_user_interrupt(runtime, request_id)
    if reason is None:
        return None
    interrupts = getattr(runtime, "_user_interrupts", None)
    if isinstance(interrupts, dict):
        interrupts.pop(str(request_id) if request_id else "*", None)
        if request_id:
            interrupts.pop("*", None)
    legacy = getattr(runtime, "_user_interrupt", None)
    if not isinstance(legacy, dict) or (
        not request_id
        or not legacy.get("request_id")
        or str(legacy.get("request_id")) == str(request_id)
    ):
        runtime._user_interrupt = None
    return reason


def extract_steer_direction(update: Any, context: Any) -> str:
    """Return the free-text direction after /steer (preserves punctuation and newlines)."""
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    text = str(getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
    if text:
        match = _STEER_CMD_RE.match(text)
        if match:
            return str(match.group(1) or "").strip()
    args = getattr(context, "args", None) or []
    return " ".join(str(a) for a in args if str(a).strip()).strip()


def _steer_media_items(update: Any, context: Any) -> list[dict[str, Any]]:
    """Read upload descriptors carried by the Workbench /steer command."""
    for candidate in (
        getattr(context, "steer_media", None),
        getattr(update, "_hashi_command_media", None),
    ):
        if not isinstance(candidate, (list, tuple)):
            continue
        items: list[dict[str, Any]] = []
        for entry in candidate:
            if not isinstance(entry, dict):
                continue
            local_path = str(entry.get("local_path") or "").strip()
            # The Session API hands over attachments it has already committed,
            # so an entry may name its attachment instead of a local file.
            attachment_id = str(entry.get("attachment_id") or "").strip()
            if not local_path and not attachment_id:
                continue
            items.append(
                {
                    "local_path": local_path,
                    "attachment_id": attachment_id,
                    "media_kind": (
                        str(entry.get("media_kind") or "document").strip().casefold()
                        or "document"
                    ),
                    "filename": str(
                        entry.get("filename")
                        or (Path(local_path).name if local_path else "")
                        or "attachment"
                    ),
                    "mime_type": str(
                        entry.get("mime_type") or entry.get("content_type") or ""
                    ),
                }
            )
        if items:
            return items
    return []


def _compose_steer_direction(
    direction: str, media_items: list[dict[str, Any]]
) -> str:
    """Keep the user's sentence and the attachment instructions together."""
    if not media_items:
        return direction
    from orchestrator import runtime_media

    prompts: list[str] = []
    for index, item in enumerate(media_items):
        prompt_text, _summary = runtime_media.build_media_prompt(
            str(item.get("media_kind") or "document"),
            str(item.get("filename") or "attachment"),
            caption=direction if index == 0 else "",
        )
        prompts.append(
            prompt_text.replace("{local_path}", str(item.get("local_path") or ""))
        )
    return "\n\n".join(part for part in prompts if part).strip()


async def _prepare_command_media(
    runtime: Any,
    *,
    chat_id: Any,
    prompt: str,
    source: str,
    request_metadata: dict[str, Any],
    media_items: list[dict[str, Any]],
) -> tuple[str, dict[str, Any], dict[str, Any] | None, tuple[str, ...]]:
    """Bind /steer attachments to the new request through the media store."""
    from orchestrator.multimodal_contract import (
        attachment_manifest,
        canonical_request_content,
    )
    from orchestrator.runtime_media import _single_attachment_request

    store = getattr(runtime, "session_store", None)
    session_id = str(request_metadata.get("session_id") or "").strip()
    owner_id = str(request_metadata.get("owner_id") or "").strip()
    local_items: list[dict[str, Any]] = []
    committed_items: list[dict[str, Any]] = []
    for item in media_items:
        if (
            str(item.get("attachment_id") or "").strip()
            and store is not None
            and session_id
            and owner_id
        ):
            # The authenticated Session API already committed these bytes: the
            # steered turn references them instead of writing a second copy.
            committed_items.append(item)
        else:
            local_items.append(item)

    parts: list[dict[str, Any]] = []
    next_index = 1
    if str(prompt or "").strip():
        parts.append({"type": "text", "item_index": next_index, "text": str(prompt)})
        next_index += 1
    for item in local_items:
        local_path = Path(str(item.get("local_path") or ""))
        if not local_path.is_file():
            continue
        content, _manifest = _single_attachment_request(
            "",
            media_kind=str(item.get("media_kind") or "document"),
            filename=str(item.get("filename") or local_path.name or "attachment"),
            local_path=local_path,
            transport={
                "mime_type": str(item.get("mime_type") or ""),
                "caption": "",
            },
        )
        for part in content["parts"]:
            normalized = dict(part)
            normalized["item_index"] = next_index
            next_index += 1
            parts.append(normalized)
    staged: tuple[str, ...] = ()
    request_content: dict[str, Any] | None = None
    if any(part.get("type") == "media" for part in parts):
        request_content = canonical_request_content(parts)
        from orchestrator.telegram_media_admission import admit_session_media

        prompt, request_content, request_metadata, staged = await asyncio.to_thread(
            admit_session_media,
            runtime,
            source=source,
            chat_id=chat_id,
            prompt=prompt,
            request_content=request_content,
            request_metadata=dict(request_metadata),
            idempotency_key=None,
        )
        parts = [dict(part) for part in request_content["parts"]]
        next_index = (
            max((int(part.get("item_index") or 0) for part in parts), default=0) + 1
        )
        request_metadata = dict(request_metadata)
    if not committed_items:
        return prompt, request_metadata, request_content, tuple(staged)

    for item in committed_items:
        canonical = store.attachment_canonical_part(
            session_id=session_id,
            owner_id=owner_id,
            attachment_id=str(item["attachment_id"]).strip(),
            item_index=next_index,
        )
        media_kind = str(item.get("media_kind") or "").strip().casefold()
        if media_kind:
            canonical["kind"] = media_kind
        parts.append(canonical)
        next_index += 1
    request_content = canonical_request_content(parts)
    request_metadata = dict(request_metadata)
    request_metadata["canonical_content_version"] = request_content["version"]
    request_metadata["attachment_manifest"] = [
        dict(item) for item in attachment_manifest(request_content)
    ]
    request_metadata["session_message_content"] = [
        {"type": "text", "text": part["text"]}
        if part["type"] == "text"
        else {
            "type": "attachment",
            "attachment_id": part["attachment_id"],
            "caption": str(part.get("caption") or ""),
            **(
                {"semantic_role": part["semantic_role"]}
                if part.get("semantic_role")
                else {}
            ),
        }
        for part in request_content["parts"]
    ]
    return prompt, request_metadata, request_content, tuple(staged)


async def _discard_staged_command_media(
    runtime: Any,
    request_metadata: dict[str, Any],
    attachment_ids: tuple[str, ...],
) -> None:
    if not attachment_ids:
        return
    store = getattr(runtime, "session_store", None)
    session_id = str(request_metadata.get("session_id") or "")
    owner_id = str(request_metadata.get("owner_id") or "")
    if store is None or not session_id or not owner_id:
        return
    try:
        await asyncio.to_thread(
            store.discard_unbound_attachments,
            session_id=session_id,
            owner_id=owner_id,
            attachment_ids=attachment_ids,
        )
    except Exception:
        pass


def build_steer_prompt(*, direction: str, original_prompt: str = "", backend: str = "") -> str:
    """Compose a mid-task course-correction prompt that keeps progress/artefacts."""
    direction = str(direction or "").strip()
    original = str(original_prompt or "").strip()
    backend_note = f"\nActive backend/engine at interrupt: {backend}" if backend else ""
    original_block = ""
    if original:
        # Bound size so steer stays usable on small-context models.
        clipped = original if len(original) <= 12000 else (original[:12000] + "\n…[original task truncated]")
        original_block = (
            "\n\n--- Original task context (for continuity; do not restart from zero) ---\n"
            f"{clipped}\n"
            "--- End original task context ---"
        )
    return (
        "[HASHI /steer — mid-task course correction]\n"
        "The user interrupted the previous turn to add direction. This is NOT a new blank task.\n"
        "Requirements:\n"
        "1. Stop the previous approach only where it conflicts with the new direction.\n"
        "2. KEEP all interim progress already made: workspace files, artefacts, tool results, "
        "CLI session state, partial answers, and thinking already produced.\n"
        "3. Do NOT call session-reset flows, wipe workspaces, or discard completed sub-steps "
        "unless the new direction explicitly requires it.\n"
        "4. Continue from the current state and incorporate the additional direction below.\n"
        f"{backend_note}\n\n"
        "Additional direction / requirement from the user:\n"
        f"{direction}"
        f"{original_block}"
    )


def _unwrap_focus_original(prompt: str) -> str:
    """Recover the original task when /focus is invoked more than once."""
    text = str(prompt or "").strip()
    marker_start = "--- Original user task"
    marker_end = "\n--- End original user task ---"
    start = text.rfind(marker_start)
    if start < 0:
        return text
    content_start = text.find("\n", start)
    if content_start < 0:
        return text
    end = text.find(marker_end, content_start)
    if end < 0:
        return text
    return text[content_start + 1 : end].strip()


def build_focus_prompt(*, original_prompt: str, backend: str = "") -> str:
    """Compose a one-off scope correction around the active or most recent task."""
    original = _unwrap_focus_original(original_prompt)
    backend_note = f"\nActive backend/engine at interrupt: {backend}" if backend else ""
    clipped = original if len(original) <= 12000 else (original[:12000] + "\n…[original task truncated]")
    return (
        "[HASHI /focus — one-off scope correction]\n"
        "The user invoked /focus to narrow execution without stopping the original task. "
        "This is not a new task and not a request to pause, cancel, wrap up, or only report "
        "status. Continue the original task after applying the scope correction."
        f"{backend_note}\n\n"
        f"{_FOCUS_DIRECTION}\n\n"
        "--- Original user task (continue this task; preserve progress; do not restart) ---\n"
        f"{clipped}\n"
        "--- End original user task ---"
    )


async def _shutdown_active_backend(runtime: Any) -> str:
    """Kill the active backend process/request tree. Returns a short status label."""
    # Flexible runtime path
    backend_manager = getattr(runtime, "backend_manager", None)
    if backend_manager is not None:
        current = getattr(backend_manager, "current_backend", None)
        if current is not None and hasattr(current, "shutdown"):
            await current.shutdown()
            return str(getattr(runtime.config, "active_backend", "") or "backend")
        return "none"

    # Fixed / legacy runtime path
    backend = getattr(runtime, "backend", None)
    if backend is not None and hasattr(backend, "shutdown"):
        await backend.shutdown()
        engine = getattr(getattr(runtime, "config", None), "engine", None)
        return str(engine or "backend")
    return "none"


async def _interrupt_active_backend(runtime: Any, *, reason: str) -> str:
    """Issue the independent process signal before orderly loop cleanup."""

    lane = getattr(runtime, "control_lane", None)
    if lane is not None:
        try:
            result = await asyncio.wait_for(lane.interrupt(reason), timeout=10.0)
            runtime.logger.info(
                "Agent control lane interrupt reason=%s backend=%s interrupted=%s "
                "worker_thread=%s",
                result.reason,
                result.backend,
                result.interrupted,
                result.worker_thread_id,
            )
        except Exception as exc:
            runtime.logger.warning(
                "Agent control lane interruption failed (%s); continuing with "
                "orderly cleanup: %s",
                type(exc).__name__,
                exc,
            )
    return await _shutdown_active_backend(runtime)


async def _interrupt_agent_backends(
    runtime: Any,
    executions: tuple[Any, ...],
    *,
    reason: str,
) -> None:
    """Interrupt every active Session backend owned by this Agent."""

    if not executions:
        await _interrupt_active_backend(runtime, reason=reason)
        return
    for execution in executions:
        with runtime_execution.bind(execution):
            await _interrupt_active_backend(runtime, reason=reason)


async def _clear_request_queue(
    runtime: Any,
    *,
    session_id: str | None = None,
) -> int:
    return await runtime_pending.clear_ready(runtime, session_id=session_id)


def _runtime_tasks_to_cancel(runtime: Any) -> tuple[asyncio.Task[Any], ...]:
    """Snapshot cancellable Agent tasks before advancing the stop fence."""
    current = asyncio.current_task()
    tasks: set[asyncio.Task[Any]] = set()
    for attribute in (
        "_background_tasks",
        "_scheduled_retry_tasks",
        "_persona_background_status_tasks",
        "_session_execution_tasks",
        "_generation_tasks_by_request",
        "_background_completion_tasks_by_request",
    ):
        values = getattr(runtime, attribute, None)
        if isinstance(values, dict):
            values = tuple(values.values())
        if isinstance(values, (set, list, tuple)):
            tasks.update(
                task
                for task in values
                if isinstance(task, asyncio.Task)
                and task is not current
                and not task.done()
            )
    return tuple(tasks)


async def _settle_stop_steps(
    steps: list[asyncio.Task[Any]],
) -> tuple[list[Any], bool]:
    """Wait until every stop step has stopped removing work, then report.

    ``asyncio.gather`` re-raises the first failure while its siblings keep
    running.  One of those siblings is the queue recall, and a recall that is
    still in flight after the record was closed removes work the hand-back never
    saw.  So the record may only be finalised once all of them have come to
    rest; the same holds when the stop itself is cancelled.
    """

    try:
        results = await asyncio.gather(*steps, return_exceptions=True)
    except asyncio.CancelledError:
        # The stop was cancelled while its steps were still running. They are
        # the writers of the record and the drainers of the queue: let them
        # settle before the caller closes the record over what they did.
        try:
            results = await asyncio.gather(*steps, return_exceptions=True)
        except asyncio.CancelledError:
            results = [asyncio.CancelledError() for _ in steps]
        return list(results), True
    return list(results), False


async def _cancel_runtime_tasks(tasks: tuple[asyncio.Task[Any], ...]) -> int:
    """Cancel the pre-fence snapshot without consuming post-stop work."""

    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    return len(tasks)


async def _cancel_managed_background_jobs(
    runtime: Any,
    *,
    before_agent_stop_epoch: int,
) -> int:
    """Cancel this Agent's managed OS jobs through the existing manager facade."""

    orchestrator = getattr(runtime, "orchestrator", None)
    manager = getattr(runtime, "background_job_manager", None) or getattr(
        orchestrator, "background_job_manager", None
    )
    if manager is None:
        return 0
    list_jobs = getattr(manager, "list", None)
    cancel = getattr(manager, "cancel", None)
    if not callable(list_jobs) or not callable(cancel):
        return 0
    records = list_jobs(
        agent=str(getattr(runtime, "name", "") or ""),
        states={"created", "starting", "running", "cancel_requested"},
        # A stop must cover all owned work, not one operator display page.
        limit=-1,
    )
    if inspect.isawaitable(records):
        records = await records
    cancelled = 0
    for record in records or ():
        origin = (
            record.get("origin", {})
            if isinstance(record, dict)
            else getattr(record, "origin", {})
        )
        raw_epoch = origin.get("agent_stop_epoch") if isinstance(origin, dict) else None
        try:
            record_epoch = int(raw_epoch) if raw_epoch is not None else -1
        except (TypeError, ValueError):
            record_epoch = -1
        if record_epoch >= int(before_agent_stop_epoch):
            continue
        job_id = (
            record.get("job_id")
            if isinstance(record, dict)
            else getattr(record, "job_id", None)
        )
        if not job_id:
            continue
        result = cancel(str(job_id), grace_seconds=2.0)
        if inspect.isawaitable(result):
            await result
        cancelled += 1
    return cancelled


async def _recall_request_queue(runtime: Any, count: int | None = None) -> int:
    """Compatibility wrapper for recalling READY and FUTURE requests."""

    return (await runtime_pending.recall_pending(runtime, count)).total


def _command_session_id(runtime: Any, update: Any) -> str | None:
    config = getattr(runtime, "global_config", None)
    has_store_config = bool(
        getattr(runtime, "session_store", None) is not None
        or getattr(config, "bridge_home", None)
        or getattr(config, "project_root", None)
    )
    if not has_store_config or not getattr(runtime, "name", None):
        return None
    try:
        session = runtime_session.current_session_for_update(runtime, update)
    except (AttributeError, runtime_session.SessionNotFound):
        return None
    return str(session.get("session_id") or "") or None


def _meta_session_id(meta: dict[str, Any] | None) -> str:
    if not isinstance(meta, dict):
        return ""
    return str(meta.get("hashi_session_id") or meta.get("session_id") or "")


def _request_run_id(
    runtime: Any,
    request_id: str,
    *,
    request_meta: dict[str, Any] | None = None,
) -> str:
    if isinstance(request_meta, dict):
        candidate = str(
            request_meta.get("hashi_run_id")
            or request_meta.get("run_id")
            or ""
        )
        if candidate:
            return candidate
    store = getattr(runtime, "session_store", None)
    lookup = getattr(store, "get_run_by_request", None)
    if not callable(lookup) or not request_id:
        return ""
    try:
        run = lookup(
            str(request_id),
            agent_id=str(getattr(runtime, "name", "")),
        )
    except Exception:
        return ""
    return str(run.get("run_id") or "") if isinstance(run, dict) else ""


async def _steer_continuation_evidence(
    runtime: Any, request_id: str
) -> dict[str, Any]:
    backend_manager = getattr(runtime, "backend_manager", None)
    backend = getattr(backend_manager, "current_backend", None)
    resolver = getattr(backend, "steer_continuation_evidence", None)
    if callable(resolver):
        try:
            evidence = resolver(str(request_id or ""))
            if inspect.isawaitable(evidence):
                evidence = await evidence
            if isinstance(evidence, dict) and evidence:
                return dict(evidence)
        except Exception as exc:
            runtime.logger.warning(
                "Steer continuation evidence readback failed: %s",
                type(exc).__name__,
            )
    return {
        "kind": "request_interrupt_marker",
        "source_request_id": str(request_id or ""),
        "status": "continuation_requested",
        "evidence_ref": f"request:{request_id}:user_steer",
    }


async def _native_steer_active(
    runtime: Any,
    direction: str,
    *,
    request_id: str,
) -> dict[str, Any] | None:
    """Use a backend's real in-flight steer operation when one is available."""

    backend_manager = getattr(runtime, "backend_manager", None)
    backend = getattr(backend_manager, "current_backend", None)
    if backend is None:
        backend = getattr(runtime, "backend", None)
    steer = getattr(backend, "steer_active", None)
    if not callable(steer):
        return None
    try:
        evidence = steer(str(direction or ""), request_id=str(request_id or ""))
        if inspect.isawaitable(evidence):
            evidence = await evidence
    except Exception as exc:
        runtime.logger.warning(
            "Native steer unavailable; using durable successor path: %s",
            type(exc).__name__,
        )
        return None
    if not isinstance(evidence, dict) or evidence.get("status") != "accepted":
        return None
    return dict(evidence)


def _command_request_route(
    runtime: Any, update: Any
) -> tuple[Any, dict[str, Any], bool] | None:
    if _command_session_id(runtime, update) is None:
        return None
    try:
        return runtime_session.request_route_for_update(runtime, update)
    except (AttributeError, runtime_session.SessionNotFound):
        return None


async def _enqueue_command_request(
    runtime: Any,
    update: Any,
    prompt: str,
    source: str,
    summary: str,
    request_metadata_updates: dict[str, Any] | None = None,
    continuation_parent_meta: dict[str, Any] | None = None,
    media_items: list[dict[str, Any]] | None = None,
    **options: Any,
) -> Any:
    route = _command_request_route(runtime, update)
    merged_request_metadata: dict[str, Any] | None = None
    if route is not None:
        from orchestrator.frontend_delivery import (
            RUN_DELIVERY_ROUTE_METADATA_KEY,
            route_destination,
        )

        chat_id, request_metadata, deliver_to_telegram = route
        parent_session_id = _meta_session_id(continuation_parent_meta)
        if (
            parent_session_id
            and parent_session_id == str(request_metadata.get("session_id") or "")
        ):
            parent_request_metadata = continuation_parent_meta.get("request_metadata")
            parent_route = (
                parent_request_metadata.get(RUN_DELIVERY_ROUTE_METADATA_KEY)
                if isinstance(parent_request_metadata, dict)
                else None
            )
            telegram_destination = route_destination(parent_route, "telegram")
            parent_channel = str(
                (telegram_destination or {}).get("channel_key") or ""
            ).strip()
            if re.fullmatch(r"-?[1-9]\d*", parent_channel):
                chat_id = int(parent_channel)
            else:
                candidate_chat_id = continuation_parent_meta.get("chat_id")
                if isinstance(candidate_chat_id, int) and candidate_chat_id != 0:
                    chat_id = candidate_chat_id
        merged_request_metadata = dict(request_metadata)
        merged_request_metadata.update(dict(request_metadata_updates or {}))
        options.setdefault("deliver_to_telegram", deliver_to_telegram)
    else:
        chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
        if request_metadata_updates:
            merged_request_metadata = dict(request_metadata_updates)

    staged_attachment_ids: tuple[str, ...] = ()
    if media_items:
        if merged_request_metadata is None:
            merged_request_metadata = {}
        (
            prompt,
            merged_request_metadata,
            request_content,
            staged_attachment_ids,
        ) = await _prepare_command_media(
            runtime,
            chat_id=chat_id,
            prompt=prompt,
            source=source,
            request_metadata=merged_request_metadata,
            media_items=media_items,
        )
        if request_content is not None:
            options["request_content"] = request_content
    if merged_request_metadata is not None:
        options["request_metadata"] = merged_request_metadata

    try:
        request_id = await runtime.enqueue_request(
            chat_id,
            prompt,
            source,
            summary,
            **options,
        )
    except BaseException:
        await _discard_staged_command_media(
            runtime, merged_request_metadata or {}, staged_attachment_ids
        )
        raise
    if not request_id and staged_attachment_ids:
        await _discard_staged_command_media(
            runtime, merged_request_metadata or {}, staged_attachment_ids
        )
    return request_id


async def _notify_interrupted(
    runtime: Any,
    *,
    reason: str,
    error: str,
    summary: str,
    request_meta: dict[str, Any] | None = None,
) -> None:
    meta = request_meta if isinstance(request_meta, dict) else _active_request_meta(runtime)
    notify = getattr(runtime, "_notify_right_brain_interrupted", None)
    if not callable(notify):
        return
    if not isinstance(meta, dict) or not meta.get("request_id"):
        return
    try:
        item = SimpleNamespace(
            request_id=str(meta.get("request_id") or ""),
            chat_id=meta.get("chat_id"),
            prompt=str(meta.get("prompt") or ""),
            source=str(meta.get("source") or "text"),
            summary=str(meta.get("summary") or summary),
            session_id=_meta_session_id(meta),
            run_id=str(meta.get("hashi_run_id") or meta.get("run_id") or ""),
        )
        is_bridge_request = item.source.startswith("bridge:") or item.source.startswith("bridge-transfer:")
        notify(
            item,
            item.prompt,
            is_bridge_request=is_bridge_request,
            reason=reason,
            error=error,
        )
    except Exception as exc:
        runtime.logger.warning("Failed to notify interrupted turn for %s: %s", reason, exc)


def _capture_original_prompt(
    runtime: Any,
    *,
    request_meta: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> str:
    meta = request_meta if isinstance(request_meta, dict) else _active_request_meta(runtime)
    if isinstance(meta, dict) and (
        not session_id or not _meta_session_id(meta) or _meta_session_id(meta) == session_id
    ):
        prompt = str(meta.get("prompt") or "").strip()
        if prompt:
            return prompt
    last_prompt = getattr(runtime, "last_prompt", None)
    if last_prompt is not None:
        last_session_id = str(getattr(last_prompt, "session_id", "") or "")
        if session_id and last_session_id and last_session_id != session_id:
            return ""
        prompt = str(getattr(last_prompt, "prompt", "") or "").strip()
        if prompt:
            return prompt
    return ""


def _unconfirmed_stopped_requests(runtime: Any, request_ids: set[str]) -> tuple[str, ...]:
    """Confirm accepted Runs through their owner before reporting stop success."""
    from orchestrator.session_store import SessionStore

    store = getattr(runtime, "session_store", None)
    if not isinstance(store, SessionStore):
        # Legacy requests have no canonical Run to confirm.
        return ()
    unconfirmed: list[str] = []
    for request_id in sorted(request_ids):
        try:
            run = store.get_run_by_request(request_id, agent_id=runtime.name)
        except Exception as exc:
            runtime.logger.warning(
                "User-stop terminal readback failed for %s (%s)",
                request_id,
                type(exc).__name__,
            )
            unconfirmed.append(request_id)
        else:
            if run["state"] != "stopped":
                unconfirmed.append(request_id)
    return tuple(unconfirmed)


async def cmd_stop(runtime: Any, update: Any, context: Any) -> None:
    if not runtime._is_authorized_user(update.effective_user.id):
        return

    active = getattr(runtime.config, "active_backend", None) or getattr(runtime.config, "engine", "")
    runtime.logger.warning(
        f"Manual stop requested for agent {runtime.name} "
        f"(queue_size={runtime.queue.qsize()}, backend={active})"
    )
    session_id = _command_session_id(runtime, update)
    question_id = getattr(context, "_hashi_question_stop_id", None)
    async with stop_fence_lock_for(runtime):
        active_metas = _active_request_metas(runtime)
        active_meta = active_metas[0] if active_metas else None
        active_executions = _active_executions(runtime)
        if question_id:
            from orchestrator.run_questions import QuestionError, RunQuestions
            try:
                claim = await asyncio.to_thread(
                    RunQuestions(runtime_session.ensure_store(runtime)).stop_claim,
                    question_id=str(question_id), agent_id=runtime.name,
                )
            except (QuestionError, LookupError, OSError):
                return {"ok": False, "error_code": "question_stop_not_active"}
            active_ids = {str(meta.get("request_id") or "") for meta in active_metas}
            active_ids.update(str(getattr(item, "active_request", "") or "") for item in active_executions)
            if claim["request_id"] not in active_ids:
                return {"ok": False, "error_code": "question_stop_not_active"}
        execution_by_request = {
            str(getattr(execution, "active_request", "") or ""): execution
            for execution in active_executions
        }
        busy = _agent_is_busy(runtime)
        runtime_tasks = _runtime_tasks_to_cancel(runtime)
        fence = advance_runtime_fence(
            runtime,
            reason="user_stop",
            request_id=str((active_meta or {}).get("request_id") or ""),
            source=f"session:{session_id}" if session_id else "command:/stop",
        )
        from orchestrator import runtime_cancel

        stopped_request_ids = set(execution_by_request)
        stopped_request_ids.update(
            str(meta.get("request_id") or "")
            for meta in active_metas
            if meta.get("request_id")
        )
        runtime_cancel.requested_ids(runtime).update(stopped_request_ids)
    interrupted_tasks: list[Any] = []
    if busy:
        candidates = active_metas or ([active_meta] if active_meta else [None])
        for meta in candidates:
            request_id = str((meta or {}).get("request_id") or "")
            execution = execution_by_request.get(request_id)
            with runtime_execution.bind(execution):
                selected_backend = (
                    getattr(runtime.config, "active_backend", None)
                    or getattr(runtime.config, "engine", "")
                )
                interrupted = runtime_retry.remember_interrupted_task(
                    runtime,
                    meta,
                    backend=str(selected_backend or active or ""),
                    reason="user_stop",
                )
            if interrupted is not None:
                interrupted_tasks.append(interrupted)
    # A forced reboot records the turns this stop interrupted, before the queue
    # is drained, so the record cannot describe work it never removed. Only the
    # stop issued by that operation may touch its record: an ordinary /stop
    # reads nothing, so it can neither swallow nor finish an armed capture.
    reboot_operation_id = ""
    if str(getattr(context, "source_channel", "") or "").strip().lower() == "reboot":
        reboot_operation_id = str(
            getattr(context, "_hashi_reboot_operation_id", "") or ""
        ).strip()
    reboot_record = (
        reboot_capture.armed(runtime, reboot_operation_id)
        if reboot_operation_id
        else None
    )
    try:
        if reboot_record is not None and interrupted_tasks:
            try:
                reboot_record.record_interrupted(interrupted_tasks)
            except OSError:
                runtime.logger.warning(
                    "Reboot capture: interrupted turns not recorded for %s",
                    runtime.name,
                )
        # Mark every foreground and detached request before cancelling work so each
        # terminal callback suppresses the expected backend exit independently.
        if active_metas:
            for meta in active_metas:
                request_id = str(meta.get("request_id") or "")
                with runtime_execution.bind(execution_by_request.get(request_id)):
                    mark_user_interrupt(runtime, "user_stop", request_meta=meta)
        elif busy:
            mark_user_interrupt(runtime, "user_stop", request_meta=active_meta)
        if busy:
            try:
                from orchestrator.context_compaction import cancel_runtime_compaction

                await cancel_runtime_compaction(runtime)
            except Exception as exc:
                runtime.logger.warning(
                    "Context compaction cancellation warning during /stop: %s: %s",
                    type(exc).__name__,
                    exc,
                )
            await _interrupt_agent_backends(
                runtime,
                active_executions,
                reason="USER_STOP",
            )
            for meta in active_metas or ([active_meta] if active_meta else []):
                request_id = str((meta or {}).get("request_id") or "")
                with runtime_execution.bind(execution_by_request.get(request_id)):
                    await _notify_interrupted(
                        runtime,
                        reason="user_stop",
                        error="/stop received while right brain was running",
                        summary="Manual stop",
                        request_meta=meta,
                    )

        # Every branch below can still take work away. They are settled as a
        # group: a failure in one must not leave the queue recall running after
        # the record has been closed (and after the abort hand-back read it).
        stop_steps = [
            asyncio.ensure_future(_cancel_runtime_tasks(runtime_tasks)),
            asyncio.ensure_future(
                runtime_pending.recall_pending(
                    runtime,
                    session_id=None,
                    before_agent_stop_epoch=fence.epoch,
                    capture=reboot_record,
                )
            ),
            asyncio.ensure_future(
                _cancel_managed_background_jobs(
                    runtime,
                    before_agent_stop_epoch=fence.epoch,
                )
            ),
        ]
        results, cancelled_while_stopping = await _settle_stop_steps(stop_steps)
        failed_step = next(
            (item for item in results if isinstance(item, BaseException)), None
        )
        if cancelled_while_stopping:
            raise asyncio.CancelledError()
        if failed_step is not None:
            raise failed_step
        cancelled_tasks, removed, cancelled_jobs = results
        dropped = removed.total
    except BaseException as exc:
        if reboot_record is not None:
            # A stop that fails half-way has still removed work: close the
            # record with the failure that ended it, so it never reads like a
            # stop that is still running.
            reboot_record.fail(exc)
            reboot_capture.disarm(runtime, reboot_record.operation_id)
        raise
    else:
        if reboot_record is not None:
            reboot_capture.complete(runtime, reboot_record)
    # The record is finished above on both paths, so the reply below can never be
    # sent for a stop whose record is still half-written.

    unconfirmed = await asyncio.to_thread(
        _unconfirmed_stopped_requests, runtime, stopped_request_ids
    )
    if unconfirmed:
        runtime.logger.warning("Agent stop not confirmed for %s", unconfirmed)
        await runtime._reply_text(
            update,
            ui_language.tr("control.stop.unconfirmed", count=len(unconfirmed)),
        )
        return {"ok": False, "error_code": "question_stop_unconfirmed"} if question_id else None

    continuation_note = (
        ui_language.tr("control.stop.continuation_saved")
        if interrupted_tasks
        else ""
    )
    await runtime._reply_text(
        update,
        (
            ui_language.tr(
                "control.stop.stopped",
                count=dropped,
                jobs=cancelled_jobs,
                tasks=cancelled_tasks,
                epoch=fence.epoch,
            )
            if busy
            else ui_language.tr(
                "control.stop.cleared_idle",
                count=dropped,
                jobs=cancelled_jobs,
                tasks=cancelled_tasks,
                epoch=fence.epoch,
            )
        )
        + continuation_note,
    )
    return {"ok": True} if question_id else None


def _user_is_authorized(runtime: Any, update: Any) -> bool:
    checker = getattr(runtime, "_is_authorized_user", None)
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if callable(checker):
        return bool(checker(user_id))
    authorized_id = getattr(getattr(runtime, "global_config", None), "authorized_id", None)
    if authorized_id is None:
        return True
    return user_id == authorized_id


_REPLY_DELIVERY_SINK: contextvars.ContextVar[list[dict[str, Any]] | None] = (
    contextvars.ContextVar("hashi_reply_delivery_sink", default=None)
)


def record_reply_delivery_outcome(outcome: dict[str, Any]) -> None:
    """Record the truthful outcome of a transport reply for the active task."""
    sink = _REPLY_DELIVERY_SINK.get()
    if sink is not None:
        sink.append(dict(outcome))


async def _reply(runtime: Any, update: Any, text: str) -> Any:
    if hasattr(runtime, "_reply_text"):
        return await runtime._reply_text(update, text)
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if message is not None and hasattr(message, "reply_text"):
        return await message.reply_text(text)
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is not None and hasattr(runtime, "send_long_message"):
        return await runtime.send_long_message(chat_id, text, purpose="steer-command")
    return None


async def _deliver_post_effect_reply(
    runtime: Any,
    update: Any,
    text: str,
    *,
    command_name: str,
) -> dict[str, Any]:
    """Deliver a confirmation reply after a command's side effects already committed.

    Reply persistence/delivery errors (such as a transport-reference
    ``SessionConflict`` after Telegram already sent the message, or suppressed /
    rate-limited / failed replies) are recorded truthfully as an independent
    delivery status instead of failing the already-executed command, leaving its
    admission ticket in ``outcome_unknown``, or fabricating ``delivered=True``
    when the underlying reply path returned ``None``.
    """
    from orchestrator.session_store import SessionConflict
    from orchestrator.telegram_delivery_errors import telegram_request_not_submitted

    logger = getattr(runtime, "logger", None)
    sink: list[dict[str, Any]] = []
    token = _REPLY_DELIVERY_SINK.set(sink)
    try:
        sent = await _reply(runtime, update, text)
    except SessionConflict as exc:
        if sink:
            observed = dict(sink[-1])
        else:
            sent_ok = getattr(exc, "sent_message", None) is not None
            delivery_state = str(
                getattr(exc, "delivery_state", None)
                or ("sent_reference_conflict" if sent_ok else "reference_conflict")
            )
            transport_message_id = getattr(exc, "transport_message_id", None)
            observed = {
                "status": delivery_state,
                "sent": sent_ok,
                "transport_message_id": (
                    str(transport_message_id) if transport_message_id is not None else None
                ),
                "error_code": "telegram_transport_reference_conflict",
                "error": str(exc),
            }
        if logger is not None:
            logger.warning(
                "Post-effect /%s reply hit transport reference conflict "
                "(sent=%s, transport_message_id=%s): %s",
                command_name,
                observed.get("sent"),
                observed.get("transport_message_id"),
                exc,
            )
        return observed
    except Exception as exc:
        if sink:
            observed = dict(sink[-1])
        else:
            not_submitted = telegram_request_not_submitted(exc)
            observed = {
                "status": "delivery_failed" if not_submitted else "outcome_unknown",
                "sent": False if not_submitted else None,
                "transport_message_id": None,
                "error_code": type(exc).__name__,
                "error": str(exc),
            }
        if logger is not None:
            logger.warning(
                "Post-effect /%s reply delivery did not confirm delivery after command "
                "execution (status=%s): %s",
                command_name,
                observed.get("status"),
                exc,
            )
        return observed
    finally:
        _REPLY_DELIVERY_SINK.reset(token)

    if sink:
        return dict(sink[-1])
    if sent is not None:
        msg_id = (
            getattr(sent, "_hashi_transport_message_id", None)
            or getattr(sent, "message_id", None)
        )
        return {
            "status": "delivered",
            "sent": True,
            "transport_message_id": (
                str(msg_id) if isinstance(msg_id, (int, str)) else None
            ),
            "error_code": None,
        }
    return {
        "status": "not_observed",
        "sent": None,
        "transport_message_id": None,
        "error_code": None,
    }


def _agent_is_busy(runtime: Any) -> bool:
    """True when a generation is active or work is already queued."""
    if _active_request_meta(runtime) is not None:
        return True
    # Flexible runtimes retain these IDs after a generation detaches and the
    # foreground queue slot is released. The registry should normally resolve
    # their metadata, but the IDs remain an authoritative busy signal during
    # small registration/cleanup races.
    if _background_request_ids(runtime):
        return True
    if getattr(runtime, "is_generating", False):
        return True
    queue = getattr(runtime, "queue", None)
    if queue is not None and not queue.empty():
        return True
    return False


@session_control
async def cmd_steer(
    runtime: Any,
    update: Any,
    context: Any,
    *,
    command_name: str = "steer",
) -> dict[str, Any] | None:
    """Course-correct mid-task, or send a plain new request when idle.

    Busy: stop immediately, keep progress/artefacts, enqueue the steer wrapper.
    Idle: do not wrap — enqueue the direction text only as a new request.
    """
    if not _user_is_authorized(runtime, update):
        return

    focus_mode = command_name == "focus"
    direction = _FOCUS_DIRECTION if focus_mode else extract_steer_direction(update, context)
    media_items = [] if focus_mode else _steer_media_items(update, context)
    if media_items:
        direction = _compose_steer_direction(direction, media_items)
    # A frontend command owns the Idempotency-Key of the Run it queues, so
    # resending that command resolves to the same Run instead of steering twice.
    command_idempotency_key = (
        str(getattr(update, "_hashi_command_idempotency_key", "") or "").strip()
        or None
    )
    enqueue_key_options = (
        {"idempotency_key": command_idempotency_key}
        if command_idempotency_key
        else {}
    )
    if not direction:
        await _reply(
            runtime,
            update,
            "Usage: /steer <additional direction or requirement>\n"
            "Example: /steer also include unit tests for the auth module\n\n"
            "When busy: stops the current turn (like /stop), keeps interim thinking, "
            "progress, and artefacts, then continues with your new direction.\n"
            "When idle: sends your text as a new request without the mid-task wrapper.",
        )
        return

    active = str(
        getattr(runtime.config, "active_backend", None)
        or getattr(runtime.config, "engine", "")
        or ""
    )
    active_meta = _active_request_meta(runtime)
    active_request_id = str(
        (active_meta or {}).get("request_id") or ""
    )
    active_run_id = _request_run_id(
        runtime, active_request_id, request_meta=active_meta
    )
    command_session_id = _command_session_id(runtime, update)
    active_session_id = _meta_session_id(active_meta)
    busy = bool(active_meta) or bool(
        getattr(runtime, "is_generating", False) and not command_session_id
    )
    if (
        busy
        and command_session_id
        and active_session_id != command_session_id
    ):
        busy = False
    original_prompt = (
        _capture_original_prompt(
            runtime,
            request_meta=active_meta,
            session_id=command_session_id,
        )
        if (busy or focus_mode)
        else ""
    )

    runtime.logger.warning(
        f"Manual {command_name} requested for agent {runtime.name} "
        f"(busy={busy}, queue_size={runtime.queue.qsize()}, backend={active}, "
        f"direction_len={len(direction)}, had_original={bool(original_prompt)})"
    )

    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        message = getattr(update, "effective_message", None) or getattr(update, "message", None)
        chat_id = getattr(getattr(message, "chat", None), "id", None)
    if chat_id is None:
        delivery = await _deliver_post_effect_reply(
            runtime,
            update,
            "Steer aborted: could not resolve chat id.",
            command_name=command_name,
        )
        return {
            "ok": False,
            "error_code": f"{command_name}_missing_chat_id",
            "error_message": "Could not resolve chat id.",
            "request_id": None,
            "reply_delivery": delivery,
            "transport_delivery_state": delivery["status"],
        }

    if not busy and not focus_mode:
        # Idle: plain new direction — no mid-task wrapper, no interrupt path.
        if not hasattr(runtime, "enqueue_request"):
            delivery = await _deliver_post_effect_reply(
                runtime,
                update,
                "Steer aborted: runtime has no enqueue_request path.",
                command_name=command_name,
            )
            return {
                "ok": False,
                "error_code": "steer_enqueue_unavailable",
                "error_message": "Runtime has no enqueue_request path.",
                "request_id": None,
                "reply_delivery": delivery,
                "transport_delivery_state": delivery["status"],
            }
        request_id = await _enqueue_command_request(
            runtime,
            update,
            direction,
            "text",
            direction[:80],
            media_items=media_items or None,
            **enqueue_key_options,
        )
        request_id_str = str(request_id or "").strip() or None
        if not request_id_str:
            delivery = await _deliver_post_effect_reply(
                runtime,
                update,
                "⚠️ Steer failed: agent was idle and your request could not be queued.",
                command_name=command_name,
            )
            return {
                "ok": False,
                "error_code": "steer_enqueue_failed",
                "error_message": "Agent was idle and the new request could not be queued.",
                "request_id": None,
                "reply_delivery": delivery,
                "transport_delivery_state": delivery["status"],
            }
        delivery = await _deliver_post_effect_reply(
            runtime,
            update,
            f"🧭 Agent was idle — queued your text as a new request"
            f" ({request_id_str}) (no steer wrapper).",
            command_name=command_name,
        )
        return {
            "ok": True,
            "request_id": request_id_str,
            "reply_delivery": delivery,
            "transport_delivery_state": delivery["status"],
        }

    if not busy:
        if not original_prompt:
            await _reply(
                runtime,
                update,
                "🎯 Agent is already idle and no recent task was found. Nothing was queued.",
            )
            return
        if not hasattr(runtime, "enqueue_request"):
            delivery = await _deliver_post_effect_reply(
                runtime,
                update,
                "Focus aborted: runtime has no enqueue_request path.",
                command_name=command_name,
            )
            return {
                "ok": False,
                "error_code": "focus_enqueue_unavailable",
                "error_message": "Runtime has no enqueue_request path.",
                "request_id": None,
                "reply_delivery": delivery,
                "transport_delivery_state": delivery["status"],
            }
        request_id = await _enqueue_command_request(
            runtime,
            update,
            build_focus_prompt(original_prompt=original_prompt, backend=active),
            "focus",
            "Focus: narrow the most recent task to user intent",
        )
        request_id_str = str(request_id or "").strip() or None
        if not request_id_str:
            delivery = await _deliver_post_effect_reply(
                runtime,
                update,
                "⚠️ Focus failed: agent was idle and a continuation could not be queued.",
                command_name=command_name,
            )
            return {
                "ok": False,
                "error_code": "focus_enqueue_failed",
                "error_message": "Agent was idle and the focus continuation could not be queued.",
                "request_id": None,
                "reply_delivery": delivery,
                "transport_delivery_state": delivery["status"],
            }
        delivery = await _deliver_post_effect_reply(
            runtime,
            update,
            "🎯 Focus applied to the most recent task.\n"
            "Queued a one-off continuation that must keep working on the original outcome "
            "within its requested scope"
            f" ({request_id_str}).",
            command_name=command_name,
        )
        return {
            "ok": True,
            "request_id": request_id_str,
            "reply_delivery": delivery,
            "transport_delivery_state": delivery["status"],
        }

    native_evidence = None
    if not focus_mode and not media_items:
        # Native turn/steer only carries text; attachments need the interrupt
        # path so they can be admitted into the new turn.
        native_evidence = await _native_steer_active(
            runtime,
            direction,
            request_id=active_request_id,
        )
    if native_evidence is not None:
        dropped = await _clear_request_queue(
            runtime, session_id=command_session_id
        )
        delayed_preserved = await runtime_pending.delayed_count(
            runtime, session_id=command_session_id
        )
        if active_request_id:
            context.derived_request_id = active_request_id
        continuation = {
            **native_evidence,
            "old_run_id": active_run_id or None,
            "continuing_run_id": active_run_id or None,
            "relationship": "continued_in_place",
        }
        steer_receipt = {
            "type": "hashi.steer-receipt",
            "version": 2,
            "status": "accepted",
            "old_run": {
                "request_id": active_request_id or None,
                "run_id": active_run_id or None,
                "terminal": None,
                "state": "in_progress",
            },
            "new_run": {
                "request_id": active_request_id or None,
                "run_id": active_run_id or None,
                "parent_run_id": None,
                "continues_run_id": active_run_id or None,
                "relationship": "continued_in_place",
                "created": False,
            },
            "continuation": continuation,
        }
        delivery = await _deliver_post_effect_reply(
            runtime,
            update,
            "🧭 Steered in place.\n"
            f"Codex accepted native turn/steer; cleared {dropped} queued message(s).\n"
            + (
                f"Preserved {delayed_preserved} delayed message(s); use /recall to cancel them.\n"
                if delayed_preserved
                else ""
            )
            + "The active provider Turn and HASHI Run continued without interruption.\n"
            + f"Old Run: {active_run_id or 'unavailable'}\n"
            + f"New Run: {active_run_id or 'unavailable'} (same Run, continued in place)\n"
            + "Continuation evidence: "
            + f"{continuation.get('evidence_ref') or 'unavailable'}.",
            command_name=command_name,
        )
        steer_receipt["reply_delivery"] = delivery
        steer_receipt["transport_delivery_state"] = delivery["status"]
        return steer_receipt

    # Mark before kill so exit -9 / SIGKILL is not reported as ❌ Backend error.
    interrupt_reason = "user_focus" if focus_mode else "user_steer"
    mark_user_interrupt(runtime, interrupt_reason, request_meta=active_meta)
    await _interrupt_active_backend(
        runtime,
        reason="STEERED" if not focus_mode else "FOCUSED",
    )
    await _notify_interrupted(
        runtime,
        reason=interrupt_reason,
        error=f"/{command_name} received while right brain was running",
        summary=(
            "Focus: narrow current task to user intent"
            if focus_mode
            else f"Steer: {direction[:120]}"
        ),
        request_meta=active_meta,
    )
    continuation_evidence = await _steer_continuation_evidence(
        runtime, active_request_id
    )
    dropped = await _clear_request_queue(
        runtime, session_id=command_session_id
    )
    delayed_preserved = await runtime_pending.delayed_count(
        runtime, session_id=command_session_id
    )

    # Best-effort re-init so the steered turn can start on all backends.
    backend_manager = getattr(runtime, "backend_manager", None)
    if backend_manager is not None and hasattr(backend_manager, "initialize_active_backend"):
        try:
            await backend_manager.initialize_active_backend()
        except Exception as exc:
            runtime.logger.warning("Steer re-init of active backend failed: %s", exc)

    continuation_prompt = (
        build_focus_prompt(original_prompt=original_prompt, backend=active)
        if focus_mode
        else build_steer_prompt(
            direction=direction,
            original_prompt=original_prompt,
            backend=active,
        )
    )
    summary = (
        "Focus: narrow current task to user intent"
        if focus_mode
        else f"Steer: {direction[:80]}"
    )
    if not hasattr(runtime, "enqueue_request"):
        delivery = await _deliver_post_effect_reply(
            runtime,
            update,
            f"⚠️ {command_name.capitalize()} interrupted the active task, "
            "but runtime has no enqueue_request path to queue a continuation.",
            command_name=command_name,
        )
        return {
            "ok": False,
            "error_code": f"{command_name}_enqueue_unavailable",
            "error_message": "Active work was interrupted, but runtime has no enqueue_request path.",
            "type": (
                "hashi.focus-receipt" if focus_mode else "hashi.steer-receipt"
            ),
            "version": 2,
            "status": "failed",
            "interrupted": True,
            "old_run": {
                "request_id": active_request_id or None,
                "run_id": active_run_id or None,
                "terminal": "steered",
            },
            "new_run": {
                "request_id": None,
                "run_id": None,
                "parent_run_id": active_run_id or None,
                "continues_run_id": active_run_id or None,
                "relationship": "linked_successor",
                "created": False,
            },
            "reply_delivery": delivery,
            "transport_delivery_state": delivery["status"],
        }
    request_id = await _enqueue_command_request(
        runtime,
        update,
        continuation_prompt,
        "focus" if focus_mode else "steer",
        summary,
        continuation_parent_meta=active_meta,
        media_items=media_items or None,
        **enqueue_key_options,
        request_metadata_updates={
            **({"parent_run_id": active_run_id} if active_run_id else {}),
            "steer_parent_request_id": active_request_id,
            "steer_continuation_evidence": {
                **continuation_evidence,
                "old_run_id": active_run_id or None,
                "relationship": "linked_successor",
            },
        },
    )

    request_id_str = str(request_id or "").strip() or None
    if not request_id_str:
        error_code = (
            "focus_continuation_enqueue_failed"
            if focus_mode
            else "steer_continuation_enqueue_failed"
        )
        linked_continuation = {
            **continuation_evidence,
            "old_run_id": active_run_id or None,
            "new_run_id": None,
            "parent_run_id": active_run_id or None,
            "relationship": "linked_successor",
            "queued": False,
        }
        steer_receipt = {
            "ok": False,
            "error_code": error_code,
            "error_message": (
                f"Active work was interrupted, but the /{command_name} continuation could not be queued."
            ),
            "type": (
                "hashi.focus-receipt" if focus_mode else "hashi.steer-receipt"
            ),
            "version": 2,
            "status": "failed",
            "interrupted": True,
            "old_run": {
                "request_id": active_request_id or None,
                "run_id": active_run_id or None,
                "terminal": "steered",
            },
            "new_run": {
                "request_id": None,
                "run_id": None,
                "parent_run_id": active_run_id or None,
                "continues_run_id": active_run_id or None,
                "relationship": "linked_successor",
                "created": False,
            },
            "continuation": linked_continuation,
        }
        if focus_mode:
            delivery = await _deliver_post_effect_reply(
                runtime,
                update,
                "⚠️ Focus interrupted the active task, but could not queue a continuation.\n"
                f"Cleared {dropped} queued message(s).\n"
                + (
                    f"Preserved {delayed_preserved} delayed message(s); use /recall to cancel them.\n"
                    if delayed_preserved
                    else ""
                )
                + "Existing progress and workspace artefacts were kept; no continuation was queued.",
                command_name=command_name,
            )
        else:
            delivery = await _deliver_post_effect_reply(
                runtime,
                update,
                "⚠️ Steer interrupted active work, but could not queue the continuation.\n"
                f"Cleared {dropped} queued message(s).\n"
                + (
                    f"Preserved {delayed_preserved} delayed message(s); use /recall to cancel them.\n"
                    if delayed_preserved
                    else ""
                )
                + "Kept interim progress, thinking, and workspace artefacts.\n"
                + f"Old Run: {active_run_id or 'unavailable'}\n"
                + "New Run: not created (continuation enqueue failed).",
                command_name=command_name,
            )
        steer_receipt["reply_delivery"] = delivery
        steer_receipt["transport_delivery_state"] = delivery["status"]
        return steer_receipt

    context.derived_request_id = request_id_str
    new_run_id = _request_run_id(runtime, request_id_str)
    linked_continuation = {
        **continuation_evidence,
        "old_run_id": active_run_id or None,
        "new_run_id": new_run_id or None,
        "parent_run_id": active_run_id or None,
        "relationship": "linked_successor",
    }
    steer_receipt = {
        "ok": True,
        "type": (
            "hashi.focus-receipt" if focus_mode else "hashi.steer-receipt"
        ),
        "version": 2,
        "status": "accepted" if new_run_id else "outcome_unknown",
        "old_run": {
            "request_id": active_request_id or None,
            "run_id": active_run_id or None,
            "terminal": "steered",
        },
        "new_run": {
            "request_id": request_id_str,
            "run_id": new_run_id or None,
            "parent_run_id": active_run_id or None,
            "continues_run_id": active_run_id or None,
            "relationship": "linked_successor",
            "created": bool(new_run_id),
        },
        "continuation": linked_continuation,
    }

    if focus_mode:
        delivery = await _deliver_post_effect_reply(
            runtime,
            update,
            "🎯 Focus applied.\n"
            f"Re-focused the active task; cleared {dropped} queued message(s).\n"
            + (
                f"Preserved {delayed_preserved} delayed message(s); use /recall to cancel them.\n"
                if delayed_preserved
                else ""
            )
            + "Preserved existing progress and queued an immediate continuation restricted "
            "to the original user-requested scope. The task must continue until its "
            "requested outcome is complete or genuinely blocked"
            f" (request {request_id_str}).",
            command_name=command_name,
        )
    else:
        delivery = await _deliver_post_effect_reply(
            runtime,
            update,
            f"🧭 Steered.\n"
            f"Interrupted active work; cleared {dropped} queued message(s).\n"
            + (
                f"Preserved {delayed_preserved} delayed message(s); use /recall to cancel them.\n"
                if delayed_preserved
                else ""
            )
            + "Kept interim progress, thinking, and workspace artefacts.\n"
            + f"Old Run: {active_run_id or 'unavailable'}\n"
            + f"New Run: {new_run_id or 'unavailable'}\n"
            + "Continuation evidence: "
            + f"{linked_continuation.get('evidence_ref') or 'unavailable'}.",
            command_name=command_name,
        )
    steer_receipt["reply_delivery"] = delivery
    steer_receipt["transport_delivery_state"] = delivery["status"]
    return steer_receipt


@session_control
async def cmd_recall(runtime: Any, update: Any, context: Any) -> None:
    """Remove waiting requests without interrupting the active task."""
    if not _user_is_authorized(runtime, update):
        return

    args = [str(arg).strip() for arg in (getattr(context, "args", None) or []) if str(arg).strip()]
    count: int | None = None
    if args:
        if len(args) != 1 or not re.fullmatch(r"[1-9]\d*", args[0]):
            await _reply(
                runtime,
                update,
                "Usage: /recall [count]\n"
                "/recall — remove every waiting request\n"
                "/recall 1 — remove the newest waiting request\n"
                "/recall 2 — remove the newest two waiting requests\n\n"
                "The count must be a positive whole number. Nothing was recalled.",
            )
            return
        try:
            count = int(args[0])
        except ValueError:
            # Python limits extremely long decimal-to-int conversions. A syntactically
            # valid value beyond that limit necessarily exceeds any realizable queue,
            # so capping it to the current queue size preserves `/recall n` semantics.
            queue = getattr(runtime, "queue", None)
            delayed = await runtime_pending.delayed_count(runtime)
            count = max(1, (queue.qsize() if queue is not None else 0) + delayed)

    session_id = _command_session_id(runtime, update)
    removed = await runtime_pending.recall_pending(
        runtime, count, session_id=session_id
    )
    dropped = removed.total
    runtime.logger.warning(
        "Manual recall requested for agent %s "
        "(requested=%s, dropped=%s, ready=%s, delayed=%s, active_task_continues=%s)",
        runtime.name,
        count if count is not None else "all",
        dropped,
        removed.ready,
        removed.delayed,
        bool(getattr(runtime, "current_request_meta", None) or getattr(runtime, "is_generating", False)),
    )

    if dropped:
        scope = f"all {dropped}" if count is None else f"the newest {dropped}"
        breakdown = (
            f" ({removed.ready} ready, {removed.delayed} delayed)"
            if removed.delayed
            else ""
        )
        await _reply(
            runtime,
            update,
            f"↩️ Recalled {scope} queued request(s){breakdown}.\n"
            "The current active task was not interrupted and will continue.",
        )
        return

    await _reply(
        runtime,
        update,
        "↩️ No queued requests to recall.\n"
        "The current active task was not interrupted and will continue if one is running.",
    )


_RESEND_REPLAYABLE_PART_TYPES = frozenset({"attachment", "media", "audio"})
_RESEND_TELEGRAM_MAX_BYTES = 50_000_000


def _resend_attachment_parts(content: Any) -> list[dict[str, Any]]:
    """Return the attachment parts one persisted reply carried, in order."""

    parts: list[dict[str, Any]] = []
    for raw in content if isinstance(content, (list, tuple)) else ():
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("type") or "").strip().casefold()
        if kind not in _RESEND_REPLAYABLE_PART_TYPES:
            continue
        attachment_id = str(
            raw.get("attachment_id") or (raw.get("asset_id") if kind == "audio" else "") or ""
        ).strip()
        if attachment_id:
            parts.append({**raw, "attachment_id": attachment_id})
    return parts


def _resend_invocation(update: Any) -> str:
    """Return one stable identity for this command invocation.

    A transport redelivery of the same update keeps the identity (so the replay
    stays idempotent) while a second, deliberate ``/resend`` gets its own.
    """

    candidate = (
        getattr(update, "_hashi_frontend_invocation_id", None)
        or getattr(update, "update_id", None)
        or getattr(getattr(update, "effective_message", None), "message_id", None)
        or getattr(getattr(update, "callback_query", None), "id", None)
    )
    text = str(candidate or "").strip()
    return text or uuid4().hex


def _persisted_resend_reply(
    runtime: Any,
    session_id: str | None,
) -> dict[str, Any] | None:
    """Return the newest persisted Agent reply of this Session, if any."""

    store = getattr(runtime, "session_store", None)
    lookup = getattr(store, "latest_visible_assistant_replies", None)
    if not session_id or not callable(lookup):
        return None
    try:
        owner_id = runtime_session.owner_id(runtime)
        messages = lookup(session_id, owner_id=owner_id)
    except Exception:
        return None
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        if str(message.get("source") or "") == runtime_retry.RETRY_HANDOFF_SOURCE:
            continue
        if str(message.get("text") or "").strip():
            return message
        if _resend_attachment_parts(message.get("content")):
            return message
    return None


async def _replay_persisted_attachments(
    runtime: Any,
    update: Any,
    *,
    session_id: str,
    message: dict[str, Any],
    parts: list[dict[str, Any]],
    invocation: str,
) -> tuple[int, int]:
    """Re-publish the attachments of one stored reply on the same transport."""

    store = runtime_session.ensure_store(runtime)
    owner = runtime_session.owner_id(runtime)
    message_id = str(message.get("message_id") or "")
    surface = str(getattr(update, "_hashi_session_surface", None) or "telegram").strip().casefold()
    if surface == "telegram":
        limit = _RESEND_TELEGRAM_MAX_BYTES
    else:
        from orchestrator.session_store import MAX_SESSION_ATTACHMENT_BYTES

        limit = int(MAX_SESSION_ATTACHMENT_BYTES)
    missing = 0
    too_large = 0
    for index, part in enumerate(parts, start=1):
        try:
            canonical = await asyncio.to_thread(
                store.visible_message_attachment,
                session_id,
                owner_id=owner,
                message_id=message_id,
                attachment_id=str(part["attachment_id"]),
            )
        except Exception:
            missing += 1
            continue
        local_ref = str(canonical.get("local_ref") or "").strip()
        source_path = Path(local_ref) if local_ref else None
        if source_path is None or not source_path.is_file():
            missing += 1
            continue
        try:
            size = source_path.stat().st_size
        except OSError:
            missing += 1
            continue
        if limit and size > limit:
            too_large += 1
            continue
        try:
            payload = await asyncio.to_thread(source_path.read_bytes)
        except OSError:
            missing += 1
            continue
        media_type = str(
            canonical.get("mime_type") or canonical.get("media_type") or "application/octet-stream"
        )
        # Keep the name the user saw, not the opaque storage file name.
        filename = str(
            canonical.get("filename")
            or part.get("filename")
            or part.get("name")
            or source_path.name
            or "attachment"
        )
        semantic_role = str(canonical.get("semantic_role") or "").strip().casefold()
        if not media_type.casefold().startswith("audio/"):
            semantic_role = ""
        elif semantic_role not in {"audio_attachment", "voice_message"}:
            semantic_role = "audio_attachment"
        publication = runtime_session.publish_frontend_media_notification_for_update(
            runtime,
            update,
            filename=filename,
            media_type=media_type,
            payload=payload,
            sha256=hashlib.sha256(payload).hexdigest(),
            caption=str(canonical.get("caption") or "")[:1024] or filename,
            publication_id=f"resend:{message_id}:{index}:{invocation}",
            semantic_role=semantic_role,
            presentation_role=_resend_presentation_role(media_type),
        )
        await _dispatch_resend_attachment(
            runtime,
            update,
            store=store,
            publication=publication,
            session_id=session_id,
            owner=owner,
            surface=surface,
            job_key=f"resend:{message_id}:{index}:{invocation}",
        )
    return missing, too_large


async def _dispatch_resend_attachment(
    runtime: Any,
    update: Any,
    *,
    store: Any,
    publication: Any,
    session_id: str,
    owner: str,
    surface: str,
    job_key: str,
) -> None:
    """Deliver a re-published attachment to the chat that asked for it.

    Publishing commits the attachment and its delivery event; the origin chat is
    only reached when the connector claim is taken and dispatched, exactly as
    ``/getfile`` does.  Mirrors alone never prove the user received anything.
    """

    if surface != "telegram" or not isinstance(publication, dict):
        return
    if not getattr(runtime, "telegram_connected", False):
        return
    try:
        from orchestrator.frontend_connector_registry import endpoint_id_for
        from orchestrator.runtime_delivery import dispatch_claimed_telegram_event

        endpoint = endpoint_id_for(
            "telegram",
            ingress_transport="telegram",
            channel_key=str(publication.get("channel_key") or owner),
        )
        claims = store.claim_delivery_outbox(
            session_id=str(publication.get("session_id") or session_id),
            owner_id=str(publication.get("owner_id") or owner),
            worker_id=job_key,
            event_id=str(publication.get("delivery_event_id") or ""),
            connector_id="telegram",
            endpoint_id=endpoint,
            limit=1,
        )
        chat = getattr(update, "effective_chat", None)
        chat_id = getattr(chat, "id", None)
        for claim in claims or ():
            await dispatch_claimed_telegram_event(
                runtime,
                chat_id=int(chat_id),
                store=store,
                claim=claim,
                frontend_owner_id=str(publication.get("owner_id") or owner),
                request_id=job_key,
                purpose="explicit-media-notification",
                # The reply's words were already resent as their own message.
                # This claim carries only the attachment, so the event's
                # presentation text must not be posted a second time.
                include_text=False,
            )
    except Exception as exc:  # delivery failure must not mask the replay itself
        target_logger = getattr(runtime, "logger", None)
        warning = getattr(target_logger, "warning", None)
        if callable(warning):
            warning(
                "Resend attachment delivery failed for %s (%s)",
                getattr(runtime, "name", "unknown"),
                type(exc).__name__,
            )


def _resend_presentation_role(media_type: str) -> str:
    normalized = str(media_type or "").strip().casefold()
    if normalized.startswith("image/"):
        return "image"
    if normalized.startswith("video/"):
        return "video"
    if normalized.startswith("audio/"):
        return "audio"
    return "document"


@session_control
async def cmd_resend(runtime: Any, update: Any, context: Any) -> None:
    """Resend the last reply this Agent persisted in the current Session."""

    if not _user_is_authorized(runtime, update):
        return
    args = [str(arg).strip() for arg in (getattr(context, "args", None) or []) if str(arg).strip()]
    if args:
        await _reply(runtime, update, ui_language.tr("control.resend_usage"))
        return
    session_id = _command_session_id(runtime, update)
    store_backed = getattr(runtime, "session_store", None) is not None
    message = _persisted_resend_reply(runtime, session_id)
    if message is not None:
        invocation = _resend_invocation(update)
        text = str(message.get("text") or "")
        if text.strip():
            await runtime.send_long_message(
                chat_id=update.effective_chat.id,
                text=text,
                request_id=str(message.get("request_id") or "") or None,
                purpose="resend-output",
                # One command invocation is one delivery: a Telegram redelivery
                # of the same command must not send twice, and a second /resend
                # must not be deduplicated against the first.
                publication_key=(
                    f"resend:{invocation}:{message.get('message_id') or ''}"
                ),
            )
        parts = _resend_attachment_parts(message.get("content"))
        if parts:
            missing, too_large = await _replay_persisted_attachments(
                runtime,
                update,
                session_id=str(session_id),
                message=message,
                parts=parts,
                invocation=invocation,
            )
            if missing:
                await _reply(
                    runtime, update, ui_language.tr("control.resend_attachment_missing", count=missing)
                )
            if too_large:
                await _reply(
                    runtime, update, ui_language.tr("control.resend_attachment_too_large", count=too_large)
                )
        return
    if store_backed:
        # The Session record is authoritative.  A state file or an in-memory
        # copy cannot prove which context generation the text belonged to, so
        # it must never resurrect a reply from a context that /fresh closed.
        await _reply(runtime, update, ui_language.tr("control.resend_none"))
        return
    snapshot = runtime_retry.capture_resend_output(
        runtime,
        session_id=session_id,
    )
    if snapshot is None:
        await _reply(runtime, update, ui_language.tr("control.resend_none"))
        return
    await runtime.send_long_message(
        chat_id=update.effective_chat.id,
        text=snapshot.text,
        request_id=snapshot.request_id,
        purpose="resend-output",
    )


# HASHI-Fingerprint: hfp_48733e91cbc144f092f1a98ce5b0f137
