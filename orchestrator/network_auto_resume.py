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

* The recovery prompt continues the Session the failed Run belonged to, in the
  same context generation.  It is never routed back to the shared primary
  conversation, and it stops instead of guessing when that Session is gone or
  was reset (``/clear``) while the timer waited.
* A prompt a human overrode before it could run is fenced durably, not merely
  withdrawn: the Worker claims straight off the queue, so a queued-then-removed
  prompt could otherwise still reach the provider.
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
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from orchestrator import ui_language
from orchestrator.flexible_backend_registry import (
    HER_V2_ENGINE,
    canonical_backend_engine,
)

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
    # Context generation of the failed Run: a ``/clear`` between the failure
    # and the recovery must stop the prompt instead of landing in the new
    # context (see ``_session_metadata``).
    context_generation: int | None = None
    deliver_to_telegram: bool = True
    code: str = ""
    # The Provider this Run was routed to and the endpoint its probe asks.
    # Resolved once, when the failure is handled: recovery is only ever a
    # statement about this one Provider.
    provider: str = ""
    probe_url: str = ""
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
    generation = _context_generation(item)
    if generation is not None:
        # Admission refuses the prompt when the Session moved to another
        # context (``/clear``), instead of delivering the old notice into a
        # conversation that never saw the failed work.
        metadata["session_context_generation"] = generation
    return metadata


def _context_generation(item: Any) -> int | None:
    value = _item_field(item, "context_generation")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _is_recovery_request(item: Any) -> bool:
    metadata = _item_field(item, "request_metadata")
    if not isinstance(metadata, dict):
        return False
    return bool(metadata.get(RECOVERY_METADATA_KEY))


def _usable_endpoint(value: Any) -> str | None:
    url = str(value or "").strip()
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    return url


_COMPLETIONS_SUFFIX = "/chat/completions"
# Adapters that treat a configured ``base_url`` as a server root and append
# the request path themselves: ``adapters/openai_compatible_api.py``
# (``normalize_chat_completions_url``), ``adapters/hli_api.py`` (same helper)
# and ``adapters/hashi_api.py`` (``/v1`` first, then ``/chat/completions``).
_BASE_URL_ENGINES = frozenset({"openai-compatible-api", "hli-api", "hashi-api"})


def _request_endpoint(url: str, engine: str, key: str) -> str:
    """Resolve the endpoint the adapter would actually send the turn to.

    A ``chat_completions_url`` already names the request endpoint.  A
    ``base_url`` is a server root for the OpenAI-compatible adapters, which
    append their own path before posting.  Probing the raw root let a Provider
    answer on its index or auth page while the path this Run uses was still
    failing, so recovery was reported for an endpoint that never worked.
    """

    if key != "base_url":
        return url
    canonical = canonical_backend_engine(engine)
    if canonical not in _BASE_URL_ENGINES:
        return url
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.rstrip("/")
    if canonical == "hashi-api" and path in {"", "/"}:
        path = "/v1"
    if not path.endswith(_COMPLETIONS_SUFFIX):
        path = f"{path}{_COMPLETIONS_SUFFIX}"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _endpoint_from(mapping: Mapping, engine: str) -> str | None:
    """The request endpoint one configuration mapping resolves to."""

    for key in ("chat_completions_url", "base_url"):
        url = _usable_endpoint(mapping.get(key))
        if url is not None:
            return _request_endpoint(url, engine, key)
    return None


@dataclass(frozen=True)
class _ProbeTarget:
    """The one Provider the failed Run was talking to, and its endpoint."""

    provider: str
    url: str


def _active_engine(runtime: Any) -> str:
    config = getattr(runtime, "config", None)
    return str(getattr(config, "active_backend", "") or "").strip()


def _provider_profile_endpoint(
    runtime: Any, provider: str, engine: str = ""
) -> str | None:
    """The endpoint one named instance Provider is actually called on.

    The adapter reads ``chat_completions_url`` before ``base_url``
    (``adapters/openai_compatible_api.py``), so the probe reads them in the
    same order.  Reading only ``base_url`` let a Provider that names its own
    completion endpoint look unreachable while it was serving fine — and let
    another address of the same engine stand in for it.
    """

    raw = getattr(_config(runtime), "her_providers", None)
    providers = raw.get("providers") if isinstance(raw, Mapping) else None
    if not isinstance(providers, Mapping):
        return None
    wanted = str(provider or "").strip().casefold()
    if not wanted:
        return None
    for name, profile in providers.items():
        if str(name).strip().casefold() != wanted or not isinstance(profile, Mapping):
            continue
        profile_engine = str(profile.get("engine") or "").strip() or engine
        return _endpoint_from(profile, profile_engine)
    return None


def _agent_engine(runtime: Any) -> str:
    """The adapter engine this Agent's own configuration names."""

    config = getattr(runtime, "config", None)
    return str(
        getattr(config, "engine", "") or getattr(config, "active_backend", "") or ""
    ).strip()


def _agent_endpoint(runtime: Any, engine: str = "") -> str | None:
    """The endpoint the Agent's own adapter configuration carries."""

    extra = getattr(getattr(runtime, "config", None), "extra", None)
    if isinstance(extra, Mapping):
        return _endpoint_from(extra, engine or _agent_engine(runtime))
    return None


def _engine_endpoint(runtime: Any, engine: str) -> str | None:
    """The endpoint an adapter engine is configured with instance-wide."""

    if not engine:
        return None
    config = getattr(runtime, "config", None)
    for row in getattr(config, "allowed_backends", ()) or ():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("engine") or "").strip() != engine:
            continue
        return _endpoint_from(row, engine)
    return None


def _failed_provider(runtime: Any) -> _ProbeTarget | None:
    """Locate the Provider the failed Run was actually talking to.

    Recovery is a statement about one Provider.  Probing every configured
    endpoint both let an unrelated Provider that happens to be down block the
    wait, and let an outage of the Provider that served this Run count as
    recovered because another one answered.  The identity is therefore
    resolved once, from this run's own routing, and only that endpoint is
    probed.
    """

    engine = _active_engine(runtime)
    if engine == HER_V2_ENGINE:
        manager = getattr(runtime, "backend_manager", None)
        getter = getattr(manager, "get_her_v3_target", None)
        target = None
        if callable(getter):
            try:
                target = getter()
            except Exception:  # not on HERV3, or not configured yet
                target = None
        if target is not None:
            provider_id = str(getattr(target, "provider_id", "") or "").strip()
            provider = provider_id or str(getattr(target, "provider", "") or "").strip()
            target_engine = str(getattr(target, "provider", "") or "").strip()
            if provider_id:
                # A named Provider is called through its own profile.  Falling
                # back to whichever address the same engine happens to carry
                # would probe a different Provider and call this one recovered
                # while it is still down.
                url = _provider_profile_endpoint(
                    runtime, provider_id, target_engine
                ) or _agent_endpoint(runtime, target_engine)
            else:
                # A legacy engine-only selection runs on the Agent's adapter.
                url = _agent_endpoint(runtime, target_engine) or _engine_endpoint(
                    runtime, provider
                )
            if url is None:
                return None
            return _ProbeTarget(provider=provider or engine, url=url)
    # Every other engine talks to exactly the endpoint its adapter carries.
    agent_url = _agent_endpoint(runtime, engine)
    if agent_url is not None:
        return _ProbeTarget(provider=engine or "agent", url=agent_url)
    url = _engine_endpoint(runtime, engine)
    if url is None:
        # The instance-level default belongs to the default Provider itself,
        # so it is a fact about this run, not a stand-in for another one.
        url = _usable_endpoint(getattr(_config(runtime), "openrouter_url", ""))
    if url is None:
        return None
    return _ProbeTarget(provider=engine or "default", url=url)


def _probe_target(url: str) -> bool:
    """Ask one target whether it answers right now.

    A bare TCP connect only proves the port accepts sockets: a stalled TLS
    handshake or a dead HTTP layer still looks "up".  The probe therefore
    performs a real request and accepts any HTTP answer below 5xx as proof
    that the connection, TLS and response path are back.  Chain validation
    stays on: a certificate this machine rejects is not a recovered provider.
    """

    request = urllib.request.Request(
        url, method="GET", headers={"User-Agent": "HASHI-network-probe"}
    )
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_S):
            return True
    except urllib.error.HTTPError as exc:
        # An answer proves the connection, TLS and HTTP layers are back.  A
        # server-side 5xx still means requests fail, so it is not "recovered".
        return int(getattr(exc, "code", 0) or 0) < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _probe(runtime: Any) -> bool:
    """Report recovery only when the failed Run's own Provider answers."""

    target = _failed_provider(runtime)
    if target is None:
        logger.warning(
            "Network auto-resume cannot locate the failed Provider's endpoint "
            "for %s; recovery stays unconfirmed",
            str(getattr(runtime, "name", "") or "?"),
        )
        return False
    return _probe_target(target.url)


def _probe_slot(slot: _Slot) -> bool:
    """Ask the endpoint this wait was armed against, not today's route.

    Re-resolving at every tick let a route switch mid-wait silently move the
    probe onto a different Provider: the new one answering was reported as the
    failed one recovering.  The endpoint captured when the failure was handled
    is the only honest target for this wait.
    """

    url = str(slot.probe_url or "").strip()
    if not url:
        logger.warning(
            "Network auto-resume has no Provider endpoint bound for %s; "
            "recovery stays unconfirmed",
            slot.agent or "?",
        )
        return False
    return _probe_target(url)


async def _probe_async(target: Any) -> bool:
    if isinstance(target, _Slot):
        return await asyncio.to_thread(_probe_slot, target)
    return await asyncio.to_thread(_probe, target)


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


async def _fence_recovery(runtime: Any, slot: _Slot, request_id: str) -> bool:
    """Make a prompt a human already overrode impossible to execute.

    Withdrawing from the ready queue alone loses the race: the Worker claims
    items straight off the SessionQueue, so a prompt admitted after the cancel
    could already be claimed.  Fencing the Run durably — the same exact
    cancellation ``/stop`` uses — leaves the Run in a terminal state, and
    ``mark_request_running`` refuses a Run that is no longer ``queued``.  So
    the provider is never called, even when the executor got there first.
    """

    from orchestrator import runtime_cancel, runtime_session

    try:
        store = runtime_session.ensure_store(runtime)
        run = store.get_run_by_request(
            request_id, agent_id=str(getattr(runtime, "name", "") or "") or None
        )
        owner = runtime_session.owner_id(runtime, slot.owner_id)
        outcome = await runtime_cancel.cancel_session_run(
            runtime,
            owner_id=owner,
            session_id=str(run["session_id"]),
            run_id=str(run["run_id"]),
            request_id=str(request_id),
            reason="network_auto_resume_cancelled",
        )
    except Exception as exc:  # never let the cleanup break the runtime
        logger.warning(
            "Network auto-resume could not fence its recovery prompt for %s "
            "(%s): %s: %s",
            slot.agent,
            request_id,
            type(exc).__name__,
            exc,
        )
        return False
    logger.info(
        "Network auto-resume fenced recovery prompt %s for %s after human "
        "intervention (status=%s, terminal=%s)",
        request_id,
        slot.agent,
        (outcome or {}).get("status"),
        (outcome or {}).get("terminal"),
    )
    return True


async def _deliver_recovery(runtime: Any, slot: _Slot) -> None:
    """Queue the recovery prompt while staying cancellable the whole time.

    The slot is only released once the enqueue finished: a human message that
    arrives during the asynchronous admission must still find it, and the
    prompt that landed after that message is fenced so it can never run.
    """

    slot.delivering = True
    request_id: str | None = None
    try:
        if slot.cancelled:
            # The human overrode the outage while the probe was still running:
            # do not let the prompt become admissible in the first place.
            return
        request_id = await _inject_recovery(runtime, slot)
    finally:
        slot.delivering = False
        if current(runtime) is slot:
            setattr(runtime, SLOT_ATTR, None)
    if request_id is not None and slot.cancelled:
        if not await _fence_recovery(runtime, slot, request_id):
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
            if await _probe_async(slot):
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
    binding = _failed_provider(runtime)
    slot = _Slot(
        agent=agent,
        chat_id=chat_id,
        session_id=_session_id(item),
        session_surface=_clean_text(_item_field(item, "session_surface")),
        session_channel_key=_clean_text(_item_field(item, "session_channel_key")),
        owner_id=_clean_text(_item_field(item, "owner_id")),
        context_generation=_context_generation(item),
        deliver_to_telegram=bool(_item_field(item, "deliver_to_telegram")),
        code=str((failure_fields or {}).get("error_code") or ""),
        provider=binding.provider if binding is not None else "",
        probe_url=binding.url if binding is not None else "",
        armed_at=time.monotonic(),
        session_metadata=_session_metadata(item),
    )
    if binding is None:
        logger.warning(
            "Network auto-resume armed for %s without a resolvable Provider "
            "endpoint; recovery will stay unconfirmed",
            agent,
        )
    else:
        logger.info(
            "Network auto-resume armed for %s (provider=%s, endpoint=%s, code=%s)",
            agent,
            binding.provider,
            binding.url,
            slot.code,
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
