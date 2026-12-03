"""Replaceable HER v2 stage and HASHI boundary interfaces."""

from __future__ import annotations

import asyncio
import re
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from .config import ProviderProfile
from .models import DeliveryRecord, StageRequest, StageResponse, TerminalState


class ProviderFailureCode(str, Enum):
    PROVIDER_UNKNOWN = "PROVIDER_UNKNOWN"
    PROVIDER_CONFIGURATION_ERROR = "PROVIDER_CONFIGURATION_ERROR"
    PROVIDER_BAD_REQUEST = "PROVIDER_BAD_REQUEST"
    PROVIDER_AUTHENTICATION_FAILED = "PROVIDER_AUTHENTICATION_FAILED"
    PROVIDER_PERMISSION_DENIED = "PROVIDER_PERMISSION_DENIED"
    PROVIDER_REQUEST_TIMEOUT = "PROVIDER_REQUEST_TIMEOUT"
    PROVIDER_RATE_LIMITED = "PROVIDER_RATE_LIMITED"
    PROVIDER_CAPACITY_UNAVAILABLE = "PROVIDER_CAPACITY_UNAVAILABLE"
    PROVIDER_CAPACITY_PROBE_INVALID = "PROVIDER_CAPACITY_PROBE_INVALID"
    PROVIDER_QUOTA_EXHAUSTED = "PROVIDER_QUOTA_EXHAUSTED"
    PROVIDER_MODEL_UNAVAILABLE = "PROVIDER_MODEL_UNAVAILABLE"
    PROVIDER_SAFETY_REJECTED = "PROVIDER_SAFETY_REJECTED"
    PROVIDER_SERVER_ERROR = "PROVIDER_SERVER_ERROR"
    PROVIDER_CONNECTION_FAILED = "PROVIDER_CONNECTION_FAILED"
    PROVIDER_TLS_ERROR = "PROVIDER_TLS_ERROR"
    PROVIDER_RESPONSE_START_TIMEOUT = "PROVIDER_RESPONSE_START_TIMEOUT"
    PROVIDER_INCOMPLETE_STREAM = "PROVIDER_INCOMPLETE_STREAM"
    PROVIDER_INCOMPLETE_STREAM_TIMEOUT = "PROVIDER_INCOMPLETE_STREAM_TIMEOUT"
    PROVIDER_REASONING_ONLY_TIMEOUT = "PROVIDER_REASONING_ONLY_TIMEOUT"
    PROVIDER_STREAM_IDLE_TIMEOUT = "PROVIDER_STREAM_IDLE_TIMEOUT"
    PROVIDER_EMPTY_RESPONSE = "PROVIDER_EMPTY_RESPONSE"
    PROVIDER_MODALITY_UNSUPPORTED = "PROVIDER_MODALITY_UNSUPPORTED"
    MODEL_MODALITY_UNSUPPORTED = "MODEL_MODALITY_UNSUPPORTED"
    MODEL_CAPABILITY_UNKNOWN = "MODEL_CAPABILITY_UNKNOWN"
    ADAPTER_MEDIA_ROUTE_UNIMPLEMENTED = "ADAPTER_MEDIA_ROUTE_UNIMPLEMENTED"
    MEDIA_POLICY_BLOCKED = "MEDIA_POLICY_BLOCKED"
    MEDIA_FALLBACK_UNAVAILABLE = "MEDIA_FALLBACK_UNAVAILABLE"
    INPUT_MODALITY_CONVERSION_FAILED = "INPUT_MODALITY_CONVERSION_FAILED"
    INVALID_MULTIMODAL_CONTENT = "INVALID_MULTIMODAL_CONTENT"
    INLINE_MEDIA_PERSISTENCE_FORBIDDEN = "INLINE_MEDIA_PERSISTENCE_FORBIDDEN"
    MEDIA_PATH_NOT_AUTHORIZED = "MEDIA_PATH_NOT_AUTHORIZED"
    MEDIA_UNAVAILABLE = "MEDIA_UNAVAILABLE"
    MEDIA_INTEGRITY_CHANGED = "MEDIA_INTEGRITY_CHANGED"
    MEDIA_SIGNATURE_MISMATCH = "MEDIA_SIGNATURE_MISMATCH"
    MEDIA_SIGNATURE_UNVERIFIED = "MEDIA_SIGNATURE_UNVERIFIED"
    MEDIA_LIMIT_EXCEEDED = "MEDIA_LIMIT_EXCEEDED"
    MEDIA_TRANSPORT_UNSUPPORTED = "MEDIA_TRANSPORT_UNSUPPORTED"
    DUPLICATE_MEDIA_REFERENCE = "DUPLICATE_MEDIA_REFERENCE"
    STRUCTURED_OUTPUT_INVALID = "STRUCTURED_OUTPUT_INVALID"
    REPLAY_SAFETY_UNPROVEN = "REPLAY_SAFETY_UNPROVEN"
    SIDE_EFFECT_REPLAY_BLOCKED = "SIDE_EFFECT_REPLAY_BLOCKED"
    AUDIT_PERSISTENCE_FAILURE = "AUDIT_PERSISTENCE_FAILURE"


_SECRET_ERROR_PATTERNS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret)\s*[:=]\s*)[^\s,;]+"),
)


def sanitise_provider_error(value: object, *, limit: int = 1200) -> str:
    text = " ".join(str(value or "").split())
    for pattern in _SECRET_ERROR_PATTERNS:
        text = pattern.sub(r"\1[REDACTED]", text)
    return text[: max(1, int(limit))]


class StageInvocationError(RuntimeError):
    """Typed provider/stage failure preserved through retry and audit."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        code: ProviderFailureCode | str = ProviderFailureCode.PROVIDER_UNKNOWN,
        human_description: str = "",
        http_status: int | None = None,
        provider_request_id: str = "",
        retry_after_s: float | None = None,
        side_effects_possible: bool = False,
        details: Mapping[str, Any] | None = None,
        attempts: int = 1,
    ):
        safe_message = sanitise_provider_error(message)
        super().__init__(safe_message)
        self.retryable = bool(retryable)
        try:
            self.code = (
                code
                if isinstance(code, ProviderFailureCode)
                else ProviderFailureCode(str(code))
            )
        except ValueError:
            # An Adapter's explicit stable code is already a classification,
            # even when an independently replaceable Adapter is newer than
            # this enum. Preserve well-formed wire codes losslessly; only an
            # absent or malformed classification becomes PROVIDER_UNKNOWN.
            raw_code = str(code or "")
            self.code = (
                raw_code
                if re.fullmatch(r"[A-Z][A-Z0-9_]{2,95}", raw_code)
                else ProviderFailureCode.PROVIDER_UNKNOWN
            )
        self.human_description = sanitise_provider_error(
            human_description or safe_message,
            limit=600,
        )
        self.http_status = int(http_status) if http_status is not None else None
        self.provider_request_id = sanitise_provider_error(
            provider_request_id, limit=200
        )
        self.retry_after_s = (
            max(0.0, float(retry_after_s)) if retry_after_s is not None else None
        )
        self.side_effects_possible = bool(side_effects_possible)
        self.details = dict(details or {})
        self.attempts = max(1, int(attempts))

    @property
    def error_code(self) -> str:
        return self.code.value if isinstance(self.code, ProviderFailureCode) else str(self.code)

    def audit_payload(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "error_type": type(self).__name__,
            "error": sanitise_provider_error(self),
            "human_description": self.human_description,
            "retryable": self.retryable,
            "http_status": self.http_status,
            "provider_request_id": self.provider_request_id or None,
            "retry_after_s": self.retry_after_s,
            "side_effects_possible": self.side_effects_possible,
            "attempts": self.attempts,
            "details": dict(self.details),
        }

    def terminal_copy(
        self,
        message: str,
        *,
        attempts: int,
        code: ProviderFailureCode | None = None,
        human_description: str = "",
        side_effects_possible: bool | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> "StageInvocationError":
        merged_details = dict(self.details)
        merged_details.update(dict(details or {}))
        return StageInvocationError(
            message,
            retryable=False,
            code=code or self.code,
            human_description=human_description or self.human_description,
            http_status=self.http_status,
            provider_request_id=self.provider_request_id,
            retry_after_s=self.retry_after_s,
            side_effects_possible=(
                self.side_effects_possible
                if side_effects_possible is None
                else side_effects_possible
            ),
            details=merged_details,
            attempts=attempts,
        )


class StructuredOutputError(StageInvocationError):
    def __init__(self, message: str, *, retryable: bool = True, **kwargs: Any):
        super().__init__(
            message,
            retryable=retryable,
            code=ProviderFailureCode.STRUCTURED_OUTPUT_INVALID,
            human_description=(
                "The provider returned an invalid structured response envelope."
            ),
            **kwargs,
        )


class TurnStopped(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(f"HER v2 turn stopped: {reason}")
        self.reason = reason


class StageProvider(Protocol):
    async def resolve_stage_modalities(
        self, profile: ProviderProfile
    ) -> Mapping[str, Any]: ...

    async def materialize_text_audio(
        self,
        *,
        text: str,
        turn_id: str,
        request_ref: str,
    ) -> Mapping[str, Any]: ...

    async def cleanup_text_audio(self) -> None: ...

    async def invoke(
        self, profile: ProviderProfile, request: StageRequest
    ) -> StageResponse: ...


@dataclass(frozen=True)
class DeliveryReceipt:
    """Transport acknowledgement without conflating acceptance and delivery."""

    accepted: bool
    delivered: bool
    disposition: str


class DeliveryPort(Protocol):
    async def deliver(
        self,
        *,
        kind: str,
        text: str,
        event_id: str,
        required: bool = False,
        phase: str = "",
        provenance: str = "",
        detail: str = "",
        delivery_id: str = "",
        content: tuple[Mapping[str, Any], ...] = (),
    ) -> bool | DeliveryReceipt: ...

    async def resolve_initial(
        self,
        *,
        resolution: str,
        text: str,
        target_event_id: str,
        event_id: str,
        delivery_id: str = "",
    ) -> bool | DeliveryReceipt: ...

    async def deliver_activity(
        self,
        *,
        kind: str,
        text: str,
        event_id: str,
        phase: str,
        metadata: Mapping[str, Any],
    ) -> bool: ...


class HabitAdvisor(Protocol):
    async def retrieve(self, *, goal: str, turn_id: str) -> Sequence[str]: ...


class MeditationRunner(Protocol):
    async def meditate(
        self,
        *,
        turn_id: str,
        goal: str,
        summary: str,
        evidence_refs: Sequence[str],
        limitations: Sequence[str],
        terminal_state: TerminalState,
    ) -> None: ...


class DreamMaintainer(Protocol):
    async def maintain(self, *, catalogue_ref: str) -> Sequence[str]: ...


@dataclass
class RecordingDelivery:
    records: list[DeliveryRecord] = field(default_factory=list)
    fail_kinds: set[str] = field(default_factory=set)
    activity_records: list[dict[str, Any]] = field(default_factory=list)

    async def deliver(
        self,
        *,
        kind: str,
        text: str,
        event_id: str,
        required: bool = False,
        phase: str = "",
        provenance: str = "",
        detail: str = "",
        delivery_id: str = "",
        content: tuple[Mapping[str, Any], ...] = (),
    ) -> bool:
        del required, phase, provenance, detail, delivery_id
        if kind in self.fail_kinds:
            return False
        if any(item.event_id == event_id for item in self.records):
            return True
        self.records.append(
            DeliveryRecord(kind=kind, text=text, event_id=event_id, content=content)
        )
        return True

    async def deliver_packaged_commentary(self, commentary: Any) -> bool:
        event_id = str(getattr(commentary, "source_event_id", "") or "")
        text = str(getattr(commentary, "text", "") or "")
        if not event_id or not text:
            return False
        kind = "draft" if getattr(commentary, "draft_response", False) else "commentary"
        if any(item.event_id == event_id for item in self.records):
            return True
        self.records.append(DeliveryRecord(kind=kind, text=text, event_id=event_id))
        return True

    async def deliver_activity(
        self,
        *,
        kind: str,
        text: str,
        event_id: str,
        phase: str,
        metadata: Mapping[str, Any],
    ) -> bool:
        if any(item.get("event_id") == event_id for item in self.activity_records):
            return True
        self.activity_records.append(
            {
                "kind": kind,
                "text": text,
                "event_id": event_id,
                "phase": phase,
                "metadata": dict(metadata),
            }
        )
        return True

    async def resolve_initial(
        self,
        *,
        resolution: str,
        text: str,
        target_event_id: str,
        event_id: str,
        delivery_id: str = "",
    ) -> DeliveryReceipt:
        del event_id, delivery_id
        index = next(
            (
                index
                for index, record in enumerate(self.records)
                if record.event_id == target_event_id
            ),
            None,
        )
        if index is None:
            return DeliveryReceipt(False, False, "provisional_not_found")
        if resolution == "discard":
            self.records.pop(index)
        else:
            kind = resolution
            if resolution == "commentary" and self.records[index].kind != "draft":
                kind = "acknowledgement"
            current = self.records[index]
            self.records[index] = DeliveryRecord(
                kind,
                text,
                target_event_id,
                content=tuple(current.content),
            )
        return DeliveryReceipt(True, True, f"provisional_{resolution}")


@dataclass
class NullHabitAdvisor:
    async def retrieve(self, *, goal: str, turn_id: str) -> Sequence[str]:
        del goal, turn_id
        return ()


@dataclass
class NullMeditationRunner:
    calls: int = 0

    async def meditate(
        self,
        *,
        turn_id: str,
        goal: str,
        summary: str,
        evidence_refs: Sequence[str],
        limitations: Sequence[str],
        terminal_state: TerminalState,
    ) -> None:
        del turn_id, goal, summary, evidence_refs, limitations, terminal_state
        self.calls += 1


@dataclass
class NullDreamMaintainer:
    calls: int = 0

    async def maintain(self, *, catalogue_ref: str) -> Sequence[str]:
        del catalogue_ref
        self.calls += 1
        return ()


# Cancellation still has to unwind its Provider or Tool teardown. The Turn
# ends when this grace is spent: an unfinished teardown keeps its execution
# ownership slot in ``_active_tasks`` instead of holding the Turn open.
CANCELLED_STAGE_TEARDOWN_GRACE_S = 5.0


@dataclass
class TurnControl:
    turn_id: str
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    reason: str = ""
    _active_tasks: set[asyncio.Task] = field(default_factory=set)
    _retire_callbacks: list[Callable[[], None]] = field(
        default_factory=list, repr=False
    )
    _thread_stop_event: threading.Event = field(
        default_factory=threading.Event,
        repr=False,
    )
    _thread_lock: threading.RLock = field(
        default_factory=threading.RLock,
        repr=False,
    )
    _owner_loop: asyncio.AbstractEventLoop | None = field(
        default=None,
        init=False,
        repr=False,
    )

    @property
    def stopped(self) -> bool:
        return self._thread_stop_event.is_set() or self.stop_event.is_set()

    def stop(self, reason: str) -> None:
        """Request cancellation safely from either runtime or control thread."""

        with self._thread_lock:
            self.reason = str(reason or "USER_STOP")
            self._thread_stop_event.set()
            owner_loop = self._owner_loop
        if owner_loop is None or not owner_loop.is_running():
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is owner_loop:
            self._apply_stop()
            return
        try:
            owner_loop.call_soon_threadsafe(self._apply_stop)
        except RuntimeError:
            return

    def _apply_stop(self) -> None:
        self.stop_event.set()
        for task in tuple(self._active_tasks):
            task.cancel()

    async def wait_stopped(self) -> None:
        tasks = tuple(self._active_tasks)
        if tasks:
            await asyncio.wait(
                tasks, timeout=float(CANCELLED_STAGE_TEARDOWN_GRACE_S)
            )

    def retire_when_idle(self, release: Callable[[], None]) -> None:
        """Hand the Turn's slot back now, or once nothing is unwinding.

        A cancelled stage that outlives the grace keeps its ownership slot, so
        the existing stop path can still reach it; the slot is released when
        that stage really finishes.
        """

        if not self._active_tasks:
            release()
            return
        self._retire_callbacks.append(release)

    def _reap_stage(self, task: asyncio.Task[StageResponse]) -> None:
        """Release ownership of a finished stage without leaking its outcome."""

        self._active_tasks.discard(task)
        if not task.cancelled():
            task.exception()
        if self._active_tasks:
            return
        pending, self._retire_callbacks = self._retire_callbacks, []
        for release in pending:
            release()

    async def _cancel_stage(self, task: asyncio.Task[StageResponse]) -> None:
        """Cancel a running stage and bound the wait for its teardown.

        A cancelled Provider or Tool may await cleanup of its own. The Turn
        still has to end, so that wait is bounded; a teardown that outlives the
        grace keeps its ownership slot and is reaped when it really finishes.
        """

        task.cancel()
        await asyncio.wait(
            {task}, timeout=float(CANCELLED_STAGE_TEARDOWN_GRACE_S)
        )

    async def run_cancellable(self, operation: Awaitable[StageResponse]) -> StageResponse:
        loop = asyncio.get_running_loop()
        with self._thread_lock:
            self._owner_loop = loop
        if self.stopped:
            if hasattr(operation, "close"):
                operation.close()
            raise TurnStopped(self.reason)
        task = asyncio.create_task(operation)
        self._active_tasks.add(task)
        task.add_done_callback(self._reap_stage)
        stop_wait = asyncio.create_task(self.stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {task, stop_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_wait in done and self.stopped:
                await self._cancel_stage(task)
                raise TurnStopped(self.reason)
            return await task
        except asyncio.CancelledError:
            await self._cancel_stage(task)
            raise
        finally:
            stop_wait.cancel()
            await asyncio.gather(stop_wait, return_exceptions=True)
            # A teardown that outlives the grace keeps its ownership slot:
            # dropping it here would discard the only handle able to stop it.
            if task.done():
                self._active_tasks.discard(task)


StageValidator = Callable[[StageResponse], object]
