from __future__ import annotations

import asyncio
import copy
import hashlib as _hashlib
import html
import inspect
import json
import math
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from telegram.error import BadRequest, RetryAfter

from orchestrator import (
    runtime_cross_session,
    runtime_delivery_order,
    runtime_retry,
    runtime_session,
    terminal_console,
    telegram_delivery_failover,
    telegram_notifications,
    telegram_stream_policy,
    ui_language,
)
from orchestrator.command_ui import card_title
from orchestrator.canonical_audit import CanonicalAuditConfigurationError
from orchestrator.flexible_backend_registry import canonical_backend_engine
from orchestrator.frontend_delivery import telegram_mirror_allowed_for_run
from orchestrator.her_v2.v3_config import resolve_provider_option
from orchestrator.telegram_transport import telegram_configured
from orchestrator.memory_plus_mode import (
    extract_memory_plus_update_details,
    is_memory_plus_enabled,
)
from orchestrator.path_presentation import normalize_user_visible_paths
from orchestrator.runtime_common import (
    _md_to_html,
    _print_final_response,
    _safe_excerpt,
)

EMPTY_SUCCESS_TOOL_FAILURE_MESSAGE = (
    "I wasn't able to complete that — a tool I tried to use didn't return a result. "
    "Please check that all required API keys (e.g. brave_api_key for web search) are configured in secrets.json."
)
INTERACTIVE_FEEDBACK_CLEANUP_TIMEOUT_SECONDS = 5.0
CANONICAL_STREAM_BATCH_MAX_AGE_S = 0.2
CANONICAL_STREAM_BATCH_MAX_CHARS = 8 * 1024

SESSION_SCOPE_PERSISTENT = "persistent"
SESSION_SCOPE_ISOLATED = "isolated_per_run"
SESSION_SCOPE_ISOLATED_RESUME = "isolated_resume"


def response_has_deliverable_content(response: Any) -> bool:
    """Return whether a successful response has user-deliverable content.

    Provider-level declarations may reject delivery, but a positive declaration
    cannot make an internal Memory Plus control envelope user-visible. Text is
    therefore classified only after the control block is removed.
    """
    declared = getattr(response, "has_deliverable_content", None)
    if declared is False:
        return False

    response_text = str(getattr(response, "text", "") or "")
    if response_text.strip():
        extracted = extract_memory_plus_update_details(response_text)
        if extracted.visible_text.strip():
            return True

    from orchestrator.native_audio_delivery import audio_parts

    if audio_parts(getattr(response, "content", ())):
        return True

    # Preserve provider-neutral typed content declarations when there was no
    # raw text to classify. With raw text present, only visible text or typed
    # audio above can make the response deliverable.
    return declared is True and not response_text.strip()


def observe_terminal_response(runtime, item, response) -> None:
    """Capture content-free response metrics before terminal completion."""

    runtime_name = getattr(runtime, "name", None)
    if not runtime_name:
        return
    terminal_console.observe_response(runtime_name, item.request_id, response)
    if getattr(response, "usage", None) is not None:
        return
    response_text = str(getattr(response, "text", "") or "")
    terminal_console.observe_estimated_usage(
        runtime_name,
        item.request_id,
        input_tokens=None,
        output_tokens=(len(response_text) + 3) // 4,
        thinking_tokens=None,
    )


def _canonical_record(
    runtime,
    event_type: str,
    payload: Any,
    *,
    request_id: str = "",
    provenance: dict[str, Any] | None = None,
) -> None:
    store = getattr(runtime, "canonical_audit_buffer", None) or getattr(
        runtime, "canonical_audit", None
    )
    if store is None:
        return
    try:
        store.record(
            event_type,
            payload,
            request_id=request_id,
            provenance=provenance,
        )
    except Exception as exc:
        runtime.error_logger.error(
            "Canonical audit write failed for %s/%s: %s",
            request_id or "<none>",
            event_type,
            exc,
        )
        raise


class _CanonicalStreamAuditBatch:
    """Losslessly group high-frequency provider stream evidence commits."""

    _HIGH_FREQUENCY_KINDS = frozenset(
        {"thinking", "text_delta", "provider_activity"}
    )

    def __init__(self, runtime: Any, request_id: str):
        self.runtime = runtime
        self.request_id = str(request_id)
        self.store = getattr(runtime, "canonical_audit", None)
        self._records: list[dict[str, Any]] = []
        self._pending_chars = 0
        self._started_monotonic: float | None = None
        self._flush_handle: asyncio.TimerHandle | None = None
        self._reasoning_chunks = 0
        self._reasoning_chars = 0
        self._reasoning_first_sequence: int | None = None
        self._reasoning_last_sequence: int | None = None
        self._reasoning_recorded_at = ""
        self._reasoning_source = ""
        self._reasoning_provider_provenance = ""
        self._stream_sequence = 0
        self._batch_sequence = 1
        self._failure: Exception | None = None

    def _require_healthy(self) -> None:
        if self._failure is None:
            return
        raise CanonicalAuditConfigurationError(
            f"canonical stream audit is unavailable for {self.request_id}: "
            f"{self._failure}"
        ) from self._failure

    def _schedule_deadline_flush(self) -> None:
        if self._flush_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _flush_on_deadline() -> None:
            self._flush_handle = None
            try:
                self.flush(reason="time_threshold")
            except Exception:
                # ``flush`` records the durable failure. The next stream event
                # or provider/stage boundary raises it into request control.
                return

        self._flush_handle = loop.call_later(
            CANONICAL_STREAM_BATCH_MAX_AGE_S,
            _flush_on_deadline,
        )

    def capture(self, event: Any, *, file_scope=None) -> None:
        if self.store is None:
            return
        # Workbench answer previews are deliberately ephemeral.  The final
        # response remains the sole authoritative audit/history record; a
        # partial preview must not be retained as provider evidence.
        from adapters.stream_events import KIND_ANSWER_PREVIEW

        if str(getattr(event, "kind", "") or "") == KIND_ANSWER_PREVIEW:
            return
        self._require_healthy()
        now_monotonic = time.monotonic()
        if self._started_monotonic is None:
            self._started_monotonic = now_monotonic
            self._schedule_deadline_flush()
        self._stream_sequence += 1
        stream_sequence = self._stream_sequence
        captured_at = datetime.now(timezone.utc).isoformat()
        kind = str(getattr(event, "kind", "") or "")
        origin = str(getattr(event, "origin", "") or "active_backend")
        provider_provenance = str(getattr(event, "provenance", "") or "")
        payload = (
            dict(vars(event))
            if hasattr(event, "__dict__")
            else {"repr": repr(event)}
        )
        payload["_canonical_capture"] = {
            "captured_at": captured_at,
            "stream_sequence": stream_sequence,
        }
        self._records.append(
            {
                "event_type": "provider_stream_event",
                "payload": payload,
                "request_id": self.request_id,
                "recorded_at": captured_at,
                "provenance": {
                    "source": origin,
                    "provider_provenance": provider_provenance,
                    **({"getfile_scope": file_scope} if file_scope is not None else {}),
                },
            }
        )
        raw_delta = str(getattr(event, "raw_delta", "") or "")
        summary = str(getattr(event, "summary", "") or "")
        detail = str(getattr(event, "detail", "") or "")
        self._pending_chars += len(raw_delta or summary) + len(detail)

        if kind == "thinking":
            seen = getattr(self.runtime, "_canonical_reasoning_seen", None)
            if not isinstance(seen, set):
                seen = set()
                self.runtime._canonical_reasoning_seen = seen
            seen.add(self.request_id)
            self._reasoning_chunks += 1
            self._reasoning_chars += len(raw_delta)
            if self._reasoning_first_sequence is None:
                self._reasoning_first_sequence = stream_sequence
                self._reasoning_source = origin
                self._reasoning_provider_provenance = provider_provenance
            self._reasoning_last_sequence = stream_sequence
            self._reasoning_recorded_at = captured_at

        age = now_monotonic - self._started_monotonic
        if kind not in self._HIGH_FREQUENCY_KINDS:
            self.flush(reason=f"event_boundary:{kind or 'unknown'}")
        elif self._pending_chars >= CANONICAL_STREAM_BATCH_MAX_CHARS:
            self.flush(reason="character_threshold")
        elif age >= CANONICAL_STREAM_BATCH_MAX_AGE_S:
            self.flush(reason="time_threshold")

    def flush(self, *, reason: str) -> int:
        self._require_healthy()
        if not self._records or self.store is None:
            return 0
        records = list(self._records)
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        batch_id = f"{self.request_id}:stream-batch:{self._batch_sequence}"
        reasoning_chunks = self._reasoning_chunks
        if reasoning_chunks:
            # Raw deltas already live losslessly in the stream records. One
            # semantic record references the batch instead of duplicating one
            # reasoning record (and its payload) for every provider token.
            records.append(
                {
                    "event_type": "provider_reasoning",
                    "payload": {
                        "availability": "available",
                        "stream_batch_ref": {
                            "audit_batch_id": batch_id,
                            "request_id": self.request_id,
                            "first_stream_sequence": self._reasoning_first_sequence,
                            "last_stream_sequence": self._reasoning_last_sequence,
                            "event_kind": "thinking",
                        },
                        "chunk_count": reasoning_chunks,
                        "raw_delta_char_count": self._reasoning_chars,
                    },
                    "request_id": self.request_id,
                    "recorded_at": self._reasoning_recorded_at,
                    "provenance": {
                        "source": self._reasoning_source,
                        "provider_provenance": (
                            self._reasoning_provider_provenance
                        ),
                        "fabricated": False,
                        "payload_reference": "provider_stream_event_batch",
                    },
                }
            )
        for index, record in enumerate(records, start=1):
            provenance = dict(record.get("provenance") or {})
            provenance.update(
                {
                    "audit_batch_id": batch_id,
                    "audit_batch_index": index,
                    "audit_batch_size": len(records),
                    "audit_batch_reason": str(reason),
                    "reasoning_chunk_count": reasoning_chunks,
                }
            )
            record["provenance"] = provenance
        try:
            recorder = getattr(self.store, "record_many", None)
            if callable(recorder):
                recorder(records)
            else:
                for record in records:
                    self.store.record(
                        record["event_type"],
                        record.get("payload"),
                        request_id=self.request_id,
                        provenance=record.get("provenance"),
                    )
        except Exception as exc:
            self._failure = exc
            self.runtime.error_logger.error(
                "Canonical stream audit batch failed for %s/%s: %s",
                self.request_id,
                batch_id,
                exc,
            )
            raise
        self._records = []
        self._pending_chars = 0
        self._started_monotonic = None
        self._reasoning_chunks = 0
        self._reasoning_chars = 0
        self._reasoning_first_sequence = None
        self._reasoning_last_sequence = None
        self._reasoning_recorded_at = ""
        self._reasoning_source = ""
        self._reasoning_provider_provenance = ""
        self._batch_sequence += 1
        return len(records)


def _flush_canonical_stream_callback(callback: Any, *, reason: str) -> int:
    flush = getattr(callback, "flush_canonical_audit", None)
    if not callable(flush):
        return 0
    return int(flush(reason=reason) or 0)


@dataclass
class _ProvisionalTelegramMessage:
    """Telegram state needed to resolve one provisional HER message."""

    message_id: Any
    rendered_text: str
    parse_mode: str | None = "HTML"
    reply_markup: Any | None = None


def _is_message_not_modified_error(exc: Exception) -> bool:
    """Recognise only Telegram's explicit idempotent no-change response."""

    return isinstance(exc, BadRequest) and (
        "message is not modified" in str(exc).casefold()
    )


def _her_event_suppression_reason(event) -> str:
    if str(getattr(event, "delivery_class", "") or "") != "internal":
        return ""
    detail = str(getattr(event, "detail", "") or "")
    for part in detail.split(";"):
        key, separator, value = part.strip().partition("=")
        if separator and key == "suppressed_reason":
            return value.strip()
    return ""


def queued_elapsed_s(item) -> float:
    """Return request age from a process-local clock when available."""

    queued_monotonic = getattr(item, "queued_monotonic", None)
    if queued_monotonic is not None:
        return max(0.0, time.monotonic() - float(queued_monotonic))
    return max(
        0.0,
        (datetime.now() - datetime.fromisoformat(item.created_at)).total_seconds(),
    )


def skill_usage_audit_fields(item: Any) -> dict[str, str]:
    """Return optional Skill attribution without emitting empty audit fields."""

    fields: dict[str, str] = {}
    skill_id = str(getattr(item, "skill_id", "") or "").strip()
    usage_event_id = str(
        getattr(item, "skill_usage_event_id", "") or ""
    ).strip()
    if skill_id:
        fields["skill_id"] = skill_id
    if usage_event_id:
        fields["skill_usage_event_id"] = usage_event_id
    return fields


def _append_her_message_audit(
    runtime,
    item,
    event,
    *,
    status: str,
    include_text: bool = False,
    reason: str = "",
    error_type: str = "",
) -> None:
    """Persist one low-volume HER user-message lineage audit record."""

    from adapters.stream_events import (
        DELIVERY_CONTROL,
        DELIVERY_USER_COMMENTARY,
        KIND_COMMENTARY,
    )

    delivery_class = str(getattr(event, "delivery_class", "") or "")
    suppression_reason = _her_event_suppression_reason(event)
    suppressed_commentary = getattr(event, "kind", None) == KIND_COMMENTARY and bool(
        suppression_reason
    )
    if delivery_class == DELIVERY_CONTROL and not bool(
        getattr(event, "required", False)
    ):
        return
    if (
        delivery_class not in {DELIVERY_CONTROL, DELIVERY_USER_COMMENTARY}
        and not suppressed_commentary
    ):
        return
    text = str(getattr(event, "summary", "") or "").strip()
    detail = str(getattr(event, "detail", "") or "").strip()
    if not text:
        return
    text_sha256 = _sha256_text(text)
    record = {
        "format": "her-message-audit-v1",
        "recorded_at": time.time(),
        "agent": str(getattr(runtime, "name", "") or ""),
        "request_id": str(getattr(item, "request_id", "") or ""),
        "event_id": str(getattr(event, "event_id", "") or ""),
        "kind": str(getattr(event, "kind", "") or ""),
        "delivery_class": delivery_class,
        "origin": str(getattr(event, "origin", "") or ""),
        "phase": str(getattr(event, "phase", "") or ""),
        "revision": getattr(event, "revision", None),
        "required": bool(getattr(event, "required", False)),
        "provenance": str(getattr(event, "provenance", "") or ""),
        "status": str(status or "unknown"),
        "text_sha256": text_sha256,
        **({"text": text} if include_text else {}),
        **({"detail": detail} if include_text and detail else {}),
        **({"reason": str(reason)} if reason else {}),
        **({"error_type": str(error_type)} if error_type else {}),
    }
    try:
        path = runtime.workspace_dir / "backend_state" / "her_message_audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as audit_log:
            audit_log.write(
                json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
            )
            audit_log.flush()
            os.fsync(audit_log.fileno())
        path.chmod(0o600)
    except Exception as exc:  # noqa: BLE001 - audit must not block presentation
        runtime.logger.warning(
            f"HER message audit write failed safely: request={record['request_id']} "
            f"event_id={record['event_id']} error_type={type(exc).__name__}"
        )


def _sha256_text(text: str) -> str:
    return "sha256:" + _hashlib.sha256(text.encode("utf-8")).hexdigest()


def request_meta_for(runtime, request_id: str) -> dict[str, Any]:
    registry = getattr(runtime, "_request_meta_by_id", None)
    if isinstance(registry, dict):
        meta = registry.get(str(request_id or ""))
        if isinstance(meta, dict):
            return dict(meta)
    current = getattr(runtime, "current_request_meta", None)
    if isinstance(current, dict) and str(current.get("request_id") or "") == str(request_id or ""):
        return dict(current)
    return {}


def _store_context_compaction_warnings(
    runtime,
    request_id: str,
    warnings: tuple[str, ...],
    *,
    field: str = "context_compaction_warnings",
) -> None:
    if not warnings:
        return
    warning_list = list(warnings)
    registry = getattr(runtime, "_request_meta_by_id", None)
    if isinstance(registry, dict):
        meta = registry.get(str(request_id or ""))
        if isinstance(meta, dict):
            meta[field] = warning_list
    current = getattr(runtime, "current_request_meta", None)
    if isinstance(current, dict) and str(current.get("request_id") or "") == str(
        request_id or ""
    ):
        current[field] = warning_list


def request_context_warning_fields(runtime, request_id: str) -> dict[str, Any]:
    meta = request_meta_for(runtime, request_id)
    result: dict[str, Any] = {}
    for warning_field in ("context_compaction_warnings", "wip_recovery_warnings"):
        warnings = meta.get(warning_field)
        if isinstance(warnings, list) and warnings:
            result[warning_field] = list(warnings)
    return result


def surface_context_compaction_warnings(
    runtime,
    item,
    warnings: tuple[str, ...],
    *,
    _metadata_field: str = "context_compaction_warnings",
    _log_label: str = "Context compaction warning",
    _audit_prefix: str = "capacity",
    _purpose: str = "context-compaction-warning",
    _origin: str = "hashi_context_compaction",
    _stream_summary: str = (
        "⚠️ Context compaction did not complete; the current model request is continuing."
    ),
) -> None:
    """Expose mandatory warnings without delaying or cancelling model work."""

    if not warnings:
        return

    def audit_presentation(
        event: str,
        warning: str,
        index: int,
        **payload: Any,
    ) -> None:
        try:
            from orchestrator.context_compaction import coordinator_for

            coordinator_for(runtime, request_ref=item.request_id).store.append_audit(
                event,
                compaction_id=(
                    "warning-"
                    + _sha256_text(
                        f"{item.request_id}:{index}:{warning}"
                    ).removeprefix("sha256:")[:24]
                ),
                payload={
                    "request_ref": item.request_id,
                    "warning_index": index,
                    "warning_sha256": _sha256_text(warning),
                    "will_continue": True,
                    **payload,
                },
            )
        except Exception as exc:  # warning audit must not gate model work
            runtime.logger.warning(
                "Context compaction warning presentation audit failed safely for %s: %s",
                item.request_id,
                type(exc).__name__,
            )

    _store_context_compaction_warnings(
        runtime,
        item.request_id,
        warnings,
        field=_metadata_field,
    )
    for index, warning in enumerate(warnings, start=1):
        runtime.logger.warning(
            "%s; continuing request=%s: %s",
            _log_label,
            item.request_id,
            _safe_excerpt(warning, 600),
        )
        audit_presentation(
            f"{_audit_prefix}_warning_scheduled",
            warning,
            index,
            telegram_requested=bool(
                getattr(item, "deliver_to_telegram", False)
            ),
            request_metadata_exposed=True,
        )

    activity_store = getattr(runtime, "request_activity", None)
    if activity_store is not None:
        try:
            from adapters.stream_events import (
                DELIVERY_CONTROL,
                KIND_PROGRESS,
                StreamEvent,
            )

            for index, warning in enumerate(warnings, start=1):
                activity_store.publish_stream(
                    item.request_id,
                    StreamEvent(
                        kind=KIND_PROGRESS,
                        summary=_stream_summary,
                        detail=_safe_excerpt(warning, 1200),
                        event_id=(
                            f"{_purpose}:{item.request_id}:{index}"
                        ),
                        delivery_class=DELIVERY_CONTROL,
                        origin=_origin,
                        phase="pre_model",
                        required=True,
                    ),
                )
        except Exception as exc:  # presentation telemetry must never stop work
            runtime.logger.warning(
                "Context compaction activity warning failed safely for %s: %s",
                item.request_id,
                type(exc).__name__,
            )

    if not bool(getattr(item, "deliver_to_telegram", False)):
        return

    async def deliver() -> None:
        for index, warning in enumerate(warnings, start=1):
            try:
                _elapsed, chunk_count = await runtime.send_long_message(
                    item.chat_id,
                    warning,
                    request_id=item.request_id,
                    purpose=_purpose,
                    parse_mode="HTML",
                )
                audit_presentation(
                    f"{_audit_prefix}_warning_delivery",
                    warning,
                    index,
                    channel="telegram",
                    delivered=bool(chunk_count > 0),
                    chunk_count=int(chunk_count),
                )
            except Exception as exc:  # warning delivery cannot gate model work
                runtime.error_logger.warning(
                    "Context compaction user warning delivery failed safely for %s: %s: %s",
                    item.request_id,
                    type(exc).__name__,
                    exc,
                )
                audit_presentation(
                    f"{_audit_prefix}_warning_delivery",
                    warning,
                    index,
                    channel="telegram",
                    delivered=False,
                    error_type=type(exc).__name__,
                )

    task = asyncio.create_task(
        deliver(),
        name=f"{_purpose}-{item.request_id}",
    )
    background_tasks = getattr(runtime, "_background_tasks", None)
    if isinstance(background_tasks, set):
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)


def surface_wip_recovery_warning(
    runtime,
    item,
    *,
    record_count: int,
    size_bytes: int,
    first_request_id: str = "",
) -> None:
    """Warn visibly when unfinished HER v2 recovery state precedes a turn."""

    locale = ui_language.preferred_locale(
        runtime,
        actor_id=getattr(item, "owner_id", None) or getattr(item, "chat_id", None),
    )
    lines = [
        card_title("⚠️", "Unfinished work", locale=locale),
        "",
        f"<b>{html.escape(ui_language.tr('wip.status_label', locale=locale))}</b> · "
        f"<code>{html.escape(ui_language.tr('wip.status_ready', locale=locale))}</code>",
        "",
        f"<b>{html.escape(ui_language.tr('wip.records', locale=locale))}</b> · "
        f"<code>{max(0, int(record_count)):,}</code>",
        f"<b>{html.escape(ui_language.tr('wip.saved_data', locale=locale))}</b> · "
        f"<code>{html.escape(ui_language.tr('wip.bytes_value', locale=locale, count=f'{max(0, int(size_bytes)):,}'))}</code>",
    ]
    if first_request_id:
        lines.append(
            f"<b>{html.escape(ui_language.tr('wip.first_request', locale=locale))}</b> · "
            f"<code>{html.escape(first_request_id)}</code>"
        )
    lines.extend(
        [
            "",
            html.escape(ui_language.tr("wip.explanation", locale=locale)),
            "",
            ui_language.tr("wip.action", locale=locale).replace(
                "/compact",
                "<code>/compact</code>",
            ),
        ]
    )
    warning = "\n".join(lines)
    surface_context_compaction_warnings(
        runtime,
        item,
        (warning,),
        _metadata_field="wip_recovery_warnings",
        _log_label="HER v2 WIP recovery warning",
        _audit_prefix="wip_recovery",
        _purpose="wip-recovery-warning",
        _origin="hashi_wip_recovery",
        _stream_summary="⚠️ " + ui_language.tr("wip.stream_summary", locale=locale),
    )


def _her_v2_delivery_metadata(response: Any) -> dict[str, Any]:
    metadata = getattr(response, "stream_metadata", None)
    if not isinstance(metadata, dict):
        return {}
    her_v2 = metadata.get("her_v2")
    if not isinstance(her_v2, dict):
        return {}
    delivery = her_v2.get("delivery")
    if not isinstance(delivery, dict) or not str(
        delivery.get("delivery_id") or ""
    ).strip():
        return {}
    return {
        **delivery,
        "final_already_delivered": bool(
            her_v2.get("final_already_delivered")
        ),
    }


def _her_v2_stage_timings_s(response: Any) -> dict[str, float]:
    """Read validated, optional stage wall times from HER v2 metadata."""

    metadata = getattr(response, "stream_metadata", None)
    her_v2 = metadata.get("her_v2") if isinstance(metadata, Mapping) else None
    raw_timings = (
        her_v2.get("stage_timings_s") if isinstance(her_v2, Mapping) else None
    )
    if not isinstance(raw_timings, Mapping):
        return {}
    timings: dict[str, float] = {}
    for raw_stage, raw_elapsed_s in raw_timings.items():
        try:
            elapsed_s = float(raw_elapsed_s)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(elapsed_s) or elapsed_s < 0:
            continue
        timings[str(raw_stage)] = elapsed_s
    return timings


async def record_her_v2_transport_receipt(
    runtime: Any,
    item: Any,
    response: Any,
    *,
    delivered: bool,
    disposition: str,
    chunk_count: int = 0,
    completion_path: str = "foreground",
    error_type: str = "",
) -> bool:
    """Write the ordinary HASHI transport result back to the HER v2 audit."""

    delivery = _her_v2_delivery_metadata(response)
    if not delivery:
        return False
    backend = getattr(getattr(runtime, "backend_manager", None), "current_backend", None)
    recorder = getattr(backend, "record_transport_delivery_receipt", None)
    if not callable(recorder):
        runtime.logger.warning(
            f"HER v2 transport receipt recorder unavailable: request={item.request_id} "
            f"delivery_id={delivery['delivery_id']}"
        )
        return False
    try:
        result = recorder(
            request_id=str(item.request_id),
            delivery_id=str(delivery["delivery_id"]),
            delivered=bool(delivered),
            disposition=str(disposition or "unknown"),
            transport="telegram",
            chunk_count=max(0, int(chunk_count or 0)),
            completion_path=str(completion_path or "foreground"),
            error_type=str(error_type or ""),
        )
        if inspect.isawaitable(result):
            result = await result
        return bool(result)
    except Exception as exc:  # delivery already happened; preserve and surface audit failure
        runtime.logger.warning(
            f"HER v2 transport receipt write failed: request={item.request_id} "
            f"delivery_id={delivery['delivery_id']} error_type={type(exc).__name__}"
        )
        return False


def _resolve_session_scope(item) -> str:
    explicit = str(getattr(item, "session_scope", None) or "").strip().lower()
    if explicit in {SESSION_SCOPE_ISOLATED, SESSION_SCOPE_ISOLATED_RESUME}:
        return explicit
    if runtime_session.is_agent_activity_request(item):
        return SESSION_SCOPE_ISOLATED
    scheduler_context = getattr(item, "scheduler_context", None)
    if isinstance(scheduler_context, Mapping):
        kind = str(scheduler_context.get("kind") or "").strip().lower()
        task_id = str(scheduler_context.get("task_id") or "").strip()
        trigger = str(scheduler_context.get("trigger") or "").strip().lower()
        if (
            kind in {"cron", "heartbeat", "nudge"}
            and task_id
            and trigger in {"scheduled", "manual", "recovery"}
        ):
            # A typed scheduler invocation is a standalone request.  Sharing
            # the ordinary chat timeline would let a preceding job masquerade
            # as context for the current authoritative task prompt.
            return SESSION_SCOPE_ISOLATED
    if explicit == SESSION_SCOPE_PERSISTENT:
        return explicit
    return SESSION_SCOPE_PERSISTENT


@dataclass(frozen=True)
class ProviderSessionIsolation:
    backend: Any | None = None
    original_session_id: str | None = None
    active: bool = False


def _begin_provider_session_isolation(
    runtime: Any,
    item: Any,
) -> ProviderSessionIsolation:
    """Start one independent Agent activity without resuming a provider thread."""

    request_meta = request_meta_for(runtime, item.request_id)
    if (
        str(request_meta.get("session_scope") or SESSION_SCOPE_PERSISTENT)
        != SESSION_SCOPE_ISOLATED
        or str(getattr(runtime.backend_manager, "agent_mode", "") or "").lower()
        != "fixed"
    ):
        return ProviderSessionIsolation()

    backend = getattr(runtime.backend_manager, "current_backend", None)
    supports_sessions = bool(
        getattr(getattr(backend, "capabilities", None), "supports_sessions", False)
    )
    if not supports_sessions:
        return ProviderSessionIsolation()
    if backend is None or not hasattr(backend, "_session_id"):
        raise RuntimeError(
            "Fixed session backend cannot isolate scheduled work because its "
            "provider session binding is unavailable."
        )

    original_session_id = getattr(backend, "_session_id", None)
    prepared_session_id = getattr(item, "_isolated_provider_session_id", None)
    backend._session_id = prepared_session_id
    runtime.logger.info(
        "Provider session isolated for Agent activity %s via %s "
        "(prepared_session_present=%s, original_session_present=%s)",
        item.request_id,
        runtime.config.active_backend,
        bool(prepared_session_id),
        bool(original_session_id),
    )
    return ProviderSessionIsolation(
        backend=backend,
        original_session_id=original_session_id,
        active=True,
    )


def _restore_provider_session_isolation(
    runtime: Any,
    item: Any,
    isolation: ProviderSessionIsolation,
) -> None:
    """Discard an isolated run thread and restore the owning provider thread."""

    if not isolation.active or isolation.backend is None:
        return
    isolated_session_id = getattr(isolation.backend, "_session_id", None)
    isolation.backend._session_id = isolation.original_session_id
    runtime.logger.info(
        "Provider session restored after Agent activity %s via %s "
        "(isolated_session_created=%s, original_session_present=%s)",
        item.request_id,
        runtime.config.active_backend,
        bool(isolated_session_id),
        bool(isolation.original_session_id),
    )


@dataclass(frozen=True)
class QueueItemStart:
    is_bridge_request: bool
    queued_at: datetime
    queued_monotonic: float
    queue_wait_s: float


@dataclass(frozen=True)
class TurnPrompt:
    effective_prompt: str
    final_prompt: str
    extra_sections: list[tuple]
    incremental: bool
    prompt_audit: dict[str, Any]
    context_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class BackendGeneration:
    response: Any | None
    detached: bool
    backend_started_monotonic: float
    detach_after_s: float
    generation_task: asyncio.Task | None = None


@dataclass(frozen=True)
class SuccessfulResponse:
    display_text: str
    visible_text: str
    cancelled: bool = False


@dataclass
class StreamedAnswerState:
    request_id: str
    chat_id: int
    placeholder: Any | None
    buffer: list[str]
    started_at: datetime
    delta_count: int = 0
    char_count: int = 0
    edit_count: int = 0
    failed: bool = False
    failure_reason: str = ""
    final_promoted: bool = False

    @property
    def has_text(self) -> bool:
        return self.delta_count > 0 and bool("".join(self.buffer))


@dataclass
class VerboseDisplayState:
    """Mutable Telegram message ownership for a rolling verbose display."""

    current_message: Any
    message_ids: list[int]
    rollover_count: int = 0
    deleted_message_ids: set[int] = field(default_factory=set)
    ever_activated: bool = False


@dataclass(frozen=True)
class StreamFinalization:
    streamed: bool
    final_delivered: bool
    continuation_chunks_sent: int = 0
    fallback_required: bool = False
    error: str = ""


@dataclass(frozen=True)
class InteractiveFeedback:
    stop_typing: asyncio.Event | None
    typing_task: asyncio.Task | None
    escalation_task: asyncio.Task | None
    answer_preview_task: asyncio.Task | None
    answer_stream_state: StreamedAnswerState | None
    placeholder: Any | None
    stream_callback: Any | None
    think_flush_task: asyncio.Task | None
    on_stream_event: Any | None
    her_message_router: Any | None
    verbose_display_state: VerboseDisplayState | None = None
    preference_event: asyncio.Event | None = None


def _display_preference_events(runtime) -> set[asyncio.Event]:
    events = getattr(runtime, "_display_preference_events", None)
    if not isinstance(events, set):
        events = set()
        runtime._display_preference_events = events
    return events


def notify_display_preference_change(runtime) -> None:
    """Wake every in-flight presentation session for this Agent."""

    for event in tuple(_display_preference_events(runtime)):
        event.set()


def release_display_preference_event(
    runtime,
    event: asyncio.Event | None,
) -> None:
    if event is None:
        return
    _display_preference_events(runtime).discard(event)
    event.set()


def turn_admission_refusal(runtime) -> str | None:
    """Why a dispatched control policy refuses to start this turn.

    The usage window and the local/cloud model switches are decided where the
    work would begin, so every enqueue path -- user turn, Remote, bridge,
    scheduler -- meets the same rule and an already configured backend cannot
    keep running after its locality was switched off.
    """

    from orchestrator import supervision_control

    global_config = getattr(runtime, "global_config", None)
    if global_config is None:
        return None
    policy = supervision_control.load_policy(global_config)
    if not policy.active:
        return None
    engine, provider = supervision_control.active_engines(runtime)
    denial = supervision_control.turn_denial(policy, engine, provider)
    if denial is None:
        return None
    capability, reason = denial
    if reason == supervision_control.WINDOW_REASON:
        return (
            "the administrator's usage window is closed on this instance "
            f"({reason}); new work starts inside the window"
        )
    return (
        f"the administrator's control policy locks {capability} on this instance "
        f"({reason})"
    )


def begin_queue_item(runtime, item) -> QueueItemStart:
    runtime_session.apply_item_workzone(runtime, item)
    runtime_session.activate_backend_binding(runtime, item)
    runtime_session.mark_running(runtime, item)
    if not item.silent:
        runtime.last_prompt = item
        runtime_retry.remember_retryable_prompt(runtime, item)
    is_bridge_request = item.source.startswith("bridge:") or item.source.startswith("bridge-transfer:")
    queued_at = datetime.fromisoformat(item.created_at)
    now_monotonic = time.monotonic()
    queued_monotonic = float(
        getattr(item, "queued_monotonic", now_monotonic) or now_monotonic
    )
    queue_wait_s = max(0.0, now_monotonic - queued_monotonic)
    runtime.logger.info(
        f"Processing {item.request_id} via {runtime.config.active_backend} "
        f"(source={item.source}, silent={item.silent}, prompt_len={len(item.prompt)}, "
        f"queue_wait_s={queue_wait_s:.2f})"
    )
    request_meta = {
        "request_id": item.request_id,
        "chat_id": item.chat_id,
        "prompt": item.prompt,
        "source": item.source,
        "summary": item.summary,
        "started_at": datetime.now().isoformat(),
        "request_mode": str(
            getattr(item, "request_mode", "text") or "text"
        ),
        # Habit Meditation finishes asynchronously. Capture presentation
        # eligibility now so a later /verbose toggle cannot rewrite the
        # notification policy for this already-started task.
        "verbose_at_start": bool(getattr(runtime, "_verbose", False)),
        "meter_at_start": bool(getattr(runtime, "_meter", False)),
        "herv2_at_start": bool(getattr(runtime, "_herv2", False)),
        "ui_locale_at_start": ui_language.preferred_locale(
            runtime,
            actor_id=getattr(item, "owner_id", None) or getattr(item, "chat_id", None),
        ),
        "silent": bool(item.silent),
        "deliver_to_telegram": bool(item.deliver_to_telegram),
        "hashi_session_id": getattr(item, "session_id", None),
        "hashi_run_id": getattr(item, "run_id", None),
        "hashi_fencing_token": getattr(item, "fencing_token", None),
        "hashi_message_id": getattr(item, "message_id", None),
        "context_generation": int(getattr(item, "context_generation", 1) or 1),
        "owner_id": getattr(item, "owner_id", None),
        "session_surface": getattr(item, "session_surface", None),
        "session_channel_key": getattr(item, "session_channel_key", None),
        "session_workspace": str(
            (getattr(item, "request_metadata", None) or {}).get("session_workspace")
            or ""
        ),
        "agent_stop_epoch": int(
            (getattr(item, "request_metadata", None) or {}).get(
                "agent_stop_epoch", 0
            )
            or 0
        ),
        "habit_learning_eligible": bool(
            getattr(item, "habit_learning_eligible", True)
        ),
        **skill_usage_audit_fields(item),
        "session_scope": _resolve_session_scope(item),
    }
    scheduler_context = getattr(item, "scheduler_context", None)
    if isinstance(scheduler_context, dict) and scheduler_context:
        request_meta["scheduler_context"] = dict(scheduler_context)
    request_metadata = getattr(item, "request_metadata", None)
    if isinstance(request_metadata, dict) and request_metadata:
        request_meta["request_metadata"] = copy.deepcopy(request_metadata)
    request_content = getattr(item, "request_content", None)
    if isinstance(request_content, dict) and request_content:
        request_meta["request_content"] = copy.deepcopy(request_content)
    manifest = getattr(item, "attachment_manifest", ())
    if manifest:
        request_meta["attachment_manifest"] = [
            copy.deepcopy(entry) for entry in manifest
        ]
    runtime.current_request_meta = request_meta
    _canonical_record(
        runtime,
        "request_received",
        request_meta,
        request_id=item.request_id,
        provenance={"source": item.source, "queue": "flex_runtime"},
    )
    registry = getattr(runtime, "_request_meta_by_id", None)
    if not isinstance(registry, dict):
        registry = {}
        runtime._request_meta_by_id = registry
    registry[item.request_id] = request_meta
    runtime._mark_activity()
    activity_store = getattr(runtime, "request_activity", None)
    if activity_store is not None:
        activity_store.mark_running(item.request_id)
    terminal_console.start_request(
        runtime.name,
        item.request_id,
        source=item.source,
        backend=runtime.config.active_backend,
    )
    runtime._log_maintenance(
        item,
        "processing",
        engine=runtime.config.active_backend,
        silent=item.silent,
        prompt_len=len(item.prompt),
        queue_wait_s=f"{queue_wait_s:.2f}",
    )
    runtime.is_generating = True
    return QueueItemStart(
        is_bridge_request=is_bridge_request,
        queued_at=queued_at,
        queued_monotonic=queued_monotonic,
        queue_wait_s=queue_wait_s,
    )


def _is_shadow_backend(runtime) -> bool:
    """Return True when the active backend is the zero-LLM shadow message relay."""
    cfg = getattr(runtime, "config", None)
    return str(getattr(cfg, "active_backend", "") or "").strip().lower() == "shadow"


async def build_turn_prompt(runtime, item, *, is_bridge_request: bool) -> TurnPrompt:
    if _is_shadow_backend(runtime):
        raw_prompt = str(item.prompt or "")
        return TurnPrompt(
            effective_prompt=raw_prompt,
            final_prompt=raw_prompt,
            extra_sections=[],
            incremental=False,
            prompt_audit={"shadow_raw_relay": True},
            context_warnings=(),
        )
    effective_prompt = runtime._consume_session_primer(item)
    backend = runtime.backend_manager.current_backend
    request_meta = request_meta_for(runtime, item.request_id)
    supports_sessions = bool(
        getattr(getattr(backend, "capabilities", None), "supports_sessions", False)
    )
    provider_session_id = getattr(backend, "_session_id", None)
    session_scope = str(request_meta.get("session_scope") or SESSION_SCOPE_PERSISTENT)
    isolated_activity_run = session_scope == SESSION_SCOPE_ISOLATED
    incremental = (
        supports_sessions
        and provider_session_id is not None
        and runtime.backend_manager.agent_mode == "fixed"
        and session_scope == SESSION_SCOPE_PERSISTENT
    )
    if incremental and runtime.config.active_backend == "her-v2":
        can_resume = getattr(backend, "can_resume_fixed_session", None)
        incremental = bool(callable(can_resume) and can_resume())
    continuity_enabled = (
        is_memory_plus_enabled(runtime.workspace_dir)
        and not isolated_activity_run
    )
    session_scoped = bool(str(getattr(item, "session_id", "") or ""))
    session_workspace = runtime_session.item_session_workspace(runtime, item)
    activity_origin_history = (
        runtime_session.agent_activity_origin_exchanges(
            runtime,
            item,
            limit=int(
                getattr(runtime.context_assembler, "MAX_RECENT_EXCHANGES", 8)
            ),
        )
        if isolated_activity_run and runtime_session.is_agent_activity_request(item)
        else []
    )
    # Fixed incremental prompts use the Engine's durable history and explicit
    # Phone deltas.  The PCM assembler does not inject recent_exchanges here.
    session_history = (
        activity_origin_history
        if isolated_activity_run
        else None
        if incremental
        else runtime_session.recent_exchanges(
            runtime,
            item,
            limit=int(
                getattr(runtime.context_assembler, "MAX_RECENT_EXCHANGES", 8)
            ),
        )
    )
    from orchestrator.message_context import (
        MESSAGE_CONTEXT_METADATA_KEY,
        pcm_message_context_section,
    )

    item_metadata = getattr(item, "request_metadata", None)
    message_context = (
        item_metadata.get(MESSAGE_CONTEXT_METADATA_KEY)
        if isinstance(item_metadata, dict)
        else None
    )
    from orchestrator.phone_context_handoff import prepare_turn as prepare_phone_context
    phone_sections, phone_audit = (
        ([], {}) if isolated_activity_run else prepare_phone_context(runtime, item, incremental=incremental)
    )
    # A Phone action carries a frozen transcript for its own call and cutoff.
    # Remove only that call's ordinary history projection. Earlier calls remain
    # normal Session history, and ordinary Phone turns need no special filtering.
    excluded_phone_prefix = str(
        phone_audit.get("exclude_history_exchange_prefix") or ""
    )
    if excluded_phone_prefix and session_history is not None:
        session_history = [
            row
            for row in session_history
            if not str(row.get("exchange_id") or "").startswith(
                excluded_phone_prefix
            )
        ]
    # This is a mandatory PAO -> PCM projection, not an optional observer.
    # Supplying the same fixed key on every Turn makes HER fixed-session
    # transport issue an upsert whenever the source or authorization changes,
    # including an explicit ``unknown``/``none`` reset.
    extra_sections = [pcm_message_context_section(message_context), *phone_sections]
    if incremental and not isolated_activity_run:
        # Fixed incremental prompts keep the provider's own transcript, so an
        # archived HChat receipt has no recent_exchanges projection to ride on.
        pending_replies = runtime_session.pending_hchat_replies(runtime, item, limit=8)
        if pending_replies:
            lines: list[str] = []
            for archived in pending_replies:
                context = archived.get("message_context")
                context = context if isinstance(context, Mapping) else {}
                peer = str(context.get("hchat_from_agent") or "").strip()
                peer_instance = str(context.get("hchat_from_instance") or "").strip()
                who = (
                    f"{peer}@{peer_instance}"
                    if peer and peer_instance
                    else peer or "the peer"
                )
                lines.append(
                    f"HCHAT REPLY FROM {who} (archived "
                    f"{archived.get('created_at') or 'unknown-time'}): "
                    f"{archived.get('text') or ''}"
                )
            extra_sections.append(
                (
                    "HCHAT REPLIES ARCHIVED SINCE THE LAST TURN",
                    "\n\n".join(lines),
                    {"key": "pending_hchat_replies"},
                )
            )
    extra_sections += runtime._workzone_prompt_section()
    pre_turn_builder = runtime._build_pre_turn_context_sections
    pre_turn_kwargs = {"is_bridge_request": is_bridge_request}
    if "metadata" in inspect.signature(pre_turn_builder).parameters:
        pre_turn_kwargs["metadata"] = {
            "incremental": incremental,
            "continuity_enabled": continuity_enabled,
            "supports_sessions": supports_sessions,
            "session_id": getattr(item, "session_id", None) or "",
            "backend_session_id": provider_session_id or "",
            "context_generation": int(getattr(item, "context_generation", 1) or 1),
            "session_workspace": str(session_workspace),
            "engine": runtime.config.active_backend,
        }
    if not isolated_activity_run:
        extra_sections += await pre_turn_builder(
            item, effective_prompt, **pre_turn_kwargs
        )
    base_extra_sections = list(extra_sections)
    context_profile = None
    if continuity_enabled:
        context_profile = "memory_plus_session" if supports_sessions and runtime.backend_manager.agent_mode == "fixed" else "memory_plus_stateless"
    prompt_builder = runtime.context_assembler.build_prompt_payload
    prompt_kwargs = {
        "extra_sections": extra_sections,
        "inject_memory": (
            not item.skip_memory_injection and not isolated_activity_run
        ),
        "incremental": incremental,
    }
    if "context_profile" in inspect.signature(prompt_builder).parameters:
        prompt_kwargs["context_profile"] = context_profile
    if (
        session_history is not None
        and "recent_exchanges" in inspect.signature(prompt_builder).parameters
    ):
        prompt_kwargs["recent_exchanges"] = session_history
    if (
        activity_origin_history
        and "explicit_history_context"
        in inspect.signature(prompt_builder).parameters
    ):
        prompt_kwargs["explicit_history_context"] = True
    if "prompt_budget_tokens" in inspect.signature(prompt_builder).parameters:
        backend_extra = getattr(getattr(backend, "config", None), "extra", None)
        if isinstance(backend_extra, dict):
            configured_budget = backend_extra.get("pcm_prompt_token_budget")
            if configured_budget is not None:
                prompt_kwargs["prompt_budget_tokens"] = configured_budget

    # Resolve the PCM projection profile from the actual inference target so
    # HERV3 model/provider switching and explicit per-Provider configuration
    # both take effect without a separate configuration subsystem.
    from orchestrator.pcm_profile import PCM_PROFILE_LOCAL, resolve_pcm_profile

    profile_backend_extra = getattr(getattr(backend, "config", None), "extra", None)
    her_v3_target_engine = None
    her_v3_target_model = None
    her_v3_provider_extra = None
    if runtime.config.active_backend == "her-v2":
        try:
            target = runtime.backend_manager.get_her_v3_target()
            her_v3_target_engine = str(getattr(target, "provider", None) or "")
            her_v3_target_model = str(getattr(target, "model", None) or "")
            option = resolve_provider_option(
                runtime.backend_manager,
                target,
            )
            if isinstance(option, Mapping) and option.get("pcm_profile") not in (
                None,
                "",
            ):
                her_v3_provider_extra = {"pcm_profile": option.get("pcm_profile")}
        except Exception as exc:
            # Never fail a request over profile resolution; surface the silent
            # fallback so a "should be local" HERV3 route is observable.
            import logging as _logging

            _logging.getLogger("BridgeU.PCMProfile").warning(
                "pcm_profile: HERV3 inference target unavailable, falling back "
                "to cloud projection: %s",
                type(exc).__name__,
            )
            her_v3_target_engine = None
            her_v3_target_model = None
    pcm_profile = resolve_pcm_profile(
        runtime.config.active_backend,
        backend_extra=profile_backend_extra,
        provider_extra=her_v3_provider_extra,
        her_v3_target_engine=her_v3_target_engine,
    )
    prompt_kwargs["pcm_profile"] = pcm_profile
    if (
        runtime.config.active_backend == "her-v2"
        and her_v3_target_engine
        and her_v3_target_model
        and "retrieval_capable" in inspect.signature(prompt_builder).parameters
    ):
        # HERV3 advertises the outer HASHI tool catalogue even when the
        # selected model's model_tool_support configuration disables tools for
        # that model. Read the same Provider/model configuration the provider
        # consumes so neither projection profile claims native function
        # schemas the Provider will not send: a chat-only model keeps the full
        # text catalogue and inline [memory]/HCC instead.
        try:
            row = runtime.backend_manager._select_backend_cfg(
                her_v3_target_engine,
                target_model=her_v3_target_model,
            )
            support = None
            if isinstance(row, Mapping):
                # Backend rows keep model_tool_support at the top level; the
                # Provider sees it after _build_adapter_config merges the row
                # into backend.config.extra. Accept a nested extra mapping as
                # well for configurations that store it there.
                support = row.get("model_tool_support")
                if support is None:
                    row_extra = row.get("extra")
                    if isinstance(row_extra, Mapping):
                        support = row_extra.get("model_tool_support")
            if (
                isinstance(support, Mapping)
                and support.get(her_v3_target_model) is False
            ):
                prompt_kwargs["retrieval_capable"] = False
        except Exception:
            pass
    if (
        pcm_profile == PCM_PROFILE_LOCAL
        and "prompt_budget_tokens" in inspect.signature(prompt_builder).parameters
        and "prompt_budget_tokens" not in prompt_kwargs
    ):
        # The actual model capacity is authoritative for Local engines; the
        # 16K table entry stays only as a soft fallback when no capacity
        # profile is known. This budget only trims oldest history and never
        # rejects a valid request.
        try:
            from orchestrator.context_compaction import resolve_capacity_profile

            capacity = resolve_capacity_profile(
                runtime,
                runtime.config.active_backend,
                str(getattr(getattr(backend, "config", None), "model", "") or ""),
            )
            if capacity is not None and int(capacity.usable_input_tokens or 0) > 0:
                prompt_kwargs["prompt_budget_tokens"] = int(
                    capacity.usable_input_tokens
                )
        except Exception:
            pass
    compaction_snapshot = None
    history_compaction_enabled = False
    cross_session_timeline_entries: list[dict[str, Any]] = []
    if (
        runtime.config.active_backend == "her-v2"
        and not item.skip_memory_injection
        and not isolated_activity_run
        and not is_bridge_request
        and bool(
            getattr(
                getattr(runtime, "context_assembler", None),
                "turns_injection_enabled",
                True,
            )
        )
    ):
        from orchestrator.context_compaction import CompactionStore, install_history_section

        active_capsule_present = False
        if incremental:
            compaction_home = session_workspace if session_scoped else getattr(runtime, "workspace_dir", None)
            if compaction_home is not None:
                active_capsule_present = bool(
                    CompactionStore(Path(compaction_home)).read_state().get("active_capsule")
                )
        if not incremental or active_capsule_present:
            if not incremental:
                cross_session_timeline_entries = runtime_cross_session.timeline_entries(
                    runtime,
                    item,
                )
            extra_sections, compaction_snapshot = install_history_section(
                runtime,
                base_extra_sections,
                cross_session_entries=cross_session_timeline_entries,
                primary_timeline_entries=session_history,
                workspace_dir=session_workspace if session_scoped else None,
                memory_store=(
                    runtime_session.session_memory_store(runtime, item)
                    if session_scoped
                    else None
                ),
                capsule_only_for_incremental=incremental,
            )
            history_compaction_enabled = compaction_snapshot is not None
            prompt_kwargs["extra_sections"] = extra_sections

    def assemble(sections: list[tuple]) -> dict[str, Any]:
        current_kwargs = dict(prompt_kwargs)
        current_kwargs["extra_sections"] = sections
        payload = prompt_builder(
            effective_prompt,
            runtime.config.active_backend,
            **current_kwargs,
        )
        projector = getattr(backend, "project_pcm_payload", None)
        if callable(projector):
            payload = projector(
                payload,
                render_prompt=getattr(runtime.context_assembler, "_render_pcm_prompt", None),
            )
        phone_removals = list(phone_audit.get("removed_section_keys") or [])
        if phone_removals:
            transport = payload.setdefault("transport_snapshot", {})
            removed = list(transport.get("removed_section_keys") or [])
            transport["removed_section_keys"] = list(
                dict.fromkeys([*removed, *phone_removals])
            )
        return payload

    prompt_payload = assemble(extra_sections)
    context_warnings: list[str] = []
    if runtime.config.active_backend == "her-v2" and not incremental:
        from orchestrator.context_compaction import (
            coordinator_for,
            estimate_effective_context_tokens,
            estimate_tokens,
            load_policy,
            resolve_trigger_budget,
        )

        prompt_tokens = estimate_tokens(prompt_payload["final_prompt"])
        if history_compaction_enabled:
            budget = resolve_trigger_budget(runtime, policy=load_policy(runtime))
            effective_tokens = estimate_effective_context_tokens(
                runtime,
                prompt_tokens=prompt_tokens,
                coordinator=coordinator_for(
                    runtime,
                    request_ref=item.request_id,
                    workspace_dir=session_workspace if session_scoped else None,
                    memory_store=(
                        runtime_session.session_memory_store(runtime, item)
                        if session_scoped
                        else None
                    ),
                ),
            )
            if effective_tokens > budget.high_projected_tokens:
                coordinator = coordinator_for(
                    runtime,
                    request_ref=item.request_id,
                    workspace_dir=session_workspace if session_scoped else None,
                    memory_store=(
                        runtime_session.session_memory_store(runtime, item)
                        if session_scoped
                        else None
                    ),
                )
                outcome = await coordinator.compact(
                    trigger="pre_triage_context_pressure",
                    request_ref=item.request_id,
                    force=True,
                )
                if outcome.changed:
                    from orchestrator.context_compaction import install_history_section

                    extra_sections, compaction_snapshot = install_history_section(
                        runtime,
                        base_extra_sections,
                        cross_session_entries=cross_session_timeline_entries,
                        primary_timeline_entries=session_history,
                        workspace_dir=session_workspace if session_scoped else None,
                        memory_store=(
                            runtime_session.session_memory_store(runtime, item)
                            if session_scoped
                            else None
                        ),
                    )
                    prompt_payload = assemble(extra_sections)
                    prompt_tokens = estimate_tokens(prompt_payload["final_prompt"])
        request_tokens = getattr(runtime, "_context_compaction_prompt_tokens", None)
        if not isinstance(request_tokens, dict):
            request_tokens = {}
            runtime._context_compaction_prompt_tokens = request_tokens
        request_tokens[item.request_id] = prompt_tokens
        runtime._last_full_prompt_tokens = prompt_tokens
    materialized_hashi_prompt = prompt_payload["final_prompt"]
    if (
        runtime.config.active_backend == "her-v2"
        and runtime.backend_manager.agent_mode == "fixed"
    ):
        message_id = str(getattr(item, "message_id", "") or "")
        session_id = str(getattr(item, "session_id", "") or "")
        if message_id and session_id:
            message = runtime_session.ensure_store(runtime).get_message(
                message_id,
                session_id=session_id,
                owner_id=runtime_session.owner_id(
                    runtime, str(getattr(item, "owner_id", "") or "") or None
                ),
            )
            if int(message.get("context_generation") or 0) != int(
                getattr(item, "context_generation", 1) or 1
            ):
                raise RuntimeError("HER message context generation changed")
            request_meta["conversation_at"] = str(message.get("created_at") or "")
        prepare_fixed = getattr(backend, "prepare_fixed_turn_input", None)
        if not callable(prepare_fixed):
            raise RuntimeError(
                "HER v2 fixed mode requires the fixed-backend transport contract"
            )
        preparation_isolation = _begin_provider_session_isolation(runtime, item)
        isolated_provider_session_id = None
        try:
            fixed_prompt, fixed_audit = prepare_fixed(
                prompt_payload=prompt_payload,
                user_message=effective_prompt,
                request_id=item.request_id,
                request_meta=request_meta,
                pcm_profile=pcm_profile,
            )
            if preparation_isolation.active:
                isolated_provider_session_id = getattr(
                    preparation_isolation.backend,
                    "_session_id",
                    None,
                )
        finally:
            _restore_provider_session_isolation(
                runtime,
                item,
                preparation_isolation,
            )
        if preparation_isolation.active:
            if not isolated_provider_session_id:
                raise RuntimeError(
                    "HER fixed Agent activity did not open an isolated provider session"
                )
            item._isolated_provider_session_id = isolated_provider_session_id
        prompt_payload["final_prompt"] = fixed_prompt
        prompt_payload.setdefault("audit", {})["her_fixed_backend"] = dict(
            fixed_audit
        )
        incremental = bool(fixed_audit.get("incremental"))
        request_meta["her_fixed_backend"] = dict(fixed_audit)
        materialized_tokens = int(fixed_audit.get("materialized_tokens") or 0)
        if materialized_tokens > 0:
            request_tokens = getattr(runtime, "_context_compaction_prompt_tokens", None)
            if not isinstance(request_tokens, dict):
                request_tokens = {}
                runtime._context_compaction_prompt_tokens = request_tokens
            request_tokens[item.request_id] = materialized_tokens
            runtime._last_full_prompt_tokens = materialized_tokens
        # Persist the HASHI conversation -> HER session binding before any
        # model or tool work. A process replacement during the first turn can
        # therefore recover the same durable HER session instead of opening a
        # competing logical thread.
        if session_scope == SESSION_SCOPE_PERSISTENT:
            runtime_session.capture_backend_binding(
                runtime,
                request_id=item.request_id,
            )

    # Persistent CLI Engine Sessions received the static PCM snapshot at
    # bootstrap.  Incremental turns therefore carry only the current request
    # plus sections that actually changed; removals are announced explicitly.
    # Baselines are scoped per Engine Session and only advanced after the
    # delivery succeeded (see promote_pcm_baseline_after_delivery), so a
    # changed section is never silently skipped (A→B→A), and sessions that
    # interleave on one backend cannot pollute each other's baseline.
    if (
        runtime.config.active_backend != "her-v2"
        and supports_sessions
        and session_scope == SESSION_SCOPE_PERSISTENT
    ):
        from orchestrator.bridge_memory import BridgeContextAssembler

        envelope = prompt_payload.get("envelope") or {}
        current_digests = {
            str(section.get("key") or ""): str(section.get("content_sha256") or "")
            for section in envelope.get("sections") or []
            if isinstance(section, Mapping)
        }
        baselines = getattr(runtime, "_pcm_baselines", None)
        if not isinstance(baselines, dict):
            baselines = {}
            runtime._pcm_baselines = baselines
        session_key = str(provider_session_id or "")
        previous_digests = baselines.get(session_key) if session_key else None
        if incremental and isinstance(previous_digests, dict):
            prompt_payload = BridgeContextAssembler.render_incremental_payload(
                prompt_payload, previous_digests
            )
        # Record what this turn intends to deliver on the request-scoped item,
        # not a shared Agent-level slot: concurrent Engine Sessions must not
        # overwrite each other's pending snapshot. It becomes the baseline for
        # this Session only after a successful generation.
        setattr(
            item,
            "_pending_pcm_baseline",
            (
                str(getattr(item, "request_id", "") or ""),
                session_key,
                current_digests,
            ),
        )

    if phone_audit:
        prompt_payload.setdefault("audit", {})["phone_context_handoff"] = phone_audit
    _canonical_record(
        runtime,
        "provider_request",
        {
            "engine": runtime.config.active_backend,
            "effective_user_prompt": effective_prompt,
            "final_prompt": prompt_payload.get("final_prompt"),
            "pcm_envelope": prompt_payload.get("envelope"),
            "prompt_audit": prompt_payload.get("audit"),
            "incremental": incremental,
        },
        request_id=item.request_id,
        provenance={"source": "hashi_pcm_assembler"},
    )
    final_prompt = prompt_payload["final_prompt"]
    prompt_audit = prompt_payload.get("audit", {})
    if phone_audit:
        prompt_audit["phone_context_handoff"] = phone_audit
    runtime._last_prompt_audit = prompt_audit
    runtime._thinking_chars_this_req = 0
    if runtime.config.active_backend != "her-v2":
        runtime._last_full_prompt_tokens = int(
            prompt_audit.get("final_prompt_tokens_after_budget")
            or max(1, len(final_prompt) // 4)
        )
    elif incremental:
        runtime._last_full_prompt_tokens = max(1, len(final_prompt) // 4)
    terminal_console.observe_estimated_usage(
        runtime.name,
        item.request_id,
        input_tokens=int(getattr(runtime, "_last_full_prompt_tokens", 0) or 0),
        output_tokens=0,
        thinking_tokens=0,
    )
    if runtime.config.active_backend == "her-v2" and not incremental:
        states = getattr(runtime, "_context_compaction_prompt_states", None)
        if not isinstance(states, dict):
            states = {}
            runtime._context_compaction_prompt_states = states
        request_token_map = getattr(
            runtime,
            "_context_compaction_prompt_tokens",
            None,
        )
        if not isinstance(request_token_map, dict):
            request_token_map = {}
        states[item.request_id] = {
            "effective_prompt": effective_prompt,
            "base_extra_sections": list(base_extra_sections),
            "cross_session_timeline_entries": list(
                cross_session_timeline_entries
            ),
            "primary_timeline_entries": (
                list(session_history) if session_history is not None else None
            ),
            "session_workspace": str(session_workspace) if session_scoped else "",
            "context_profile": context_profile,
            "inject_memory": history_compaction_enabled,
            "is_bridge_request": bool(is_bridge_request),
            "final_prompt": materialized_hashi_prompt,
            "prompt_tokens": int(
                request_token_map.get(
                    item.request_id,
                    max(1, len(materialized_hashi_prompt) // 4),
                )
            ),
            "capacity_recovery_attempted": False,
        }
    return TurnPrompt(
        effective_prompt=effective_prompt,
        final_prompt=final_prompt,
        extra_sections=extra_sections,
        incremental=incremental,
        prompt_audit=prompt_audit,
        context_warnings=tuple(context_warnings),
    )


def promote_pcm_baseline_after_delivery(runtime, item, generation) -> None:
    """Advance the per-Session PCM baseline only after a successful delivery.

    A failed, cancelled or detached generation leaves the previous baseline
    intact, so the changed sections are re-sent on the next turn instead of
    being silently skipped. The baseline key is the Engine Session actually
    used for delivery (the adapter knows it only after the first turn).
    """
    # Pending state is request-scoped (attached to this turn's item), so
    # concurrent Sessions cannot overwrite each other's snapshot.
    pending = getattr(item, "_pending_pcm_baseline", None)
    if pending is None:
        pending = getattr(runtime, "_pending_pcm_baseline", None)
    if not isinstance(pending, tuple) or len(pending) != 3:
        return
    pending_request_id, pending_key, digests = pending
    if str(getattr(item, "request_id", "") or "") != str(pending_request_id):
        # A different turn (possibly a different backend) must never promote
        # the pending snapshot recorded by an earlier request.
        return
    response = getattr(generation, "response", None)
    if not getattr(response, "is_success", False):
        return
    if not isinstance(digests, dict):
        return
    backend = getattr(runtime.backend_manager, "current_backend", None)
    supports_sessions = bool(
        getattr(getattr(backend, "capabilities", None), "supports_sessions", False)
    )
    if not supports_sessions:
        return
    # Prefer the session captured when the turn was built; the adapter only
    # learns its real session id during the first (bootstrap) turn, where the
    # captured key is empty and the current backend session id is used.
    session_key = str(pending_key or "") or str(
        getattr(backend, "_session_id", None) or ""
    )
    baselines = getattr(runtime, "_pcm_baselines", None)
    if not isinstance(baselines, dict):
        baselines = {}
        runtime._pcm_baselines = baselines
    baselines[session_key] = dict(digests)
    runtime._pending_pcm_baseline = None
    try:
        setattr(item, "_pending_pcm_baseline", None)
    except Exception:
        pass


async def run_backend_generation(
    runtime,
    item,
    final_prompt: str,
    *,
    on_stream_event,
) -> BackendGeneration:
    from orchestrator.runtime_cancel import requested_ids
    from orchestrator.runtime_capacity_recovery import (
        generate_with_capacity_recovery,
    )

    if item.request_id in requested_ids(runtime):
        runtime.is_generating = False
        return BackendGeneration(_cancelled_generation_response(), False, time.monotonic(), 0)

    extra = runtime.config.extra or {}
    background_mode_requested = (
        extra.get("background_mode", False)
        and not item.silent
        and item.deliver_to_telegram
    )
    detach_after_s = float(
        extra.get("background_detach_after")
        or (extra.get("escalation_thresholds") or [30, 60, 90, 150])[-1]
    )

    backend_started_monotonic = time.monotonic()
    current_backend = getattr(runtime.backend_manager, "current_backend", None)
    if runtime.config.active_backend == "openrouter-api" and hasattr(current_backend, "set_reasoning_enabled"):
        current_backend.set_reasoning_enabled(runtime._think)

    generation_kwargs = {
        "is_retry": item.is_retry,
        "silent": item.silent,
        "on_stream_event": on_stream_event,
    }
    request_content = getattr(item, "request_content", None)
    if request_content is not None:
        generation_kwargs["request_content"] = copy.deepcopy(request_content)

    provider_isolation = _begin_provider_session_isolation(runtime, item)
    # Fixed CLI adapters keep their provider thread on the adapter object.
    # Keeping an isolated run in the foreground makes the temporary swap
    # atomic and prevents a detached task from overwriting a later chat's
    # restored binding when it completes.
    background_mode = background_mode_requested and not provider_isolation.active
    tasks = getattr(runtime, "_generation_tasks_by_request", None)
    if not isinstance(tasks, dict):
        tasks = {}
        runtime._generation_tasks_by_request = tasks
    try:
        if background_mode:
            generation_task = asyncio.create_task(
                generate_with_capacity_recovery(
                    runtime,
                    item,
                    final_prompt,
                    generation_kwargs,
                )
            )
            tasks[item.request_id] = generation_task
            def commit_detached_phone_context(completed):
                if completed.cancelled():
                    return
                try:
                    _commit_phone_context_safely(runtime, item, completed.result())
                except Exception as exc:
                    runtime.logger.warning("Phone context consumption checkpoint failed: %s", type(exc).__name__)
            generation_task.add_done_callback(commit_detached_phone_context)
            detached = False
            try:
                response = await asyncio.wait_for(
                    asyncio.shield(generation_task),
                    timeout=detach_after_s,
                )
                detached = False
            except asyncio.TimeoutError:
                response = None
                detached = True
            except asyncio.CancelledError:
                if (item.request_id in requested_ids(runtime)
                        and not asyncio.current_task().cancelling()):
                    response = _cancelled_generation_response()
                    detached = False
                else:
                    generation_task.cancel()
                    try:
                        await generation_task
                    except asyncio.CancelledError:
                        pass
                    raise
            finally:
                runtime.is_generating = False
                if generation_task.done():
                    _flush_canonical_stream_callback(
                        on_stream_event, reason="provider_request_end"
                    )
                else:
                    _flush_canonical_stream_callback(
                        on_stream_event, reason="provider_detached"
                    )

                    def _flush_detached_stream(_task: asyncio.Task) -> None:
                        _flush_canonical_stream_callback(
                            on_stream_event,
                            reason="detached_provider_request_end",
                        )

                    generation_task.add_done_callback(_flush_detached_stream)
                if not detached and tasks.get(item.request_id) is generation_task:
                    tasks.pop(item.request_id, None)
            return BackendGeneration(
                response=response,
                detached=detached,
                backend_started_monotonic=backend_started_monotonic,
                detach_after_s=detach_after_s,
                generation_task=generation_task,
            )

        try:
            response = await _await_targeted_generation(
                runtime, item.request_id,
                generate_with_capacity_recovery(
                    runtime,
                    item,
                    final_prompt,
                    generation_kwargs,
                ),
            )
        finally:
            runtime.is_generating = False
            _flush_canonical_stream_callback(
                on_stream_event, reason="provider_request_end"
            )
        _commit_phone_context_safely(runtime, item, response)
        return BackendGeneration(
            response=response,
            detached=False,
            backend_started_monotonic=backend_started_monotonic,
            detach_after_s=detach_after_s,
        )
    finally:
        _restore_provider_session_isolation(
            runtime,
            item,
            provider_isolation,
        )


def _commit_phone_context_safely(runtime, item, response):
    from orchestrator.phone_context_handoff import commit_success
    try:
        commit_success(item, response)
    except Exception as exc:
        # The Provider may already have executed actions. A diagnostic/receipt
        # write failure must never turn that result into an automatic replay.
        runtime.logger.warning("Phone context consumption checkpoint failed: %s", type(exc).__name__)
        runtime._log_maintenance(item, "phone_context_checkpoint_failed", error_type=type(exc).__name__)


def _cancelled_generation_response():
    from adapters.base import BackendResponse

    return BackendResponse(text="", duration_ms=0, error="Cancelled by user", is_success=False)


async def _await_targeted_generation(runtime, request_id: str, operation):
    """Map a provider operation to its exact Run until it has settled."""
    from orchestrator.runtime_cancel import requested_ids

    if request_id in requested_ids(runtime):
        operation.close()
        return _cancelled_generation_response()
    tasks = getattr(runtime, "_generation_tasks_by_request", None)
    if not isinstance(tasks, dict):
        tasks = {}
        runtime._generation_tasks_by_request = tasks
    task = asyncio.create_task(operation)
    tasks[request_id] = task
    try:
        return await task
    except asyncio.CancelledError:
        if request_id in requested_ids(runtime) and not asyncio.current_task().cancelling():
            return _cancelled_generation_response()
        task.cancel()
        raise
    finally:
        if tasks.get(request_id) is task:
            tasks.pop(request_id, None)


def log_backend_finished(
    runtime,
    item,
    response,
    *,
    backend_elapsed_s: float,
    final_prompt: str,
) -> None:
    _commit_phone_context_safely(runtime, item, response)
    runtime.logger.info(
        f"Backend finished {item.request_id} via {runtime.config.active_backend} "
        f"(success={response.is_success}, elapsed_s={backend_elapsed_s:.2f}, "
        f"text_len={len(response.text or '')}, error_len={len(response.error or '')}, "
        f"final_prompt_len={len(final_prompt)})"
    )
    runtime._log_maintenance(
        item,
        "backend_finished",
        engine=runtime.config.active_backend,
        success=response.is_success,
        elapsed_s=f"{backend_elapsed_s:.2f}",
        text_len=len(response.text or ""),
        error_len=len(response.error or ""),
        final_prompt_len=len(final_prompt),
        result_excerpt=_safe_excerpt(response.text or response.error or "", 200),
    )
    response_payload = dict(vars(response)) if hasattr(response, "__dict__") else {"repr": repr(response)}
    response_payload["engine"] = runtime.config.active_backend
    response_payload["backend_elapsed_s"] = backend_elapsed_s
    response_payload["final_prompt"] = final_prompt
    _canonical_record(
        runtime,
        "provider_response",
        response_payload,
        request_id=item.request_id,
        provenance={"source": "active_backend"},
    )
    reasoning_seen = getattr(runtime, "_canonical_reasoning_seen", set())
    if item.request_id not in reasoning_seen:
        _canonical_record(
            runtime,
            "provider_reasoning",
            {"availability": "unavailable", "reason": "provider_exposed_no_reasoning_event"},
            request_id=item.request_id,
            provenance={"source": "active_backend", "fabricated": False},
        )
    if isinstance(reasoning_seen, set):
        reasoning_seen.discard(item.request_id)


def _consume_feedback_task_result(task: asyncio.Future) -> None:
    """Retrieve a detached cleanup task result without surfacing loop warnings."""

    try:
        task.result()
    except (asyncio.CancelledError, Exception):
        pass


async def settle_interactive_feedback_task(
    runtime,
    task: asyncio.Future | None,
    *,
    label: str,
    cancel_first: bool = False,
    timeout_s: float | None = None,
) -> bool:
    """Bound feedback cleanup while preserving cancellation of the queue worker.

    Awaiting a child task directly makes it easy to accidentally consume the
    queue worker's ``CancelledError``. ``asyncio.wait`` lets us distinguish a
    child that was already cancelled from cancellation of this caller.
    """

    if task is None:
        return True
    if cancel_first:
        task.cancel()
    deadline = (
        INTERACTIVE_FEEDBACK_CLEANUP_TIMEOUT_SECONDS
        if timeout_s is None
        else max(0.0, float(timeout_s))
    )
    try:
        done, _pending = await asyncio.wait({task}, timeout=deadline)
    except asyncio.CancelledError:
        task.cancel()
        if not task.done():
            task.add_done_callback(_consume_feedback_task_result)
        raise

    if task not in done:
        task.cancel()
        task.add_done_callback(_consume_feedback_task_result)
        runtime.error_logger.warning(
            f"Interactive feedback cleanup timed out for {label} after {deadline:.1f}s; "
            "continuing without blocking the agent queue."
        )
        return False

    try:
        task.result()
    except asyncio.CancelledError:
        # The child itself was cancelled. Caller cancellation is handled above.
        return True
    except Exception as exc:
        runtime.error_logger.warning(
            f"Interactive feedback cleanup warning for {label}: "
            f"{type(exc).__name__}: {exc}"
        )
        return False
    return True


async def _run_interactive_feedback_cleanup_step(
    runtime,
    awaitable,
    *,
    label: str,
) -> bool:
    task = asyncio.create_task(awaitable, name=f"feedback-cleanup-{label}")
    return await settle_interactive_feedback_task(runtime, task, label=label)


async def cleanup_interactive_feedback(
    runtime,
    item,
    *,
    stop_typing,
    typing_task,
    escalation_task,
    answer_preview_task=None,
    think_flush_task,
    placeholder,
    delete_placeholder: bool = True,
    verbose_display_state: VerboseDisplayState | None = None,
    preference_event: asyncio.Event | None = None,
) -> None:
    if stop_typing:
        stop_typing.set()
    # Detach from command notifications before awaiting child shutdown so a
    # cancelled cleanup cannot leave a stale per-request Event registered.
    release_display_preference_event(runtime, preference_event)
    await settle_interactive_feedback_task(runtime, typing_task, label="typing")
    await settle_interactive_feedback_task(runtime, escalation_task, label="escalation")
    await settle_interactive_feedback_task(
        runtime,
        answer_preview_task,
        label="answer-preview",
    )

    if think_flush_task is not None:
        await settle_interactive_feedback_task(
            runtime,
            think_flush_task,
            label="thinking-flush-loop",
            cancel_first=True,
        )
        await _run_interactive_feedback_cleanup_step(
            runtime,
            runtime._flush_thinking(item.chat_id, request_id=item.request_id),
            label="thinking-flush-final",
        )
        flush_commentary = getattr(runtime, "_flush_commentary", None)
        if callable(flush_commentary):
            await _run_interactive_feedback_cleanup_step(
                runtime,
                flush_commentary(item.chat_id, request_id=item.request_id),
                label="commentary-flush-final",
            )

    if verbose_display_state is None:
        active_placeholder = placeholder
    elif verbose_display_state.current_message is not None:
        active_placeholder = verbose_display_state.current_message
    elif verbose_display_state.ever_activated:
        active_placeholder = None
    else:
        active_placeholder = placeholder
    active_message_id = getattr(active_placeholder, "message_id", None)
    already_deleted = bool(
        verbose_display_state is not None
        and active_message_id in verbose_display_state.deleted_message_ids
    )
    if active_placeholder and delete_placeholder and not already_deleted:
        delete_started = time.monotonic()
        deleted = await _run_interactive_feedback_cleanup_step(
            runtime,
            runtime.app.bot.delete_message(
                chat_id=item.chat_id,
                message_id=active_placeholder.message_id,
            ),
            label="placeholder-delete",
        )
        if deleted:
            if verbose_display_state is not None and active_message_id is not None:
                verbose_display_state.deleted_message_ids.add(active_message_id)
            delete_elapsed_s = max(0.0, time.monotonic() - delete_started)
            runtime.telegram_logger.info(
                f"Deleted placeholder for {item.request_id} "
                f"(elapsed_s={delete_elapsed_s:.2f})"
            )


async def answer_preview_loop(
    runtime,
    item,
    *,
    placeholder,
    stop_event: asyncio.Event,
    event_queue: asyncio.Queue,
    stream_state: StreamedAnswerState | None = None,
) -> None:
    """Edit the Telegram placeholder with assistant text deltas while generating."""
    if placeholder is None:
        return

    from adapters.stream_events import (
        KIND_ERROR,
        KIND_FILE_EDIT,
        KIND_PROGRESS,
        KIND_REVIEW,
        KIND_SHELL_EXEC,
        KIND_TESTING,
        KIND_TEXT_DELTA,
        KIND_THINKING,
        KIND_TOOL_END,
        KIND_TOOL_START,
        KIND_VALIDATION,
    )

    policy = telegram_stream_policy.get_policy(runtime)
    extra = getattr(getattr(runtime, "config", None), "extra", {}) or {}
    min_edit_interval = policy.edit_interval_s
    heartbeat_interval = policy.heartbeat_interval_s
    max_edits = policy.max_edits_per_request
    min_chars = int(extra.get("answer_stream_min_chars", 24))
    max_chars = int(extra.get("answer_stream_max_chars", 3400))
    loop = asyncio.get_running_loop()
    started = loop.time()
    last_edit_at = started
    last_rendered_text = ""
    edit_attempts = 0
    chunks: list[str] = []
    latest_status = "Still working..."
    latest_status_visible_with_text = False
    dirty = False
    preview_disabled = False
    status_kinds = {
        KIND_ERROR,
        KIND_FILE_EDIT,
        KIND_PROGRESS,
        KIND_REVIEW,
        KIND_SHELL_EXEC,
        KIND_TESTING,
        KIND_THINKING,
        KIND_TOOL_END,
        KIND_TOOL_START,
        KIND_VALIDATION,
    }
    assurance_status_kinds = {KIND_REVIEW, KIND_TESTING, KIND_VALIDATION}

    def _preview_text() -> str:
        text = normalize_user_visible_paths("".join(chunks).strip())
        if len(text) > max_chars:
            text = "...\n" + text[-max_chars:]
        elapsed = max(0, int(loop.time() - started))
        header = f"✍️ {runtime.name} is replying... ({elapsed}s)\n\n"
        if text:
            if latest_status_visible_with_text:
                return header + f"📍 {latest_status}\n\n" + text
            return header + text
        return header + latest_status

    async def _edit() -> None:
        nonlocal dirty, last_edit_at, last_rendered_text, edit_attempts, preview_disabled
        if preview_disabled:
            dirty = False
            return
        if (
            telegram_delivery_failover.is_delivery_blocked(runtime)
            or not telegram_mirror_allowed_for_run(runtime, item.request_id)
        ):
            preview_disabled = True
            dirty = False
            return
        from orchestrator.telegram_actor_scope import delivery_allowed

        if not delivery_allowed(
            runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
        ):
            preview_disabled = True
            dirty = False
            if stream_state is not None:
                stream_state.failed = True
                stream_state.failure_reason = "telegram_access_revoked"
            return
        text = _preview_text()
        if len(text.strip()) < min_chars:
            return
        if text == last_rendered_text:
            dirty = False
            return
        if max_edits <= 0 or edit_attempts >= max_edits:
            preview_disabled = True
            dirty = False
            runtime.telegram_logger.info(
                f"Answer stream preview budget exhausted for {item.request_id} "
                f"(attempts={edit_attempts}, max_edits={max_edits})"
            )
            return
        edit_attempts += 1
        try:
            await runtime.app.bot.edit_message_text(
                chat_id=item.chat_id,
                message_id=placeholder.message_id,
                text=_md_to_html(text),
                parse_mode="HTML",
            )
            if stream_state is not None:
                stream_state.edit_count += 1
            last_edit_at = asyncio.get_running_loop().time()
            last_rendered_text = text
            dirty = False
        except Exception as exc:
            retry_after = getattr(exc, "retry_after", None) if isinstance(exc, RetryAfter) else None
            if retry_after is not None or "429" in str(exc) or "RetryAfter" in str(exc):
                preview_disabled = True
                dirty = False
                if stream_state is not None:
                    stream_state.failed = True
                    stream_state.failure_reason = str(exc)
                if isinstance(exc, RetryAfter):
                    await telegram_delivery_failover.handle_retry_after(
                        runtime,
                        exc=exc,
                        chat_id=item.chat_id,
                        request_id=item.request_id,
                        purpose="answer_preview",
                    )
                runtime.telegram_logger.warning(
                    f"Answer stream preview disabled for {item.request_id}: {exc}"
                )
            elif "message is not modified" in str(exc).lower():
                last_edit_at = asyncio.get_running_loop().time()
                last_rendered_text = text
                dirty = False
            else:
                last_edit_at = asyncio.get_running_loop().time()
                dirty = False
                if stream_state is not None:
                    stream_state.failed = True
                    stream_state.failure_reason = str(exc)
                runtime.telegram_logger.warning(
                    f"Answer stream preview edit failed for {item.request_id}: {exc}"
                )

    while not stop_event.is_set():
        try:
            event = await asyncio.wait_for(event_queue.get(), timeout=min_edit_interval)
            kind = getattr(event, "kind", None)
            raw_summary = str(getattr(event, "summary", "") or "")
            summary = raw_summary.strip()
            if kind == KIND_TEXT_DELTA and raw_summary:
                chunks.append(raw_summary)
                if stream_state is not None:
                    stream_state.buffer.append(raw_summary)
                    stream_state.delta_count += 1
                    stream_state.char_count += len(raw_summary)
                dirty = True
            elif kind in status_kinds and summary and (
                not chunks or kind in assurance_status_kinds
            ):
                latest_status = normalize_user_visible_paths(summary)[:240]
                latest_status_visible_with_text = kind in assurance_status_kinds
                dirty = True
        except asyncio.TimeoutError:
            now = asyncio.get_running_loop().time()
            if policy.progress_enabled and not chunks and (now - last_edit_at) >= heartbeat_interval:
                dirty = True

        now = asyncio.get_running_loop().time()
        if dirty and (now - last_edit_at) >= min_edit_interval:
            await _edit()

    if dirty:
        await _edit()


def _transport_accepted(result: Any) -> bool:
    """Normalize supported transport receipts without guessing from truthiness."""

    if result is None:
        return False
    if isinstance(result, bool):
        return result
    if isinstance(result, int):
        return result > 0
    if isinstance(result, str):
        return bool(result.strip())
    if isinstance(result, dict):
        for key in ("accepted", "delivered", "ok"):
            if key in result:
                return result.get(key) is True
        return result.get("message_id") is not None
    if isinstance(result, (tuple, list)):
        if len(result) >= 2 and isinstance(result[1], int):
            return result[1] > 0
        return any(_transport_accepted(item) for item in result)
    for key in ("accepted", "delivered", "ok"):
        accepted = getattr(result, key, None)
        if isinstance(accepted, bool):
            return accepted
    return getattr(result, "message_id", None) is not None


def _transport_message_id(result: Any) -> Any | None:
    if result is None or isinstance(result, bool):
        return None
    if isinstance(result, dict):
        return result.get("message_id")
    message_id = getattr(result, "message_id", None)
    if message_id is not None:
        return message_id
    if isinstance(result, (str, int)):
        return result
    return None


def wrap_her_persona_stream(
    runtime,
    item,
    presentation_callback,
    *,
    backend_name: str,
    backend,
    delivery_requested: bool,
    delivery_blocked: bool = False,
    activity_store=None,
):
    """Create the sole HER presentation router after audit/activity persistence."""
    from adapters.stream_events import KIND_ACKNOWLEDGEMENT
    from orchestrator.her_message_router import HERMessageRouter

    normalized_backend = canonical_backend_engine(backend_name).lower()
    if normalized_backend != "her-v2":
        return presentation_callback

    effort = str(getattr(backend, "effort", "low") or "low").strip().lower()
    runtime.logger.info(
        f"HER acknowledgement policy and message router: request={item.request_id} "
        f"commentary={bool(getattr(runtime, '_commentary', True))} "
        f"verbose={bool(getattr(runtime, '_verbose', False))} "
        f"think={bool(getattr(runtime, '_think', False))} effort={effort} "
        f"delivery_requested={delivery_requested} blocked={delivery_blocked}"
    )
    provisional_messages: dict[str, _ProvisionalTelegramMessage] = {}
    provisional_audio_events: set[str] = set()
    workbench_activity_delivery = bool(
        activity_store is not None
        and str(getattr(item, "session_surface", "") or "").strip().casefold()
        == "workbench"
    )
    activity_presented_event_ids: set[str] = set()
    # A LOCAL MODE Agent has no Telegram bot, so it must not request Telegram
    # delivery: every send would answer InvalidToken. Workbench activity is a
    # separate receipt and keeps its own path, including the required notices
    # HERV3 waits on before choosing a fallback.
    telegram_delivery_requested = bool(
        delivery_requested and telegram_configured(runtime)
    )
    presentation_requested = bool(
        telegram_delivery_requested or workbench_activity_delivery
    )
    presentation_blocked = bool(delivery_blocked and not workbench_activity_delivery)
    bot = getattr(getattr(runtime, "app", None), "bot", None)
    initial_resolution_capable = bool(
        callable(getattr(runtime, "_send_text", None))
        and callable(getattr(bot, "edit_message_text", None))
    )

    async def _send_event(event, *, purpose: str, commentary: bool = False):
        if not telegram_configured(runtime):
            # Never hand a LOCAL MODE Agent's event to a Telegram client: the
            # sentinel token only produces InvalidToken.
            return False
        await runtime_delivery_order.wait_for_turn(runtime, item.request_id)
        if not telegram_mirror_allowed_for_run(runtime, item.request_id):
            return False
        from orchestrator.telegram_actor_scope import delivery_allowed

        if not delivery_allowed(
            runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
        ):
            return False
        from orchestrator.native_audio_delivery import (
            audio_parts,
            dispatch_persisted_audio_event,
            native_reply_content_policy,
            send_native_audio_parts,
        )

        typed_content = tuple(
            dict(part)
            for part in dict(getattr(event, "metadata", {}) or {}).get(
                "content", ()
            )
            if isinstance(part, Mapping)
        )
        has_audio = bool(audio_parts(typed_content))
        reply_policy = native_reply_content_policy(runtime, item)
        audio_task = None
        audio_managed = False
        audio_accepted = False
        if has_audio and reply_policy != "text_only":
            audio_managed, audio_accepted = (
                await dispatch_persisted_audio_event(
                    runtime,
                    item,
                    source_event_id=str(
                        getattr(event, "event_id", "") or ""
                    ),
                    purpose=purpose,
                    include_text=reply_policy != "audio_only",
                )
            )
            if not audio_managed:
                audio_task = asyncio.create_task(
                    send_native_audio_parts(
                        runtime,
                        item,
                        typed_content,
                        purpose=purpose,
                    )
                )
        raw_text = normalize_user_visible_paths(
            str(getattr(event, "summary", "") or "").strip()
        )
        if audio_managed or (has_audio and reply_policy == "audio_only"):
            raw_text = ""
        if not raw_text and audio_task is None:
            event_id = str(getattr(event, "event_id", "") or "").strip()
            if audio_accepted and event_id:
                provisional_audio_events.add(event_id)
            return audio_accepted
        if not raw_text:
            try:
                audio_accepted = bool(await audio_task)
            except Exception as exc:
                runtime.logger.warning(
                    "HER native audio delivery failed: request=%s error_type=%s",
                    item.request_id,
                    type(exc).__name__,
                )
                return False
            event_id = str(getattr(event, "event_id", "") or "").strip()
            if audio_accepted and event_id:
                provisional_audio_events.add(event_id)
            return audio_accepted
        text = raw_text
        if commentary and not has_audio and not text.startswith("💬"):
            text = f"💬 {text}"
        rendered_text = _md_to_html(text)
        runtime.logger.info(
            f"HER message delivery started: request={item.request_id} "
            f"purpose={purpose} text_len={len(text)}"
        )
        try:
            if hasattr(runtime, "_send_text") and len(rendered_text) <= 3_500:
                result = await runtime._send_text(
                    item.chat_id,
                    rendered_text,
                    parse_mode="HTML",
                    _request_id=item.request_id,
                    _purpose=purpose,
                )
                transport_accepted = _transport_accepted(result)
            else:
                result = await runtime.send_long_message(
                    item.chat_id,
                    text,
                    request_id=item.request_id,
                    purpose=purpose,
                )
                transport_accepted = _transport_accepted(result)
        except Exception as exc:
            _append_her_message_audit(
                runtime,
                item,
                event,
                status="failed",
                reason="sender_exception",
                error_type=type(exc).__name__,
            )
            raise
        if audio_task is not None:
            try:
                audio_accepted = bool(await audio_task)
            except Exception as exc:
                runtime.logger.warning(
                    "HER native audio delivery failed: request=%s error_type=%s",
                    item.request_id,
                    type(exc).__name__,
                )
        if not transport_accepted and not audio_accepted:
            _append_her_message_audit(
                runtime,
                item,
                event,
                status="not_sent",
                reason="transport_returned_no_receipt",
            )
            runtime.logger.warning(
                f"HER message was not accepted by transport: request={item.request_id} "
                f"purpose={purpose} text_len={len(text)}"
            )
            return False
        event_id = str(getattr(event, "event_id", "") or "").strip()
        if audio_accepted and event_id:
            provisional_audio_events.add(event_id)
        message_id = _transport_message_id(result)
        if event_id and message_id is not None:
            provisional_messages[event_id] = _ProvisionalTelegramMessage(
                message_id=message_id,
                rendered_text=rendered_text,
                parse_mode="HTML",
                reply_markup=None,
            )
        label = "acknowledgement" if purpose == "task_acknowledgement" else purpose
        _append_her_message_audit(
            runtime,
            item,
            event,
            status="transport_accepted",
        )
        runtime.logger.info(
            f"HER {label} accepted by transport: request={item.request_id} "
            f"purpose={purpose} text_len={len(text)}"
        )
        return bool(transport_accepted or audio_accepted)

    async def _commentary_presenter(event):
        event_id = str(getattr(event, "event_id", "") or "").strip()
        activity_accepted = bool(
            workbench_activity_delivery
            and event_id
            and event_id in activity_presented_event_ids
        )
        # The Workbench receipt alone answers for the event unless a Telegram
        # copy is genuinely owed.  A mirror preference on a LOCAL MODE Agent
        # owes nothing (there is no bot), so the raw preference must not keep
        # the receipt from being accepted: that path logged one
        # "HER delivery not accepted" warning per ordinary progress event.
        if activity_accepted and (
            not telegram_delivery_requested or bool(getattr(event, "required", False))
        ):
            return True
        if getattr(event, "kind", None) == "voice_warning":
            return await _send_event(
                event, purpose="native_audio_fallback_warning", commentary=False
            )
        if getattr(event, "kind", None) == "fallback_warning":
            return await _send_event(
                event, purpose="provider_fallback_warning", commentary=False
            )
        purpose = (
            "task_acknowledgement"
            if getattr(event, "kind", None) == KIND_ACKNOWLEDGEMENT
            else "task_commentary"
        )
        return await _send_event(event, purpose=purpose, commentary=True)

    async def _control_presenter(event):
        event_id = str(getattr(event, "event_id", "") or "").strip()
        if (
            workbench_activity_delivery
            and event_id
            and event_id in activity_presented_event_ids
            and (not delivery_requested or bool(getattr(event, "required", False)))
        ):
            return True
        return await _send_event(event, purpose="her_control")

    async def _initial_resolution_presenter(event):
        if not telegram_mirror_allowed_for_run(runtime, item.request_id):
            return False
        from orchestrator.telegram_actor_scope import delivery_allowed

        if not delivery_allowed(
            runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
        ):
            return False
        target_event_id = str(
            getattr(event, "target_event_id", "") or ""
        ).strip()
        provisional = provisional_messages.get(target_event_id)
        if provisional is None:
            # A voice message is immutable on Telegram.  Resolution changes
            # only the internal disposition; the already-delivered audio stays.
            return target_event_id in provisional_audio_events
        resolution = str(getattr(event, "resolution", "") or "").strip()
        rendered_text = provisional.rendered_text
        parse_mode = provisional.parse_mode
        reply_markup = provisional.reply_markup
        try:
            if resolution == "discard":
                delete_message = getattr(runtime.app.bot, "delete_message", None)
                if not callable(delete_message):
                    return False
                await delete_message(
                    chat_id=item.chat_id,
                    message_id=provisional.message_id,
                )
                provisional_messages.pop(target_event_id, None)
                return True
            raw_text = normalize_user_visible_paths(
                str(getattr(event, "summary", "") or "").strip()
            )
            if not raw_text:
                return False
            if resolution == "commentary" and not raw_text.startswith("💬"):
                raw_text = f"💬 {raw_text}"
            rendered_text = _md_to_html(raw_text)
            parse_mode = "HTML"
            reply_markup = None
            if (
                provisional.rendered_text == rendered_text
                and provisional.parse_mode == parse_mode
                and provisional.reply_markup == reply_markup
            ):
                debug = getattr(runtime.logger, "debug", None)
                if callable(debug):
                    debug(
                        f"HER initial resolution already current: "
                        f"request={item.request_id} "
                        f"target_event_id={target_event_id} "
                        f"resolution={resolution}"
                    )
                if resolution in {"final", "clarification"}:
                    provisional_messages.pop(target_event_id, None)
                return True
            await runtime.app.bot.edit_message_text(
                chat_id=item.chat_id,
                message_id=provisional.message_id,
                text=rendered_text,
                parse_mode=parse_mode,
            )
            if resolution in {"final", "clarification"}:
                provisional_messages.pop(target_event_id, None)
            else:
                provisional.rendered_text = rendered_text
                provisional.parse_mode = parse_mode
                provisional.reply_markup = reply_markup
            return True
        except Exception as exc:
            if resolution != "discard" and _is_message_not_modified_error(exc):
                debug = getattr(runtime.logger, "debug", None)
                if callable(debug):
                    debug(
                        f"HER initial resolution reached Telegram idempotently: "
                        f"request={item.request_id} "
                        f"target_event_id={target_event_id} "
                        f"resolution={resolution}"
                    )
                if resolution in {"final", "clarification"}:
                    provisional_messages.pop(target_event_id, None)
                else:
                    provisional.rendered_text = rendered_text
                    provisional.parse_mode = parse_mode
                    provisional.reply_markup = reply_markup
                return True
            runtime.logger.warning(
                f"HER initial resolution failed: request={item.request_id} "
                f"target_event_id={target_event_id} "
                f"error_type={type(exc).__name__} "
                f"error={_safe_excerpt(str(exc), 500)}"
            )
            return False

    async def _persist_event(event):
        event_suppression_reason = _her_event_suppression_reason(event)
        _append_her_message_audit(
            runtime,
            item,
            event,
            status="generated",
            include_text=True,
        )
        content = tuple(
            dict(part)
            for part in dict(getattr(event, "metadata", {}) or {}).get(
                "content", ()
            )
            if isinstance(part, Mapping)
        )
        append_audio_event = getattr(
            getattr(runtime, "session_store", None),
            "append_native_audio_runtime_event",
            None,
        )
        if callable(append_audio_event):
            try:
                append_audio_event(
                    request_id=item.request_id,
                    source_event_id=str(getattr(event, "event_id", "") or ""),
                    event_kind=str(getattr(event, "kind", "") or ""),
                    summary=str(getattr(event, "summary", "") or ""),
                    phase=str(getattr(event, "phase", "") or ""),
                    content=content,
                    resolution=str(getattr(event, "resolution", "") or ""),
                    target_event_id=str(
                        getattr(event, "target_event_id", "") or ""
                    ),
                )
            except Exception as exc:
                runtime.logger.warning(
                    "Session native audio Event projection failed safely: "
                    "request=%s error_type=%s",
                    item.request_id,
                    type(exc).__name__,
                )
        delivery_class = str(getattr(event, "delivery_class", "") or "")
        suppression_reason = event_suppression_reason
        if not suppression_reason and delivery_class == "user_commentary":
            if not presentation_requested:
                suppression_reason = "delivery_not_requested"
            elif presentation_blocked:
                suppression_reason = "delivery_blocked"
            elif (
                not bool(getattr(event, "required", False))
                and not bool(getattr(runtime, "_commentary", True))
            ):
                suppression_reason = "commentary_disabled"
        elif (
            delivery_class == "control"
            and bool(getattr(event, "required", False))
            and not presentation_requested
        ):
            suppression_reason = "delivery_not_requested"
        if suppression_reason:
            _append_her_message_audit(
                runtime,
                item,
                event,
                status=(
                    "superseded"
                    if suppression_reason == "superseded_by_final"
                    else "suppressed"
                ),
                reason=suppression_reason,
            )
        if activity_store is not None:
            activity_presented = activity_store.publish_stream(item.request_id, event)
            event_id = str(getattr(event, "event_id", "") or "").strip()
            if workbench_activity_delivery and activity_presented is True and event_id:
                activity_presented_event_ids.add(event_id)

    router = HERMessageRouter(
        request_id=item.request_id,
        logger=runtime.logger,
        technical_presenter=presentation_callback,
        reasoning_presenter=presentation_callback,
        commentary_presenter=_commentary_presenter,
        control_presenter=_control_presenter,
        initial_resolution_presenter=(
            _initial_resolution_presenter if initial_resolution_capable else None
        ),
        verbose_enabled=lambda: bool(getattr(runtime, "_verbose", False)),
        think_enabled=lambda: bool(getattr(runtime, "_think", False)),
        commentary_enabled=lambda: bool(getattr(runtime, "_commentary", True)),
        persist_event=_persist_event,
        delivery_requested=presentation_requested,
        delivery_blocked=presentation_blocked,
    )

    async def callback(event):
        return await router.route(event)

    setattr(callback, "her_message_router", router)
    setattr(
        callback,
        "supports_initial_resolution",
        router.supports_initial_resolution,
    )
    return callback


async def _send_live_verbose_placeholder(runtime, item):
    from orchestrator.telegram_actor_scope import delivery_allowed

    if not delivery_allowed(
        runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
    ):
        return None
    try:
        from orchestrator.frontend_connector_registry import (
            require_connector_presentation_override,
        )

        require_connector_presentation_override(
            "telegram", "ephemeral_progress"
        )
        if await telegram_delivery_failover.handle_blocked_send(
            runtime,
            chat_id=item.chat_id,
            request_id=item.request_id,
            purpose="placeholder",
        ):
            return None
        text, parse_mode = runtime.get_progress_placeholder()
        if not delivery_allowed(
            runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
        ):
            return None
        if not telegram_mirror_allowed_for_run(runtime, item.request_id):
            return None
        message = await runtime.app.bot.send_message(
            chat_id=item.chat_id,
            text=text,
            parse_mode=parse_mode,
            disable_notification=telegram_notifications.disable_notification(
                runtime,
                purpose="placeholder",
            ),
        )
        runtime.telegram_logger.info(
            "Started live verbose display for %s after preference activation.",
            item.request_id,
        )
        return message
    except RetryAfter as exc:
        await telegram_delivery_failover.handle_retry_after(
            runtime,
            exc=exc,
            chat_id=item.chat_id,
            request_id=item.request_id,
            purpose="placeholder",
        )
        runtime.telegram_logger.warning(
            "Live verbose display blocked by flood control for %s: %s",
            item.request_id,
            exc,
        )
    except Exception as exc:
        runtime.telegram_logger.warning(
            "Live verbose display could not start for %s: %s",
            item.request_id,
            exc,
        )
    return None


async def _delete_live_verbose_placeholder(runtime, item, message) -> bool:
    if message is None:
        return True
    try:
        await runtime.app.bot.delete_message(
            chat_id=item.chat_id,
            message_id=message.message_id,
        )
        return True
    except Exception as exc:
        debug = getattr(runtime.telegram_logger, "debug", None)
        if callable(debug):
            debug(
                "Live verbose placeholder cleanup will be retried for %s: %s",
                item.request_id,
                type(exc).__name__,
            )
        return False


def _drain_stream_queue(event_queue: asyncio.Queue) -> None:
    while not event_queue.empty():
        try:
            event_queue.get_nowait()
        except asyncio.QueueEmpty:
            break


async def live_verbose_display_loop(
    runtime,
    item,
    *,
    request_stop: asyncio.Event,
    preference_event: asyncio.Event,
    event_queue: asyncio.Queue,
    backend,
    display_state: VerboseDisplayState,
    seed_placeholder=None,
) -> None:
    """Lazily start and stop the current turn's verbose presentation.

    Provider events are never replayed: the stream callback admits technical
    events only while ``runtime._verbose`` is true, and every Off transition
    drains anything already queued at that visibility boundary.
    """

    active_task: asyncio.Task | None = None
    active_stop: asyncio.Event | None = None
    available_placeholder = seed_placeholder

    async def deactivate(*, delete_message: bool) -> None:
        nonlocal active_task, active_stop, available_placeholder
        if delete_message:
            # Off is a visibility boundary.  Drop admitted-but-not-yet-rendered
            # events before asking the child display loop to stop.
            _drain_stream_queue(event_queue)
        if active_stop is not None:
            active_stop.set()
        if active_task is not None:
            await settle_interactive_feedback_task(
                runtime,
                active_task,
                label="live-verbose-display",
            )
        active_task = None
        active_stop = None
        current = display_state.current_message
        if delete_message and current is not None:
            deleted = await _delete_live_verbose_placeholder(runtime, item, current)
            if deleted:
                display_state.deleted_message_ids.add(current.message_id)
                if available_placeholder is current:
                    available_placeholder = None
                display_state.current_message = None
        _drain_stream_queue(event_queue)

    async def activate() -> None:
        nonlocal active_task, active_stop, available_placeholder
        if active_task is not None and not active_task.done():
            return
        message = display_state.current_message or available_placeholder
        if message is None:
            message = await _send_live_verbose_placeholder(runtime, item)
        if message is None:
            return
        available_placeholder = None
        display_state.ever_activated = True
        display_state.current_message = message
        if message.message_id not in display_state.message_ids:
            display_state.message_ids.append(message.message_id)
        active_stop = asyncio.Event()
        active_task = asyncio.create_task(
            runtime._streaming_display_loop(
                item.chat_id,
                message,
                item.request_id,
                active_stop,
                event_queue,
                backend=backend,
                display_state=display_state,
            ),
            name=f"live-verbose-{item.request_id}",
        )

    try:
        while not request_stop.is_set():
            preference_event.clear()
            if bool(getattr(runtime, "_verbose", False)):
                await activate()
            else:
                await deactivate(delete_message=True)

            stop_wait = asyncio.create_task(request_stop.wait())
            preference_wait = asyncio.create_task(preference_event.wait())
            done: set[asyncio.Task] = set()
            try:
                done, _pending = await asyncio.wait(
                    {stop_wait, preference_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                pending = {stop_wait, preference_wait} - done
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
        await deactivate(delete_message=False)
    except asyncio.CancelledError:
        if active_stop is not None:
            active_stop.set()
        if active_task is not None:
            active_task.cancel()
            await asyncio.gather(active_task, return_exceptions=True)
        raise


async def setup_interactive_feedback(
    runtime,
    item,
) -> InteractiveFeedback:
    stop_typing = None
    typing_task = None
    escalation_task = None
    placeholder = None
    stream_callback = None
    think_flush_task = None
    answer_preview_task = None
    answer_stream_state = None
    verbose_display_state = None
    preference_event = None
    from orchestrator.frontend_call.context import is_call_request

    # Call progress belongs to its calling frontend. Final mirror policy stays
    # on the QueueItem; no Telegram presentation tasks join this call's path.
    delivery_requested = (
        not item.silent and item.deliver_to_telegram and not is_call_request(item)
        and telegram_mirror_allowed_for_run(runtime, item.request_id)
    )
    from orchestrator.telegram_actor_scope import delivery_allowed

    delivery_requested = delivery_requested and delivery_allowed(
        runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
    )
    display_policy = telegram_stream_policy.get_display_policy(runtime)
    delivery_blocked = telegram_delivery_failover.is_delivery_blocked(runtime)
    typing_delivery_enabled = (
        delivery_requested and display_policy.typing_enabled and not delivery_blocked
    )
    verbose_delivery_enabled = delivery_requested and runtime._verbose and not delivery_blocked
    think_delivery_enabled = delivery_requested and runtime._think and not delivery_blocked
    activity_start_delivery_enabled = (
        delivery_requested
        and runtime_session.is_agent_activity_request(item)
        and not delivery_blocked
    )
    backend = runtime.backend_manager.current_backend
    normalized_backend = canonical_backend_engine(
        getattr(runtime.config, "active_backend", "")
    ).lower()
    is_her_backend = normalized_backend == "her-v2"

    if delivery_requested:
        runtime.logger.info(
            f"Telegram display policy {item.request_id}: "
            f"typing={typing_delivery_enabled}, verbose={verbose_delivery_enabled}, "
            f"think={think_delivery_enabled}, activity_start={activity_start_delivery_enabled}, "
            f"source={display_policy.source}, "
            f"blocked={delivery_blocked}"
        )

    if (
        typing_delivery_enabled
        or verbose_delivery_enabled
        or activity_start_delivery_enabled
    ):
        from orchestrator.frontend_connector_registry import (
            require_connector_presentation_override,
        )

        require_connector_presentation_override(
            "telegram", "ephemeral_progress"
        )
        if activity_start_delivery_enabled:
            placeholder_text, placeholder_parse_mode = (
                runtime.get_agent_activity_start_placeholder(item)
            )
        elif typing_delivery_enabled:
            placeholder_text, placeholder_parse_mode = runtime.get_typing_placeholder()
        else:
            placeholder_text, placeholder_parse_mode = runtime.get_progress_placeholder()
        try:
            if await telegram_delivery_failover.handle_blocked_send(
                runtime,
                chat_id=item.chat_id,
                request_id=item.request_id,
                purpose="placeholder",
            ):
                runtime.telegram_logger.warning(
                    f"Skipping placeholder for {item.request_id} — delivery blocked"
                )
            elif delivery_allowed(
                runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
            ) and telegram_mirror_allowed_for_run(runtime, item.request_id):
                placeholder_started = time.monotonic()
                placeholder = await runtime.app.bot.send_message(
                    chat_id=item.chat_id,
                    text=placeholder_text,
                    parse_mode=placeholder_parse_mode,
                    disable_notification=telegram_notifications.disable_notification(
                        runtime, purpose="placeholder"
                    ),
                )
                placeholder_elapsed_s = max(
                    0.0, time.monotonic() - placeholder_started
                )
                runtime.telegram_logger.info(
                    f"Sent placeholder for {item.request_id} "
                    f"(elapsed_s={placeholder_elapsed_s:.2f})"
                )
        except RetryAfter as e:
            await telegram_delivery_failover.handle_retry_after(
                runtime,
                exc=e,
                chat_id=item.chat_id,
                request_id=item.request_id,
                purpose="placeholder",
            )
            runtime.telegram_logger.warning(f"Failed to send placeholder due to flood control: {e}")
        except Exception as e:
            runtime.telegram_logger.warning(f"Failed to send placeholder: {e}")

        delivery_blocked = (
            telegram_delivery_failover.is_delivery_blocked(runtime)
            or not delivery_allowed(
                runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
            )
        )
        typing_delivery_enabled = typing_delivery_enabled and not delivery_blocked
        verbose_delivery_enabled = verbose_delivery_enabled and not delivery_blocked
        think_delivery_enabled = think_delivery_enabled and not delivery_blocked
        activity_start_delivery_enabled = (
            activity_start_delivery_enabled and not delivery_blocked
        )
    capabilities = getattr(backend, "capabilities", None)
    runtime.logger.info(
        f"Verbose event eligibility {item.request_id}: enabled={verbose_delivery_enabled}, "
        f"backend={getattr(runtime.config, 'active_backend', 'unknown')}, "
        f"progress={bool(getattr(capabilities, 'supports_progress_stream', False))}, "
        f"tools={bool(getattr(capabilities, 'supports_tool_stream', False))}"
    )

    # Presentation receivers remain attached for the lifetime of the request.
    # The live flags admit only events emitted after the user's menu choice;
    # no disabled interval is buffered for later replay.
    if delivery_requested and not delivery_blocked:
        runtime._verbose = bool(getattr(runtime, "_verbose", False))
        runtime._think = bool(getattr(runtime, "_think", False))
        if not isinstance(getattr(runtime, "_think_buffer", None), list):
            runtime._think_buffer = []
        if not isinstance(getattr(runtime, "_commentary_buffer", None), list):
            runtime._commentary_buffer = []
        if not isinstance(getattr(runtime, "_openrouter_think_chunk", None), str):
            runtime._openrouter_think_chunk = ""
        if not hasattr(runtime, "_last_openrouter_think_snippet"):
            runtime._last_openrouter_think_snippet = None
        stop_typing = asyncio.Event()
        preference_event = asyncio.Event()
        _display_preference_events(runtime).add(preference_event)
        if typing_delivery_enabled:
            typing_task = asyncio.create_task(
                runtime.typing_loop(item.chat_id, stop_typing, request_id=item.request_id)
            )

        runtime._think_buffer.clear()
        runtime._commentary_buffer.clear()
        runtime._openrouter_think_chunk = ""
        runtime._last_openrouter_think_snippet = None
        stream_queue = asyncio.Queue(maxsize=200)
        stream_callback = runtime._make_stream_callback(
            event_queue=stream_queue,
            think_buffer=runtime._think_buffer,
            commentary_buffer=runtime._commentary_buffer,
        )
        verbose_display_state = VerboseDisplayState(
            current_message=(placeholder if verbose_delivery_enabled else None),
            message_ids=(
                [placeholder.message_id]
                if verbose_delivery_enabled and placeholder is not None
                else []
            ),
            ever_activated=bool(verbose_delivery_enabled and placeholder is not None),
        )
        escalation_task = asyncio.create_task(
            live_verbose_display_loop(
                runtime,
                item,
                request_stop=stop_typing,
                preference_event=preference_event,
                event_queue=stream_queue,
                backend=backend,
                display_state=verbose_display_state,
                seed_placeholder=(placeholder if verbose_delivery_enabled else None),
            ),
            name=f"live-verbose-supervisor-{item.request_id}",
        )
        think_flush_task = asyncio.create_task(
            runtime._thinking_flush_loop(
                item.chat_id,
                stop_typing,
                request_id=item.request_id,
            ),
            name=f"live-think-{item.request_id}",
        )
        if verbose_delivery_enabled:
            # Preserve the old guarantee that a request which starts in
            # verbose mode has its display consumer active before generation
            # begins.  Later menu changes are woken by ``preference_event``.
            await asyncio.sleep(0)

    if stream_callback is None and not is_her_backend:
        # Reasoning volume must still be accounted for token estimation when
        # the request has no Telegram delivery and no active audit; the
        # callback without an event queue or buffers only accumulates it.
        stream_callback = runtime._make_stream_callback()

    activity_store = getattr(runtime, "request_activity", None)

    if activity_store is not None:
        presentation_settings = lambda: {
            "think": bool(getattr(runtime, "_think", False)),
            "commentary": bool(getattr(runtime, "_commentary", True)),
            "verbose": bool(getattr(runtime, "_verbose", False)),
            # Workbench receives the bounded HER answer-preview lane even when
            # Telegram mirroring is disabled.  Other surfaces retain the
            # existing activity projection and never see provider text.
            "answer_preview": (
                str(getattr(item, "session_surface", "") or "")
                .strip()
                .casefold()
                == "workbench"
                and not bool(getattr(item, "silent", False))
            ),
        }
        activity_store.presentation_settings = presentation_settings
        bind_presentation_settings = getattr(
            activity_store, "bind_presentation_settings", None
        )
        if callable(bind_presentation_settings):
            bind_presentation_settings(item.request_id, presentation_settings)

    stream_callback = wrap_her_persona_stream(
        runtime,
        item,
        stream_callback,
        backend_name=str(getattr(runtime.config, "active_backend", "")),
        backend=backend,
        delivery_requested=delivery_requested,
        delivery_blocked=delivery_blocked,
        activity_store=activity_store if is_her_backend else None,
    )
    her_message_router = getattr(stream_callback, "her_message_router", None)

    # Local clients can observe the exact backend events and their presentation
    # ownership even when Telegram presentation is disabled.  The activity
    # store is bounded and credential-redacted by construction.
    if activity_store is not None and not is_her_backend:
        downstream_callback = stream_callback

        async def _activity_callback(event):
            activity_store.publish_stream(item.request_id, event)
            if callable(downstream_callback):
                result = downstream_callback(event)
                if inspect.isawaitable(result):
                    await result

        stream_callback = _activity_callback

    presentation_callback = stream_callback
    canonical_stream_batch = _CanonicalStreamAuditBatch(runtime, item.request_id)

    async def _canonical_stream_callback(event):
        terminal_console.record_stream_event(runtime.name, item.request_id, event)
        from orchestrator.getfile_index import run_scope
        canonical_stream_batch.capture(event, file_scope=(
            run_scope(runtime, item) if getattr(event, "kind", None) == "file_edit" else None))
        if getattr(event, "kind", None) == "file_edit":
            try:
                from orchestrator.fingerprint.coverage import observe_engine_event
                await observe_engine_event(runtime, item, event)
            except Exception:
                runtime.error_logger.warning("Fingerprint Engine event evidence unavailable")
        if presentation_callback is not None:
            result = presentation_callback(event)
            if inspect.isawaitable(result):
                return await result
            return result
        return None

    # The canonical collector is a transparent transport wrapper.  HER and
    # other backends may attach capability metadata to their callback (for
    # example ``supports_initial_resolution``); losing those attributes while
    # adding audit collection changes provider behaviour.  Preserve arbitrary
    # callback metadata as well as the known protocol attributes while keeping
    # the unwrapped presentation callback separately observable on
    # ``InteractiveFeedback.stream_callback``.
    if presentation_callback is not None:
        try:
            callback_metadata = vars(presentation_callback)
        except TypeError:
            callback_metadata = {}
        for attribute, value in callback_metadata.items():
            setattr(_canonical_stream_callback, attribute, value)
        for attribute in ("supports_initial_resolution", "her_message_router"):
            if hasattr(presentation_callback, attribute):
                setattr(
                    _canonical_stream_callback,
                    attribute,
                    getattr(presentation_callback, attribute),
                )
    setattr(_canonical_stream_callback, "presentation_callback", presentation_callback)
    setattr(
        _canonical_stream_callback,
        "flush_canonical_audit",
        canonical_stream_batch.flush,
    )

    # Canonical evidence collection is independent of Telegram visibility and
    # the sanitised operational audit toggle.
    on_stream_event = _canonical_stream_callback
    return InteractiveFeedback(
        stop_typing=stop_typing,
        typing_task=typing_task,
        escalation_task=escalation_task,
        answer_preview_task=answer_preview_task,
        answer_stream_state=answer_stream_state,
        placeholder=placeholder,
        stream_callback=stream_callback,
        think_flush_task=think_flush_task,
        on_stream_event=on_stream_event,
        her_message_router=her_message_router,
        verbose_display_state=verbose_display_state,
        preference_event=preference_event,
    )


async def finalize_streamed_answer(
    runtime,
    item,
    *,
    stream_state: StreamedAnswerState | None,
    final_text: str,
) -> StreamFinalization:
    if not telegram_mirror_allowed_for_run(runtime, item.request_id):
        return StreamFinalization(
            streamed=bool(stream_state and stream_state.has_text),
            final_delivered=False, fallback_required=False,
            error="telegram_mirror_disabled",
        )
    if stream_state is None:
        return StreamFinalization(streamed=False, final_delivered=False, fallback_required=True)

    from orchestrator.telegram_actor_scope import delivery_allowed

    if not delivery_allowed(
        runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
    ):
        return StreamFinalization(
            streamed=stream_state.has_text, final_delivered=False,
            fallback_required=True, error="telegram_access_revoked",
        )

    # A text preview cannot settle an Event that also carries canonical media.
    # Remove the ephemeral placeholder and let the FC adapter claim and render
    # the complete ordered Event under one durable outbox lease.
    if _canonical_run_has_media(runtime, item):
        if stream_state.placeholder is not None:
            try:
                await runtime.app.bot.delete_message(
                    chat_id=item.chat_id,
                    message_id=stream_state.placeholder.message_id,
                )
            except Exception:
                pass
        return StreamFinalization(
            streamed=stream_state.has_text,
            final_delivered=False,
            fallback_required=True,
        )

    if not stream_state.has_text or stream_state.failed or stream_state.placeholder is None:
        if stream_state.placeholder is not None:
            try:
                await runtime.app.bot.delete_message(
                    chat_id=item.chat_id,
                    message_id=stream_state.placeholder.message_id,
                )
            except Exception:
                pass
        runtime.logger.info(
            f"Answer stream finalize fallback {item.request_id}: "
            f"deltas={stream_state.delta_count}, edits={stream_state.edit_count}, "
            f"failed={stream_state.failed}, reason={stream_state.failure_reason}"
        )
        return StreamFinalization(
            streamed=stream_state.has_text,
            final_delivered=False,
            fallback_required=True,
            error=stream_state.failure_reason,
        )

    claim_result = runtime_session.claim_run_delivery_outbox(
        runtime,
        request_id=item.request_id,
        surface="telegram",
        channel_key=str(item.chat_id),
        worker_id=(
            f"fc-telegram-stream-{getattr(runtime, 'name', 'agent')}-"
            f"{item.request_id}"
        ),
        **({"explicit_owner_id": item.owner_id}
           if str(getattr(item, "owner_id", "") or "").startswith("telegram-user:")
           else {}),
    )
    claim = None
    if claim_result is not None:
        if claim_result.get("state") != "claimed":
            return StreamFinalization(
                streamed=True,
                final_delivered=False,
                fallback_required=False,
                error=f"outbox_{claim_result.get('state')}",
            )
        claim = claim_result["claim"]

    if await telegram_delivery_failover.handle_blocked_send(
        runtime,
        chat_id=item.chat_id,
        request_id=item.request_id,
        purpose="response",
        text=final_text,
    ):
        if claim is not None:
            runtime_session.ensure_store(runtime).complete_delivery_outbox(
                outbox_id=str(claim["outbox_id"]),
                lease_token=str(claim["lease_token"]),
                status="failed",
                error_code="telegram_delivery_blocked",
            )
        runtime.telegram_logger.warning(
            f"Answer stream final promotion skipped for {item.request_id} — delivery blocked"
        )
        return StreamFinalization(
            streamed=True,
            final_delivered=False,
            fallback_required=False,
            error="delivery blocked",
        )

    extra = getattr(getattr(runtime, "config", None), "extra", {}) or {}
    if not delivery_allowed(
        runtime, owner_id=getattr(item, "owner_id", None), chat_id=item.chat_id
    ):
        if claim is not None:
            runtime_session.ensure_store(runtime).complete_delivery_outbox(
                outbox_id=str(claim["outbox_id"]),
                lease_token=str(claim["lease_token"]),
                status="suppressed",
                error_code="telegram_access_revoked",
            )
        return StreamFinalization(
            streamed=stream_state.has_text, final_delivered=False,
            fallback_required=claim is None, error="telegram_access_revoked",
        )

    max_chars = int(extra.get("answer_stream_max_chars", 3400))
    first_chunk = (final_text or "")[:max_chars]
    continuation = (final_text or "")[max_chars:]
    try:
        if not telegram_mirror_allowed_for_run(runtime, item.request_id):
            if claim is not None:
                runtime_session.ensure_store(runtime).complete_delivery_outbox(
                    outbox_id=str(claim["outbox_id"]),
                    lease_token=str(claim["lease_token"]),
                    status="suppressed",
                    error_code="telegram_mirror_disabled",
                )
            return StreamFinalization(
                streamed=True, final_delivered=False, fallback_required=False,
                error="telegram_mirror_disabled",
            )
        await runtime.app.bot.edit_message_text(
            chat_id=item.chat_id,
            message_id=stream_state.placeholder.message_id,
            text=first_chunk,
        )
        stream_state.final_promoted = True
        continuation_chunks = 0
        if continuation:
            _elapsed, continuation_chunks = await runtime.send_long_message(
                chat_id=item.chat_id,
                text=continuation,
                request_id=item.request_id,
                purpose="response_continuation",
                **({"frontend_owner_id": item.owner_id}
                   if str(getattr(item, "owner_id", "") or "").startswith("telegram-user:")
                   else {}),
            )
            if continuation_chunks <= 0:
                raise RuntimeError("Telegram continuation was not accepted")
        if claim is not None:
            runtime_session.record_frontend_delivery_receipt(
                runtime,
                session_id=str(claim["session_id"]),
                owner_id=runtime_session.owner_id(runtime, getattr(item, "owner_id", None)),
                receipt={
                    "type": "hashi.delivery-receipt",
                    "version": 1,
                    "event_id": str(claim["event_id"]),
                    "endpoint_id": str(claim["endpoint_id"]),
                    "status": "delivered",
                    "proof": {
                        "type": "telegram-message-id",
                        "value": f"tgmsg_{stream_state.placeholder.message_id}",
                    },
                },
            )
            runtime_session.ensure_store(runtime).complete_delivery_outbox(
                outbox_id=str(claim["outbox_id"]),
                lease_token=str(claim["lease_token"]),
                status="completed",
            )
        runtime.logger.info(
            f"Answer stream finalized {item.request_id}: promoted=True, "
            f"deltas={stream_state.delta_count}, edits={stream_state.edit_count}, "
            f"chars={stream_state.char_count}, continuation_chunks={continuation_chunks}"
        )
        return StreamFinalization(
            streamed=True,
            final_delivered=True,
            continuation_chunks_sent=continuation_chunks,
        )
    except Exception as exc:
        if claim is not None:
            completion_status = (
                "failed"
                if isinstance(exc, RetryAfter) and not stream_state.final_promoted
                else "unknown"
            )
            runtime_session.ensure_store(runtime).complete_delivery_outbox(
                outbox_id=str(claim["outbox_id"]),
                lease_token=str(claim["lease_token"]),
                status=completion_status,
                error_code=f"telegram_stream_{completion_status}",
            )
        stream_state.failed = True
        stream_state.failure_reason = str(exc)
        if isinstance(exc, RetryAfter):
            await telegram_delivery_failover.handle_retry_after(
                runtime,
                exc=exc,
                chat_id=item.chat_id,
                request_id=item.request_id,
                purpose="response",
                text=final_text,
            )
        runtime.telegram_logger.warning(
            f"Answer stream final promotion failed for {item.request_id}: {exc}"
        )
        return StreamFinalization(
            streamed=True,
            final_delivered=False,
            fallback_required=not isinstance(exc, RetryAfter),
            error=str(exc),
        )


async def handle_empty_success_response(runtime, item) -> None:
    await runtime_delivery_order.wait_for_turn(runtime, item.request_id)
    err_msg = EMPTY_SUCCESS_TOOL_FAILURE_MESSAGE
    runtime.logger.warning(
        f"Backend {runtime.config.active_backend} returned success with empty text for "
        f"{item.request_id} — treating as recoverable tool failure"
    )
    runtime._mark_error(err_msg)
    if runtime._should_buffer_during_transfer(item.request_id):
        runtime._record_suppressed_transfer_result(item, success=False, error=err_msg)
    await runtime._notify_request_listeners(
        item.request_id,
        {
            "request_id": item.request_id,
            "success": False,
            "text": None,
            "error": err_msg,
            "source": item.source,
            "summary": item.summary,
            **request_context_warning_fields(runtime, item.request_id),
        },
    )
    delivered = False
    if not item.silent and not runtime._should_buffer_during_transfer(item.request_id):
        _elapsed, chunk_count = await runtime.send_long_message(
            chat_id=item.chat_id,
            text=err_msg,
            request_id=item.request_id,
            purpose="error",
            frontend_outbox=True,
            **({"frontend_owner_id": item.owner_id}
               if str(getattr(item, "owner_id", "") or "").startswith("telegram-user:")
               else {}),
        )
        delivered = chunk_count > 0
    runtime_cross_session.record_turn_result(
        runtime,
        item,
        error=err_msg,
        delivered=delivered,
        completion_path="foreground",
    )


ONE_WAY_SILENT_COMPLETION_STOP_REASON = "oneway_silent_completion"


def oneway_silent_completion_response(item: Any, response: Any) -> Any | None:
    """Return a silent-success response for a one-way notice that answered nothing.

    A one-way HChat notice tells the model not to answer, so an authoritative
    completion with no text is the expected terminal state, not an upstream
    empty response.  The provider has to say so itself (``completion_without_content``
    on the failure) and the request has to carry the ``no_reply`` policy; every
    other empty completion, and every real upstream failure, keeps its failure.
    """

    if bool(getattr(response, "is_success", False)):
        return None
    if str(getattr(response, "error_code", "") or "") != "PROVIDER_EMPTY_RESPONSE":
        return None
    metadata = getattr(response, "stream_metadata", None)
    if not isinstance(metadata, Mapping) or metadata.get("completion_without_content") is not True:
        return None
    from orchestrator.hchat_reply_policy import REPLY_POLICY_NO_REPLY, inbound_reply_policy

    if inbound_reply_policy(getattr(item, "request_metadata", None)) != REPLY_POLICY_NO_REPLY:
        return None
    settled = copy.copy(response)
    settled.is_success = True
    settled.error = None
    settled.error_code = None
    settled.error_retryable = False
    settled.http_status = None
    settled.stop_reason = ONE_WAY_SILENT_COMPLETION_STOP_REASON
    settled.stream_metadata = {
        **dict(metadata),
        "oneway_silent_completion": True,
        "completion_without_content": True,
    }
    return settled


def is_shadow_inbox_delivery(response: Any) -> bool:
    """Return whether a successful response is a silent shadow-inbox hand-off."""
    return str(getattr(response, "stop_reason", "") or "") == "shadow_inbox_delivered"


async def handle_shadow_inbox_delivery(runtime, item, response=None) -> None:
    """Settle a shadow-inbox hand-off silently: the inbox file is the receipt."""
    from orchestrator import runtime_cancel

    # The inbox file is already written before the ordered-settlement wait, so
    # claim the final result up front: a stop accepted in that window could not
    # undo the delivery and would let this path publish a completed Run after
    # the caller was told the Run stopped.  An accepted exact stop still wins.
    if not await runtime_cancel.claim_final_result(runtime, item):
        await runtime_cancel.finish_queued_request(
            runtime, item, error="Cancelled before final delivery"
        )
        return
    await runtime_delivery_order.wait_for_turn(runtime, item.request_id)
    runtime._mark_success()
    runtime._log_maintenance(item, "shadow_inbox_silent_delivery")
    await runtime._notify_request_listeners(
        item.request_id,
        {
            "request_id": item.request_id,
            "success": True,
            "text": None,
            "source": item.source,
            "summary": item.summary,
            # Keep the Run terminal state successful without publishing a
            # chat bubble; the inbox file is the receipt.
            "shadow_inbox_delivered": True,
        },
    )


async def handle_oneway_silent_completion(runtime, item, response) -> None:
    """Settle a one-way notice silently: no answer was requested or given."""

    from orchestrator import runtime_cancel

    if not await runtime_cancel.claim_final_result(runtime, item):
        await runtime_cancel.finish_queued_request(
            runtime, item, error="Cancelled before final delivery"
        )
        return
    await runtime_delivery_order.wait_for_turn(runtime, item.request_id)
    runtime._mark_success()
    runtime._log_maintenance(item, "oneway_silent_completion")
    await runtime._notify_request_listeners(
        item.request_id,
        {
            "request_id": item.request_id,
            "success": True,
            "text": None,
            "source": item.source,
            "summary": item.summary,
            # The notice asked for no answer; keep the Run terminal state
            # successful without publishing a bubble or a fault report.
            "oneway_silent_completion": True,
            # Staying silent must not erase what the turn actually did:
            # a one-way notice can still run Tools, so carry the
            # provider's own counts into the terminal diagnostics.
            **backend_diagnostic_fields(response),
        },
    )


def _terminal_exchange_verbatim_text(item) -> str | None:
    metadata = getattr(item, "request_metadata", None)
    if not isinstance(metadata, Mapping):
        return None
    if str(getattr(item, "source", "") or "").strip().casefold() != "protocol:reply":
        return None
    if metadata.get("system_exchange") is not True:
        return None
    if str(metadata.get("system_exchange_kind") or "").strip().casefold() != "reply":
        return None
    if metadata.get("system_exchange_terminal") is not True:
        return None
    text = metadata.get("system_exchange_terminal_text")
    if not isinstance(text, str) or not text.strip():
        return None
    return text


async def prepare_successful_response(runtime, item, response, *, completion_path: str) -> SuccessfulResponse:
    from orchestrator import runtime_cancel

    observe_terminal_response(runtime, item, response)
    if item.source == "bridge:hchat-draft" and hasattr(runtime, "_prepare_hchat_draft_success"):
        if not await runtime_cancel.claim_final_result(runtime, item):
            await runtime_cancel.finish_queued_request(runtime, item, error="Cancelled before final delivery")
            return SuccessfulResponse("", "", cancelled=True)
        return await runtime._prepare_hchat_draft_success(
            item,
            core_raw=response.text,
            completion_path=completion_path,
        )
    from orchestrator.native_audio_delivery import audio_parts, claim_audio_parts

    claim_audio_parts(runtime, item, getattr(response, "content", ()))
    terminal_text = _terminal_exchange_verbatim_text(item)
    if terminal_text is not None:
        provider_text = str(getattr(response, "text", "") or "")
        response.text = terminal_text
        response_metadata = getattr(response, "stream_metadata", None)
        response_metadata = (
            dict(response_metadata) if isinstance(response_metadata, Mapping) else {}
        )
        response_metadata.update(
            {
                "terminal_exchange_verbatim_enforced": True,
                "terminal_exchange_provider_text_changed": (
                    provider_text != terminal_text
                ),
                "terminal_exchange_provider_text_sha256": _hashlib.sha256(
                    provider_text.encode("utf-8")
                ).hexdigest(),
            }
        )
        response.stream_metadata = response_metadata
        if provider_text != terminal_text:
            runtime.logger.warning(
                "Terminal protocol reply %s differed from provider presentation; "
                "enforced the authenticated protocol body verbatim.",
                item.request_id,
            )
        display_text = terminal_text
        visible_text = terminal_text
    else:
        display_text = runtime._strip_transfer_accept_prefix(item, response.text)
        if _is_shadow_backend(runtime):
            visible_text = display_text or response.text
        else:
            visible_text = await runtime._apply_memory_plus_to_visible_text(
                item,
                display_text or response.text,
            )
        visible_text = normalize_user_visible_paths(visible_text)
    has_typed_audio = bool(audio_parts(getattr(response, "content", ())))
    diagnostic_fields = backend_diagnostic_fields(response)
    effect_reconciliation = await reconcile_backend_effects(runtime, item, response)
    # Empty visible completion still settles as a terminal error downstream;
    # an already accepted exact stop must win that publication as well.
    if not await runtime_cancel.claim_final_result(runtime, item):
        await runtime_cancel.finish_queued_request(runtime, item, error="Cancelled before final delivery")
        return SuccessfulResponse(display_text, "", cancelled=True)
    if not visible_text.strip() and not has_typed_audio:
        return SuccessfulResponse(
            display_text=display_text,
            visible_text=visible_text,
        )
    runtime._mark_success()
    safe_core_raw = (
        terminal_text
        if terminal_text is not None
        else visible_text
        if _is_shadow_backend(runtime)
        else extract_memory_plus_update_details(response.text).visible_text
    )
    if visible_text.strip():
        runtime._append_core_transcript(
            item,
            core_raw=safe_core_raw,
            visible_text=visible_text,
            completion_path=completion_path,
        )
    await runtime._notify_request_listeners(
        item.request_id,
        {
            "request_id": item.request_id,
            "success": True,
            "text": visible_text,
            "error": None,
            "source": item.source,
            "summary": item.summary,
            "content": [
                dict(part)
                for part in getattr(response, "content", ())
                if isinstance(part, Mapping)
            ],
            **diagnostic_fields,
            **(
                {"effect_reconciliation": effect_reconciliation}
                if effect_reconciliation
                else {}
            ),
            **request_context_warning_fields(runtime, item.request_id),
        },
    )
    return SuccessfulResponse(
        display_text=display_text,
        visible_text=visible_text,
    )


def _meter_line_items_from_response(response):
    """Extract per-stage HER v2 line items from a response's stream metadata."""
    metadata = getattr(response, "stream_metadata", None) or {}
    meter = metadata.get("meter") if isinstance(metadata, dict) else None
    if not isinstance(meter, dict):
        return None
    raw_items = meter.get("line_items")
    if not isinstance(raw_items, list) or not raw_items:
        return None
    try:
        from tools.meter_cost import line_item_from_dict

        line_items = []
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            line_item = line_item_from_dict(raw_item)
            # A minimal reboot can retain an older meter dataclass/parser.
            # Preserve additive observability fields on that mixed shape.
            for field_name in (
                "prompt_cache_hit_tokens",
                "prompt_cache_miss_tokens",
                "provider_call_latency_ms",
            ):
                if not hasattr(line_item, field_name):
                    setattr(line_item, field_name, raw_item.get(field_name))
            line_items.append(line_item)
        return line_items
    except Exception:
        return None


def remember_meter_receipt(runtime, request_id: str, receipt) -> None:
    """Keep one bounded receipt per request for foreground and async tails."""

    registry = getattr(runtime, "_meter_receipt_by_id", None)
    if not isinstance(registry, dict):
        registry = {}
        runtime._meter_receipt_by_id = registry
    registry[str(request_id or "")] = receipt
    while len(registry) > 512:
        registry.pop(next(iter(registry)), None)


def record_foreground_usage_audit(
    runtime,
    item,
    response,
    *,
    visible_text: str,
    final_prompt: str,
    effective_prompt: str,
    incremental: bool,
) -> None:
    try:
        from tools.token_tracker import (
            estimate_tokens,
            record_audit_event,
            record_usage,
        )

        meter_line_items = _meter_line_items_from_response(response)
        if response.usage:
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens
            thinking_tokens = response.usage.thinking_tokens
            token_source = "api"
            receipt = record_usage(
                runtime.workspace_dir,
                model=runtime.get_current_model(),
                backend=runtime.config.active_backend,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                thinking_tokens=thinking_tokens,
                session_id=runtime.session_id_dt,
                cost_usd=getattr(response, "cost_usd", None),
                request_id=item.request_id,
                phase="foreground",
                engine=runtime.config.active_backend,
                line_items=meter_line_items,
                token_source="provider",
                prompt_cache_hit_tokens=getattr(
                    response.usage, "prompt_cache_hit_tokens", None
                ),
                prompt_cache_miss_tokens=getattr(
                    response.usage, "prompt_cache_miss_tokens", None
                ),
            )
        else:
            input_tokens = estimate_tokens(final_prompt)
            output_tokens = estimate_tokens(visible_text)
            thinking_tokens = runtime._thinking_chars_this_req // 4
            token_source = "estimated"
            receipt = record_usage(
                runtime.workspace_dir,
                model=runtime.get_current_model(),
                backend=runtime.config.active_backend,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                thinking_tokens=thinking_tokens,
                session_id=runtime.session_id_dt,
                request_id=item.request_id,
                phase="foreground",
                engine=runtime.config.active_backend,
                line_items=meter_line_items,
            )
        remember_meter_receipt(runtime, item.request_id, receipt)
        prompt_audit = runtime._last_prompt_audit
        section_chars = {s["key"]: s["chars"] for s in prompt_audit.get("sections", [])}
        section_tokens = {
            s["key"]: s.get("tokens_est") or max(1, s["chars"] // 4)
            for s in prompt_audit.get("sections", [])
        }
        section_counts = {s["key"]: s.get("item_count", 0) for s in prompt_audit.get("sections", [])}
        stream_metadata = getattr(response, "stream_metadata", None) or {}
        thinking_metadata = stream_metadata.get("thinking") or {}
        provider_call_metrics = []
        for line_item in meter_line_items or []:
            cache_hit = getattr(line_item, "prompt_cache_hit_tokens", None)
            cache_miss = getattr(line_item, "prompt_cache_miss_tokens", None)
            latency_ms = getattr(line_item, "provider_call_latency_ms", None)
            if cache_hit is None and cache_miss is None and latency_ms is None:
                continue
            provider_call_metrics.append(
                {
                    "request_id": str(getattr(line_item, "request_id", "") or ""),
                    "parent_request_id": str(
                        getattr(line_item, "parent_request_id", "") or ""
                    ),
                    "phase": str(getattr(line_item, "phase", "") or ""),
                    "engine": str(getattr(line_item, "engine", "") or ""),
                    "model": str(getattr(line_item, "model", "") or ""),
                    "prompt_cache_hit_tokens": cache_hit,
                    "prompt_cache_miss_tokens": cache_miss,
                    "provider_call_latency_ms": latency_ms,
                }
            )
        record_audit_event(
            runtime.workspace_dir,
            {
                "request_id": item.request_id,
                "agent": runtime.name,
                "runtime": "flex",
                "completion_path": "foreground",
                "backend": runtime.config.active_backend,
                "model": runtime.get_current_model(),
                "source": item.source,
                "summary": item.summary,
                **skill_usage_audit_fields(item),
                "silent": item.silent,
                "is_retry": item.is_retry,
                "success": response.is_success,
                "incremental_mode": incremental,
                "token_source": token_source,
                "raw_prompt_chars": len(item.prompt),
                "effective_prompt_chars": len(effective_prompt),
                "final_prompt_chars": len(final_prompt),
                "response_chars": len(visible_text or ""),
                "core_raw_chars": len(response.text or ""),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "thinking_tokens": thinking_tokens,
                "thinking_chars": int(thinking_metadata.get("thinking_chars") or 0),
                "thinking_event_count": int(thinking_metadata.get("thinking_event_count") or 0),
                "thinking_redacted_count": int(thinking_metadata.get("thinking_redacted_count") or 0),
                "thinking_sources": list(thinking_metadata.get("thinking_sources") or []),
                "tool_call_count": int(getattr(response, "tool_call_count", 0) or 0),
                "tool_loop_count": int(getattr(response, "tool_loop_count", 0) or 0),
                "provider_call_metrics": provider_call_metrics,
                "tool_catalog_count": 0,
                "tool_schema_chars": 0,
                "tool_schema_tokens_est": 0,
                "tool_schema_fingerprint": "",
                "tool_max_loops": 0,
                "budget_applied": bool(prompt_audit.get("budget_applied")),
                "budget_limit_chars": prompt_audit.get("budget_limit_chars"),
                "budget_limit_tokens": prompt_audit.get("budget_limit_tokens"),
                "budget_unit": prompt_audit.get("budget_unit"),
                "budget_provenance": prompt_audit.get("budget_provenance"),
                "budget_unresolved": bool(prompt_audit.get("budget_unresolved")),
                "context_chars_before_budget": prompt_audit.get("context_chars_before_budget", 0),
                "context_tokens_before_budget": prompt_audit.get(
                    "context_tokens_before_budget",
                    0,
                ),
                "final_prompt_tokens_before_budget": prompt_audit.get(
                    "final_prompt_tokens_before_budget",
                    0,
                ),
                "final_prompt_tokens_after_budget": prompt_audit.get(
                    "final_prompt_tokens_after_budget",
                    0,
                ),
                "history_requested": prompt_audit.get("history_requested", 0),
                "history_included": prompt_audit.get("history_included", 0),
                "history_omitted_count": len(
                    prompt_audit.get("history_omitted") or []
                ),
                "history_capsule": dict(prompt_audit.get("history_capsule") or {}),
                "time_fyi_chars": prompt_audit.get("time_fyi_chars", 0),
                "context_expansion_ratio": round(len(final_prompt) / max(len(item.prompt), 1), 3),
                "context_fingerprint": prompt_audit.get("context_fingerprint", ""),
                "request_fingerprint": _hashlib.sha1((item.prompt or "").encode("utf-8")).hexdigest()[:16],
                "section_chars": section_chars,
                "section_tokens_est": section_tokens,
                "section_counts": section_counts,
            },
        )
    except Exception:
        pass


def persist_success_memory(
    runtime,
    item,
    response,
    *,
    visible_text: str,
    is_bridge_request: bool,
    session_reset_source: str,
) -> None:
    _canonical_record(
        runtime,
        "chat_exchange",
        {
            "user": item.prompt,
            "assistant_provider_text": response.text,
            "assistant_delivered_text": visible_text,
            "source": item.source,
            "session_id": getattr(item, "session_id", None),
            "run_id": getattr(item, "run_id", None),
            "message_id": getattr(item, "message_id", None),
            "response": dict(vars(response)) if hasattr(response, "__dict__") else repr(response),
        },
        request_id=item.request_id,
        provenance={"source": "completed_external_exchange"},
    )
    memory_user_text = item.prompt
    if item.source.lower() in {"document", "photo", "voice", "audio", "video", "sticker", "multimodal"}:
        memory_user_text = f"[{item.source}] {item.summary}"
    if item.source not in {"startup", "system", session_reset_source} and not is_bridge_request:
        memory_assistant_text = visible_text
        # Ordinary chat is written only to the current Session working store.
        # Agent-level episodic memory is populated later by /promote or the
        # configured daily promotion job.
        runtime_session.record_working_exchange(
            runtime,
            item,
            user_text=memory_user_text,
            assistant_text=memory_assistant_text,
            assistant_source=runtime.config.active_backend,
        )
        if not _is_shadow_backend(runtime):
            runtime._schedule_post_turn_observers(
                item,
                memory_user_text,
                memory_assistant_text,
                is_bridge_request=is_bridge_request,
            )
            try:
                from orchestrator.context_compaction import (
                    estimate_tokens,
                    schedule_post_turn,
                )

                request_tokens = getattr(runtime, "_context_compaction_prompt_tokens", {})
                prompt_tokens = int(request_tokens.get(item.request_id) or 0)
                if prompt_tokens > 0:
                    schedule_post_turn(
                        runtime,
                        request_ref=item.request_id,
                        prompt_tokens=(
                            prompt_tokens + estimate_tokens(memory_assistant_text)
                        ),
                        chat_id=item.chat_id,
                        deliver_to_telegram=bool(item.deliver_to_telegram),
                    )
            except Exception as exc:
                runtime.logger.warning(
                    "Post-turn context compaction scheduling failed safely for %s: %s: %s",
                    item.request_id,
                    type(exc).__name__,
                    exc,
                )
            finally:
                request_tokens = getattr(runtime, "_context_compaction_prompt_tokens", None)
                if isinstance(request_tokens, dict):
                    request_tokens.pop(item.request_id, None)
    if not is_bridge_request:
        handoff_builder = runtime_session.session_handoff_builder(runtime, item=item)
        handoff_builder.append_transcript("user", item.prompt, item.source,
            metadata=runtime_session.transcript_message_metadata(item, "user"))
        handoff_builder.append_transcript("assistant", visible_text, item.source,
            metadata=runtime_session.transcript_message_metadata(item, "assistant"))
        handoff_builder.refresh_recent_context()
        runtime.project_chat_logger.log_exchange(item.prompt, visible_text, item.source)


def clear_context_compaction_request_state(runtime, request_id: str) -> None:
    request_tokens = getattr(runtime, "_context_compaction_prompt_tokens", None)
    if isinstance(request_tokens, dict):
        request_tokens.pop(str(request_id), None)
    prompt_states = getattr(runtime, "_context_compaction_prompt_states", None)
    if isinstance(prompt_states, dict):
        prompt_states.pop(str(request_id), None)
    execution_requests = getattr(
        runtime,
        "_context_compaction_execution_requests",
        None,
    )
    if isinstance(execution_requests, set):
        execution_requests.discard(str(request_id))


def backend_diagnostic_fields(response: Any) -> dict[str, Any]:
    """Project provider identifiers and evidence without changing execution."""

    fields: dict[str, Any] = {}
    for name in (
        "error_code",
        "error_retryable",
        "http_status",
        "provider_request_id",
        "retry_after_s",
    ):
        value = getattr(response, name, None)
        if value is not None and value != "":
            fields[name] = value
    tool_call_count = int(getattr(response, "tool_call_count", 0) or 0)
    fields["tool_call_count"] = tool_call_count
    fields["side_effects_possible"] = bool(
        getattr(response, "side_effects_possible", False)
    )

    request_ids: list[str] = []
    response_ids: list[str] = []
    wire_refs: list[str] = []
    evidence_refs: list[str] = []

    def remember(target: list[str], value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in target:
            target.append(text)

    remember(request_ids, getattr(response, "provider_request_id", None))
    remember(response_ids, getattr(response, "provider_response_id", None))
    metadata = getattr(response, "stream_metadata", None)
    if isinstance(metadata, Mapping):
        from orchestrator.media_diagnostics import sanitize_media_diagnostic

        media = sanitize_media_diagnostic(
            metadata.get("media_diagnostic"), attachment_id=metadata.get("attachment_id")
        )
        if media:
            fields["media_diagnostic"] = media
        meter = metadata.get("meter")
        meter_map = dict(meter) if isinstance(meter, Mapping) else {}
        call_groups = [
            meter_map.get("provider_calls"),
            meter_map.get("line_items"),
        ]
        for group in call_groups:
            if not isinstance(group, (list, tuple)):
                continue
            for raw_call in group:
                if not isinstance(raw_call, Mapping):
                    continue
                remember(request_ids, raw_call.get("provider_request_id"))
                remember(request_ids, raw_call.get("transport_request_id"))
                remember(response_ids, raw_call.get("provider_response_id"))
                refs = raw_call.get("provider_wire_evidence_refs")
                if isinstance(refs, (list, tuple)):
                    for ref in refs:
                        remember(wire_refs, ref)
        root_wire_refs = metadata.get("provider_wire_evidence_refs")
        if isinstance(root_wire_refs, (list, tuple)):
            for ref in root_wire_refs:
                remember(wire_refs, ref)
        forensic_path = metadata.get("provider_protocol_forensic_path")
        remember(evidence_refs, forensic_path)
        her = metadata.get("her_v2")
        if isinstance(her, Mapping):
            refs = her.get("evidence_refs")
            if isinstance(refs, (list, tuple)):
                for ref in refs:
                    remember(evidence_refs, ref)
            chain = her.get("failure_chain")
            primary = (
                chain.get("primary_failure")
                if isinstance(chain, Mapping)
                else None
            )
            if isinstance(primary, Mapping):
                remember(request_ids, primary.get("provider_request_id"))
                details = primary.get("details")
                if isinstance(details, Mapping):
                    remember(response_ids, details.get("provider_response_id"))
                    ids = details.get('provider_response_ids')
                    if isinstance(ids, (list, tuple)):
                        for value in ids:
                            remember(response_ids, value)
                    refs = details.get("provider_wire_evidence_refs")
                    if isinstance(refs, (list, tuple)):
                        for ref in refs:
                            remember(wire_refs, ref)

    if request_ids:
        fields["provider_request_ids"] = request_ids
        fields["provider_request_id"] = request_ids[-1]
    if response_ids:
        fields["provider_response_ids"] = response_ids
        fields["provider_response_id"] = response_ids[-1]
    if wire_refs:
        fields["wire_evidence_refs"] = wire_refs
    if evidence_refs:
        fields["evidence_refs"] = evidence_refs
    return fields


def backend_failure_fields(response: Any) -> dict[str, Any]:
    """Expose typed provider failure metadata without changing error text."""

    fields: dict[str, Any] = {}
    for name in (
        "error_code",
        "error_retryable",
        "http_status",
        "provider_request_id",
        "retry_after_s",
    ):
        value = getattr(response, name, None)
        if value is not None and value != "":
            fields[name] = value
    tool_call_count = int(getattr(response, "tool_call_count", 0) or 0)
    if tool_call_count:
        fields["tool_call_count"] = tool_call_count
    if bool(getattr(response, "side_effects_possible", False)):
        fields["side_effects_possible"] = True
    metadata = getattr(response, "stream_metadata", None)
    metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
    chain_details: Mapping[str, Any] = {}
    her = metadata.get("her_v2")
    if isinstance(her, Mapping):
        chain = her.get("failure_chain")
        primary_failure = (
            chain.get("primary_failure") if isinstance(chain, Mapping) else None
        )
        details = (
            primary_failure.get("details")
            if isinstance(primary_failure, Mapping)
            else None
        )
        if isinstance(details, Mapping):
            chain_details = details
    for source in (metadata, chain_details):
        for source_key, public_key in (
            ("provider_transport_retry_count", "same_target_retries"),
            ("provider_local_recovery_count", "interaction_recovery_used"),
            ("provider_local_recovery_limit", "interaction_recovery_limit"),
            ("provider_turn_recovery_total", "turn_recovery_total"),
            ("provider_tool_repair_count", "tool_repair_count"),
        ):
            parsed = _optional_counter(source.get(source_key))
            if parsed is not None:
                fields.setdefault(public_key, parsed)
        if source.get("provider_local_recovery_exhausted") is True:
            fields.setdefault("recovery_exhausted", True)
        fallback = source.get("provider_fallback") or source.get("fallback_decision")
        if isinstance(fallback, Mapping) and fallback:
            fields.setdefault("fallback", dict(fallback))
            primary = fallback.get("primary_failure")
            if isinstance(primary, Mapping) and primary:
                fields.setdefault("fallback_primary_failure", dict(primary))
    return fields


def _optional_counter(value: Any) -> int | None:
    """Return one bounded public counter, or None when it is not present."""

    if isinstance(value, bool) or value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def backend_failure_diagnostics(response: Any) -> dict[str, Any]:
    """Return the complete local diagnostic envelope for an errors.log record."""

    metadata = getattr(response, "stream_metadata", None)
    if not isinstance(metadata, Mapping):
        return {}
    from orchestrator.media_diagnostics import sanitize_media_diagnostic

    media = sanitize_media_diagnostic(
        metadata.get("media_diagnostic"), attachment_id=metadata.get("attachment_id")
    )
    media_fields = {"media_diagnostic": media} if media else {}
    her = metadata.get("her_v2")
    if isinstance(her, Mapping):
        chain = her.get("failure_chain")
        primary = chain.get("primary_failure") if isinstance(chain, Mapping) else None
        details = primary.get("details") if isinstance(primary, Mapping) else None
        if isinstance(details, Mapping) and details:
            return {
                **media_fields,
                "primary_failure": dict(primary),
                "recovery_decision": (
                    dict(chain.get("recovery_decision") or {})
                    if isinstance(chain, Mapping)
                    else {}
                ),
                "foreground_cleanup": (
                    dict(chain.get("foreground_cleanup") or {})
                    if isinstance(chain, Mapping)
                    else {}
                ),
            }
    provider_http_failure = metadata.get("provider_http_failure")
    if isinstance(provider_http_failure, Mapping) and provider_http_failure:
        return {**media_fields, "provider_http_failure": dict(provider_http_failure)}
    return media_fields


async def reconcile_backend_effects(
    runtime: Any,
    item: Any,
    response: Any,
) -> dict[str, Any] | None:
    """Project existing typed effect evidence for one terminal response.

    Execution owners remain the backend response and the existing tool audit
    ledgers.  This function creates no receipt state and never infers effects
    from model text.
    """

    from orchestrator.request_diagnostics import build_user_effect_reconciliation

    diagnostic_fields = backend_diagnostic_fields(response)
    try:
        backend = getattr(
            getattr(runtime, "backend_manager", None), "current_backend", None
        )
        registry = getattr(backend, "tool_registry", None)
        tool_workspace = getattr(registry, "workspace_dir", None)
        manager = getattr(runtime, "background_job_manager", None) or getattr(
            getattr(runtime, "orchestrator", None), "background_job_manager", None
        )
        jobs = ()
        job_query_failed = False
        if manager is not None:
            try:
                import inspect
                if inspect.iscoroutinefunction(manager.list):
                    jobs = await manager.list(limit=50)
                else:
                    jobs = await asyncio.to_thread(manager.list, limit=50)
                    if inspect.isawaitable(jobs):
                        jobs = await jobs
            except Exception as exc:
                job_query_failed = True
                runtime.logger.warning(
                    'Effect reconciliation background_jobs.list unavailable for %s (%s): %s',
                    item.request_id, type(exc).__name__, str(exc)[:500],
                )
        reconciliation = await asyncio.to_thread(
            build_user_effect_reconciliation,
            workspace_dir=runtime.workspace_dir,
            request_id=item.request_id,
            tool_call_count=int(diagnostic_fields.get("tool_call_count") or 0),
            side_effects_possible=bool(
                diagnostic_fields.get("side_effects_possible")
            ),
            additional_workspaces=((tool_workspace,) if tool_workspace else ()),
            background_jobs=jobs,
        )
        if job_query_failed:
            reconciliation['evidence_limited'] = True
        if any(
            (
                reconciliation["confirmed_read_count"],
                reconciliation["confirmed_write_count"],
                reconciliation["observed_tool_count"],
                reconciliation["unverified_action_count"],
                reconciliation["completed_background_job_count"],
                reconciliation["evidence_limited"],
            )
        ):
            return reconciliation
        return None
    except Exception as exc:
        runtime.logger.warning(
            "Effect reconciliation unavailable for %s (%s): %s",
            item.request_id,
            type(exc).__name__,
            str(exc)[:500],
        )
        tool_call_count = int(diagnostic_fields.get("tool_call_count") or 0)
        if diagnostic_fields.get("side_effects_possible") or tool_call_count:
            return {
                "confirmed_read_count": 0,
                "confirmed_write_count": 0,
                "no_change_count": 0,
                "completed_action_count": 0,
                "pending_action_count": tool_call_count,
                "observed_tool_count": tool_call_count,
                "unverified_action_count": max(1, tool_call_count),
                "completed_background_job_count": 0,
                "evidence_limited": True,
            }
        return None


def _typed_capacity_recovery_is_safe(response: Any) -> bool:
    if str(getattr(response, "error_code", "") or "") != "CONTEXT_CAPACITY_REJECTED":
        return False
    if bool(getattr(response, "side_effects_possible", False)):
        return False
    if int(getattr(response, "tool_call_count", 0) or 0) > 0:
        return False
    if int(getattr(response, "tool_loop_count", 0) or 0) > 0:
        return False
    metadata = getattr(response, "stream_metadata", None)
    her = metadata.get("her_v2") if isinstance(metadata, dict) else None
    if not isinstance(her, dict):
        return True
    failure_chain = her.get("failure_chain")
    primary = (
        failure_chain.get("primary_failure")
        if isinstance(failure_chain, dict)
        else None
    )
    if isinstance(primary, dict) and bool(primary.get("side_effects_possible")):
        return False
    delivery = her.get("delivery")
    if isinstance(delivery, dict) and str(delivery.get("delivery_id") or "").strip():
        return False
    return True


async def recover_typed_context_capacity_rejection(
    runtime,
    item,
    response,
    *,
    on_stream_event=None,
) -> tuple[Any, str] | None:
    """Compact and retry once only when a typed rejection proved side-effect free."""

    if not _typed_capacity_recovery_is_safe(response):
        return None
    from orchestrator.runtime_cancel import requested_ids

    if item.request_id in requested_ids(runtime):
        return None
    states = getattr(runtime, "_context_compaction_prompt_states", None)
    state = states.get(item.request_id) if isinstance(states, dict) else None
    if not isinstance(state, dict) or state.get("capacity_recovery_attempted"):
        return None
    state["capacity_recovery_attempted"] = True
    if not state.get("inject_memory") or state.get("is_bridge_request"):
        return None

    from orchestrator.context_compaction import (
        coordinator_for,
        estimate_target_overhead_tokens,
        estimate_tokens,
        install_history_section,
        resolve_target_capacity,
    )

    session_workspace_value = str(state.get("session_workspace") or "").strip()
    session_workspace = Path(session_workspace_value) if session_workspace_value else None
    working_memory_store = runtime_session.session_memory_store(runtime, item)
    coordinator = coordinator_for(
        runtime,
        request_ref=item.request_id,
        workspace_dir=session_workspace,
        memory_store=working_memory_store,
    )
    outcome = await coordinator.compact(
        trigger="typed_provider_capacity_rejection",
        request_ref=item.request_id,
        force=True,
    )
    if not outcome.changed:
        runtime.logger.warning(
            "Typed context-capacity recovery could not compact request=%s status=%s code=%s",
            item.request_id,
            outcome.status,
            outcome.code,
        )
        return None

    base_sections = list(state.get("base_extra_sections") or [])
    sections, _snapshot = install_history_section(
        runtime,
        base_sections,
        cross_session_entries=list(
            state.get("cross_session_timeline_entries") or []
        ),
        primary_timeline_entries=state.get("primary_timeline_entries"),
        workspace_dir=session_workspace,
        memory_store=working_memory_store,
    )
    builder = runtime.context_assembler.build_prompt_payload
    kwargs = {
        "extra_sections": sections,
        "inject_memory": True,
        "incremental": False,
    }
    if "context_profile" in inspect.signature(builder).parameters:
        kwargs["context_profile"] = state.get("context_profile")
    if (
        state.get("primary_timeline_entries") is not None
        and "recent_exchanges" in inspect.signature(builder).parameters
    ):
        kwargs["recent_exchanges"] = list(
            state.get("primary_timeline_entries") or []
        )
    payload = builder(
        str(state.get("effective_prompt") or item.prompt),
        runtime.config.active_backend,
        **kwargs,
    )
    retry_prompt = str(payload["final_prompt"])
    runtime._last_prompt_audit = dict(payload.get("audit") or {})
    retry_tokens = estimate_tokens(retry_prompt)
    previous_tokens = int(state.get("prompt_tokens") or estimate_tokens(state.get("final_prompt") or ""))
    if retry_tokens >= previous_tokens:
        runtime.logger.warning(
            "Typed context-capacity recovery aborted because effective prompt did not shrink: "
            "request=%s before=%s after=%s",
            item.request_id,
            previous_tokens,
            retry_tokens,
        )
        return None
    target = resolve_target_capacity(runtime)
    target_overhead_tokens = estimate_target_overhead_tokens(runtime)
    if (
        target is not None
        and retry_tokens
        + target_overhead_tokens
        + target.response_headroom_tokens
        > target.context_window_tokens
    ):
        runtime.logger.warning(
            "Typed context-capacity recovery remains above declared capacity: "
            "request=%s tokens=%s capacity=%s",
            item.request_id,
            retry_tokens,
            target.context_window_tokens,
        )
        return None

    runtime.logger.warning(
        "Retrying one side-effect-free HER v2 request after typed capacity recovery: "
        "request=%s compaction=%s before=%s after=%s",
        item.request_id,
        outcome.compaction_id,
        previous_tokens,
        retry_tokens,
    )
    _canonical_record(
        runtime,
        "provider_request",
        {
            "engine": runtime.config.active_backend,
            "effective_user_prompt": str(state.get("effective_prompt") or item.prompt),
            "final_prompt": retry_prompt,
            "pcm_envelope": payload.get("envelope"),
            "prompt_audit": payload.get("audit"),
            "incremental": False,
            "retry": {
                "kind": "typed_context_capacity_recovery",
                "compaction_id": outcome.compaction_id,
                "previous_tokens": previous_tokens,
                "retry_tokens": retry_tokens,
            },
        },
        request_id=item.request_id,
        provenance={"source": "hashi_pcm_assembler", "retry": True},
    )
    runtime.is_generating = True
    try:
        retry_response = await _await_targeted_generation(
            runtime, item.request_id,
            runtime.backend_manager.generate_response(
                retry_prompt, item.request_id, is_retry=True,
                silent=item.silent, on_stream_event=on_stream_event,
            ),
        )
    finally:
        runtime.is_generating = False
        _flush_canonical_stream_callback(
            on_stream_event, reason="capacity_recovery_request_end"
        )
    state["final_prompt"] = retry_prompt
    state["prompt_tokens"] = retry_tokens
    request_tokens = getattr(runtime, "_context_compaction_prompt_tokens", None)
    if isinstance(request_tokens, dict):
        request_tokens[item.request_id] = retry_tokens
    return retry_response, retry_prompt


def is_safe_voice_discard(response: Any) -> bool:
    return (
        not bool(getattr(response, "is_success", False))
        and getattr(response, "stop_reason", None) in {
            "safe_voice_discarded", "safe_voice_kept_as_draft"
        }
        and not getattr(response, "error", None)
        and not getattr(response, "error_code", None)
    )


async def handle_safe_voice_discard(
    runtime: Any, item: Any, *, reason: str = "safe_voice_discarded"
) -> None:
    """Commit the already recorded decision without producing an error reply."""
    await runtime_delivery_order.wait_for_turn(runtime, item.request_id)
    await runtime._notify_request_listeners(
        item.request_id,
        {
            "request_id": item.request_id,
            "success": False,
            "text": None,
            "source": item.source,
            "summary": item.summary,
            "interrupted": True,
            "interrupt_reason": reason,
        },
    )
    runtime._log_maintenance(item, reason)


async def handle_backend_error(
    runtime,
    item,
    response,
    *,
    queued_at: datetime,
    queue_wait_s: float,
    backend_elapsed_s: float,
    user_interrupt_reason: str | None = None,
    queued_monotonic: float | None = None,
) -> None:
    await runtime_delivery_order.wait_for_turn(runtime, item.request_id)
    observe_terminal_response(runtime, item, response)
    err_msg = response.error or "Unknown error"
    failure_fields = backend_failure_fields(response)
    diagnostic_fields = backend_diagnostic_fields(response)
    # /stop, /steer, and /retry intentionally kill the backend process
    # (e.g. exit -9 / SIGKILL).
    # That is expected course-correction, not a backend failure — never show ❌ Backend error.
    if not user_interrupt_reason:
        from orchestrator.runtime_control import consume_user_interrupt

        user_interrupt_reason = consume_user_interrupt(runtime, getattr(item, "request_id", None))

    if user_interrupt_reason:
        soft_msg = f"Interrupted by {user_interrupt_reason}"
        runtime.logger.info(
            f"Suppressed backend exit for {item.request_id} "
            f"(reason={user_interrupt_reason}, backend={runtime.config.active_backend}, "
            f"source={item.source}): {err_msg}"
        )
        if runtime._should_buffer_during_transfer(item.request_id):
            runtime._record_suppressed_transfer_result(item, success=False, error=soft_msg)
        await runtime._notify_request_listeners(
            item.request_id,
            {
                "request_id": item.request_id,
                "success": False,
                "text": None,
                "error": soft_msg,
                "source": item.source,
                "summary": item.summary,
                "interrupted": True,
                "interrupt_reason": user_interrupt_reason,
                **request_context_warning_fields(runtime, item.request_id),
            },
        )
        runtime._log_maintenance(
            item,
            "user_interrupt",
            reason=user_interrupt_reason,
            error_excerpt=_safe_excerpt(err_msg, 200),
            queue_wait_s=queue_wait_s,
            backend_elapsed_s=backend_elapsed_s,
        )
        runtime_cross_session.record_turn_result(
            runtime,
            item,
            response=response,
            error=soft_msg,
            delivered=False,
            completion_path="foreground",
        )
        return

    from orchestrator import network_auto_resume

    failure_diagnostics = backend_failure_diagnostics(response)
    await network_auto_resume.arm(
        runtime, item, failure_fields, failure_diagnostics=failure_diagnostics
    )
    runtime._mark_error(err_msg)
    runtime.error_logger.error(
        "Flex Backend error for %s (%s, source=%s, code=%s, retryable=%s, "
        "status=%s, provider_request_id=%s, side_effects=%s): %s",
        item.request_id,
        runtime.config.active_backend,
        item.source,
        failure_fields.get("error_code") or "untyped",
        failure_fields.get("error_retryable"),
        failure_fields.get("http_status"),
        failure_fields.get("provider_request_id") or "none",
        failure_fields.get("side_effects_possible", False),
        err_msg,
    )
    if failure_diagnostics:
        runtime.error_logger.error(
            "Backend failure diagnostics for %s: %s",
            item.request_id,
            json.dumps(
                failure_diagnostics,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
        )
    effect_reconciliation = await reconcile_backend_effects(runtime, item, response)
    if runtime._should_buffer_during_transfer(item.request_id):
        runtime._record_suppressed_transfer_result(item, success=False, error=err_msg)
    from orchestrator.runtime_delivery import build_public_failure
    from orchestrator.flexible_backend_registry import public_backend_engine
    failure_context = {**failure_fields, **diagnostic_fields,
        'backend':public_backend_engine(runtime.config.active_backend),
        **({'effect_reconciliation':effect_reconciliation} if effect_reconciliation else {})}
    failure_context['public_failure'] = build_public_failure(runtime.config.active_backend, err_msg,
        locale=ui_language.preferred_locale(runtime, actor_id=getattr(item, 'owner_id', None) or item.chat_id),
        error_context=failure_context)
    await runtime._notify_request_listeners(
        item.request_id,
        {
            "request_id": item.request_id,
            "success": False,
            "text": None,
            "error": err_msg,
            "source": item.source,
            "summary": item.summary,
            **failure_fields,
            **({"effect_reconciliation": effect_reconciliation} if effect_reconciliation else {}),
            **diagnostic_fields,
            'public_failure':failure_context['public_failure'],
            **request_context_warning_fields(runtime, item.request_id),
        },
    )
    # Silent suppresses routine success chatter, never a concrete terminal
    # failure for a request that has a user delivery target. Provider/model
    # failures must not disappear merely because the originating job was
    # scheduled or otherwise marked silent.
    if item.silent and not item.deliver_to_telegram:
        runtime_cross_session.record_turn_result(
            runtime,
            item,
            response=response,
            error=err_msg,
            delivered=False,
            completion_path="foreground",
        )
        return
    if runtime._should_retry_codex_scheduler_failure(item, err_msg):
        runtime._schedule_codex_scheduler_retry(item)
    if not item.deliver_to_telegram:
        runtime_cross_session.record_turn_result(
            runtime,
            item,
            response=response,
            error=err_msg,
            delivered=False,
            completion_path="foreground",
        )
        return
    if runtime._should_buffer_during_transfer(item.request_id):
        runtime_cross_session.record_turn_result(
            runtime,
            item,
            response=response,
            error=err_msg,
            delivered=False,
            completion_path="foreground",
        )
        return
    try:
        send_elapsed_s, chunk_count = await runtime.send_long_message(
            chat_id=item.chat_id,
            text=err_msg,
            request_id=item.request_id,
            purpose="error",
            error_context=failure_context,
            frontend_outbox=True,
            **({"frontend_owner_id": item.owner_id}
               if str(getattr(item, "owner_id", "") or "").startswith("telegram-user:")
               else {}),
        )
    except asyncio.CancelledError:
        raise
    except Exception as delivery_exc:
        # The backend terminal was already persisted above. A connector failure
        # is secondary and must not escape into RUNTIME_EXCEPTION closeout.
        runtime.error_logger.error(
            "Backend error delivery failed for %s (primary_code=%s, delivery=%s): %s",
            item.request_id, failure_fields.get("error_code") or "untyped",
            type(delivery_exc).__name__, _safe_excerpt(str(delivery_exc), 300),
        )
        runtime._log_maintenance(
            item, "send_error_failed", primary_error_code=failure_fields.get("error_code"),
            delivery_error_type=type(delivery_exc).__name__,
            delivery_error_excerpt=_safe_excerpt(str(delivery_exc), 300),
        )
        runtime_cross_session.record_turn_result(
            runtime, item, response=response, error=err_msg,
            delivered=False, completion_path="foreground",
        )
        return
    total_elapsed_s = (
        max(0.0, time.monotonic() - queued_monotonic)
        if queued_monotonic is not None
        else max(0.0, (datetime.now() - queued_at).total_seconds())
    )
    runtime.logger.info(
        f"Completed {item.request_id} error delivery via {runtime.config.active_backend} "
        f"(queue_wait_s={queue_wait_s:.2f}, backend_s={backend_elapsed_s:.2f}, "
        f"telegram_send_s={send_elapsed_s:.2f}, total_s={total_elapsed_s:.2f}, "
        f"chunks={chunk_count})"
    )
    runtime._log_maintenance(item, "send_error", error_excerpt=_safe_excerpt(err_msg, 200))
    runtime_cross_session.record_turn_result(
        runtime,
        item,
        response=response,
        error=err_msg,
        delivered=chunk_count > 0,
        completion_path="foreground",
    )


async def _route_hchat_reply_with_receipt(runtime, item, response_text: str) -> bool:
    """Dispatch an HChat or Exchange reply through the standard FC adapter."""

    route = _typed_run_delivery_route(item)
    connector_surface = None
    destination = None
    if isinstance(route, Mapping):
        from orchestrator.frontend_delivery import route_destination

        for candidate in ("exchange", "hchat"):
            selected = route_destination(route, candidate)
            if selected is not None:
                connector_surface = candidate
                destination = selected
                break
        if destination is None:
            # Remote has its own authenticated connection owner, which claims
            # the same standard Run event in ProtocolManager.
            return False

    claim_result = None
    if destination is not None and connector_surface is not None:
        claim_result = runtime_session.claim_run_delivery_outbox(
            runtime,
            request_id=str(getattr(item, "request_id", "")),
            surface=connector_surface,
            channel_key=str(destination["channel_key"]),
            worker_id=(
                f"fc-{connector_surface}-{getattr(runtime, 'name', 'agent')}-"
                f"{getattr(item, 'request_id', 'unknown')}"
            ),
        )
        if claim_result is not None and claim_result.get("state") != "claimed":
            return False

    captured: dict[str, Any] = {}
    if isinstance(claim_result, Mapping) and claim_result.get("state") == "claimed":
        from orchestrator.frontend_dispatch import (
            FrontendDispatcher,
            OutcomeConnectorAdapter,
        )
        from orchestrator.frontend_projection import render_event_to_plain_text

        async def send_standard_event(event, *, endpoint_id):
            del endpoint_id
            semantic_text = render_event_to_plain_text(event)
            if not semantic_text:
                raise ValueError("standard frontend event has no reply text")
            result = await runtime._hchat_route_reply(item, semantic_text)
            if isinstance(result, Mapping):
                captured.update(result)
            return result

        dispatcher = FrontendDispatcher(
            runtime,
            worker_id=(
                f"fc-{connector_surface}-{getattr(runtime, 'name', 'agent')}-"
                f"{getattr(item, 'request_id', 'unknown')}"
            ),
            adapters={
                str(connector_surface): OutcomeConnectorAdapter(
                    str(connector_surface), send_standard_event
                )
            },
        )
        dispatch_result = await dispatcher.dispatch_claimed_task(
            claim_result["claim"],
            session_id=str(claim_result["session_id"]),
            owner_id=runtime_session.owner_id(runtime),
        )
        if not captured and dispatch_result.get("status") == "unknown":
            captured.update(
                {
                    "attempted": True,
                    "delivered": False,
                    "state": "unknown",
                    "surface": connector_surface,
                    "channel_key": str(destination["channel_key"]),
                    "transport": connector_surface,
                    "disposition": "connector_outcome_unknown",
                }
            )
        outcome: Mapping[str, Any] = captured
    else:
        # Legacy non-Session calls keep their compatibility adapter. Canonical
        # Runs always take the claimed standard Event path above.
        raw_outcome = await runtime._hchat_route_reply(item, response_text)
        outcome = raw_outcome if isinstance(raw_outcome, Mapping) else {}

    if not outcome.get("attempted"):
        return False
    runtime_session.record_assistant_delivery(
        runtime,
        item,
        delivered=bool(outcome.get("delivered")),
        assistant_text=response_text,
        transport=str(outcome.get("transport") or connector_surface or "hchat"),
        completion_path="foreground",
        disposition=str(outcome.get("disposition") or "transport_returned_no_receipt"),
        surface=str(outcome.get("surface") or connector_surface or "hchat"),
        channel_key=str(outcome.get("channel_key") or "default"),
        outcome_state=str(outcome.get("state") or "") or None,
    )
    return bool(outcome.get("delivered"))


def _typed_run_delivery_route(item) -> dict[str, Any] | None:
    metadata = getattr(item, "request_metadata", None)
    if isinstance(metadata, Mapping):
        from orchestrator.frontend_delivery import (
            RUN_DELIVERY_ROUTE_METADATA_KEY,
            normalize_run_delivery_route,
        )

        if RUN_DELIVERY_ROUTE_METADATA_KEY in metadata:
            return normalize_run_delivery_route(
                metadata.get(RUN_DELIVERY_ROUTE_METADATA_KEY)
            )
    return None


def _canonical_run_has_media(runtime, item) -> bool:
    """Read the committed final Message instead of inferring media from text."""

    store = getattr(runtime, "session_store", None)
    session_id = str(getattr(item, "session_id", "") or "").strip()
    request_id = str(getattr(item, "request_id", "") or "").strip()
    item_owner_id = str(getattr(item, "owner_id", "") or "").strip()
    if store is None or not session_id or not request_id:
        return False
    try:
        owner = item_owner_id or runtime_session.owner_id(runtime)
        run = store.get_run_by_request(request_id, owner_id=owner)
        message_id = str(run.get("final_message_id") or "").strip()
        if not message_id:
            return False
        message = store.get_message(
            message_id,
            session_id=session_id,
            owner_id=owner,
        )
    except Exception:
        return False
    return any(
        isinstance(part, Mapping)
        and str(part.get("type") or "").strip().casefold()
        in {"attachment", "media", "audio"}
        for part in message.get("content") or ()
    )


def _run_delivery_primary_surface(item) -> str:
    try:
        route = _typed_run_delivery_route(item)
    except ValueError:
        return "invalid"
    primary = route.get("primary") if isinstance(route, Mapping) else None
    if isinstance(primary, Mapping):
        return str(primary.get("surface") or "").strip().casefold()
    # Archived queued items predate the typed route and reached this delivery
    # path only because Telegram was their primary transport.
    return "telegram"


async def _publish_post_final_presentations(
    runtime,
    item,
    response,
    *,
    queued_at: datetime,
    queued_monotonic: float | None,
) -> None:
    """Commit request-local meter and HER cards after the canonical final."""

    stage_timings_s = _her_v2_stage_timings_s(response)
    send_meter_cost_tail = getattr(runtime, "_send_meter_cost_tail", None)
    if callable(send_meter_cost_tail):
        meter_elapsed_s = (
            max(0.0, time.monotonic() - queued_monotonic)
            if queued_monotonic is not None
            else max(0.0, (datetime.now() - queued_at).total_seconds())
        )
        await send_meter_cost_tail(
            item,
            total_elapsed_s=meter_elapsed_s,
            stage_timings_s=stage_timings_s,
        )
    send_herv2_card = getattr(runtime, "_send_herv2_card", None)
    if callable(send_herv2_card):
        await send_herv2_card(
            item,
            response=response,
            stage_timings_s=stage_timings_s,
        )


async def handle_success_delivery(
    runtime,
    item,
    response,
    *,
    visible_text: str,
    is_bridge_request: bool,
    session_reset_source: str,
    queued_at: datetime,
    queue_wait_s: float,
    backend_elapsed_s: float,
    answer_stream_state: StreamedAnswerState | None = None,
    her_message_router=None,
    queued_monotonic: float | None = None,
) -> None:
    await runtime_delivery_order.wait_for_turn(runtime, item.request_id)
    runtime_retry.clear_completed_interrupted_task(runtime, item)
    if runtime._should_buffer_during_transfer(item.request_id):
        if answer_stream_state is not None and answer_stream_state.placeholder is not None:
            try:
                await runtime.app.bot.delete_message(
                    chat_id=item.chat_id,
                    message_id=answer_stream_state.placeholder.message_id,
                )
            except Exception:
                pass
        runtime._record_suppressed_transfer_result(item, success=True, text=visible_text)
        runtime_cross_session.record_turn_result(
            runtime,
            item,
            assistant_text=visible_text,
            response=response,
            delivered=False,
            completion_path="foreground",
        )
        await record_her_v2_transport_receipt(
            runtime,
            item,
            response,
            delivered=False,
            disposition="buffered_during_transfer",
        )
        return
    runtime_retry.remember_output(runtime, item, visible_text)
    persist_success_memory(
        runtime,
        item,
        response,
        visible_text=visible_text,
        is_bridge_request=is_bridge_request,
        session_reset_source=session_reset_source,
    )
    if not item.deliver_to_telegram or not telegram_mirror_allowed_for_run(
        runtime, item.request_id
    ):
        hchat_delivered = await _route_hchat_reply_with_receipt(
            runtime, item, visible_text
        )
        runtime_cross_session.record_turn_result(
            runtime,
            item,
            assistant_text=visible_text,
            response=response,
            delivered=hchat_delivered,
            completion_path="foreground",
        )
        await record_her_v2_transport_receipt(
            runtime,
            item,
            response,
            delivered=hchat_delivered,
            disposition=(
                "alternate_connector_delivered"
                if hchat_delivered
                else "telegram_delivery_not_requested"
            ),
        )
        await _publish_post_final_presentations(
            runtime,
            item,
            response,
            queued_at=queued_at,
            queued_monotonic=queued_monotonic,
        )
        return

    response_text = visible_text
    from orchestrator.native_audio_delivery import (
        audio_parts,
        native_reply_content_policy,
        send_native_audio_parts,
    )

    from orchestrator.frontend_call.context import is_call_request

    # Call owns synthesis and in-call playback using its frozen media profile.
    # Ordinary voice preferences must not create a second audio reply/mirror.
    call_reply = is_call_request(item)
    native_parts = [] if call_reply else audio_parts(getattr(response, "content", ()))
    native_policy = "text_only" if call_reply else native_reply_content_policy(runtime, item)
    response_text = normalize_user_visible_paths(response_text)
    _print_final_response(runtime.name, response_text)
    her_delivery = _her_v2_delivery_metadata(response)
    delivered_at_initial_resolution = bool(
        her_delivery.get("final_already_delivered")
    )
    canonical_media_delivery = _canonical_run_has_media(runtime, item)
    native_delivery_task = None
    native_delivery_attempted = bool(
        native_parts
        and native_policy != "text_only"
        and not delivered_at_initial_resolution
        and not canonical_media_delivery
    )
    if native_delivery_attempted:
        native_delivery_task = asyncio.create_task(
            send_native_audio_parts(
                runtime,
                item,
                getattr(response, "content", ()),
                purpose="native_audio_final",
            )
        )
    delivery_text = "" if native_policy == "audio_only" and native_parts else response_text
    receipt_disposition = "transport_returned_no_receipt"
    try:
        typed_route = _typed_run_delivery_route(item)
        if typed_route is not None:
            from orchestrator.frontend_delivery import route_destination

            telegram_destination = route_destination(typed_route, "telegram")
            if (
                telegram_destination is None
                or telegram_destination["channel_key"] != str(item.chat_id)
            ):
                raise RuntimeError("frozen Telegram delivery route mismatch")
        if delivered_at_initial_resolution:
            stream_finalization = StreamFinalization(
                streamed=False,
                final_delivered=True,
                fallback_required=False,
            )
            send_elapsed_s, chunk_count = 0.0, 0
            receipt_disposition = "initial_resolution_delivered"
        else:
            if delivery_text or canonical_media_delivery:
                stream_finalization = await finalize_streamed_answer(
                    runtime,
                    item,
                    stream_state=answer_stream_state,
                    final_text=delivery_text,
                )
            else:
                stream_finalization = StreamFinalization(
                    streamed=False,
                    final_delivered=False,
                    fallback_required=False,
                )
            if stream_finalization.final_delivered:
                send_elapsed_s = 0.0
                chunk_count = 1 + stream_finalization.continuation_chunks_sent
                receipt_disposition = "stream_final_promoted"
            elif stream_finalization.fallback_required:
                send_elapsed_s, chunk_count = await runtime.send_long_message(
                    chat_id=item.chat_id,
                    text=delivery_text,
                    request_id=item.request_id,
                    purpose="response",
                    frontend_outbox=True,
                    include_canonical_text=native_policy != "audio_only",
                    **({"frontend_owner_id": item.owner_id}
                       if str(getattr(item, "owner_id", "") or "").startswith("telegram-user:")
                       else {}),
                )
                receipt_disposition = (
                    "transport_delivered"
                    if chunk_count > 0
                    else "transport_returned_no_receipt"
                )
            else:
                send_elapsed_s, chunk_count = 0.0, 0
                receipt_disposition = (
                    "stream_finalization_failed"
                    if stream_finalization.error
                    else "transport_not_attempted"
                )
    except Exception as exc:
        if native_delivery_task is not None:
            native_delivery_task.cancel()
            await asyncio.gather(native_delivery_task, return_exceptions=True)
        await record_her_v2_transport_receipt(
            runtime,
            item,
            response,
            delivered=False,
            disposition="transport_exception",
            error_type=type(exc).__name__,
        )
        runtime_session.record_assistant_delivery(
            runtime,
            item,
            delivered=False,
            assistant_text=response_text,
            transport="telegram",
            completion_path="foreground",
            disposition="transport_exception",
            surface="telegram",
            channel_key=str(item.chat_id),
        )
        primary_surface = _run_delivery_primary_surface(item)
        if primary_surface == "telegram":
            raise
        hchat_delivered = await _route_hchat_reply_with_receipt(
            runtime, item, response_text
        )
        runtime_cross_session.record_turn_result(
            runtime,
            item,
            assistant_text=response_text,
            response=response,
            delivered=hchat_delivered,
            completion_path="foreground",
        )
        runtime.logger.warning(
            "Telegram mirror failed for %s; preserved primary %s route (%s)",
            item.request_id,
            primary_surface,
            type(exc).__name__,
        )
        return
    native_delivered = False
    native_delivery_error = None
    if canonical_media_delivery and native_parts and chunk_count > 0:
        native_delivered = True
    if native_delivery_task is not None:
        try:
            native_delivered = bool(await native_delivery_task)
        except Exception as exc:
            native_delivery_error = exc
            runtime.logger.warning(
                "Native audio final delivery failed: request=%s error_type=%s",
                item.request_id,
                type(exc).__name__,
            )
    if native_delivery_attempted and not native_delivered:
        warning_text = (
            "Native audio delivery was unavailable; HASHI is using the local "
            "text-to-speech fallback."
        )
        try:
            await runtime._send_text(
                item.chat_id,
                warning_text,
                _request_id=item.request_id,
                _purpose="native_audio_fallback_warning",
            )
        except Exception:
            await runtime.send_long_message(
                item.chat_id,
                warning_text,
                request_id=item.request_id,
                purpose="native_audio_fallback_warning",
            )
        if response_text:
            native_delivered = bool(
                await runtime._send_voice_reply(
                    item.chat_id,
                    response_text,
                    item.request_id,
                    force=True,
                )
            )
        receipt_disposition = (
            "native_audio_fallback_delivered"
            if native_delivered
            else "native_audio_fallback_failed"
        )
    final_delivered = bool(
        delivered_at_initial_resolution
        or stream_finalization.final_delivered
        or (stream_finalization.fallback_required and chunk_count > 0)
        or native_delivered
    )
    await record_her_v2_transport_receipt(
        runtime,
        item,
        response,
        delivered=final_delivered,
        disposition=receipt_disposition,
        chunk_count=chunk_count + int(native_delivered),
        error_type=(
            type(native_delivery_error).__name__
            if native_delivery_error is not None
            else ""
        ),
    )
    runtime_session.record_assistant_delivery(
        runtime,
        item,
        delivered=final_delivered,
        assistant_text=response_text,
        transport="telegram",
        completion_path="foreground",
        disposition=receipt_disposition,
        surface="telegram",
        channel_key=str(item.chat_id),
    )
    hchat_delivered = await _route_hchat_reply_with_receipt(
        runtime, item, response_text
    )
    runtime_cross_session.record_turn_result(
        runtime,
        item,
        assistant_text=response_text,
        response=response,
        delivered=bool(final_delivered or hchat_delivered),
        completion_path="foreground",
    )
    if (
        not native_parts and not call_reply
        and telegram_mirror_allowed_for_run(runtime, item.request_id)
    ):
        request_metadata = getattr(item, "request_metadata", None)
        voice_origin = bool(
            isinstance(request_metadata, Mapping)
            and request_metadata.get("voice_origin")
        )
        raw_response_metadata = getattr(response, "stream_metadata", None)
        response_metadata = (
            raw_response_metadata
            if isinstance(raw_response_metadata, Mapping)
            else {}
        )
        native_fallback = bool(response_metadata.get("native_audio_fallback"))
        manager = getattr(runtime, "voice_manager", None)
        native_enabled = getattr(manager, "native_audio_enabled", None)
        force_voice = bool(
            native_fallback
            or (
                voice_origin
                and callable(native_enabled)
                and native_enabled()
            )
        )
        if force_voice:
            await runtime._send_voice_reply(
                item.chat_id,
                response_text,
                item.request_id,
                force=True,
            )
        else:
            await runtime._send_voice_reply(
                item.chat_id, response_text, item.request_id
            )
    if final_delivered or (
        _run_delivery_primary_surface(item) != "telegram"
        and not telegram_mirror_allowed_for_run(runtime, item.request_id)
    ):
        await _publish_post_final_presentations(
            runtime,
            item,
            response,
            queued_at=queued_at,
            queued_monotonic=queued_monotonic,
        )
    total_elapsed_s = (
        max(0.0, time.monotonic() - queued_monotonic)
        if queued_monotonic is not None
        else max(0.0, (datetime.now() - queued_at).total_seconds())
    )
    runtime.logger.info(
        f"Completed {item.request_id} delivery via {runtime.config.active_backend} "
        f"(queue_wait_s={queue_wait_s:.2f}, backend_s={backend_elapsed_s:.2f}, "
        f"telegram_send_s={send_elapsed_s:.2f}, total_s={total_elapsed_s:.2f}, "
        f"chunks={chunk_count})"
    )
    runtime._log_maintenance(item, "send_success", text_len=len(response_text or ""))
# HASHI-Fingerprint: hfp_1f03d17694684fe18310640df6a5aea7
