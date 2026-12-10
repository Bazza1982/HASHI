from __future__ import annotations

import asyncio
import html
import inspect
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from orchestrator import scheduler_recovery, ui_language
from orchestrator.flexible_backend_registry import is_cli_backend, public_backend_engine
from orchestrator.session_store import (
    SESSION_KIND_AGENT_ACTIVITY,
    SESSION_KIND_CONVERSATION,
    SessionConflict,
    SessionNotFound,
    SessionStore,
    TERMINAL_RUN_STATES,
)

logger = logging.getLogger("HASHI.RuntimeSession")
_SHARED_PRIMARY_SURFACES = frozenset({"telegram", "workbench"})
# Sources allowed to pin an explicit Workbench Session instead of the shared
# primary one.  ``session-api`` is the authenticated Session API;
# ``network-auto-resume`` is the outage recovery prompt, which must continue the
# Session of the Run that failed rather than the primary conversation.
_EXPLICIT_WORKBENCH_SESSION_SOURCES = frozenset(
    {"session-api", "network-auto-resume"}
)
_INTERNAL_NON_CHAT_SOURCES = frozenset({"startup", "system", "session_reset"})
AGENT_ACTIVITY_SURFACE = "agent-activity"
AGENT_ACTIVITY_CHANNEL = "runs"
_AGENT_ACTIVITY_SOURCES = frozenset(
    {
        "scheduler",
        "scheduler-retry",
        "scheduler-skill",
        "heartbeat",
        "cron",
        "proactive",
        "background:prompt",
        "background-job-event",
        "background_job_event",
    }
)


class ExecutionClaimLost(RuntimeError):
    """The durable Run was no longer claimable by this queue consumer."""

    code = "EXECUTION_CLAIM_LOST"


class TerminalResolutionPending(RuntimeError):
    """No owner-scoped canonical terminal Run can yet be projected safely."""

    code = "TERMINAL_RESOLUTION_PENDING"


@dataclass(frozen=True)
class TerminalResolution:
    """Canonical execution outcome plus non-execution terminal side errors."""

    payload: dict[str, Any]
    run: dict[str, Any]
    continuity_status: str
    side_errors: tuple[dict[str, str], ...] = ()


def is_agent_activity_source(source: Any) -> bool:
    """Return whether a request is Agent-owned work outside user chat history."""

    normalized = str(source or "").strip().casefold()
    if normalized == scheduler_recovery.RECOVERY_CONVERSATION_SOURCE:
        return False
    return normalized in _AGENT_ACTIVITY_SOURCES or normalized.startswith(
        ("scheduler:", "cron:", "heartbeat:", "proactive:", "background:")
    )


def is_agent_activity_request(item: Any) -> bool:
    return (
        str(getattr(item, "session_surface", "") or "").strip().casefold()
        == AGENT_ACTIVITY_SURFACE
        or is_agent_activity_source(getattr(item, "source", ""))
    )


def _active_engine(runtime: Any) -> str:
    config = getattr(runtime, "config", None)
    return str(
        getattr(config, "active_backend", None)
        or getattr(config, "engine", "")
        or ""
    )


def _active_backend(runtime: Any) -> Any:
    manager = getattr(runtime, "backend_manager", None)
    return getattr(manager, "current_backend", None) if manager else getattr(runtime, "backend", None)


def _uses_cli_session_semantics(engine: str) -> bool:
    return str(engine or "").strip().lower() != "her-v2" and is_cli_backend(engine)


def ensure_store(runtime: Any) -> SessionStore:
    store = getattr(runtime, "session_store", None)
    if isinstance(store, SessionStore):
        return store
    config = runtime.global_config
    configured_root = getattr(config, "bridge_home", None) or getattr(
        config, "project_root", None
    )
    if configured_root:
        store = SessionStore.from_global_config(config)
    else:
        # Focused tests and embedded callers sometimes provide only a workspace.
        # Keep their Session state local instead of falling back to the process CWD.
        workspace = Path(getattr(runtime, "workspace_dir", "."))
        store = SessionStore(
            workspace / "state" / "sessions.sqlite3",
            instance_id=str(getattr(config, "instance_id", "HASHI") or "HASHI"),
        )
    runtime.session_store = store
    return store


def owner_id(runtime: Any, explicit: str | None = None) -> str:
    if not explicit:
        from orchestrator.telegram_actor_scope import current_actor

        actor = current_actor(runtime)
        if actor is not None:
            return actor.owner_id
    return SessionStore.owner_id_for(runtime.global_config, explicit)


def request_metadata(runtime: Any, request_id: str | None) -> Mapping[str, Any]:
    """Return only the matching Run's frozen metadata."""
    key = str(request_id or "").strip()
    registry = getattr(runtime, "_request_meta_by_id", None)
    metadata = registry.get(key) if key and isinstance(registry, Mapping) else None
    if not isinstance(metadata, Mapping):
        current = getattr(runtime, "current_request_meta", None)
        metadata = (
            current if key and isinstance(current, Mapping)
            and str(current.get("request_id") or "").strip() == key else None
        )
    return metadata if isinstance(metadata, Mapping) else {}


def request_owner_id(runtime: Any, request_id: str | None) -> str:
    """Resolve an exact Run's frozen owner without using another active Run."""
    metadata = request_metadata(runtime, request_id)
    explicit = str(metadata.get("owner_id") or "").strip() if metadata else ""
    return owner_id(runtime, explicit or None)


def request_session_id(runtime: Any, request_id: str | None) -> str | None:
    session = str(request_metadata(runtime, request_id).get("hashi_session_id") or "").strip()
    return session or None


def _telegram_owner_actor_id(runtime: Any) -> int | None:
    """Return the configured owner identity, never an allowlist fallback."""
    from orchestrator.telegram_actor_scope import scoped_access_enabled

    if scoped_access_enabled(runtime):
        from orchestrator.telegram_actor_scope import runtime_snapshot

        try:
            return runtime_snapshot(runtime).primary_user_id
        except (OSError, ValueError, TypeError, LookupError):
            return None
    try:
        actor_id = int(getattr(runtime.global_config, "authorized_id", 0) or 0)
    except (TypeError, ValueError):
        return None
    return actor_id or None


def _telegram_actor_authorized(runtime: Any, actor_id: int) -> bool:
    """Re-evaluate the current Telegram actor allowlist on every use."""

    checker = getattr(runtime, "_is_authorized_user", None)
    if callable(checker):
        try:
            return bool(checker(actor_id))
        except Exception:
            return False
    for raw in getattr(runtime, "_authorized_telegram_ids", ()):
        try:
            if int(raw) == actor_id:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _telegram_egress_allowed(runtime: Any, *, actor_id: int, chat_id: int) -> bool:
    """Re-evaluate current channel governance before proactive delivery."""

    try:
        gate = getattr(runtime, "_channel_gate", None)
        if gate is None:
            getter = getattr(runtime, "_get_channel_gate", None)
            if callable(getter):
                gate = getter()
            else:
                from orchestrator.enterprise.channel_gate import EnterpriseChannelGate

                gate = EnterpriseChannelGate.from_global_config(runtime.global_config)
        result = gate.check_egress(
            "telegram",
            actor_id=actor_id,
            user_id=str(actor_id),
            agent_id=getattr(runtime, "name", None),
            audit_context={
                "chat_id": chat_id,
                "source_channel": "durable_proactive_route",
            },
        )
    except Exception:
        logger.warning("Could not revalidate Telegram proactive egress", exc_info=True)
        return False
    if not result.allowed:
        logger.warning(
            "Denied Telegram proactive egress after route revalidation: "
            "agent=%s actor=%s chat=%s reason=%s",
            getattr(runtime, "name", None),
            actor_id,
            chat_id,
            result.reason,
        )
        return False
    return True


def _publish_route_metadata(runtime: Any) -> None:
    publisher = getattr(runtime, "_publish_worker_metadata", None)
    if not callable(publisher):
        return
    try:
        loop = asyncio.get_running_loop()
        result = publisher()
        if inspect.isawaitable(result):
            loop.create_task(result)
    except RuntimeError:
        # Runtime construction and isolated tests may not have an active loop.
        return
    except Exception:
        logger.warning("Could not publish updated Telegram route metadata", exc_info=True)


def record_telegram_route(
    runtime: Any,
    *,
    chat_id: Any,
    explicit_owner_id: str | None = None,
    session_id: str | None = None,
    actor_id: Any | None = None,
) -> int:
    """Persist an observed authorized Telegram endpoint in PAO Session state."""

    try:
        resolved_chat_id = int(str(chat_id).strip())
    except (TypeError, ValueError) as exc:
        raise SessionConflict("Telegram channel key must be a non-zero integer") from exc
    if resolved_chat_id == 0:
        raise SessionConflict("Telegram channel key must be a non-zero integer")
    resolved_actor_id: int | None = None
    actor_role: str | None = None
    if actor_id is not None:
        try:
            resolved_actor_id = int(str(actor_id).strip())
        except (TypeError, ValueError) as exc:
            raise SessionConflict("Telegram actor must be a non-zero integer") from exc
        if resolved_actor_id == 0:
            raise SessionConflict("Telegram actor must be a non-zero integer")
        if not _telegram_actor_authorized(runtime, resolved_actor_id):
            raise SessionConflict("Telegram actor is no longer authorized")
        actor_role = (
            "owner"
            if resolved_actor_id == _telegram_owner_actor_id(runtime)
            else "secondary"
        )
    store = ensure_store(runtime)
    resolved_owner = owner_id(runtime, explicit_owner_id)
    selected = (
        store.get_session(
            session_id,
            owner_id=resolved_owner,
            agent_id=runtime.name,
            include_deleted=False,
        )
        if session_id is not None
        else store.resolve_primary_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            establish=True,
        )
    )
    store.bind_channel(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        surface="telegram",
        channel_key=str(resolved_chat_id),
        session_id=selected["session_id"],
        actor_id=resolved_actor_id,
        actor_role=actor_role,
    )
    _publish_route_metadata(runtime)
    return resolved_chat_id


def _restore_telegram_chat_from_ingress(
    runtime: Any,
    *,
    store: SessionStore,
    resolved_owner: str,
) -> int | None:
    """Migrate a pre-binding route by matching its opaque FC endpoint."""

    ingress = store.latest_frontend_ingress(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        connector_id="telegram",
    )
    if ingress is None:
        return None
    from orchestrator.frontend_connector_registry import endpoint_id_for

    owner_actor_id = _telegram_owner_actor_id(runtime)
    if owner_actor_id is None or not _telegram_actor_authorized(
        runtime, owner_actor_id
    ):
        return None
    candidates = [owner_actor_id]
    matches = [
        candidate
        for candidate in candidates
        if endpoint_id_for(
            ingress["connector_id"],
            ingress_transport=ingress["ingress_transport"],
            channel_key=str(candidate),
        )
        == ingress["endpoint_id"]
    ]
    if len(matches) != 1:
        return None
    selected = store.resolve_primary_session(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        establish=True,
    )
    store.bind_channel(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        surface="telegram",
        channel_key=str(matches[0]),
        session_id=selected["session_id"],
        actor_id=owner_actor_id,
        actor_role="owner",
    )
    return matches[0]


def _bind_owner_direct_telegram_chat(
    runtime: Any,
    *,
    store: SessionStore,
    resolved_owner: str,
    owner_actor_id: int,
) -> int:
    """Persist the configured owner's unambiguous private Telegram route."""

    selected = store.resolve_primary_session(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        establish=True,
    )
    store.bind_channel(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        surface="telegram",
        channel_key=str(owner_actor_id),
        session_id=selected["session_id"],
        actor_id=owner_actor_id,
        actor_role="owner",
    )
    return owner_actor_id


def primary_telegram_chat_id(runtime: Any) -> int | None:
    """Return a currently authorized owner route for proactive Telegram work.

    The configured owner may establish the proactive destination. Secondary
    authorized users may converse through their frozen inbound Run routes, but
    their activity never selects or replaces this destination.
    """

    store = ensure_store(runtime)
    resolved_owner = owner_id(runtime)
    owner_actor_id = _telegram_owner_actor_id(runtime)
    if owner_actor_id is None or not _telegram_actor_authorized(
        runtime, owner_actor_id
    ):
        return None
    binding = store.latest_channel_binding(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        surface="telegram",
        actor_id=owner_actor_id,
        channel_key=owner_actor_id,
    )
    if binding is not None:
        try:
            chat_id = int(str(binding["channel_key"]).strip())
        except (KeyError, TypeError, ValueError):
            chat_id = 0
        if not chat_id:
            return None
        if binding.get("actor_role") != "owner":
            # A replacement Telegram account can already have a durable direct
            # route recorded as ``secondary`` under the same stable PAO owner
            # scope.  Promote only the newly configured owner's unambiguous
            # private chat; never promote a group, a legacy actor-less route,
            # or an allowlist position.
            if (
                str(binding.get("actor_id") or "") != str(owner_actor_id)
                or chat_id != owner_actor_id
            ):
                return None
            store.bind_channel(
                owner_id=resolved_owner,
                agent_id=runtime.name,
                surface="telegram",
                channel_key=str(chat_id),
                session_id=str(binding["session_id"]),
                actor_id=owner_actor_id,
                actor_role="owner",
            )
        if _telegram_egress_allowed(
            runtime, actor_id=owner_actor_id, chat_id=chat_id
        ):
            return chat_id
        return None
    restored = _restore_telegram_chat_from_ingress(
        runtime,
        store=store,
        resolved_owner=resolved_owner,
    )
    if restored and _telegram_egress_allowed(
        runtime, actor_id=owner_actor_id, chat_id=restored
    ):
        return restored
    if restored:
        return None

    # A Telegram private chat uses the same numeric identity as its user.  If
    # no durable or legacy endpoint exists after a Worker restart, bootstrap
    # only the explicitly configured owner -- never an allowlist position or
    # secondary actor -- and re-run both authorization and channel governance.
    if owner_actor_id <= 0:
        return None
    if not _telegram_egress_allowed(
        runtime, actor_id=owner_actor_id, chat_id=owner_actor_id
    ):
        return None
    return _bind_owner_direct_telegram_chat(
        runtime,
        store=store,
        resolved_owner=resolved_owner,
        owner_actor_id=owner_actor_id,
    )


def initialize_runtime_sessions(runtime: Any) -> dict[str, Any]:
    store = ensure_store(runtime)
    default = store.ensure_default_session(owner_id=owner_id(runtime), agent_id=runtime.name)
    store.set_promotion_schedule(agent_id=runtime.name)
    runtime.default_session_id = default["session_id"]
    runtime._session_memory_stores = {}
    return default


def _usable_channel_key(value: Any) -> str:
    """Return a real channel key; zero and blank are unresolved sentinels.

    Runtime admission fills ``chat_id`` from the Agent's durable primary
    Telegram route.  A Workbench-only Agent has no such route, so the lookup
    yields ``0``.  That must mean "no channel", exactly like ``None``, and
    must never become a Telegram binding named "0".
    """

    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return "" if text == "0" else text


def _surface_and_channel(
    runtime: Any,
    *,
    source: str,
    chat_id: Any,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[str, str, bool]:
    del runtime
    metadata = dict(metadata or {})
    explicit_surface = str(metadata.get("session_surface") or "").strip().lower()
    explicit_channel = _usable_channel_key(metadata.get("session_channel_key"))
    resolved_channel = _usable_channel_key(chat_id)
    normalized = str(source or "").strip().lower()
    if normalized == scheduler_recovery.RECOVERY_CONVERSATION_SOURCE:
        return (
            scheduler_recovery.RECOVERY_CONVERSATION_SURFACE,
            scheduler_recovery.RECOVERY_CONVERSATION_CHANNEL,
            False,
        )
    if is_agent_activity_source(normalized):
        return AGENT_ACTIVITY_SURFACE, AGENT_ACTIVITY_CHANNEL, False
    if explicit_surface:
        return explicit_surface, explicit_channel or "default", False
    if "whatsapp" in normalized or normalized.startswith("wa:"):
        return "whatsapp", explicit_channel or resolved_channel or "default", False
    if normalized in {
        "text",
        "photo",
        "voice",
        "audio",
        "video",
        "document",
        "sticker",
        "multimodal",
    }:
        channel = explicit_channel or resolved_channel
        if channel:
            return "telegram", channel, False
        return "workbench", "default", False
    if normalized.startswith(("bridge:", "bridge-transfer:", "bridge-fork:")):
        return "bridge", explicit_channel or "default", True
    if normalized.startswith(("hchat-reply:", "protocol:")):
        # An internal HChat receipt or Exchange reply borrows the Agent's
        # durable primary Telegram chat id only as a display handle.  It did
        # not arrive through Telegram, so it must not claim a Telegram Session
        # or a Telegram delivery route: it belongs to the Agent's shared
        # Workbench Session, which is where the peer conversation is visible.
        return "workbench", explicit_channel or "default", False
    if normalized.startswith(("api", "browser", "workbench", "session-api")):
        return "workbench", explicit_channel or "default", False
    # Telegram command-generated sources include skill:, wiki:, handoff,
    # park-load, retry-handoff, and voice_transcript. They carry the Telegram
    # chat ID even though their source is not a media handler name. An
    # unresolved 0/blank key carries no channel, so the request belongs to the
    # shared Workbench Session instead of a Telegram route named "0".
    if chat_id is not None:
        channel = explicit_channel or resolved_channel
        if channel:
            return "telegram", channel, False
    return "workbench", explicit_channel or "default", False


def resolve_request_session(
    runtime: Any,
    *,
    source: str,
    chat_id: Any,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str, str]:
    metadata = dict(metadata or {})
    resolved_owner = owner_id(runtime, str(metadata.get("owner_id") or "") or None)
    surface, channel_key, default_only = _surface_and_channel(
        runtime, source=source, chat_id=chat_id, metadata=metadata
    )
    store = ensure_store(runtime)
    explicit_session_id = str(metadata.get("session_id") or "") or None
    if surface == AGENT_ACTIVITY_SURFACE:
        session = store.ensure_agent_activity_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
        )
        if (
            explicit_session_id is not None
            and explicit_session_id != session["session_id"]
        ):
            raise SessionConflict("Agent activity Session changed during admission")
        if session.get("session_kind") != SESSION_KIND_AGENT_ACTIVITY:
            raise SessionConflict("Agent activity resolved to a conversation Session")
    elif (
        explicit_session_id is not None
        and surface == "workbench"
        and str(source or "").strip().casefold()
        in _EXPLICIT_WORKBENCH_SESSION_SOURCES
    ):
        # The authenticated Session API validates owner, Agent and generation.
        # Its selected Workbench view need not change the shared primary binding.
        # ``network-auto-resume`` continues the Session its failed Run belonged
        # to; sending that prompt to the shared primary conversation would put
        # it in a conversation that never saw the work.
        session = store.resolve_session(
            owner_id=resolved_owner, agent_id=runtime.name, surface=surface,
            channel_key=channel_key, explicit_session_id=explicit_session_id,
            default_only=False,
        )
    elif (
        surface in _SHARED_PRIMARY_SURFACES
        or str(source or "").strip().casefold()
        == scheduler_recovery.RECOVERY_CONVERSATION_SOURCE
    ):
        session = store.resolve_primary_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            establish=True,
        )
        if explicit_session_id is not None and explicit_session_id != session["session_id"]:
            raise SessionConflict("shared conversation changed during admission")
    else:
        session = store.resolve_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            surface=surface,
            channel_key=channel_key,
            explicit_session_id=explicit_session_id,
            default_only=default_only,
        )
    if surface == "telegram":
        record_telegram_route(
            runtime,
            chat_id=channel_key,
            explicit_owner_id=resolved_owner,
            session_id=session["session_id"],
        )
    return session, resolved_owner, surface, channel_key


def accept_request(
    runtime: Any,
    *,
    request_id: str,
    chat_id: Any,
    prompt: str,
    source: str,
    request_metadata: Mapping[str, Any] | None,
    request_content: Mapping[str, Any] | None,
    idempotency_key: str | None,
) -> tuple[dict[str, Any], Any | None, str, str, str]:
    session, resolved_owner, surface, channel_key = resolve_request_session(
        runtime, source=source, chat_id=chat_id, metadata=request_metadata
    )
    metadata = dict(request_metadata or {})
    expected_session_id = str(metadata.get("session_id") or "").strip()
    expected_owner = str(metadata.get("owner_id") or "").strip()
    expected_surface = str(metadata.get("session_surface") or "").strip().casefold()
    expected_channel = str(metadata.get("session_channel_key") or "").strip()
    if (
        (expected_session_id and expected_session_id != session["session_id"])
        or (expected_owner and expected_owner != resolved_owner)
        or (expected_surface and expected_surface != surface)
        or (expected_channel and expected_channel != channel_key)
    ):
        raise SessionConflict("request route changed during admission")
    route = metadata.get("_run_delivery_route")
    message_context = metadata.get("message_context_snapshot")
    if route is not None:
        from orchestrator.frontend_delivery import project_run_delivery_route

        try:
            projected_route = project_run_delivery_route(route)
        except ValueError as exc:
            raise SessionConflict("request delivery route is invalid") from exc
        if not isinstance(message_context, Mapping) or dict(
            message_context.get("output_destination") or {}
        ) != projected_route:
            raise SessionConflict("request PCM route projection is inconsistent")
    if str(source or "").strip().lower() in _INTERNAL_NON_CHAT_SOURCES:
        return session, None, resolved_owner, surface, channel_key
    blocks = metadata.get("session_message_content")
    if isinstance(blocks, list):
        blocks = [dict(block) for block in blocks if isinstance(block, Mapping)]
    elif isinstance(request_content, Mapping) and isinstance(request_content.get("content"), list):
        blocks = [
            dict(block)
            for block in request_content["content"]
            if isinstance(block, Mapping)
        ]
    else:
        blocks = None
    persistent_text = (
        str(metadata.get("session_message_text") or "")
        if "session_message_text" in metadata
        else prompt
    )
    explicit_expected_generation = metadata.get("session_context_generation")
    expected_generation = (
        explicit_expected_generation
        if explicit_expected_generation is not None
        else int(session["context_generation"])
    )
    if source == "hal" and str(idempotency_key or "").startswith("hal:"):
        from orchestrator.automation_events import hal_takeover_round

        round_number = hal_takeover_round(metadata.get("hal_takeover_round"))
        if round_number is not None:
            message_context = dict(message_context) if isinstance(message_context, Mapping) else {}
            message_context["hal_takeover_round"] = round_number

    from orchestrator.fingerprint.runtime import admission_policy
    accepted = ensure_store(runtime).accept_run(
        session_id=session["session_id"],
        owner_id=resolved_owner,
        agent_id=runtime.name,
        request_id=request_id,
        text=persistent_text,
        source=source,
        idempotency_key=str(idempotency_key or f"legacy:{request_id}"),
        display_text=(
            metadata.get("session_message_display_text")
            if "session_message_display_text" in metadata
            else None
        ),
        expected_context_generation=expected_generation,
        execution_mode=str(metadata.get("execution_mode") or "") or None,
        content=blocks,
        parent_run_id=str(metadata.get("parent_run_id") or "") or None,
        response_preferences=(
            metadata.get("response_preferences")
            if isinstance(metadata.get("response_preferences"), Mapping)
            else None
        ),
        message_context=message_context if isinstance(message_context, Mapping) else None,
        delivery_route=(
            metadata.get("_run_delivery_route")
            if isinstance(metadata.get("_run_delivery_route"), Mapping)
            else None
        ),
        fingerprint_policy=admission_policy(runtime),
        agent_workspace=getattr(runtime, "workspace_dir", None),
    )
    return session, accepted, resolved_owner, surface, channel_key


def current_session(
    runtime: Any,
    *,
    surface: str,
    channel_key: str,
    explicit_owner_id: str | None = None,
    explicit_session_id: str | None = None,
) -> dict[str, Any]:
    store = ensure_store(runtime)
    resolved_owner = owner_id(runtime, explicit_owner_id)
    if str(surface or "").strip().casefold() in _SHARED_PRIMARY_SURFACES and not explicit_session_id:
        return store.resolve_primary_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
        )
    return store.resolve_session(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        surface=surface,
        channel_key=channel_key,
        explicit_session_id=explicit_session_id,
    )


def _update_session_route(runtime: Any, update: Any) -> tuple[str, str, str, str | None]:
    surface = str(
        getattr(update, "_hashi_session_surface", None) or "telegram"
    ).strip().lower()
    channel_key = str(
        getattr(update, "_hashi_session_channel_key", None) or ""
    ).strip()
    if not channel_key:
        chat = getattr(getattr(update, "effective_chat", None), "id", None)
        if chat is None:
            query = getattr(update, "callback_query", None)
            chat = getattr(getattr(query, "message", None), "chat_id", "default")
        channel_key = str(chat)
    resolved_owner = owner_id(
        runtime,
        str(getattr(update, "_hashi_session_owner_id", None) or "") or None,
    )
    explicit_session_id = (
        str(getattr(update, "_hashi_session_id", None) or "").strip() or None
    )
    return surface, channel_key, resolved_owner, explicit_session_id


def current_session_for_update(runtime: Any, update: Any) -> dict[str, Any]:
    surface, channel_key, resolved_owner, explicit_session_id = _update_session_route(
        runtime, update
    )
    return current_session(
        runtime,
        surface=surface,
        channel_key=channel_key,
        explicit_owner_id=resolved_owner,
        explicit_session_id=explicit_session_id,
    )


def publish_frontend_message(
    runtime: Any,
    *,
    role: str,
    text: str,
    source: str,
    publication_id: str,
    surface: str,
    channel_key: str,
    explicit_owner_id: str | None = None,
    explicit_session_id: str | None = None,
    content_format: str = "plain-text",
    adopt_stored_content_format: bool = False,
    presentation_channel: str = "command",
    message_context: Mapping[str, Any] | None = None,
    expected_context_generation: int | None = None,
    frozen_delivery_route: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Commit a frontend event and endpoint task before the transport effect."""

    from orchestrator.frontend_projection import (
        build_frontend_presentation_context,
    )

    store = ensure_store(runtime)
    resolved_owner = owner_id(runtime, explicit_owner_id)
    normalized_surface = str(surface or "").strip().casefold()
    if normalized_surface in _SHARED_PRIMARY_SURFACES and explicit_session_id is None:
        session = store.resolve_primary_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            establish=True,
        )
    else:
        session = store.resolve_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            surface=normalized_surface,
            channel_key=str(channel_key),
            explicit_session_id=explicit_session_id,
        )
    publication_key = (
        f"{normalized_surface}:{channel_key}:publication:{publication_id}"
    )
    if adopt_stored_content_format:
        # A publisher that omits the format keeps the format already frozen on
        # its committed notice, so a retry is an idempotent replay rather than
        # a format conflict.
        stored_format = store.stored_presentation_content_format(
            session_id=session["session_id"],
            owner_id=resolved_owner,
            agent_id=runtime.name,
            idempotency_key=publication_key,
        )
        if stored_format:
            content_format = stored_format
    canonical_message_context = build_frontend_presentation_context(
        text=text,
        content_format=content_format,
        presentation_channel=presentation_channel,
        message_context=message_context,
    )
    from orchestrator.frontend_delivery import (
        configured_owner_mirror_destinations,
        freeze_run_delivery_route,
    )

    delivery_route = frozen_delivery_route or freeze_run_delivery_route(
        message_source_id=normalized_surface,
        session_surface=normalized_surface,
        session_channel_key=str(channel_key),
        chat_id=str(channel_key),
        telegram_requested=normalized_surface == "telegram",
        additional_mirrors=configured_owner_mirror_destinations(
            request_metadata={"owner_id": resolved_owner},
            state_root=getattr(runtime.global_config, "bridge_home", None),
        ),
    )
    message = store.append_presentation_message(
        session_id=session["session_id"],
        owner_id=resolved_owner,
        agent_id=runtime.name,
        role=role,
        text=text,
        source=source,
        idempotency_key=publication_key,
        content_format=content_format,
        presentation_channel=presentation_channel,
        history_eligible=False,
        message_context=canonical_message_context,
        outbox=True,
        delivery_route=delivery_route,
        expected_context_generation=expected_context_generation,
    )
    return {
        **message,
        "owner_id": resolved_owner,
        "surface": normalized_surface,
        "channel_key": str(channel_key),
    }


def publish_frontend_media_notification(
    runtime: Any,
    *,
    filename: str,
    media_type: str,
    payload: bytes,
    sha256: str,
    caption: str,
    publication_id: str,
    surface: str,
    channel_key: str,
    semantic_role: str = "",
    presentation_role: str = "",
    explicit_owner_id: str | None = None,
    explicit_session_id: str | None = None,
    expected_context_generation: int | None = None,
    origin_only: bool = False,
) -> dict[str, Any]:
    """Commit media before transport; explicit retrieval can exclude all mirrors."""

    store = ensure_store(runtime)
    resolved_owner = owner_id(runtime, explicit_owner_id)
    normalized_surface = str(surface or "").strip().casefold()
    if normalized_surface in _SHARED_PRIMARY_SURFACES and explicit_session_id is None:
        session = store.resolve_primary_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            establish=True,
        )
    else:
        session = store.resolve_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            surface=normalized_surface,
            channel_key=str(channel_key),
            explicit_session_id=explicit_session_id,
        )
    if (
        expected_context_generation is not None
        and int(session["context_generation"]) != int(expected_context_generation)
    ):
        raise SessionConflict(
            "session context changed before frontend media publication"
        )
    stable_id = str(publication_id or "").strip()
    if not stable_id:
        raise ValueError("media notification publication_id is required")
    is_audio = str(media_type or "").strip().casefold().startswith("audio/")
    resolved_role = str(semantic_role or "").strip().casefold()
    resolved_presentation_role = str(
        presentation_role or ""
    ).strip().casefold()
    if resolved_presentation_role not in {
        "",
        "audio",
        "document",
        "image",
        "photo",
        "video",
        "voice",
    }:
        raise ValueError("media notification presentation role is invalid")
    if is_audio:
        resolved_role = resolved_role or "audio_attachment"
        if resolved_role not in {"audio_attachment", "voice_message"}:
            raise ValueError("media notification audio role is invalid")
    elif resolved_role:
        raise ValueError("media notification role is only supported for audio")
    attachment = store.stage_attachment(
        session_id=str(session["session_id"]),
        owner_id=resolved_owner,
        filename=str(filename),
        media_type=str(media_type),
        size_bytes=len(payload),
        sha256=str(sha256),
        semantic_role=resolved_role,
        # Message references protect their bytes independently of staging TTL.
        # Abandoned explicit retrieval staging must not remain indefinitely.
        retention_indefinite=not origin_only,
        retention_seconds=86400 if origin_only else None,
        idempotency_key=f"explicit-media:{stable_id}:asset",
    )
    store.upload_attachment_bytes(
        session_id=str(session["session_id"]),
        owner_id=resolved_owner,
        attachment_id=str(attachment["attachment_id"]),
        payload=payload,
        audio_direction="output",
    )
    store.commit_attachment(
        session_id=str(session["session_id"]),
        owner_id=resolved_owner,
        attachment_id=str(attachment["attachment_id"]),
    )
    from orchestrator.frontend_delivery import (
        configured_owner_mirror_destinations,
        freeze_run_delivery_route,
    )
    from orchestrator.frontend_projection import (
        build_frontend_presentation_context,
    )

    route = freeze_run_delivery_route(
        message_source_id=normalized_surface,
        session_surface=normalized_surface,
        session_channel_key=str(channel_key),
        chat_id=str(channel_key),
        telegram_requested=normalized_surface == "telegram",
        additional_mirrors=() if origin_only else configured_owner_mirror_destinations(
            request_metadata={"owner_id": resolved_owner},
            state_root=getattr(runtime.global_config, "bridge_home", None),
        ),
    )
    message = store.append_presentation_message(
        session_id=str(session["session_id"]),
        owner_id=resolved_owner,
        agent_id=runtime.name,
        role="assistant",
        text="",
        source=f"{normalized_surface}.explicit-media",
        idempotency_key=(
            f"{normalized_surface}:{channel_key}:publication:{stable_id}"
        ),
        presentation_channel="notification",
        history_eligible=False,
        message_context=build_frontend_presentation_context(
            text="",
            content_format="plain-text",
            presentation_channel="notification",
        ),
        content=[
            {
                "type": "media",
                "attachment_id": str(attachment["attachment_id"]),
                "caption": str(caption or ""),
                **({"semantic_role": resolved_role} if resolved_role else {}),
                **(
                    {"presentation_role": resolved_presentation_role}
                    if resolved_presentation_role
                    else {}
                ),
            }
        ],
        outbox=True,
        delivery_route=route,
        expected_context_generation=expected_context_generation,
    )
    publication = {
        **message,
        "owner_id": resolved_owner,
        "surface": normalized_surface,
        "channel_key": str(channel_key),
        "attachment_id": str(attachment["attachment_id"]),
    }
    from orchestrator.frontend_optional_egress import (
        schedule_persisted_frontend_media_event,
    )

    if not origin_only:
        schedule_persisted_frontend_media_event(
            runtime,
            target={
                "session_id": str(message["session_id"]),
                "event_id": str(message["delivery_event_id"]),
            },
            owner_id=resolved_owner,
            source_event_id=str(message["delivery_event_id"]),
        )
    return publication


def publish_owner_mirror_media_notification(
    runtime: Any,
    *,
    filename: str,
    media_type: str,
    payload: bytes,
    sha256: str,
    caption: str,
    publication_id: str,
    semantic_role: str = "",
    presentation_role: str = "",
    explicit_owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Publish media only to enabled registry-declared owner mirrors.

    The durable event lives in the Agent's internal activity Session so an
    optional mirror cannot create a duplicate row in the active conversation.
    Its route has no primary destination; configured owner mirrors are frozen
    by ``publish_frontend_media_notification`` before any Connector I/O.
    """

    resolved_owner = owner_id(runtime, explicit_owner_id)
    from orchestrator.frontend_delivery import (
        configured_owner_mirror_destinations,
    )

    destinations = configured_owner_mirror_destinations(
        request_metadata={"owner_id": resolved_owner},
        state_root=getattr(runtime.global_config, "bridge_home", None),
    )
    if not destinations:
        return None
    store = ensure_store(runtime)
    session = store.ensure_agent_activity_session(
        owner_id=resolved_owner,
        agent_id=runtime.name,
    )
    return publish_frontend_media_notification(
        runtime,
        filename=filename,
        media_type=media_type,
        payload=payload,
        sha256=sha256,
        caption=caption,
        publication_id=publication_id,
        surface="hashi.internal",
        channel_key="owner-mirror-media",
        semantic_role=semantic_role,
        presentation_role=presentation_role,
        explicit_owner_id=resolved_owner,
        explicit_session_id=str(session["session_id"]),
    )


def publish_frontend_media_notification_for_update(
    runtime: Any,
    update: Any,
    *,
    filename: str,
    media_type: str,
    payload: bytes,
    sha256: str,
    caption: str,
    publication_id: str,
    semantic_role: str = "",
    presentation_role: str = "",
    origin_only: bool = False,
) -> dict[str, Any]:
    """Publish media to the exact Session and generation that opened the UI."""

    surface, channel_key, resolved_owner, explicit_session_id = (
        _update_session_route(runtime, update)
    )
    expected_generation = getattr(
        update, "_hashi_session_context_generation", None
    )
    return publish_frontend_media_notification(
        runtime,
        filename=filename,
        media_type=media_type,
        payload=payload,
        sha256=sha256,
        caption=caption,
        publication_id=publication_id,
        surface=surface,
        channel_key=channel_key,
        semantic_role=semantic_role,
        presentation_role=presentation_role,
        explicit_owner_id=resolved_owner,
        explicit_session_id=explicit_session_id,
        expected_context_generation=expected_generation,
        origin_only=origin_only,
    )


def publish_frontend_message_for_update(
    runtime: Any,
    update: Any,
    *,
    role: str,
    text: str,
    source: str,
    publication_id: str,
    content_format: str = "plain-text",
    presentation_channel: str = "command",
    message_context: Mapping[str, Any] | None = None,
    session_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    surface, channel_key, resolved_owner, explicit_session_id = (
        _update_session_route(runtime, update)
    )
    expected_generation = getattr(update, "_hashi_session_context_generation", None)
    if isinstance(session_binding, Mapping):
        # A command that already returned keeps the Session its own rendition was
        # published on, even when the shared primary conversation moved on while
        # its background work was still running.
        surface = str(session_binding.get("surface") or surface)
        channel_key = str(session_binding.get("channel_key") or channel_key)
        resolved_owner = str(session_binding.get("owner_id") or resolved_owner)
        explicit_session_id = (
            str(session_binding.get("session_id") or "") or explicit_session_id
        )
        expected_generation = session_binding.get(
            "context_generation", expected_generation
        )
    frozen_route = None
    if getattr(update, "_hashi_origin_only", False):
        from orchestrator.frontend_delivery import freeze_run_delivery_route
        frozen_route = freeze_run_delivery_route(
            message_source_id=surface, session_surface=surface, session_channel_key=channel_key,
            chat_id=channel_key, telegram_requested=surface == "telegram", additional_mirrors=())
    return publish_frontend_message(
        runtime,
        role=role,
        text=text,
        source=source,
        publication_id=publication_id,
        surface=surface,
        channel_key=channel_key,
        frozen_delivery_route=frozen_route,
        explicit_owner_id=resolved_owner,
        explicit_session_id=explicit_session_id,
        content_format=content_format,
        presentation_channel=presentation_channel,
        message_context=message_context,
        expected_context_generation=expected_generation,
    )


def record_frontend_message_for_update(
    runtime: Any,
    update: Any,
    *,
    role: str,
    text: str,
    source: str,
    transport_message_id: Any = None,
    content_format: str = "plain-text",
    presentation_channel: str = "command",
    message_context: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Best-effort projection of text already visible on one frontend."""

    message = getattr(update, "effective_message", None) or getattr(
        update, "message", None
    )
    stable_id = transport_message_id or getattr(message, "message_id", None)
    if stable_id is None:
        stable_id = getattr(update, "update_id", None)
    if stable_id is None or not str(text or "").strip():
        return None
    try:
        surface, channel_key, resolved_owner, explicit_session_id = (
            _update_session_route(runtime, update)
        )
        return record_frontend_message(
            runtime,
            role=role,
            text=text,
            source=source,
            transport_message_id=stable_id,
            surface=surface,
            channel_key=channel_key,
            explicit_owner_id=resolved_owner,
            explicit_session_id=explicit_session_id,
            content_format=content_format,
            presentation_channel=presentation_channel,
            message_context=message_context,
        )
    except Exception as exc:  # presentation mirroring must never block delivery
        target_logger = getattr(runtime, "logger", None) or logger
        target_logger.warning(
            "Frontend-visible message projection failed for %s (%s)",
            getattr(runtime, "name", "unknown"),
            type(exc).__name__,
        )
        return None


def record_frontend_message(
    runtime: Any,
    *,
    role: str,
    text: str,
    source: str,
    transport_message_id: Any,
    surface: str,
    channel_key: str,
    explicit_owner_id: str | None = None,
    explicit_session_id: str | None = None,
    content_format: str = "plain-text",
    presentation_channel: str = "command",
    message_context: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Record successfully delivered semantic text for another frontend."""

    if transport_message_id is None or not str(text or "").strip():
        return None
    try:
        from orchestrator.frontend_projection import (
            build_frontend_presentation_context,
        )

        canonical_message_context = build_frontend_presentation_context(
            text=text,
            content_format=content_format,
            presentation_channel=presentation_channel,
            message_context=message_context,
        )
        store = ensure_store(runtime)
        resolved_owner = owner_id(runtime, explicit_owner_id)
        normalized_surface = str(surface or "").strip().casefold()
        if normalized_surface in _SHARED_PRIMARY_SURFACES and explicit_session_id is None:
            session = store.resolve_primary_session(
                owner_id=resolved_owner,
                agent_id=runtime.name,
                establish=True,
            )
        else:
            session = store.resolve_session(
                owner_id=resolved_owner,
                agent_id=runtime.name,
                surface=normalized_surface,
                channel_key=channel_key,
                explicit_session_id=explicit_session_id,
            )
        return store.append_presentation_message(
            session_id=session["session_id"],
            owner_id=resolved_owner,
            agent_id=runtime.name,
            role=role,
            text=text,
            source=source,
            idempotency_key=(
                f"{normalized_surface}:{channel_key}:"
                f"{str(role).casefold()}:{transport_message_id}"
            ),
            content_format=content_format,
            presentation_channel=presentation_channel,
            history_eligible=False,
            message_context=canonical_message_context,
        )
    except Exception as exc:  # presentation mirroring must never block delivery
        target_logger = getattr(runtime, "logger", None) or logger
        target_logger.warning(
            "Frontend-visible message projection failed for %s (%s)",
            getattr(runtime, "name", "unknown"),
            type(exc).__name__,
        )
        return None


def record_frontend_delivery_receipt(
    runtime: Any,
    *,
    session_id: str,
    owner_id: str,
    receipt: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Best-effort persistence of one connector adapter's transport receipt."""

    try:
        store = ensure_store(runtime)
        return store.record_frontend_delivery_receipt(
            session_id=str(session_id),
            owner_id=str(owner_id),
            receipt=receipt,
        )
    except Exception as exc:
        target_logger = getattr(runtime, "logger", None) or logger
        target_logger.warning(
            "Frontend delivery receipt persistence failed for %s (%s)",
            getattr(runtime, "name", "unknown"),
            type(exc).__name__,
        )
        return None


def claim_run_delivery_outbox(
    runtime: Any,
    *,
    request_id: str,
    surface: str,
    channel_key: str,
    worker_id: str,
    lease_seconds: int = 60,
    explicit_owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Claim the canonical Run delivery before a legacy transport adapter sends."""

    store = ensure_store(runtime)
    return store.claim_run_delivery_outbox(
        request_id=str(request_id),
        owner_id=(
            owner_id(runtime, explicit_owner_id) if explicit_owner_id
            else request_owner_id(runtime, request_id)
        ),
        surface=surface,
        channel_key=channel_key,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
    )


def record_kernel_presentation_notice(
    kernel: Any,
    *,
    agent_id: str,
    text: str,
    idempotency_key: str,
    content_format: str = "telegram-html",
    origin: Mapping[str, Any] | None = None,
    recovery_category: str = "command_result",
    original_at: float | None = None,
    message_kind: str | None = None,
) -> dict[str, Any] | None:
    """Persist a delivered lifecycle notice even while its Worker is replaced."""

    try:
        config = getattr(kernel, "global_cfg", None) or getattr(
            kernel, "global_config", None
        )
        if config is None:
            return None
        store = getattr(kernel, "session_store", None)
        if not isinstance(store, SessionStore):
            store = SessionStore.from_global_config(config)
        resolved_owner = SessionStore.owner_id_for(config)
        if origin and origin.get("session_id"):
            from datetime import datetime, timezone
            recovery = {"category": recovery_category}
            if original_at is not None:
                recovery["original_at"] = datetime.fromtimestamp(original_at, timezone.utc).isoformat()
            message_context = {"delivery_recovery": recovery}
            if message_kind:
                # A rendered receipt is HASHI's own status line, not the
                # relayed agent's answer; label it at the publisher.
                message_context["kind"] = message_kind
            return publish_frontend_message(
                SimpleNamespace(global_config=config, session_store=store, name=agent_id),
                role="assistant", text=text, source="frontend.runtime_notice",
                publication_id=idempotency_key, surface=str(origin["surface"]),
                channel_key=str(origin.get("session_channel_key") or origin.get("chat_id") or "default"),
                explicit_owner_id=str(origin.get("owner_id") or resolved_owner),
                explicit_session_id=str(origin["session_id"]),
                expected_context_generation=origin.get("context_generation"),
                frozen_delivery_route=origin.get("delivery_route"),
                content_format=content_format, presentation_channel="notification",
                message_context=message_context,
            )
        session = store.resolve_primary_session(
            owner_id=resolved_owner,
            agent_id=agent_id,
            establish=True,
        )
        from orchestrator.frontend_projection import (
            build_frontend_presentation_context,
        )

        return store.append_presentation_message(
            session_id=session["session_id"],
            owner_id=resolved_owner,
            agent_id=agent_id,
            role="assistant",
            text=text,
            source="telegram.runtime_notice",
            idempotency_key=idempotency_key,
            content_format=content_format,
            presentation_channel="command",
            history_eligible=False,
            message_context=build_frontend_presentation_context(
                text=text,
                content_format=content_format,
                presentation_channel="command",
            ),
        )
    except Exception as exc:  # operational delivery remains authoritative
        logger.warning(
            "Runtime notice projection failed for %s (%s)",
            agent_id,
            type(exc).__name__,
        )
        return None


def request_route_for_update(
    runtime: Any, update: Any
) -> tuple[Any, dict[str, Any], bool]:
    """Return queue routing that preserves the command's Session and channel."""
    surface, channel_key, resolved_owner, explicit_session_id = _update_session_route(
        runtime, update
    )
    session = current_session(
        runtime,
        surface=surface,
        channel_key=channel_key,
        explicit_owner_id=resolved_owner,
        explicit_session_id=explicit_session_id,
    )
    raw_chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    deliver_to_telegram = surface == "telegram"
    enqueue_chat_id = raw_chat_id if deliver_to_telegram else 0
    return (
        enqueue_chat_id,
        {
            "session_id": session["session_id"],
            "owner_id": resolved_owner,
            "session_surface": surface,
            "session_channel_key": channel_key,
        },
        deliver_to_telegram,
    )


def item_session_workspace(runtime: Any, item: Any) -> Path:
    session_id = str(getattr(item, "session_id", "") or "")
    generation = int(getattr(item, "context_generation", 0) or 0)
    if not session_id:
        # Legacy maintenance tools and focused unit tests do not pass through
        # the queue acceptance boundary. Keep their existing Agent workspace
        # behavior; every live chat request receives a Session ID at enqueue.
        return Path(getattr(runtime, "workspace_dir", "."))
    return ensure_store(runtime).session_workspace(session_id, generation)


def current_session_workspace(runtime: Any, update: Any | None = None) -> Path:
    if update is not None:
        session = current_session_for_update(runtime, update)
    else:
        session_id = str(getattr(runtime, "default_session_id", "") or "")
        if not session_id:
            session_id = initialize_runtime_sessions(runtime)["session_id"]
        session = ensure_store(runtime).get_session(session_id)
    return ensure_store(runtime).session_workspace(
        session["session_id"], int(session["context_generation"])
    )


def recent_exchanges(
    runtime: Any, item: Any, *, limit: int = 8
) -> list[dict[str, Any]] | None:
    session_id = str(getattr(item, "session_id", "") or "")
    if not session_id:
        return None
    return ensure_store(runtime).recent_exchanges(
        session_id,
        context_generation=int(getattr(item, "context_generation", 0) or 0) or None,
        limit=limit,
    )


def pending_hchat_replies(
    runtime: Any, item: Any, *, limit: int = 8
) -> list[dict[str, Any]]:
    """Archived replies the next turn has not seen yet, for incremental prompts."""

    session_id = str(getattr(item, "session_id", "") or "")
    if not session_id:
        return []
    store = ensure_store(runtime)
    try:
        return store.pending_hchat_replies(
            session_id,
            context_generation=int(getattr(item, "context_generation", 0) or 0) or None,
            limit=limit,
        )
    except Exception:
        return []


def agent_activity_origin_exchanges(
    runtime: Any,
    item: Any,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return the bounded Conversation snapshot attached to an Agent activity Run.

    The activity keeps its own Session and provider lifecycle.  The origin
    reference supplies read-only conversational context captured at admission.
    """

    if not is_agent_activity_request(item):
        return []
    metadata = getattr(item, "request_metadata", None)
    if not isinstance(metadata, Mapping):
        return []
    activity_context = metadata.get("agent_activity_context")
    if not isinstance(activity_context, Mapping):
        return []
    origin_session_id = str(activity_context.get("origin_session_id") or "").strip()
    try:
        origin_generation = int(activity_context.get("origin_context_generation"))
        origin_ordinal = int(activity_context.get("origin_message_ordinal"))
    except (TypeError, ValueError):
        return []
    if not origin_session_id or origin_generation < 1 or origin_ordinal < 0:
        return []
    resolved_owner = owner_id(
        runtime,
        str(getattr(item, "owner_id", "") or "").strip() or None,
    )
    store = ensure_store(runtime)
    try:
        origin = store.get_session(
            origin_session_id,
            owner_id=resolved_owner,
            agent_id=runtime.name,
            include_deleted=False,
        )
    except SessionNotFound:
        return []
    if (
        origin.get("session_kind") != SESSION_KIND_CONVERSATION
        or origin_generation > int(origin.get("context_generation") or 0)
    ):
        return []
    return store.recent_exchanges(
        origin_session_id,
        context_generation=origin_generation,
        max_user_ordinal=origin_ordinal,
        limit=limit,
    )


def bridge_recent_exchanges(
    runtime: Any, update: Any, *, limit: int = 10
) -> list[dict[str, Any]]:
    """Return Bridge-owned recent history without a Session boundary.

    Ordinary context is Session-local. An explicit handoff is different: it
    restores the user's recent Agent timeline into whichever Session/backend
    is active now, including history retained in archived Sessions.
    """

    from orchestrator.handoff_builder import HandoffBuilder

    _surface, _channel_key, resolved_owner, _explicit_session_id = (
        _update_session_route(runtime, update)
    )
    return ensure_store(runtime).recent_agent_exchanges(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        limit=limit,
        excluded_sources=HandoffBuilder.EXCLUDED_RECENT_SOURCES,
    )


def session_memory_store(runtime: Any, item: Any) -> Any:
    from orchestrator.bridge_memory import BridgeMemoryStore

    if not getattr(item, "session_id", None):
        legacy = getattr(runtime, "memory_store", None)
        if legacy is not None:
            return legacy
    workspace = item_session_workspace(runtime, item)
    key = str(workspace.resolve())
    stores = getattr(runtime, "_session_memory_stores", None)
    if not isinstance(stores, dict):
        stores = {}
        runtime._session_memory_stores = stores
    store = stores.get(key)
    if store is None:
        store = BridgeMemoryStore(workspace)
        stores[key] = store
    from orchestrator.pcm_forget_audit import audit_scope
    from orchestrator.pcm_forget_memory import inherit_forget_fences

    agent_home = getattr(runtime, "workspace_dir", None)
    if agent_home is not None:
        with audit_scope(getattr(runtime, "canonical_audit", None)):
            inherit_forget_fences(Path(agent_home), store)
    return store


def transcript_message_metadata(item: Any, role: str) -> dict[str, Any]:
    """Carry the accepted Run identity into its existing delivered transcript."""
    request_id = str(getattr(item, "request_id", "") or "")
    run_id = str(getattr(item, "run_id", "") or "")
    session_id = str(getattr(item, "session_id", "") or "")
    if not request_id or not session_id:
        return {}
    kind = "final" if role == "assistant" else "message"
    return {"request_id": request_id, "run_id": run_id or None, "session_id": session_id,
            "context_generation": int(getattr(item, "context_generation", 1) or 1),
            "message_ref": f"run:{run_id or request_id}:{role}", "kind": kind}


def session_handoff_builder(
    runtime: Any,
    *,
    item: Any | None = None,
    update: Any | None = None,
    surface: str = "telegram",
    channel_key: str = "default",
) -> Any:
    from orchestrator.handoff_builder import HandoffBuilder

    if item is not None:
        if not getattr(item, "session_id", None):
            return runtime.handoff_builder
        workspace = item_session_workspace(runtime, item)
    elif update is not None:
        workspace = current_session_workspace(runtime, update)
    elif getattr(runtime, "session_store", None) is not None and getattr(
        runtime, "name", None
    ):
        session = current_session(
            runtime, surface=surface, channel_key=str(channel_key)
        )
        workspace = ensure_store(runtime).session_workspace(
            session["session_id"], int(session["context_generation"])
        )
    else:
        return runtime.handoff_builder
    key = str(workspace.resolve())
    builders = getattr(runtime, "_session_handoff_builders", None)
    if not isinstance(builders, dict):
        builders = {}
        runtime._session_handoff_builders = builders
    builder = builders.get(key)
    if builder is None:
        builder = HandoffBuilder(
            workspace,
            canonical_audit=getattr(runtime, "canonical_audit", None),
        )
        builders[key] = builder
    return builder


def record_working_exchange(
    runtime: Any,
    item: Any,
    *,
    user_text: str,
    assistant_text: str,
    assistant_source: str,
) -> None:
    if not getattr(item, "run_id", None):
        return
    store = session_memory_store(runtime, item)
    user_turn_id = store.record_turn("user", item.source, user_text)
    assistant_turn_id = store.record_turn("assistant", assistant_source, assistant_text)
    store.record_completed_exchange(
        user_text,
        assistant_text,
        item.source,
        assistant_source=assistant_source,
        user_turn_id=user_turn_id,
        assistant_turn_id=assistant_turn_id,
        user_ts=str(getattr(item, "created_at", "") or ""),
        origin="session",
        origin_ref=f"session:{item.session_id}:run:{item.run_id}",
    )


def runtime_busy(runtime: Any) -> bool:
    checker = getattr(runtime, "_backend_busy", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except AttributeError:
        # Partially constructed runtimes are used by command-level tests and
        # recovery utilities before queue state exists.
        return False


def mark_running(runtime: Any, item: Any) -> int | None:
    if getattr(item, "run_id", None):
        from orchestrator.message_context import (
            MESSAGE_CONTEXT_METADATA_KEY,
            PRIVATE_AUTHORIZATION_BINDING_METADATA_KEY,
            PRIVATE_AUTHORIZATION_CONTENT_DIGEST_METADATA_KEY,
            PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY,
            PRIVATE_AUTHORIZATION_RESULTS_METADATA_KEY,
            build_message_context_snapshot,
            resolve_private_authorizations,
        )

        metadata = getattr(item, "request_metadata", None)
        metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        private_evidence = getattr(item, "private_authorization_evidence", None)
        verification_metadata = dict(metadata)
        if isinstance(private_evidence, Mapping):
            verification_metadata.update(private_evidence)
        else:
            # Compatibility for queued objects created before the private slot
            # existed. Production admission removes these keys from ordinary
            # request metadata before persistence or audit.
            private_evidence = {
                key: metadata.pop(key)
                for key in (
                    PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY,
                    PRIVATE_AUTHORIZATION_BINDING_METADATA_KEY,
                    PRIVATE_AUTHORIZATION_CONTENT_DIGEST_METADATA_KEY,
                )
                if key in metadata
            }
            verification_metadata.update(private_evidence)
            item.private_authorization_evidence = private_evidence or None
        message_context = metadata.get(MESSAGE_CONTEXT_METADATA_KEY)
        if verification_metadata.get(PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY):
            # Authorization is not a Session-level grant. Recheck live
            # receiver policy, expiry and revocation at each execution attempt
            # after any queue delay, then atomically persist the attempt view.
            authorization_results = resolve_private_authorizations(
                runtime,
                metadata=verification_metadata,
                prompt=str(getattr(item, "prompt", "") or ""),
            )
            message_context = build_message_context_snapshot(
                runtime,
                source=str(getattr(item, "source", "") or ""),
                chat_id=getattr(item, "chat_id", None),
                prompt=str(getattr(item, "prompt", "") or ""),
                metadata={
                    **metadata,
                    PRIVATE_AUTHORIZATION_RESULTS_METADATA_KEY: authorization_results,
                },
            )
            metadata[MESSAGE_CONTEXT_METADATA_KEY] = message_context
        metadata.pop(PRIVATE_AUTHORIZATION_RESULTS_METADATA_KEY, None)
        item.request_metadata = metadata
        item.fencing_token = ensure_store(runtime).mark_request_running(
            item.request_id,
            worker_id=f"{getattr(runtime.global_config, 'instance_id', 'HASHI')}:{runtime.name}",
            message_context=(
                message_context if isinstance(message_context, Mapping) else None
            ),
        )
        if item.fencing_token is None:
            raise ExecutionClaimLost(
                f"durable Run is no longer claimable for {item.request_id}"
            )
        return int(item.fencing_token)
    return None


def _terminal_side_error(phase: str, error: BaseException) -> dict[str, str]:
    return {
        "phase": str(phase),
        "error_type": type(error).__name__,
    }


def _canonical_terminal_payload(
    store: SessionStore,
    *,
    run: Mapping[str, Any],
    owner: str,
    agent_id: str,
    proposed: Mapping[str, Any],
) -> dict[str, Any]:
    state = str(run.get("state") or "")
    if state not in TERMINAL_RUN_STATES:
        raise TerminalResolutionPending(
            f"Run {run.get('run_id') or run.get('request_id')} is still {state or 'active'}"
        )
    resolved = dict(proposed)
    resolved.update(
        {
            "request_id": str(run.get("request_id") or proposed.get("request_id") or ""),
            "source": str(run.get("source") or proposed.get("source") or ""),
            "terminal_state": state,
        }
    )
    for key in (
        "error",
        "error_code",
        "error_retryable",
        "http_status",
        "provider_request_id",
        "retry_after_s",
        "side_effects_possible",
        "effect_reconciliation",
        "public_failure",
        "interrupted",
        "interrupt_reason",
        "termination_reason",
    ):
        resolved.pop(key, None)
    if state == "completed":
        final_message_id = str(run.get("final_message_id") or "")
        if final_message_id:
            message = store.get_message(
                final_message_id,
                session_id=str(run["session_id"]),
                owner_id=owner,
            )
            if (
                str(message.get("run_id") or "") != str(run.get("run_id") or "")
                or str(message.get("role") or "") != "assistant"
                or int(message.get("context_generation") or 0)
                != int(run.get("context_generation") or 0)
            ):
                raise TerminalResolutionPending(
                    "canonical final Message does not belong to the terminal Run"
                )
            resolved.update(
                {
                    "success": True,
                    "text": str(message.get("text") or "") or None,
                    "content": list(message.get("content") or ()),
                    "final_message_id": final_message_id,
                    "incremental_only": False,
                }
            )
        else:
            # First-ready/incremental publication can complete a Run without
            # creating another final Message.  Never replay proposed content.
            resolved.update(
                {
                    "success": True,
                    "text": None,
                    "content": [],
                    "final_message_id": None,
                    "incremental_only": True,
                }
            )
        return resolved
    terminal_reason = (
        store.request_terminal_reason(
            str(run["request_id"]), owner_id=owner, agent_id=agent_id
        )
        if state == "stopped" else None
    )
    if terminal_reason in {"safe_voice_discarded", "safe_voice_kept_as_draft"}:
        resolved.update(
            {
                "success": False,
                "text": None,
                "content": [],
                "final_message_id": None,
                "interrupted": True,
                "interrupt_reason": terminal_reason,
                "termination_reason": terminal_reason,
            }
        )
        return resolved
    resolved.update(
        {
            "success": False,
            "text": None,
            "content": [],
            "final_message_id": None,
            "error": str(run.get("error_text") or "Run did not complete"),
            "error_code": str(run.get("error_code") or f"run_{state}"),
            "error_retryable": False,
        }
    )
    if state == "failed":
        detail = store.request_failure_detail(
            str(run["request_id"]),
            owner_id=owner,
            agent_id=agent_id,
        ) or {}
        for key in (
            "error",
            "error_code",
            "error_retryable",
            "http_status",
            "provider_request_id",
            "retry_after_s",
            "side_effects_possible",
            "effect_reconciliation",
            "public_failure",
        ):
            if key in detail:
                resolved[key] = detail[key]
        resolved["error"] = str(resolved.get("error") or "Run failed")
        return resolved
    resolved["interrupted"] = True
    resolved["interrupt_reason"] = (
        "user_stop"
        if state == "stopped"
        else "user_steer"
        if state == "superseded"
        else "interrupted"
    )
    return resolved


def finish_request_from_listener(
    runtime: Any,
    request_id: str,
    payload: Mapping[str, Any],
) -> TerminalResolution:
    store = getattr(runtime, "session_store", None)
    if not isinstance(store, SessionStore):
        raise TerminalResolutionPending("Session store is unavailable")
    registry = getattr(runtime, "_request_meta_by_id", None)
    request_meta = registry.get(request_id, {}) if isinstance(registry, dict) else {}
    try:
        runtime_owner = owner_id(runtime)
    except (AttributeError, TypeError):
        runtime_owner = ""
    admission_owner = str(request_meta.get("owner_id") or "")
    admission_agent = str(request_meta.get("agent_id") or "")
    scoped_owner = str(admission_owner or runtime_owner)
    scoped_agent = str(admission_agent or getattr(runtime, "name", ""))
    raw_fencing_token = request_meta.get("hashi_fencing_token")
    try:
        fencing_token = int(raw_fencing_token) if raw_fencing_token is not None else None
    except (TypeError, ValueError):
        fencing_token = None
    if fencing_token is not None and fencing_token <= 0:
        fencing_token = None
    success = bool(payload.get("success"))
    interrupt_reason = str(payload.get("interrupt_reason") or "")
    interrupted = not success and payload.get("interrupted") is True
    normal_discard = interrupted and interrupt_reason in {
        "safe_voice_discarded", "safe_voice_kept_as_draft"
    }
    failure_context = None
    if not success and not normal_discard:
        failure_context = {
            key: payload[key]
            for key in (
                "error_code", "error_retryable", "http_status",
                "provider_request_id", "retry_after_s", "side_effects_possible",
                "effect_reconciliation",
                'public_failure',
            )
            if key in payload
        }
        failure_context["backend"] = public_backend_engine(_active_engine(runtime))
        session_dir = getattr(runtime, "session_dir", None)
        if session_dir is not None:
            failure_context["diagnostic_log"] = str(Path(session_dir) / "errors.log")
    failure_state = "failed"
    if interrupted and interrupt_reason in {
        "user_stop", "safe_voice_discarded", "safe_voice_kept_as_draft"
    }:
        failure_state = "stopped"
    elif interrupted and interrupt_reason in {"user_steer", "user_focus"}:
        # A typed course correction replaces this Run with its linked
        # successor.  PAO records that lifecycle boundary as superseded;
        # HERV3 separately records the interrupted Turn as STEERED.
        failure_state = "superseded"
    side_errors: list[dict[str, str]] = []
    try:
        completed_run = store.finish_request(
            request_id,
            success=success,
            assistant_text=str(payload.get("text") or "") or None,
            assistant_content=(
                payload.get("content")
                if isinstance(payload.get("content"), (list, tuple))
                else None
            ),
            assistant_source=(
                public_backend_engine(_active_engine(runtime)) or scoped_agent
            ),
            error_text=str(payload.get("error") or "") or None,
            error_context=failure_context,
            failure_state=failure_state,
            termination_reason=interrupt_reason if normal_discard else "",
            fencing_token=fencing_token,
            # A shadow inbox hand-off is a silent file side effect and a
            # one-way HChat notice was told not to answer: both Runs still
            # complete successfully, but publish no chat Message.
            silent_terminal=(
                payload.get("shadow_inbox_delivered") is True
                or payload.get("oneway_silent_completion") is True
            ),
        )
    except Exception as exc:
        # Validation and stale-writer failures occur before a new terminal can
        # be committed.  A pre-existing terminal winner remains authoritative.
        side_errors.append(_terminal_side_error("terminal_commit", exc))
        try:
            if not scoped_owner:
                raise TerminalResolutionPending(
                    "owner-scoped terminal readback is unavailable"
                )
            completed_run = store.get_run_by_request(
                request_id,
                owner_id=scoped_owner,
                agent_id=scoped_agent or None,
            )
        except Exception as read_error:
            raise TerminalResolutionPending(
                "canonical terminal could not be resolved after commit failure"
            ) from read_error
    if completed_run is None or str(completed_run.get("state") or "") not in TERMINAL_RUN_STATES:
        raise TerminalResolutionPending(
            "canonical terminal is not available for listener projection"
        )
    canonical_owner = str(
        store.get_session(str(completed_run["session_id"])).get("owner_id") or ""
    )
    if admission_owner and admission_owner != canonical_owner:
        raise TerminalResolutionPending("canonical terminal owner changed")
    scoped_owner = canonical_owner
    if not scoped_owner:
        raise TerminalResolutionPending("canonical terminal owner is unavailable")
    canonical_agent = str(completed_run.get("agent_id") or "")
    if admission_agent and admission_agent.casefold() != canonical_agent.casefold():
        raise TerminalResolutionPending("canonical terminal Agent changed")
    scoped_agent = canonical_agent
    if not scoped_agent:
        raise TerminalResolutionPending("canonical terminal Agent is unavailable")
    canonical_payload = _canonical_terminal_payload(
        store,
        run=completed_run,
        owner=scoped_owner,
        agent_id=scoped_agent,
        proposed=payload,
    )
    if completed_run is not None and completed_run.get("state") == "completed":
        try:
            from orchestrator.agent_activity_visibility import project_completed_result

            project_completed_result(
                store,
                run=completed_run,
                owner_id=scoped_owner,
                agent_id=scoped_agent,
            )
        except Exception as exc:  # presentation cannot change execution outcome
            side_errors.append(_terminal_side_error("activity_projection", exc))
            logger.warning(
                "Agent activity Workbench projection failed for %s (%s)",
                request_id, type(exc).__name__,
            )
    continuity_status = "captured"
    try:
        capture_backend_binding(runtime, request_id=request_id)
    except Exception as exc:
        continuity_status = "recovery_required"
        side_errors.append(_terminal_side_error("backend_binding", exc))
        logger.warning(
            "Backend continuity capture failed after terminal commit for %s (%s)",
            request_id,
            type(exc).__name__,
        )
    return TerminalResolution(
        payload=canonical_payload,
        run=dict(completed_run),
        continuity_status=continuity_status,
        side_errors=tuple(side_errors),
    )


def record_assistant_delivery(
    runtime: Any,
    item: Any | None,
    *,
    delivered: bool,
    assistant_text: str | None = None,
    transport: str,
    completion_path: str,
    disposition: str = "",
    request_id: str | None = None,
    surface: str | None = None,
    channel_key: str | None = None,
    outcome_state: str | None = None,
) -> dict[str, Any] | None:
    """Record a final delivery outcome without disrupting response flow."""

    resolved_request_id = str(
        request_id or getattr(item, "request_id", None) or ""
    ).strip()
    if not resolved_request_id:
        return None
    if item is not None and not getattr(item, "run_id", None) and request_id is None:
        return None
    resolved_surface = str(
        surface or getattr(item, "session_surface", None) or ""
    ).strip().lower()
    resolved_channel_key = str(
        channel_key or getattr(item, "session_channel_key", None) or ""
    ).strip()
    if not resolved_surface or not resolved_channel_key:
        return None
    try:
        return ensure_store(runtime).record_assistant_delivery(
            resolved_request_id,
            delivered=delivered,
            assistant_text=assistant_text,
            surface=resolved_surface,
            channel_key=resolved_channel_key,
            transport=transport,
            completion_path=completion_path,
            disposition=disposition,
            outcome_state=outcome_state,
        )
    except Exception as exc:
        logger = getattr(runtime, "logger", None)
        if logger is not None:
            logger.warning(
                "Failed to persist assistant delivery receipt for %s: %s: %s",
                resolved_request_id,
                type(exc).__name__,
                exc,
            )
        return None


def telegram_delivery_state_for_update(
    runtime: Any,
    update: Any,
) -> tuple[str | None, bool]:
    """Return confirmed assistant delivery state for the target Telegram chat."""
    texts, tracking_started = telegram_delivery_texts_for_update(
        runtime, update, limit=1
    )
    return (texts[0] if texts else None), tracking_started


def telegram_delivery_texts_for_update(
    runtime: Any,
    update: Any,
    *,
    limit: int = 4,
) -> tuple[list[str], bool]:
    """Return recent delivered final replies on the current Telegram route."""

    (
        update_surface,
        _update_channel,
        resolved_owner,
        explicit_session_id,
    ) = _update_session_route(runtime, update)
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    if chat_id is None:
        query = getattr(update, "callback_query", None)
        chat_id = getattr(getattr(query, "message", None), "chat_id", None)
    if chat_id is None:
        return [], False
    surface = "telegram"
    channel_key = str(chat_id)
    if update_surface != "telegram":
        explicit_session_id = None
    session = current_session(
        runtime,
        surface=surface,
        channel_key=channel_key,
        explicit_owner_id=resolved_owner,
        explicit_session_id=explicit_session_id,
    )
    store = ensure_store(runtime)
    return (
        store.recent_delivered_assistant_texts(
            session["session_id"],
            surface=surface,
            channel_key=channel_key,
            limit=limit,
        ),
        store.has_assistant_delivery_outcome(
            session["session_id"],
            surface=surface,
            channel_key=channel_key,
        ),
    )


def activate_backend_binding(runtime: Any, item: Any) -> None:
    backend = _active_backend(runtime)
    if backend is None or not getattr(item, "session_id", None):
        return
    if not bool(getattr(getattr(backend, "capabilities", None), "supports_sessions", False)):
        return
    binding = ensure_store(runtime).backend_binding(
        agent_id=runtime.name,
        session_id=item.session_id,
        context_generation=int(item.context_generation),
        backend_id=_active_engine(runtime),
    )
    if hasattr(backend, "_session_id"):
        backend._session_id = binding


def capture_backend_binding(runtime: Any, *, request_id: str) -> None:
    backend = _active_backend(runtime)
    registry = getattr(runtime, "_request_meta_by_id", None)
    metadata = registry.get(request_id, {}) if isinstance(registry, dict) else {}
    session_id = str(metadata.get("hashi_session_id") or "")
    generation = int(metadata.get("context_generation") or 0)
    if backend is None or not session_id or generation <= 0:
        return
    if not bool(getattr(getattr(backend, "capabilities", None), "supports_sessions", False)):
        return
    ensure_store(runtime).save_backend_binding(
        agent_id=runtime.name,
        session_id=session_id,
        context_generation=generation,
        backend_id=_active_engine(runtime),
        backend_thread_id=str(getattr(backend, "_session_id", "") or "") or None,
    )


def session_workzone(runtime: Any, item: Any | None = None, *, update: Any | None = None) -> Path | None:
    from orchestrator.workzone import primary_workzone_path

    return primary_workzone_path(
        agent_workzone_state(runtime, item, update=update)
    )


def agent_workzone_state(
    runtime: Any,
    item: Any | None = None,
    *,
    owner: str | None = None,
    update: Any | None = None,
) -> dict[str, Any]:
    """Resolve the Agent-scoped Workzone profile or an admitted Run snapshot."""

    from orchestrator.workzone import normalize_workzone_state

    metadata = getattr(item, "request_metadata", None)
    if isinstance(metadata, Mapping):
        snapshot = metadata.get("workzone_snapshot")
        if isinstance(snapshot, Mapping):
            return normalize_workzone_state(snapshot)
    resolved_owner = str(owner or "").strip()
    if not resolved_owner and item is not None:
        resolved_owner = str(getattr(item, "owner_id", "") or "").strip()
    if not resolved_owner and isinstance(metadata, Mapping):
        resolved_owner = str(metadata.get("owner_id") or "").strip()
    if not resolved_owner and update is not None:
        try:
            resolved_owner = str(current_session_for_update(runtime, update)["owner_id"])
        except (AttributeError, SessionNotFound):
            resolved_owner = ""
    resolved_owner = resolved_owner or owner_id(runtime)
    from orchestrator.telegram_actor_scope import workzone_owner

    resolved_owner = workzone_owner(runtime, resolved_owner)
    if not resolved_owner:
        return {"revision": 0, "slots": []}
    try:
        state = ensure_store(runtime).get_agent_workzone_set(
            owner_id=resolved_owner,
            agent_id=runtime.name,
        )
    except (AttributeError, SessionNotFound):
        return {"revision": 0, "slots": []}
    return normalize_workzone_state(state)


def session_workzone_state(
    runtime: Any,
    item: Any | None = None,
    *,
    session_id: str | None = None,
    update: Any | None = None,
) -> dict[str, Any]:
    resolved_owner = ""
    if session_id:
        try:
            resolved_owner = str(ensure_store(runtime).get_session(session_id)["owner_id"])
        except SessionNotFound:
            pass
    return agent_workzone_state(
        runtime,
        item,
        owner=resolved_owner or None,
        update=update,
    )


def apply_agent_workzones(runtime: Any, *, owner: str | None = None) -> dict[str, Any]:
    from orchestrator import runtime_workzone

    state = agent_workzone_state(runtime, owner=owner)
    runtime_workzone.install_runtime_state(runtime, state)
    sync = getattr(runtime, "_sync_workzone_to_backend_config", None)
    if callable(sync):
        sync()
    return state


def apply_session_workzones(runtime: Any, session_id: str) -> dict[str, Any]:
    """Compatibility wrapper; Session selection never changes Workzones."""

    try:
        resolved_owner = str(ensure_store(runtime).get_session(session_id)["owner_id"])
    except SessionNotFound:
        resolved_owner = None
    return apply_agent_workzones(runtime, owner=resolved_owner)


def apply_item_workzone(runtime: Any, item: Any) -> None:
    from orchestrator import runtime_workzone

    runtime_workzone.install_runtime_state(runtime, session_workzone_state(runtime, item))
    sync = getattr(runtime, "_sync_workzone_to_backend_config", None)
    if callable(sync):
        sync()


def _prepare_clean_context(
    runtime: Any,
    *,
    disable_saved_memory: bool,
    clear_session_primer: bool = False,
) -> None:
    del disable_saved_memory
    runtime._pending_auto_recall_context = None
    runtime._pending_auto_recall_session_id = None
    if clear_session_primer:
        runtime._pending_session_primer = None
        runtime._pending_session_primer_session_id = None
    assembler = getattr(runtime, "context_assembler", None)
    if assembler is not None:
        from orchestrator.memory_search_mode import apply_memory_injection_preferences

        apply_memory_injection_preferences(assembler, runtime.workspace_dir)


def _discard_session_transients(runtime: Any) -> dict[str, int | bool]:
    """Discard unfinished inputs only after a Session boundary commits."""

    from orchestrator import runtime_long, runtime_media

    report: dict[str, int | bool] = {
        "long_active": False,
        "long_items": 0,
        "voice": 0,
        "transfer": False,
        "workzone_path": 0,
    }
    long_report = runtime_long.discard_batch(runtime)
    report["long_active"] = bool(long_report["active"])
    report["long_items"] = int(long_report["items"])
    report["voice"] = int(runtime_media.discard_pending_safe_voice_inputs(runtime))
    pending_paths = getattr(runtime, "_pending_workzone_paths", None)
    if isinstance(pending_paths, dict):
        report["workzone_path"] = len(pending_paths)
        pending_paths.clear()
    transfer_state = getattr(runtime, "_transfer_state", None)
    report["transfer"] = bool(transfer_state)
    clear_transfer_state = getattr(runtime, "_clear_transfer_state", None)
    if callable(clear_transfer_state):
        clear_transfer_state()
    return report


async def _reset_cli_backend(runtime: Any, *, reason: str) -> str:
    del reason
    backend = _active_backend(runtime)
    if backend is None:
        return "unavailable"
    supports_sessions = bool(
        getattr(getattr(backend, "capabilities", None), "supports_sessions", False)
    )
    if supports_sessions and hasattr(backend, "handle_new_session"):
        result = backend.handle_new_session()
        if inspect.isawaitable(result):
            result = await result
        if result is False:
            from orchestrator.operation_failures import OperationRejected

            raise OperationRejected("backend_refused")
        return "session"
    return "stateless"


async def reset_for_retry(runtime: Any) -> str:
    engine = _active_engine(runtime)
    if _uses_cli_session_semantics(engine):
        await _reset_cli_backend(runtime, reason="cmd_retry_cli_reset")
        _discard_session_transients(runtime)
        _prepare_clean_context(
            runtime, disable_saved_memory=False, clear_session_primer=True
        )
        return "new"
    _discard_session_transients(runtime)
    _prepare_clean_context(runtime, disable_saved_memory=False, clear_session_primer=True)
    return "fresh"


async def _bind_session(runtime: Any, update: Any, session_id: str) -> None:
    surface, channel_key, resolved_owner, _explicit_session_id = _update_session_route(
        runtime, update
    )
    store = ensure_store(runtime)
    if surface in _SHARED_PRIMARY_SURFACES:
        store.bind_primary_session(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            session_id=session_id,
        )
        if surface == "telegram":
            record_telegram_route(
                runtime,
                chat_id=channel_key,
                explicit_owner_id=resolved_owner,
                session_id=session_id,
                actor_id=getattr(getattr(update, "effective_user", None), "id", None),
            )
    else:
        store.bind_channel(
            owner_id=resolved_owner,
            agent_id=runtime.name,
            surface=surface,
            channel_key=channel_key,
            session_id=session_id,
        )
    # The durable, owner-checked binding remains canonical. Local frontend
    # adapters pin an explicit Session/generation and must follow this deliberate
    # selection before publishing the same command's completion. Telegram Update
    # objects are slotted and continue to resolve the durable channel binding.
    project_binding = getattr(update, "_hashi_bind_session_projection", None)
    if callable(project_binding):
        selected = store.get_session(session_id, owner_id=resolved_owner)
        project_binding(
            session_id=str(selected["session_id"]),
            context_generation=int(selected["context_generation"]),
        )


def _log_session_failure(runtime: Any, error: Exception, *, operation: str, phase: str):
    from orchestrator.operation_failures import operation_failure

    failure = operation_failure(
        error, operation="session_" + operation, phase=phase,
        unconfirmed=phase in {"create", "bind", "save", "archive", "default", "activate", "cleanup"},
    )
    diagnostic_logger = getattr(runtime, "logger", None)
    write = getattr(diagnostic_logger, "error", None) or getattr(diagnostic_logger, "exception", None)
    if not callable(write):
        write = logger.error
    write("Session operation failure: %s", failure.diagnostic())
    return failure


def _session_failure_text(runtime: Any, error: Exception, *, operation: str, phase: str) -> str:
    """One failure wording for both typed commands and the Session card."""
    failure = _log_session_failure(runtime, error, operation=operation, phase=phase)
    if phase == "reset_backend":
        summary = ui_language.tr("session." + operation + "_failed")
    else:
        summary = ui_language.tr(
            "session.operation_incomplete",
            operation=ui_language.tr("session.operation." + operation),
            state=ui_language.tr(
                "session.operation_unconfirmed" if failure.unconfirmed else "session.operation_not_completed",
            ),
        )
    return summary + "\n" + failure.render()


async def _reply_session_failure(runtime: Any, update: Any, error: Exception, *, operation: str, phase: str) -> None:
    await runtime._reply_text(
        update, _session_failure_text(runtime, error, operation=operation, phase=phase)
    )


# ── Unified Session manager card (Stage 2A) ─────────────────────────────────
#
# /sessions is the one interactive entry point. The card shows the active
# Session, lists the others as one-tap buttons, and carries archive, memory and
# new-Session actions. /new and /handoff stay as one-shot shortcuts, and the
# typed sub-commands below keep scripts and power users working.
_SESSION_CARD_PAGE_SIZE = 6
_SESSION_CARD_TITLE_LIMIT = 26
_SESSION_CARD_BUTTON_TITLE_LIMIT = 22
_SESSION_CALLBACK_LIMIT_BYTES = 64
# Only statuses with a catalogue entry are ever shown. An unknown internal
# state stays off the card rather than leaking a database word into the UI.
_SESSION_STATUS_KEYS = {"archived": "session.status.archived"}


def _session_card_when(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "—"
    return text[:16].replace("T", " ")


def _session_card_title(value: Any, *, limit: int = _SESSION_CARD_TITLE_LIMIT) -> str:
    clean = " ".join(str(value or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)] + "…"


def _session_promotion_schedule(runtime: Any, store: Any) -> Mapping[str, Any]:
    try:
        schedule = store.get_promotion_schedule(agent_id=runtime.name)
    except Exception:  # noqa: BLE001 - a summary line must never fail the card
        return {}
    return schedule if isinstance(schedule, Mapping) else {}


def _session_card_memory_line(runtime: Any, store: Any) -> str:
    schedule = _session_promotion_schedule(runtime, store)
    if bool(schedule.get("enabled", 1)):
        return ui_language.tr(
            "session.card.memory_auto", time=str(schedule.get("local_time") or "00:00")
        )
    return ui_language.tr("session.card.memory_manual")


def _card_current_session(runtime: Any, update: Any) -> dict[str, Any]:
    """The Session this card is about — one rule per frontend.

    Workbench names the Session the user is looking at, and the command bridge
    has already validated that choice against the owner and the Agent. It is the
    card's subject, so it is used as given: the shared primary conversation may
    well be a different Session, and a card opened on one Session must never
    quietly answer for another.

    A Telegram callback card is pinned to the message's original Session
    instead, and this card exists to change that very binding. It therefore reads
    the durable binding again, otherwise it keeps drawing the Session it just
    switched away from.
    """
    surface, channel_key, resolved_owner, explicit_session_id = _update_session_route(
        runtime, update
    )
    validated_explicit = (
        explicit_session_id
        if str(surface or "").strip().casefold() == "workbench"
        else None
    )
    return current_session(
        runtime,
        surface=surface,
        channel_key=channel_key,
        explicit_owner_id=resolved_owner,
        explicit_session_id=validated_explicit,
    )


def _session_card_state(
    runtime: Any,
    update: Any,
    *,
    offset: int = 0,
    show_archived: bool = False,
) -> dict[str, Any]:
    """Read everything one card renders. No Session state is changed here."""
    _surface, _channel_key, resolved_owner, _explicit_session_id = _update_session_route(
        runtime, update
    )
    store = ensure_store(runtime)
    current = _card_current_session(runtime, update)
    rows = store.list_sessions(
        owner_id=resolved_owner,
        agent_id=runtime.name,
        include_archived=bool(show_archived),
    )
    counts: Mapping[str, Any] = {}
    counter = getattr(store, "session_message_counts", None)
    if callable(counter):
        try:
            counts = counter(
                owner_id=resolved_owner,
                agent_id=runtime.name,
                session_ids=[str(row["session_id"]) for row in rows],
            ) or {}
        except Exception:  # noqa: BLE001 - a count is a summary, never a gate
            counts = {}
    size = max(1, int(_SESSION_CARD_PAGE_SIZE))
    limit = max(0, (len(rows) - 1) // size) * size
    # The number shown next to a Session must be the very number
    # ``/sessions use <n>`` selects. That command only numbers the active
    # Sessions, so an archived row is listed without a number instead of
    # shifting every later entry by one.
    numbers: dict[str, int] = {}
    for row in rows:
        if str(row.get("status") or "active") == "active":
            numbers[str(row["session_id"])] = len(numbers) + 1
    return {
        "store": store,
        "owner_id": resolved_owner,
        "current": current,
        "rows": rows,
        "numbers": numbers,
        "counts": counts,
        "show_archived": bool(show_archived),
        "offset": min(max(0, int(offset)), limit),
    }


def _session_card_page(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    size = max(1, int(_SESSION_CARD_PAGE_SIZE))
    offset = int(data.get("offset") or 0)
    return list(data["rows"])[offset: offset + size]


def _session_card_text(data: Mapping[str, Any], *, notice: str | None = None) -> str:
    from orchestrator.command_ui import card_title

    current = data["current"]
    page = _session_card_page(data)
    lines = [card_title("🎛️", ui_language.tr("session.card.title")), ""]
    if notice:
        lines.extend([f"✅ {html.escape(notice)}", ""])
    lines.extend(
        [
            f"✅ <b>{html.escape(ui_language.tr('session.card.current'))}</b> · "
            f"<b>{html.escape(_session_card_title(current.get('title'), limit=48))}</b>",
            f"<code>{html.escape(str(current.get('session_id') or ''))}</code>",
            f"{html.escape(ui_language.tr('session.card.created'))} "
            f"{html.escape(_session_card_when(current.get('created_at')))}"
            f" · {html.escape(ui_language.tr('session.card.last_active'))} "
            f"{html.escape(_session_card_when(current.get('updated_at')))}",
            f"{html.escape(ui_language.tr('session.card.messages'))} "
            f"{int(data['counts'].get(str(current.get('session_id')), 0))}"
            f" · {html.escape(ui_language.tr('session.card.memory'))} "
            f"{html.escape(_session_card_memory_line(data.get('runtime'), data['store']))}",
            "",
            f"<b>{html.escape(ui_language.tr('session.card.list'))}</b>",
        ]
    )
    if not page:
        lines.append(html.escape(ui_language.tr("session.card.empty")))
    numbers = data.get("numbers") or {}
    for row in page:
        selected = str(row["session_id"]) == str(current["session_id"])
        tags = []
        if bool(row.get("is_default")):
            tags.append(ui_language.tr("session.default"))
        status = str(row.get("status") or "active")
        if status != "active":
            status_key = _SESSION_STATUS_KEYS.get(status)
            if status_key:
                tags.append(ui_language.tr(status_key))
        suffix = f" [{', '.join(tags)}]" if tags else ""
        number = numbers.get(str(row["session_id"]))
        prefix = f"{number}." if number else "–"
        lines.append(
            f"{'✅' if selected else ' '} {prefix} "
            f"{html.escape(_session_card_title(row.get('title')))}{html.escape(suffix)}"
        )
    lines.extend(["", html.escape(ui_language.tr("session.card.hint"))])
    return "\n".join(lines)


def _session_card_markup(data: Mapping[str, Any]) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from orchestrator.command_ui import selected_label

    current = data["current"]
    rows = list(data["rows"])
    offset = int(data.get("offset") or 0)
    numbers = data.get("numbers") or {}
    # Paging keeps the archived filter: without it the second page silently
    # fell back to the active-only list and looked like it had vanished.
    archived_flag = 1 if data.get("show_archived") else 0
    keyboard: list[list[Any]] = []
    for row in _session_card_page(data):
        token = f"sessions:u:{row['session_id']}"
        if len(token.encode("utf-8")) > _SESSION_CALLBACK_LIMIT_BYTES:
            # A button that cannot be addressed safely is shown as text instead.
            continue
        number = numbers.get(str(row["session_id"]))
        label = _session_card_title(row.get("title"), limit=_SESSION_CARD_BUTTON_TITLE_LIMIT)
        keyboard.append(
            [
                InlineKeyboardButton(
                    selected_label(
                        f"{number}. {label}" if number else label,
                        str(row["session_id"]) == str(current["session_id"]),
                    ),
                    callback_data=token,
                )
            ]
        )
    keyboard.append(
        [
            InlineKeyboardButton(
                ui_language.tr("session.button.new"), callback_data="sessions:n"
            ),
            InlineKeyboardButton(
                ui_language.tr("session.button.archive"), callback_data="sessions:x"
            ),
            InlineKeyboardButton(
                ui_language.tr("session.button.memory"), callback_data="sessions:m"
            ),
        ]
    )
    size = max(1, int(_SESSION_CARD_PAGE_SIZE))
    if len(rows) > size:
        pages = (len(rows) + size - 1) // size
        navigation = []
        if offset > 0:
            navigation.append(
                InlineKeyboardButton(
                    ui_language.tr("session.button.prev"),
                    callback_data=f"sessions:pg:{max(0, offset - size)}:{archived_flag}",
                )
            )
        navigation.append(
            InlineKeyboardButton(
                ui_language.tr("session.card.page", page=offset // size + 1, pages=pages),
                callback_data="sessions:r",
            )
        )
        if offset + size < len(rows):
            navigation.append(
                InlineKeyboardButton(
                    ui_language.tr("session.button.next"),
                    callback_data=f"sessions:pg:{offset + size}:{archived_flag}",
                )
            )
        keyboard.append(navigation)
    keyboard.append(
        [
            InlineKeyboardButton(
                ui_language.tr("session.button.refresh"), callback_data="sessions:r"
            ),
            InlineKeyboardButton(
                ui_language.tr(
                    "session.button.hide_archived"
                    if data.get("show_archived")
                    else "session.button.show_archived"
                ),
                callback_data=f"sessions:a:{0 if data.get('show_archived') else 1}",
            ),
        ]
    )
    return InlineKeyboardMarkup(keyboard)


def _session_memory_text(runtime: Any, store: Any, *, notice: str | None = None) -> str:
    from orchestrator.command_ui import card_title

    schedule = _session_promotion_schedule(runtime, store)
    try:
        status = store.promotion_status(agent_id=runtime.name)
    except Exception:  # noqa: BLE001 - show the schedule even if counts fail
        status = {"pending_count": 0, "promoted_count": 0}
    automatic = bool(schedule.get("enabled", 1))
    lines = [card_title("🧠", ui_language.tr("session.memory.title")), ""]
    if notice:
        lines.extend([f"✅ {html.escape(notice)}", ""])
    lines.append(
        f"<b>{html.escape(ui_language.tr('common.current'))}</b> · "
        f"<b>{html.escape(ui_language.tr('session.card.memory_auto' if automatic else 'session.card.memory_manual', time=str(schedule.get('local_time') or '00:00'))).upper()}</b>"
    )
    lines.append(
        html.escape(
            ui_language.tr(
                "session.memory.counts",
                pending=int(status.get("pending_count") or 0),
                promoted=int(status.get("promoted_count") or 0),
            )
        )
    )
    lines.append("")
    lines.append(html.escape(ui_language.tr("session.memory.effect")))
    return "\n".join(lines)


def _session_memory_markup(runtime: Any, store: Any) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from orchestrator.command_ui import selected_label

    automatic = bool(_session_promotion_schedule(runtime, store).get("enabled", 1))
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    ui_language.tr("session.memory.now"), callback_data="sessions:mn"
                )
            ],
            [
                InlineKeyboardButton(
                    selected_label(ui_language.tr("session.memory.auto_on"), automatic),
                    callback_data="sessions:ma:1",
                ),
                InlineKeyboardButton(
                    selected_label(ui_language.tr("session.memory.auto_off"), not automatic),
                    callback_data="sessions:ma:0",
                ),
            ],
            [
                InlineKeyboardButton(
                    ui_language.tr("session.button.back"), callback_data="sessions:r"
                )
            ],
        ]
    )


def _session_by_id(runtime: Any, update: Any, session_id: str) -> dict[str, Any] | None:
    """Resolve one Session in this channel's owner scope, or nothing."""
    store = ensure_store(runtime)
    _surface, _channel_key, resolved_owner, _explicit = _update_session_route(runtime, update)
    try:
        return store.get_session(str(session_id), owner_id=resolved_owner)
    except (SessionNotFound, SessionConflict):
        return None


def _session_archive_confirm(session: Mapping[str, Any]) -> tuple[str, Any]:
    """Ask before archiving, carrying the Session the user is agreeing about.

    The confirmation is a snapshot. The button therefore names its target, so a
    channel that moved to another Session in the meantime cannot archive the
    one the user never saw.
    """
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from orchestrator.command_ui import confirm_card

    text = confirm_card(
        "🗄",
        ui_language.tr("session.archive.title"),
        target=html.escape(_session_card_title(session.get("title"), limit=48)),
        consequence=ui_language.tr("session.archive.consequence"),
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    ui_language.tr("session.archive.confirm_button"),
                    callback_data=f"sessions:xc:{session['session_id']}",
                ),
                InlineKeyboardButton(
                    ui_language.tr("session.button.cancel"), callback_data="sessions:r"
                ),
            ]
        ]
    )
    return text, markup


async def _session_card_deliver(
    runtime: Any,
    update: Any,
    *,
    offset: int = 0,
    show_archived: bool = False,
    notice: str | None = None,
) -> None:
    data = _session_card_state(
        runtime, update, offset=offset, show_archived=show_archived
    )
    data["runtime"] = runtime
    sent = await runtime._reply_text(
        update,
        _session_card_text(data, notice=notice),
        parse_mode="HTML",
        reply_markup=_session_card_markup(data),
    )
    from orchestrator.command_interactions import mark_rebindable

    mark_rebindable(sent)


class _SessionBusy(Exception):
    """Raised by the one switch path when a request is running or queued."""


async def _activate_selected_session(
    runtime: Any,
    update: Any,
    session: Mapping[str, Any],
    *,
    phase: dict[str, str],
) -> None:
    """The only Session switch path.

    Card buttons and the typed ``/sessions use`` both come through here, so a
    tap can never reset a busy backend that a typed command would refuse.
    ``phase`` is updated in place so a caller can report how far it got.
    """
    if runtime_busy(runtime):
        raise _SessionBusy()
    phase["value"] = "reset_backend"
    await _reset_cli_backend(runtime, reason="cmd_use_session")
    phase["value"] = "bind"
    await _bind_session(runtime, update, session["session_id"])
    phase["value"] = "activate"
    _discard_session_transients(runtime)
    _prepare_clean_context(runtime, disable_saved_memory=False, clear_session_primer=True)


async def _session_card_switch(runtime: Any, update: Any, session_id: str) -> str:
    store = ensure_store(runtime)
    _surface, _channel_key, resolved_owner, _explicit = _update_session_route(runtime, update)
    try:
        session = store.get_session(str(session_id), owner_id=resolved_owner)
    except (SessionNotFound, SessionConflict):
        return ui_language.tr("session.not_found")
    if str(session.get("status") or "") != "active":
        return ui_language.tr("session.not_found")
    phase = {"value": "read"}
    try:
        await _activate_selected_session(runtime, update, session, phase=phase)
    except _SessionBusy:
        return ui_language.tr("session.busy")
    except Exception as exc:  # noqa: BLE001 - provider and store boundary
        return _session_failure_text(runtime, exc, operation="use", phase=phase["value"])
    return ui_language.tr(
        "session.card.switched", title=_session_card_title(session.get("title"), limit=48)
    )


async def _session_card_create(runtime: Any, update: Any) -> str:
    if runtime_busy(runtime):
        return ui_language.tr("session.busy")
    store = ensure_store(runtime)
    phase = "create"
    session: Any = None
    try:
        session = store.create_session(
            owner_id=_update_session_route(runtime, update)[2],
            agent_id=runtime.name,
            title="New session",
        )
        phase = "reset_backend"
        await _reset_cli_backend(runtime, reason="cmd_new_session")
        phase = "bind"
        await _bind_session(runtime, update, session["session_id"])
        phase = "activate"
        _discard_session_transients(runtime)
        _prepare_clean_context(runtime, disable_saved_memory=False, clear_session_primer=True)
    except Exception as exc:  # noqa: BLE001 - provider and store boundary
        if session is not None and phase == "reset_backend":
            try:
                store.archive_session(session["session_id"], deleted=True)
            except Exception as cleanup_error:  # noqa: BLE001 - original failure stays authoritative
                _log_session_failure(runtime, cleanup_error, operation="new", phase="cleanup")
        return _session_failure_text(runtime, exc, operation="new", phase=phase)
    return ui_language.tr("session.card.new_notice", title=session["title"])


async def _session_card_archive(
    runtime: Any, update: Any, session: Mapping[str, Any]
) -> tuple[str, bool]:
    """Archive exactly the Session the confirmation named.

    The target is re-read straight before the write: if the channel moved while
    the backend was resetting, nothing is archived and the user confirms again
    against whichever Session is current now.
    """
    store = ensure_store(runtime)
    if str(session.get("status") or "") != "active":
        return ui_language.tr("session.not_found"), False
    if bool(session.get("is_default")):
        return ui_language.tr("session.archive.default_locked"), False
    phase = {"value": "reset_backend"}
    try:
        await _reset_cli_backend(runtime, reason="cmd_archive_session")
        phase["value"] = "archive"
        confirmed = _card_current_session(runtime, update)
        if str(confirmed.get("session_id")) != str(session["session_id"]):
            return ui_language.tr("session.archive.changed"), False
        store.archive_session(session["session_id"])
        phase["value"] = "default"
        default = store.ensure_default_session(
            owner_id=_update_session_route(runtime, update)[2], agent_id=runtime.name,
        )
        phase["value"] = "bind"
        await _bind_session(runtime, update, default["session_id"])
        phase["value"] = "activate"
        _discard_session_transients(runtime)
        _prepare_clean_context(runtime, disable_saved_memory=False, clear_session_primer=True)
    except Exception as exc:  # noqa: BLE001 - provider and store boundary
        return _session_failure_text(runtime, exc, operation="archive", phase=phase["value"]), False
    return (
        ui_language.tr(
            "session.card.archived_notice", title=_session_card_title(session.get("title"), limit=48)
        ),
        True,
    )


def _session_card_promote(runtime: Any, update: Any) -> str:
    session = _card_current_session(runtime, update)
    try:
        result = promote_sessions(
            runtime, session_ids=[session["session_id"]], trigger="manual"
        )
    except Exception as exc:  # noqa: BLE001 - memory store boundary
        return _session_failure_text(runtime, exc, operation="promote", phase="promote")
    return ui_language.tr(
        "session.promoted_current",
        promoted=result["promoted_count"],
        pending=result["pending_count"],
    )


async def _session_card_edit(
    query: Any,
    text: str,
    markup: Any,
) -> None:
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception as exc:  # noqa: BLE001 - an unchanged Telegram edit is not a failure
        if "not modified" not in str(exc).casefold():
            raise


async def sessions_callback(runtime: Any, update: Any, context: Any) -> None:
    """Button actions for the unified Session manager card."""
    del context
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    if not runtime._is_authorized_user(getattr(update.effective_user, "id", None)):
        await query.answer()
        return
    _command, _, payload = str(getattr(query, "data", "") or "").partition(":")
    action, _, rest = payload.partition(":")
    action = action.strip().casefold()
    notice: str | None = None
    offset = 0
    show_archived = False
    view = "card"
    confirm_session: dict[str, Any] | None = None
    try:
        if action == "u":
            notice = await _session_card_switch(runtime, update, rest)
        elif action == "n":
            notice = await _session_card_create(runtime, update)
        elif action == "x":
            confirm_session = _card_current_session(runtime, update)
            view = "archive"
        elif action == "xc":
            # The confirmation names its target; anything else is a card the
            # user never agreed about and is never archived.
            confirmed_id = str(rest).strip()
            target = _session_by_id(runtime, update, confirmed_id) if confirmed_id else None
            current = _card_current_session(runtime, update)
            if target is None or str(current.get("session_id")) != str(
                target.get("session_id")
            ):
                notice = ui_language.tr("session.archive.changed")
            else:
                notice, _archived = await _session_card_archive(runtime, update, target)
        elif action == "m":
            view = "memory"
        elif action == "mn":
            notice = _session_card_promote(runtime, update)
            view = "memory"
        elif action == "ma":
            store = ensure_store(runtime)
            state = str(rest).strip() == "1"
            try:
                schedule = store.set_promotion_schedule(
                    agent_id=runtime.name, enabled=state
                )
            except Exception as exc:  # noqa: BLE001 - schedule store boundary
                notice = _session_failure_text(runtime, exc, operation="promote", phase="promote")
            else:
                notice = ui_language.tr(
                    "session.promotion_auto",
                    state=ui_language.tr(
                        "session.promotion_enabled" if schedule["enabled"] else "session.promotion_disabled"
                    ),
                )
            view = "memory"
        elif action == "a":
            show_archived = str(rest).strip() == "1"
        elif action == "pg":
            # Paging carries the filter it was rendered under, so the second
            # page of the archived view stays the archived view.
            parts = str(rest).split(":")
            try:
                offset = int(parts[0])
            except (ValueError, IndexError):
                offset = 0
            if len(parts) > 1:
                show_archived = parts[1].strip() == "1"
        elif action != "r":
            view = "card"

        if view == "archive":
            text, markup = _session_archive_confirm(
                confirm_session or _card_current_session(runtime, update)
            )
            await _session_card_edit(query, text, markup)
            await query.answer()
            return
        if view == "memory":
            store = ensure_store(runtime)
            await _session_card_edit(
                query,
                _session_memory_text(runtime, store, notice=notice),
                _session_memory_markup(runtime, store),
            )
            await query.answer()
            return
        data = _session_card_state(
            runtime, update, offset=offset, show_archived=show_archived
        )
        data["runtime"] = runtime
        await _session_card_edit(
            query,
            _session_card_text(data, notice=notice),
            _session_card_markup(data),
        )
        await query.answer()
    except Exception:  # noqa: BLE001 - never leave a Telegram spinner running
        await query.answer()
        raise


async def cmd_new(runtime: Any, update: Any, context: Any) -> None:
    if not runtime._is_authorized_user(update.effective_user.id):
        return
    if runtime_busy(runtime):
        await runtime._reply_text(update, ui_language.tr("session.busy"))
        return
    session = None
    phase = "read"
    try:
        _surface, _channel_key, resolved_owner, _explicit_session_id = (
            _update_session_route(runtime, update)
        )
        title = " ".join(
            str(value).strip()
            for value in (getattr(context, "args", None) or [])
            if str(value).strip()
        ).strip()
        phase = "create"
        session = ensure_store(runtime).create_session(
            owner_id=resolved_owner, agent_id=runtime.name, title=title or "New session",
        )
        phase = "reset_backend"
        await _reset_cli_backend(runtime, reason="cmd_new_session")
        phase = "bind"
        await _bind_session(runtime, update, session["session_id"])
        phase = "activate"
        _discard_session_transients(runtime)
        _prepare_clean_context(runtime, disable_saved_memory=False, clear_session_primer=True)
    except Exception as exc:  # noqa: BLE001 - provider and store boundary
        # No binding was attempted in this phase. A bind/activation exception may
        # follow a committed selection, so it must never trigger this cleanup.
        if session is not None and phase == "reset_backend":
            try:
                ensure_store(runtime).archive_session(session["session_id"], deleted=True)
            except Exception as cleanup_error:  # noqa: BLE001 - original failure stays authoritative
                _log_session_failure(runtime, cleanup_error, operation="new", phase="cleanup")
        await _reply_session_failure(runtime, update, exc, operation="new", phase=phase)
        return
    await runtime._reply_text(
        update,
        ui_language.tr("session.new_active", session_id=html.escape(session["session_id"])),
        parse_mode="HTML",
    )


async def cmd_sessions(runtime: Any, update: Any, context: Any) -> None:
    """The one interactive Session entry point.

    With no argument it renders the Session manager card. Typed sub-commands
    keep every old workflow scriptable: ``use``, ``archive``, ``promote`` and
    ``list`` all behave exactly like their former slash commands.
    """
    if not runtime._is_authorized_user(update.effective_user.id):
        return
    args = [
        str(arg).strip() for arg in (getattr(context, "args", None) or []) if str(arg).strip()
    ]
    if not args:
        await _session_card_deliver(runtime, update)
        return
    action = args[0].casefold()
    rest = args[1:]
    if action in {"use", "switch"}:
        if not rest:
            await _session_card_deliver(runtime, update)
            return
        await cmd_use(runtime, update, SimpleNamespace(args=rest))
        return
    if action == "archive":
        await cmd_archive(runtime, update, SimpleNamespace(args=[]))
        return
    if action in {"promote", "memory"}:
        if not rest:
            store = ensure_store(runtime)
            await runtime._reply_text(
                update,
                _session_memory_text(runtime, store),
                parse_mode="HTML",
                reply_markup=_session_memory_markup(runtime, store),
            )
            return
        await cmd_promote(runtime, update, SimpleNamespace(args=rest))
        return
    if action in {"list", "all"}:
        await _session_card_deliver(
            runtime, update, show_archived=(action == "all" or rest[:1] == ["all"])
        )
        return
    await _session_card_deliver(runtime, update)


def _select_session(
    runtime: Any, token: str, *, explicit_owner_id: str | None = None
) -> dict[str, Any]:
    rows = ensure_store(runtime).list_sessions(
        owner_id=owner_id(runtime, explicit_owner_id),
        agent_id=runtime.name,
        include_archived=False,
    )
    clean = str(token or "").strip()
    if clean.isdigit() and 1 <= int(clean) <= len(rows):
        return rows[int(clean) - 1]
    matches = [
        row
        for row in rows
        if row["session_id"] == clean
        or row["session_id"].startswith(clean)
        or row["title"].lower() == clean.lower()
    ]
    if len(matches) != 1:
        raise SessionNotFound(clean)
    return matches[0]


async def cmd_use(runtime: Any, update: Any, context: Any) -> None:
    if not runtime._is_authorized_user(update.effective_user.id):
        return
    args = list(getattr(context, "args", None) or [])
    if not args:
        # Bare /use used to print a usage line. It now opens the Session
        # manager card so the list is visible and tappable.
        await _session_card_deliver(runtime, update)
        return
    phase = {"value": "read"}
    try:
        _surface, _channel_key, resolved_owner, _explicit_session_id = (
            _update_session_route(runtime, update)
        )
        session = _select_session(
            runtime, " ".join(str(arg) for arg in args), explicit_owner_id=resolved_owner,
        )
        # Same activation path as the card buttons: one busy guard for both.
        await _activate_selected_session(runtime, update, session, phase=phase)
    except _SessionBusy:
        await runtime._reply_text(update, ui_language.tr("session.busy"))
        return
    except SessionNotFound as exc:
        if phase["value"] == "read":
            await runtime._reply_text(update, ui_language.tr("session.not_found"))
        else:
            await _reply_session_failure(
                runtime, update, exc, operation="use", phase=phase["value"]
            )
        return
    except Exception as exc:  # noqa: BLE001 - provider and store boundary
        await _reply_session_failure(
            runtime, update, exc, operation="use", phase=phase["value"]
        )
        return
    await runtime._reply_text(
        update,
        ui_language.tr(
            "session.using", session_id=html.escape(session["session_id"]),
            title=html.escape(session["title"]),
        ),
        parse_mode="HTML",
    )


async def cmd_current(runtime: Any, update: Any, context: Any) -> None:
    """Compatibility entry: /current now shows the Session manager card."""
    del context
    if not runtime._is_authorized_user(update.effective_user.id):
        return
    await _session_card_deliver(runtime, update)


async def cmd_archive(runtime: Any, update: Any, context: Any) -> None:
    del context
    if not runtime._is_authorized_user(update.effective_user.id):
        return
    phase = "read"
    try:
        session = current_session_for_update(runtime, update)
        if bool(session.get("is_default")):
            await runtime._reply_text(update, "the permanent default Session cannot be archived")
            return
        phase = "reset_backend"
        await _reset_cli_backend(runtime, reason="cmd_archive_session")
        phase = "archive"
        ensure_store(runtime).archive_session(session["session_id"])
        phase = "default"
        default = ensure_store(runtime).ensure_default_session(
            owner_id=_update_session_route(runtime, update)[2], agent_id=runtime.name,
        )
        phase = "bind"
        await _bind_session(runtime, update, default["session_id"])
        phase = "activate"
        _discard_session_transients(runtime)
        _prepare_clean_context(runtime, disable_saved_memory=False, clear_session_primer=True)
    except Exception as exc:  # noqa: BLE001 - provider and store boundary
        await _reply_session_failure(runtime, update, exc, operation="archive", phase=phase)
        return
    await runtime._reply_text(update, ui_language.tr("session.archived"))


def _utc_now_for_promotion() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _promoted_memory_exists(runtime: Any, origin_ref: str) -> bool:
    checker = getattr(runtime.memory_store, "memory_origin_exists", None)
    return bool(checker(origin_ref)) if callable(checker) else False


def promote_sessions(
    runtime: Any,
    *,
    session_ids: list[str] | None = None,
    trigger: str = "manual",
) -> dict[str, Any]:
    store = ensure_store(runtime)
    candidates = store.promotion_candidates(
        agent_id=runtime.name, session_ids=session_ids, limit=5000
    )
    promoted = 0
    for candidate in candidates:
        episode = f"User: {candidate['user_text']}\nAssistant: {candidate['assistant_text']}"
        recorder = runtime.memory_store.record_memory
        try:
            memory_id = recorder(
                "episodic",
                f"session:{candidate['session_id']}",
                episode,
                importance=1.0,
                origin="session_promotion",
                origin_ref=candidate["memory_origin_ref"],
                session_id=candidate["session_id"],
                run_id=candidate["run_id"],
                message_id=candidate["assistant_message_id"],
                promoted_at=_utc_now_for_promotion(),
            )
        except TypeError:
            memory_id = recorder(
                "episodic", f"session:{candidate['session_id']}", episode, importance=1.0
            )
        if memory_id is not None or _promoted_memory_exists(runtime, candidate["memory_origin_ref"]):
            if store.record_promoted(agent_id=runtime.name, candidate=candidate):
                promoted += 1
    return {
        "trigger": trigger,
        "candidate_count": len(candidates),
        "promoted_count": promoted,
        "pending_count": store.promotion_status(agent_id=runtime.name)["pending_count"],
    }


async def cmd_promote(runtime: Any, update: Any, context: Any) -> None:
    if not runtime._is_authorized_user(update.effective_user.id):
        return
    args = [str(arg).strip() for arg in (getattr(context, "args", None) or [])]
    action = args[0].lower() if args else "status"
    store = ensure_store(runtime)
    if action == "status":
        status = store.promotion_status(agent_id=runtime.name)
        schedule = status["schedule"]
        await runtime._reply_text(
            update,
            (
                f"{ui_language.tr('session.promotion')}: "
                + ui_language.tr(
                    "session.promotion_status",
                    state=ui_language.tr(
                        "common.on" if schedule.get("enabled") else "common.off"
                    ),
                    time=schedule.get("local_time"),
                    timezone=schedule.get("timezone"),
                    pending=status["pending_count"],
                    promoted=status["promoted_count"],
                )
            ),
        )
        return
    if action in {"now", "manual"} and len(args) == 1:
        session = current_session_for_update(runtime, update)
        result = promote_sessions(
            runtime, session_ids=[session["session_id"]], trigger="manual"
        )
        await runtime._reply_text(
            update,
            ui_language.tr(
                "session.promoted_current",
                promoted=result["promoted_count"],
                pending=result["pending_count"],
            ),
        )
        return
    if action == "all" and len(args) >= 2 and args[1].lower() == "now":
        result = promote_sessions(runtime, trigger="manual_all")
        await runtime._reply_text(
            update,
            ui_language.tr(
                "session.promoted_all", promoted=result["promoted_count"]
            ),
        )
        return
    if action == "auto" and len(args) >= 2 and args[1].lower() in {"on", "off"}:
        schedule = store.set_promotion_schedule(
            agent_id=runtime.name, enabled=args[1].lower() == "on"
        )
        await runtime._reply_text(
            update,
            ui_language.tr(
                "session.promotion_auto",
                state=ui_language.tr(
                    "session.promotion_enabled"
                    if schedule["enabled"]
                    else "session.promotion_disabled"
                ),
            ),
        )
        return
    if action in {"time", "manual"} and len(args) >= 2:
        schedule = store.set_promotion_schedule(
            agent_id=runtime.name,
            local_time=args[1],
            timezone_name=args[2] if len(args) >= 3 else None,
            enabled=True,
        )
        await runtime._reply_text(
            update,
            ui_language.tr(
                "session.promotion_time",
                time=schedule["local_time"],
                timezone=schedule["timezone"],
            ),
        )
        return
    await runtime._reply_text(
        update,
        ui_language.tr("session.promotion_usage"),
    )


def _schedule_now(schedule: Mapping[str, Any]) -> tuple[datetime, str]:
    timezone_name = str(schedule.get("timezone") or "local")
    if timezone_name == "local":
        now = datetime.now().astimezone()
    else:
        try:
            now = datetime.now(ZoneInfo(timezone_name))
        except ZoneInfoNotFoundError:
            now = datetime.now().astimezone()
    return now, now.date().isoformat()


def promotion_is_due(runtime: Any) -> tuple[bool, str]:
    store = ensure_store(runtime)
    schedule = (
        store.get_promotion_schedule(agent_id=runtime.name)
        if hasattr(store, "get_promotion_schedule")
        else store.promotion_status(agent_id=runtime.name)["schedule"]
    )
    if not bool(schedule.get("enabled", 1)):
        return False, ""
    now, local_date = _schedule_now(schedule)
    due = (
        now.strftime("%H:%M") >= str(schedule.get("local_time") or "00:00")
        and str(schedule.get("last_local_date") or "") != local_date
    )
    return due, local_date


async def automatic_promotion_loop(runtime: Any) -> None:
    while not bool(getattr(runtime, "is_shutting_down", False)):
        sleep_seconds = 60.0
        try:
            due, local_date = await asyncio.to_thread(promotion_is_due, runtime)
            if due:
                result = await asyncio.to_thread(
                    promote_sessions, runtime, trigger="scheduled"
                )
                await asyncio.to_thread(
                    ensure_store(runtime).mark_promotion_schedule_ran,
                    agent_id=runtime.name,
                    local_date=local_date,
                )
                runtime.logger.info(
                    "Scheduled Session promotion completed: promoted=%s pending=%s",
                    result["promoted_count"],
                    result["pending_count"],
                )
                sleep_seconds = 300.0
            elif not local_date:
                # Disabled schedule: check infrequently to minimize idle DB wakeups.
                sleep_seconds = 300.0
            else:
                # Already ran today -> sleep coarsely; before target time -> check every minute.
                store = ensure_store(runtime)
                schedule = (
                    await asyncio.to_thread(
                        store.get_promotion_schedule, agent_id=runtime.name
                    )
                    if hasattr(store, "get_promotion_schedule")
                    else {}
                )
                if str(schedule.get("last_local_date") or "") == local_date:
                    sleep_seconds = 300.0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            runtime.logger.exception("Scheduled Session promotion failed safely: %s", exc)
        await asyncio.sleep(sleep_seconds)


def start_automatic_promotion(runtime: Any) -> None:
    task = getattr(runtime, "_session_promotion_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        return
    runtime._session_promotion_task = asyncio.create_task(
        automatic_promotion_loop(runtime), name=f"session-promotion-{runtime.name}"
    )


__all__ = [
    "accept_request",
    "activate_backend_binding",
    "agent_workzone_state",
    "apply_agent_workzones",
    "apply_item_workzone",
    "apply_session_workzones",
    "bridge_recent_exchanges",
    "capture_backend_binding",
    "cmd_archive",
    "cmd_current",
    "cmd_new",
    "cmd_promote",
    "cmd_sessions",
    "cmd_use",
    "current_session_for_update",
    "current_session_workspace",
    "ensure_store",
    "finish_request_from_listener",
    "initialize_runtime_sessions",
    "item_session_workspace",
    "mark_running",
    "owner_id",
    "promote_sessions",
    "promotion_is_due",
    "publish_frontend_media_notification",
    "publish_frontend_media_notification_for_update",
    "pending_hchat_replies",
    "publish_frontend_message",
    "recent_exchanges",
    "record_assistant_delivery",
    "record_working_exchange",
    "request_route_for_update",
    "reset_for_retry",
    "session_memory_store",
    "sessions_callback",
    "session_workzone",
    "session_workzone_state",
    "start_automatic_promotion",
    "telegram_delivery_state_for_update",
    "telegram_delivery_texts_for_update",
]
# HASHI-Fingerprint: hfp_037578eb59c34de8a24d7a212caf3bc4
