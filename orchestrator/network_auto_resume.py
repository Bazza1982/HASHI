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

Two boundaries keep the mechanism honest:

* The recovery prompt continues the Session the failed Run belonged to.  It is
  never routed back to the shared primary conversation, and it stops instead of
  guessing when that Session is gone.
* One failing episode buys at most one recovery prompt.  A recovery turn that
  fails again with the same network class does not arm a second chain, so a
  provider outage cannot buy a model turn every backoff tier.
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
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

# Marks the recovery prompt this module injects.  A recovery turn that fails
# again carries this marker, which is how ``arm`` refuses to start a second
# chain for the same outage.
RECOVERY_METADATA_KEY = "network_auto_resume_recovery"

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
    session_surface: str | None = None
    session_channel_key: str | None = None
    owner_id: str | None = None
    deliver_to_telegram: bool = True
    code: str = ""
    armed_at: float = 0.0
    tier: int = 0
    task: Any = None
    # Session attribution copied from the failed Run (see ``_session_metadata``).
    session_metadata: dict[str, Any] = field(default_factory=dict)
    # Set by ``cancel``; read after an in-flight enqueue so a human message
    # that arrived while the prompt was being queued still wins.
    cancelled: bool = False
    delivering: bool = False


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
    slot.cancelled = True
    task = slot.task
    # A timer that clears its own slot must not cancel itself, or the recovery
    # prompt right after it would never run.  A delivery already in flight is
    # left to finish: it re-checks ``cancelled`` and withdraws its own prompt.
    if (
        task is not None
        and not task.done()
        and task is not _current_task()
        and not slot.delivering
    ):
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


def _item_field(item: Any, name: str) -> Any:
    value = getattr(item, name, None)
    if value is None and isinstance(item, dict):
        value = item.get(name)
    return value


def _session_id(item: Any) -> str | None:
    clean = str(_item_field(item, "session_id") or "").strip()
    return clean or None


def _clean_text(value: Any) -> str | None:
    clean = str(value or "").strip()
    return clean or None


def _session_metadata(item: Any) -> dict[str, Any]:
    """Pin the recovery prompt to the Session the failed Run belonged to."""

    metadata: dict[str, Any] = {}
    session_id = _session_id(item)
    if session_id:
        metadata["session_id"] = session_id
    surface = _clean_text(_item_field(item, "session_surface"))
    if surface:
        metadata["session_surface"] = surface
    channel = _clean_text(_item_field(item, "session_channel_key"))
    if channel:
        metadata["session_channel_key"] = channel
    owner = _clean_text(_item_field(item, "owner_id"))
    if owner:
        metadata["owner_id"] = owner
    return metadata


def _is_recovery_request(item: Any) -> bool:
    metadata = _item_field(item, "request_metadata")
    if not isinstance(metadata, dict):
        return False
    return bool(metadata.get(RECOVERY_METADATA_KEY))


def _probe_url(runtime: Any) -> str | None:
    url = str(getattr(_config(runtime), "openrouter_url", "") or "").strip()
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if not parsed.scheme or not parsed.hostname:
        return None
    return url


def _probe_tls_context() -> Any:
    """Ask "can this target answer over TLS", not "is its cert trusted".

    A certificate the machine does not trust never arms this timer (trust
    failures are their own reported error), so the probe deliberately does not
    let chain validation turn a reachable host into an outage.
    """

    try:
        import ssl

        return ssl._create_unverified_context()
    except Exception:  # pragma: no cover - ssl is always importable
        return None


def _probe(runtime: Any) -> bool:
    """Zero-token reachability check against the configured provider target.

    A bare TCP connect only proves the port accepts sockets: a stalled TLS
    handshake or a dead HTTP layer still looks "up", which is what made the
    old probe report recovery for a provider that was still broken.  The probe
    therefore performs a real request and accepts any HTTP answer (including
    4xx/5xx) as proof that the connection, TLS and response path are back.
    """

    url = _probe_url(runtime)
    if url is None:
        return False
    request = urllib.request.Request(
        url, method="GET", headers={"User-Agent": "HASHI-network-probe"}
    )
    try:
        with urllib.request.urlopen(
            request, timeout=PROBE_TIMEOUT_S, context=_probe_tls_context()
        ):
            return True
    except urllib.error.HTTPError as exc:
        # An answer proves the connection, TLS and HTTP layers are back.  A
        # server-side 5xx still means requests fail, so it is not "recovered".
        return int(getattr(exc, "code", 0) or 0) < 500
    except (urllib.error.URLError, OSError, ValueError):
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


async def _notify_chain_stopped(runtime: Any, slot: _Slot) -> None:
    text = ui_language.tr("network_auto_resume.chain_stopped")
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


async def _inject_recovery(runtime: Any, slot: _Slot) -> str | None:
    """Queue the single recovery prompt in the failed turn's own Session."""

    prompt = RECOVERY_PROMPT.format(minutes=_elapsed_minutes(slot))
    metadata = dict(slot.session_metadata)
    metadata[RECOVERY_METADATA_KEY] = True
    try:
        return await runtime.enqueue_api_text(
            prompt,
            source=RECOVERY_SOURCE,
            deliver_to_telegram=slot.deliver_to_telegram,
            chat_id=slot.chat_id,
            request_metadata=metadata,
        )
    except Exception as exc:
        # Admission refuses a Session this Agent no longer owns (deleted,
        # foreign, or reset by ``/new``).  Stop instead of falling back to
        # another conversation that never saw the failed work.
        logger.warning(
            "Network auto-resume recovery prompt stopped for %s "
            "(session=%s, surface=%s): %s: %s",
            slot.agent,
            slot.session_id or "-",
            slot.session_surface or "-",
            type(exc).__name__,
            exc,
        )
        return None


async def _withdraw(runtime: Any, slot: _Slot, request_id: str) -> None:
    """Drop a recovery prompt a human already overrode while it was queued."""

    from orchestrator import runtime_pending

    try:
        removed = await runtime_pending.cancel_pending_by_id(
            runtime, request_id, session_id=slot.session_id
        )
    except Exception as exc:  # never let the cleanup break the runtime
        logger.warning(
            "Network auto-resume could not withdraw its recovery prompt for "
            "%s (%s): %s: %s",
            slot.agent,
            request_id,
            type(exc).__name__,
            exc,
        )
        return
    logger.info(
        "Network auto-resume withdrew recovery prompt %s for %s after human "
        "intervention (ready=%s delayed=%s)",
        request_id,
        slot.agent,
        getattr(removed, "ready", 0),
        getattr(removed, "delayed", 0),
    )


async def _deliver_recovery(runtime: Any, slot: _Slot) -> None:
    """Queue the recovery prompt while staying cancellable the whole time.

    The slot is only released once the enqueue finished: a human message that
    arrives during the asynchronous admission must still find it, and if it
    did, the prompt that landed after that message is withdrawn.
    """

    slot.delivering = True
    request_id: str | None = None
    try:
        request_id = await _inject_recovery(runtime, slot)
    finally:
        slot.delivering = False
        if current(runtime) is slot:
            setattr(runtime, SLOT_ATTR, None)
    if request_id is not None and slot.cancelled:
        await _withdraw(runtime, slot, request_id)
    elif request_id is not None:
        logger.info(
            "Network auto-resume queued recovery prompt for %s (%s, session=%s)",
            slot.agent,
            request_id,
            slot.session_id or "-",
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
                await _deliver_recovery(runtime, slot)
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
    chat_id = _item_field(item, "chat_id")
    if chat_id is None:
        return False
    agent = str(getattr(runtime, "name", "") or "")
    if _is_recovery_request(item):
        # The recovery prompt itself failed the same way: the outage is still
        # here.  Starting again would spend a model turn at every tier.
        logger.info(
            "Network auto-resume recovery prompt failed again for %s "
            "(code=%s); no second chain armed",
            agent,
            str((failure_fields or {}).get("error_code") or ""),
        )
        await _notify_chain_stopped(
            runtime, _Slot(agent=agent, chat_id=chat_id)
        )
        return False
    cancel(runtime, reason="replaced")
    slot = _Slot(
        agent=agent,
        chat_id=chat_id,
        session_id=_session_id(item),
        session_surface=_clean_text(_item_field(item, "session_surface")),
        session_channel_key=_clean_text(_item_field(item, "session_channel_key")),
        owner_id=_clean_text(_item_field(item, "owner_id")),
        deliver_to_telegram=bool(_item_field(item, "deliver_to_telegram")),
        code=str((failure_fields or {}).get("error_code") or ""),
        armed_at=time.monotonic(),
        session_metadata=_session_metadata(item),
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
