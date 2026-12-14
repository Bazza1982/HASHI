"""Worker-owned command-menu transport over the existing runtime.slash RPC.

The shared Backend API and Supervisor deliberately remain unaware of this
envelope.  A Workbench server serializes its already allowlisted request into a
reserved command string; the current Agent Worker validates it again, derives
identity and Session state locally, and dispatches the disposable projection.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import Mapping
from typing import Any

from orchestrator.command_interactions import InteractionError, validate_operation
from orchestrator.sys_command_contract import MAX_SYS_COMMAND_CHARS
from orchestrator import command_interaction_bridge, runtime_session

logger = logging.getLogger("HASHI.CommandInteractions")

TRANSPORT_PREFIX = "__hashi_command_ui_v1__:"
# URL-safe base64 expands UTF-8 JSON. Four bytes per prompt character covers
# the worst-case Unicode body before the 4/3 encoding expansion.
MAX_TRANSPORT_LENGTH = (MAX_SYS_COMMAND_CHARS * 6) + 4096
_FIELDS = frozenset(
    {
        "version",
        "op",
        "client_id",
        "request_id",
        "ui_locale",
        "connection_binding",
        "command",
        "menu_id",
        "revision",
        "button_id",
        "input_text",
        "session_id",
        "context_generation",
        "reply_reference",
        "ephemeral",
    }
)


def _decode_transport(text: str) -> dict[str, Any]:
    encoded = text[len(TRANSPORT_PREFIX) :]
    if not encoded or len(text) > MAX_TRANSPORT_LENGTH:
        raise InteractionError("command_menu_request_invalid", 400)
    try:
        padding = "=" * (-len(encoded) % 4)
        raw = base64.b64decode(
            (encoded + padding).encode("ascii"), altchars=b"-_", validate=True
        )
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
        raise InteractionError("command_menu_request_invalid", 400) from None
    if not isinstance(value, Mapping) or set(value) - _FIELDS:
        raise InteractionError("command_menu_request_invalid", 400)
    payload = dict(value)
    validate_operation(payload)
    if "session_id" in payload or "context_generation" in payload:
        if (not isinstance(payload.get("session_id"), str) or not payload["session_id"]
                or len(payload["session_id"]) > 128
                or type(payload.get("context_generation")) is not int
                or payload["context_generation"] < 1):
            raise InteractionError("command_menu_binding_missing", 400)
    connection = payload.get("connection_binding")
    if not isinstance(connection, str) or not 16 <= len(connection) <= 256:
        raise InteractionError("command_menu_binding_missing", 400)
    return payload


def is_forget_interaction(text: str) -> bool:
    """Identify a validated encoded forget command without trusting its contents."""
    if not isinstance(text, str) or not text.startswith(TRANSPORT_PREFIX):
        return False
    try:
        payload = _decode_transport(text)
    except InteractionError:
        return False
    return payload.get("op") == "open" and bool(
        re.match(r"^/?forget(?:@[A-Za-z0-9_]+)?(?:\s|$)",
                 str(payload.get("command") or "").strip(), re.IGNORECASE)
    )


async def try_dispatch_command_interaction_transport(
    runtime: Any,
    text: str,
    *,
    source_channel: str,
    session_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return ``None`` for ordinary text and a terminal result for this wire."""
    if not isinstance(text, str) or not text.startswith(TRANSPORT_PREFIX):
        return None
    try:
        if str(source_channel or "").strip().lower() != "workbench_api":
            raise InteractionError("command_menu_forbidden", 403)
        payload = _decode_transport(text)
        config = runtime.global_config
        if str(getattr(config, "deployment_profile", "personal") or "personal") != "personal":
            raise InteractionError("command_menu_governed_not_supported", 501)
        # A primary user can be configured after this Worker starts. Resolve
        # the current PAO-owned identity before the bridge and native handlers
        # consult this runtime's compatibility projection. Never retain stale
        # authorization when the persisted policy cannot be read.
        from orchestrator.telegram_actor_scope import refresh_primary_user

        try:
            actor = refresh_primary_user(runtime)
        except (OSError, ValueError, TypeError, LookupError):
            raise InteractionError("command_menu_forbidden", 403) from None
        checker = getattr(runtime, "_is_authorized_user", None)
        # No primary user configured: the placeholder actor (0) is not an
        # identity, so the owner/scoped assertion does not apply here either;
        # command_interaction_bridge applies the same rule downstream.
        # Instances that do configure an owner keep the strict check.
        owner_configured = bool(getattr(config, "authorized_id", None))
        if type(actor) is not int or (
            owner_configured and callable(checker) and not checker(actor)
        ):
            raise InteractionError("command_menu_forbidden", 403)
        metadata: dict[str, Any] = {
            "actor_id": actor,
            "instance_id": str(getattr(config, "instance_id", "") or ""),
            "session_surface": "workbench",
            "session_channel_key": "default",
            "connection_binding": payload.pop("connection_binding"),
        }
        if "reply_reference" in payload:
            # Quote data cannot select or authorize the invocation's Session.
            metadata["reply_reference"] = payload["reply_reference"]
        if payload["op"] != "catalogue":
            try:
                selected = payload.pop("session_id", None)
                expected_generation = payload.pop("context_generation", None)
                session = runtime_session.current_session(
                    runtime,
                    surface="workbench",
                    channel_key="default",
                    **({"explicit_session_id": selected} if selected else {}),
                )
                if expected_generation is not None and int(session["context_generation"]) != expected_generation:
                    raise InteractionError("command_menu_session_changed", 409)
                metadata.update(
                    owner_id=runtime_session.owner_id(runtime),
                    session_id=str(session["session_id"]),
                    context_generation=int(session["context_generation"]),
                    _durable_command_invocation=True,
                    connector_id="workbench",
                    ingress_transport="workbench-command-ui",
                )
                # A panel that declared itself is judged here, before dispatch,
                # on the decoded command and this Session's own Agent.  The
                # declaration arrives out of band (session metadata), never
                # encoded in the client payload, so a browser cannot assert a
                # wider panel than the channel admitted it for.
                declared_panel = str(
                    (session_metadata or {}).get("_hashi_panel_scope") or ""
                ).strip().casefold()
                if declared_panel:
                    from orchestrator.command_scopes import check_panel_scope_line

                    violation = check_panel_scope_line(
                        str(payload.get("command") or ""),
                        declared_panel,
                        str(getattr(runtime, "name", "") or "").strip() or None,
                    )
                    if violation is not None:
                        raise InteractionError(violation, 400)
                # Only the Backend API may grant this owner-scoped capability.
                # Encoded client fields cannot assert it.
                if (is_forget_interaction(text)
                        and isinstance(session_metadata, Mapping)
                        and session_metadata.get("_hashi_forget_authenticated") is True
                        and str(session_metadata.get("_hashi_owner_id") or "") == metadata["owner_id"]):
                    metadata["_hashi_forget_authenticated"] = True
            except InteractionError:
                raise
            except Exception:
                raise InteractionError("command_menu_session_unavailable", 503) from None
        try:
            result = await command_interaction_bridge.dispatch_command_interaction(
                runtime, payload, metadata
            )
        except InteractionError:
            raise
        except Exception:
            logger.warning("Command interaction transport failed during dispatch")
            raise InteractionError("command_menu_outcome_unknown", 502) from None
        if not isinstance(result, Mapping):
            raise InteractionError("command_menu_response_invalid", 502)
        return dict(result)
    except InteractionError as exc:
        return exc.result()
# HASHI-Fingerprint: hfp_7c18f7bc94134cae861b9dd7f97536f2
