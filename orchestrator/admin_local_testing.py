from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from uuid import uuid4

from orchestrator.chat_projection_transport import try_dispatch_chat_projection_transport
from orchestrator.voice_confirmation_transport import (
    try_dispatch_voice_confirmation_transport,
)
from orchestrator.command_interaction_transport import (
    try_dispatch_command_interaction_transport,
)
from orchestrator.command_registry import runtime_command_map
from orchestrator.frontend_compatibility import (
    ConnectorLocalCommand,
    normalize_compatibility_command,
)
from orchestrator.runtime_command_binding import COMMAND_BINDINGS
from orchestrator import (
    runtime_menu_views,
    slash_command_audit,
    ui_language,
    workbench_telegram_state,
)
from orchestrator.slash_command_audit import (
    SlashCommandAuditSession,
    default_audit_path,
    is_supported_slash_command,
    looks_like_slash_command,
    parse_slash_command_text,
    resolve_handler_kind,
)
from orchestrator.steer_command_contract import (
    SteerCommandContractError,
    admit_session_steer,
    normalize_steer_arguments,
)
from orchestrator.sys_command_contract import normalize_sys_arguments
from orchestrator.sys_command_contract import SysCommandContractError


def _json_safe(value: Any):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return repr(value)


@dataclass
class _CaptureStore:
    messages: list[dict[str, Any]]
    active: bool = True

    async def capture_reply(self, text: str, **kwargs):
        self.messages.append(
            {
                "channel": "reply",
                "chat_id": None,
                "text": text,
                "meta": _json_safe(kwargs or {}),
            }
        )
        return SimpleNamespace(ok=True)

    async def capture_send(self, chat_id: int, text: str, **kwargs):
        self.messages.append(
            {
                "channel": "send",
                "chat_id": chat_id,
                "text": text,
                "meta": _json_safe(kwargs or {}),
            }
        )
        return SimpleNamespace(ok=True)


_LOCAL_OUTPUT_CAPTURE: ContextVar[Any] = ContextVar("local_command_output", default=None)


class _PublishingCapture:
    """Capture is a rendition of PAO Messages, never an alternate history."""

    def __init__(self, runtime, store, update):
        self.runtime, self.store, self.update = runtime, store, update
        self.active = True
        self.index = 0
        # The Session this command's own rendition was published on.  Late
        # notices follow this binding instead of re-resolving the route, which
        # would follow a shared primary conversation that moved in the meantime.
        self.session_binding: dict[str, Any] | None = None

    async def capture_reply(self, text, **kwargs):
        return await self.capture_send(self.update.effective_chat.id, text, **kwargs)

    async def capture_send(self, chat_id, text, **kwargs):
        from orchestrator import runtime_delivery, runtime_session
        from orchestrator.frontend_connector_registry import canonical_connector_id, endpoint_id_for

        if not self.active:
            raise RuntimeError("local command output capture has ended")
        if str(chat_id) != str(self.update.effective_chat.id):
            raise ValueError("local command cannot redirect its presentation")
        sent = await self.store.capture_send(chat_id, text, **kwargs)
        if getattr(self.update, "_hashi_ephemeral_command_ui", False):
            return sent
        parse_mode = str(kwargs.get("parse_mode") or "").casefold()
        content_format = ("telegram-html" if parse_mode == "html" else
                          "markdown" if parse_mode.startswith("markdown") else "plain-text")
        context = getattr(sent, "_hashi_message_context", None)
        if not isinstance(context, Mapping):
            context = runtime_delivery.telegram_presentation_context(
                text=text, content_format=content_format, presentation_channel="command",
                reply_markup=kwargs.get("reply_markup"),
            )
        self.index += 1
        publication = runtime_session.publish_frontend_message_for_update(
            self.runtime, self.update, role="assistant", text=text,
            source="frontend.command", publication_id=f"{self.update.update_id}:output:{self.index}",
            content_format=content_format, message_context=context,
        )
        # The receipt carries the generation this rendition was actually written
        # to.  A delayed notice keeps that publication boundary; otherwise a
        # /fresh that only advances the shared session would let an old notice
        # into the new context.
        published_generation = publication.get("context_generation")
        if published_generation is None:
            published_generation = getattr(
                self.update, "_hashi_session_context_generation", None
            )
        self.session_binding = {
            "session_id": publication["session_id"],
            "owner_id": publication["owner_id"],
            "surface": publication["surface"],
            "channel_key": publication["channel_key"],
            "context_generation": (
                int(published_generation) if published_generation is not None else None
            ),
        }
        bind = getattr(sent, "_hashi_bind_presentation_message", None)
        if callable(bind):
            bind(publication)
        connector = canonical_connector_id(publication["surface"], surface=publication["surface"],
                                           ingress_transport=publication["surface"])
        endpoint = endpoint_id_for(connector, ingress_transport=publication["surface"],
                                   channel_key=publication["channel_key"])
        store = runtime_session.ensure_store(self.runtime)
        claims = store.claim_delivery_outbox(
            session_id=publication["session_id"], owner_id=publication["owner_id"],
            worker_id="local-command:" + self.update.update_id,
            event_id=publication["delivery_event_id"], connector_id=connector,
            endpoint_id=endpoint, limit=1,
        )
        for claim in claims:
            # Only this local rendition is accepted. Configured mirrors retain
            # their own outbox tasks; a synchronous HTTP result is not their proof.
            store.record_frontend_delivery_receipt(
                session_id=publication["session_id"], owner_id=publication["owner_id"],
                receipt={"type": "hashi.delivery-receipt", "version": 1,
                         "event_id": publication["delivery_event_id"], "endpoint_id": endpoint,
                         "status": "accepted", "proof": None},
            )
            store.complete_delivery_outbox(outbox_id=claim["outbox_id"],
                                          lease_token=claim["lease_token"], status="completed")
        return sent

    async def publish_late_notice(
        self,
        text: str,
        *,
        publication_id: str,
        content_format: str = "plain-text",
        message_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Publish a notice after the command returned, on the command's own route.

        The synchronous rendition is already over, so the closed capture store is
        never touched and the Session publication is the only source of truth.
        The target Session is the one this command's own output was published on,
        including the context generation it was written to; a shared primary
        conversation that moved, or a ``/fresh`` that only advanced the same
        Session, must not receive the notice.
        """

        from orchestrator import runtime_delivery, runtime_session

        context = message_context
        if not isinstance(context, Mapping):
            context = runtime_delivery.telegram_presentation_context(
                text=text,
                content_format=content_format,
                presentation_channel="command",
                reply_markup=None,
            )
        return runtime_session.publish_frontend_message_for_update(
            self.runtime,
            self.update,
            role="assistant",
            text=text,
            source="frontend.command",
            publication_id=publication_id,
            content_format=content_format,
            message_context=context,
            session_binding=self.session_binding,
        )


def local_command_capture(runtime):
    capture = _LOCAL_OUTPUT_CAPTURE.get()
    return (capture[1] if capture is not None and capture[0] is runtime
            and capture[1].active else None)


@contextmanager
def _capture_local_output(runtime, store):
    token = _LOCAL_OUTPUT_CAPTURE.set((runtime, store))
    try:
        yield
    finally:
        store.active = False
        _LOCAL_OUTPUT_CAPTURE.reset(token)


def local_command_late_capture(runtime, update):
    """Return this update's local-command capture once the synchronous window ended.

    A finished command must never write into the closed rendition; a late notice
    belongs to the Session the command was published on.
    """

    capture = getattr(update, "_hashi_local_command_capture", None)
    if not isinstance(capture, _PublishingCapture) or capture.runtime is not runtime:
        return None
    return None if capture.active else capture


async def capture_local_command_output(runtime, chat_id, text, **kwargs) -> bool:
    capture = _LOCAL_OUTPUT_CAPTURE.get()
    if capture is None or capture[0] is not runtime or not capture[1].active:
        return False
    await capture[1].capture_send(chat_id, text, **kwargs)
    return True


class _FakeMessage:
    def __init__(self, store: _CaptureStore, text: str):
        self._store = store
        self.text = text

    async def reply_text(self, text: str, **kwargs):
        return await self._store.capture_reply(text, **kwargs)


class _FakeUpdate:
    def __init__(
        self,
        user_id: int,
        chat_id: int | str,
        store: _CaptureStore,
        text: str,
        *,
        session_metadata: Mapping[str, Any] | None = None,
    ):
        self.effective_user = SimpleNamespace(id=user_id)
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.message = _FakeMessage(store, text)
        metadata = dict(session_metadata or {})
        trusted_owner = str(metadata.get("_hashi_owner_id") or "").strip() or None
        session_owner = trusted_owner or (
            str(metadata.get("owner_id") or "").strip() or None
        )
        self._hashi_session_surface = metadata.get("session_surface")
        self._hashi_session_channel_key = metadata.get("session_channel_key")
        self._hashi_owner_id = trusted_owner
        self._hashi_session_owner_id = session_owner
        self._hashi_session_id = metadata.get("session_id")
        self._hashi_session_context_generation = metadata.get(
            "context_generation"
        )
        self._hashi_ui_locale = metadata.get("ui_locale")
        # Set only by the Backend API after strict owner/Agent authentication.
        self._hashi_forget_authenticated = metadata.get("_hashi_forget_authenticated") is True
        self._hashi_ephemeral_command_ui = metadata.get("_hashi_ephemeral_command_ui") is True
        raw_media = metadata.get("_hashi_command_media")
        self._hashi_command_media = (
            [dict(item) for item in raw_media if isinstance(item, Mapping)]
            if isinstance(raw_media, (list, tuple))
            else []
        )
        # A frontend command that already owns an Idempotency-Key hands it to
        # the request the command queues, so a retry resolves to that Run.
        self._hashi_command_idempotency_key = (
            str(metadata.get("_hashi_command_idempotency_key") or "").strip() or None
        )
        # Local command projections have no Telegram update number.  Preserve
        # the typed frontend invocation identity so each command response gets
        # its own stable Session presentation idempotency key.
        self.update_id = metadata.get("frontend_invocation_id") or "local_" + uuid4().hex
        self._hashi_capture = store


    def _hashi_bind_session_projection(self, *, session_id: str, context_generation: int) -> None:
        """Follow a deliberate PAO binding; the original invocation stays immutable."""
        self._hashi_session_id = session_id
        self._hashi_session_context_generation = context_generation
        # Publish the same fact to the response so a frontend that pins an
        # explicit Session can follow the switch instead of asking again about
        # the Session the user has just left.
        record = getattr(self._hashi_capture, "record_session_binding", None)
        if callable(record):
            record(session_id=session_id, context_generation=context_generation)


def _trusted_command_session_metadata(
    session_metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Project an authenticated command owner onto the Session owner field."""

    metadata = dict(session_metadata or {})
    trusted_owner = str(metadata.get("_hashi_owner_id") or "").strip()
    if trusted_owner:
        metadata["_hashi_owner_id"] = trusted_owner
        metadata["owner_id"] = trusted_owner
    return metadata


def _proxied_command_admission_guard(runtime, session_metadata):
    """Rebuild the caller's Session admission re-check on the Worker.

    A Function Worker owns the command lock, so the generation and
    Idempotency-Key facts the Session API judged before the RPC travel in the
    Session metadata and are judged again here, under that lock.
    """

    metadata = session_metadata or {}
    if (
        "_hashi_expected_context_generation" not in metadata
        and "_hashi_command_idempotency_key" not in metadata
    ):
        return None
    session_id = str(metadata.get("session_id") or "").strip()
    if not session_id:
        return None
    owner_id = str(
        metadata.get("owner_id") or metadata.get("_hashi_owner_id") or ""
    ).strip()
    expected_generation = metadata.get("_hashi_expected_context_generation")
    idempotency_key = str(metadata.get("_hashi_command_idempotency_key") or "")

    def guard() -> dict[str, Any] | None:
        from orchestrator import runtime_session

        return admit_session_steer(
            runtime_session.ensure_store(runtime),
            session_id=session_id,
            owner_id=owner_id,
            expected_context_generation=expected_generation,
            idempotency_key=idempotency_key,
        )

    return guard


def _local_command_session_metadata(
    *,
    source_channel: str,
    chat_id: int | str | None,
    session_metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    metadata = _trusted_command_session_metadata(session_metadata)
    normalized = str(source_channel or "").strip().lower()
    if not metadata.get("session_surface"):
        if "whatsapp" in normalized:
            metadata["session_surface"] = "whatsapp"
        elif normalized.startswith(("api", "workbench", "browser")):
            metadata["session_surface"] = "workbench"
        else:
            metadata["session_surface"] = "telegram"
    if not metadata.get("session_channel_key"):
        surface = str(metadata["session_surface"])
        metadata["session_channel_key"] = (
            str(chat_id)
            if chat_id is not None and surface in {"telegram", "whatsapp"}
            else "default"
        )
    return metadata


def _split_command(command_line: str) -> tuple[str, list[str]]:
    raw = (command_line or "").lstrip()
    if not raw:
        return "", []
    if not raw.startswith("/"):
        raw = "/" + raw
    return parse_slash_command_text(raw)


def _format_slash_command_line(command_name: str, args: list[str]) -> str:
    line = f"/{command_name}"
    if args:
        if str(command_name).casefold() == "sys":
            canonical = normalize_sys_arguments(args)
            line += " " + " ".join(canonical)
        elif str(command_name).casefold() == "steer":
            canonical = normalize_steer_arguments(args)
            if canonical:
                line += " " + canonical[0]
        else:
            import shlex

            line += " " + " ".join(shlex.quote(arg) for arg in args)
    return line


def supported_commands(runtime) -> list[str]:
    if getattr(runtime, "is_function_worker_proxy", False):
        provider = getattr(runtime, "supported_commands", None)
        if callable(provider):
            return sorted(set(str(item) for item in provider()))
    supported = []
    for binding in COMMAND_BINDINGS:
        if hasattr(runtime, f"cmd_{binding.name}") or hasattr(
            runtime, binding.method_name
        ):
            supported.append(binding.name)
    supported.extend(runtime_command_map().keys())
    return sorted(set(supported))


def allowed_commands(runtime) -> list[str] | None:
    """Commands this Agent may actually run, not just the ones it registered.

    ``supported_commands`` answers "is a handler bound?", which is what callers
    building the command menu or the admission matrix need.  A panel, though,
    needs "would the backend accept this right now?", and that also depends on
    the Agent's own command policy (enterprise governance, ``limited_policy``).

    Returns ``None`` when this runtime has no policy to evaluate, so a caller
    can tell "nothing to say" apart from "everything is refused".
    """

    policy = getattr(runtime, "_is_command_allowed", None)
    if not callable(policy):
        return None
    allowed: list[str] = []
    for name in supported_commands(runtime):
        try:
            if policy(name):
                allowed.append(name)
        except Exception:  # pragma: no cover - a broken policy must not lie
            continue
    return allowed


def _runtime_audit_path(runtime) -> Path | None:
    """Resolve the one truthful audit location for this runtime.

    A runtime with a real workspace audits there.  Otherwise the Agent's own
    workspace under ``bridge_home`` is used, but only when both a bridge home
    and a real Agent identity exist: a partial test double must not create
    ``workspaces/unknown/slash_command_audit.jsonl`` next to the checkout.
    """

    workspace_dir = getattr(runtime, "workspace_dir", None)
    if workspace_dir is None:
        config = getattr(runtime, "config", None)
        workspace_dir = getattr(config, "workspace_dir", None)
    if workspace_dir is not None:
        return default_audit_path(Path(workspace_dir))
    bridge_home = getattr(getattr(runtime, "global_config", None), "bridge_home", None)
    agent_name = str(getattr(runtime, "name", "") or "").strip()
    if not bridge_home or not agent_name or agent_name.casefold() == "unknown":
        return None
    return Path(bridge_home) / "workspaces" / agent_name / "slash_command_audit.jsonl"


def _runtime_agent_name(runtime) -> str:
    return str(getattr(runtime, "name", None) or getattr(getattr(runtime, "config", None), "name", "unknown"))


INLINE_TOKEN_ERROR_CODE = "inline_token_rejected"
INLINE_TOKEN_ERROR_MESSAGE = (
    "Inline token values are not accepted; run /remote token set and reply to the prompt."
)


def _inline_token_attempt(command_name: str, args: list[str] | None) -> bool:
    from orchestrator.commands.remote import inline_token_attempt

    return inline_token_attempt(command_name, args)


def _redact_inline_token_args(command_name: str, args: list[str] | None) -> list[str]:
    from orchestrator.commands.remote import redact_inline_token_args

    return redact_inline_token_args(command_name, args)


def _reject_inline_token_command(
    runtime,
    command_name: str,
    args: list[str],
    *,
    chat_id: int | str | None,
    source_channel: str,
) -> dict[str, Any]:
    """Refuse an inline token before audit, invocation or session projection."""
    audit_args = _redact_inline_token_args(command_name, args)
    actor_id = getattr(getattr(runtime, "global_config", None), "authorized_id", None)
    session = SlashCommandAuditSession(
        audit_path=_runtime_audit_path(runtime),
        agent=_runtime_agent_name(runtime),
        command_name=command_name or "(empty)",
        args=audit_args,
        source_channel=source_channel,
        handler_kind=resolve_handler_kind(runtime, command_name) if command_name else "unknown",
        actor_id=actor_id,
        chat_id=chat_id if chat_id is not None else actor_id,
    )
    try:
        session.block(INLINE_TOKEN_ERROR_CODE)
        return {
            "ok": False,
            "command": command_name,
            "args": audit_args,
            "error": INLINE_TOKEN_ERROR_MESSAGE,
            "error_code": INLINE_TOKEN_ERROR_CODE,
            "request_outcome": "rejected",
        }
    finally:
        session.finish()


async def try_execute_slash_command_text(
    runtime,
    text: str,
    *,
    source_channel: str = "api_chat",
    chat_id: int | str | None = None,
    session_metadata: Mapping[str, Any] | None = None,
    admission_guard: Any | None = None,
) -> dict[str, Any] | None:
    from orchestrator.agent_presence_controls import try_dispatch as dispatch_ap_controls
    controls = await dispatch_ap_controls(runtime, text, source_channel=source_channel)
    if controls is not None:
        return controls
    voice_confirmation = await try_dispatch_voice_confirmation_transport(
        runtime, text, source_channel=source_channel,
    )
    if voice_confirmation is not None:
        return voice_confirmation
    projection = await try_dispatch_chat_projection_transport(
        runtime, text, source_channel=source_channel,
    )
    if projection is not None:
        return projection
    interaction = await try_dispatch_command_interaction_transport(
        runtime,
        text,
        source_channel=source_channel,
        session_metadata=session_metadata,
    )
    if interaction is not None:
        return interaction
    if not looks_like_slash_command(text):
        return None
    command_name, args = parse_slash_command_text(text)
    if _inline_token_attempt(command_name, args):
        return _reject_inline_token_command(
            runtime,
            command_name,
            args,
            chat_id=chat_id,
            source_channel=source_channel,
        )
    if getattr(runtime, "is_function_worker_proxy", False):
        return await runtime.execute_slash_command(
            text,
            source_channel=source_channel,
            chat_id=chat_id,
            session_metadata=session_metadata,
        )
    if command_name in {"telegram", "whatsapp"}:
        return await _execute_connector_mirror_command(
            runtime,
            command_name,
            args,
            chat_id=chat_id,
            source_channel=source_channel,
            session_metadata=session_metadata,
        )
    if not is_supported_slash_command(runtime, command_name):
        return None

    is_allowed = getattr(runtime, "_is_command_allowed", None)
    if callable(is_allowed) and not is_allowed(command_name):
        local_chat_id = chat_id or runtime.global_config.authorized_id
        actor_id = getattr(runtime.global_config, "authorized_id", None)
        audit_args = _redact_inline_token_args(command_name, args)
        session = SlashCommandAuditSession(
            audit_path=_runtime_audit_path(runtime),
            agent=_runtime_agent_name(runtime),
            command_name=command_name,
            args=audit_args,
            source_channel=source_channel,
            handler_kind=resolve_handler_kind(runtime, command_name),
            actor_id=actor_id,
            chat_id=local_chat_id,
        )
        try:
            session.block("command_disabled")
            return {
                "ok": False,
                "command": command_name,
                "args": audit_args,
                "error": f"/{command_name} is disabled for this agent.",
            }
        finally:
            session.finish()

    return await execute_local_command(
        runtime,
        text,
        chat_id=chat_id,
        source_channel=source_channel,
        session_metadata=session_metadata,
        admission_guard=admission_guard,
    )


async def _execute_connector_mirror_command(
    runtime,
    connector_id: str,
    args: list[str],
    *,
    chat_id: int | str | None = None,
    source_channel: str = "api_chat",
    session_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Handle an owner-scoped mirror switch from any authenticated surface."""

    from orchestrator import runtime_session
    from orchestrator.connector_delivery_preferences import (
        get_connector_preference, load_preferences, set_connector_preference,
    )

    session_metadata = _trusted_command_session_metadata(session_metadata)
    bridge_home = getattr(
        getattr(runtime, "global_config", None), "bridge_home", None
    )
    local_chat_id = chat_id or getattr(
        getattr(runtime, "global_config", None), "authorized_id", None
    )
    session = SlashCommandAuditSession(
        audit_path=_runtime_audit_path(runtime),
        agent=_runtime_agent_name(runtime),
        command_name=connector_id,
        args=list(args or []),
        source_channel=source_channel,
        handler_kind=resolve_handler_kind(runtime, connector_id),
        actor_id=getattr(
            getattr(runtime, "global_config", None), "authorized_id", None
        ),
        chat_id=local_chat_id,
    )
    base_result = {"command": connector_id, "args": list(args or [])}
    try:
        is_allowed = getattr(runtime, "_is_command_allowed", None)
        if callable(is_allowed) and not is_allowed(connector_id):
            session.block("command_disabled")
            return {
                **base_result,
                "ok": False,
                "error": f"/{connector_id} is disabled for this agent.",
            }
        if bridge_home is None:
            session.fail("connector delivery state unavailable")
            return {
                **base_result,
                "ok": False,
                "error": "Connector delivery state is unavailable on this instance.",
            }
        metadata = (
            dict(session_metadata) if isinstance(session_metadata, Mapping) else {}
        )
        owner_id = runtime_session.owner_id(runtime, str(metadata.get("owner_id") or "").strip() or None)

        async def _mirror_card_text(mirror: bool) -> str:
            summary = None
            if connector_id == "telegram":
                from orchestrator.telegram_status_presentation import read_summary
                summary = await read_summary(runtime, owner_id)
            with ui_language.language_scope(runtime, actor_id=owner_id):
                if connector_id == "telegram":
                    return runtime_menu_views.telegram_menu_text(enabled=mirror, summary=summary)
                return runtime_menu_views.whatsapp_menu_text(enabled=mirror)

        try:
            requested = workbench_telegram_state.parse_mirror_arg(args)
        except ValueError as exc:
            session.fail(exc)
            return {
                **base_result,
                "ok": False,
                "error": f"Usage: /{connector_id} on|off",
                "usage": f"/{connector_id} on|off",
            }
        if requested is None:
            snapshot = load_preferences(bridge_home)
            mirror = get_connector_preference(
                bridge_home, owner_id, connector_id, "mirror",
                default=connector_id == "telegram",
            )
            return {
                **base_result,
                "ok": True,
                "mirror_enabled": mirror,
                f"{connector_id}_mirror": mirror,
                "owner_id": owner_id,
                "revision": int(snapshot.get("revision") or 0),
                "messages": [
                    {
                        "channel": "reply",
                        "text": await _mirror_card_text(mirror),
                    }
                ],
            }
        try:
            snapshot = set_connector_preference(
                bridge_home, owner_id, connector_id, "mirror", bool(requested)
            )
        except (OSError, ValueError) as exc:
            session.fail(exc)
            return {
                **base_result,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        mirror = bool(snapshot["owners"][owner_id]["connectors"][connector_id]["mirror"])
        return {
            **base_result,
            "ok": True,
            "mirror_enabled": mirror,
            f"{connector_id}_mirror": mirror,
            "owner_id": owner_id,
            "revision": int(snapshot.get("revision") or 0),
            "messages": [
                {
                    "channel": "reply",
                    "text": await _mirror_card_text(mirror),
                }
            ],
        }
    finally:
        session.finish()


async def execute_local_command(
    runtime,
    command_line: str,
    chat_id: int | str | None = None,
    source_channel: str = "workbench_api",
    session_metadata: Mapping[str, Any] | None = None,
    *,
    capture_store: Any | None = None,
    admission_guard: Any | None = None,
) -> dict[str, Any]:
    session_metadata = _trusted_command_session_metadata(session_metadata)
    command_name, args = _split_command(command_line)
    if _inline_token_attempt(command_name, args):
        return _reject_inline_token_command(
            runtime,
            command_name,
            args,
            chat_id=chat_id,
            source_channel=source_channel,
        )
    if getattr(runtime, "is_function_worker_proxy", False):
        result = await runtime.execute_slash_command(
            command_line,
            source_channel=source_channel,
            chat_id=chat_id,
            session_metadata=session_metadata,
        )
        if result is not None:
            return result
        command_name, _args = _split_command(command_line)
        return {
            "ok": False,
            "error": f"unknown command: {command_name or '(empty)'}",
            "supported_commands": supported_commands(runtime),
        }
    voice_confirmation = await try_dispatch_voice_confirmation_transport(
        runtime, command_line, source_channel=source_channel,
    )
    if voice_confirmation is not None:
        return voice_confirmation
    projection = await try_dispatch_chat_projection_transport(
        runtime, command_line, source_channel=source_channel,
    )
    if projection is not None:
        return projection
    command_name, args = _split_command(command_line)
    from orchestrator.telegram_actor_scope import refresh_primary_user

    try:
        # The shared command bridge has already bound and checked the actor
        # before supplying its private capture. Re-resolving that identity
        # through Telegram policy would mutate the FC permission projection.
        # Native Worker entry still refreshes current policy and fails closed.
        actor_id = (
            getattr(runtime.global_config, "authorized_id", None)
            if capture_store is not None
            else refresh_primary_user(runtime)
        )
    except (OSError, ValueError, TypeError, LookupError):
        return {"ok": False, "error_code": "command_menu_forbidden",
                "error": "Current command authorization is unavailable."}
    local_chat_id = chat_id if chat_id is not None else actor_id
    session = SlashCommandAuditSession(
        audit_path=_runtime_audit_path(runtime),
        agent=_runtime_agent_name(runtime),
        command_name=command_name or "(empty)",
        args=args,
        source_channel=source_channel,
        handler_kind=resolve_handler_kind(runtime, command_name) if command_name else "unknown",
        actor_id=actor_id,
        chat_id=local_chat_id,
    )
    try:
        if not command_name:
            session.fail("empty command")
            return {"ok": False, "error": "empty command"}
        try:
            frontend_boundary = normalize_compatibility_command(
                command_line,
                source_channel=source_channel,
                session_metadata=session_metadata,
            )
        except ConnectorLocalCommand as exc:
            session.block("connector_local_command")
            return {
                "ok": False,
                "command": command_name,
                "args": args,
                "error_code": "connector_local_command",
                "error": str(exc),
            }
        except (SysCommandContractError, SteerCommandContractError) as exc:
            session.block(exc.error_code)
            return {
                "ok": False,
                "command": command_name,
                "args": args,
                "error_code": exc.error_code,
                "error": exc.error_code,
                "error_message": exc.error_message,
                "request_outcome": "rejected",
            }
        except ValueError as exc:
            session.block("frontend_adapter_rejected")
            return {
                "ok": False,
                "command": command_name,
                "args": args,
                "error_code": "frontend_adapter_rejected",
                "error": str(exc),
            }
        binding = next(
            (item for item in COMMAND_BINDINGS if item.name == command_name),
            None,
        )
        conventional_method_name = f"cmd_{command_name}"
        method_name = (
            conventional_method_name
            if hasattr(runtime, conventional_method_name)
            else binding.method_name
            if binding
            else conventional_method_name
        )
        method = getattr(runtime, method_name, None)
        registry_command = None
        if method is None:
            registry_command = runtime_command_map().get(command_name)
            if registry_command is None:
                session.fail(f"unknown command: {command_name}")
                return {
                    "ok": False,
                    "error": f"unknown command: {command_name}",
                    "supported_commands": supported_commands(runtime),
                }
            session.handler_kind = "registry"
        else:
            session.handler_kind = "native"

        store = capture_store if capture_store is not None else _CaptureStore(messages=[])
        local_session_metadata = _local_command_session_metadata(
            source_channel=source_channel,
            chat_id=chat_id,
            session_metadata=session_metadata,
        )
        if not (session_metadata or {}).get("session_surface"):
            connector = frontend_boundary["connector_id"]
            local_session_metadata["session_surface"] = {
                "backend_api": "workbench", "session_api": "workbench",
            }.get(connector, connector)
        update = _FakeUpdate(
            runtime.global_config.authorized_id,
            local_chat_id,
            store,
            command_line,
            session_metadata=local_session_metadata,
        )
        publishing_capture = _PublishingCapture(runtime, store, update)
        update.message._store = publishing_capture
        # Keep the closed capture reachable so a background notice can be
        # published on this command's Session instead of the dead rendition.
        update._hashi_local_command_capture = publishing_capture
        context = SimpleNamespace(
            args=args,
            source_channel=source_channel,
            frontend_operation=frontend_boundary["operation"],
            frontend_connector_id=frontend_boundary["connector_id"],
            reply_reference=local_session_metadata.get("reply_reference"),
            _hashi_question_stop_id=local_session_metadata.get("_hashi_question_stop_id"),
            _hashi_reboot_operation_id=local_session_metadata.get(
                "_hashi_reboot_operation_id"
            ),
            steer_media=list(getattr(update, "_hashi_command_media", []) or []),
        )

        lock = getattr(runtime, "_local_admin_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            setattr(runtime, "_local_admin_lock", lock)
        if admission_guard is None:
            # A proxied command carries its admission facts in the Session
            # metadata; this process owns the command lock, so it judges them
            # again here, exactly as the caller judged them before the RPC.
            admission_guard = _proxied_command_admission_guard(
                runtime, local_session_metadata
            )

        async with lock:
            if admission_guard is not None:
                # The caller checked admission before this command owned the
                # lock.  A concurrent retry or a generation switch may have
                # won while the request waited, so the check runs again here,
                # before the handler can interrupt or queue anything.
                try:
                    admitted = admission_guard()
                except Exception as error:
                    session.fail(error)
                    raise
                if admitted is not None:
                    return {
                        "ok": True,
                        "command": command_name,
                        "args": args,
                        "messages": store.messages,
                        "result": _json_safe(admitted),
                    }
            original_send_text = getattr(runtime, "_send_text", None)
            if original_send_text is not None:
                runtime._send_text = publishing_capture.capture_send
            try:
                with (
                    _capture_local_output(runtime, publishing_capture),
                    ui_language.language_scope(
                        runtime,
                        update,
                        locale=str(local_session_metadata.get("ui_locale") or "") or None,
                    ),
                    slash_command_audit.bind_slash_command_audit_session(session),
                ):
                    if registry_command is not None:
                        handler_result = await registry_command.callback(
                            runtime, update, context
                        )
                    else:
                        handler_result = await method(update, context)
            except Exception as e:
                session.fail(e)
                return {
                    "ok": False,
                    "command": command_name,
                    "args": args,
                    "messages": store.messages,
                    "error": (str(getattr(e, "error_code")) if getattr(e, "error_code", None)
                              else f"{type(e).__name__}: {e}"),
                    "error_code": getattr(e, "error_code", "command_execution_failed"),
                    "request_outcome": getattr(e, "request_outcome", "unknown"),
                }
            finally:
                if original_send_text is not None:
                    runtime._send_text = original_send_text

        if isinstance(handler_result, Mapping) and handler_result.get("ok") is False:
            error_code = str(
                handler_result.get("error_code")
                or handler_result.get("error")
                or "command_execution_failed"
            )
            error_message = str(
                handler_result.get("error_message")
                or handler_result.get("message")
                or ""
            ).strip()
            session.fail(error_code)
            return {
                "ok": False,
                "command": command_name,
                "args": args,
                "messages": store.messages,
                "error_code": error_code,
                "error": error_code,
                **({"error_message": error_message} if error_message else {}),
                "request_outcome": handler_result.get(
                    "request_outcome", "rejected"
                ),
                "result": _json_safe(handler_result),
            }

        response = {
            "ok": True,
            "command": command_name,
            "args": args,
            "messages": store.messages,
            **({"derived_request_id": context.derived_request_id, "request_outcome": "accepted"}
               if getattr(context, "derived_request_id", None) else {}),
        }
        if handler_result is not None:
            response["result"] = _json_safe(handler_result)
        return response
    finally:
        session.finish()
# HASHI-Fingerprint: hfp_ef29a3034853467cbfe8eebf89056efc
