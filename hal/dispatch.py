"""HAL v0.1 dispatch adapters.

The only execution paths HAL uses are the SAME authenticated paths a connected
user uses: prompt dispatch goes through the agent runtime's existing
``enqueue_api_text`` admission (idempotent via the run idempotency key), and
native commands go through ``try_execute_slash_command_text``. HAL never
implements a second executor, and never dispatches when the adapter cannot
prove the operation was accepted.
"""
from __future__ import annotations

import asyncio
import builtins
import logging
from dataclasses import dataclass
from typing import Any, Sequence

from orchestrator.automation_events import hal_takeover_round
from orchestrator.function_worker_protocol import (
    FunctionWorkerDisconnected,
    FunctionWorkerRemoteError,
)

# Failures that can clear up on their own and are therefore worth retrying with
# the same idempotency key.
_TRANSIENT_ERROR_TYPES: tuple[type[BaseException], ...] = (
    asyncio.TimeoutError,
    TimeoutError,
    ConnectionError,
    BrokenPipeError,
    EOFError,
)

# OSError subclasses that will never clear up by retrying.
_PERMANENT_OS_ERROR_TYPES: tuple[type[BaseException], ...] = (
    PermissionError,
    FileNotFoundError,
    NotADirectoryError,
    IsADirectoryError,
)

# Unexpected exception types are only retried when the message itself proves a
# queue/transport hiccup; everything else is reported as non-retryable instead
# of being retried five times and then swallowed.
_TRANSIENT_MESSAGE_MARKERS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "temporarily unavailable",
    "temporarily not available",
    "try again",
    "connection reset",
    "connection aborted",
    "connection refused",
    "broken pipe",
    "queue is full",
    "queue full",
    "database is locked",
)


def _is_transient_type_name(name: str) -> bool:
    """Classify an exception type name reported by a Worker process."""
    if not name:
        return False
    if name == "FunctionWorkerDisconnected":
        return True
    cls = getattr(builtins, name.strip(), None)
    if not isinstance(cls, type):
        return False
    if issubclass(cls, _PERMANENT_OS_ERROR_TYPES):
        return False
    return issubclass(cls, _TRANSIENT_ERROR_TYPES + (OSError,))


def classify_dispatch_error(exc: BaseException) -> tuple[bool, str]:
    """Return ``(transient, exception_type)`` for a dispatch failure.

    Argument/type errors, unknown targets, unsupported operations and
    permission problems are permanent: retrying them only hides the real cause
    and delays an honest failure. Retry is reserved for transport/queue faults
    and for a Worker that is restarting (``FunctionWorkerDisconnected`` is a
    RuntimeError, not a ConnectionError, so it needs an explicit case).
    """
    kind = type(exc).__name__
    if isinstance(exc, FunctionWorkerDisconnected):
        # The Worker exits/restarts routinely; the prompt was never delivered.
        return True, kind
    if isinstance(exc, FunctionWorkerRemoteError):
        remote_kind = str(exc.error.get("type") or "").strip()
        message = str(exc.error.get("message") or "").casefold()
        transient = _is_transient_type_name(remote_kind) or any(
            marker in message for marker in _TRANSIENT_MESSAGE_MARKERS
        )
        return transient, f"{kind}:{remote_kind}" if remote_kind else kind
    if isinstance(exc, _PERMANENT_OS_ERROR_TYPES):
        return False, kind
    if isinstance(exc, _TRANSIENT_ERROR_TYPES + (OSError,)):
        return True, kind
    message = str(exc).casefold()
    if any(marker in message for marker in _TRANSIENT_MESSAGE_MARKERS):
        return True, kind
    return False, kind


def summarize_error(exc: BaseException, limit: int = 240) -> str:
    """One-line, bounded error summary safe to persist in a receipt."""
    message = " ".join(str(exc).split())
    if not message:
        return "(no message)"
    if len(message) > limit:
        return message[: limit - 1] + "…"
    return message


@dataclass(frozen=True)
class DispatchResult:
    accepted: bool
    # Transient failures may be retried with the same idempotency key.
    transient: bool
    detail: str
    evidence: dict[str, Any] | None = None


class DispatchAdapter:
    """Abstract adapter; the service only depends on this surface."""

    def ready_for_events(self) -> bool:
        return True

    def pick_idle_member(self, members: Sequence[str]) -> str | None:
        """First member (in given order) that is live and not busy, else None.

        ``None`` means "the whole pool is busy": the caller queues the stage
        instead of routing outside the pool.
        """
        return None

    def is_agent_busy(self, name: str) -> bool | None:
        """Is this Agent busy right now? ``None`` when it cannot be observed.

        A card-role target (``@{implementer}``) names ONE Agent, so there is no
        pool to walk: the service asks this question before mailing work that
        must not land on top of a turn already in flight. ``None`` (unknown:
        no live runtime, unreadable state, another instance) is NOT "busy" —
        the adapter's own dispatch then reports the real outcome instead of a
        guess.
        """
        return None

    async def dispatch_prompt(
        self,
        *,
        target_agent: str,
        text: str,
        idempotency_key: str,
        exec_id: str,
        stage: int,
        takeover_round: int | None = None,
    ) -> DispatchResult:
        raise NotImplementedError

    async def dispatch_command(
        self, *, command_text: str, trigger_agent: str | None
    ) -> DispatchResult:
        raise NotImplementedError


def split_agent_spec(target: str | None) -> tuple[str | None, str | None]:
    """Parse '@name@instance' | '@name' | 'name' into (name, instance|None).

    The instance qualifier is returned so callers must handle it explicitly;
    it is never silently discarded here.
    """
    if not target:
        return None, None
    value = target.strip()
    if value.startswith("@"):
        value = value[1:]
    name, sep, instance = value.partition("@")
    name = name.strip().casefold() or None
    instance = instance.strip().casefold() if sep and instance.strip() else None
    return name, instance


def resolve_agent_target(
    target: str | None, current_instance: str | None
) -> tuple[str | None, str | None]:
    """Resolve a HAL agent spec to a plain runtime name, or return an error.

    Returns ``(name, error)`` — exactly one is ``None``. ``@name@instance`` is
    only accepted when ``instance`` matches ``current_instance``; the suffix is
    NEVER dropped to dispatch to a same-named agent on another instance.
    """
    name, instance = split_agent_spec(target)
    if name is None:
        return None, "empty agent target"
    if instance:
        current = (current_instance or "").strip().casefold()
        if not current or instance != current:
            return None, (
                f"target instance @{instance} is not this instance "
                f"(@{current_instance or 'unknown'}); refusing cross-instance dispatch"
            )
    return name, None


class GatewayDispatchAdapter(DispatchAdapter):
    """Executes through the live Workbench API server (real runtimes only)."""

    def __init__(self, server, logger: logging.Logger | None = None):
        self._server = server
        self._logger = logger or getattr(server, "logger", None) or logging.getLogger("hal.dispatch")

    def ready_for_events(self) -> bool:
        application = getattr(self._server, "orchestrator", None)
        return bool(getattr(application, "_shared_committed", True)) and not getattr(
            application, "_handoff_draining", False
        )

    def pick_idle_member(self, members: Sequence[str]) -> str | None:
        """First live, non-busy member in team order.

        Reuses the existing busy predicate (``_agent_is_busy``) instead of
        inventing a second notion of "busy". A member with no live runtime on
        this instance is skipped, never silently replaced by another Agent.
        """
        from orchestrator.runtime_control import _agent_is_busy

        runtimes = self._server._runtime_map()
        if not runtimes:
            return None
        for spec in members:
            name, _instance = split_agent_spec(spec)
            if not name:
                continue
            runtime = runtimes.get(name)
            if runtime is None:
                continue
            try:
                if _agent_is_busy(runtime):
                    continue
            except Exception:  # noqa: BLE001 — unreadable state is not idle
                self._logger.warning("HAL idle check failed for @%s", name, exc_info=True)
                continue
            return spec
        return None

    def is_agent_busy(self, name: str) -> bool | None:
        """The same busy predicate the idle pool uses, for a single Agent."""
        from orchestrator.runtime_control import _agent_is_busy

        runtimes = self._server._runtime_map()
        if not runtimes:
            return None
        key = str(name or "").strip().lstrip("@").casefold()
        runtime = runtimes.get(key)
        if runtime is None:
            # No live runtime on this instance: the adapter's own dispatch
            # reports that honestly; it is not "busy".
            return None
        try:
            return bool(_agent_is_busy(runtime))
        except Exception:  # noqa: BLE001 — unreadable state is not a verdict
            self._logger.warning("HAL busy check failed for @%s", key, exc_info=True)
            return None

    def _runtime_for(self, agent_name: str | None):
        runtimes = self._server._runtime_map()
        if not runtimes:
            return None
        if agent_name:
            key = agent_name.strip().lstrip("@").casefold()
            runtime = runtimes.get(key)
            if runtime is not None:
                return runtime
            return None
        # System events have no trigger agent: native commands run through the
        # deterministically first agent runtime (sorted by name).
        return runtimes[sorted(runtimes)[0]]

    async def dispatch_prompt(
        self,
        *,
        target_agent: str,
        text: str,
        idempotency_key: str,
        exec_id: str,
        stage: int,
        takeover_round: int | None = None,
    ) -> DispatchResult:
        runtime = self._runtime_for(target_agent)
        if runtime is None:
            application = getattr(self._server, "orchestrator", None)
            starting = target_agent.casefold() in getattr(application, "_startup_tasks", {})
            detail = (
                f"prompt target @{target_agent} is starting" if starting
                else f"prompt target @{target_agent} has no live runtime on this instance"
            )
            return DispatchResult(accepted=False, transient=starting, detail=detail)
        # A saved channel binding grants a destination. The Worker must also
        # report Telegram egress ready before admission freezes that route.
        telegram_chat_id: int | None = None
        if getattr(runtime, "telegram_connected", False):
            try:
                from orchestrator import runtime_session

                telegram_chat_id = runtime_session.primary_telegram_chat_id(runtime)
            except Exception:  # noqa: BLE001 - use the shared Workbench Session
                self._logger.warning(
                    "HAL could not resolve the target Agent's Telegram route",
                    exc_info=True,
                )
        metadata = {"hal_exec_id": exec_id, "hal_stage": stage, "origin": "hal"}
        if takeover_round is not None:
            metadata["hal_takeover_round"] = takeover_round
        try:
            request_id = await runtime.enqueue_api_text(
                text,
                source="hal",
                # None lets the Worker fill in its legacy primary Telegram chat.
                chat_id=telegram_chat_id if telegram_chat_id is not None else 0,
                deliver_to_telegram=telegram_chat_id is not None,
                idempotency_key=idempotency_key,
                request_metadata=metadata,
            )
            evidence = {"run_idempotency_key": idempotency_key}
            if takeover_round is not None:
                from orchestrator.runtime_session import owner_id
                from orchestrator.session_store import SessionNotFound

                if not request_id:
                    return DispatchResult(False, True, "takeover Run receipt unavailable")
                try:
                    run = await asyncio.to_thread(
                        self._server.session_store.get_run_by_request, request_id,
                        owner_id=owner_id(runtime), agent_id=target_agent,
                    )
                except SessionNotFound:
                    return DispatchResult(False, True, "takeover Run receipt unavailable")
                if run["source"] != "hal" or run["idempotency_key"] != idempotency_key:
                    return DispatchResult(False, False, "takeover Run receipt mismatch")
                evidence["hal_takeover_round"] = hal_takeover_round(
                    run["message_context"].get("hal_takeover_round")
                )
            return DispatchResult(
                accepted=True,
                transient=False,
                detail="prompt accepted",
                evidence=evidence,
            )
        except Exception as exc:  # noqa: BLE001 — adapter must never raise
            transient, error_type = classify_dispatch_error(exc)
            summary = summarize_error(exc)
            return DispatchResult(
                accepted=False,
                transient=transient,
                detail=(
                    "prompt dispatch failed "
                    f"({'transient' if transient else 'non-retryable'}): "
                    f"{error_type}: {summary}"
                ),
                evidence={"exception_type": error_type, "retryable": transient},
            )

    async def dispatch_command(
        self, *, command_text: str, trigger_agent: str | None
    ) -> DispatchResult:
        from orchestrator.admin_local_testing import try_execute_slash_command_text

        runtime = self._runtime_for(trigger_agent)
        if runtime is None:
            return DispatchResult(
                accepted=False,
                transient=False,
                detail="no live runtime available to execute the native command",
            )
        try:
            result = await try_execute_slash_command_text(
                runtime, command_text, source_channel="hal"
            )
        except Exception as exc:  # noqa: BLE001
            # Native commands have no idempotency key: never auto-retry.
            return DispatchResult(
                accepted=False,
                transient=False,
                detail=f"command outcome unknown ({exc}); manual verification advised",
            )
        if result is None:
            return DispatchResult(
                accepted=False,
                transient=False,
                detail="command not supported or disabled on this instance",
            )
        if isinstance(result, dict) and result.get("ok") is False:
            error = result.get("error") or result.get("message") or "command rejected"
            return DispatchResult(
                accepted=False,
                transient=False,
                detail=f"command rejected: {error}",
                evidence={"result": result},
            )
        # Accepted means the command handler ran and returned ok — it does NOT
        # mean a reboot/deploy side effect has completed.
        return DispatchResult(
            accepted=True,
            transient=False,
            detail="command accepted (accepted != completed)",
            evidence={"result": result},
        )


class RecordingDispatchAdapter(DispatchAdapter):
    """Deterministic adapter for tests; records every call."""

    def __init__(
        self,
        *,
        prompts: dict | None = None,
        commands: dict | None = None,
        prompt_script=None,
        idle: set[str] | None = None,
    ):
        self.prompt_calls: list[dict[str, Any]] = []
        self.command_calls: list[dict[str, Any]] = []
        self._prompt_results = prompts or {}
        self._command_results = commands or {}
        self._prompt_script = prompt_script
        # ``None`` = every member idle (default); a set names the idle ones.
        self._idle = None if idle is None else {name.casefold().lstrip("@") for name in idle}

    def pick_idle_member(self, members: Sequence[str]) -> str | None:
        if not members:
            return None
        if self._idle is None:
            return members[0]
        for spec in members:
            name, _instance = split_agent_spec(spec)
            if name and name in self._idle:
                return spec
        return None

    def is_agent_busy(self, name: str) -> bool | None:
        if self._idle is None:
            return False
        key = str(name or "").strip().lstrip("@").casefold()
        return bool(key) and key not in self._idle

    async def dispatch_prompt(
        self,
        *,
        target_agent: str,
        text: str,
        idempotency_key: str,
        exec_id: str,
        stage: int,
        takeover_round: int | None = None,
    ) -> DispatchResult:
        self.prompt_calls.append(
            {
                "target_agent": target_agent,
                "text": text,
                "idempotency_key": idempotency_key,
                "exec_id": exec_id,
                "stage": stage,
            }
        )
        if self._prompt_script is not None:
            scripted = self._prompt_script(idempotency_key)
            if scripted is not None:
                return scripted
        default = DispatchResult(
            accepted=True, transient=False, detail="recorded",
            evidence={"hal_takeover_round": takeover_round} if takeover_round is not None else None,
        )
        return self._prompt_results.get(idempotency_key, default)

    async def dispatch_command(
        self, *, command_text: str, trigger_agent: str | None
    ) -> DispatchResult:
        self.command_calls.append(
            {"command_text": command_text, "trigger_agent": trigger_agent}
        )
        default = DispatchResult(accepted=True, transient=False, detail="recorded")
        return self._command_results.get(command_text, default)
# HASHI-Fingerprint: hfp_ce39d5e97777466b84a15f2f75b9487c
