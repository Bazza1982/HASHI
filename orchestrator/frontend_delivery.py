"""Typed per-Run delivery routes for HASHI Frontend Connectors.

Run destinations are frozen at admission; mirror preferences are rechecked at delivery.
Legacy client-supplied delivery policies remain readable but cannot override
the owner's connector preferences.
"""
from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping
from typing import Any


DELIVERY_POLICY_TYPE = "hashi.frontend-delivery-policy"
DELIVERY_POLICY_VERSION = 2
DELIVERY_POLICY_SCOPE = "run"
LEGACY_TUI_DELIVERY_POLICY_TYPE = "hashi.frontend-delivery"
LEGACY_TUI_DELIVERY_POLICY_VERSION = 1
TUI_FRONTEND_KIND = "tui"
TUI_MUTATING_PROXY_OPERATIONS = frozenset(
    {
        "chat",
        "chat_attachment",
        "session_run",
        "session_command_invocation",
        "session_attachment_run",
        "session_workzone_attachment_run",
        "speech",
        "voice_profile",
    }
)
FRONTEND_CLIENT_METADATA_KEY = "frontend_client"
FRONTEND_DELIVERY_METADATA_KEY = "frontend_delivery_policy"
RUN_DELIVERY_ROUTE_METADATA_KEY = "_run_delivery_route"
TELEGRAM_OWNER_MIRROR_AT_ADMISSION = "_telegram_owner_mirror_at_admission"
RUN_DELIVERY_ROUTE_TYPE = "hashi.run-delivery-route"
RUN_DELIVERY_ROUTE_VERSION = 1


def _surface(value: Any, *, fallback: str = "unknown") -> str:
    normalized = str(value or "").strip().casefold()
    if (
        not normalized
        or len(normalized) > 80
        or any(
            character not in "abcdefghijklmnopqrstuvwxyz0123456789._-"
            for character in normalized
        )
    ):
        return fallback
    return normalized


def _channel(value: Any, *, fallback: str = "default") -> str:
    normalized = str(value or "").strip()
    if not normalized or len(normalized) > 512 or any(
        ord(character) < 32 for character in normalized
    ):
        return fallback
    return normalized


def _telegram_channel(value: Any) -> str | None:
    """Return a usable Telegram channel, keeping an unresolved zero fail-closed."""

    normalized = _channel(value, fallback="")
    return normalized if normalized and normalized != "0" else None


def _destination(surface: Any, channel_key: Any) -> dict[str, str]:
    return {
        "surface": _surface(surface),
        "channel_key": _channel(channel_key),
    }


def normalize_run_delivery_route(value: Any) -> dict[str, Any]:
    """Validate PAO's private, immutable route snapshot for one Run."""

    if not isinstance(value, Mapping):
        raise ValueError("Run delivery route must be an object")
    if str(value.get("type") or "") != RUN_DELIVERY_ROUTE_TYPE:
        raise ValueError("unsupported Run delivery route type")
    if value.get("version") != RUN_DELIVERY_ROUTE_VERSION:
        raise ValueError("unsupported Run delivery route version")
    if str(value.get("scope") or "") != "run":
        raise ValueError("Run delivery route scope must be run")
    primary_raw = value.get("primary")
    primary = None
    if primary_raw is not None:
        if not isinstance(primary_raw, Mapping):
            raise ValueError("Run delivery route primary must be an object or null")
        primary = _destination(
            primary_raw.get("surface"), primary_raw.get("channel_key")
        )
        if primary["surface"] == "unknown":
            raise ValueError("Run delivery route primary surface is invalid")
    mirrors_raw = value.get("mirrors")
    if not isinstance(mirrors_raw, (list, tuple)):
        raise ValueError("Run delivery route mirrors must be a list")
    mirrors: list[dict[str, str]] = []
    seen = {primary["surface"]} if primary is not None else set()
    for raw in mirrors_raw:
        if not isinstance(raw, Mapping):
            raise ValueError("Run delivery route mirror must be an object")
        destination = _destination(raw.get("surface"), raw.get("channel_key"))
        surface = destination["surface"]
        if surface == "unknown":
            raise ValueError("Run delivery route mirror surface is invalid")
        if surface in seen:
            raise ValueError("Run delivery route destinations must be unique")
        seen.add(surface)
        mirrors.append(destination)
    automatic = value.get("automatic")
    if not isinstance(automatic, bool):
        raise ValueError("Run delivery route automatic must be boolean")
    if automatic != bool(primary is not None or mirrors):
        raise ValueError("Run delivery route automatic contradicts its destinations")
    result = {
        "type": RUN_DELIVERY_ROUTE_TYPE,
        "version": RUN_DELIVERY_ROUTE_VERSION,
        "scope": "run",
        "primary": primary,
        "mirrors": mirrors,
        "automatic": automatic,
    }
    snapshot = value.get(TELEGRAM_OWNER_MIRROR_AT_ADMISSION)
    if snapshot is not None:
        if (not isinstance(snapshot, Mapping) or type(snapshot.get("value")) is not bool
                or type(snapshot.get("document_revision")) is not int
                or snapshot["document_revision"] < 0
                or (snapshot.get("revision") is not None and
                    (type(snapshot["revision"]) is not int or snapshot["revision"] < 0
                     or snapshot["revision"] > snapshot["document_revision"]))):
            raise ValueError("invalid Telegram owner preference snapshot")
        result[TELEGRAM_OWNER_MIRROR_AT_ADMISSION] = {
            "value": snapshot["value"], "revision": snapshot.get("revision"),
            "document_revision": snapshot["document_revision"],
        }
    return result


def freeze_run_delivery_route(
    *,
    message_source_id: str,
    session_surface: str,
    session_channel_key: str,
    chat_id: Any,
    telegram_requested: bool,
    whatsapp_requested: bool = False,
    whatsapp_channel_key: Any | None = None,
    primary_channel_key: Any | None = None,
    terminal_exchange: bool = False,
    additional_mirrors: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] = (),
    telegram_owner_preference_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the sole Connector route before PAO persists or projects a Run.

    ``telegram_requested`` is already the server-side admission decision.  It
    represents a mirror for non-Telegram frontends, not a right for caller
    metadata to suppress or redirect another connector.
    """

    source_id = _surface(message_source_id)
    resolved_surface = _surface(session_surface)
    resolved_channel = _channel(session_channel_key)
    primary_channel = _channel(primary_channel_key, fallback=resolved_channel)
    telegram_channel = _telegram_channel(chat_id)

    if source_id == "telegram":
        primary = (
            _destination("telegram", telegram_channel)
            if telegram_channel is not None
            else None
        )
    elif source_id == "tui":
        primary = _destination("tui", primary_channel)
    elif source_id == "whatsapp":
        primary = _destination("whatsapp", primary_channel)
    elif source_id == "hchat" and terminal_exchange:
        # A terminal HChat/Exchange reply belongs to the conversation that
        # received it.  Telegram is a mirror there — the owner/instance switch
        # can stop it — and it is never the primary destination, unless the
        # receiving conversation really is a Telegram conversation.
        if resolved_surface == "telegram" and telegram_channel is not None:
            primary = _destination("telegram", telegram_channel)
        elif resolved_surface not in {"unknown", "hashi.internal"}:
            primary = _destination(resolved_surface, resolved_channel)
        else:
            primary = None
    elif source_id == "hchat":
        # HChat is the message semantic.  The authenticated transport remains
        # its own Connector so Remote and Exchange can use separate adapters,
        # health, receipts, and recovery without pretending to be one another.
        relay_surface = (
            resolved_surface
            if resolved_surface in {"hchat", "remote", "exchange"}
            else "hchat"
        )
        primary = _destination(relay_surface, primary_channel)
    elif source_id == "hashi.internal":
        primary = (
            _destination("telegram", telegram_channel)
            if telegram_requested and telegram_channel is not None
            else None
        )
    else:
        primary_surface = (
            resolved_surface
            if resolved_surface not in {"unknown", "scheduled"}
            else ("api" if source_id == "api" else source_id)
        )
        primary = (
            _destination(primary_surface, primary_channel)
            if primary_surface not in {"unknown", "hashi.internal"}
            else None
        )

    mirrors: list[dict[str, str]] = []
    primary_surface = primary["surface"] if primary is not None else ""
    if (
        telegram_requested
        and telegram_channel is not None
        and primary_surface != "telegram"
        # A terminal Exchange reply keeps Telegram as an optional mirror: it
        # answers a peer, so the acknowledgement-loop suppression still applies
        # to the peer surface, not to the owner's own switchable mirror.
        and (not terminal_exchange or source_id == "hchat")
    ):
        mirrors.append(_destination("telegram", telegram_channel))
    if (
        whatsapp_requested
        and whatsapp_channel_key
        and primary_surface != "whatsapp"
        and not terminal_exchange
    ):
        mirrors.append(_destination("whatsapp", whatsapp_channel_key))
    if not terminal_exchange:
        seen_surfaces = {
            primary_surface,
            *(item["surface"] for item in mirrors),
        }
        for raw in additional_mirrors:
            if not isinstance(raw, Mapping):
                raise ValueError("additional mirror destination must be an object")
            destination = _destination(raw.get("surface"), raw.get("channel_key"))
            if destination["surface"] == "unknown":
                raise ValueError("additional mirror surface is invalid")
            if destination["surface"] in seen_surfaces:
                continue
            seen_surfaces.add(destination["surface"])
            mirrors.append(destination)

    return normalize_run_delivery_route(
        {
            "type": RUN_DELIVERY_ROUTE_TYPE,
            "version": RUN_DELIVERY_ROUTE_VERSION,
            "scope": "run",
            "primary": primary,
            "mirrors": mirrors,
            "automatic": bool(primary is not None or mirrors),
            TELEGRAM_OWNER_MIRROR_AT_ADMISSION: telegram_owner_preference_snapshot,
        }
    )


def route_destination(
    route: Mapping[str, Any] | None, surface: str
) -> dict[str, str] | None:
    """Return one destination from a validated route without exposing aliases."""

    try:
        normalized = normalize_run_delivery_route(route)
    except ValueError:
        return None
    wanted = _surface(surface)
    destinations = [normalized.get("primary"), *normalized["mirrors"]]
    for destination in destinations:
        if isinstance(destination, Mapping) and destination.get("surface") == wanted:
            return copy.deepcopy(dict(destination))
    return None


def project_run_delivery_route(route: Mapping[str, Any] | None) -> dict[str, Any]:
    """Project only non-secret destination facts into current-message PCM."""

    normalized = normalize_run_delivery_route(route)
    primary = normalized.get("primary")
    mirrors = [item["surface"] for item in normalized["mirrors"]]
    return {
        "surface": primary["surface"] if isinstance(primary, Mapping) else "none",
        "mirrors": mirrors,
        "automatic": bool(normalized["automatic"]),
        # Compatibility for older TUI consumers.  This is a plan, never a
        # delivery-success flag.
        "telegram_mirror": "telegram" in mirrors,
    }


def delivery_intent_from_run_route(
    route: Mapping[str, Any] | None,
    *,
    event_id: str,
    session_id: str,
    idempotency_key: str,
    content_modes: list[str] | tuple[str, ...] = ("text",),
) -> dict[str, Any]:
    """Project the frozen compatibility route into endpoint-level FC intent."""

    from orchestrator.frontend_connector_registry import (
        canonical_connector_id,
        connector_delivery_content_modes,
        endpoint_id_for,
        registered_connector_id,
    )
    from orchestrator.frontend_contracts import normalize_delivery_intent

    normalized_route = normalize_run_delivery_route(route)
    normalized_content_modes = tuple(
        dict.fromkeys(
            str(mode or "").strip().casefold()
            for mode in content_modes
            if str(mode or "").strip()
        )
    )
    raw_destinations = [
        ("primary", normalized_route.get("primary")),
        *[("mirror", item) for item in normalized_route["mirrors"]],
    ]
    destinations = []
    for role, item in raw_destinations:
        if not isinstance(item, Mapping):
            continue
        surface = str(item["surface"])
        channel_key = str(item["channel_key"])
        try:
            connector_id = canonical_connector_id(
                surface, ingress_transport=surface, surface=surface
            )
        except ValueError:
            connector_id = registered_connector_id(surface)
        allowed_modes = connector_delivery_content_modes(connector_id)
        selected_modes = (
            tuple(mode for mode in normalized_content_modes if mode in allowed_modes)
            if allowed_modes
            else normalized_content_modes
        )
        if allowed_modes and not selected_modes:
            continue
        destinations.append(
            {
                "connector_id": connector_id,
                "endpoint_id": endpoint_id_for(
                    connector_id,
                    ingress_transport=surface,
                    channel_key=channel_key,
                ),
                "channel_key": channel_key,
                "role": role,
                "content_modes": list(selected_modes),
                # The old Telegram transport cannot prove idempotent retries.
                "retry_class": "query_before_retry",
            }
        )
    digest = hashlib.sha256(str(idempotency_key).encode("utf-8")).hexdigest()
    return normalize_delivery_intent(
        {
            "type": "hashi.delivery-intent",
            "version": 2,
            "scope": "run",
            "event_id": event_id,
            "session_id": session_id,
            "idempotency_digest": f"sha256:{digest}",
            "destinations": destinations,
        }
    )


def _client_id(value: Any) -> str:
    client_id = str(value or "").strip()
    if (
        not client_id
        or len(client_id) > 128
        or any(ord(character) < 33 or ord(character) > 126 for character in client_id)
    ):
        raise ValueError("frontend delivery policy requires a valid client_id")
    return client_id


def frontend_run_delivery_policy(
    *,
    connector_id: str,
    client_id: str,
    targets: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
) -> dict[str, Any]:
    """Build a client-bound per-Run policy over connector-neutral targets."""

    normalized_connector = _surface(connector_id, fallback="")
    if normalized_connector == "unknown":
        raise ValueError("frontend delivery policy requires a valid connector_id")
    return {
        "type": DELIVERY_POLICY_TYPE,
        "version": DELIVERY_POLICY_VERSION,
        "scope": DELIVERY_POLICY_SCOPE,
        "connector_id": normalized_connector,
        "client_id": _client_id(client_id),
        "targets": [
            {
                "connector_id": _surface(item.get("connector_id"), fallback=""),
                "role": str(item.get("role") or "").strip().casefold(),
                "enabled": item.get("enabled"),
            }
            for item in targets
        ],
    }


def normalize_frontend_run_delivery_policy(
    value: Any,
    *,
    connector_id: str,
    client_id: str,
) -> dict[str, Any]:
    """Validate generic delivery preferences, with a v1 TUI compatibility read."""

    if not isinstance(value, Mapping):
        raise ValueError("delivery_policy must be an object")
    expected_client_id = _client_id(client_id)
    expected_connector = _surface(connector_id, fallback="")
    if expected_connector == "unknown":
        raise ValueError("frontend delivery policy connector is invalid")
    # Read-only migration for older TUI clients. New writers emit only v2.
    if (
        str(value.get("type") or "") == LEGACY_TUI_DELIVERY_POLICY_TYPE
        and value.get("version") == LEGACY_TUI_DELIVERY_POLICY_VERSION
        and expected_connector == TUI_FRONTEND_KIND
        and str(value.get("frontend") or "") == TUI_FRONTEND_KIND
    ):
        telegram = value.get("telegram")
        if not isinstance(telegram, Mapping) or not isinstance(
            telegram.get("mirror"), bool
        ):
            raise ValueError("legacy delivery_policy telegram.mirror must be boolean")
        if _client_id(value.get("client_id")) != expected_client_id:
            raise ValueError("delivery_policy client_id mismatch")
        return frontend_run_delivery_policy(
            connector_id=expected_connector,
            client_id=expected_client_id,
            targets=[
                {
                    "connector_id": "telegram",
                    "role": "mirror",
                    "enabled": bool(telegram["mirror"]),
                }
            ],
        )
    if str(value.get("type") or "") != DELIVERY_POLICY_TYPE:
        raise ValueError("unsupported delivery_policy type")
    if value.get("version") != DELIVERY_POLICY_VERSION:
        raise ValueError("unsupported delivery_policy version")
    if str(value.get("scope") or "") != DELIVERY_POLICY_SCOPE:
        raise ValueError("delivery_policy scope must be run")
    if _surface(value.get("connector_id"), fallback="") != expected_connector:
        raise ValueError("delivery_policy connector_id mismatch")
    if _client_id(value.get("client_id")) != expected_client_id:
        raise ValueError("delivery_policy client_id mismatch")
    targets = value.get("targets")
    if not isinstance(targets, (list, tuple)) or len(targets) > 16:
        raise ValueError("delivery_policy targets must be a list of at most 16 entries")
    normalized_targets: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for target in targets:
        if not isinstance(target, Mapping):
            raise ValueError("delivery_policy target must be an object")
        target_connector = _surface(target.get("connector_id"), fallback="")
        role = str(target.get("role") or "").strip().casefold()
        enabled = target.get("enabled")
        if target_connector == "unknown" or role not in {"mirror", "subscriber"}:
            raise ValueError("delivery_policy target is invalid")
        if not isinstance(enabled, bool):
            raise ValueError("delivery_policy target enabled must be boolean")
        identity = (target_connector, role)
        if identity in seen:
            raise ValueError("delivery_policy targets must be unique")
        seen.add(identity)
        normalized_targets.append(
            {
                "connector_id": target_connector,
                "role": role,
                "enabled": enabled,
            }
        )
    return frontend_run_delivery_policy(
        connector_id=expected_connector,
        client_id=expected_client_id,
        targets=normalized_targets,
    )


def tui_run_delivery_policy(*, telegram_mirror: bool, client_id: str) -> dict[str, Any]:
    """Compatibility builder; its wire representation is the generic v2 policy."""

    return frontend_run_delivery_policy(
        connector_id=TUI_FRONTEND_KIND,
        client_id=client_id,
        targets=[
            {
                "connector_id": "telegram",
                "role": "mirror",
                "enabled": bool(telegram_mirror),
            }
        ],
    )


def normalize_tui_run_delivery_policy(
    value: Any,
    *,
    client_id: str,
) -> dict[str, Any]:
    """Compatibility validator for the built-in TUI per-Run preference."""

    return normalize_frontend_run_delivery_policy(
        value,
        connector_id=TUI_FRONTEND_KIND,
        client_id=client_id,
    )


def tui_request_metadata(
    *,
    telegram_mirror: bool,
    client_id: str,
) -> dict[str, Any]:
    """Build legacy TUI metadata; its mirror target is non-authoritative."""

    normalized_client_id = _client_id(client_id)
    return {
        FRONTEND_CLIENT_METADATA_KEY: {
            "kind": TUI_FRONTEND_KIND,
            "client_id": normalized_client_id,
        },
        FRONTEND_DELIVERY_METADATA_KEY: tui_run_delivery_policy(
            telegram_mirror=telegram_mirror,
            client_id=normalized_client_id,
        ),
    }


def owner_mirror_for_admission(
    *,
    request_metadata: Mapping[str, Any] | None,
    state_root: Any | None,
    connector_id: str,
    default: bool,
) -> bool:
    """Resolve one owner-scoped mirror preference without trusting client policy."""

    if state_root is None:
        return default
    metadata = request_metadata if isinstance(request_metadata, Mapping) else {}
    owner_id = str(metadata.get("owner_id") or "").strip()
    if not owner_id:
        return default
    try:
        from orchestrator.connector_delivery_preferences import (
            get_connector_preference,
        )

        return get_connector_preference(
            state_root,
            owner_id,
            connector_id,
            "mirror",
            default=default,
        )
    except Exception:
        return default


def instance_safety_silenced(state_root: Any | None) -> bool:
    """Report whether this instance is under the safety silence.

    Reads fail open: a damaged preference document must never silence an
    instance on its own, exactly like the mirror switch.
    """

    if state_root is None:
        return False
    try:
        from orchestrator.connector_delivery_preferences import (
            instance_telegram_silenced,
        )

        return instance_telegram_silenced(state_root, default=False)
    except Exception:
        return False


def instance_mirror_globally_off(state_root: Any | None) -> bool:
    """Report whether the instance-wide switch suppresses every mirror.

    The safety silence is a superset of the mirror switch: while it is active
    nothing may mirror, even for an Agent pinned to always on.

    An unreadable store keeps the historical behaviour (mirrors allowed) so a
    damaged preference document cannot silently stop delivery on its own.
    """

    if state_root is None:
        return False
    if instance_safety_silenced(state_root):
        return True
    try:
        from orchestrator.connector_delivery_preferences import (
            instance_telegram_mirror_enabled,
        )

        return not instance_telegram_mirror_enabled(state_root, default=True)
    except Exception:
        return False


def configured_owner_mirror_destinations(
    *,
    request_metadata: Mapping[str, Any] | None,
    state_root: Any | None,
) -> tuple[dict[str, str], ...]:
    """Resolve registry-declared owner mirrors for one immutable Run route."""

    metadata = request_metadata if isinstance(request_metadata, Mapping) else {}
    owner_id = str(metadata.get("owner_id") or "").strip()
    if state_root is None or not owner_id:
        return ()
    from orchestrator.frontend_connector_registry import owner_mirror_connector_ids

    destinations: list[dict[str, str]] = []
    for connector_id in owner_mirror_connector_ids():
        if owner_mirror_for_admission(
            request_metadata=metadata,
            state_root=state_root,
            connector_id=connector_id,
            default=False,
        ):
            destinations.append({"surface": connector_id, "channel_key": owner_id})
    return tuple(destinations)


def telegram_delivery_for_admission(
    *,
    source: str,
    request_metadata: Mapping[str, Any] | None,
    state_root: Any | None = None,
    agent_id: Any | None = None,
    agent_config_path: Any | None = None,
) -> bool:
    """Preserve Telegram primaries and freeze the effective Agent mirror policy."""

    metadata = request_metadata if isinstance(request_metadata, Mapping) else {}
    from orchestrator.frontend_connector_registry import canonical_connector_id

    connector_id = canonical_connector_id(
        str(source or ""),
        ingress_transport=str(metadata.get("ingress_transport") or ""),
        surface=str(metadata.get("session_surface") or ""),
    )
    if connector_id == "telegram" and source_is_telegram_ingress(source) is not False:
        # Only a message a Telegram user really sent keeps an unconditional
        # Telegram destination.  An internal dispatch (HAL, an HChat receipt)
        # borrows the Agent's chat id for its notification; the Connector alone
        # must not turn that into a Telegram primary that ignores the switch.
        return True
    instance_enabled = owner_mirror_for_admission(
        request_metadata=metadata,
        state_root=state_root,
        connector_id="telegram",
        default=True,
    )
    return _resolve_agent_telegram_mirror(
        instance_enabled,
        agent_id=agent_id,
        agent_config_path=agent_config_path,
        instance_global_off=instance_mirror_globally_off(state_root),
    )


def _resolve_agent_telegram_mirror(
    instance_enabled: bool,
    *,
    agent_id: Any,
    agent_config_path: Any,
    instance_global_off: bool = False,
) -> bool:
    if instance_global_off:
        return False
    if agent_config_path is None or not str(agent_id or "").strip():
        return instance_enabled
    try:
        from orchestrator.agent_delivery_policy import (
            load_agent_telegram_mirror_policy,
            resolve_telegram_mirror_policy,
        )

        policy = load_agent_telegram_mirror_policy(agent_config_path, agent_id)
        return resolve_telegram_mirror_policy(
            policy,
            instance_enabled=instance_enabled,
            instance_global_off=instance_global_off,
        )
    except (OSError, TypeError, ValueError):
        # A missing/corrupt Agent policy must not accidentally enable a mirror.
        # Telegram-origin traffic was returned above and remains deliverable.
        return False


_TELEGRAM_INGRESS_SOURCES = frozenset(
    {
        "telegram",
        "text",
        "photo",
        "voice",
        "audio",
        "video",
        "document",
        "sticker",
        "multimodal",
    }
)

# Sources that are generated inside this instance.  A Telegram chat id they
# carry is a borrowed display handle, never proof of Telegram ingress.
_INTERNAL_ORIGIN_PREFIXES = (
    "hchat",
    "protocol:",
    "scheduler",
    "cron",
    "heartbeat",
    "proactive",
    "bridge:",
    "bridge-transfer:",
    "bridge-fork:",
    "hal",
    "startup",
    "system",
    "session_reset",
    "api",
    "browser",
    "workbench",
    "session-api",
    "cos-query:",
    "ticket:",
    "loop_skill",
    "background",
)


def source_is_telegram_ingress(source: Any) -> bool | None:
    """Classify a Run's legacy source as Telegram ingress.

    ``None`` means the source label does not prove either way; callers keep the
    historical behaviour instead of guessing.
    """

    normalized = str(source or "").strip().casefold()
    if not normalized:
        return None
    if normalized in _TELEGRAM_INGRESS_SOURCES or normalized.startswith("telegram."):
        return True
    if normalized.startswith(_INTERNAL_ORIGIN_PREFIXES):
        return False
    return None


def run_origin_is_telegram_ingress(
    run: Mapping[str, Any] | None, metadata: Mapping[str, Any] | None
) -> bool | None:
    """Return whether this Run's message really came in through Telegram."""

    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    run_map = run if isinstance(run, Mapping) else {}
    # The Run's own source is the explicit ingress record written at admission.
    # A snapshot can only ever infer a Telegram label from the chat id, so an
    # explicit internal source outranks an inferred one.  This is what stops a
    # HAL dispatch queued by an older build (source=hal, snapshot id=telegram
    # because it borrowed the chat id) from answering as a Telegram
    # conversation after a restart.
    run_source = source_is_telegram_ingress(run_map.get("source"))
    try:
        from orchestrator.message_context import MESSAGE_CONTEXT_METADATA_KEY
    except Exception:  # pragma: no cover - import cycle guard
        MESSAGE_CONTEXT_METADATA_KEY = "message_context_snapshot"
    snapshot = metadata_map.get(MESSAGE_CONTEXT_METADATA_KEY)
    if isinstance(snapshot, Mapping):
        message_source = snapshot.get("message_source")
        if isinstance(message_source, Mapping):
            source_id = str(message_source.get("id") or "").strip().casefold()
            if source_id:
                if source_id != "telegram":
                    return False
                return run_source is not False
        legacy = source_is_telegram_ingress(snapshot.get("legacy_source"))
        if legacy is False:
            return False
        if legacy is True:
            return run_source is not False
    return run_source


def persisted_run_record(
    runtime: Any,
    request_id: str | None,
    owner_id: str | None = None,
) -> Mapping[str, Any] | None:
    """Read one persisted Run, the only evidence left after a restart."""

    key = str(request_id or "").strip()
    if not key:
        return None
    try:
        from orchestrator.runtime_session import ensure_store

        store = getattr(runtime, "session_store", None)
        if store is None:
            store = ensure_store(runtime)
    except Exception:  # noqa: BLE001 - evidence is optional, never a crash
        return None
    loader = getattr(store, "get_run_by_request", None)
    if not callable(loader):
        return None
    owner_scope = str(owner_id or "").strip() or None
    agent_scope = getattr(runtime, "name", None)
    scopes: list[tuple[str | None, Any]] = [(owner_scope, agent_scope)]
    if agent_scope is not None:
        scopes.append((owner_scope, None))
    if owner_scope is not None:
        scopes.append((None, None))
    for scope_owner, scope_agent in scopes:
        try:
            stored = loader(key, owner_id=scope_owner, agent_id=scope_agent)
        except Exception:  # noqa: BLE001 - a missing Run keeps old behaviour
            continue
        if isinstance(stored, Mapping):
            return stored
    return None


def persisted_run_origin_is_telegram_ingress(
    runtime: Any,
    request_id: str | None,
    owner_id: str | None = None,
) -> bool | None:
    """Recover a Run's admission evidence from its persisted row.

    A Run admitted before a restart no longer has frozen metadata in memory, so
    the in-memory check cannot tell a real Telegram conversation from a
    borrowed chat id.  The stored Run keeps both the legacy source and the
    admission snapshot; the same classification applies to them, so an internal
    receipt that was queued as a Telegram primary still obeys the switch after
    recovery.
    """

    stored = persisted_run_record(runtime, request_id, owner_id)
    if not isinstance(stored, Mapping):
        return None
    return run_origin_is_telegram_ingress(
        stored, {"message_context_snapshot": stored.get("message_context")}
    )


def telegram_mirror_allowed_for_run(
    runtime: Any,
    request_id: str | None,
    *,
    frozen_route: Mapping[str, Any] | None = None,
    owner_id: str | None = None,
) -> bool:
    """Recheck the current mirror policy for a Run's frozen Telegram destination."""
    from orchestrator.runtime_session import request_metadata

    global_config = getattr(runtime, "global_config", None)
    state_root = getattr(global_config, "bridge_home", None)
    if instance_safety_silenced(state_root):
        # The safety silence is not a mirror preference. It is decided before
        # any route short-circuit, so a Telegram primary destination or a Run
        # admitted without a frozen route cannot step around the cut.
        return False

    run = request_metadata(runtime, request_id)
    metadata = run.get("request_metadata") if isinstance(run, Mapping) else None
    metadata = metadata if isinstance(metadata, Mapping) else {}
    stored_run: Mapping[str, Any] | None = None
    route_value = frozen_route or metadata.get(RUN_DELIVERY_ROUTE_METADATA_KEY)
    if not route_value and str(request_id or "").strip():
        # A task recovered from the outbox can arrive without the frozen route
        # in memory.  Its Run still remembers where the answer was admitted to
        # go, so recovery judges the same route instead of skipping the check.
        stored_run = persisted_run_record(runtime, request_id, owner_id)
        if isinstance(stored_run, Mapping):
            route_value = stored_run.get("delivery_route")
    if not route_value:
        # A Run with no frozen route has no destination of its own: a thinking
        # or commentary flush and the synthesized recovery turn arrive with
        # neither a primary nor a mirror.  Only the switches can answer, and the
        # blind ``True`` that stood here is how ``/telegram off global`` leaked
        # reasoning and commentary to Telegram.
        if instance_mirror_globally_off(state_root):
            return False
        if state_root is None:
            return True
        owner = str(
            owner_id
            or (run.get("owner_id") if isinstance(run, Mapping) else None)
            or metadata.get("owner_id")
            or ""
        ).strip()
        if not owner:
            return True
        from orchestrator.connector_delivery_preferences import (
            get_connector_preference,
        )

        return get_connector_preference(
            state_root, owner, "telegram", "mirror", default=True,
        )
    try:
        route = normalize_run_delivery_route(route_value)
    except ValueError:
        return False
    primary = route.get("primary")
    primary_is_telegram = (
        isinstance(primary, Mapping) and primary.get("surface") == "telegram"
    )
    origin_is_telegram = run_origin_is_telegram_ingress(run, metadata)
    if origin_is_telegram is None and primary_is_telegram:
        # A queued task that outlived the Worker has no frozen metadata left in
        # memory.  Read the same evidence from the persisted Run instead of
        # treating an unknown origin as a real Telegram conversation.
        if stored_run is None:
            stored_run = persisted_run_record(
                runtime,
                request_id,
                owner_id
                or (run.get("owner_id") if isinstance(run, Mapping) else None),
            )
        if isinstance(stored_run, Mapping):
            origin_is_telegram = run_origin_is_telegram_ingress(
                stored_run,
                {"message_context_snapshot": stored_run.get("message_context")},
            )
    if primary_is_telegram and origin_is_telegram is not False:
        # Only a conversation that really arrived from Telegram answers as a
        # Telegram primary.  Anything else in the primary slot is a borrowed
        # chat id and obeys the same switch as a mirror.
        return True
    if primary_is_telegram:
        logger = getattr(runtime, "logger", None)
        if logger is not None:
            logged_source = (run or {}).get("source") or (
                stored_run.get("source") if isinstance(stored_run, Mapping) else ""
            )
            logger.info(
                "Telegram primary for %s is not Telegram ingress (source=%s); "
                "applying the instance/owner switch",
                request_id,
                str(logged_source or ""),
            )
    elif not any(destination.get("surface") == "telegram" for destination in route["mirrors"]):
        return False
    owner = str(owner_id or run.get("owner_id") or metadata.get("owner_id") or "").strip()
    # The instance-wide switch also stops mirrors this Run has not sent yet.
    if instance_mirror_globally_off(state_root):
        return False
    if state_root is None:
        # Legacy runtimes without an instance preference store retain their
        # admitted default; no persisted owner switch is available to read.
        return _resolve_agent_telegram_mirror(
            True, agent_id=getattr(runtime, "name", None),
            agent_config_path=getattr(global_config, "config_path", None),
        )
    # An explicit owner switch-off during this Run takes effect even for an
    # Agent configured to override the owner's normal admission preference.
    # The per-preference revision detects an off/on/off sequence without
    # confusing another owner's changes with this Run's policy.
    from orchestrator.connector_delivery_preferences import get_connector_preference_snapshot

    current = get_connector_preference_snapshot(
        state_root, owner, "telegram", "mirror", default=True,
    )
    if current is None:
        return False
    if current["value"] is False:
        admitted = metadata.get(TELEGRAM_OWNER_MIRROR_AT_ADMISSION)
        if not isinstance(admitted, Mapping):
            admitted = route.get(TELEGRAM_OWNER_MIRROR_AT_ADMISSION)
        if not isinstance(admitted, Mapping) or admitted.get("value") is not False:
            return False
        before_revision = admitted.get("revision")
        current_revision = current.get("revision")
        before_document = admitted.get("document_revision")
        if type(before_document) is not int:
            return False
        if type(current_revision) is int:
            reference = before_revision if type(before_revision) is int else before_document
            if current_revision > reference:
                return False
        elif current["document_revision"] != before_document:
            # An older writer omitted scoped revisions; do not infer that an
            # off switch was unchanged from the unrelated document revision.
            return False
    return _resolve_agent_telegram_mirror(
        current["value"],
        agent_id=getattr(runtime, "name", None),
        agent_config_path=getattr(global_config, "config_path", None),
    )


def configured_whatsapp_mirror_channel(global_config: Any) -> str | None:
    """Use only one explicitly allowed personal recipient for automatic mirrors."""

    config = getattr(global_config, "whatsapp", None)
    if not isinstance(config, Mapping):
        return None
    numbers = config.get("allowed_numbers")
    if not isinstance(numbers, (list, tuple)) or len(numbers) != 1:
        return None
    digits = str(numbers[0]).strip().removeprefix("+")
    if not digits.isdigit() or not 7 <= len(digits) <= 15:
        return None
    return f"{digits}@s.whatsapp.net"


__all__ = [
    "DELIVERY_POLICY_TYPE",
    "DELIVERY_POLICY_VERSION",
    "FRONTEND_CLIENT_METADATA_KEY",
    "FRONTEND_DELIVERY_METADATA_KEY",
    "RUN_DELIVERY_ROUTE_METADATA_KEY",
    "RUN_DELIVERY_ROUTE_TYPE",
    "RUN_DELIVERY_ROUTE_VERSION",
    "freeze_run_delivery_route",
    "delivery_intent_from_run_route",
    "configured_owner_mirror_destinations",
    "configured_whatsapp_mirror_channel",
    "frontend_run_delivery_policy",
    "normalize_frontend_run_delivery_policy",
    "normalize_tui_run_delivery_policy",
    "normalize_run_delivery_route",
    "owner_mirror_for_admission",
    "persisted_run_origin_is_telegram_ingress",
    "persisted_run_record",
    "project_run_delivery_route",
    "route_destination",
    "telegram_delivery_for_admission",
    "tui_request_metadata",
    "tui_run_delivery_policy",
]
