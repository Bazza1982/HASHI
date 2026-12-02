"""Minimal in-memory "network outage auto-resume" for one Agent.

When a turn finally fails with a network/connection/timeout provider error the
short retries are already exhausted, so the Agent would sit idle until a human
types "continue".  Instead we hold ONE in-memory slot per Agent: a backoff
timer probes connectivity (zero tokens), and when the network is back we inject
a single recovery prompt that asks the Agent to re-check the scene instead of
blindly replaying the original request.

Deliberately minimal (PIT red lines): pure in-memory timers, one slot per
Agent, no database migration, no daemon, no state machine.  A process restart
simply clears everything.  Any human intervention cancels the slot.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from orchestrator import ui_language

logger = logging.getLogger("BridgeU.Orchestrator")

# 5m -> 8h; after the last tier we stop and stop retrying.
BACKOFF_MINUTES = (5, 10, 20, 40, 60, 120, 240, 480)
PROBE_TIMEOUT_S = 5.0
SLOT_ATTR = "_network_auto_resume_slot"

# Only the network/connection/timeout class.  Auth, quota, bad request,
# safety and user stops never arm the timer.
TRIGGER_CODES = frozenset(
    {
        "PROVIDER_CONNECTION_FAILED",
        "PROVIDER_REQUEST_TIMEOUT",
        "PROVIDER_RESPONSE_START_TIMEOUT",
        "PROVIDER_INCOMPLETE_STREAM",
        "PROVIDER_INCOMPLETE_STREAM_TIMEOUT",
        "PROVIDER_STREAM_IDLE_TIMEOUT",
        "PROVIDER_TLS_ERROR",
    }
)

RECOVERY_SOURCE = "network-auto-resume"

# Internal/system turns are not human intervention.
INTERNAL_SOURCE_PREFIXES = (
    "scheduler",
    "superloop",
    "system",
    "startup",
    "handoff",
    "session_reset",
    "retry-handoff",
    RECOVERY_SOURCE,
    "nudge",
    "dream",
    "habit",
    "background",
)

RECOVERY_PROMPT = (
    "大约 {minutes} 分钟前因网络中断导致上一轮未完成，现在网络已恢复。"
    "请先核查现场与已有成果，自行判断是否需要继续完成未竟事项；"
    "若无需继续请简要说明。"
)

# Patched in tests so the backoff can run without real waiting.
_sleep = asyncio.sleep


@dataclass
class _Slot:
    agent: str
    chat_id: Any
    session_id: str | None = None
    code: str = ""
    armed_at: float = 0.0
    tier: int = 0
    task: Any = None


def _config(runtime: Any) -> Any:
    return getattr(runtime, "global_config", None)


def is_enabled(runtime: Any) -> bool:
    return bool(getattr(_config(runtime), "network_auto_resume", True))


def is_trigger(failure_fields: Any) -> bool:
    code = str((failure_fields or {}).get("error_code") or "").strip()
    return code in TRIGGER_CODES


def should_cancel_for_source(source: Any) -> bool:
    normalized = str(source or "text").strip().lower()
    return not normalized.startswith(INTERNAL_SOURCE_PREFIXES)


def _current_task() -> Any:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def current(runtime: Any) -> _Slot | None:
    slot = getattr(runtime, SLOT_ATTR, None)
    return slot if isinstance(slot, _Slot) else None


def cancel(runtime: Any, reason: str = "human_intervention") -> bool:
    """Drop the Agent's pending slot; the timer can never fire afterwards."""

    slot = current(runtime)
    if slot is None:
        return False
    setattr(runtime, SLOT_ATTR, None)
    task = slot.task
    # A timer that clears its own slot must not cancel itself, or the recovery
    # prompt right after it would never run.
    if task is not None and not task.done() and task is not _current_task():
        try:
            task.cancel()
        except Exception:  # pragma: no cover - cancellation is best effort
            pass
    logger.info(
        "Network auto-resume cancelled for %s (reason=%s, tier=%s)",
        slot.agent,
        reason,
        slot.tier,
    )
    return True


def _session_id(item: Any) -> str | None:
    value = getattr(item, "session_id", None)
    if value is None and isinstance(item, dict):
        value = item.get("session_id")
    clean = str(value or "").strip()
    return clean or None


def _probe_target(runtime: Any) -> tuple[str, int] | None:
    url = str(getattr(_config(runtime), "openrouter_url", "") or "").strip()
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = parsed.hostname
    if not host:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, int(port)


def _probe(runtime: Any) -> bool:
    """Zero-token connectivity check: a plain TCP connect, no model request."""

    target = _probe_target(runtime)
    if target is None:
        return False
    try:
        with socket.create_connection(target, timeout=PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


async def _probe_async(runtime: Any) -> bool:
    return await asyncio.to_thread(_probe, runtime)


async def _notify_waiting(runtime: Any, slot: _Slot) -> None:
    text = ui_language.tr(
        "network_auto_resume.waiting", minutes=BACKOFF_MINUTES[0]
    )
    await _send(runtime, slot, text)


async def _notify_gave_up(runtime: Any, slot: _Slot) -> None:
    text = ui_language.tr("network_auto_resume.gave_up")
    await _send(runtime, slot, text)


async def _send(runtime: Any, slot: _Slot, text: str) -> None:
    try:
        await runtime.send_long_message(
            slot.chat_id,
            text,
            purpose=RECOVERY_SOURCE,
            frontend_outbox=True,
        )
    except Exception as exc:  # never let a notice break the runtime
        logger.warning(
            "Network auto-resume notice failed for %s: %s: %s",
            slot.agent,
            type(exc).__name__,
            exc,
        )


async def _inject_recovery(runtime: Any, slot: _Slot, minutes: int) -> None:
    prompt = RECOVERY_PROMPT.format(minutes=minutes)
    try:
        await runtime.enqueue_api_text(
            prompt,
            source=RECOVERY_SOURCE,
            deliver_to_telegram=True,
            chat_id=slot.chat_id,
        )
    except Exception as exc:
        logger.warning(
            "Network auto-resume recovery prompt failed for %s: %s: %s",
            slot.agent,
            type(exc).__name__,
            exc,
        )


async def _run(runtime: Any, slot: _Slot) -> None:
    try:
        for tier, minutes in enumerate(BACKOFF_MINUTES):
            slot.tier = tier
            await _sleep(minutes * 60)
            if current(runtime) is not slot:
                return  # cancelled or replaced while waiting
            if not is_enabled(runtime):
                cancel(runtime, reason="disabled")
                return
            if await _probe_async(runtime):
                cancel(runtime, reason="recovered")
                await _inject_recovery(runtime, slot, _elapsed_minutes(slot))
                return
            logger.info(
                "Network still unreachable for %s (tier %s/%s, next in %sm)",
                slot.agent,
                tier + 1,
                len(BACKOFF_MINUTES),
                BACKOFF_MINUTES[tier + 1] if tier + 1 < len(BACKOFF_MINUTES) else "-",
            )
        if current(runtime) is slot:
            cancel(runtime, reason="exhausted")
            await _notify_gave_up(runtime, slot)
    except asyncio.CancelledError:
        return


def _elapsed_minutes(slot: _Slot) -> int:
    if not slot.armed_at:
        return 0
    return max(1, int((time.monotonic() - slot.armed_at) / 60))


async def arm(runtime: Any, item: Any, failure_fields: Any) -> bool:
    """Arm the Agent's single slot after a genuine network failure."""

    if not is_enabled(runtime):
        return False
    if not is_trigger(failure_fields):
        return False
    chat_id = getattr(item, "chat_id", None)
    if chat_id is None and isinstance(item, dict):
        chat_id = item.get("chat_id")
    if chat_id is None:
        return False
    cancel(runtime, reason="replaced")
    slot = _Slot(
        agent=str(getattr(runtime, "name", "") or ""),
        chat_id=chat_id,
        session_id=_session_id(item),
        code=str((failure_fields or {}).get("error_code") or ""),
        armed_at=time.monotonic(),
    )
    setattr(runtime, SLOT_ATTR, slot)
    await _notify_waiting(runtime, slot)
    try:
        slot.task = asyncio.ensure_future(_run(runtime, slot))
    except RuntimeError:  # no running loop (sync callers/tests)
        setattr(runtime, SLOT_ATTR, None)
        return False
    return True
# HASHI-Fingerprint: hfp_6c2c0960a0a54b5c87c80f21649a44fb
