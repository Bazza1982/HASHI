from __future__ import annotations
import asyncio
import base64
import binascii
import hashlib
import hmac
import inspect
import json
import logging
import mimetypes
import os
import re
import sqlite3
import threading
import time
from collections.abc import Mapping
from datetime import datetime
import ipaddress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from aiohttp import web

from orchestrator.roster_groups import RosterGroupError, RosterGroupStore
from orchestrator.message_freshness import (
    classify_freshness,
    CONFIRMATION_EXPIRY_SECONDS,
    FRESHNESS_TELEGRAM_SECONDS,
    FRESHNESS_WORKBENCH_LOCAL_SECONDS,
    FRESHNESS_WORKBENCH_REMOTE_SECONDS,
    FRESHNESS_HCHAT_SECONDS,
)
from orchestrator.ingress_confirmation import (
    IngressConfirmationService,
    ConfirmationNotFoundError,
    ConfirmationConflictError,
    ConfirmationExpiredError,
    ConfirmationSupersededError,
)
from orchestrator.admin_local_testing import (
    execute_local_command,
    supported_commands,
    try_execute_slash_command_text,
)
from orchestrator.steer_command_contract import (
    SteerCommandContractError,
    admit_session_steer,
    is_steer_command_line,
    normalize_steer_arguments,
)
from orchestrator.sys_command_contract import (
    SysCommandContractError,
    config_transfer_target_agent,
    is_sys_command_line,
    normalize_sys_arguments,
)
from orchestrator.slash_command_audit import parse_slash_command_text
from orchestrator.agent_creation import (
    AgentCreationError,
)
from orchestrator.agent_incarnation import lifecycle_id_from_config
from orchestrator.agent_deletion import (
    AgentDeletionError,
    CleanupPendingError,
)
from orchestrator.agent_management import (
    AgentManagementAction,
    AgentManagementAdmission,
    AgentManagementError,
    AgentManagementManager,
)
from orchestrator.agent_overview import build_agent_overview
from orchestrator.chat_transcript_projection import (
    build_agent_history_projection,
    build_chat_projection,
    iter_agent_history_projection,
)
from orchestrator.capability_broker import CapabilityBrokerError
from orchestrator.config_json import (
    ConfigConflictError,
    ConfigDurabilityError,
    read_config_json,
)
from orchestrator.telegram_access import (
    LEGACY_AGENT_USERS_KEY, SCOPED_ACCESS_PROTOCOL_VERSION, TelegramAccessError, TelegramAccessService,
)
from orchestrator.telegram_credential import (
    TelegramCredentialError,
    TelegramCredentialService,
    verify_telegram_bot_token,
)
from orchestrator.telegram_credential_activation import TelegramCredentialActivation
from orchestrator.workbench_auth import _windows_remote_runtime_sids
from orchestrator.conversation_router import ConversationRouter
from orchestrator.enterprise.audit_export import format_otel_log, format_siem_event
from orchestrator.demo.api import DemoConnector
from orchestrator.enterprise.audit_ledger import EnterpriseAuditLedger
from orchestrator.enterprise.audit_schema import AuditEvent, AuditEventWriter
from orchestrator.enterprise.auth_providers import load_auth_providers
from orchestrator.enterprise.capabilities import AgentCapabilityRegistry
from orchestrator.enterprise.channel_gate import EnterpriseChannelGate
from orchestrator.enterprise.channels import ChannelRegistry
from orchestrator.enterprise.connectors import (
    ConnectorAction,
    ConnectorExecutionService,
    ConnectorFactory,
    ConnectorRegistry,
    connector_action_schemas,
    validate_connector_action,
)
from orchestrator.enterprise.credentials import ConnectorCredentialStore
from orchestrator.enterprise.identity import EnterpriseRole, IdentityService
from orchestrator.enterprise.oidc_exchange import (
    build_oidc_token_exchange_request,
    map_oidc_claims,
)
from orchestrator.enterprise.oidc_flow import build_oidc_authorization_start
from orchestrator.enterprise.oidc_http import (
    OidcJwksCache,
    exchange_oidc_authorization_code,
    fetch_oidc_jwks,
)
from orchestrator.enterprise.oidc_session import complete_oidc_session
from orchestrator.enterprise.oidc_token import verify_oidc_id_token
from orchestrator.enterprise.policy import PolicyEvaluator
from orchestrator.enterprise.policy_templates import install_default_connector_policy
from orchestrator.enterprise.routing import agent_project_ids
from orchestrator.enterprise.saml import (
    build_saml_authn_start,
    validate_saml_assertion,
    verify_saml_assertion_signature,
)
from orchestrator.enterprise.scim import (
    ScimProvisioningService,
    scim_resource_type,
    scim_resource_types,
    scim_schema,
    scim_schemas,
    scim_service_provider_config,
    scim_user_resource,
)
from orchestrator.enterprise.secret_refs import ConnectorSecretResolver
from orchestrator.flexible_backend_registry import (
    BACKEND_REGISTRY,
    HER_V2_ENGINE,
    HER_V3_ENGINE,
    is_selectable_backend,
    canonical_backend_engine,
    canonical_model_provider,
    public_model_provider,
    get_backend_entry,
    public_backend_engine,
)
from orchestrator.frontend_delivery import (
    FRONTEND_CLIENT_METADATA_KEY,
    RUN_DELIVERY_ROUTE_METADATA_KEY,
    normalize_frontend_run_delivery_policy,
    normalize_tui_run_delivery_policy,
)
from orchestrator.frontend_compatibility import (
    normalize_compatibility_operation,
)
from orchestrator.her_v2.v3_config import build_v3_provider_options, resolve_v3_target
from orchestrator.runtime_effort_options import (
    backend_model_view,
    get_available_models as runtime_available_models,
    get_available_efforts as runtime_available_efforts,
)
from orchestrator.hchat_attachment_contract import (
    HCHAT_ATTACHMENT_CLAIM_KEY,
    canonical_hchat_attachment_manifest,
)
from orchestrator.message_context import (
    AGENTPRESENCE_AUTHENTICATED_METADATA_KEY,
    CONNECTOR_EVIDENCE_METADATA_KEY,
    HCHAT_CONTEXT_METADATA_KEY,
    MESSAGE_CONTEXT_METADATA_KEY,
    MESSAGE_SOURCE_CLAIM_METADATA_KEY,
    MESSAGE_SOURCE_RESERVED_METADATA_KEY,
    NETWORK_INGRESS_SCOPE_CLAIM_KEY,
    PRIVATE_AUTHORIZATION_BINDING_METADATA_KEY,
    PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY,
    PRIVATE_AUTHORIZATION_RESULTS_METADATA_KEY,
    REMOTE_WORKBENCH_INGRESS_SCOPE,
    normalize_external_source,
    public_source_capabilities,
    seal_connector_evidence,
    verify_connector_evidence,
)
from orchestrator.private_authorization import (
    public_private_authorization_capabilities,
)
from orchestrator.ui_language import normalize_locale, preferred_locale, tr
from orchestrator.multimodal_contract import (
    canonical_request_content,
    modality_for_attachment,
)
from orchestrator.pathing import BridgePaths, resolve_instance_id, resolve_path_value
from orchestrator.service_endpoints import ServiceEndpointError, select_service_bind_host
from orchestrator.scheduler_self_scope import (
    CREATED_VIA_AGENT_TOOL_GATEWAY,
    CREATED_VIA_FIELD,
    CREATED_VIA_MANAGEMENT,
    SelfScopeDeleteLimiter,
    resolve_policy as resolve_scheduler_self_scope_policy,
    self_scope_applies,
)
from orchestrator.agent_mutation import mutation_authority, invoke_mutation, invoke_async_mutation
from orchestrator import runtime_settings as _runtime_settings
from orchestrator.session_store import (
    MAX_SESSION_ATTACHMENT_BYTES,
    MAX_SESSION_ATTACHMENTS_PER_MESSAGE,
    MAX_SESSION_ATTACHMENT_TOTAL_BYTES,
    MAX_SESSION_MESSAGE_CHARS,
    SESSION_KIND_CONVERSATION,
    TERMINAL_RUN_STATES,
    IdempotencyConflict,
    SessionConflict,
    SessionNotFound,
    SessionStore,
)
from orchestrator.transfer_store import TransferStore
from orchestrator.voice_synthesizer import VoiceSynthesisError, safe_voice_error_detail
from orchestrator.voice_transcript_gate import state_after_transcription

logger = logging.getLogger("BridgeU.WorkbenchAPI")
_PRIMARY_SESSION_UNSET = object()
_MAINTENANCE_FALLBACK_SECONDS = 300
# Accepted `content_format` values for `/api/admin/notify` text replies.
_ADMIN_NOTIFY_CONTENT_FORMATS = frozenset({"markdown", "plain-text"})
# HASHI's rendered receipts and the relayed agent's answers share one channel
# and source on /api/admin/notify; the kind is the only durable category.
_SYSTEM_RECEIPT_KIND = "system-receipt"


# The mirror is optional: an admin notice keeps its own receipt as soon as the
# Workbench publish commits, and this is the only bound the mirror may add.  A
# local companion answers in milliseconds, so the usual receipt already carries
# the delivered outcome; a hung or absent one costs this wait and no more, and
# the attempt keeps running so its state is still readable afterwards.
MIRROR_RECEIPT_WAIT_SECONDS = 0.2


def _start_admin_notice_mirror(
    global_config: Any,
    agent_name: str,
    published: Mapping[str, Any],
    text: str,
    *,
    audio: bytes | None = None,
    media_type: str = "",
) -> tuple[str, dict[str, Any]]:
    """Begin the optional AgentPresence mirror; returns (caption id, receipt).

    Both gates are required: the caller's explicit ``mirror_agentpresence``
    flag and the owner's ``/agentpresence on`` preference (checked inside
    ``start_mirror_notice``).  The attempt itself runs off this request, so an
    absent companion can only ever shorten the receipt, never fail it.
    """
    caption_id = "notice:" + str(published["message_id"])
    try:
        from orchestrator import agent_presence_notify
        from orchestrator.agent_presence_settings import load_settings

        owner = SessionStore.owner_id_for(global_config)
        route = load_settings(global_config.bridge_home)
        receipt = agent_presence_notify.start_mirror_notice(
            caption_id,
            global_config.bridge_home,
            owner,
            instance_id=str(getattr(global_config, "instance_id", "") or ""),
            agent_id=str(agent_name),
            session_id=str(published["session_id"]),
            context_generation=int(published.get("context_generation") or 0),
            text=text,
            caption_id=caption_id,
            sequence=int(published.get("ordinal") or 0),
            route_revision=int(route["revision"]),
            audio=audio,
            mime_type=media_type,
        )
        return caption_id, dict(receipt)
    except Exception:
        return caption_id, {"status": "failed", "reason": "mirror_unavailable"}


def _await_admin_notice_mirror(caption_id: str, timeout: float) -> dict[str, Any] | None:
    """Bounded wait for one mirror attempt's final state (runs off the loop)."""
    try:
        from orchestrator import agent_presence_notify

        return agent_presence_notify.await_mirror_receipt(caption_id, timeout)
    except Exception:
        return None


async def _admin_notice_mirror_receipt(
    global_config: Any,
    agent_name: str,
    published: Mapping[str, Any],
    text: str,
    *,
    audio: bytes | None = None,
    media_type: str = "",
) -> dict[str, Any]:
    """Start one mirror attempt and report its state without holding the receipt."""
    caption_id, receipt = await asyncio.to_thread(
        _start_admin_notice_mirror,
        global_config,
        agent_name,
        published,
        text,
        audio=audio,
        media_type=media_type,
    )
    if receipt.get("status") in ("accepted", "processing"):
        settled = await asyncio.to_thread(
            _await_admin_notice_mirror, caption_id, MIRROR_RECEIPT_WAIT_SECONDS
        )
        if settled:
            receipt = settled
    return receipt


def is_request_loopback(request) -> bool:
    remote = getattr(request, "remote", None)
    if not remote:
        return True
    try:
        return ipaddress.ip_address(remote).is_loopback
    except ValueError:
        return remote in ("127.0.0.1", "::1", "localhost")

_SUPPORTED_CONNECTOR_TYPES = frozenset(
    {"github", "slack", "google_chat", "teams", "feishu"}
)
# The persistent Session contract has passed its code-level qualification.
# Instance publication remains fail-closed behind ``persistent_session_v1``.
PERSISTENT_SESSION_V1_QUALIFIED = True
# Qualification is code-level and remains separately gated by the instance
# setting ``native_audio_chat_v1``.  Existing installations therefore retain
# their current text/STT/TTS behaviour until explicitly enabled.
NATIVE_AUDIO_CHAT_V1_QUALIFIED = True
_TRANSCRIPT_IMAGE_PREVIEW_MIME_TYPES = frozenset(
    {
        "image/avif",
        "image/bmp",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
    }
)
_CONNECTOR_REQUIRED_SCOPES = {
    "github": frozenset({"repo:read", "repo:write"}),
    "slack": frozenset({"message.send"}),
    "google_chat": frozenset({"message.send"}),
    "teams": frozenset({"message.send"}),
    "feishu": frozenset({"message.send"}),
}
_CONNECTOR_SECRET_REF_PREFIXES = (
    "env://",
    "env:",
    "secrets://",
    "hashi://",
    "file://",
    "k8s://",
    "vault://",
)


def _public_request_activity(
    runtime: Any,
    result: Mapping[str, Any],
) -> dict[str, Any]:
    """Project storage-only HER origins onto the active public Engine."""

    manager = getattr(runtime, "backend_manager", None)
    backend = (
        getattr(manager, "active_backend", None)
        or getattr(getattr(runtime, "config", None), "active_backend", None)
        or ""
    )
    events = result.get("events")
    if (
        public_backend_engine(backend) != HER_V3_ENGINE
        or not isinstance(events, list)
    ):
        return dict(result)

    projected = dict(result)
    projected_events: list[Any] = []
    for item in events:
        if not isinstance(item, Mapping):
            projected_events.append(item)
            continue
        event = dict(item)
        origin = str(event.get("origin") or "")
        if origin == "her_v2" or origin.startswith("her_v2:"):
            event["origin"] = f"{HER_V3_ENGINE}{origin[len('her_v2'):]}"
        projected_events.append(event)
    projected["events"] = projected_events
    return projected


def _connector_scopes_from_payload(value) -> list[str]:
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, list):
        raw_items = value
    else:
        raw_items = []
    return sorted({str(item).strip() for item in raw_items if str(item).strip()})


def _validate_connector_credential_payload(
    payload: dict, scopes: list[str]
) -> str | None:
    connector_type = str(payload.get("connector_type") or "").strip().lower()
    if connector_type not in _SUPPORTED_CONNECTOR_TYPES:
        supported = ", ".join(sorted(_SUPPORTED_CONNECTOR_TYPES))
        return f"unsupported connector_type: {connector_type or '<empty>'}; supported: {supported}"
    secret_ref = str(payload.get("secret_ref") or "").strip()
    if not secret_ref:
        return "secret_ref is required"
    if not secret_ref.startswith(_CONNECTOR_SECRET_REF_PREFIXES):
        return "secret_ref must use env://, secrets://, hashi://, file://, k8s://, or vault://"
    required_scopes = _CONNECTOR_REQUIRED_SCOPES[connector_type]
    if not required_scopes.intersection(scopes):
        required = " or ".join(sorted(required_scopes))
        return f"{connector_type} credentials require scope {required}"
    return None


def _read_jsonl_recent(file_path: Path, limit: int = 50) -> dict:
    if not file_path.exists():
        return {"messages": [], "offset": 0}

    text = file_path.read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.strip()]
    records = []
    for line in lines:
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("role") not in {"user", "assistant", "thinking"} or not obj.get(
            "text"
        ):
            continue
        records.append(obj)

    return {
        "messages": records[-limit:],
        "offset": len(text.encode("utf-8")),
    }


def _read_jsonl_increment(file_path: Path, offset: int = 0) -> dict:
    if not file_path.exists():
        return {"messages": [], "offset": 0}

    size = file_path.stat().st_size
    safe_offset = offset if 0 <= offset <= size else 0
    with open(file_path, "rb") as f:
        f.seek(safe_offset)
        chunk = f.read()

    messages = []
    for line in chunk.decode("utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("role") not in {
            "user",
            "assistant",
            "assistant_core",
            "thinking",
        } or not obj.get("text"):
            continue
        messages.append(obj)

    return {"messages": messages, "offset": size}


def _saml_assertion_xml_from_payload(payload: dict) -> str:
    assertion_xml = str(payload.get("assertion_xml") or "").strip()
    if assertion_xml:
        return assertion_xml
    saml_response = str(payload.get("SAMLResponse") or "").strip()
    if not saml_response:
        raise ValueError("SAMLResponse or assertion_xml is required")
    try:
        return base64.b64decode(saml_response.encode("ascii"), validate=True).decode(
            "utf-8"
        )
    except Exception as exc:
        raise ValueError("SAMLResponse must be base64 encoded XML") from exc


_PANEL_SCOPES = frozenset({"agent", "global"})


def declared_panel_scope(payload: Mapping | None) -> str | None:
    """Read the optional panel a frontend says issued this command.

    ``None`` means the caller declares no panel, which keeps every existing
    caller (Telegram, TUI, older Workbench builds) unchanged.  A malformed
    declaration is refused instead of being ignored: silently dropping it would
    run a panel command with no boundary at all while the frontend believes it
    asked for one.
    """

    value = payload.get("panel_scope") if isinstance(payload, Mapping) else None
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("command panel scope is invalid")
    selected = value.strip().casefold()
    if selected not in _PANEL_SCOPES:
        raise ValueError("command panel scope is invalid")
    return selected


def panel_scope_refusal(
    panel_scope: str,
    command: str,
    agent_name: str | None,
) -> str | None:
    """Return the panel-boundary error for a plain slash line, else ``None``.

    The encoded ``command_ui`` transport is judged on its own path: only there
    is the Session resolved, and the judgement must run on the decoded command
    rather than on the transport blob.
    """

    from orchestrator.command_interaction_transport import TRANSPORT_PREFIX

    text = str(command or "")
    if text.startswith(TRANSPORT_PREFIX):
        return None
    from orchestrator.command_scopes import check_panel_scope_line

    return check_panel_scope_line(
        text, panel_scope, str(agent_name or "").strip() or None
    )


class _FrontendSettingsRequest:
    """Narrow adapter for reusing HASHI's existing scheduler owner handlers."""

    def __init__(
        self,
        *,
        name: str,
        payload: dict | None = None,
        job_id: str = "",
        source_request=None,
    ):
        self.match_info = {"name": name, "job_id": job_id}
        self.query = {}
        self._payload = dict(payload or {})
        source_headers = getattr(source_request, "headers", {})
        self.headers = (
            source_headers.copy()
            if hasattr(source_headers, "copy")
            else dict(source_headers or {})
        )
        self.scheme = str(getattr(source_request, "scheme", "http") or "http")
        self.host = str(getattr(source_request, "host", "localhost") or "localhost")

    async def json(self):
        return dict(self._payload)


class FrontendReadBusy(RuntimeError):
    """Bounded frontend database capacity was exhausted; the read was not run."""

    def __init__(self, operation: str):
        super().__init__(f"frontend read capacity reached for {operation}")
        self.operation = operation


class WorkbenchApiServer:
    TRANSFER_ACCEPT_PREFIX = "TRANSFER_ACCEPTED "
    FORK_ACCEPT_PREFIX = "FORK_ACCEPTED "

    def __init__(
        self,
        config_path: Path,
        global_config,
        runtimes: list | None = None,
        secrets: dict | None = None,
        orchestrator=None,
        connectors: list | None = None,
        reconcile_session_runs: bool = True,
        telegram_bot_verifier=None,
    ):
        self.config_path = config_path
        self._agent_config_snapshot_key: tuple | None = None
        self._agent_config_snapshot = None
        self.global_config = global_config
        self.runtimes = runtimes or []
        self.orchestrator = orchestrator
        self.secrets = dict(secrets or {})
        self.admin_token = (self.secrets.get("workbench_admin_token") or "").strip()
        secrets_path = (
            getattr(self.global_config, "secrets_path", None)
            or Path(self.config_path).parent / "secrets.json"
        )
        remote_shared_token = self.secrets.get("hashi_remote_shared_token")
        remote_access_configured = (
            isinstance(remote_shared_token, str) and bool(remote_shared_token.strip())
        ) or bool(os.environ.get("HASHI_REMOTE_SHARED_TOKEN", "").strip())
        remote_runtime_sids = ()
        if (
            getattr(self.global_config, "deployment_profile", "personal")
            == "personal"
            and remote_access_configured
        ):
            remote_runtime_sids = _windows_remote_runtime_sids(
                Path(secrets_path).expanduser().resolve().parent
            )
        self.telegram_credential_service = TelegramCredentialService(
            config_path=self.config_path,
            secrets_path=secrets_path,
            state_root=getattr(self.global_config, "bridge_home", None),
            verify_bot=telegram_bot_verifier or verify_telegram_bot_token,
            private_full_control_sids=remote_runtime_sids,
        )
        self.telegram_access_service = TelegramAccessService(
            config_path=self.config_path, secrets_path=secrets_path,
        )
        self.telegram_activation = TelegramCredentialActivation(
            status=self._telegram_credential_base_status, runtime_map=self._runtime_map,
            execute=self._execute_telegram_credential_activation,
            operation=self._telegram_credential_activation_operation,
        )
        self._agent_config_lock = asyncio.Lock()
        self._standalone_agent_management = None
        self._static_connectors = list(connectors or [])
        self.session_store = SessionStore.from_global_config(self.global_config)
        self._event_loop: asyncio.AbstractEventLoop | None = None
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._event_loop = None
        self._frontend_event_subscribers: set[tuple[asyncio.Queue, str | None, str | None, str | None]] = set()
        self._frontend_event_seq: int = 0
        # Owner -> session ownership for governed-profile stream scoping.
        # Bounded cache; events are low-rate and session ownership is stable.
        self._session_owner_cache: dict[str, str | None] = {}
        self._session_owner_cache_limit = 512
        self._bind_session_store_telegram_wakeup()
        self._bind_session_store_frontend_events()
        self.ingress_confirmation = IngressConfirmationService(self.session_store)
        self.reconciled_session_runs = []
        self._reconcile_session_runs = bool(reconcile_session_runs)
        self._startup_maintenance_task: asyncio.Task | None = None
        self._exchange_ingress = None
        self._exchange_recovery_task: asyncio.Task | None = None
        self._hchat_status_recovery_task: asyncio.Task | None = None
        self._hchat_status_recovery_event = asyncio.Event()
        self._audio_cleanup_task: asyncio.Task | None = None
        self._audio_transcript_tasks: set[asyncio.Task] = set()
        self._device_capability_topology_task: asyncio.Task | None = None
        self.identity_service = self._build_identity_service()
        if getattr(self.global_config, "permission_service", None) is not None:
            from orchestrator.permissions.bootstrap import bind_frontend

            bind_frontend(self)
        self.channel_registry = self._build_channel_registry()
        self.audit_writer = self._build_audit_writer()
        self.audit_ledger = self._build_audit_ledger()
        self._scheduler_self_scope_limiter = SelfScopeDeleteLimiter()
        self.connector_credentials = self._build_connector_credentials()
        self.connector_secret_resolver = ConnectorSecretResolver(secrets=self.secrets)
        self._pending_oidc_flows: dict[str, object] = {}
        self._pending_saml_flows: dict[str, object] = {}
        self._oidc_jwks_cache = OidcJwksCache()
        self._oidc_token_transport = None
        self._oidc_jwks_transport = None
        self._saml_assertion_verifier = None
        self.connector_registry_errors: list[dict] = []
        self.connector_registry = self._build_connector_registry()
        self.bridge_router = ConversationRouter(
            config_path=self.config_path,
            capabilities_path=self.config_path.parent / "agent_capabilities.json",
            store_path=self.config_path.parent
            / "state"
            / "bridge_conversations.sqlite",
            runtimes=self._runtime_list(),
        )
        self.transfer_store = TransferStore(
            self.config_path.parent / "state" / "bridge_transfers.sqlite"
        )
        @web.middleware
        async def runtime_admission(request, handler):
            if self._event_loop is None:
                self._event_loop = asyncio.get_running_loop()
            if getattr(self.orchestrator, "_handoff_draining", False):
                return web.json_response({"error": "shared_functions_draining"}, status=503,
                                         headers={"Retry-After": "1", "Connection": "close"})
            owner = self.orchestrator
            tracked = owner is not None and request.method != "GET"
            if tracked:
                outstanding = max(
                    0, int(getattr(owner, "_handoff_requests", 0) or 0)
                )
                request_idle = getattr(owner, "_handoff_requests_idle", None)
                if outstanding == 0 and request_idle is not None:
                    request_idle.clear()
                owner._handoff_requests = outstanding + 1
            try:
                return await handler(request)
            finally:
                if tracked:
                    owner._handoff_requests = max(
                        0, int(getattr(owner, "_handoff_requests", 0) or 0) - 1
                    )
                    request_idle = getattr(owner, "_handoff_requests_idle", None)
                    if owner._handoff_requests == 0 and request_idle is not None:
                        request_idle.set()

        from orchestrator.supervision_control import control_middleware, load_policy

        # Supervision M2: a dispatched control policy is enforced here, before a
        # handler runs, so no Agent relies on a hidden frontend button.
        supervision_control = control_middleware(
            lambda: load_policy(self.global_config)
        )

        self.app = web.Application(client_max_size=64 * 1024 * 1024,
                                   middlewares=[runtime_admission, supervision_control])

        async def _close_sse_on_shutdown(_app):
            self.close_frontend_event_streams()

        self.app.on_shutdown.append(_close_sse_on_shutdown)
        from orchestrator.desktop_api import register_desktop_api
        register_desktop_api(self)
        from orchestrator.agent_presence_control_api import register_agentpresence_controls
        register_agentpresence_controls(self)
        from orchestrator.pcm_exchange_api import register_pcm_exchange

        register_pcm_exchange(self)
        self.demo_connector = DemoConnector(self)
        self.demo_connector.register(self.app)
        from orchestrator.frontend_media_setup import CurrentVoiceSecrets, VoiceSetupSecretResolver
        self.voice_secrets = CurrentVoiceSecrets(secrets_path, self.secrets)
        self.voice_secret_resolver = VoiceSetupSecretResolver(self.voice_secrets, self.connector_secret_resolver)
        from orchestrator.frontend_live_voice.manager import LiveVoiceManager
        from orchestrator.frontend_live_voice.routes import register_live_voice_routes

        self.live_voice_manager = LiveVoiceManager(
            session_store=self.session_store,
            global_config=self.global_config,
            secrets=self.voice_secrets,
            admit_run=self._admit_live_voice_run,
            poll_run_activity=self._poll_live_voice_run_activity,
            judge_action=self._judge_live_voice_action,
            render_speech=self._render_live_voice_speech,
            inspect_action_results=self._inspect_live_voice_action_results,
            cancel_action_run=self._cancel_live_voice_action,
            resolve_phone_session=self._resolve_live_voice_phone_session,
        )
        register_live_voice_routes(
            self.app,
            self.live_voice_manager,
            self._authorize_live_voice,
            qualified=True,
        )
        register_live_voice_routes(
            self.app, self.live_voice_manager, self._authorize_live_voice,
            qualified=True, root="/api/v1/translate", entrypoint="translate",
        )
        from orchestrator.frontend_call.routes import register_call_api
        register_call_api(self)
        from orchestrator.frontend_media_setup import register_media_setup_api
        register_media_setup_api(self)
        from orchestrator.standby.routes import register_standby_api
        register_standby_api(self)
        from orchestrator.permissions.human_approval import register_human_approval
        register_human_approval(self)
        self.app.router.add_post("/api/auth/login", self.handle_auth_login)
        self.app.router.add_post("/api/auth/logout", self.handle_auth_logout)
        self.app.router.add_get("/api/auth/me", self.handle_auth_me)
        self.app.router.add_get("/api/auth/providers", self.handle_auth_providers)
        self.app.router.add_get(
            "/api/auth/oidc/{provider_id}/start", self.handle_auth_oidc_start
        )
        self.app.router.add_get(
            "/api/auth/oidc/{provider_id}/callback", self.handle_auth_oidc_callback
        )
        self.app.router.add_get(
            "/api/auth/saml/{provider_id}/start", self.handle_auth_saml_start
        )
        self.app.router.add_post(
            "/api/auth/saml/{provider_id}/callback", self.handle_auth_saml_callback
        )
        self.app.router.add_get("/api/enterprise/users", self.handle_enterprise_users)
        self.app.router.add_post(
            "/api/enterprise/users", self.handle_enterprise_users_create
        )
        self.app.router.add_post(
            "/api/enterprise/scim/users", self.handle_enterprise_scim_users_upsert
        )
        self.app.router.add_post(
            "/api/enterprise/scim/users/deactivate",
            self.handle_enterprise_scim_users_deactivate,
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/Users", self.handle_enterprise_scim_v2_users_list
        )
        self.app.router.add_post(
            "/api/enterprise/scim/v2/Users", self.handle_enterprise_scim_v2_users_create
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/Users/{user_id}",
            self.handle_enterprise_scim_v2_users_get,
        )
        self.app.router.add_patch(
            "/api/enterprise/scim/v2/Users/{user_id}",
            self.handle_enterprise_scim_v2_users_patch,
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/Groups", self.handle_enterprise_scim_v2_groups_list
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/Groups/{group_id}",
            self.handle_enterprise_scim_v2_groups_get,
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/ServiceProviderConfig",
            self.handle_enterprise_scim_v2_service_provider_config,
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/ResourceTypes",
            self.handle_enterprise_scim_v2_resource_types,
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/ResourceTypes/{resource_type}",
            self.handle_enterprise_scim_v2_resource_type_get,
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/Schemas", self.handle_enterprise_scim_v2_schemas
        )
        self.app.router.add_get(
            "/api/enterprise/scim/v2/Schemas/{schema_id:.+}",
            self.handle_enterprise_scim_v2_schema_get,
        )
        self.app.router.add_post(
            "/api/enterprise/scim/v2/Bulk", self.handle_enterprise_scim_v2_bulk
        )
        self.app.router.add_get("/scim/v2/Users", self.handle_public_scim_v2_users_list)
        self.app.router.add_post(
            "/scim/v2/Users", self.handle_public_scim_v2_users_create
        )
        self.app.router.add_get(
            "/scim/v2/Users/{user_id}", self.handle_public_scim_v2_users_get
        )
        self.app.router.add_patch(
            "/scim/v2/Users/{user_id}", self.handle_public_scim_v2_users_patch
        )
        self.app.router.add_get(
            "/scim/v2/Groups", self.handle_public_scim_v2_groups_list
        )
        self.app.router.add_get(
            "/scim/v2/Groups/{group_id}", self.handle_public_scim_v2_groups_get
        )
        self.app.router.add_get(
            "/scim/v2/ServiceProviderConfig",
            self.handle_public_scim_v2_service_provider_config,
        )
        self.app.router.add_get(
            "/scim/v2/ResourceTypes", self.handle_public_scim_v2_resource_types
        )
        self.app.router.add_get(
            "/scim/v2/ResourceTypes/{resource_type}",
            self.handle_public_scim_v2_resource_type_get,
        )
        self.app.router.add_get("/scim/v2/Schemas", self.handle_public_scim_v2_schemas)
        self.app.router.add_get(
            "/scim/v2/Schemas/{schema_id:.+}", self.handle_public_scim_v2_schema_get
        )
        self.app.router.add_post("/scim/v2/Bulk", self.handle_public_scim_v2_bulk)
        self.app.router.add_get(
            "/api/enterprise/api-tokens", self.handle_enterprise_api_tokens
        )
        self.app.router.add_post(
            "/api/enterprise/api-tokens", self.handle_enterprise_api_tokens_create
        )
        self.app.router.add_post(
            "/api/enterprise/api-tokens/{token_id}/revoke",
            self.handle_enterprise_api_token_revoke,
        )
        self.app.router.add_get(
            "/api/enterprise/projects", self.handle_enterprise_projects
        )
        self.app.router.add_post(
            "/api/enterprise/projects", self.handle_enterprise_projects_create
        )
        self.app.router.add_get(
            "/api/enterprise/channels", self.handle_enterprise_channels
        )
        self.app.router.add_post(
            "/api/enterprise/channels", self.handle_enterprise_channels_register
        )
        self.app.router.add_post(
            "/api/enterprise/channels/bind", self.handle_enterprise_channels_bind
        )
        self.app.router.add_get("/api/enterprise/audit", self.handle_enterprise_audit)
        self.app.router.add_get(
            "/api/enterprise/audit/export", self.handle_enterprise_audit_export
        )
        self.app.router.add_get(
            "/api/enterprise/policies", self.handle_enterprise_policies
        )
        self.app.router.add_post(
            "/api/enterprise/policies", self.handle_enterprise_policies_create
        )
        self.app.router.add_post(
            "/api/enterprise/policies/install-defaults",
            self.handle_enterprise_policies_install_defaults,
        )
        self.app.router.add_get(
            "/api/enterprise/approvals", self.handle_enterprise_approvals
        )
        self.app.router.add_post(
            "/api/enterprise/approvals/{request_id}/approve",
            self.handle_enterprise_approval_approve,
        )
        self.app.router.add_post(
            "/api/enterprise/approvals/{request_id}/deny",
            self.handle_enterprise_approval_deny,
        )
        self.app.router.add_get(
            "/api/enterprise/agent-capabilities",
            self.handle_enterprise_agent_capabilities,
        )
        self.app.router.add_get(
            "/api/enterprise/connectors/health", self.handle_enterprise_connector_health
        )
        self.app.router.add_get(
            "/api/enterprise/connectors/action-schemas",
            self.handle_enterprise_connector_schemas,
        )
        self.app.router.add_post(
            "/api/enterprise/connectors/execute",
            self.handle_enterprise_connector_execute,
        )
        self.app.router.add_get(
            "/api/enterprise/connectors/credentials",
            self.handle_enterprise_connector_credentials,
        )
        self.app.router.add_post(
            "/api/enterprise/connectors/credentials",
            self.handle_enterprise_connector_credentials_create,
        )
        self.app.router.add_post(
            "/api/enterprise/connectors/credentials/{credential_id}/revoke",
            self.handle_enterprise_connector_credential_revoke,
        )
        self.app.router.add_get(
            "/api/backends/catalogue", self.handle_backend_catalogue
        )
        self.app.router.add_get(
            "/api/admin/her-providers", self.handle_admin_her_providers
        )
        self.app.router.add_post(
            "/api/admin/her-providers", self.handle_admin_her_provider_create
        )
        self.app.router.add_post(
            "/api/admin/her-providers/test", self.handle_admin_her_provider_test
        )
        self.app.router.add_patch(
            "/api/admin/her-providers/{name}",
            self.handle_admin_her_provider_update,
        )
        self.app.router.add_delete(
            "/api/admin/her-providers/{name}",
            self.handle_admin_her_provider_delete,
        )
        self.app.router.add_get("/api/agents", self.handle_agents)
        # Display-only Agent groups. Workbench keeps its own groups by default;
        # with "HASHI groups" selected this instance is the single authority.
        self.app.router.add_get(
            "/api/v1/roster/groups", self.handle_v1_roster_groups_get
        )
        self.app.router.add_put(
            "/api/v1/roster/groups", self.handle_v1_roster_groups_put
        )
        self.app.router.add_post(
            "/api/admin/add-agent", self.handle_admin_add_agent
        )
        self.app.router.add_get(
            "/api/admin/agents/{agent_id}/telegram-access",
            self.handle_admin_agent_telegram_access,
        )
        self.app.router.add_put(
            "/api/admin/agents/{agent_id}/telegram-access",
            self.handle_admin_agent_telegram_access_change,
        )
        self.app.router.add_get(
            "/api/admin/agents/{agent_id}/telegram-credential",
            self.handle_admin_agent_telegram_credential,
        )
        self.app.router.add_put(
            "/api/admin/agents/{agent_id}/telegram-credential",
            self.handle_admin_agent_telegram_credential_replace,
        )
        self.app.router.add_post(
            "/api/admin/agents/{agent_id}/telegram-activation",
            self.handle_admin_agent_telegram_activation,
        )
        self.app.router.add_post(
            "/api/admin/agents/{agent_id}/telegram-disconnect",
            self.handle_admin_agent_telegram_disconnect,
        )
        self.app.router.add_put(
            "/api/admin/agents/{agent_id}/telegram-mirror-policy",
            self.handle_admin_agent_telegram_mirror_policy_update,
        )
        self.app.router.add_post(
            "/api/admin/agents/{agent_id}/deletion-preview",
            self.handle_admin_agent_deletion_preview,
        )
        self.app.router.add_post(
            "/api/admin/agents/{agent_id}/deletion",
            self.handle_admin_agent_deletion,
        )
        self.app.router.add_get(
            "/api/admin/agent-deletions/{operation_id}",
            self.handle_admin_agent_deletion_status,
        )
        self.app.router.add_get("/api/v1/capabilities", self.handle_v1_capabilities)
        # Runtime Settings Phase 1: owner-only hot settings surface.
        self.app.router.add_get("/api/v1/settings", self.handle_v1_settings_get)
        self.app.router.add_patch("/api/v1/settings", self.handle_v1_settings_patch)
        self.app.router.add_post("/api/v1/settings/reset", self.handle_v1_settings_reset)
        # Blackboard is an optional, self-contained module: a failed import or
        # store setup must never take chat, Telegram, HChat or the Backend API
        # down. When it is unavailable its routes are simply absent.
        try:
            from orchestrator.blackboard import (
                register_routes as _register_blackboard_routes,
            )

            _register_blackboard_routes(self)
        except Exception as exc:  # pragma: no cover - optional module
            logging.getLogger("HASHI.Workbench.Blackboard").warning(
                "Blackboard module unavailable: %s", type(exc).__name__
            )
        # Supervision is the same shape of optional module: roles, the three
        # independent switches, pairing and configuration dispatch. A failed
        # import leaves its routes absent and every other feature untouched.
        try:
            from orchestrator.supervision import (
                register_routes as _register_supervision_routes,
            )

            _register_supervision_routes(self)
        except Exception as exc:  # pragma: no cover - optional module
            logging.getLogger("HASHI.Workbench.Supervision").warning(
                "Supervision module unavailable: %s", type(exc).__name__
            )
        self.app.router.add_get(
            "/api/v2/frontend/capabilities",
            self.handle_v2_frontend_capabilities,
        )
        # Stage 2B: one read-only command catalog drives both Workbench panels.
        self.app.router.add_get(
            "/api/commands/catalog", self.handle_command_catalog
        )
        self.app.router.add_get(
            "/api/v1/commands/catalog", self.handle_command_catalog
        )
        self.app.router.add_get("/api/v1/agents", self.handle_v1_agents)
        self.app.router.add_get(
            "/api/v1/agents/{agent_id}/settings/privacy",
            self.handle_v1_agent_settings_privacy_get,
        )
        self.app.router.add_patch(
            "/api/v1/agents/{agent_id}/settings/privacy",
            self.handle_v1_agent_settings_privacy_set,
        )
        self.app.router.add_get(
            "/api/v1/agents/{agent_id}/settings/permissions",
            self.handle_v1_agent_settings_permissions_get,
        )
        self.app.router.add_patch(
            "/api/v1/agents/{agent_id}/settings/permissions",
            self.handle_v1_agent_settings_permissions_set,
        )
        self.app.router.add_get(
            "/api/v1/agents/{agent_id}/settings/activity",
            self.handle_v1_agent_settings_activity_get,
        )
        self.app.router.add_post(
            "/api/v1/agents/{agent_id}/settings/activity",
            self.handle_v1_agent_settings_activity_create,
        )
        self.app.router.add_patch(
            "/api/v1/agents/{agent_id}/settings/activity/jobs/{job_id}",
            self.handle_v1_agent_settings_activity_update,
        )
        self.app.router.add_delete(
            "/api/v1/agents/{agent_id}/settings/activity/jobs/{job_id}",
            self.handle_v1_agent_settings_activity_delete,
        )

        def session_handler(handler):
            return (
                handler
                if self._persistent_session_v1_ready()
                else self.handle_v1_session_not_ready
            )

        for method, path, handler in (
            ("POST", "/api/v1/sessions", self.handle_v1_sessions_create),
            ("GET", "/api/v1/sessions", self.handle_v1_sessions_list),
            (
                "GET",
                "/api/v1/agents/{agent_id}/primary-session",
                self.handle_v1_agent_primary_session,
            ),
            ("GET", "/api/v1/sessions/{session_id}", self.handle_v1_session_get),
            ("PATCH", "/api/v1/sessions/{session_id}", self.handle_v1_session_patch),
            ("DELETE", "/api/v1/sessions/{session_id}", self.handle_v1_session_delete),
            (
                "GET",
                "/api/v1/sessions/{session_id}/snapshot",
                self.handle_v1_session_snapshot,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/messages",
                self.handle_v1_session_messages,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/commands",
                self.handle_v1_session_command_invocation,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/runs",
                self.handle_v1_session_runs_create,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/runs/by-idempotency",
                self.handle_v1_session_run_by_idempotency,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/runs/{run_id}",
                self.handle_v1_session_run_get,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/runs/{run_id}/cancel",
                self.handle_v1_session_run_cancel,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/ingress-confirmations",
                self.handle_v1_session_ingress_confirmations_list,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/ingress-confirmations/{confirmation_id}",
                self.handle_v1_session_ingress_confirmation_get,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/ingress-confirmations/{confirmation_id}/decision",
                self.handle_v1_session_ingress_confirmation_decide,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/events",
                self.handle_v1_session_events,
            ),
            (
                "GET",
                "/api/v2/frontend/sessions/{session_id}/feed",
                self.handle_v2_frontend_feed,
            ),
            (
                "GET",
                "/api/v2/frontend/events/stream",
                self.handle_v2_frontend_events_stream,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/event-consumers",
                self.handle_v1_event_consumer_create,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/event-consumers/{consumer_id}/ack",
                self.handle_v1_event_consumer_ack,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/fresh",
                self.handle_v1_session_fresh,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/attachments",
                self.handle_v1_attachment_stage,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/attachments/discard",
                self.handle_v1_attachment_discard,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/attachments/from-workzone",
                self.handle_v1_workzone_attachment_stage,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/attachments/{attachment_id}/commit",
                self.handle_v1_attachment_commit,
            ),
            (
                "PUT",
                "/api/v1/sessions/{session_id}/attachments/{attachment_id}/content",
                self.handle_v1_attachment_upload,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/attachments/{attachment_id}/content",
                self.handle_v1_attachment_get,
            ),
            (
                "GET",
                "/api/v1/sessions/{session_id}/audio-assets/{asset_id}",
                self.handle_v1_audio_asset_get,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/audio-assets/{asset_id}/archive",
                self.handle_v1_audio_asset_archive,
            ),
            (
                "POST",
                "/api/v1/sessions/{session_id}/voice-transcripts/{transcript_id}",
                self.handle_v1_voice_transcript_decide,
            ),
            ("POST", "/api/v1/approvals/{approval_id}", self.handle_v1_approval_decide),
            (
                "GET",
                "/api/v1/agents/{agent_id}/promotion",
                self.handle_v1_promotion_get,
            ),
            (
                "POST",
                "/api/v1/agents/{agent_id}/promotion",
                self.handle_v1_promotion_post,
            ),
            (
                "GET",
                "/api/v1/agents/{agent_id}/history",
                self.handle_v1_agent_history,
            ),
            ("POST", "/api/v1/agents/{agent_id}/history/search", self.handle_v1_agent_history_search),
            ("GET", "/api/v1/attachment-catalogue", self.handle_v1_attachment_catalogue),
            ("GET", "/api/v1/attachment-catalogue/source", self.handle_v1_attachment_catalogue_source),
            ("GET", "/api/v1/file-content/capabilities", self.handle_v1_file_content_capabilities),
            ("POST", "/api/v1/file-content", self.handle_v1_file_content),
        ):
            self.app.router.add_route(method, path, session_handler(handler))

        # HEA v1: one owner-scoped, low-volume feed for durable Agent terminal events.
        # It reuses Session API qualification and the existing authenticated Remote hop.
        from orchestrator.automation_events import handle_automation_events

        async def automation_events(request):
            return await handle_automation_events(self, request)

        self.app.router.add_get(
            "/api/v1/automation/events", session_handler(automation_events)
        )

        # HAL v0.1: optional event-automation Function. Rule management and
        # execution status ride the same authenticated Workbench API; the
        # runtime loop starts only when enabled rules exist. Import failure
        # keeps HAL absent without affecting any other endpoint.
        try:
            from hal import service as hal_service

            async def hal_status(request):
                return await hal_service.handle_hal_status(self, request)

            async def hal_validate(request):
                return await hal_service.handle_hal_validate(self, request)

            async def hal_rules_get(request):
                return await hal_service.handle_hal_rules_get(self, request)

            async def hal_rules_post(request):
                return await hal_service.handle_hal_rules_post(self, request)

            async def hal_rule_enable(request):
                return await hal_service.handle_hal_rule_enable(self, request)

            async def hal_rule_disable(request):
                return await hal_service.handle_hal_rule_disable(self, request)

            async def hal_rule_delete(request):
                return await hal_service.handle_hal_rule_delete(self, request)

            async def hal_canvases_get(request):
                return await hal_service.handle_hal_canvases_get(self, request)

            async def hal_canvas_activate(request):
                return await hal_service.handle_hal_canvas_activate(self, request)

            async def hal_canvas_open(request):
                return await hal_service.handle_hal_canvas_open(self, request)

            async def hal_canvas_close(request):
                return await hal_service.handle_hal_canvas_close(self, request)

            async def hal_canvas_delete(request):
                return await hal_service.handle_hal_canvas_delete(self, request)

            async def hal_runs_get(request):
                return await hal_service.handle_hal_runs_get(self, request)

            async def hal_run_get(request):
                return await hal_service.handle_hal_run_get(self, request)

            async def hal_peer(request):
                return await hal_service.handle_hal_peer(self, request)

            async def hal_notices_get(request):
                return await hal_service.handle_hal_notices(self, request)

            self.app.router.add_get(
                "/api/v1/hal/status", session_handler(hal_status)
            )
            self.app.router.add_get(
                "/api/v1/hal/notices", session_handler(hal_notices_get)
            )
            self.app.router.add_post(
                "/api/v1/hal/validate", session_handler(hal_validate)
            )
            self.app.router.add_get(
                "/api/v1/hal/rules", session_handler(hal_rules_get)
            )
            self.app.router.add_post(
                "/api/v1/hal/rules", session_handler(hal_rules_post)
            )
            self.app.router.add_post(
                "/api/v1/hal/rules/{rule_id}/enable", session_handler(hal_rule_enable)
            )
            self.app.router.add_post(
                "/api/v1/hal/rules/{rule_id}/disable", session_handler(hal_rule_disable)
            )
            self.app.router.add_delete(
                "/api/v1/hal/rules/{rule_id}", session_handler(hal_rule_delete)
            )
            self.app.router.add_get(
                "/api/v1/hal/canvases", session_handler(hal_canvases_get)
            )
            self.app.router.add_post(
                "/api/v1/hal/canvases/{canvas_id}/activate",
                session_handler(hal_canvas_activate),
            )
            self.app.router.add_post(
                "/api/v1/hal/canvases/{canvas_id}/open",
                session_handler(hal_canvas_open),
            )
            self.app.router.add_post(
                "/api/v1/hal/canvases/{canvas_id}/close",
                session_handler(hal_canvas_close),
            )
            self.app.router.add_delete(
                "/api/v1/hal/canvases/{canvas_id}",
                session_handler(hal_canvas_delete),
            )
            self.app.router.add_get(
                "/api/v1/hal/runs", session_handler(hal_runs_get)
            )
            self.app.router.add_get(
                "/api/v1/hal/runs/{exec_id}", session_handler(hal_run_get)
            )
            self.app.router.add_post(
                "/api/v1/hal/peer", session_handler(hal_peer)
            )
        except Exception as exc:  # noqa: BLE001 — HAL absence must never break the gateway
            detail = (
                " The Core host role is stdlib-only, so third-party packages "
                "such as aiohttp are absent here."
                if isinstance(exc, ImportError)
                else ""
            )
            logging.getLogger("HASHI.Workbench.HAL").warning(
                "HAL endpoints unavailable: %s.%s", exc, detail
            )

        self.app.router.add_get(
            "/api/agents/{name}/overview", self.handle_agent_overview
        )
        self.app.router.add_get(
            "/api/agents/{name}/agent-document", self.handle_agent_document
        )
        self.app.router.add_put(
            "/api/agents/{name}/agent-document", self.handle_agent_document
        )
        self.app.router.add_post(
            "/api/agents/{name}/system-prompts/{slot}/delete-if-unchanged",
            self.handle_agent_sys_prompt_conditional_delete,
        )
        self.app.router.add_post(
            "/api/agents/{name}/parked-topics/{slot}/delete-if-unchanged",
            self.handle_agent_parked_topic_conditional_delete,
        )
        self.app.router.add_put(
            "/api/agents/{name}/workzones/{slot}", self.handle_agent_workzone_set,
        )
        self.app.router.add_post(
            "/api/agents/{name}/workzones/{slot}/delete-if-unchanged",
            self.handle_agent_workzone_delete,
        )
        self.app.router.add_patch(
            "/api/agents/{name}/metadata", self.handle_agent_metadata
        )
        self.app.router.add_post(
            "/api/agents/{name}/active", self.handle_agent_active
        )
        self.app.router.add_get("/api/transcript/{name}", self.handle_transcript_recent)
        self.app.router.add_get(
            "/api/transcript/{name}/poll", self.handle_transcript_poll
        )
        self.app.router.add_get(
            "/api/transcript/{name}/attachments/{message_id}/{attachment_id}",
            self.handle_transcript_attachment,
        )
        self.app.router.add_get(
            "/api/agents/{name}/requests/{request_id}/activity",
            self.handle_request_activity,
        )
        self.app.router.add_post(
            "/api/agents/{name}/requests/{request_id}/cancel",
            self.handle_request_cancel,
        )
        self.app.router.add_get(
            "/api/project-chat/{name}/{project}", self.handle_project_chat_log
        )
        self.app.router.add_post("/api/chat", self.handle_chat)
        self.app.router.add_post("/api/agentpresence/draft", self.handle_agentpresence_draft)
        self.app.router.add_post(
            "/api/agentpresence/voice-decision",
            self.handle_agentpresence_voice_decision,
        )
        self.app.router.add_post("/api/tui/speech", self.handle_tui_speech)
        self.app.router.add_post("/api/tui/voice", self.handle_tui_voice)
        self.app.router.add_get(
            "/api/capabilities/message-source", self.handle_message_source_capabilities
        )
        self.app.router.add_post(
            "/api/browser/chat/send", self.handle_browser_chat_send
        )
        self.app.router.add_post("/api/bridge/message", self.handle_bridge_message)
        self.app.router.add_post("/api/bridge/reply", self.handle_bridge_reply)
        self.app.router.add_post(
            "/api/bridge/hchat-exchange", self.handle_hchat_exchange
        )
        self.app.router.add_post(
            "/api/bridge/exchange/accept", self.handle_exchange_accept
        )
        self.app.router.add_post(
            "/api/bridge/exchange/schedule", self.handle_exchange_schedule
        )
        self.app.router.add_post("/api/bridge/transfer", self.handle_bridge_transfer)
        self.app.router.add_post("/api/bridge/fork", self.handle_bridge_fork)
        self.app.router.add_post("/api/bridge/cos", self.handle_bridge_cos)
        self.app.router.add_get(
            "/api/bridge/transfer/{transfer_id}", self.handle_bridge_transfer_get
        )
        self.app.router.add_post("/api/bridge/spawn", self.handle_bridge_spawn)
        self.app.router.add_get(
            "/api/bridge/message/{message_id}", self.handle_bridge_message_get
        )
        self.app.router.add_get(
            "/api/bridge/thread/{thread_id}", self.handle_bridge_thread
        )
        self.app.router.add_get(
            "/api/bridge/capabilities/{agent}", self.handle_bridge_capabilities
        )
        self.app.router.add_get(
            "/api/admin/commands/{name}", self.handle_admin_commands
        )
        self.app.router.add_post("/api/admin/command", self.handle_admin_command)
        self.app.router.add_post("/api/admin/reboot-agent", self.handle_admin_reboot_agent)
        self.app.router.add_get("/api/admin/reboot-agent/{operation_id}", self.handle_admin_reboot_agent_status)
        self.app.router.add_post(
            "/api/agents/{name}/command", self.handle_agent_command
        )
        self.app.router.add_get(
            "/api/agents/{name}/scheduler/jobs",
            self.handle_agent_scheduler_jobs,
        )
        self.app.router.add_post(
            "/api/agents/{name}/scheduler/jobs",
            self.handle_agent_scheduler_create,
        )
        self.app.router.add_patch(
            "/api/agents/{name}/scheduler/jobs/{job_id}",
            self.handle_agent_scheduler_update,
        )
        self.app.router.add_delete(
            "/api/agents/{name}/scheduler/jobs/{job_id}",
            self.handle_agent_scheduler_delete,
        )
        self.app.router.add_post(
            "/api/agents/{name}/scheduler/jobs/{job_id}/delete-if-unchanged",
            self.handle_agent_scheduler_conditional_delete,
        )
        self.app.router.add_get(
            "/api/agents/{name}/scheduler/status",
            self.handle_agent_scheduler_status,
        )
        self.app.router.add_get(
            "/api/agents/{name}/scheduler/runs",
            self.handle_agent_scheduler_runs,
        )
        self.app.router.add_post(
            "/api/agents/{name}/scheduler/recovery/{batch_id}/resolve",
            self.handle_agent_scheduler_recovery_resolve,
        )
        self.app.router.add_post(
            "/api/agents/{name}/jobs/run", self.handle_agent_run_job
        )
        self.app.router.add_get(
            "/api/agents/{name}/superloops", self.handle_agent_superloops
        )
        self.app.router.add_post(
            "/api/agents/{name}/superloops", self.handle_agent_superloop_create
        )
        self.app.router.add_get(
            "/api/agents/{name}/superloops/{loop_id}", self.handle_agent_superloop_get
        )
        self.app.router.add_patch(
            "/api/agents/{name}/superloops/{loop_id}", self.handle_agent_superloop_update
        )
        self.app.router.add_delete(
            "/api/agents/{name}/superloops/{loop_id}", self.handle_agent_superloop_delete
        )
        self.app.router.add_post(
            "/api/background-jobs", self.handle_background_jobs_start
        )
        self.app.router.add_get(
            "/api/background-jobs", self.handle_background_jobs_list
        )
        self.app.router.add_get(
            "/api/background-jobs/{job_id}", self.handle_background_jobs_get
        )
        self.app.router.add_get(
            "/api/background-jobs/{job_id}/tail", self.handle_background_jobs_tail
        )
        self.app.router.add_post(
            "/api/background-jobs/{job_id}/cancel", self.handle_background_jobs_cancel
        )
        self.app.router.add_post("/api/admin/smoke", self.handle_admin_smoke)
        self.app.router.add_post(
            "/api/admin/start-agent", self.handle_admin_start_agent
        )
        self.app.router.add_post("/api/admin/stop-agent", self.handle_admin_stop_agent)
        self.app.router.add_post("/api/admin/shutdown", self.handle_admin_shutdown)
        self.app.router.add_post("/api/admin/notify", self.handle_admin_notify)
        self.app.router.add_post(
            "/api/device-capabilities/register",
            self.handle_device_capability_register,
        )
        self.app.router.add_post(
            "/api/device-capabilities/heartbeat",
            self.handle_device_capability_heartbeat,
        )
        self.app.router.add_get(
            "/api/device-capabilities/status",
            self.handle_device_capability_status,
        )
        self.app.router.add_get('/api/v1/instance/identity', self.handle_instance_identity)
        self.app.router.add_get('/api/v1/agents/{agent}/telegram/diagnostics', self.handle_telegram_diagnostics)
        self.app.router.add_post('/api/v1/run-questions/tool', self.handle_question_tool)
        self.app.router.add_get('/api/v1/sessions/{session_id}/questions', self.handle_session_questions)
        self.app.router.add_get('/api/v1/sessions/{session_id}/permission-requests', self.handle_session_permission_requests)
        self.app.router.add_post('/api/v1/sessions/{session_id}/questions/{question_id}/answer', self.handle_question_answer)
        self.app.router.add_get("/api/health", self.handle_health)
        self.app.router.add_get("/api/chat-projection/{name}", self.handle_chat_projection)
        self.app.router.add_get("/api/runtime/reboot/operations", self.handle_reboot_operations)
        self.app.router.add_get(
            "/api/runtime/reboot/operations/{operation_id}", self.handle_reboot_operation
        )
        self.app.router.add_post(
            "/api/runtime/reboot/operations/{operation_id}/presentation-ack",
            self.handle_reboot_presentation_ack,
        )
        self.app.router.add_get("/api/version", self.handle_version)
        self.app.router.add_post("/api/jobs/import", self.handle_jobs_import)
        self.runner = None
        self.site = None
        self.bind_host = None

    def _strict_authenticated_owner(self, request):
        if self._is_governed_profile():
            return self._v1_owner_id(request)
        if not getattr(self, "admin_token", "") or not self._check_admin_auth(request):
            return None
        return self._v1_owner_id(request)

    async def handle_instance_identity(self, request):
        if (not self._is_governed_profile() and not self.admin_token) or not self._check_admin_auth(request):
            return web.json_response({'ok':False,'error_code':'not_authenticated'},status=401)
        return web.json_response({'ok':True,'instance_id':str(self.global_config.instance_id),
            'workbench_port':int(getattr(self,'bound_port',None) or self.global_config.workbench_port),
            'protocol':'hashi-instance-identity-v1'},headers={'Cache-Control':'no-store'})

    async def handle_telegram_diagnostics(self, request):
        owner=self._strict_authenticated_owner(request)
        if owner is None:
            return web.json_response({'ok':False,'error_code':'not_authenticated'},status=401)
        if self._is_governed_profile() and not self._check_admin_auth(request):
            return web.json_response({'ok':False,'error_code':'diagnostics_forbidden'},status=403)
        agent=str(request.match_info.get('agent') or '')
        if agent not in self._runtime_map():
            return web.json_response({'ok':False,'error_code':'agent_not_found'},status=404)
        workers=getattr(self.orchestrator,'function_workers',None)
        reader=getattr(workers,'telegram_ingress_diagnostics',None)
        if not callable(reader):
            return web.json_response({'ok':False,'error_code':'telegram_diagnostics_unavailable'},status=503)
        try:
            limit=int(request.query.get('limit','20'))
            if not 1<=limit<=50:
                raise ValueError()
            data=reader(agent,limit=limit)
            return web.json_response(data,headers={'Cache-Control':'no-store'})
        except (ValueError,TypeError):
            return web.json_response({'ok':False,'error_code':'diagnostic_limit_invalid'},status=400)

    async def _frontend_read(self, operation, function, *args, **kwargs):
        """Run a frontend read on the bounded database executor, never the loop.

        SessionStore takes one process-wide re-entrant lock for every
        transaction and keeps a 30s busy timeout, so calling it inline from an
        aiohttp handler stalls *every* route in the process while one writer
        holds the lock. Reads are idempotent, so exhausted admission capacity is
        reported instead of being queued behind the event loop.
        """

        from orchestrator.frontend_database import (
            DatabaseWorkBusy,
            run_database_work,
        )

        try:
            return await run_database_work(
                function,
                *args,
                _db_role="backend_api",
                _db_instance=self.session_store.instance_id,
                _db_operation=operation,
                **kwargs,
            )
        except DatabaseWorkBusy as exc:
            raise FrontendReadBusy(operation) from exc

    @staticmethod
    def _frontend_read_busy_response(exc):
        return web.json_response(
            {
                "ok": False,
                "error": "frontend database capacity reached",
                "error_code": "frontend_read_busy",
                "operation": exc.operation,
                "retry_after_ms": 250,
            },
            status=503,
            headers={"Cache-Control": "no-store", "Retry-After": "1"},
        )

    async def _question_work(self, operation, **scope):
        from orchestrator.frontend_database import run_database_work
        return await run_database_work(
            self._question_database, operation,
            _db_role='backend_api', _db_instance=self.session_store.instance_id,
            _db_operation='question.' + operation, **scope,
        )

    def _question_database(self, operation, **scope):
        # Authenticated, parsed values only; HTTP objects stay on their loop.
        return getattr(self._questions(), operation)(**scope)

    def _questions(self):
        if not hasattr(self,'_run_questions'):
            from orchestrator.run_questions import RunQuestions
            self._run_questions=RunQuestions(self.session_store)
        return self._run_questions

    @staticmethod
    def _question_error(exc):
        return web.json_response({'ok':False,'error_code':exc.code},status=exc.status)

    async def handle_question_tool(self, request):
        from orchestrator.frontend_database import DatabaseWorkBusy
        from orchestrator.run_questions import QuestionError,verify_tool_token
        try:
            claims=verify_tool_token(self.admin_token,request.headers.get('X-Hashi-Run-Question-Token',''),
                instance_id=str(self.global_config.instance_id))
            body=await request.json()
            if not isinstance(body,dict):
                raise QuestionError('question_payload_invalid',400)
            operation=body.pop('operation',None)
            if operation=='create':
                question=await self._question_work('create', request_id=claims['request_id'],agent_id=claims['agent_id'],payload=body)
            elif operation=='get':
                question=await self._question_work('get_answer', request_id=claims['request_id'],agent_id=claims['agent_id'],
                    question_id=str(body.get('question_id') or ''))
            else:
                raise QuestionError('question_operation_invalid',400)
            return web.json_response({'ok':True,'question':question},headers={'Cache-Control':'no-store'})
        except DatabaseWorkBusy:
            return web.json_response({'ok': False, 'error_code': 'question_storage_busy'},
                                     status=503, headers={'Cache-Control': 'no-store'})
        except QuestionError as exc:
            return self._question_error(exc)
        except (SessionNotFound,SessionConflict) as exc:
            return self._v1_error(exc)
        except (ValueError,TypeError):
            return web.json_response({'ok':False,'error_code':'question_payload_invalid'},status=400)

    def _question_for_display(self, question, owner, *, stop_complete=False):
        from orchestrator import ui_language
        runtime = self._runtime_map().get(str(question.get('agent_id') or '').casefold())
        if runtime is not None and getattr(runtime, 'global_config', None) is not None:
            locale = ui_language.preferred_locale(runtime, actor_id=owner)
        else:
            locale = ui_language.normalize_locale(getattr(self.global_config, 'ui_language', None))
        keys = {'continue': 'askme.continue', 'stop': 'askme.stop'}
        options = [
            {**option, 'label': ui_language.tr(keys[option['system_action']], locale=locale)}
            if option.get('system_action') in keys else option
            for option in question.get('options', [])
        ]
        if (not stop_complete and question.get('state') == 'answered'
                and (question.get('answer') or {}).get('system_action') == 'stop'):
            return {**question, 'state': 'pending', 'answer': None, 'allow_free_text': False,
                    'question': ui_language.tr('askme.stop_unconfirmed', locale=locale),
                    'options': [option for option in options if option.get('system_action') == 'stop']}
        return {**question, 'options': options}

    async def handle_session_permission_requests(self, request):
        from orchestrator.permissions.frontend_requests import read

        return await read(self, request)

    async def handle_session_questions(self, request):
        from orchestrator.frontend_database import DatabaseWorkBusy
        from orchestrator.run_questions import QuestionError
        owner=self._strict_authenticated_owner(request)
        if owner is None:
            return web.json_response({'ok':False,'error_code':'not_authenticated'},status=401)
        try:
            result=await self._question_work('list', session_id=str(request.match_info['session_id']),owner_id=owner)
            result=[self._question_for_display(question, owner) for question in result]
            return web.json_response({'ok':True,'questions':result},headers={'Cache-Control':'no-store'})
        except DatabaseWorkBusy:
            return web.json_response({'ok': False, 'error_code': 'question_storage_busy'},
                                     status=503, headers={'Cache-Control': 'no-store'})
        except QuestionError as exc:
            return self._question_error(exc)
        except (SessionNotFound,SessionConflict) as exc:
            return self._v1_error(exc)

    async def handle_question_answer(self, request):
        from orchestrator.frontend_database import DatabaseWorkBusy
        from orchestrator.run_questions import QuestionError
        owner=self._strict_authenticated_owner(request)
        if owner is None:
            return web.json_response({'ok':False,'error_code':'not_authenticated'},status=401)
        answer_committed = False
        try:
            body=await request.json()
            if not isinstance(body,dict):
                raise QuestionError('question_payload_invalid',400)
            question=await self._question_work('answer', session_id=str(request.match_info['session_id']),owner_id=owner,
                question_id=str(request.match_info['question_id']),payload=body)
            answer_committed = True
            if (question.get('answer') or {}).get('system_action') == 'stop':
                runtime = self._runtime_map().get(str(question['agent_id']).casefold())
                if runtime is None:
                    return web.json_response({'ok': False, 'error_code': 'question_stop_unavailable'}, status=503)
                result = await execute_local_command(
                    runtime, '/stop', source_channel='workbench_api',
                    session_metadata={'_hashi_owner_id': owner, 'session_id': question['session_id'],
                                      '_hashi_question_stop_id': question['question_id'],
                                      'connector_id': 'backend_api',
                                      'fc_compatibility_adapter_id': 'backend_api.agent_command'},
                )
                if not result.get('ok') or not (result.get('result') or {}).get('ok'):
                    return web.json_response({'ok': False, 'error_code': 'question_stop_unconfirmed'}, status=503)
            question = self._question_for_display(question, owner, stop_complete=True)
            return web.json_response({'ok':True,'question':question,'receipt':'saved'},headers={'Cache-Control':'no-store'})
        except DatabaseWorkBusy:
            return web.json_response({'ok': False, 'error_code': (
                'question_stop_unconfirmed' if answer_committed else 'question_storage_busy')},
                                     status=503, headers={'Cache-Control': 'no-store'})
        except QuestionError as exc:
            return self._question_error(exc)
        except (SessionNotFound,SessionConflict) as exc:
            return self._v1_error(exc)
        except (ValueError,TypeError):
            return web.json_response({'ok':False,'error_code':'question_payload_invalid'},status=400)

    def _learn_reply_route(self, text: str, reply_route: dict) -> None:
        """Auto-learn sender's routing info from reply_route metadata in hchat messages."""
        try:
            from tools.hchat_send import parse_return_address, update_contact

            info = parse_return_address(text)
            if not info:
                return
            inst = reply_route.get("instance_id", info.get("instance_id", ""))
            host = reply_route.get("host", "")
            port = reply_route.get("port", 0)
            wb_port = reply_route.get("wb_port", port)
            ttl = reply_route.get("ttl", 3600)
            if inst and host and port:
                update_contact(
                    info["agent"], inst, host, port, wb_port=wb_port, ttl=ttl
                )
        except Exception:
            pass  # non-critical — don't break message delivery

    def _runtime_list(self) -> list:
        if self.orchestrator is not None:
            return list(getattr(self.orchestrator, "runtimes", []))
        return list(self.runtimes)

    def _load_agent_rows(self, *, include_inactive: bool = False) -> list[dict]:
        try:
            info = self.config_path.stat()
            key = (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                getattr(info, "st_ctime_ns", 0),
            )
        except OSError:
            key = None
        if key is not None and key == self._agent_config_snapshot_key:
            raw = self._agent_config_snapshot
        else:
            raw = read_config_json(self.config_path)
            try:
                after = self.config_path.stat()
                after_key = (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                    getattr(after, "st_ctime_ns", 0),
                )
            except OSError:
                after_key = None
            if key is not None and after_key == key:
                self._agent_config_snapshot_key = key
                self._agent_config_snapshot = raw
        return [
            agent
            for agent in raw.get("agents", [])
            if include_inactive or agent.get("is_active", True)
        ]

    def _load_raw_agent_config(self) -> dict:
        return read_config_json(self.config_path)

    def _bridge_paths(self) -> BridgePaths:
        config_dir = self.config_path.parent
        return BridgePaths(
            code_root=config_dir,
            bridge_home=config_dir,
            instance_id=resolve_instance_id(self.config_path),
            config_path=self.config_path,
            secrets_path=config_dir / "secrets.json",
            tasks_path=config_dir / "tasks.json",
            state_path=config_dir / "scheduler_state.json",
            lock_path=config_dir / "process.lock",
            pid_path=config_dir / "process.pid",
            workspaces_root=config_dir / "workspaces",
        )

    def _admin_operation_failure_response(self, request, error, *, operation, phase,
                                          error_code, dispatched=False, readonly=False, status=500):
        from orchestrator import ui_language
        from orchestrator.agent_management import AgentOperationFailure
        from orchestrator.api_failures import operation_failure_payload
        from orchestrator.operation_failures import OperationFailed, operation_failure

        failure = error.failure if isinstance(error, OperationFailed) else operation_failure(
            error, operation=operation, phase=phase, unconfirmed=dispatched and not readonly,
        )
        observed = dict(error.observed) if isinstance(error, AgentOperationFailure) else {}
        if readonly:
            effect_state = "not_requested"
        elif isinstance(error, AgentOperationFailure):
            effect_state = "unconfirmed" if failure.unconfirmed else "not_started"
        else:
            effect_state = "unconfirmed" if dispatched else "not_started"
        try:
            locale = ui_language.preferred_locale(self, actor_id=self._v1_owner_id(request))
        except Exception:
            locale = ui_language.configured_default_locale(self)
        payload = operation_failure_payload(
            failure, error_code=error_code, effect_state=effect_state, locale=locale, observed=observed,
        )
        try:
            logger.error("API operation failure: %s observed=%s", failure.diagnostic(), observed)
        except Exception:
            pass
        return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})

    def _agent_management_manager(self):
        manager = getattr(self.orchestrator, "agent_management", None)
        if manager is not None:
            return manager
        if self._standalone_agent_management is None:
            self._standalone_agent_management = AgentManagementManager.standalone(
                self._bridge_paths(),
                global_config=self.global_config,
                orchestrator=self.orchestrator,
            )
        return self._standalone_agent_management

    def _agent_management_action(
        self,
        request,
        *,
        kind: str,
        operation: str,
        agent_id: str | None,
        payload: Mapping[str, Any],
    ) -> AgentManagementAction:
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            raise AgentManagementError(
                "not authenticated",
                error_code="not_authenticated",
                status_code=401,
            )
        admission = None
        if operation == "lifecycle.set_active":
            target = str(agent_id or "").strip().casefold()
            session = self.session_store.resolve_primary_session(
                owner_id=owner_id,
                agent_id=target,
            )
            headers = getattr(request, "headers", {}) or {}
            request_id = str(
                headers.get("Idempotency-Key")
                or headers.get("X-Request-ID")
                or f"api-agent-control-{uuid4().hex}"
            ).strip()
            admission = AgentManagementAdmission(
                session_id=str(session["session_id"]),
                context_generation=int(session["context_generation"]),
                request_id=request_id,
                client_id=f"backend_api:agent-management:{owner_id}",
                source_agent_id=target,
                actor_id=owner_id,
                endpoint_id=f"backend_api:agent-management:{owner_id}",
            )
        return AgentManagementAction(
            kind=kind,
            operation=operation,
            owner_id=owner_id,
            connector_id="backend_api",
            agent_id=agent_id,
            payload=payload,
            admission=admission,
        )

    def _load_agent_capability_rows(self):
        capabilities_path = self.config_path.parent / "agent_capabilities.json"
        if not capabilities_path.exists():
            return []
        try:
            raw = json.loads(capabilities_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return []
        entries = raw.get("agents", raw)
        return entries if isinstance(entries, (list, dict)) else []

    def _runtime_map(self) -> dict:
        return {
            str(runtime.name).strip().casefold(): runtime
            for runtime in self._runtime_list()
        }

    def _require_live_voice_session_scope(
        self, *, owner_id: str, agent_id: str, session_id: str, context_generation: int
    ) -> dict:
        """Fence an owned, writable conversation and its current context."""
        from orchestrator.frontend_live_voice.protocol import LiveVoiceError

        try:
            session = self.session_store.get_session(
                session_id, owner_id=owner_id, agent_id=agent_id, include_deleted=False)
        except (SessionNotFound, SessionConflict) as exc:
            raise LiveVoiceError("live_scope_changed", 409) from exc
        if (session["session_kind"] != SESSION_KIND_CONVERSATION or session["status"] != "active"
                or int(session["context_generation"]) != int(context_generation)):
            raise LiveVoiceError("live_scope_changed", 409)
        return session

    def _resolve_live_voice_phone_session(
        self,
        agent_id: str,
        *,
        owner_id: str | None = None,
        session_id: str | None = None,
        context_generation: int | None = None,
        frozen_selection: Mapping[str, Any] | None = None,
        entrypoint: str = "phone",
    ) -> dict:
        """Resolve Agent PCM and same-Session history at the trusted API edge."""

        if owner_id and session_id and context_generation is not None:
            self._require_live_voice_session_scope(owner_id=owner_id, agent_id=agent_id,
                session_id=session_id, context_generation=context_generation)

        from orchestrator.bridge_memory import (
            BridgeContextAssembler,
            BridgeMemoryStore,
            SysPromptManager,
        )
        from orchestrator.memory_plus_mode import (
            build_memory_plus_context,
            is_memory_plus_enabled,
            memory_plus_config,
            read_memory_plus_context_state,
        )
        from orchestrator.pcm import canonical_agent_md
        from orchestrator.pcm_voice_projection import (
            build_phone_result_index,
        )
        from orchestrator.phone_manager import PhoneConfigError, PhoneManager
        from orchestrator.translate_manager import TranslateManager

        target = str(agent_id or "").strip().casefold()
        runtime = self._runtime_map().get(target)
        translation = entrypoint == "translate"
        manager = getattr(runtime, "translate_manager" if translation else "phone_manager", None)
        display_name = None
        workspace: Path | None = None
        assembler = getattr(runtime, "context_assembler", None)
        if manager is not None and callable(getattr(manager, "resolve_live_session", None)):
            display = getattr(runtime, "get_display_name", None)
            display_name = display() if callable(display) else getattr(runtime, "display_name", None)
            workspace = Path(getattr(runtime, "workspace_dir"))
        else:
            raw = self._load_raw_agent_config()
            rows = raw.get("agents", []) if isinstance(raw, dict) else []
            agent = next(
                (
                    row for row in rows
                    if isinstance(row, dict)
                    and str(row.get("name") or "").strip().casefold() == target
                ),
                None,
            )
            if agent is None:
                raise PhoneConfigError("phone_agent_unavailable", "The selected Agent has no phone configuration owner.")
            workspace_value = str(agent.get("workspace_dir") or "").strip()
            if not workspace_value:
                raise PhoneConfigError("phone_workspace_unavailable", "The selected Agent has no workspace.")
            workspace = Path(workspace_value).expanduser()
            if not workspace.is_absolute():
                workspace = self.config_path.parent / workspace
            workspace = workspace.resolve()
            manager = (TranslateManager if translation else PhoneManager)(workspace)
            display_name = str(agent.get("display_name") or agent.get("name") or target)

        if workspace is None:
            raise PhoneConfigError("phone_workspace_unavailable", "The selected Agent has no workspace.")
        if translation:
            return manager.resolve_live_session(
                interface_language=preferred_locale(runtime or self, actor_id=owner_id),
                frozen_selection=frozen_selection,
            )
        provider = (
            frozen_selection.get("provider")
            if frozen_selection is not None
            else manager.get_state()["provider"]
        )
        if provider not in dict(manager.provider_options()):
            raise PhoneConfigError("phone_translation_moved", "Simultaneous interpretation is now available through /translate. Choose a conversational /phone provider.")
        if assembler is None:
            assembler = BridgeContextAssembler(
                BridgeMemoryStore(workspace),
                canonical_agent_md(workspace),
                sys_prompt_manager=SysPromptManager(workspace),
                global_sys_prompt_manager=SysPromptManager.for_instance(self.global_config),
            )

        extra_sections: list[tuple[str, str, dict[str, Any]]] = []
        recent_history: list[dict[str, Any]] = []
        result_index = None
        if owner_id and session_id and context_generation is not None:
            session = self.session_store.get_session(
                session_id,
                owner_id=owner_id,
                agent_id=target,
            )
            generation = int(context_generation)
            if int(session["context_generation"]) != generation:
                raise PhoneConfigError(
                    "phone_session_changed",
                    "The selected Session changed while phone context was prepared.",
                )
            if is_memory_plus_enabled(workspace):
                session_workspace = self.session_store.session_workspace(
                    session_id,
                    generation,
                )
                memory_plus_cfg = memory_plus_config(workspace)
                memory_plus_state = read_memory_plus_context_state(session_workspace)
                extra_sections.append(
                    (
                        "Memory+ Continuity",
                        build_memory_plus_context(
                            memory_plus_state,
                            cfg=memory_plus_cfg,
                            include_update_contract=False,
                        ),
                        {"key": "memory_plus_continuity", "protected": True},
                    )
                )
            recent_history = self.session_store.recent_history_messages(
                session_id,
                owner_id=owner_id,
                context_generation=generation,
                limit=128,
            )
            result_index = build_phone_result_index(
                self.session_store.recent_phone_result_references(
                    owner_id=owner_id,
                    agent_id=target,
                    session_id=session_id,
                )
            )
            if result_index.text:
                extra_sections.append(
                    (
                        "RECENT COMPLETED BACKGROUND RESULTS",
                        result_index.text,
                        {
                            "key": "recent_background_results",
                            "protected": True,
                        },
                    )
                )

        pcm_payload = assembler.build_prompt_payload(
            "",
            str((frozen_selection or manager.get_state())["model"]),
            incremental=False,
            extra_sections=extra_sections,
            inject_memory=False,
            recent_exchanges=[],
            explicit_history_context=False,
        )
        resolved = manager.resolve_live_session(
            agent_id=target,
            display_name=str(display_name or target),
            pcm_payload=pcm_payload,
            recent_history=recent_history,
            interface_language=preferred_locale(runtime or self, actor_id=owner_id),
            frozen_selection=frozen_selection,
        )
        if result_index is not None:
            resolved["context_audit"].update({
                "result_reference_ids": list(result_index.included_message_ids),
                "result_references_omitted": result_index.omitted_count,
                "result_references_omitted_ids": list(result_index.omitted_message_ids),
                "result_reference_omission_reason": (
                    "opening_index_capacity" if result_index.omitted_count else None
                ),
            })
        return resolved

    def _is_governed_profile(self) -> bool:
        return (
            str(
                getattr(self.global_config, "deployment_profile", "personal")
                or "personal"
            )
            != "personal"
        )

    def _build_identity_service(self) -> IdentityService | None:
        if (
            str(
                getattr(self.global_config, "deployment_profile", "personal")
                or "personal"
            )
            == "personal"
        ):
            return None
        bridge_home = Path(
            getattr(self.global_config, "bridge_home", None) or self.config_path.parent
        )
        return IdentityService.from_path(bridge_home / "state" / "enterprise.sqlite")

    def _build_channel_registry(self) -> ChannelRegistry | None:
        if (
            str(
                getattr(self.global_config, "deployment_profile", "personal")
                or "personal"
            )
            == "personal"
        ):
            return None
        bridge_home = Path(
            getattr(self.global_config, "bridge_home", None) or self.config_path.parent
        )
        return ChannelRegistry.from_path(bridge_home / "state" / "enterprise.sqlite")

    def _build_audit_ledger(self) -> EnterpriseAuditLedger | None:
        if (
            str(
                getattr(self.global_config, "deployment_profile", "personal")
                or "personal"
            )
            == "personal"
        ):
            return None
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        if not org_id:
            return None
        bridge_home = Path(
            getattr(self.global_config, "bridge_home", None) or self.config_path.parent
        )
        return EnterpriseAuditLedger.from_path(
            bridge_home / "state" / "enterprise.sqlite", org_id=org_id
        )

    def _build_connector_credentials(self) -> ConnectorCredentialStore | None:
        if (
            str(
                getattr(self.global_config, "deployment_profile", "personal")
                or "personal"
            )
            == "personal"
        ):
            return None
        bridge_home = Path(
            getattr(self.global_config, "bridge_home", None) or self.config_path.parent
        )
        return ConnectorCredentialStore.from_path(
            bridge_home / "state" / "enterprise.sqlite"
        )

    def _build_connector_registry(self) -> ConnectorRegistry:
        registry = ConnectorRegistry(self._static_connectors)
        self.connector_registry_errors = []
        if not self._is_governed_profile() or self.connector_credentials is None:
            return registry
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        if not org_id:
            return registry
        factory = ConnectorFactory(secret_resolver=self.connector_secret_resolver)
        for credential in self.connector_credentials.list_credentials(org_id=org_id):
            if credential.connector_type in registry.list_types():
                continue
            try:
                registry.register(factory.build(credential))
            except Exception as exc:
                self.connector_registry_errors.append(
                    {
                        "credential_id": credential.id,
                        "connector_type": credential.connector_type,
                        "error": str(exc),
                    }
                )
        return registry

    def _refresh_connector_registry(self) -> None:
        self.connector_registry = self._build_connector_registry()

    def _enterprise_policy_evaluator(self) -> PolicyEvaluator | None:
        if not self._is_governed_profile():
            return None
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        if not org_id:
            return None
        bridge_home = Path(
            getattr(self.global_config, "bridge_home", None) or self.config_path.parent
        )
        return PolicyEvaluator.from_path(
            bridge_home / "state" / "enterprise.sqlite", org_id=org_id
        )

    def _build_audit_writer(self) -> AuditEventWriter:
        if not self._is_governed_profile():
            return AuditEventWriter(enabled=False)
        bridge_home = Path(
            getattr(self.global_config, "bridge_home", None) or self.config_path.parent
        )
        return AuditEventWriter(
            enabled=True,
            jsonl_path=bridge_home / "state" / "enterprise_audit.jsonl",
        )

    def _append_enterprise_audit(
        self,
        *,
        event_type: str,
        action: str,
        status: str,
        actor_id: str | int | None = None,
        context: dict | None = None,
    ) -> None:
        self.audit_writer.append(
            AuditEvent(
                event_type=event_type,
                actor_id=actor_id,
                action=action,
                status=status,
                context=context or {},
            )
        )

    def _enterprise_channel_gate(self) -> EnterpriseChannelGate:
        return EnterpriseChannelGate(
            governed=self._is_governed_profile(),
            org_id=str(getattr(self.global_config, "organization_id", "") or "").strip()
            or None,
            registry=self.channel_registry,
            audit_writer=self.audit_writer,
        )

    def _refresh_bridge_router(self) -> None:
        self.bridge_router.refresh(self._runtime_list())

    def _check_admin_auth(self, request) -> bool:
        if self._is_governed_profile():
            user = self._enterprise_user_from_request(request)
            if user is None:
                return False
            return self._enterprise_user_has_admin_role(user.id)
        if not self.admin_token:
            return True
        provided = (
            request.headers.get("X-Workbench-Token")
            or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        )
        return provided == self.admin_token

    def _bearer_token_from_request(self, request) -> str:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        return request.headers.get("X-Workbench-Session", "").strip()

    def _enterprise_user_from_request(self, request):
        if self.identity_service is None:
            return None
        token = self._bearer_token_from_request(request)
        if not token:
            return None
        return self.identity_service.get_session_user(token)

    def _enterprise_user_has_admin_role(self, user_id: str) -> bool:
        if self.identity_service is None:
            return False
        admin_roles = {
            EnterpriseRole.ORG_ADMIN.value,
            EnterpriseRole.TEAM_ADMIN.value,
            EnterpriseRole.SECURITY_ADMIN.value,
            EnterpriseRole.SYSTEM_OPERATOR.value,
        }
        memberships = self.identity_service.list_project_memberships(user_id=user_id)
        return any(row.get("role") in admin_roles for row in memberships)

    def _enterprise_user_has_audit_reader_role(self, user_id: str) -> bool:
        if self.identity_service is None:
            return False
        audit_roles = {
            EnterpriseRole.ORG_ADMIN.value,
            EnterpriseRole.TEAM_ADMIN.value,
            EnterpriseRole.SECURITY_ADMIN.value,
            EnterpriseRole.SYSTEM_OPERATOR.value,
            EnterpriseRole.AUDITOR.value,
        }
        memberships = self.identity_service.list_project_memberships(user_id=user_id)
        return any(row.get("role") in audit_roles for row in memberships)

    def _enterprise_api_token_with_scope(self, request, *, required_scope: str):
        if self.identity_service is None:
            return None, None
        token_text = self._bearer_token_from_request(request)
        if not token_text:
            return None, None
        api_token = self.identity_service.validate_api_token(token_text)
        if api_token is None:
            return None, None
        scopes = set(api_token.scopes)
        implied = {"scim:write"} if required_scope == "scim:read" else set()
        if (
            required_scope not in scopes
            and "scim:*" not in scopes
            and not scopes.intersection(implied)
        ):
            return None, api_token
        user = self.identity_service.get_user(api_token.user_id)
        if user is None or user.status != "active":
            return None, api_token
        return api_token, user

    def _enterprise_scim_scope_error_response(self, request, *, required_scope: str):
        if not self._is_governed_profile():
            return web.json_response(
                {"schemas": [], "detail": "SCIM requires governed profile"}, status=404
            )
        if self.identity_service is None:
            return web.json_response(
                {"schemas": [], "detail": "identity service unavailable"}, status=503
            )
        api_token, user = self._enterprise_api_token_with_scope(
            request, required_scope=required_scope
        )
        if api_token is None or user is None:
            self._append_enterprise_audit(
                event_type="auth",
                action="scim_token_auth",
                status="denied",
                actor_id=getattr(api_token, "user_id", None),
                context={
                    "path": getattr(request, "path", ""),
                    "required_scope": required_scope,
                },
            )
            return web.json_response(
                {"schemas": [], "detail": "SCIM token auth failed"}, status=403
            )
        return None

    def _enterprise_scim_actor_from_request(self, request, *, required_scope: str):
        return self._enterprise_api_token_with_scope(
            request, required_scope=required_scope
        )

    def _enterprise_visible_project_ids(self, user_id: str) -> set[str]:
        if self.identity_service is None:
            return set()
        memberships = self.identity_service.list_project_memberships(user_id=user_id)
        return {
            str(row.get("project_id") or "").strip()
            for row in memberships
            if row.get("project_id")
        }

    def _agent_project_ids(self, agent_row: dict) -> set[str]:
        return agent_project_ids(agent_row)

    def _filter_enterprise_agent_rows_for_user(
        self, user, agent_rows: list[dict]
    ) -> list[dict]:
        if self._enterprise_user_has_admin_role(user.id):
            return agent_rows
        visible_project_ids = self._enterprise_visible_project_ids(user.id)
        if not visible_project_ids:
            return []
        visible_rows = []
        for agent_row in agent_rows:
            agent_project_ids = self._agent_project_ids(agent_row)
            if agent_project_ids and agent_project_ids.intersection(
                visible_project_ids
            ):
                visible_rows.append(agent_row)
        return visible_rows

    def _default_smoke_commands(self, runtime) -> list[str]:
        commands = ["/status", "/model"]
        available = set(supported_commands(runtime))
        if "backend" in available:
            commands.append("/backend")
        if "memory" in available:
            commands.append("/memory")
        if "effort" in available:
            commands.append("/effort")
        if "think" in available:
            commands.append("/think")
        return commands

    async def _wait_for_assistant_reply(
        self,
        transcript_path: Path,
        offset: int,
        timeout_s: float,
        expected_source: str | None = None,
        expected_prompt: str | None = None,
        expected_request_id: str | None = None,
    ) -> dict:
        deadline = time.monotonic() + timeout_s
        current_offset = offset
        matched_prompt = False
        while time.monotonic() < deadline:
            data = _read_jsonl_increment(transcript_path, current_offset)
            current_offset = data.get("offset", current_offset)
            new_messages = data.get("messages", [])
            if expected_request_id:
                for message in new_messages:
                    if message.get("request_id") != expected_request_id:
                        continue
                    if message.get("role") not in {"assistant", "assistant_core"}:
                        continue
                    text = message.get("visible_text") or message.get("text")
                    if text:
                        return {
                            "received": True,
                            "offset": current_offset,
                            "assistant_text": text,
                            "new_messages": new_messages,
                        }
            elif expected_source or expected_prompt:
                for message in new_messages:
                    role = message.get("role")
                    text = message.get("text")
                    if not text:
                        continue
                    if role == "user":
                        source_ok = (
                            expected_source is None
                            or message.get("source") == expected_source
                        )
                        prompt_ok = expected_prompt is None or text == expected_prompt
                        if source_ok and prompt_ok:
                            matched_prompt = True
                            continue
                    if matched_prompt and role == "assistant":
                        return {
                            "received": True,
                            "offset": current_offset,
                            "assistant_text": text,
                            "new_messages": new_messages,
                        }
            else:
                assistants = [
                    m
                    for m in new_messages
                    if m.get("role") == "assistant" and m.get("text")
                ]
                if assistants:
                    return {
                        "received": True,
                        "offset": current_offset,
                        "assistant_text": assistants[-1]["text"],
                        "new_messages": new_messages,
                    }
            await asyncio.sleep(0.5)
        return {
            "received": False,
            "offset": current_offset,
            "assistant_text": None,
            "new_messages": [],
        }

    def _resolve_transcript_path(
        self,
        agent_row: dict,
        runtime,
        *,
        owner_id: str | None = None,
        surface: str | None = None,
        channel_key: str = "default",
    ) -> Path:
        # The legacy TUI transcript endpoints predate canonical Sessions.  Live
        # chat requests now persist their transcript in the Session workspace,
        # so compatibility readers must resolve the same channel binding or
        # they will keep polling the obsolete Agent-level transcript forever.
        if surface:
            resolved_owner = owner_id or SessionStore.owner_id_for(self.global_config)
            if str(surface).strip().casefold() in {"telegram", "workbench"}:
                session = self.session_store.resolve_primary_session(
                    owner_id=resolved_owner,
                    agent_id=agent_row["name"],
                )
            else:
                session = self.session_store.resolve_session(
                    owner_id=resolved_owner,
                    agent_id=agent_row["name"],
                    surface=surface,
                    channel_key=channel_key,
                )
            workspace = self.session_store.session_workspace(
                session["session_id"], int(session["context_generation"])
            )
            return workspace / "transcript.jsonl"

        if runtime is not None and getattr(runtime, "transcript_log_path", None):
            return Path(runtime.transcript_log_path)

        workspace_dir = resolve_path_value(
            agent_row["workspace_dir"],
            config_dir=self.config_path.parent,
            bridge_home=self.global_config.bridge_home,
        ) or (self.config_path.parent / agent_row["workspace_dir"])
        return workspace_dir / "transcript.jsonl"

    def _metadata_for_agent(
        self,
        agent_row: dict,
        runtime,
        *,
        owner_id: str | None = None,
        primary_session: Mapping[str, Any] | None | object = _PRIMARY_SESSION_UNSET,
    ) -> dict:
        if runtime is not None:
            metadata = dict(runtime.get_runtime_metadata())
        else:
            transcript_path = self._resolve_transcript_path(agent_row, runtime)
            workspace_dir = resolve_path_value(
                agent_row["workspace_dir"],
                config_dir=self.config_path.parent,
                bridge_home=self.global_config.bridge_home,
            ) or (self.config_path.parent / agent_row["workspace_dir"])
            engine = agent_row.get("engine") or agent_row.get(
                "active_backend", "unknown"
            )
            model = agent_row.get("model") or "unknown"
            public_backends: list[dict[str, Any]] = []
            if agent_row.get("type") in {"flex", "limited"}:
                for backend in agent_row.get("allowed_backends", []):
                    public_row = dict(backend)
                    if canonical_backend_engine(backend.get("engine")) == HER_V2_ENGINE:
                        try:
                            target = resolve_v3_target(backend.get("her_v2") or {})
                        except (TypeError, ValueError):
                            target = None
                        public_row = {
                            key: value
                            for key, value in backend.items()
                            if key
                            not in {
                                "engine",
                                "model",
                                "models",
                                "default_model",
                                "effort",
                                "her_v2",
                            }
                        }
                        public_row["engine"] = HER_V3_ENGINE
                        if target is not None:
                            from orchestrator.agent_creation import _provider_profiles

                            options = build_v3_provider_options(
                                agent_row.get("allowed_backends", []),
                                _provider_profiles(self.global_config), target,
                                (backend.get("her_v2") or {}).get("v3_provider_allowlist"),
                            )
                            option = next(
                                (item for item in options if item["engine"] == target.provider),
                                {},
                            )
                            public_row.update(
                                {
                                    "provider": public_model_provider(target.provider),
                                    "model": target.model,
                                    "models": list(option.get("models") or []),
                                    "effort": {
                                        "none": "off",
                                        "zero": "off",
                                    }.get(
                                        str(backend.get("effort") or "").casefold(),
                                        backend.get("effort"),
                                    ),
                                    "efforts": runtime_available_efforts(
                                        target.provider,
                                        target.model,
                                        allowed_backends=agent_row.get("allowed_backends", []),
                                        provider=True,
                                    ),
                                }
                            )
                        if canonical_backend_engine(
                            agent_row.get("active_backend")
                        ) == HER_V2_ENGINE and target is not None:
                            model = target.model
                    else:
                        public_row = backend_model_view(backend)
                    public_backends.append(public_row)
                    if canonical_backend_engine(
                        backend.get("engine")
                    ) == canonical_backend_engine(agent_row.get("active_backend")):
                        if canonical_backend_engine(
                            backend.get("engine")
                        ) != HER_V2_ENGINE:
                            model = backend.get("model") or model
            public_engine = public_backend_engine(engine)
            metadata = {
                "id": agent_row["name"],
                "name": agent_row["name"],
                "display_name": agent_row.get("display_name", agent_row["name"]),
                "emoji": agent_row.get("emoji", "🤖"),
                "engine": public_engine,
                "active_backend": public_backend_engine(
                    agent_row.get("active_backend", engine)
                ),
                "model": model,
                "allowed_backends": public_backends,
                "workspace_dir": str(workspace_dir),
                "transcript_path": str(transcript_path),
                "online": False,
                "status": "offline",
                "type": agent_row.get("type", "unknown"),
                "telegram_connected": False,
                "presentation_status": {
                    "schema_version": 1,
                    "source": "configured_offline_agent",
                    "engine": public_backend_engine(
                        agent_row.get("active_backend") or engine
                    ),
                    "model": model,
                    "effort": None,
                    "think": None,
                    "verbose": None,
                    "commentary": None,
                },
                "channels": {
                    "telegram": False,
                    "workbench": False,
                    "whatsapp": self._is_whatsapp_available(),
                },
            }
        metadata["id"] = agent_row["name"]
        metadata["name"] = agent_row["name"]
        metadata["display_name"] = agent_row.get("display_name", agent_row["name"])
        metadata["emoji"] = agent_row.get("emoji", "🤖")
        metadata["is_active"] = bool(agent_row.get("is_active", True))
        metadata["isActive"] = metadata["is_active"]
        # The roster matches saved grouping seats by this persisted identity.
        # An offline Agent without it degrades to an unverified member, so a
        # missing/offline runtime must publish the same ID its Worker would.
        # The configuration read is a fallback only: online metadata already
        # carries the identity the Worker was started with (Function Worker
        # host projection) and that value wins when the two disagree.
        lifecycle_id = lifecycle_id_from_config(agent_row)
        if lifecycle_id and not metadata.get("agent_lifecycle_id"):
            metadata["agent_lifecycle_id"] = lifecycle_id
        if not metadata["is_active"]:
            metadata["online"] = False
            metadata["status"] = "inactive"
        elif runtime is None and agent_row["name"] in getattr(self.orchestrator, "_startup_tasks", {}):
            metadata["online"] = False
            metadata["status"] = "starting"
        elif runtime is None and (getattr(self.orchestrator, "startup_status", {}) or {}).get("agent_states", {}).get(agent_row["name"]) == "failed":
            metadata["online"] = False
            metadata["status"] = "failed"
            metadata["status_reason"] = (getattr(self.orchestrator, "startup_status", {}) or {}).get("agent_reasons", {}).get(agent_row["name"], "Agent startup failed.")
        elif runtime is None and agent_row["name"] in getattr(
            getattr(self.orchestrator, "agent_lifecycle", None),
            "manually_stopped_agents",
            (),
        ):
            metadata["status"] = "stopped"
        # Worker boot/thread identity is not the PAO Conversation Session.
        # Publish the authenticated owner's current binding so browser caches
        # cannot silently pin Chat to a previously visited Session.
        metadata.pop("frontend_session_id", None)
        metadata.pop("frontend_context_generation", None)
        if owner_id is not None:
            session = primary_session
            if session is _PRIMARY_SESSION_UNSET:
                session = self.session_store.resolve_primary_session(
                    owner_id=owner_id, agent_id=agent_row["name"],
                )
            if session is not None:
                metadata["frontend_session_id"] = session["session_id"]
                metadata["frontend_context_generation"] = int(
                    session["context_generation"]
                )
        return metadata

    def _is_whatsapp_available(self) -> bool:
        if self.orchestrator is None:
            return False
        wa = getattr(self.orchestrator, "whatsapp", None)
        if wa is None:
            return False
        is_connected = getattr(wa, "is_connected", None)
        if callable(is_connected):
            return bool(is_connected())
        return getattr(wa, "_client", None) is not None

    def _bind_session_store_telegram_wakeup(self) -> None:
        register = getattr(
            self.session_store, "register_telegram_delivery_listener", None
        )
        if not callable(register):
            return

        def _on_committed_telegram_task(
            agent_id: str, _event_id: str, _kind: str
        ) -> None:
            loop = self._event_loop
            if loop is None or loop.is_closed():
                try:
                    loop = asyncio.get_running_loop()
                    self._event_loop = loop
                except RuntimeError:
                    loop = None
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(
                        self._notify_agent_telegram_delivery, agent_id
                    )
                    return
                except RuntimeError:
                    pass
            self._notify_agent_telegram_delivery(agent_id)

        register(_on_committed_telegram_task)
        self._telegram_delivery_store_listener = _on_committed_telegram_task

    def _notify_agent_telegram_delivery(self, agent_id: str) -> None:
        target = str(agent_id or "").strip().lower()
        if not target:
            return
        supervisor = getattr(self.orchestrator, "function_workers", None)
        notifier = getattr(supervisor, "notify_telegram_delivery", None)
        if callable(notifier):
            notifier(target)
            return
        from orchestrator.frontend_incremental_delivery import (
            notify_incremental_telegram_delivery,
        )

        for runtime in self._runtime_list():
            if str(getattr(runtime, "name", "") or "").strip().lower() == target:
                notify_incremental_telegram_delivery(runtime)
                return

    def _bind_session_store_frontend_events(self) -> None:
        register = getattr(
            self.session_store, "register_session_change_listener", None
        )
        if not callable(register):
            return

        def _on_committed_session_change(
            agent_id: str, session_id: str, kind: str, run_id: str | None
        ) -> None:
            loop = self._event_loop
            if loop is None or loop.is_closed():
                try:
                    loop = asyncio.get_running_loop()
                    self._event_loop = loop
                except RuntimeError:
                    loop = None
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(
                        self.publish_frontend_session_event,
                        agent_id,
                        session_id,
                        kind,
                        run_id,
                    )
                    return
                except RuntimeError:
                    pass
            self.publish_frontend_session_event(
                agent_id, session_id, kind, run_id
            )

        register(_on_committed_session_change)
        self._frontend_session_store_listener = _on_committed_session_change

    def _session_owner_id(self, session_id: str) -> str | None:
        """Owner of a session, cached; None when unknown (not found)."""
        cached = self._session_owner_cache.get(session_id)
        if cached is not None:
            return cached
        value: str | None = None
        try:
            row = self.session_store.get_session(session_id)
            value = str(row.get("owner_id") or "") or None
        except Exception:
            value = None
        if len(self._session_owner_cache) >= self._session_owner_cache_limit:
            self._session_owner_cache.clear()
        self._session_owner_cache[session_id] = value
        return value

    def publish_frontend_session_event(
        self,
        agent_id: str,
        session_id: str,
        kind: str,
        run_id: str | None = None,
    ) -> None:
        """Broadcast a lightweight post-commit change signal to active SSE clients.

        In governed (Enterprise) profiles each subscriber is bound to the
        authenticated owner and only receives events for sessions that owner
        can see, so owners never receive each other's session metadata.
        """
        if not self._frontend_event_subscribers:
            return
        self._frontend_event_seq += 1
        norm_agent = str(agent_id or "").strip().lower()
        norm_session = str(session_id or "").strip()
        payload = {
            "seq": self._frontend_event_seq,
            "agent_id": norm_agent,
            "session_id": norm_session,
            "kind": str(kind or ""),
            "run_id": str(run_id) if run_id else None,
            "ts": round(time.time(), 3),
        }
        resolved_owner: str | None | bool = False
        for queue, filter_session, filter_agent, owner_scope in tuple(
            self._frontend_event_subscribers
        ):
            if filter_session and norm_session and filter_session != norm_session:
                continue
            if filter_agent and norm_agent and filter_agent != norm_agent:
                continue
            if owner_scope and norm_session:
                if resolved_owner is False:
                    resolved_owner = self._session_owner_id(norm_session)
                if not resolved_owner or resolved_owner != owner_scope:
                    continue
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def close_frontend_event_streams(self) -> None:
        for queue, _fs, _fa, _owner in tuple(self._frontend_event_subscribers):
            while queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def handle_v2_frontend_events_stream(self, request):
        """Read-only SSE change notification stream (zero DB polling)."""
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        if self._event_loop is None:
            self._event_loop = asyncio.get_running_loop()

        filter_session = str(request.query.get("session_id") or "").strip() or None
        filter_agent = str(request.query.get("agent") or "").strip().lower() or None
        keepalive_s = max(
            1.0,
            min(60.0, float(request.query.get("keepalive_s") or 25.0)),
        )

        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        queue: asyncio.Queue = asyncio.Queue(maxsize=64)
        # In governed profiles the authenticated owner scopes this subscription:
        # the stream only receives session events owned by that user. The
        # personal profile has a single owner, so scoping is skipped (None).
        owner_scope = owner if self._is_governed_profile() else None
        sub = (queue, filter_session, filter_agent, owner_scope)
        self._frontend_event_subscribers.add(sub)
        try:
            ready_frame = (
                "event: ready\n"
                f"data: {json.dumps({'ok': True, 'instance_id': getattr(self.global_config, 'instance_id', 'HASHI'), 'seq': self._frontend_event_seq}, separators=(',', ':'))}\n\n"
            )
            await response.write(ready_frame.encode("utf-8"))
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=keepalive_s)
                except asyncio.TimeoutError:
                    await response.write(b": keepalive\n\n")
                    continue
                if event is None:
                    break
                frame = (
                    f"id: {event['seq']}\n"
                    "event: change\n"
                    f"data: {json.dumps(event, separators=(',', ':'))}\n\n"
                )
                await response.write(frame.encode("utf-8"))
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self._frontend_event_subscribers.discard(sub)
            try:
                await response.write_eof()
            except Exception:
                pass
        return response

    async def start(self):
        self._event_loop = asyncio.get_running_loop()
        if getattr(self.global_config, "permission_frontend", None) is not None:
            from orchestrator.permissions.frontend_transition import build_frontend_transition

            self._permission_transition_endpoint = build_frontend_transition(self)
            await self._permission_transition_endpoint.start()
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        bind_host = self._select_bind_host()
        self.bind_host = bind_host
        self.site = web.TCPSite(
            self.runner, bind_host, self.global_config.workbench_port
        )
        await self.site.start()
        sockets = tuple(getattr(getattr(self.site, "_server", None), "sockets", ()) or ())
        self.bound_port = (
            int(sockets[0].getsockname()[1])
            if sockets
            else int(self.global_config.workbench_port)
        )
        self._startup_maintenance_task = asyncio.create_task(
            self._run_startup_maintenance(),
            name="hashi-session-startup-maintenance",
        )
        self._audio_cleanup_task = asyncio.create_task(
            self._audio_cleanup_loop(),
            name="hashi-native-audio-cleanup",
        )
        self._hchat_status_recovery_task = asyncio.create_task(
            self._hchat_status_recovery_loop(),
            name="hashi-hchat-status-recovery",
        )
        self._hchat_status_recovery_event.set()
        self._listener_rebind_lock = asyncio.Lock()
        self._listener_watchdog_task = asyncio.create_task(
            self._listener_watchdog_loop(),
            name="hashi-workbench-listener-watchdog",
        )
        supervision_api = getattr(self, "supervision_api", None)
        self._start_supervision_release_listener(supervision_api)
        try:
            from orchestrator.exchange_config import load_exchange_config

            if load_exchange_config(self.config_path.parent).enabled:
                self._exchange_recovery_task = asyncio.create_task(
                    self._exchange_recovery_loop(),
                    name="hashi-exchange-inbox-recovery",
                )
        except Exception as exc:
            logging.getLogger("HASHI.Workbench.Exchange").warning(
                "Exchange inbox recovery is unavailable (%s)",
                type(exc).__name__,
            )

        # HAL v0.1: start the runtime loop only when a HAL store already
        # exists with enabled rules. No enabled rules => no loop, no polling.
        try:
            from hal.service import _default_store_path, ensure_service

            if _default_store_path(self).exists():
                hal_runtime = ensure_service(self)
                if (
                    hal_runtime is not None
                    and hal_runtime.store.enabled_rule_count() > 0
                ):
                    hal_runtime.start_loop()
        except Exception as exc:
            logging.getLogger("HASHI.Workbench.HAL").warning(
                "HAL runtime unavailable at startup (%s)",
                type(exc).__name__,
            )

    def is_listener_alive(self) -> bool:
        """Return True only while the TCP listening socket is actually open and serving."""
        site = getattr(self, "site", None)
        server = getattr(site, "_server", None)
        if server is None or not server.is_serving():
            return False
        sockets = tuple(getattr(server, "sockets", ()) or ())
        if not sockets:
            return False
        for sock in sockets:
            try:
                if sock.fileno() != -1:
                    return True
            except OSError:
                continue
        return False

    async def ensure_listener_alive(self) -> bool:
        """Rebind the Workbench API TCPSite if Windows ProactorEventLoop closed the listening socket."""
        if self.is_listener_alive():
            return True
        runner = getattr(self, "runner", None)
        if runner is None:
            return False
        lock = getattr(self, "_listener_rebind_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._listener_rebind_lock = lock
        async with lock:
            if self.is_listener_alive():
                return True
            old_site = getattr(self, "site", None)
            if old_site is not None:
                try:
                    await old_site.stop()
                except Exception:
                    pass
            bind_host = getattr(self, "bind_host", None) or self._select_bind_host()
            port = int(getattr(self, "bound_port", 0) or self.global_config.workbench_port)
            new_site = web.TCPSite(runner, bind_host, port)
            try:
                await new_site.start()
            except BaseException:
                try:
                    await new_site.stop()
                except Exception:
                    pass
                raise
            self.site = new_site
            sockets = tuple(getattr(getattr(new_site, "_server", None), "sockets", ()) or ())
            if sockets:
                self.bound_port = int(sockets[0].getsockname()[1])
            logging.getLogger("HASHI.Workbench").warning(
                "Workbench API listener dropped and was automatically rebound on http://%s:%s",
                bind_host,
                self.bound_port,
            )
            return self.is_listener_alive()

    def _start_supervision_release_listener(self, api) -> None:
        """Start this lifecycle's listener without losing a settling one.

        A listener from the previous lifecycle can still be settling a release
        it admitted before the last stop, and it holds the pipe name.  This
        start therefore keeps the retiring thread and its stop event untouched
        (each lifecycle owns its own event), records it as `settling` until it
        exits. The new listener can wait for the pipe name while that release
        settles.
        """

        previous = getattr(self, "_supervision_release_thread", None)
        if previous is not None and previous.is_alive():
            self._note_settling_release(previous)
        stop = threading.Event()
        thread = (
            threading.Thread(
                target=self._serve_supervision_releases,
                args=(api, stop),
                name="hashi-supervision-release-pipe",
                daemon=True,
            )
            if api is not None
            else None
        )
        self._supervision_release_stop = stop
        self._supervision_release_thread = thread
        if thread is not None:
            thread.start()

    def _note_settling_release(self, thread: threading.Thread) -> None:
        """Record an admitted release still settling, until its listener exits."""

        if getattr(self, "_supervision_release_settling", None) is thread:
            return
        self._supervision_release_settling = thread
        threading.Thread(
            target=self._clear_settling_release,
            args=(thread,),
            name="hashi-supervision-release-settling",
            daemon=True,
        ).start()

    def _clear_settling_release(self, thread: threading.Thread) -> None:
        thread.join()
        if getattr(self, "_supervision_release_settling", None) is thread:
            self._supervision_release_settling = None

    def supervision_release_status(self) -> dict:
        """Whether this process can serve an owner release right now."""

        thread = getattr(self, "_supervision_release_thread", None)
        return {
            "listening": bool(thread is not None and thread.is_alive()),
            "settling": getattr(self, "_supervision_release_settling", None)
            is not None,
        }

    def _serve_supervision_releases(self, api, stop) -> None:
        """Answer a device owner's release request while this process holds the lock.

        The holder keeps the Supervision documents open, so the owner's own
        command cannot write them: it asks over the local pipe and this process
        performs the write.  The caller is identified by the operating system for
        the process at the other end of that pipe, so a request cannot describe
        itself as the device owner.  Platforms that need no release server return
        immediately, so nothing idles there.
        """

        try:
            api.service.serve_release_requests(stop=stop)
        except Exception:  # a stopped server must not take the API down with it
            logging.getLogger("HASHI.Workbench.Supervision").warning(
                "Supervision release server stopped", exc_info=True
            )

    async def _listener_watchdog_loop(self) -> None:
        """Guard against silent listening-socket closure (e.g. Windows AcceptEx OSError)."""
        log = logging.getLogger("HASHI.Workbench")
        try:
            while True:
                await asyncio.sleep(2.0)
                if not self.is_listener_alive():
                    try:
                        await self.ensure_listener_alive()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning(
                            "Workbench API listener recovery attempt failed (%s: %s)",
                            type(exc).__name__,
                            exc,
                        )
        except asyncio.CancelledError:
            return

    def _exchange_ingress_service(self):
        if self._exchange_ingress is None:
            from orchestrator.exchange_config import load_exchange_config
            from orchestrator.exchange_ingress import (
                ExchangeIngressPermissionError,
                ExchangeIngressService,
            )

            config = load_exchange_config(self.config_path.parent)
            if not config.enabled:
                raise ExchangeIngressPermissionError("Exchange is disabled")
            self._exchange_ingress = ExchangeIngressService(
                hashi_root=self.config_path.parent,
                runtime_map=self._runtime_map,
                session_store=self.session_store,
            )
        return self._exchange_ingress

    async def _get_exchange_ingress_service(self):
        if self._exchange_ingress is not None:
            return self._exchange_ingress
        task = getattr(self, "_exchange_ingress_start", None)
        if task is None:
            task = asyncio.create_task(asyncio.to_thread(self._exchange_ingress_service))
            self._exchange_ingress_start = task
            # Observe errors even if the only HTTP waiter was cancelled.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and getattr(self, "_exchange_ingress_start", None) is task:
                self._exchange_ingress_start = None

    @staticmethod
    def _exchange_error_response(exc):
        from orchestrator.exchange_ingress import ExchangeIngressError

        if isinstance(exc, ExchangeIngressError):
            return web.json_response(
                {"ok": False, "code": exc.code, "error": str(exc)},
                status=exc.status,
            )
        if isinstance(exc, (ValueError, json.JSONDecodeError)):
            return web.json_response(
                {
                    "ok": False,
                    "code": "INVALID_MESSAGE",
                    "error": "Invalid Exchange ingress request",
                },
                status=400,
            )
        return web.json_response(
            {
                "ok": False,
                "code": "RECIPIENT_UNAVAILABLE",
                "error": "Exchange ingress is unavailable",
            },
            status=503,
        )

    async def _exchange_request_payload(self, request):
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("Exchange ingress payload must be an object")
        prompt = payload.get("prompt")
        evidence = payload.get("connector_evidence")
        if not isinstance(prompt, str) or not prompt:
            raise ValueError("Exchange ingress prompt is required")
        if not isinstance(evidence, Mapping):
            raise ValueError("Exchange connector evidence is required")
        return prompt, evidence

    async def handle_exchange_accept(self, request):
        """Persist a signed delivery before the Remote client emits its ACK."""

        try:
            prompt, evidence = await self._exchange_request_payload(request)
            record = await (await self._get_exchange_ingress_service()).accept_async(
                evidence=evidence,
                prompt=prompt,
            )
            return web.json_response(
                {
                    "ok": True,
                    "state": "accepted",
                    "inbox_key": record.inbox_key,
                    "replayed": record.replayed,
                }
            )
        except (ValueError, json.JSONDecodeError) as exc:
            return self._exchange_error_response(exc)

    async def handle_exchange_schedule(self, request):
        """Schedule only after the Exchange client has emitted delivered ACK."""

        try:
            prompt, evidence = await self._exchange_request_payload(request)
            record = await (await self._get_exchange_ingress_service()).schedule(
                evidence=evidence,
                prompt=prompt,
            )
            return web.json_response(
                {
                    "ok": True,
                    "state": record.state,
                    "inbox_key": record.inbox_key,
                    "request_id": record.request_id,
                    "run_id": record.run_id,
                    "session_id": record.session_id,
                    "message_id": record.message_id,
                }
            )
        except (ValueError, json.JSONDecodeError) as exc:
            return self._exchange_error_response(exc)

    async def _run_startup_maintenance(self) -> None:
        try:
            await self.live_voice_manager.start()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Deferred Live Voice recovery failed (%s)",
                type(exc).__name__,
            )
        if self._reconcile_session_runs:
            try:
                self.reconciled_session_runs = await asyncio.to_thread(
                    self.session_store.reconcile_incomplete_runs
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Deferred startup maintenance failed "
                    "(reconcile_incomplete_runs: %s)",
                    type(exc).__name__,
                )
        operations = (
            self.session_store.run_deferred_maintenance,
            self.session_store.cleanup_attachments,
            self.session_store.cleanup_audio_assets,
        )
        for operation in operations:
            try:
                await asyncio.to_thread(operation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Deferred startup maintenance failed (%s: %s)",
                    operation.__name__,
                    type(exc).__name__,
                )

    async def _exchange_recovery_loop(self) -> None:
        while True:
            try:
                await (await self._get_exchange_ingress_service()).recover_pending(
                    recover_scheduled=True
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.getLogger("HASHI.Workbench.Exchange").warning(
                    "Exchange inbox recovery failed (%s)",
                    type(exc).__name__,
                )
            await asyncio.sleep(_MAINTENANCE_FALLBACK_SECONDS)

    async def _notify_hchat_confirmation_status(self, record: Mapping) -> bool:
        payload = record.get("payload") or {}
        notification = (
            payload.get("status_notification")
            if isinstance(payload, Mapping)
            else None
        )
        if not isinstance(notification, Mapping):
            return False
        state = str(record.get("state") or "").strip().lower()
        status = {
            "awaiting_confirmation": "awaiting_confirmation",
            "confirming": "awaiting_confirmation",
            "confirmed": (
                "displayed"
                if str(record.get("message_kind") or "") == "hchat_reply"
                else "executed"
            ),
            "discarded": "discarded",
            "expired": "confirmation_expired",
            "superseded": "confirmation_superseded",
        }.get(state)
        if status is None:
            return False
        display_metadata = record.get("display_metadata") or {}
        if not isinstance(display_metadata, Mapping):
            display_metadata = {}
        sent_statuses = {
            str(value).strip().lower()
            for value in (
                display_metadata.get("sender_delivery_statuses") or ()
            )
            if str(value).strip()
        }
        legacy_status = str(
            display_metadata.get("sender_delivery_status") or ""
        ).strip().lower()
        if legacy_status:
            sent_statuses.add(legacy_status)
        if status in sent_statuses:
            if status != "awaiting_confirmation" and not bool(
                display_metadata.get("sender_delivery_status_complete")
            ):
                self.ingress_confirmation.update_display_metadata(
                    confirmation_id=str(record.get("confirmation_id") or ""),
                    owner_id=str(record.get("owner_id") or ""),
                    updates={"sender_delivery_status_complete": True},
                )
            return True

        from orchestrator.hchat_delivery_status import (
            default_hchat_conversation_id,
            delivery_status_message_id,
            encode_delivery_status,
        )
        from tools.hchat_send import send_hchat

        original_message_id = str(
            record.get("source_message_id") or ""
        ).strip()
        to_agent = str(notification.get("to_agent") or "").strip().casefold()
        target_instance = str(
            notification.get("target_instance") or ""
        ).strip().upper()
        from_agent = str(
            notification.get("from_agent") or record.get("agent_id") or ""
        ).strip().casefold()
        source_instance = str(
            notification.get("source_instance")
            or getattr(self.global_config, "instance_id", "")
            or ""
        ).strip().upper()
        if not all(
            (
                original_message_id,
                to_agent,
                target_instance,
                from_agent,
                source_instance,
            )
        ):
            return False
        message_id = delivery_status_message_id(original_message_id, status)
        reason = {
            "confirmation_expired": "confirmation_timeout_15m",
            "confirmation_superseded": "session_context_advanced",
        }.get(status)
        status_text = encode_delivery_status(
            original_message_id=original_message_id,
            state=status,
            reason=reason,
        )
        delivered = await asyncio.to_thread(
            send_hchat,
            to_agent,
            from_agent,
            status_text,
            target_instance,
            source_instance=source_instance,
            message_id=message_id,
            conversation_id=str(notification.get("conversation_id") or "").strip()
            or default_hchat_conversation_id(original_message_id),
            message_type="delivery_status",
            in_reply_to=original_message_id,
            originated_at=str(
                record.get("decided_at")
                or record.get("updated_at")
                or self.ingress_confirmation._now_iso()
            ),
            idempotency_key=f"hchat:{message_id}",
        )
        if not delivered:
            return False
        self.ingress_confirmation.update_display_metadata(
            confirmation_id=str(record.get("confirmation_id") or ""),
            owner_id=str(record.get("owner_id") or ""),
            updates={
                "sender_delivery_status": status,
                "sender_delivery_status_message_id": message_id,
                "sender_delivery_statuses": sorted(sent_statuses | {status}),
                **(
                    {"sender_delivery_status_complete": True}
                    if status != "awaiting_confirmation"
                    else {}
                ),
            },
        )
        return True

    async def _hchat_status_recovery_loop(self) -> None:
        while True:
            self._hchat_status_recovery_event.clear()
            try:
                for record in self.ingress_confirmation.list_hchat_status_candidates():
                    try:
                        await self._notify_hchat_confirmation_status(record)
                    except Exception as exc:
                        logging.getLogger("HASHI.Workbench.HChatStatus").warning(
                            "HChat sender status deferred (%s)",
                            type(exc).__name__,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.getLogger("HASHI.Workbench.HChatStatus").warning(
                    "HChat sender status recovery failed (%s)",
                    type(exc).__name__,
                )
            try:
                await asyncio.wait_for(
                    self._hchat_status_recovery_event.wait(),
                    timeout=_MAINTENANCE_FALLBACK_SECONDS,
                )
            except asyncio.TimeoutError:
                pass

    async def _audio_cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(_MAINTENANCE_FALLBACK_SECONDS)
            try:
                await asyncio.to_thread(self.session_store.cleanup_attachments)
                await asyncio.to_thread(self.session_store.cleanup_audio_assets)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.getLogger("HASHI.Workbench.AudioCleanup").warning(
                    "Native audio cleanup failed: %s", type(exc).__name__
                )

    def _select_bind_host(self) -> str:
        return select_service_bind_host(
            getattr(self.global_config, "api_host", None)
        )

    async def shutdown(self):
        release_server = getattr(self, "_supervision_release_thread", None)
        release_stop = getattr(self, "_supervision_release_stop", None)
        if release_stop is not None:
            release_stop.set()
        await self.telegram_activation.close()
        permission_endpoint = getattr(self, "_permission_transition_endpoint", None)
        if permission_endpoint is not None:
            await permission_endpoint.close()
        if self._device_capability_topology_task is not None:
            self._device_capability_topology_task.cancel()
            await asyncio.gather(
                self._device_capability_topology_task, return_exceptions=True
            )
            self._device_capability_topology_task = None
        if self._startup_maintenance_task is not None:
            self._startup_maintenance_task.cancel()
            await asyncio.gather(
                self._startup_maintenance_task, return_exceptions=True
            )
            self._startup_maintenance_task = None
        if self._hchat_status_recovery_task is not None:
            self._hchat_status_recovery_task.cancel()
            await asyncio.gather(
                self._hchat_status_recovery_task, return_exceptions=True
            )
            self._hchat_status_recovery_task = None
        if self._exchange_recovery_task is not None:
            self._exchange_recovery_task.cancel()
            await asyncio.gather(
                self._exchange_recovery_task, return_exceptions=True
            )
            self._exchange_recovery_task = None
        listener_watchdog = getattr(self, "_listener_watchdog_task", None)
        if listener_watchdog is not None:
            listener_watchdog.cancel()
            await asyncio.gather(listener_watchdog, return_exceptions=True)
            self._listener_watchdog_task = None
        if self._audio_cleanup_task is not None:
            self._audio_cleanup_task.cancel()
            await asyncio.gather(
                self._audio_cleanup_task, return_exceptions=True
            )
            self._audio_cleanup_task = None
        for task in tuple(self._audio_transcript_tasks):
            task.cancel()
        if self._audio_transcript_tasks:
            await asyncio.gather(
                *self._audio_transcript_tasks, return_exceptions=True
            )
            self._audio_transcript_tasks.clear()
        if hasattr(self, "live_voice_manager"):
            await self.live_voice_manager.shutdown()
        if self.runner:
            await self.runner.cleanup()
        transfer_store = getattr(self, "transfer_store", None)
        close_transfer_store = getattr(transfer_store, "close", None)
        if callable(close_transfer_store):
            await asyncio.to_thread(close_transfer_store)
        if release_server is not None:
            # Close the frontend before draining the admitted local release.
            # A replacement can bind while its release pipe waits for ownership.
            try:
                await asyncio.to_thread(release_server.join)
            except asyncio.CancelledError:
                if release_server.is_alive():
                    self._note_settling_release(release_server)
                raise
            if self._supervision_release_thread is release_server:
                self._supervision_release_thread = None

    async def handle_auth_login(self, request):
        if not self._is_governed_profile() and getattr(self, "permission_control", None) is not None:
            from orchestrator.permissions.frontend_auth import handle

            return await handle(self, request, "login")
        if not self._is_governed_profile():
            return web.json_response(
                {
                    "ok": False,
                    "error": "session login is only enabled for team/enterprise deployment profiles",
                },
                status=404,
            )
        if self.identity_service is None:
            return web.json_response(
                {"ok": False, "error": "identity service unavailable"}, status=503
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        email = str(payload.get("email") or "").strip()
        password = str(payload.get("password") or "")
        if not org_id or not email or not password:
            return web.json_response(
                {"ok": False, "error": "org_id, email, and password are required"},
                status=400,
            )

        user = self.identity_service.authenticate_user(
            org_id=org_id, email=email, password=password
        )
        if user is None:
            self._append_enterprise_audit(
                event_type="auth",
                action="login",
                status="failed",
                actor_id=email,
                context={"org_id": org_id},
            )
            return web.json_response(
                {"ok": False, "error": "invalid credentials"}, status=401
            )
        session = self.identity_service.create_session(user_id=user.id)
        self._append_enterprise_audit(
            event_type="auth",
            action="login",
            status="success",
            actor_id=user.id,
            context={"org_id": org_id},
        )
        return web.json_response(
            {
                "ok": True,
                "session": {
                    "token": session.token,
                    "expires_at": session.expires_at,
                },
                "user": self._enterprise_user_payload(user),
            }
        )

    async def handle_auth_logout(self, request):
        if not self._is_governed_profile() and getattr(self, "permission_control", None) is not None:
            from orchestrator.permissions.frontend_auth import handle

            return await handle(self, request, "logout")
        if not self._is_governed_profile():
            return web.json_response({"ok": True})
        if self.identity_service is None:
            return web.json_response(
                {"ok": False, "error": "identity service unavailable"}, status=503
            )
        token = self._bearer_token_from_request(request)
        user = self.identity_service.get_session_user(token) if token else None
        revoked = self.identity_service.revoke_session(token) if token else False
        self._append_enterprise_audit(
            event_type="auth",
            action="logout",
            status="success" if revoked else "noop",
            actor_id=user.id if user else None,
        )
        return web.json_response({"ok": True, "revoked": revoked})

    async def handle_auth_me(self, request):
        if not self._is_governed_profile() and getattr(self, "permission_control", None) is not None:
            from orchestrator.permissions.frontend_auth import handle

            return await handle(self, request, "me")
        if not self._is_governed_profile():
            return web.json_response(
                {"ok": True, "profile": "personal", "user": {"role": "owner"}}
            )
        user = self._enterprise_user_from_request(request)
        if user is None:
            return web.json_response(
                {"ok": False, "error": "not authenticated"}, status=401
            )
        return web.json_response(
            {
                "ok": True,
                "profile": "enterprise",
                "user": self._enterprise_user_payload(user),
            }
        )

    async def handle_auth_providers(self, request):
        configured = getattr(self.global_config, "enterprise_auth_providers", []) or []
        providers = load_auth_providers(
            configured if self._is_governed_profile() else []
        )
        return web.json_response(
            {
                "ok": True,
                "profile": str(
                    getattr(self.global_config, "deployment_profile", "personal")
                    or "personal"
                ),
                "providers": [provider.public_payload() for provider in providers],
            }
        )

    async def handle_auth_oidc_start(self, request):
        if not self._is_governed_profile():
            return web.json_response(
                {
                    "ok": False,
                    "error": "OIDC login is only enabled for governed profiles",
                },
                status=404,
            )
        provider_id = str(request.match_info.get("provider_id") or "").strip()
        redirect_uri = str(
            (getattr(request, "query", {}) or {}).get("redirect_uri") or ""
        ).strip()
        providers = load_auth_providers(
            getattr(self.global_config, "enterprise_auth_providers", []) or []
        )
        provider = next((item for item in providers if item.id == provider_id), None)
        if provider is None:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_start",
                status="failed",
                actor_id=provider_id,
                context={"error": "provider not found"},
            )
            return web.json_response(
                {"ok": False, "error": "OIDC provider not found"}, status=404
            )
        try:
            start = build_oidc_authorization_start(provider, redirect_uri=redirect_uri)
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_start",
                status="failed",
                actor_id=provider_id,
                context={"provider_id": provider_id, "error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._pending_oidc_flows[start.state] = start
        self._append_enterprise_audit(
            event_type="auth",
            action="oidc_start",
            status="success",
            actor_id=provider_id,
            context={"provider_id": provider_id, "expires_at": start.expires_at},
        )
        return web.json_response({"ok": True, "oidc": start.public_payload()})

    async def handle_auth_oidc_callback(self, request):
        if not self._is_governed_profile():
            return web.json_response(
                {
                    "ok": False,
                    "error": "OIDC login is only enabled for governed profiles",
                },
                status=404,
            )
        provider_id = str(request.match_info.get("provider_id") or "").strip()
        query = getattr(request, "query", {}) or {}
        state = str(query.get("state") or "").strip()
        code = str(query.get("code") or "").strip()
        provider_error = str(query.get("error") or "").strip()
        if provider_error:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="failed",
                actor_id=provider_id,
                context={
                    "provider_id": provider_id,
                    "error": provider_error,
                    "error_description": str(
                        query.get("error_description") or ""
                    ).strip()
                    or None,
                },
            )
            return web.json_response({"ok": False, "error": provider_error}, status=400)
        if not state:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="failed",
                actor_id=provider_id,
                context={"provider_id": provider_id, "error": "missing state"},
            )
            return web.json_response(
                {"ok": False, "error": "state is required"}, status=400
            )
        flow = self._pending_oidc_flows.get(state)
        if flow is None:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="failed",
                actor_id=provider_id,
                context={"provider_id": provider_id, "error": "invalid state"},
            )
            return web.json_response(
                {"ok": False, "error": "invalid OIDC state"}, status=400
            )
        if getattr(flow, "provider_id", None) != provider_id:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="failed",
                actor_id=provider_id,
                context={
                    "provider_id": provider_id,
                    "expected_provider_id": getattr(flow, "provider_id", None),
                    "error": "provider mismatch",
                },
            )
            return web.json_response(
                {"ok": False, "error": "OIDC provider mismatch"}, status=400
            )
        if not code:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="failed",
                actor_id=provider_id,
                context={"provider_id": provider_id, "error": "missing code"},
            )
            return web.json_response(
                {"ok": False, "error": "authorization code is required"}, status=400
            )
        providers = load_auth_providers(
            getattr(self.global_config, "enterprise_auth_providers", []) or []
        )
        provider = next((item for item in providers if item.id == provider_id), None)
        if provider is None:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="failed",
                actor_id=provider_id,
                context={"provider_id": provider_id, "error": "provider not found"},
            )
            return web.json_response(
                {"ok": False, "error": "OIDC provider not found"}, status=404
            )
        try:
            exchange = build_oidc_token_exchange_request(provider, flow, code=code)
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="failed",
                actor_id=provider_id,
                context={"provider_id": provider_id, "error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._pending_oidc_flows.pop(state, None)
        exchange_payload = exchange.public_payload()
        if bool(getattr(self.global_config, "enterprise_oidc_complete_login", False)):
            try:
                token_response = exchange_oidc_authorization_code(
                    exchange,
                    transport=self._oidc_token_transport,
                )
                jwks = self._oidc_jwks_cache.get(
                    provider,
                    fetcher=lambda selected_provider: fetch_oidc_jwks(
                        selected_provider,
                        transport=self._oidc_jwks_transport,
                    ),
                )
                validated = verify_oidc_id_token(
                    provider, flow, token_response.id_token, jwks
                )
                org_id = str(
                    getattr(self.global_config, "organization_id", "") or ""
                ).strip()
                mapped = map_oidc_claims(
                    provider_id=provider.id, org_id=org_id, claims=validated.claims
                )
                default_project_id = (
                    f"{org_id}-default"
                    if org_id and self.identity_service.get_project(f"{org_id}-default")
                    else None
                )
                completion = complete_oidc_session(
                    identity_service=self.identity_service,
                    mapped_identity=mapped,
                    default_project_id=default_project_id,
                )
            except Exception as exc:
                self._append_enterprise_audit(
                    event_type="auth",
                    action="oidc_callback",
                    status="failed",
                    actor_id=provider_id,
                    context={
                        "provider_id": provider_id,
                        "state_validated": True,
                        "token_exchange": "failed",
                        "error": str(exc),
                    },
                )
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
            self._append_enterprise_audit(
                event_type="auth",
                action="oidc_callback",
                status="success",
                actor_id=completion.user.id,
                context={
                    "provider_id": provider_id,
                    "state_validated": True,
                    "token_exchange": "completed",
                    "user_created": completion.user_created,
                    "default_project_id": completion.default_project_id,
                },
            )
            return web.json_response(
                {
                    "ok": True,
                    "oidc": {
                        "provider_id": provider_id,
                        "state": state,
                        "code_received": True,
                        "token_exchange": "completed",
                        "token_response": token_response.public_payload(),
                    },
                    **completion.public_payload(),
                }
            )
        self._append_enterprise_audit(
            event_type="auth",
            action="oidc_callback",
            status="validated",
            actor_id=provider_id,
            context={
                "provider_id": provider_id,
                "state_validated": True,
                "token_exchange": "prepared",
                "token_endpoint": exchange.token_endpoint,
            },
        )
        return web.json_response(
            {
                "ok": True,
                "oidc": {
                    "provider_id": provider_id,
                    "state": state,
                    "code_received": True,
                    "token_exchange": "prepared",
                    "token_exchange_request": exchange_payload,
                },
            }
        )

    async def handle_auth_saml_start(self, request):
        if not self._is_governed_profile():
            return web.json_response(
                {
                    "ok": False,
                    "error": "SAML login is only enabled for governed profiles",
                },
                status=404,
            )
        provider_id = str(
            getattr(request, "match_info", {}).get("provider_id") or ""
        ).strip()
        providers = load_auth_providers(
            getattr(self.global_config, "enterprise_auth_providers", []) or []
        )
        provider = next((item for item in providers if item.id == provider_id), None)
        if provider is None:
            self._append_enterprise_audit(
                event_type="auth",
                action="saml_start",
                status="failed",
                actor_id=provider_id,
                context={"error": "provider_not_found"},
            )
            return web.json_response(
                {"ok": False, "error": "SAML provider not found"}, status=404
            )
        try:
            start = build_saml_authn_start(provider)
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="auth",
                action="saml_start",
                status="failed",
                actor_id=provider_id,
                context={"error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._pending_saml_flows[start.state] = start
        self._append_enterprise_audit(
            event_type="auth",
            action="saml_start",
            status="success",
            actor_id=provider_id,
            context={
                "provider_id": provider_id,
                "binding": start.binding,
                "request_id": start.request_id,
            },
        )
        return web.json_response({"ok": True, "saml": start.public_payload()})

    async def handle_auth_saml_callback(self, request):
        if not self._is_governed_profile():
            return web.json_response(
                {
                    "ok": False,
                    "error": "SAML login is only enabled for governed profiles",
                },
                status=404,
            )
        provider_id = str(
            getattr(request, "match_info", {}).get("provider_id") or ""
        ).strip()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        state = str(payload.get("RelayState") or payload.get("state") or "").strip()
        flow = self._pending_saml_flows.get(state)
        if flow is None:
            self._append_enterprise_audit(
                event_type="auth",
                action="saml_callback",
                status="failed",
                actor_id=provider_id,
                context={"error": "invalid_state"},
            )
            return web.json_response(
                {"ok": False, "error": "invalid SAML state"}, status=400
            )
        if getattr(flow, "provider_id", None) != provider_id:
            self._append_enterprise_audit(
                event_type="auth",
                action="saml_callback",
                status="failed",
                actor_id=provider_id,
                context={"error": "provider_mismatch"},
            )
            return web.json_response(
                {"ok": False, "error": "SAML provider mismatch"}, status=400
            )
        providers = load_auth_providers(
            getattr(self.global_config, "enterprise_auth_providers", []) or []
        )
        provider = next((item for item in providers if item.id == provider_id), None)
        if provider is None:
            return web.json_response(
                {"ok": False, "error": "SAML provider not found"}, status=404
            )
        assertion_xml = _saml_assertion_xml_from_payload(payload)
        signature_verified = False
        try:
            if self._saml_assertion_verifier is not None:
                verified = self._saml_assertion_verifier(
                    provider, assertion_xml, payload
                )
                if isinstance(verified, tuple):
                    assertion_xml, signature_verified = verified
                else:
                    signature_verified = bool(verified)
            elif getattr(
                self.global_config,
                "enterprise_saml_allow_preverified_assertions",
                False,
            ):
                signature_verified = bool(payload.get("signature_verified")) and bool(
                    getattr(
                        self.global_config,
                        "enterprise_saml_allow_preverified_assertions",
                        False,
                    )
                )
            else:
                signature_verified = verify_saml_assertion_signature(
                    assertion_xml, provider
                )
            claims = validate_saml_assertion(
                assertion_xml,
                expected_issuer=flow.idp_entity_id,
                expected_audience=flow.sp_entity_id,
                signature_verified=signature_verified,
            )
            org_id = str(
                getattr(self.global_config, "organization_id", "") or ""
            ).strip()
            default_project_id = (
                str(
                    provider.config.get("default_project_id") or f"{org_id}-default"
                ).strip()
                or None
            )
            user, created = self.identity_service.upsert_oidc_user(
                org_id=org_id,
                email=claims.email,
                display_name=claims.display_name,
                default_project_id=default_project_id,
            )
            session = self.identity_service.create_session(user_id=user.id)
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="auth",
                action="saml_callback",
                status="failed",
                actor_id=provider_id,
                context={"error": str(exc), "state_validated": True},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._pending_saml_flows.pop(state, None)
        self._append_enterprise_audit(
            event_type="auth",
            action="saml_callback",
            status="success",
            actor_id=user.id,
            context={
                "provider_id": provider_id,
                "request_id": flow.request_id,
                "user_created": created,
                "signature_verified": signature_verified,
            },
        )
        return web.json_response(
            {
                "ok": True,
                "saml": {
                    "provider_id": provider_id,
                    "state": state,
                    "request_id": flow.request_id,
                    "signature_verified": signature_verified,
                },
                "user": self._enterprise_user_payload(user),
                "session": {"token": session.token, "expires_at": session.expires_at},
            }
        )

    def _enterprise_user_payload(self, user) -> dict:
        memberships = (
            self.identity_service.list_project_memberships(user_id=user.id)
            if self.identity_service is not None
            else []
        )
        return {
            "id": user.id,
            "org_id": user.org_id,
            "email": user.email,
            "display_name": user.display_name,
            "status": user.status,
            "memberships": memberships,
        }

    def _enterprise_project_payload(self, project) -> dict:
        return {
            "id": project.id,
            "org_id": project.org_id,
            "name": project.name,
            "workspace_root": project.workspace_root,
            "created_at": project.created_at,
        }

    def _enterprise_api_token_payload(
        self, token, *, include_plaintext: bool = False
    ) -> dict:
        payload = {
            "id": token.id,
            "user_id": token.user_id,
            "scopes": list(token.scopes),
            "expires_at": token.expires_at,
            "created_at": token.created_at,
            "revoked_at": token.revoked_at,
        }
        if include_plaintext:
            payload["token"] = token.token
        return payload

    def _enterprise_channel_payload(
        self, channel, *, include_bindings: bool = True
    ) -> dict:
        bindings = []
        if include_bindings and self.channel_registry is not None:
            bindings = [
                {
                    "channel_id": binding.channel_id,
                    "scope_type": binding.scope_type,
                    "scope_id": binding.scope_id,
                    "permission": binding.permission,
                    "created_at": binding.created_at,
                }
                for binding in self.channel_registry.list_bindings(
                    channel_id=channel.id
                )
            ]
        return {
            "id": channel.id,
            "org_id": channel.org_id,
            "type": channel.type,
            "display_name": channel.display_name,
            "enabled": channel.enabled,
            "risk_tier": channel.risk_tier,
            "created_at": channel.created_at,
            "updated_at": channel.updated_at,
            "bindings": bindings,
        }

    def _enterprise_connector_credential_payload(self, credential) -> dict:
        return {
            "id": credential.id,
            "org_id": credential.org_id,
            "connector_type": credential.connector_type,
            "display_name": credential.display_name,
            "secret_ref": credential.secret_ref,
            "scopes": list(credential.scopes),
            "status": credential.status,
            "created_at": credential.created_at,
            "revoked_at": credential.revoked_at,
        }

    def _enterprise_approval_payload(self, approval) -> dict:
        return {
            "id": approval.id,
            "org_id": approval.org_id,
            "actor_id": approval.actor_id,
            "action": approval.action,
            "resource": approval.resource,
            "status": approval.status,
            "rule_id": approval.rule_id,
            "reason": approval.reason,
            "context": approval.context,
            "created_at": approval.created_at,
            "decided_by": approval.decided_by,
            "decided_at": approval.decided_at,
            "decision_reason": approval.decision_reason,
        }

    def _enterprise_policy_rule_payload(self, rule) -> dict:
        return {
            "id": rule.id,
            "org_id": rule.org_id,
            "scope_type": rule.scope_type,
            "scope_id": rule.scope_id,
            "action": rule.action,
            "resource": rule.resource,
            "effect": rule.effect.value,
            "conditions": rule.conditions,
            "priority": rule.priority,
            "created_at": rule.created_at,
        }

    def _enterprise_admin_error_response(self, request):
        if not self._is_governed_profile():
            return web.json_response(
                {"ok": False, "error": "enterprise API requires governed profile"},
                status=404,
            )
        if self.identity_service is None:
            return web.json_response(
                {"ok": False, "error": "identity service unavailable"}, status=503
            )
        if not self._check_admin_auth(request):
            self._append_enterprise_audit(
                event_type="admin_api",
                action="admin_auth",
                status="denied",
                context={"path": getattr(request, "path", "")},
            )
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        return None

    def _enterprise_audit_read_error_response(self, request):
        if not self._is_governed_profile():
            return web.json_response(
                {"ok": False, "error": "enterprise API requires governed profile"},
                status=404,
            )
        if self.identity_service is None:
            return web.json_response(
                {"ok": False, "error": "identity service unavailable"}, status=503
            )
        user = self._enterprise_user_from_request(request)
        if user is None or not self._enterprise_user_has_audit_reader_role(user.id):
            self._append_enterprise_audit(
                event_type="admin_api",
                action="audit_read_auth",
                status="denied",
                actor_id=user.id if user else None,
                context={"path": getattr(request, "path", "")},
            )
            return web.json_response(
                {"ok": False, "error": "audit read auth failed"}, status=403
            )
        return None

    async def handle_enterprise_users(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        users = [
            self._enterprise_user_payload(user)
            for user in self.identity_service.list_users(org_id=org_id)
        ]
        return web.json_response({"ok": True, "users": users})

    async def handle_enterprise_users_create(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        email = str(payload.get("email") or "").strip()
        display_name = str(payload.get("display_name") or "").strip()
        password = str(payload.get("password") or "")
        if not org_id or not email or not display_name or not password:
            return web.json_response(
                {
                    "ok": False,
                    "error": "org_id, email, display_name, and password are required",
                },
                status=400,
            )
        try:
            user = self.identity_service.create_user(
                org_id=org_id,
                email=email,
                display_name=display_name,
                password=password,
                user_id=payload.get("user_id"),
            )
            project_id = str(payload.get("project_id") or "").strip()
            role = str(payload.get("role") or "").strip()
            if project_id and role:
                self.identity_service.assign_project_role(
                    user_id=user.id, project_id=project_id, role=role
                )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="user_create",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="user_create",
            status="success",
            actor_id=actor.id if actor else None,
            context={"target_user_id": user.id, "org_id": org_id},
        )
        return web.json_response(
            {"ok": True, "user": self._enterprise_user_payload(user)}, status=201
        )

    async def handle_enterprise_scim_users_upsert(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        scim_payload = (
            payload.get("scim") if isinstance(payload.get("scim"), dict) else payload
        )
        default_project_id = (
            str(payload.get("default_project_id") or "").strip() or None
        )
        default_role = (
            str(payload.get("default_role") or "").strip() or "individual_user"
        )
        try:
            result = ScimProvisioningService(self.identity_service).upsert_user(
                org_id=org_id,
                payload=scim_payload,
                default_project_id=default_project_id,
                default_role=default_role,
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="scim_user_upsert",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc), "org_id": org_id},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="scim_user_upsert",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "target_user_id": result.user.id,
                "org_id": org_id,
                "created": result.created,
                "provisioning_action": result.action,
                "external_id": result.external_id,
            },
        )
        return web.json_response(
            {
                "ok": True,
                "scim": result.to_dict(),
                "user": self._enterprise_user_payload(result.user),
            },
            status=201 if result.created else 200,
        )

    async def handle_enterprise_scim_users_deactivate(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        user_name = str(payload.get("userName") or payload.get("email") or "").strip()
        if not user_name:
            return web.json_response(
                {"ok": False, "error": "userName or email is required"}, status=400
            )
        try:
            result = ScimProvisioningService(self.identity_service).deactivate_user(
                org_id=org_id, user_name=user_name
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="scim_user_deactivate",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc), "org_id": org_id},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="scim_user_deactivate",
            status="success",
            actor_id=actor.id if actor else None,
            context={"target_user_id": result.user.id, "org_id": org_id},
        )
        return web.json_response(
            {
                "ok": True,
                "scim": result.to_dict(),
                "user": self._enterprise_user_payload(result.user),
            }
        )

    async def handle_enterprise_scim_v2_users_list(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        query = getattr(request, "query", {}) or {}
        org_id = str(
            query.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        filter_expression = str(query.get("filter") or "").strip() or None
        try:
            start_index = max(1, int(str(query.get("startIndex") or "1")))
            count = max(0, min(500, int(str(query.get("count") or "100"))))
            payload = ScimProvisioningService(
                self.identity_service
            ).list_user_resources(
                org_id=org_id,
                filter_expression=filter_expression,
                start_index=start_index,
                count=count,
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(payload)

    async def handle_enterprise_scim_v2_users_create(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        try:
            result = ScimProvisioningService(self.identity_service).upsert_user(
                org_id=org_id, payload=payload
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="scim_v2_user_create",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc), "org_id": org_id},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="scim_v2_user_create",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "target_user_id": result.user.id,
                "org_id": org_id,
                "created": result.created,
                "provisioning_action": result.action,
            },
        )
        return web.json_response(
            scim_user_resource(result.user), status=201 if result.created else 200
        )

    async def handle_enterprise_scim_v2_users_get(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        user_id = str(getattr(request, "match_info", {}).get("user_id") or "").strip()
        try:
            payload = ScimProvisioningService(self.identity_service).get_user_resource(
                user_id=user_id
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_enterprise_scim_v2_users_patch(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        user_id = str(getattr(request, "match_info", {}).get("user_id") or "").strip()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        try:
            result = ScimProvisioningService(self.identity_service).patch_user(
                user_id=user_id, payload=payload
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="scim_v2_user_patch",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc), "target_user_id": user_id},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="scim_v2_user_patch",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "target_user_id": result.user.id,
                "provisioning_action": result.action,
            },
        )
        return web.json_response(scim_user_resource(result.user))

    async def handle_enterprise_scim_v2_groups_list(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        query = getattr(request, "query", {}) or {}
        org_id = str(
            query.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        filter_expression = str(query.get("filter") or "").strip() or None
        try:
            start_index = max(1, int(str(query.get("startIndex") or "1")))
            count = max(0, min(500, int(str(query.get("count") or "100"))))
            payload = ScimProvisioningService(
                self.identity_service
            ).list_group_resources(
                org_id=org_id,
                filter_expression=filter_expression,
                start_index=start_index,
                count=count,
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(payload)

    async def handle_enterprise_scim_v2_groups_get(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        query = getattr(request, "query", {}) or {}
        org_id = str(
            query.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        group_id = str(getattr(request, "match_info", {}).get("group_id") or "").strip()
        try:
            payload = ScimProvisioningService(self.identity_service).get_group_resource(
                org_id=org_id,
                group_id=group_id,
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_enterprise_scim_v2_service_provider_config(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        return web.json_response(scim_service_provider_config())

    async def handle_enterprise_scim_v2_resource_types(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        return web.json_response(scim_resource_types())

    async def handle_enterprise_scim_v2_resource_type_get(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        resource_type = str(
            getattr(request, "match_info", {}).get("resource_type") or ""
        ).strip()
        try:
            payload = scim_resource_type(resource_type)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_enterprise_scim_v2_schemas(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        return web.json_response(scim_schemas())

    async def handle_enterprise_scim_v2_schema_get(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        schema_id = str(
            getattr(request, "match_info", {}).get("schema_id") or ""
        ).strip()
        try:
            payload = scim_schema(schema_id)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_enterprise_scim_v2_bulk(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"schemas": [], "detail": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        try:
            result = ScimProvisioningService(self.identity_service).bulk(
                org_id=org_id, payload=payload
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="scim_v2_bulk",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc), "org_id": org_id},
            )
            return web.json_response({"schemas": [], "detail": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="scim_v2_bulk",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "org_id": org_id,
                "operation_count": len(result.get("Operations") or []),
            },
        )
        return web.json_response(result)

    async def handle_public_scim_v2_users_list(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        _, actor = self._enterprise_scim_actor_from_request(
            request, required_scope="scim:read"
        )
        query = getattr(request, "query", {}) or {}
        filter_expression = str(query.get("filter") or "").strip() or None
        try:
            start_index = max(1, int(str(query.get("startIndex") or "1")))
            count = max(0, min(500, int(str(query.get("count") or "100"))))
            payload = ScimProvisioningService(
                self.identity_service
            ).list_user_resources(
                org_id=actor.org_id,
                filter_expression=filter_expression,
                start_index=start_index,
                count=count,
            )
        except Exception as exc:
            return web.json_response({"schemas": [], "detail": str(exc)}, status=400)
        return web.json_response(payload)

    async def handle_public_scim_v2_users_create(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:write"
        )
        if error is not None:
            return error
        api_token, actor = self._enterprise_scim_actor_from_request(
            request, required_scope="scim:write"
        )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"schemas": [], "detail": "invalid JSON body"}, status=400
            )
        try:
            result = ScimProvisioningService(self.identity_service).upsert_user(
                org_id=actor.org_id, payload=payload
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="scim",
                action="scim_v2_user_create",
                status="failed",
                actor_id=actor.id,
                context={
                    "error": str(exc),
                    "api_token_id": getattr(api_token, "id", None),
                },
            )
            return web.json_response({"schemas": [], "detail": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="scim",
            action="scim_v2_user_create",
            status="success",
            actor_id=actor.id,
            context={
                "target_user_id": result.user.id,
                "created": result.created,
                "provisioning_action": result.action,
                "api_token_id": getattr(api_token, "id", None),
            },
        )
        return web.json_response(
            scim_user_resource(result.user), status=201 if result.created else 200
        )

    async def handle_public_scim_v2_users_get(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        _, actor = self._enterprise_scim_actor_from_request(
            request, required_scope="scim:read"
        )
        user_id = str(getattr(request, "match_info", {}).get("user_id") or "").strip()
        try:
            target = self.identity_service.get_user(user_id)
            if target is None or target.org_id != actor.org_id:
                raise ValueError(f"SCIM user not found: {user_id!r}")
            payload = ScimProvisioningService(self.identity_service).get_user_resource(
                user_id=user_id
            )
        except Exception as exc:
            return web.json_response({"schemas": [], "detail": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_public_scim_v2_users_patch(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:write"
        )
        if error is not None:
            return error
        api_token, actor = self._enterprise_scim_actor_from_request(
            request, required_scope="scim:write"
        )
        user_id = str(getattr(request, "match_info", {}).get("user_id") or "").strip()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"schemas": [], "detail": "invalid JSON body"}, status=400
            )
        try:
            target = self.identity_service.get_user(user_id)
            if target is None or target.org_id != actor.org_id:
                raise ValueError(f"SCIM user not found: {user_id!r}")
            result = ScimProvisioningService(self.identity_service).patch_user(
                user_id=user_id, payload=payload
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="scim",
                action="scim_v2_user_patch",
                status="failed",
                actor_id=actor.id,
                context={
                    "error": str(exc),
                    "target_user_id": user_id,
                    "api_token_id": getattr(api_token, "id", None),
                },
            )
            return web.json_response({"schemas": [], "detail": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="scim",
            action="scim_v2_user_patch",
            status="success",
            actor_id=actor.id,
            context={
                "target_user_id": result.user.id,
                "provisioning_action": result.action,
                "api_token_id": getattr(api_token, "id", None),
            },
        )
        return web.json_response(scim_user_resource(result.user))

    async def handle_public_scim_v2_groups_list(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        _, actor = self._enterprise_scim_actor_from_request(
            request, required_scope="scim:read"
        )
        query = getattr(request, "query", {}) or {}
        filter_expression = str(query.get("filter") or "").strip() or None
        try:
            start_index = max(1, int(str(query.get("startIndex") or "1")))
            count = max(0, min(500, int(str(query.get("count") or "100"))))
            payload = ScimProvisioningService(
                self.identity_service
            ).list_group_resources(
                org_id=actor.org_id,
                filter_expression=filter_expression,
                start_index=start_index,
                count=count,
            )
        except Exception as exc:
            return web.json_response({"schemas": [], "detail": str(exc)}, status=400)
        return web.json_response(payload)

    async def handle_public_scim_v2_groups_get(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        _, actor = self._enterprise_scim_actor_from_request(
            request, required_scope="scim:read"
        )
        group_id = str(getattr(request, "match_info", {}).get("group_id") or "").strip()
        try:
            payload = ScimProvisioningService(self.identity_service).get_group_resource(
                org_id=actor.org_id,
                group_id=group_id,
            )
        except Exception as exc:
            return web.json_response({"schemas": [], "detail": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_public_scim_v2_service_provider_config(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        return web.json_response(scim_service_provider_config())

    async def handle_public_scim_v2_resource_types(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        return web.json_response(scim_resource_types())

    async def handle_public_scim_v2_resource_type_get(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        resource_type = str(
            getattr(request, "match_info", {}).get("resource_type") or ""
        ).strip()
        try:
            payload = scim_resource_type(resource_type)
        except Exception as exc:
            return web.json_response({"schemas": [], "detail": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_public_scim_v2_schemas(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        return web.json_response(scim_schemas())

    async def handle_public_scim_v2_schema_get(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:read"
        )
        if error is not None:
            return error
        schema_id = str(
            getattr(request, "match_info", {}).get("schema_id") or ""
        ).strip()
        try:
            payload = scim_schema(schema_id)
        except Exception as exc:
            return web.json_response({"schemas": [], "detail": str(exc)}, status=404)
        return web.json_response(payload)

    async def handle_public_scim_v2_bulk(self, request):
        error = self._enterprise_scim_scope_error_response(
            request, required_scope="scim:write"
        )
        if error is not None:
            return error
        api_token, actor = self._enterprise_scim_actor_from_request(
            request, required_scope="scim:write"
        )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"schemas": [], "detail": "invalid JSON body"}, status=400
            )
        try:
            result = ScimProvisioningService(self.identity_service).bulk(
                org_id=actor.org_id, payload=payload
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="scim",
                action="scim_v2_bulk",
                status="failed",
                actor_id=actor.id,
                context={
                    "error": str(exc),
                    "api_token_id": getattr(api_token, "id", None),
                },
            )
            return web.json_response({"schemas": [], "detail": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="scim",
            action="scim_v2_bulk",
            status="success",
            actor_id=actor.id,
            context={
                "operation_count": len(result.get("Operations") or []),
                "api_token_id": getattr(api_token, "id", None),
            },
        )
        return web.json_response(result)

    async def handle_enterprise_api_tokens(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        query = getattr(request, "query", {}) or {}
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        user_id = str(query.get("user_id") or "").strip() or None
        include_revoked = str(query.get("include_revoked") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            tokens = self.identity_service.list_api_tokens(
                org_id=org_id,
                user_id=user_id,
                include_revoked=include_revoked,
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(
            {
                "ok": True,
                "api_tokens": [
                    self._enterprise_api_token_payload(token) for token in tokens
                ],
                "count": len(tokens),
            }
        )

    async def handle_enterprise_api_tokens_create(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        user_id = str(payload.get("user_id") or "").strip()
        scopes = payload.get("scopes")
        expires_at = str(payload.get("expires_at") or "").strip() or None
        if not user_id or not isinstance(scopes, list):
            return web.json_response(
                {"ok": False, "error": "user_id and scopes list are required"},
                status=400,
            )
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        try:
            target_user = self.identity_service.get_user(user_id)
            if target_user is None or target_user.org_id != org_id:
                raise ValueError("target user is not in this organization")
            token = self.identity_service.create_api_token(
                user_id=user_id,
                scopes=tuple(
                    str(scope).strip() for scope in scopes if str(scope).strip()
                ),
                expires_at=expires_at,
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="api_token_create",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"target_user_id": user_id, "error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="api_token_create",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "target_user_id": user_id,
                "token_id": token.id,
                "scopes": list(token.scopes),
                "expires_at": token.expires_at,
            },
        )
        return web.json_response(
            {
                "ok": True,
                "api_token": self._enterprise_api_token_payload(
                    token, include_plaintext=True
                ),
            },
            status=201,
        )

    async def handle_enterprise_api_token_revoke(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        token_id = str(request.match_info.get("token_id") or "").strip()
        if not token_id:
            return web.json_response(
                {"ok": False, "error": "token_id is required"}, status=400
            )
        tokens = self.identity_service.list_api_tokens(
            org_id=str(
                getattr(self.global_config, "organization_id", "") or ""
            ).strip(),
            include_revoked=True,
        )
        if token_id not in {token.id for token in tokens}:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="api_token_revoke",
                status="failed",
                actor_id=actor.id if actor else None,
                context={
                    "token_id": token_id,
                    "error": "token not found in organization",
                },
            )
            return web.json_response(
                {"ok": False, "error": "token not found in organization"}, status=404
            )
        revoked = self.identity_service.revoke_api_token_by_id(token_id)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="api_token_revoke",
            status="success" if revoked else "noop",
            actor_id=actor.id if actor else None,
            context={"token_id": token_id},
        )
        return web.json_response({"ok": True, "token_id": token_id, "revoked": revoked})

    async def handle_enterprise_projects(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        projects = [
            self._enterprise_project_payload(project)
            for project in self.identity_service.list_projects(org_id=org_id)
        ]
        return web.json_response({"ok": True, "projects": projects})

    async def handle_enterprise_projects_create(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        name = str(payload.get("name") or "").strip()
        if not org_id or not name:
            return web.json_response(
                {"ok": False, "error": "org_id and name are required"}, status=400
            )
        try:
            project = self.identity_service.create_project(
                org_id=org_id,
                name=name,
                workspace_root=payload.get("workspace_root"),
                project_id=payload.get("project_id"),
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="project_create",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="project_create",
            status="success",
            actor_id=actor.id if actor else None,
            context={"project_id": project.id, "org_id": org_id},
        )
        return web.json_response(
            {"ok": True, "project": self._enterprise_project_payload(project)},
            status=201,
        )

    async def handle_enterprise_channels(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        if self.channel_registry is None:
            return web.json_response(
                {"ok": False, "error": "channel registry unavailable"}, status=503
            )
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        channels = [
            self._enterprise_channel_payload(channel)
            for channel in self.channel_registry.ensure_default_channels(org_id=org_id)
        ]
        return web.json_response({"ok": True, "channels": channels})

    async def handle_enterprise_channels_register(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        if self.channel_registry is None:
            return web.json_response(
                {"ok": False, "error": "channel registry unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        channel_type = str(payload.get("type") or "").strip()
        if not org_id or not channel_type:
            return web.json_response(
                {"ok": False, "error": "org_id and type are required"}, status=400
            )
        try:
            channel = self.channel_registry.register_channel(
                org_id=org_id,
                channel_type=channel_type,
                display_name=payload.get("display_name"),
                config=payload.get("config")
                if isinstance(payload.get("config"), dict)
                else {},
                enabled=bool(payload.get("enabled", False)),
                risk_tier=str(payload.get("risk_tier") or "medium"),
                channel_id=payload.get("channel_id"),
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="channel_register",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"channel_type": channel_type, "error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="channel_register",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "channel_id": channel.id,
                "channel_type": channel.type,
                "enabled": channel.enabled,
                "risk_tier": channel.risk_tier,
            },
        )
        return web.json_response(
            {"ok": True, "channel": self._enterprise_channel_payload(channel)},
            status=201,
        )

    async def handle_enterprise_channels_bind(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        if self.channel_registry is None:
            return web.json_response(
                {"ok": False, "error": "channel registry unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        org_id = str(
            payload.get("org_id")
            or getattr(self.global_config, "organization_id", "")
            or ""
        ).strip()
        channel_type = str(payload.get("type") or "").strip()
        scope_type = str(payload.get("scope_type") or "").strip()
        scope_id = str(payload.get("scope_id") or "").strip()
        permission = str(payload.get("permission") or "both").strip()
        if not org_id or not channel_type or not scope_type or not scope_id:
            return web.json_response(
                {
                    "ok": False,
                    "error": "org_id, type, scope_type, and scope_id are required",
                },
                status=400,
            )
        try:
            binding = self.channel_registry.bind_channel(
                org_id=org_id,
                channel_type=channel_type,
                scope_type=scope_type,
                scope_id=scope_id,
                permission=permission,
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="channel_bind",
                status="failed",
                actor_id=actor.id if actor else None,
                context={
                    "channel_type": channel_type,
                    "scope_type": scope_type,
                    "scope_id": scope_id,
                    "error": str(exc),
                },
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="channel_bind",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "channel_id": binding.channel_id,
                "channel_type": channel_type,
                "scope_type": binding.scope_type,
                "scope_id": binding.scope_id,
                "permission": binding.permission,
            },
        )
        return web.json_response(
            {
                "ok": True,
                "binding": {
                    "channel_id": binding.channel_id,
                    "scope_type": binding.scope_type,
                    "scope_id": binding.scope_id,
                    "permission": binding.permission,
                    "created_at": binding.created_at,
                },
            },
            status=201,
        )

    def _enterprise_audit_filters(self, request) -> dict:
        query = getattr(request, "query", {}) or {}
        filters = {
            "event_type": str(query.get("event_type") or "").strip() or None,
            "actor_id": str(query.get("actor_id") or "").strip() or None,
            "project_id": str(query.get("project_id") or "").strip() or None,
            "task_id": str(query.get("task_id") or "").strip() or None,
            "request_id": str(query.get("request_id") or "").strip() or None,
            "correlation_id": str(query.get("correlation_id") or "").strip() or None,
        }
        try:
            filters["limit"] = max(1, min(int(query.get("limit") or 100), 1000))
        except (TypeError, ValueError):
            filters["limit"] = 100
        return filters

    async def handle_enterprise_audit(self, request):
        error = self._enterprise_audit_read_error_response(request)
        if error is not None:
            return error
        if self.audit_ledger is None:
            return web.json_response(
                {"ok": False, "error": "audit ledger unavailable"}, status=503
            )
        filters = self._enterprise_audit_filters(request)
        events = self.audit_ledger.query(**filters)
        return web.json_response(
            {
                "ok": True,
                "events": [event.to_dict() for event in events],
                "count": len(events),
                "limit": filters["limit"],
            }
        )

    async def handle_enterprise_audit_export(self, request):
        error = self._enterprise_audit_read_error_response(request)
        if error is not None:
            return error
        if self.audit_ledger is None:
            return web.json_response(
                {"ok": False, "error": "audit ledger unavailable"}, status=503
            )
        filters = self._enterprise_audit_filters(request)
        export_format = (
            str((getattr(request, "query", {}) or {}).get("format") or "ndjson")
            .strip()
            .lower()
        )
        events = self.audit_ledger.query(**filters)
        if export_format in {"ndjson", "ledger"}:
            records = [event.to_dict() for event in events]
        elif export_format in {"siem", "ecs"}:
            records = [format_siem_event(event) for event in events]
        elif export_format in {"otel", "opentelemetry"}:
            records = [format_otel_log(event) for event in events]
        else:
            return web.json_response(
                {
                    "ok": False,
                    "error": f"unsupported audit export format: {export_format}",
                },
                status=400,
            )
        lines = [
            json.dumps(record, ensure_ascii=False, sort_keys=True) for record in records
        ]
        body = "\n".join(lines)
        if body:
            body += "\n"
        return web.Response(text=body, content_type="application/x-ndjson")

    async def handle_enterprise_policies(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        evaluator = self._enterprise_policy_evaluator()
        if evaluator is None:
            return web.json_response(
                {"ok": False, "error": "policy evaluator unavailable"}, status=503
            )
        rules = [
            self._enterprise_policy_rule_payload(rule)
            for rule in evaluator.list_rules()
        ]
        return web.json_response({"ok": True, "policies": rules, "count": len(rules)})

    async def handle_enterprise_policies_create(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        evaluator = self._enterprise_policy_evaluator()
        if evaluator is None:
            return web.json_response(
                {"ok": False, "error": "policy evaluator unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        conditions = (
            payload.get("conditions")
            if isinstance(payload.get("conditions"), dict)
            else {}
        )
        try:
            rule = evaluator.add_rule(
                action=payload.get("action"),
                resource=payload.get("resource") or "*",
                effect=payload.get("effect"),
                scope_type=payload.get("scope_type") or "org",
                scope_id=payload.get("scope_id"),
                conditions=conditions,
                priority=int(payload.get("priority") or 100),
                rule_id=payload.get("rule_id"),
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="policy_rule_create",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="policy_rule_create",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "policy_rule_id": rule.id,
                "effect": rule.effect.value,
                "action": rule.action,
            },
        )
        return web.json_response(
            {"ok": True, "policy": self._enterprise_policy_rule_payload(rule)},
            status=201,
        )

    async def handle_enterprise_policies_install_defaults(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        evaluator = self._enterprise_policy_evaluator()
        if evaluator is None:
            return web.json_response(
                {"ok": False, "error": "policy evaluator unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        rules = install_default_connector_policy(evaluator)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="policy_defaults_install",
            status="success",
            actor_id=actor.id if actor else None,
            context={"rule_ids": [rule.id for rule in rules]},
        )
        return web.json_response(
            {
                "ok": True,
                "policies": [
                    self._enterprise_policy_rule_payload(rule) for rule in rules
                ],
                "count": len(rules),
            }
        )

    async def handle_enterprise_approvals(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        evaluator = self._enterprise_policy_evaluator()
        if evaluator is None:
            return web.json_response(
                {"ok": False, "error": "policy evaluator unavailable"}, status=503
            )
        query = getattr(request, "query", {}) or {}
        status = str(query.get("status") or "pending").strip() or None
        approvals = evaluator.list_approval_requests(status=status)
        return web.json_response(
            {
                "ok": True,
                "approvals": [
                    self._enterprise_approval_payload(approval)
                    for approval in approvals
                ],
                "count": len(approvals),
            }
        )

    async def _handle_enterprise_approval_decision(self, request, *, status: str):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        evaluator = self._enterprise_policy_evaluator()
        if evaluator is None:
            return web.json_response(
                {"ok": False, "error": "policy evaluator unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        request_id = str(
            getattr(request, "match_info", {}).get("request_id") or ""
        ).strip()
        if not request_id:
            return web.json_response(
                {"ok": False, "error": "request_id is required"}, status=400
            )
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        try:
            approval = evaluator.decide_approval_request(
                request_id,
                status=status,
                decided_by=actor.id if actor else "unknown",
                reason=payload.get("reason") if isinstance(payload, dict) else None,
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(
            {"ok": True, "approval": self._enterprise_approval_payload(approval)}
        )

    async def handle_enterprise_approval_approve(self, request):
        return await self._handle_enterprise_approval_decision(
            request, status="approved"
        )

    async def handle_enterprise_approval_deny(self, request):
        return await self._handle_enterprise_approval_decision(request, status="denied")

    async def handle_enterprise_agent_capabilities(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        query = getattr(request, "query", {}) or {}
        project_id = str(query.get("project_id") or "").strip() or None
        registry = AgentCapabilityRegistry(
            agent_rows=self._load_agent_rows(),
            capability_rows=self._load_agent_capability_rows(),
        )
        summaries = [
            summary.to_dict() for summary in registry.list_agents(project_id=project_id)
        ]
        return web.json_response(
            {
                "ok": True,
                "agent_capabilities": summaries,
                "count": len(summaries),
                "project_id": project_id,
            }
        )

    async def handle_enterprise_connector_credentials(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        if self.connector_credentials is None:
            return web.json_response(
                {"ok": False, "error": "connector credentials unavailable"}, status=503
            )
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        query = getattr(request, "query", {}) or {}
        connector_type = str(query.get("connector_type") or "").strip() or None
        include_revoked = str(query.get("include_revoked") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        credentials = self.connector_credentials.list_credentials(
            org_id=org_id,
            connector_type=connector_type,
            include_revoked=include_revoked,
        )
        return web.json_response(
            {
                "ok": True,
                "credentials": [
                    self._enterprise_connector_credential_payload(item)
                    for item in credentials
                ],
                "count": len(credentials),
            }
        )

    async def handle_enterprise_connector_credentials_create(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        if self.connector_credentials is None:
            return web.json_response(
                {"ok": False, "error": "connector credentials unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        org_id = str(getattr(self.global_config, "organization_id", "") or "").strip()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        scopes = _connector_scopes_from_payload(payload.get("scopes"))
        validation_error = _validate_connector_credential_payload(payload, scopes)
        if validation_error:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="connector_credential_create",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": validation_error},
            )
            return web.json_response(
                {"ok": False, "error": validation_error}, status=400
            )
        try:
            credential = self.connector_credentials.create_credential(
                org_id=org_id,
                connector_type=payload.get("connector_type"),
                display_name=payload.get("display_name"),
                secret_ref=payload.get("secret_ref"),
                scopes=scopes,
                credential_id=payload.get("credential_id"),
            )
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="connector_credential_create",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="connector_credential_create",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "credential_id": credential.id,
                "connector_type": credential.connector_type,
            },
        )
        self._refresh_connector_registry()
        return web.json_response(
            {
                "ok": True,
                "credential": self._enterprise_connector_credential_payload(credential),
            },
            status=201,
        )

    async def handle_enterprise_connector_credential_revoke(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        if self.connector_credentials is None:
            return web.json_response(
                {"ok": False, "error": "connector credentials unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        credential_id = str(
            getattr(request, "match_info", {}).get("credential_id") or ""
        ).strip()
        if not credential_id:
            return web.json_response(
                {"ok": False, "error": "credential_id is required"}, status=400
            )
        try:
            credential = self.connector_credentials.revoke_credential(credential_id)
        except Exception as exc:
            self._append_enterprise_audit(
                event_type="admin_api",
                action="connector_credential_revoke",
                status="failed",
                actor_id=actor.id if actor else None,
                context={"credential_id": credential_id, "error": str(exc)},
            )
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self._append_enterprise_audit(
            event_type="admin_api",
            action="connector_credential_revoke",
            status="success",
            actor_id=actor.id if actor else None,
            context={
                "credential_id": credential.id,
                "connector_type": credential.connector_type,
            },
        )
        self._refresh_connector_registry()
        return web.json_response(
            {
                "ok": True,
                "credential": self._enterprise_connector_credential_payload(credential),
            }
        )

    async def handle_enterprise_connector_health(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        health = [
            summary.to_dict()
            for summary in self.connector_registry.health_checks(
                ledger=self.audit_ledger
            )
        ]
        return web.json_response(
            {
                "ok": True,
                "healthy": all(item["ok"] for item in health),
                "connectors": health,
                "registry_errors": list(self.connector_registry_errors),
                "count": len(health),
            }
        )

    async def handle_enterprise_connector_schemas(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        schemas = connector_action_schemas()
        return web.json_response(
            {"ok": True, "schemas": schemas, "count": len(schemas)}
        )

    async def handle_enterprise_connector_execute(self, request):
        error = self._enterprise_admin_error_response(request)
        if error is not None:
            return error
        evaluator = self._enterprise_policy_evaluator()
        if evaluator is None or self.connector_credentials is None:
            return web.json_response(
                {"ok": False, "error": "connector execution unavailable"}, status=503
            )
        actor = self._enterprise_user_from_request(request)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        credential_id = str(payload.get("credential_id") or "").strip()
        if not credential_id:
            return web.json_response(
                {"ok": False, "error": "credential_id is required"}, status=400
            )
        parameters = (
            payload.get("parameters")
            if isinstance(payload.get("parameters"), dict)
            else {}
        )
        action = ConnectorAction(
            connector_type=str(payload.get("connector_type") or "").strip(),
            action=str(payload.get("action") or "").strip(),
            resource=str(payload.get("resource") or "*").strip() or "*",
            actor_id=actor.id if actor else None,
            project_id=str(payload.get("project_id") or "").strip() or None,
            task_id=str(payload.get("task_id") or "").strip() or None,
            request_id=str(payload.get("request_id") or "").strip() or None,
            correlation_id=str(payload.get("correlation_id") or "").strip() or None,
            dry_run=bool(payload.get("dry_run")),
            parameters=parameters,
        )
        if not action.connector_type or not action.action:
            return web.json_response(
                {"ok": False, "error": "connector_type and action are required"},
                status=400,
            )
        validation_error = validate_connector_action(action)
        if validation_error:
            return web.json_response(
                {"ok": False, "error": validation_error}, status=400
            )
        service = ConnectorExecutionService(
            registry=self.connector_registry,
            credential_store=self.connector_credentials,
            policy_evaluator=evaluator,
            ledger=self.audit_ledger,
        )
        execution = service.execute(action, credential_id=credential_id)
        return web.json_response(
            {
                "ok": execution.result.ok,
                "result": {
                    "ok": execution.result.ok,
                    "status": execution.result.status,
                    "message": execution.result.message,
                    "data": dict(execution.result.data or {}),
                },
                "gate": {
                    "allowed": execution.gate.allowed,
                    "reason": execution.gate.reason,
                    "credential_id": execution.gate.credential_id,
                    "policy_rule_id": execution.gate.policy_rule_id,
                    "approval_request_id": execution.gate.approval_request_id,
                },
            }
        )

    # -- HERV3 Provider administration ---------------------------------
    def _her_provider_service(self):
        from orchestrator.her_provider_admin import HerProviderAdminService

        secrets_path = (
            getattr(self.global_config, "secrets_path", None)
            or Path(self.config_path).parent / "secrets.json"
        )
        # Nothing Windows-specific is resolved while building the service.
        # Listing Providers and testing an address publish nothing, so they
        # must not wait on — or fail with — a Task Scheduler query; the
        # secrets.json publication funnel resolves the Remote reader itself,
        # at the moment a credential is actually written.
        return HerProviderAdminService(
            self.config_path,
            secrets_path,
            global_config=self.global_config,
        )

    @staticmethod
    def _her_provider_error(exc) -> "web.Response":
        return web.json_response(
            {"ok": False, "error": str(exc), "error_code": exc.error_code},
            status=exc.status_code,
        )

    def _her_provider_auth_failure(self) -> "web.Response":
        return web.json_response(
            {"ok": False, "error": "admin auth failed", "error_code": "admin_auth_failed"},
            status=403,
        )

    async def _her_provider_payload(self, request):
        try:
            payload = await request.json()
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    def _her_provider_saved(self, result: dict) -> dict:
        published = self._her_provider_service().apply_runtime_state(self.secrets)
        result["runtime_state_refreshed"] = published
        return result

    async def handle_admin_her_providers(self, request):
        if not self._check_admin_auth(request):
            return self._her_provider_auth_failure()
        from orchestrator.her_provider_admin import (
            PROVIDER_ENGINES,
            PROVIDER_STATUSES,
            REASONING_STYLES,
            HerProviderError,
        )

        try:
            providers = self._her_provider_service().list_providers()
        except HerProviderError as exc:
            return self._her_provider_error(exc)
        return web.json_response(
            {
                "ok": True,
                "providers": providers,
                "engines": list(PROVIDER_ENGINES),
                "reasoning_styles": list(REASONING_STYLES),
                "statuses": list(PROVIDER_STATUSES),
                "schema_version": 1,
            }
        )

    async def handle_admin_her_provider_create(self, request):
        if not self._check_admin_auth(request):
            return self._her_provider_auth_failure()
        from orchestrator.her_provider_admin import HerProviderError

        payload = await self._her_provider_payload(request)
        if payload is None:
            return web.json_response(
                {"ok": False, "error": "JSON object is required", "error_code": "invalid_request"},
                status=400,
            )
        try:
            result = self._her_provider_service().create_provider(payload)
        except HerProviderError as exc:
            return self._her_provider_error(exc)
        return web.json_response(self._her_provider_saved(result), status=201)

    async def handle_admin_her_provider_update(self, request):
        if not self._check_admin_auth(request):
            return self._her_provider_auth_failure()
        from orchestrator.her_provider_admin import HerProviderError

        payload = await self._her_provider_payload(request)
        if payload is None:
            return web.json_response(
                {"ok": False, "error": "JSON object is required", "error_code": "invalid_request"},
                status=400,
            )
        name = request.match_info.get("name", "")
        try:
            result = self._her_provider_service().update_provider(name, payload)
        except HerProviderError as exc:
            return self._her_provider_error(exc)
        return web.json_response(self._her_provider_saved(result))

    async def handle_admin_her_provider_delete(self, request):
        if not self._check_admin_auth(request):
            return self._her_provider_auth_failure()
        from orchestrator.her_provider_admin import HerProviderError

        name = request.match_info.get("name", "")
        try:
            result = self._her_provider_service().delete_provider(name)
        except HerProviderError as exc:
            return self._her_provider_error(exc)
        self._her_provider_service().apply_runtime_state(self.secrets)
        return web.json_response(result)

    async def handle_admin_her_provider_test(self, request):
        if not self._check_admin_auth(request):
            return self._her_provider_auth_failure()
        from orchestrator.her_provider_admin import HerProviderError

        payload = await self._her_provider_payload(request)
        if payload is None:
            return web.json_response(
                {"ok": False, "error": "JSON object is required", "error_code": "invalid_request"},
                status=400,
            )
        try:
            result = await self._her_provider_service().test_connection(
                engine=payload.get("engine"),
                base_url=payload.get("base_url"),
                api_key=payload.get("api_key"),
                provider=payload.get("provider") or payload.get("name"),
                default_model=payload.get("default_model"),
            )
        except HerProviderError as exc:
            return self._her_provider_error(exc)
        return web.json_response(result)

    async def handle_backend_catalogue(self, request):
        del request
        public_fields = (
            "label",
            "models",
            "default_model",
            "efforts",
            "model_efforts",
            "default_effort",
            "allow_custom_models",
            "privacy_levels",
        )
        backends = {}
        for engine, registry_entry in BACKEND_REGISTRY.items():
            if not is_selectable_backend(engine):
                continue
            public_engine = public_backend_engine(engine)
            entry = {"engine": public_engine}
            if engine == HER_V2_ENGINE:
                raw_her = getattr(self.global_config, "her_providers", None) or {}
                raw_profiles = (
                    raw_her.get("providers") if isinstance(raw_her, dict) else {}
                )
                raw_profiles = raw_profiles if isinstance(raw_profiles, dict) else {}
                providers: dict[str, dict[str, Any]] = {}
                for name, raw_profile in raw_profiles.items():
                    if not isinstance(raw_profile, dict):
                        continue
                    provider = canonical_model_provider(
                        str(
                            raw_profile.get("engine")
                            or (
                                str(name)
                                if str(name).endswith("-api")
                                else f"{name}-api"
                            )
                        ).strip()
                    )
                    provider_entry = get_backend_entry(provider)
                    if not provider_entry:
                        continue
                    model_policy = {
                        **raw_profile,
                        "engine": provider,
                        "models": [
                            *(raw_profile.get("models") or []),
                            raw_profile.get("fast_model"),
                            raw_profile.get("pro_model"),
                        ],
                    }
                    models = [
                        model
                        for model in runtime_available_models(provider, backend=model_policy)
                        if model.casefold() != "role-configured"
                    ]
                    default_model = str(
                        raw_profile.get("pro_model")
                        or raw_profile.get("default_model")
                        or raw_profile.get("model")
                        or provider_entry.get("default_model")
                        or next(iter(models), "")
                    ).strip()
                    if default_model not in models:
                        default_model = next(iter(models), "")
                    status = str(raw_profile.get("status") or "stable").strip().lower()
                    public_provider = public_model_provider(provider)
                    provider_id = str(name).strip() or public_provider
                    providers[provider_id] = {
                        "provider_id": provider_id,
                        "engine": public_provider,
                        "label": str(provider_entry.get("label") or provider),
                        "models": models,
                        "default_model": default_model or None,
                        "model_efforts": {
                            model: runtime_available_efforts(
                                provider, model, allowed_backends=[model_policy], provider=True
                            )
                            for model in models
                        },
                        "available": status != "disabled" and bool(models),
                        "status": status,
                    }
                entry.update(
                    {
                        "label": str(registry_entry.get("label") or HER_V3_ENGINE),
                        "models": [],
                        "default_model": None,
                        "efforts": [],
                        "default_effort": None,
                        "privacy_levels": list(
                            registry_entry.get("privacy_levels") or []
                        ),
                        "providers": providers,
                        "creation": {"mode": "provider_model"},
                    }
                )
                backends[public_engine] = entry
                continue
            for field in public_fields:
                if field in registry_entry:
                    value = registry_entry[field]
                    if isinstance(value, list):
                        value = list(value)
                    elif isinstance(value, dict):
                        value = {
                            str(key): list(item) if isinstance(item, list) else item
                            for key, item in value.items()
                        }
                    entry[field] = value
            # Creation support is explicit. Older schema-v1 catalogues do not
            # advertise this capability, so clients can fail closed instead of
            # exposing a button that reaches a missing route.
            models = runtime_available_models(engine)
            entry["models"] = models
            entry["model_efforts"] = {
                model: runtime_available_efforts(engine, model) for model in models
            }
            entry["creation"] = {"mode": "model"}
            backends[public_engine] = entry
        return web.json_response(
            {
                "ok": True,
                "schema_version": 2,
                "source": "hashi_backend_registry",
                "backends": backends,
                "creation": self._agent_management_manager().creation_catalogue(),
            }
        )

    async def handle_admin_add_agent(self, request):
        """Create an agent through the public, HASHI-owned creation service."""
        if not self._check_admin_auth(request):
            return web.json_response(
                {
                    "ok": False,
                    "error": "admin auth failed",
                    "error_code": "admin_auth_failed",
                },
                status=403,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {
                    "ok": False,
                    "error": "invalid JSON",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {
                    "ok": False,
                    "error": "JSON object is required",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        if "agent_cfg" in payload:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "agent_cfg is not accepted; use the public creation intent"
                    ),
                    "error_code": "invalid_request",
                },
                status=400,
            )
        allowed_keys = {
            "name",
            "display_name",
            "backend",
            "preset",
            "model",
            "provider",
            "effort",
            "is_active",
            "restricted",
            "allowed_backends",
        }
        unknown = set(payload) - allowed_keys
        if unknown:
            return web.json_response(
                {
                    "ok": False,
                    "error": f"unknown field: {sorted(unknown)[0]}",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        try:
            allowed_backends = _creation_allowed_backends(payload)
        except ValueError as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": "invalid_backend",
                },
                status=400,
            )
        name = payload.get("name")
        backend = payload.get("backend")
        if not isinstance(name, str) or not name.strip():
            return web.json_response(
                {
                    "ok": False,
                    "error": "agent name is required",
                    "error_code": "invalid_agent_name",
                },
                status=400,
            )
        if not isinstance(backend, str) or not backend.strip():
            return web.json_response(
                {
                    "ok": False,
                    "error": "backend is required",
                    "error_code": "invalid_backend",
                },
                status=400,
            )
        display_name = payload.get("display_name")
        if display_name is not None and not isinstance(display_name, str):
            return web.json_response(
                {
                    "ok": False,
                    "error": "display_name must be a string",
                    "error_code": "invalid_display_name",
                },
                status=400,
            )
        is_active = payload.get("is_active", False)
        if not isinstance(is_active, bool):
            return web.json_response(
                {
                    "ok": False,
                    "error": "is_active must be a boolean",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        if not isinstance(payload.get("restricted", False), bool):
            return web.json_response({"ok": False, "error": "restricted must be a boolean", "error_code": "invalid_request"}, status=400)
        for key in ("preset", "model", "effort", "provider"):
            value = payload.get(key)
            if value is not None and not isinstance(value, str):
                return web.json_response(
                    {
                        "ok": False,
                        "error": f"{key} must be a string or null",
                        "error_code": "invalid_request",
                    },
                    status=400,
                )
        if payload.get("preset") is not None:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "HER creation presets are retired; use the public "
                        "orchestration effort field"
                    ),
                    "error_code": "invalid_request",
                },
                status=400,
            )

        phase, dispatched = "prepare", False
        try:
            action = self._agent_management_action(
                request,
                kind="action",
                operation="agent.create",
                agent_id=name.strip(),
                payload={
                    "display_name": display_name,
                    "backend": backend.strip(),
                    "allowed_backends": allowed_backends,
                    "model": payload.get("model"),
                    "provider": payload.get("provider"),
                    "effort": payload.get("effort"),
                    "is_active": is_active,
                    "restricted": payload.get("restricted", False),
                },
            )
            manager = self._agent_management_manager()
            phase, dispatched = "dispatch", True
            outcome = await manager.dispatch(action, session_store=self.session_store)
        except AgentCreationError as exc:
            status = (
                409
                if exc.error_code
                in {"agent_exists", "workspace_exists", "config_conflict"}
                else 400
            )
            logger.info(
                "agent_create.rejected agent_name=%s backend=%s error_code=%s",
                name,
                backend,
                exc.error_code,
            )
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=status,
            )
        except AgentManagementError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=exc.status_code,
            )
        except Exception as exc:
            return self._admin_operation_failure_response(
                request, exc, operation="agent_create", phase=phase,
                error_code="creation_failed", dispatched=dispatched,
            )
        result = outcome["creation"]
        lifecycle = outcome["lifecycle"]
        ok = not bool(outcome.get("error"))
        return web.json_response(
            {
                "ok": ok,
                **(
                    {
                        "error": outcome["error"],
                        "error_code": outcome.get("error_code", "agent_start_failed"),
                    }
                    if not ok
                    else {}
                ),
                "agent": {
                    "name": result.name,
                    "display_name": result.display_name,
                    "is_active": bool(
                        (outcome.get("agent_row") or {}).get(
                            "is_active", result.is_active
                        )
                    ),
                    "active_backend": result.active_backend,
                },
                "created": {
                    "workspace": result.workspace_created,
                    "config": result.config_published,
                },
                "lifecycle": lifecycle,
                **(
                    {"configuration_warning": outcome["configuration_warning"]}
                    if outcome.get("configuration_warning")
                    else {}
                ),
            },
            status=int(outcome.get("status", 201)),
        )

    def _telegram_access_management_supported(self, agent_id: str, *, global_change: bool = False) -> bool:
        """Check the exact Agent; global changes require every affected Worker."""
        try:
            document = read_config_json(self.config_path)
            rows = document.get("agents")
            if not isinstance(rows, list) or not rows:
                return False
            active, configured, legacy_holders = set(), set(), set()
            for row in rows:
                if not isinstance(row, Mapping):
                    return False
                name = str(row.get("name") or "").strip().casefold()
                if not name or name in configured:
                    return False
                configured.add(name)
                extra = row.get("extra")
                if extra is None:
                    extra = {}
                if not isinstance(extra, Mapping):
                    return False
                if any(source.get(LEGACY_AGENT_USERS_KEY) not in (None, [])
                       for source in (row, extra)):
                    legacy_holders.add(name)
                if row.get("is_active", True) is not False:
                    active.add(name)
            target = str(agent_id or "").strip().casefold()
            runtimes = self._runtime_map()
            if target not in configured or target not in runtimes:
                return False

            def compatible(runtime):
                if not getattr(runtime, "is_function_worker_proxy", False):
                    return False
                reader = getattr(runtime, "get_runtime_metadata", None)
                metadata = reader() if callable(reader) else None
                if not isinstance(metadata, Mapping):
                    return False
                protocol = metadata.get("telegram_scoped_access_protocol")
                return (
                    type(protocol) is int and protocol == SCOPED_ACCESS_PROTOCOL_VERSION
                    and metadata.get("worker_phase") == "ACTIVE"
                    and metadata.get("worker_accepting") is True
                )

            if not compatible(runtimes[target]):
                return False
            if not global_change:
                return True
            # A legacy holder may later return with an old cached allowlist.
            required = active | legacy_holders
            if not required.issubset(runtimes) or not set(runtimes).issubset(configured):
                return False
            return all(compatible(runtime) for runtime in runtimes.values())
        except Exception:
            # A missing or unreadable compatibility signal must fail closed.
            return False

    def _telegram_access_denial(self, request, *, global_change: bool = False):
        if (
            (not self._is_governed_profile() and not self.admin_token)
            or not self._check_admin_auth(request)
        ):
            return self._telegram_credential_response(
                {"ok": False, "error_code": "admin_auth_failed"}, status=403
            )
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        if not self._telegram_access_management_supported(agent_id, global_change=global_change):
            return self._telegram_credential_response(
                {"ok": False, "error_code": "telegram_access_unavailable"}, status=501
            )
        return None

    async def handle_admin_agent_telegram_access(self, request):
        denied = self._telegram_access_denial(request)
        if denied is not None:
            return denied
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        try:
            snapshot = await asyncio.to_thread(self.telegram_access_service.status, agent_id)
        except TelegramAccessError as exc:
            return self._telegram_credential_response(
                {"ok": False, "error_code": exc.error_code}, status=exc.status_code
            )
        return self._telegram_credential_response(
            {"ok": True, "management_supported": True,
             "global_management_supported": self._telegram_access_management_supported(
                 agent_id, global_change=True), **snapshot}
        )

    def _reconcile_startup_health(self, reason: str) -> None:
        """Recompute the published startup/connector health after a runtime change.

        The credential and ingress projections are refreshed by the removal
        path itself, but the startup issues that the Agent overview and the
        terminal summary read are a separate projection owned by
        ``StartupManager.reconcile_connector_status``. Without this call a
        committed removal keeps advertising a connector that is already gone.
        The recomputation is idempotent and only re-renders when degradation
        actually flips, so it is safe to call on every successful removal.
        """
        # Mirror the supervisor's guard: while a handoff is draining or a
        # connector activation is still in flight the startup health is owned
        # by that lifecycle, and an out-of-band recompute would race it.
        if getattr(self.orchestrator, "_handoff_draining", False):
            return
        if getattr(self.orchestrator, "_connector_activation_pending", False):
            return
        startup = getattr(self.orchestrator, "startup_manager", None)
        reconcile = getattr(startup, "reconcile_connector_status", None)
        if not callable(reconcile):
            return
        try:
            reconcile()
        except Exception as exc:
            # The credential/stop change is already committed; a health view
            # failure must never turn it into a retryable failure.
            logger.warning(
                "Startup health reconcile after %s failed: error_type=%s",
                reason,
                type(exc).__name__,
            )

    async def _refresh_telegram_status_projection(self) -> None:
        """Refresh the in-memory summary after a committed config change."""
        workers = getattr(self.orchestrator, "function_workers", None)
        provider = getattr(workers, "_telegram_summary", None)
        if not callable(provider):
            return
        try:
            projection = provider()
            if projection is not None:
                await asyncio.to_thread(projection.refresh_configuration)
        except Exception as exc:
            # The configuration is already committed; never turn a successful
            # write into a retryable failure because its view is unavailable.
            logger.warning("Telegram status projection refresh failed: error_type=%s", type(exc).__name__)

    async def handle_admin_agent_telegram_access_change(self, request):
        denied = self._telegram_access_denial(request)
        if denied is not None:
            return denied
        try:
            payload = await request.json()
        except Exception:
            payload = None
        if not isinstance(payload, dict) or set(payload) != {
            "expected_revision", "scope", "action", "user_id"
        }:
            return self._telegram_credential_response(
                {"ok": False, "error_code": "invalid_request"}, status=400
            )
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        if payload["scope"] == "global":
            denied = self._telegram_access_denial(request, global_change=True)
            if denied is not None:
                return denied
        try:
            previous = await asyncio.to_thread(self.telegram_access_service.status, agent_id)
            snapshot = await asyncio.to_thread(
                self.telegram_access_service.change, agent_id, **payload
            )
        except TelegramAccessError as exc:
            return self._telegram_credential_response(
                {"ok": False, "error_code": exc.error_code}, status=exc.status_code
            )
        await self._refresh_telegram_status_projection()
        # A Token may have been saved before the first authorized user. Finish
        # the existing exact-Agent activation only when that prerequisite first
        # becomes available; later access-list edits remain live policy changes.
        if previous["primary_user_id"] is None and snapshot["primary_user_id"] is not None:
            for target in self._runtime_map():
                try:
                    credential = self._telegram_credential_status(target)
                    if credential["configured"] and credential["activation_status"] == "pending":
                        await self._activate_saved_telegram_credential(request, credential)
                except Exception as exc:
                    # Access is already committed; a failed adoption must never
                    # invite an automatic replay or roll back the user setting.
                    logger.warning("Telegram activation after owner setup pending: agent=%s error_type=%s",
                                   target, type(exc).__name__)
        return self._telegram_credential_response(
            {"ok": True, "management_supported": True,
             "global_management_supported": self._telegram_access_management_supported(
                 agent_id, global_change=True), **snapshot}
        )

    def _telegram_credential_response(self, payload: dict, *, status: int = 200):
        return web.json_response(
            payload,
            status=status,
            headers={"Cache-Control": "no-store"},
        )

    def _telegram_credential_runtime_active(self, agent_id: str) -> bool:
        return str(agent_id or "").strip().casefold() in self._runtime_map()

    def _telegram_credential_runtime_metadata(self, agent_id: str) -> dict:
        runtime = self._runtime_map().get(str(agent_id or "").strip().casefold())
        reader = getattr(runtime, "get_runtime_metadata", None)
        return reader() if callable(reader) else {}

    def _telegram_credential_base_status(self, agent_id: str) -> dict:
        return self.telegram_credential_service.status(
            agent_id, runtime_active=self._telegram_credential_runtime_active(agent_id),
            runtime_metadata=self._telegram_credential_runtime_metadata(agent_id),
        )

    def _telegram_credential_status(self, agent_id: str) -> dict:
        return self.telegram_activation.project(self._telegram_credential_base_status(agent_id))

    async def _execute_telegram_credential_activation(self, runtime, owner, invocation_id):
        return await try_execute_slash_command_text(
            runtime, "/reboot min", source_channel="api_chat",
            session_metadata={
                "_hashi_owner_id": owner, "owner_id": owner,
                "session_surface": "workbench", "session_channel_key": "default",
                "frontend_invocation_id": invocation_id,
            },
        )

    def _telegram_credential_activation_operation(self, entry):
        manager = getattr(self.orchestrator, "reboot_manager", None)
        reader = getattr(manager, "operation", None)
        return reader(entry.operation_id, owner_id=entry.owner_id,
                      agent_id=entry.agent_id) if callable(reader) else None

    async def _activate_saved_telegram_credential(self, request, result: dict) -> None:
        """Continue adoption only; the committed credential is never replayed."""
        try:
            status = await self.telegram_activation.activate(
                result["agent_id"], revision=result["credential_revision"],
                owner_id=self._v1_owner_id(request),
            )
            for key, value in status.items():
                if key.startswith("activation_") or key in {
                    "inbound_connected", "outbound_connected", "bidirectional_ready",
                }:
                    result[key] = value
            return
        except Exception as exc:
            logger.warning("Telegram activation pending: agent=%s error_type=%s",
                           result["agent_id"], type(exc).__name__)
            result["activation_error_code"] = (
                "credential_state_changed" if isinstance(exc, ValueError)
                and str(exc) == "credential_state_changed"
                else "telegram_activation_unavailable"
            )
        result.update(activation_status="pending", bidirectional_ready=False,
                      activation_required="agent_restart", activation_retry_allowed=False)

    async def handle_admin_agent_telegram_activation(self, request):
        """Retry one saved revision; accepts no credential and never starts a stopped Agent."""
        if not self._check_admin_auth(request):
            return self._telegram_credential_response(
                {"ok": False, "error_code": "admin_auth_failed"}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = None
        if (not isinstance(payload, dict)
                or set(payload) != {"expected_revision", "expected_lifecycle_id"}
                or any(not isinstance(value, str) or not value for value in payload.values())
                or len(payload["expected_revision"]) != 64
                or any(char not in "0123456789abcdef" for char in payload["expected_revision"])
                or len(payload["expected_lifecycle_id"]) > 160):
            return self._telegram_credential_response(
                {"ok": False, "error_code": "invalid_request"}, status=400)
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        try:
            result = self._telegram_credential_status(agent_id)
            lifecycle = self._telegram_credential_runtime_metadata(agent_id).get("agent_lifecycle_id")
            if (payload["expected_revision"] != result["credential_revision"]
                    or payload["expected_lifecycle_id"] != lifecycle):
                return self._telegram_credential_response(
                    {"ok": False, "error_code": "credential_state_changed"}, status=409)
            await self._activate_saved_telegram_credential(request, result)
            return self._telegram_credential_response(result)
        except TelegramCredentialError as exc:
            return self._telegram_credential_response(
                {"ok": False, "error_code": exc.error_code}, status=exc.status_code)
        except (OSError, ValueError):
            return self._telegram_credential_response(
                {"ok": False, "error_code": "telegram_credential_unavailable"}, status=503)

    async def handle_admin_agent_telegram_disconnect(self, request):
        """Remove one Agent's saved Telegram Bot credential and stop its live connection."""
        if not self._check_admin_auth(request):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "admin auth failed",
                    "error_code": "admin_auth_failed",
                },
                status=403,
            )
        try:
            payload = await request.json()
        except Exception:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "invalid JSON",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        if not isinstance(payload, dict) or set(payload) != {"expected_revision"}:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "Telegram disconnect request is invalid.",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        runtime_active = self._telegram_credential_runtime_active(agent_id)
        try:
            result = self.telegram_credential_service.disconnect(
                agent_id,
                expected_revision=payload.get("expected_revision"),
                runtime_active=runtime_active,
                runtime_metadata=self._telegram_credential_runtime_metadata(agent_id),
            )
        except TelegramCredentialError as exc:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": exc.error_code,
                },
                status=exc.status_code,
            )
        except (OSError, ValueError, json.JSONDecodeError):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "Telegram credential could not be removed.",
                    "error_code": "telegram_credential_unavailable",
                },
                status=503,
            )
        workers = getattr(self.orchestrator, "function_workers", None)
        # Kernel cleanup (ingress, diagnostics, in-memory token) plus a
        # confirmed Worker-side connector stop. Success is only reported once
        # the running Worker has dropped its credential and stopped retrying;
        # otherwise the response carries an honest runtime_stop_warning.
        canonical_id = str(result.get("agent_id") or agent_id)
        runtime_stopped = False
        runtime_stop_message = ""
        disconnect = getattr(workers, "disconnect_agent_telegram", None)
        if callable(disconnect):
            try:
                runtime_stopped, runtime_stop_message = await disconnect(canonical_id)
            except Exception as exc:
                runtime_stop_message = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Telegram runtime disconnect failed: agent=%s error_type=%s",
                    canonical_id,
                    type(exc).__name__,
                )
        else:
            runtime_stop_message = "telegram_disconnect_runtime_unavailable"
        result["runtime_stopped"] = runtime_stopped
        # The Workbench proxy reads these canonical fields: the boolean
        # confirmation and the warning code it maps to a localized notice.
        result["runtime_disconnect_confirmed"] = runtime_stopped
        if not runtime_stopped:
            result["runtime_stop_warning"] = (
                runtime_stop_message or "telegram_disconnect_runtime_unconfirmed"
            )
            existing_warning = result.get("warning_code")
            warnings = [item for item in (existing_warning, "runtime_disconnect_unconfirmed") if item]
            if existing_warning:
                result["warning_codes"] = warnings
            else:
                result["warning_code"] = "runtime_disconnect_unconfirmed"
        await self._refresh_telegram_status_projection()
        # The credential is gone, so the previous agent_telegram_unavailable
        # issue is now stale. Re-derive it from the live ingress instead of
        # leaving the Agent overview and the terminal summary degraded until
        # some unrelated connector event happens to refresh them.
        self._reconcile_startup_health("telegram_disconnect")
        logger.info(
            "telegram_credential.disconnected agent_name=%s disconnected=%s runtime_active=%s",
            result["agent_id"],
            result["disconnected"],
            runtime_active,
        )
        return self._telegram_credential_response(result)

    async def handle_admin_agent_telegram_credential(self, request):
        """Return credential status without ever reading the token back."""
        if not self._check_admin_auth(request):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "admin auth failed",
                    "error_code": "admin_auth_failed",
                },
                status=403,
            )
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        try:
            payload = self._telegram_credential_status(agent_id)
        except TelegramCredentialError as exc:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": exc.error_code,
                },
                status=exc.status_code,
            )
        except (OSError, ValueError, json.JSONDecodeError):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "Telegram credential status is unavailable.",
                    "error_code": "telegram_credential_unavailable",
                },
                status=500,
            )
        return self._telegram_credential_response(payload)

    async def handle_admin_agent_telegram_credential_replace(self, request):
        """Verify and atomically replace one Agent's Telegram Bot token."""
        if not self._check_admin_auth(request):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "admin auth failed",
                    "error_code": "admin_auth_failed",
                },
                status=403,
            )
        try:
            payload = await request.json()
        except Exception:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "invalid JSON",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        allowed = {"token", "expected_revision", "replace_existing"}
        if (
            not isinstance(payload, dict)
            or set(payload) - allowed
            or "token" not in payload
            or "expected_revision" not in payload
        ):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "Telegram credential request is invalid.",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        runtime_active = self._telegram_credential_runtime_active(agent_id)
        try:
            result = await self.telegram_credential_service.replace(
                agent_id,
                token=payload.get("token"),
                expected_revision=payload.get("expected_revision"),
                replace_existing=payload.get("replace_existing", False),
                runtime_active=runtime_active,
            )
        except TelegramCredentialError as exc:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": exc.error_code,
                },
                status=exc.status_code,
            )
        except (OSError, ValueError, json.JSONDecodeError):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "Telegram credential could not be saved.",
                    "error_code": "telegram_credential_save_failed",
                },
                status=500,
            )
        await self._refresh_telegram_status_projection()
        logger.info(
            "telegram_credential.updated agent_name=%s replaced=%s runtime_active=%s",
            result["agent_id"],
            result["replaced"],
            runtime_active,
        )
        await self._activate_saved_telegram_credential(request, result)
        return self._telegram_credential_response(result)

    async def handle_admin_agent_telegram_mirror_policy_update(self, request):
        """Persist one Agent override; new Runs observe it without a restart."""
        if not self._check_admin_auth(request):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "admin auth failed",
                    "error_code": "admin_auth_failed",
                },
                status=403,
            )
        try:
            payload = await request.json()
        except Exception:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "invalid JSON",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        if (
            not isinstance(payload, dict)
            or set(payload) != {"policy", "expected_revision"}
        ):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "Telegram mirror policy request is invalid.",
                    "error_code": "invalid_request",
                },
                status=400,
            )
        agent_id = str(request.match_info.get("agent_id") or "").strip()
        runtime_active = self._telegram_credential_runtime_active(agent_id)
        try:
            async with self._agent_config_lock:
                result = self.telegram_credential_service.update_mirror_policy(
                    agent_id,
                    policy=payload.get("policy"),
                    expected_revision=payload.get("expected_revision"),
                    runtime_active=runtime_active,
                    runtime_metadata=self._telegram_credential_runtime_metadata(agent_id),
                )
        except TelegramCredentialError as exc:
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": exc.error_code,
                },
                status=exc.status_code,
            )
        except (OSError, ValueError, json.JSONDecodeError):
            return self._telegram_credential_response(
                {
                    "ok": False,
                    "error": "Telegram mirror policy could not be saved.",
                    "error_code": "telegram_mirror_policy_save_failed",
                },
                status=500,
            )
        await self._refresh_telegram_status_projection()
        logger.info(
            "telegram_mirror_policy.updated agent_name=%s policy=%s runtime_active=%s",
            result["agent_id"],
            result["mirror_policy"],
            runtime_active,
        )
        return self._telegram_credential_response(result)

    async def handle_admin_agent_deletion_preview(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {
                    "ok": False,
                    "error": "admin auth failed",
                    "error_code": "admin_auth_failed",
                },
                status=403,
            )
        agent_id = request.match_info.get("agent_id")
        phase, dispatched = "prepare", False
        try:
            action = self._agent_management_action(
                request,
                kind="action",
                operation="deletion.preview",
                agent_id=agent_id,
                payload={},
            )
            manager = self._agent_management_manager()
            phase, dispatched = "read", True
            outcome = await manager.dispatch(action, session_store=self.session_store)
            return web.json_response(outcome["preview"], status=outcome["status"])
        except AgentManagementError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=exc.status_code,
            )
        except AgentDeletionError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=exc.status_code,
            )
        except Exception as exc:
            return self._admin_operation_failure_response(
                request, exc, operation="agent_preview", phase=phase,
                error_code="preview_failed", dispatched=dispatched, readonly=True,
            )

    async def handle_admin_agent_deletion(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {
                    "ok": False,
                    "error": "admin auth failed",
                    "error_code": "admin_auth_failed",
                },
                status=403,
            )
        agent_id = request.match_info.get("agent_id")
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON", "error_code": "invalid_request"},
                status=400,
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error": "JSON object required", "error_code": "invalid_request"},
                status=400,
            )
        preview_token = str(payload.get("preview_token") or "").strip()
        confirmed_agent_id = str(payload.get("confirmed_agent_id") or "").strip()
        idempotency_key = str(payload.get("idempotency_key") or "").strip() or None

        if not preview_token or not confirmed_agent_id:
            return web.json_response(
                {
                    "ok": False,
                    "error": "preview_token and confirmed_agent_id are required",
                    "error_code": "invalid_request",
                },
                status=400,
            )

        phase, dispatched = "prepare", False
        try:
            action = self._agent_management_action(
                request,
                kind="action",
                operation="deletion.commit",
                agent_id=agent_id,
                payload={
                    "preview_token": preview_token,
                    "confirmed_agent_id": confirmed_agent_id,
                    "idempotency_key": idempotency_key,
                },
            )
            manager = self._agent_management_manager()
            phase, dispatched = "dispatch", True
            outcome = await manager.dispatch(action, session_store=self.session_store)
            return web.json_response(outcome["result"], status=outcome["status"])
        except CleanupPendingError as exc:
            return web.json_response(
                {
                    "ok": False,
                    "operation_id": exc.operation_id,
                    "status": "cleanup_pending",
                    "error": str(exc),
                    "error_code": exc.error_code,
                },
                status=500,
            )
        except AgentDeletionError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=exc.status_code,
            )
        except AgentManagementError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=exc.status_code,
            )
        except Exception as exc:
            return self._admin_operation_failure_response(
                request, exc, operation="agent_delete", phase=phase,
                error_code="deletion_failed", dispatched=dispatched,
            )

    async def handle_admin_agent_deletion_status(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed", "error_code": "admin_auth_failed"}, status=403,
            )
        operation_id = request.match_info.get("operation_id")
        phase, dispatched = "prepare", False
        try:
            action = self._agent_management_action(
                request, kind="action", operation="deletion.status", agent_id=None,
                payload={"operation_id": operation_id},
            )
            manager = self._agent_management_manager()
            phase, dispatched = "read", True
            outcome = await manager.dispatch(action, session_store=self.session_store)
            return web.json_response(
                {"ok": True, "receipt": outcome["receipt"]}, status=outcome["status"],
            )
        except (AgentManagementError, AgentDeletionError) as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code}, status=exc.status_code,
            )
        except Exception as exc:
            return self._admin_operation_failure_response(
                request, exc, operation="agent_delete_status", phase=phase,
                error_code="deletion_status_failed", dispatched=dispatched, readonly=True,
            )

    async def handle_agents(self, request):
        runtime_map = self._runtime_map()
        include_inactive = str(
            request.query.get("include_inactive") or ""
        ).strip().lower() in {"1", "true", "yes"}
        if include_inactive and not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        agent_rows = self._load_agent_rows(include_inactive=include_inactive)
        if self._is_governed_profile():
            user = self._enterprise_user_from_request(request)
            if user is None:
                return web.json_response(
                    {"ok": False, "error": "not authenticated"}, status=401
                )
            agent_rows = self._filter_enterprise_agent_rows_for_user(user, agent_rows)
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return web.json_response(
                {"ok": False, "error": "not authenticated"}, status=401
            )
        # Runtime metadata and Session discovery may wait for worker or disk
        # I/O. Keep other HTTP reads responsive while this projection runs.
        def project_agents():
            session_metadata_degraded = False
            try:
                primary_sessions = self.session_store.resolve_primary_sessions(
                    owner_id=owner_id,
                    agent_ids=(row["name"] for row in agent_rows),
                )
            except sqlite3.OperationalError as exc:
                if not any(
                    marker in str(exc).casefold() for marker in ("locked", "busy")
                ):
                    raise
                primary_sessions = {}
                session_metadata_degraded = True
            agents = [
                self._metadata_for_agent(
                    agent_row,
                    runtime_map.get(agent_row["name"]),
                    owner_id=owner_id,
                    primary_session=primary_sessions.get(
                        str(agent_row["name"]).casefold()
                    ),
                )
                for agent_row in agent_rows
            ]
            return agents, session_metadata_degraded

        agents, session_metadata_degraded = await asyncio.to_thread(project_agents)
        result = {"ok": True, "agents": agents}
        if session_metadata_degraded:
            result["session_metadata_degraded"] = True
        if include_inactive:
            from orchestrator.agent_move.service import completed_agent_departures
            try:
                result["agent_departures"] = await asyncio.to_thread(
                    completed_agent_departures, self.config_path.parent
                )
            except (OSError, ValueError):
                # A failed retirement read must never be replaced by inferred absence.
                result["agent_departures"] = None
        return web.json_response(result)

    async def handle_agent_metadata(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        name = str(request.match_info.get("name") or "").strip()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON"}, status=400
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error": "JSON object is required"}, status=400
            )
        has_display_name = "display_name" in payload
        has_emoji = "emoji" in payload
        if not has_display_name and not has_emoji:
            return web.json_response(
                {"ok": False, "error": "display_name or emoji is required"},
                status=400,
            )

        display_name = None
        emoji = None
        if has_display_name:
            display_name = str(payload.get("display_name") or "").strip()
            if not display_name or len(display_name) > 160:
                return web.json_response(
                    {"ok": False, "error": "display_name is invalid"}, status=400
                )
        if has_emoji:
            emoji = str(payload.get("emoji") or "").strip()
            if not emoji or len(emoji) > 32:
                return web.json_response(
                    {"ok": False, "error": "emoji is invalid"}, status=400
                )
        try:
            action = self._agent_management_action(
                request,
                kind="action",
                operation="metadata.update",
                agent_id=name,
                payload={"display_name": display_name, "emoji": emoji},
            )
            outcome = await self._agent_management_manager().dispatch(
                action,
                session_store=self.session_store,
            )
        except AgentManagementError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=exc.status_code,
            )
        agent_row = outcome["agent_row"]
        runtime = self._runtime_map().get(name.casefold())
        return web.json_response(
            {"ok": True, "agent": self._metadata_for_agent(agent_row, runtime)},
            status=int(outcome.get("status", 200)),
        )

    async def handle_agent_active(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        if self.orchestrator is None:
            return web.json_response(
                {"ok": False, "error": "orchestrator unavailable"}, status=503
            )
        name = str(request.match_info.get("name") or "").strip()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON"}, status=400
            )
        desired = payload.get("is_active") if isinstance(payload, dict) else None
        if not isinstance(desired, bool):
            return web.json_response(
                {"ok": False, "error": "boolean is_active is required"},
                status=400,
            )

        try:
            action = self._agent_management_action(
                request,
                kind="control",
                operation="lifecycle.set_active",
                agent_id=name,
                payload={"is_active": desired},
            )
            outcome = await self._agent_management_manager().dispatch(
                action,
                session_store=self.session_store,
            )
        except AgentManagementError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc), "error_code": exc.error_code},
                status=exc.status_code,
            )
        if outcome.get("ok") is False:
            return web.json_response(
                {
                    "ok": False,
                    "error": str(outcome.get("error") or outcome.get("message") or "Agent lifecycle control failed."),
                    "error_code": str(outcome.get("error_code") or "agent_lifecycle_failed"),
                    "state": str(outcome.get("state") or "failed"),
                    "replayed": bool(outcome.get("replayed")),
                },
                status=int(outcome.get("status", 400)),
            )
        lifecycle = outcome["lifecycle"]
        runtime_after = self._runtime_map().get(name.casefold())
        metadata = self._metadata_for_agent(outcome["agent_row"], runtime_after)
        if lifecycle.get("status") == "starting":
            metadata["status"] = "starting"
        return web.json_response(
            {
                "ok": True,
                "agent": metadata,
                "lifecycle": lifecycle,
            },
            status=int(outcome.get("status", 200)),
        )

    def _can_view_deletion_revision(self, request, agent_name: str) -> bool:
        """Only an authenticated owner with Agent visibility receives a revision."""
        if self._strict_authenticated_owner(request) is None:
            return False
        if not self._is_governed_profile():
            return True
        user = self._enterprise_user_from_request(request)
        rows = self._filter_enterprise_agent_rows_for_user(user, self._load_agent_rows())
        return any(str(row.get("name") or "") == agent_name for row in rows)

    def _guard_agent_management_access(self, request, agent_name: str):
        """Require real credentials, Agent visibility, and governed management rights."""
        if self._strict_authenticated_owner(request) is None:
            return web.json_response({"ok": False, "error": "not authenticated"}, status=401)
        if not self._can_view_deletion_revision(request, agent_name):
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        if self._is_governed_profile():
            user = self._enterprise_user_from_request(request)
            memberships = self.identity_service.list_project_memberships(user_id=user.id)
            rows = self._load_agent_rows()
            target = next((row for row in rows if str(row.get("name") or "") == agent_name), None)
            projects = agent_project_ids(target)
            can_manage = any(
                row.get("role") == EnterpriseRole.ORG_ADMIN.value
                or (row.get("role") == EnterpriseRole.TEAM_ADMIN.value
                    and str(row.get("project_id") or "") in projects)
                for row in memberships
            )
            if not can_manage:
                return web.json_response({"ok": False, "error": "management access required"}, status=403)
        return None

    @staticmethod
    def _config_transfer_agent_names(command: str, arguments: list[str]) -> tuple[str, ...]:
        """Return the named Agents a cross-Agent config transfer would touch.

        Delegates to the parser the handlers themselves use, so the Agent this
        gate authorizes is the Agent the command will actually read or write.
        """

        target = config_transfer_target_agent(command, arguments)
        return (target,) if target else ()

    def _guard_config_transfer_command(
        self, request, session_agent: str, command: str, arguments
    ):
        """Require management rights on both ends of a cross-Agent transfer."""

        names = self._config_transfer_agent_names(command, list(arguments or ()))
        if not names:
            return None
        # A session the caller may open does not grant management rights over
        # another project's Agent configuration.
        return self._guard_config_transfer_access(request, str(session_agent), names)

    def _guard_config_transfer_text(self, request, session_agent: str, text: str):
        """Gate a slash command typed into a chat box, parsed exactly as the executor does."""

        raw = str(text or "").lstrip()
        if not raw.startswith("/"):
            return None
        if is_steer_command_line(raw):
            # /steer never transfers Agent configuration, and its body is not
            # word-split by this gate's parser.
            return None
        command, arguments = parse_slash_command_text(raw)
        if not command:
            return None
        return self._guard_config_transfer_command(
            request, session_agent, command, arguments
        )

    def _guard_config_transfer_access(self, request, session_agent: str, names):
        """Apply the governed Agent-management rule to every Agent involved."""

        rows = self._load_agent_rows()
        canonical = {
            str(row.get("name") or "").casefold(): str(row.get("name") or "")
            for row in rows
            if row.get("name")
        }
        for name in (session_agent, *names):
            resolved = canonical.get(str(name or "").casefold())
            if resolved is None:
                # Unknown Agents are reported by the command itself.
                continue
            denied = self._guard_agent_management_access(request, resolved)
            if denied is not None:
                return denied
        return None

    @staticmethod
    def _workzone_profile_ready(runtime, metadata: dict) -> bool:
        return bool(
            runtime is not None and metadata.get("online") is True
            and metadata.get("workzone_revisioned_profile") is True
        )

    async def handle_agent_workzone_set(self, request):
        return await self._handle_agent_workzone_mutation(request, removing=False)

    async def handle_agent_workzone_delete(self, request):
        return await self._handle_agent_workzone_mutation(request, removing=True)

    async def _handle_agent_workzone_mutation(self, request, *, removing: bool):
        """Publish one confirmed Agent Workzone profile revision through PAO."""
        from orchestrator import runtime_workzone
        from orchestrator.workzone import configured_workzone_slot, normalize_workzone_state

        name = str(request.match_info.get("name") or "").strip()
        denied = self._guard_agent_management_access(request, name)
        if denied is not None:
            return denied

        phase, dispatched = "prepare", False
        try:
            runtime = self._runtime_map().get(name.casefold())
            row = next((item for item in self._load_agent_rows() if item.get("name") == name), None)
            if runtime is None or row is None:
                return web.json_response({"ok": False, "error": "agent not found"}, status=404)
            metadata = self._metadata_for_agent(row, runtime)
            if not self._workzone_profile_ready(runtime, metadata):
                return web.json_response({"ok": False, "error_code": "workzone_unavailable"}, status=503)
            owner = self._v1_owner_id(request)
            if owner is None:
                return web.json_response({"ok": False, "error": "not authenticated"}, status=401)
            slot = str(request.match_info.get("slot") or "")
            try:
                payload = await request.json()
            except Exception:
                payload = {}
            if removing and (not isinstance(payload, dict)
                             or payload.get("authorization") != "explicit_user_authorization"):
                return web.json_response({"ok": False, "error": "explicit confirmation required"}, status=403)
            if not isinstance(payload, dict) or not re.fullmatch(r"(?:main|[1-9])", slot):
                return web.json_response({"ok": False, "error_code": "invalid_target"}, status=400)
            expected = payload.get("expected_revision")
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
                return web.json_response({"ok": False, "error_code": "invalid_action"}, status=400)
            if removing:
                if set(payload) != {"expected_revision", "authorization"}:
                    return web.json_response({"ok": False, "error_code": "invalid_action"}, status=400)
            else:
                raw_path = payload.get("path")
                if (set(payload) != {"expected_revision", "mode", "path"}
                    or not isinstance(payload.get("mode"), str)
                    or payload["mode"] not in {"add", "replace"}
                    or not isinstance(raw_path, str) or not raw_path.strip()
                    or len(raw_path) > 4096 or re.search(r"[\x00-\x1f\x7f]", raw_path)):
                    return web.json_response({"ok": False, "error_code": "invalid_action"}, status=400)

            phase = "read"
            state = normalize_workzone_state(
                self.session_store.get_agent_workzone_set(owner_id=owner, agent_id=name)
            )
            if int(state["revision"]) != expected:
                return web.json_response({"ok": False, "error_code": "workzone_revision_conflict"}, status=409)
            current = configured_workzone_slot(state, slot)
            if not removing and payload["mode"] == "add" and current is not None:
                return web.json_response({"ok": False, "error_code": "workzone_slot_occupied"}, status=409)
            if (removing or payload.get("mode") == "replace") and current is None:
                return web.json_response({"ok": False, "error_code": "workzone_slot_missing"}, status=409)
            if not removing:
                workspace = str(metadata.get("workspace_dir") or "").strip()
                if not workspace:
                    return web.json_response({"ok": False, "error_code": "workzone_unavailable"}, status=503)
                phase = "validate"
                try:
                    _, path = runtime_workzone.validate_workzone_path(
                        state=state, slot_id=slot, raw_path=raw_path,
                        project_root=Path(self.global_config.project_root), workspace_dir=Path(workspace),
                    )
                except ValueError as exc:
                    return self._admin_operation_failure_response(
                        request, exc, operation="workzone", phase=phase,
                        error_code="workzone_path_invalid", status=400,
                    )
                except OSError as exc:
                    return self._admin_operation_failure_response(
                        request, exc, operation="workzone", phase=phase,
                        error_code="workzone_path_unavailable", status=503,
                    )
            phase, dispatched = "persist", True
            try:
                if removing:
                    updated = self.session_store.delete_agent_workzone_slot(
                        owner_id=owner, agent_id=name, slot_id=slot,
                        expected_revision=expected, source="frontend_workzone",
                    )
                else:
                    updated = self.session_store.set_agent_workzone_slot(
                        owner_id=owner, agent_id=name, slot_id=slot, path=str(path),
                        enabled=True if payload["mode"] == "add" else None,
                        expected_revision=expected, source="frontend_workzone",
                    )
            except SessionConflict:
                return web.json_response({"ok": False, "error_code": "workzone_revision_conflict"}, status=409)

            phase = "presentation"
            return web.json_response({
                "ok": True, "agent": name, "slot": slot,
                "revision": int(updated["revision"]), "activation": "next_request",
            }, headers={"Cache-Control":"no-store"})
        except Exception as exc:
            return self._admin_operation_failure_response(
                request, exc, operation="workzone", phase=phase,
                error_code="outcome_unknown" if dispatched else "workzone_unavailable", dispatched=dispatched, status=503,
            )


    @staticmethod
    def _parked_topic_guarded_writes_ready(runtime, metadata: dict) -> bool:
        if runtime is None or metadata.get("online") is not True:
            return False
        store = getattr(runtime, "parked_topics", None)
        return callable(getattr(store, "delete_if_unchanged", None)) or (
            metadata.get("parked_topic_guarded_writes") is True
        )

    async def handle_agent_parked_topic_conditional_delete(self, request):
        """Remove only the confirmed parked record, never the conversation."""
        from orchestrator.parked_topics import ParkedTopicConflict, ParkedTopicStore

        agent_name = str(request.match_info.get("name") or "").strip()
        denied = self._guard_agent_management_access(request, agent_name)
        if denied is not None:
            return denied

        phase, dispatched = "prepare", False
        try:
            runtime = self._runtime_map().get(agent_name.casefold())
            if runtime is None:
                return web.json_response({"ok": False, "error": "agent not found"}, status=404)
            slot = str(request.match_info.get("slot") or "")
            try:
                payload = await request.json()
            except Exception:
                payload = {}
            if not isinstance(payload, dict) or payload.get("authorization") != "explicit_user_authorization":
                return web.json_response({"ok": False, "error": "explicit confirmation required"}, status=403)
            revision = payload.get("expected_revision")
            if (set(payload) != {"authorization", "expected_revision"}
                or not re.fullmatch(r"[1-9][0-9]{0,15}", slot) or int(slot) > 9007199254740991
                or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)):
                return web.json_response({"ok": False, "error": "invalid slot or revision"}, status=400)

            row = next((item for item in self._load_agent_rows() if item.get("name") == agent_name), None)
            if row is None:
                return web.json_response({"ok": False, "error": "agent not found"}, status=404)
            metadata = self._metadata_for_agent(row, runtime)
            if not self._parked_topic_guarded_writes_ready(runtime, metadata):
                return web.json_response({"ok": False, "error_code": "parked_topics_unavailable"}, status=503)
            store = getattr(runtime, "parked_topics", None)
            if not callable(getattr(store, "delete_if_unchanged", None)):
                workspace = str(metadata.get("workspace_dir") or "").strip()
                if not workspace:
                    return web.json_response({"ok": False, "error_code": "parked_topics_unavailable"}, status=503)
                store = ParkedTopicStore(Path(workspace))
            canonical_agent = str(getattr(runtime, "name", agent_name))
            try:
                phase, dispatched = "persist", True
                store.delete_if_unchanged(int(slot), expected_revision=revision, agent_name=canonical_agent)
            except (ParkedTopicConflict, ConfigConflictError):
                return web.json_response({"ok": False, "error_code": "snapshot_changed"}, status=409)

            return web.json_response({"ok": True, "agent": canonical_agent, "slot": int(slot)})
        except Exception as exc:
            return self._admin_operation_failure_response(
                request, exc, operation="parked_delete", phase=phase,
                error_code="outcome_unknown" if isinstance(exc, ConfigDurabilityError) else "parked_topics_unavailable", dispatched=dispatched, status=503,
            )


    async def handle_agent_sys_prompt_conditional_delete(self, request):
        """Clear a local PCM slot only if it still matches the confirmed view."""
        from orchestrator.bridge_memory import (
            SysPromptManager, SysPromptSemanticConflict, sys_prompt_deletion_revision,
        )

        agent_name = str(request.match_info.get("name") or "").strip()
        denied = self._guard_agent_management_access(request, agent_name)
        if denied is not None:
            return denied

        phase, dispatched = "prepare", False
        try:
            runtime = self._runtime_map().get(agent_name.casefold())
            if runtime is None:
                return web.json_response({"ok": False, "error": "agent not found"}, status=404)
            slot = str(request.match_info.get("slot") or "")
            try:
                payload = await request.json()
            except Exception:
                payload = {}
            if not isinstance(payload, dict) or payload.get("authorization") != "explicit_user_authorization":
                return web.json_response({"ok": False, "error": "explicit confirmation required"}, status=403)
            revision = payload.get("expected_revision")
            if slot not in {str(index) for index in range(1, 11)} or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
                return web.json_response({"ok": False, "error": "invalid slot or revision"}, status=400)
            manager = getattr(runtime, "sys_prompt_manager", None)
            if manager is None:
                # Shared Function workers use a runtime facade; resolve the same
                # workspace used by the overview and the canonical PCM store.
                row = next((item for item in self._load_agent_rows()
                            if item.get("name") == agent_name), None)
                if row is None:
                    return web.json_response({"ok": False, "error": "agent not found"}, status=404)
                metadata = self._metadata_for_agent(row, runtime)
                workspace = str(metadata.get("workspace_dir") or "").strip()
                if not workspace:
                    return web.json_response({"ok": False, "error": "local system prompts unavailable"}, status=503)
                manager = SysPromptManager(Path(workspace))
            if getattr(manager, "scope", None) != "local" or getattr(manager, "shared", False):
                return web.json_response({"ok": False, "error": "local system prompts unavailable"}, status=503)
            phase = "read"
            try:
                before = manager.get_slot(slot)
                canonical_agent = str(getattr(runtime, "name", agent_name))
                if not before.get("text") or sys_prompt_deletion_revision(
                    slot, before, agent_name=canonical_agent,
                ) != revision:
                    return web.json_response({"ok": False, "error_code": "snapshot_changed"}, status=409)
                phase, dispatched = "persist", True
                manager.delete(slot, expected_slot=before)
            except (SysPromptSemanticConflict, ConfigConflictError):
                return web.json_response({"ok": False, "error_code": "snapshot_changed"}, status=409)

            return web.json_response({"ok": True, "agent": canonical_agent, "slot": slot})
        except Exception as exc:
            return self._admin_operation_failure_response(
                request, exc, operation="sys_delete", phase=phase,
                error_code="outcome_unknown" if dispatched else "sys_prompt_unavailable", dispatched=dispatched, status=503,
            )


    async def handle_agent_document(self, request):
        """Read or revision-check a user-edited canonical Agent document."""
        from orchestrator.agent_pcm_edit import MAX_AGENT_PCM_BYTES, read_agent_pcm, replace_agent_pcm
        from orchestrator.pcm import PCMValidationError

        name = str(request.match_info.get("name") or "").strip()
        denied = self._guard_agent_management_access(request, name)
        if denied is not None:
            return denied
        row = next((item for item in self._load_agent_rows() if item.get("name") == name), None)
        if row is None:
            return web.json_response({"ok": False, "error_code": "agent_not_found"}, status=404)
        runtime = self._runtime_map().get(name.casefold())
        metadata = self._metadata_for_agent(row, runtime)
        workspace = str(metadata.get("workspace_dir") or "").strip()
        if not workspace:
            return web.json_response({"ok": False, "error_code": "pcm_unavailable"}, status=503)
        try:
            if request.method == "GET":
                result = await asyncio.to_thread(read_agent_pcm, workspace)
            else:
                chunks = bytearray()
                async for chunk in request.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > 6 * MAX_AGENT_PCM_BYTES + 4096:
                        return web.json_response({"ok": False, "error_code": "pcm_too_large"}, status=413)
                try:
                    payload = json.loads(chunks.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = None
                if not isinstance(payload, dict) or set(payload) != {"expected_revision", "content"}:
                    return web.json_response({"ok": False, "error_code": "invalid_action"}, status=400)
                result = await asyncio.to_thread(
                    replace_agent_pcm, workspace, payload["expected_revision"], payload["content"],
                )
        except PCMValidationError as exc:
            status = 409 if exc.code == "pcm_conflict" else 413 if exc.code == "pcm_too_large" else 400
            if exc.code in {"pcm_unreadable", "pcm_missing", "pcm_symlink_forbidden"}:
                status = 503
            return web.json_response({"ok": False, "error_code": exc.code}, status=status,
                                     headers={"Cache-Control": "no-store"})
        except (OSError, TimeoutError):
            return web.json_response({"ok": False, "error_code": "outcome_unknown"}, status=503,
                                     headers={"Cache-Control": "no-store"})
        return web.json_response({"ok": True, **result}, headers={"Cache-Control": "no-store"})

    async def handle_agent_overview(self, request):
        name = str(request.match_info.get("name") or "").strip()
        runtime_map = self._runtime_map()
        agent_rows = self._load_agent_rows()
        if self._is_governed_profile():
            user = self._enterprise_user_from_request(request)
            if user is None:
                return web.json_response(
                    {"ok": False, "error": "not authenticated"}, status=401
                )
            agent_rows = self._filter_enterprise_agent_rows_for_user(user, agent_rows)
        agent_row = next((row for row in agent_rows if row["name"] == name), None)
        if agent_row is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )

        runtime = runtime_map.get(name)
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return web.json_response(
                {"ok": False, "error": "not authenticated"}, status=401
            )
        metadata = await asyncio.to_thread(self._metadata_for_agent, agent_row, runtime)
        desired_workzone_state = await asyncio.to_thread(
            self.session_store.get_agent_workzone_set, owner_id=owner_id, agent_id=name,
        )
        overview = await asyncio.to_thread(build_agent_overview,
            metadata=metadata,
            workspace_dir=Path(metadata["workspace_dir"]),
            runtime=runtime,
            desired_workzone_state=desired_workzone_state,
        )
        if (self._workzone_profile_ready(runtime, metadata)
            and self._guard_agent_management_access(request, name) is None
            and int(overview["workzone"]["revision"]) == int(desired_workzone_state["revision"])):
            overview["workzone"]["management_supported"] = True
        can_view_revisions = self._can_view_deletion_revision(request, name)
        if not can_view_revisions:
            for slot in overview.get("system_prompts", {}).get("slots", []):
                slot.pop("deletion_revision", None)
        if not can_view_revisions or not self._parked_topic_guarded_writes_ready(runtime, metadata):
            for topic in overview.get("parked_topics", {}).get("topics", []):
                topic.pop("deletion_revision", None)
        response = web.json_response({"ok": True, "overview": overview})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def handle_transcript_recent(self, request):
        name = request.match_info["name"]
        limit = max(1, min(int(request.query.get("limit", 50)), 200))
        agent_row = next(
            (row for row in self._load_agent_rows() if row["name"] == name), None
        )
        if agent_row is None:
            return web.json_response({"error": "agent not found"}, status=404)
        return self._chat_transcript_response(request, name, limit=limit)

    async def handle_transcript_poll(self, request):
        name = request.match_info["name"]
        offset = int(request.query.get("offset", 0))
        raw_history_generation = request.query.get("history_generation")
        try:
            history_generation = (
                int(raw_history_generation)
                if raw_history_generation is not None
                else None
            )
        except (TypeError, ValueError):
            return web.json_response(
                {
                    "ok": False,
                    "error": "history_generation must be a positive integer",
                    "error_code": "invalid_history_generation",
                },
                status=400,
            )
        if history_generation is not None and history_generation < 1:
            return web.json_response(
                {
                    "ok": False,
                    "error": "history_generation must be a positive integer",
                    "error_code": "invalid_history_generation",
                },
                status=400,
            )
        raw_message_cursor = request.query.get("message_cursor")
        try:
            message_cursor = (
                int(raw_message_cursor) if raw_message_cursor is not None else None
            )
        except (TypeError, ValueError):
            return web.json_response(
                {
                    "ok": False,
                    "error": "message_cursor must be a non-negative integer",
                    "error_code": "invalid_message_cursor",
                },
                status=400,
            )
        if message_cursor is not None and message_cursor < 0:
            return web.json_response(
                {
                    "ok": False,
                    "error": "message_cursor must be a non-negative integer",
                    "error_code": "invalid_message_cursor",
                },
                status=400,
            )
        agent_row = next(
            (row for row in self._load_agent_rows() if row["name"] == name), None
        )
        if agent_row is None:
            return web.json_response({"error": "agent not found"}, status=404)
        return self._chat_transcript_response(
            request,
            name,
            offset=offset,
            known_history_generation=history_generation,
            after_message_ordinal=message_cursor,
        )

    async def handle_transcript_attachment(self, request):
        """Serve one attachment already visible in the shared conversation."""

        name = request.match_info["name"]
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        agent_row = next(
            (row for row in self._load_agent_rows() if row["name"] == name), None
        )
        if agent_row is None:
            return web.json_response({"error": "agent not found"}, status=404)
        try:
            attachment = self.session_store.visible_agent_message_attachment(
                owner_id=owner_id,
                agent_id=name,
                message_id=request.match_info["message_id"],
                attachment_id=request.match_info["attachment_id"],
            )
            raw_path = str(attachment.get("local_ref") or "").strip()
            if not raw_path:
                raise SessionNotFound("visible attachment is unavailable")
            candidate = Path(raw_path).resolve(strict=True)

            mime_type = str(attachment.get("mime_type") or "").strip().casefold()
            if not mime_type or mime_type == "application/octet-stream":
                guessed, _ = mimetypes.guess_type(candidate.name)
                if guessed:
                    mime_type = guessed.casefold()
            if not mime_type:
                mime_type = "application/octet-stream"

            # Unified attachment delivery contract: MIME drives presentation
            # (inline vs attachment) only, never admission.  The historic
            # image preview allowlist remains the inline allowlist.
            inline_ok = (
                mime_type in _TRANSCRIPT_IMAGE_PREVIEW_MIME_TYPES
                or mime_type.startswith("audio/")
                or mime_type.startswith("video/")
                or mime_type in {"text/plain", "application/pdf"}
            )
            dangerous = (
                mime_type
                in {
                    "text/html",
                    "application/xhtml+xml",
                    "image/svg+xml",
                    "application/javascript",
                    "text/javascript",
                }
                or "+xml" in mime_type
            )
            disposition_inline = inline_ok and not dangerous

            runtime = self._runtime_map().get(name)
            configured_media = getattr(self.global_config, "base_media_dir", None)
            bridge_home = Path(
                getattr(self.global_config, "bridge_home", None)
                or getattr(self.global_config, "project_root", None)
                or self.config_path.parent
            ).resolve()
            allowed_roots = {
                Path(value).resolve()
                for value in (
                    getattr(runtime, "media_dir", None),
                    getattr(runtime, "workspace_dir", None),
                    (Path(configured_media) / name if configured_media else None),
                    (Path(configured_media) / "session_attachments" if configured_media else None),
                    (Path(configured_media) if configured_media else None),
                    getattr(self.session_store, "attachment_files_root", None),
                    getattr(
                        getattr(self.session_store, "audio_assets", None),
                        "files_root",
                        None,
                    ),
                    bridge_home / "media" / name,
                    bridge_home / "media" / "session_attachments",
                    bridge_home / "media",
                )
                if value
            }
            if not allowed_roots or not any(
                candidate.is_relative_to(root) for root in allowed_roots
            ):
                raise SessionConflict(
                    "visible attachment is outside an approved media directory"
                )
            expected_size = int(attachment.get("size_bytes") or 0)
            actual_size = candidate.stat().st_size
            is_download = str(
                request.query.get("download") or ""
            ).strip().casefold() in {"1", "true", "yes"}
            size_limit = (
                25 * 1024 * 1024
                if disposition_inline and not is_download
                else MAX_SESSION_ATTACHMENT_BYTES
            )
            if actual_size > size_limit:
                raise SessionConflict("visible attachment exceeds the allowed size limit")
            if expected_size and expected_size != actual_size:
                raise SessionConflict("visible attachment size changed")
            payload = candidate.read_bytes()
            expected_digest = str(attachment.get("sha256") or "").strip().casefold()
            if expected_digest and hashlib.sha256(payload).hexdigest() != expected_digest:
                raise SessionConflict("visible attachment content changed")

            disposition_type = "attachment" if (is_download or not disposition_inline) else "inline"
            filename = str(attachment.get("filename") or candidate.name).strip()
            from urllib.parse import quote
            try:
                filename.encode("ascii")
                clean_name = filename.replace('"', '\\"')
                content_disposition = f'{disposition_type}; filename="{clean_name}"'
            except UnicodeEncodeError:
                encoded_name = quote(filename)
                content_disposition = f"{disposition_type}; filename*=UTF-8''{encoded_name}"

            return web.Response(
                body=payload,
                content_type=mime_type,
                headers={
                    "Cache-Control": "private, no-store",
                    "Content-Disposition": content_disposition,
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except FileNotFoundError:
            return self._v1_error(
                SessionNotFound("visible attachment is unavailable")
            )
        except Exception as exc:
            return self._v1_error(exc)

    def _chat_transcript_response(
        self,
        request,
        name,
        *,
        limit=200,
        offset=None,
        known_history_generation=None,
        after_message_ordinal=None,
    ):
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return web.json_response(
                {"ok": False, "error": "not authenticated", "error_code": "not_authenticated"},
                status=401,
            )
        session = self.session_store.resolve_primary_session(
            owner_id=owner_id,
            agent_id=name,
        )
        payload = build_chat_projection(
            self.session_store,
            session=session,
            owner_id=owner_id,
            offset=offset,
            limit=limit,
            known_history_generation=known_history_generation,
            after_message_ordinal=after_message_ordinal,
        )
        return web.json_response(payload)

    async def _cancel_selected_run_result(self, run, *, owner_id: str, reason: str, source: str):
        """Cancel one PAO-selected Run without coupling the result to HTTP."""

        def audit(status, error_code=""):
            self.session_store.record_run_control(
                run["run_id"], owner_id=owner_id, source=source, status=status,
                reason=reason, error_code=error_code,
            )

        audit("requested")
        runtime = self._runtime_map().get(run["agent_id"])
        cancel = getattr(runtime, "cancel_session_run", None) if runtime is not None else None
        if not callable(cancel):
            audit("unavailable", "run_cancel_unavailable")
            return ({"ok": False, "error_code": "run_cancel_unavailable",
                     "error": "The selected Agent Worker is unavailable."}, 503)
        try:
            result = await cancel(
                owner_id=owner_id, session_id=run["session_id"],
                run_id=run["run_id"], request_id=run["request_id"], reason=reason,
            )
        except Exception:
            audit("outcome_unknown", "worker_cancel_outcome_unknown")
            raise
        audit(str(result.get("status") or "outcome_unknown"), str(result.get("error_code") or ""))
        status = 200 if result.get("ok") and result.get("terminal") else (
            202 if result.get("ok") else 409
        )
        return dict(result), status

    async def _cancel_selected_run(self, run, *, owner_id: str, reason: str, source: str):
        result, status = await self._cancel_selected_run_result(
            run, owner_id=owner_id, reason=reason, source=source,
        )
        return web.json_response(result, status=status)

    async def handle_request_cancel(self, request):
        """Resolve the request through PAO and ask its Worker to stop that Run."""
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            name = str(request.match_info.get("name") or "")
            request_id = str(request.match_info.get("request_id") or "")
            payload = await request.json() if getattr(request, "can_read_body", True) else {}
            if not isinstance(payload, dict):
                raise ValueError("cancel payload must be an object")
            if not payload.get("session_id") or not payload.get("run_id"):
                raise ValueError("session_id and run_id are required for cancellation")
            run = self.session_store.get_run_by_request(
                request_id, owner_id=owner, agent_id=name,
            )
            if (payload["session_id"] != run["session_id"]
                    or payload["run_id"] != run["run_id"]):
                raise SessionNotFound("request not found in selected Session Run")
            return await self._cancel_selected_run(
                run, owner_id=owner,
                reason=str(payload.get("reason") or "cancelled_by_user")[:160],
                source="backend_api.request_cancel",
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_request_activity(self, request):
        """Return an owner-scoped live stream with a durable Run fallback."""

        name = str(request.match_info.get("name") or "").strip()
        request_id = str(request.match_info.get("request_id") or "").strip()
        runtime = self._runtime_map().get(name)
        if runtime is None:
            return web.json_response(
                {
                    "ok": False,
                    "error": "agent not found",
                    "error_code": "agent_not_found",
                },
                status=404,
            )
        poll_activity = getattr(runtime, "poll_request_activity", None)
        store = getattr(runtime, "request_activity", None)
        if store is None and not callable(poll_activity):
            return web.json_response(
                {
                    "ok": False,
                    "error": "request activity unavailable",
                    "error_code": "request_activity_unavailable",
                },
                status=501,
            )
        try:
            after_sequence = max(0, int(request.query.get("after_sequence", 0)))
            limit = max(1, min(int(request.query.get("limit", 100)), 256))
        except (TypeError, ValueError):
            return web.json_response(
                {
                    "ok": False,
                    "error": "invalid activity cursor",
                    "error_code": "invalid_activity_cursor",
                },
                status=400,
            )
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return web.json_response(
                {
                    "ok": False,
                    "error": "not authenticated",
                    "error_code": "not_authenticated",
                },
                status=401,
            )
        try:
            run = await self._frontend_read(
                "frontend.run.by_request",
                self.session_store.get_run_by_request,
                request_id,
                owner_id=owner_id,
                agent_id=name,
            )
        except SessionNotFound:
            return web.json_response(
                {
                    "ok": False,
                    "error": "request activity not found",
                    "error_code": "request_activity_not_found",
                },
                status=404,
            )
        except FrontendReadBusy as exc:
            return self._frontend_read_busy_response(exc)
        if callable(poll_activity):
            result = await poll_activity(
                request_id,
                after_sequence=after_sequence,
                limit=limit,
            )
        else:
            result = store.poll(
                request_id,
                after_sequence=after_sequence,
                limit=limit,
            )
        identity = {
            "session_id": run["session_id"],
            "run_id": run["run_id"],
            "request_id": run["request_id"],
            "agent_id": run["agent_id"],
            "context_generation": int(run["context_generation"]),
        }
        failure = None
        if result.get("state") == "failed" or run.get("state") == "failed":
            try:
                failure = await self._frontend_read(
                    "frontend.run.failure_detail",
                    self.session_store.request_failure_detail,
                    request_id,
                    owner_id=owner_id,
                    agent_id=name,
                )
            except FrontendReadBusy as exc:
                return self._frontend_read_busy_response(exc)
        if result.get("ok"):
            result = _public_request_activity(runtime, result)
            result.update(identity)
            if str(run.get("state") or "") in TERMINAL_RUN_STATES:
                result["state"] = str(run["state"])
                result["terminal"] = True
                result["success"] = run["state"] == "completed"
            if failure is not None:
                result["failure"] = failure
            return web.json_response(result)

        def _epoch(value: object) -> float | None:
            text = str(value or "").strip()
            if not text:
                return None
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None

        state = str(run.get("state") or "queued")
        terminal = state in TERMINAL_RUN_STATES
        recovered = {
            "ok": True,
            **identity,
            "state": state,
            "terminal": terminal,
            "success": state == "completed" if terminal else None,
            "created_at": _epoch(run.get("created_at")),
            "started_at": _epoch(run.get("started_at")),
            "completed_at": _epoch(run.get("completed_at")),
            "latest_sequence": after_sequence,
            "events": [],
            "recovered_from": "session_store",
            "replay_complete": False,
            "presentation_available": False,
            "expects_final": bool(run.get("final_message_id")) if terminal else None,
        }
        if failure is not None:
            recovered["failure"] = failure
        return web.json_response(recovered)

    async def handle_project_chat_log(self, request):
        name = request.match_info["name"]
        project = request.match_info["project"]
        limit = int(request.query.get("limit", 100))
        agent_row = next(
            (row for row in self._load_agent_rows() if row["name"] == name), None
        )
        if agent_row is None:
            return web.json_response({"error": "agent not found"}, status=404)
        import re

        slug = re.sub(r"['\"]", "", project.lower())
        slug = re.sub(r"[^a-z0-9]+", "_", slug).strip("_") or "default"
        workspace_dir = Path(
            agent_row.get("workspace_dir")
            or (self.global_config.project_root / "workspaces" / name)
        )
        chat_log = workspace_dir / "projects" / slug / "chat_log.jsonl"
        if not chat_log.exists():
            return web.json_response({"entries": [], "count": 0})
        entries = []
        with open(chat_log, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except Exception:
                        pass
        return web.json_response({"entries": entries[-limit:], "count": len(entries)})

    def _v1_owner_id(self, request) -> str | None:
        if self._is_governed_profile():
            user = self._enterprise_user_from_request(request)
            return f"enterprise:{user.id}" if user is not None else None
        return SessionStore.owner_id_for(self.global_config)
    @staticmethod
    def _frontend_settings_capability() -> dict[str, Any]:
        return {
            "type": "hashi.frontend-settings",
            "version": 1,
            "authority": "HASHI Frontend Connector",
            "scope": "authenticated_owner_agent",
            "target_fields": ["instance_id", "agent_id"],
            "operation_envelope": {
                "type": "hashi.frontend-settings-operation",
                "version": 1,
                "required_fields": ["request_id", "target", "operation", "payload"],
            },
            "operations": [
                "privacy.read",
                "privacy.set_level",
                "permissions.read",
                "permissions.set_access_scope",
                "activity.scheduler.list",
                "activity.scheduler.create",
                "activity.scheduler.update",
                "activity.scheduler.delete",
            ],
            "privacy_levels": [0, 1, 2],
            "autonomy_risk_ladder": False,
        }

    def _frontend_settings_target(self, request, instance_id: str):
        expected_instance = str(
            getattr(self.global_config, "instance_id", "") or ""
        ).strip()
        if not expected_instance:
            return None, None, web.json_response(
                {"ok": False, "error_code": "instance_identity_unavailable"},
                status=503,
            )
        requested_instance = str(instance_id or "").strip()
        if not requested_instance:
            return None, None, web.json_response(
                {"ok": False, "error_code": "settings_target_required"},
                status=400,
            )
        if requested_instance != expected_instance:
            return None, None, web.json_response(
                {"ok": False, "error_code": "settings_target_instance_mismatch"},
                status=409,
            )
        requested_agent = str(
            request.match_info.get("agent_id") or ""
        ).strip().casefold()
        runtime = self._runtime_map().get(requested_agent)
        if runtime is None:
            return None, None, web.json_response(
                {"ok": False, "error_code": "agent_not_found"},
                status=404,
            )
        target = {
            "instance_id": expected_instance,
            "agent_id": str(getattr(runtime, "name", requested_agent)).casefold(),
        }
        return runtime, target, None

    async def _frontend_settings_envelope(
        self, request, *, operation: str, expected_instance: str | None = None
    ):
        if self._strict_authenticated_owner(request) is None:
            return None, None, None, web.json_response(
                {"ok": False, "error_code": "not_authenticated"},
                status=401,
            )
        try:
            envelope = await request.json()
        except Exception:
            return None, None, None, web.json_response(
                {"ok": False, "error_code": "settings_envelope_invalid"},
                status=400,
            )
        if not isinstance(envelope, dict):
            return None, None, None, web.json_response(
                {"ok": False, "error_code": "settings_envelope_invalid"},
                status=400,
            )
        request_id = str(envelope.get("request_id") or "").strip()
        if (
            envelope.get("type") != "hashi.frontend-settings-operation"
            or envelope.get("version") != 1
            or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id)
            or envelope.get("operation") != operation
            or not isinstance(envelope.get("target"), dict)
            or not isinstance(envelope.get("payload"), dict)
        ):
            return None, None, None, web.json_response(
                {"ok": False, "error_code": "settings_envelope_invalid"},
                status=400,
            )
        runtime, target, error = self._frontend_settings_target(
            request, envelope["target"].get("instance_id")
        )
        if error is not None:
            return None, None, None, error
        if (
            str(envelope["target"].get("agent_id") or "").strip().casefold()
            != target["agent_id"]
        ):
            return None, None, None, web.json_response(
                {"ok": False, "error_code": "settings_target_agent_mismatch"},
                status=409,
            )
        if expected_instance and target["instance_id"] != expected_instance:
            return None, None, None, web.json_response(
                {"ok": False, "error_code": "settings_target_instance_mismatch"},
                status=409,
            )
        return runtime, target, envelope, None

    @staticmethod
    def _frontend_settings_scheduler_response(
        response, *, target: dict[str, str], request_id: str
    ):
        try:
            result = json.loads(response.body.decode("utf-8"))
        except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
            return web.json_response(
                {"ok": False, "error_code": "scheduler_response_invalid"},
                status=502,
            )
        if not isinstance(result, dict):
            return web.json_response(
                {"ok": False, "error_code": "scheduler_response_invalid"},
                status=502,
            )
        if response.status >= 400 or result.get("ok") is False:
            return web.json_response(
                {
                    "ok": False,
                    "error_code": str(
                        result.get("error_code")
                        or result.get("error")
                        or "scheduler_operation_failed"
                    )[:240],
                    "contract": {"type": "hashi.frontend-settings", "version": 1},
                    "request_id": request_id,
                    "target": target,
                },
                status=response.status,
            )
        return web.json_response(
            {
                "ok": True,
                "contract": {"type": "hashi.frontend-settings", "version": 1},
                "request_id": request_id,
                "target": target,
                "result": result,
            },
            status=response.status,
            headers={"Cache-Control": "private, no-store"},
        )

    async def _authorize_live_voice(
        self, request, operation: str, payload: dict
    ) -> dict[str, Any]:
        owner_id = self._v1_owner_id(request)
        if not owner_id:
            from orchestrator.frontend_live_voice.protocol import LiveVoiceError
            raise LiveVoiceError("live_not_authenticated", 401)
        return {"owner_id": owner_id, "admin": self._check_admin_auth(request)}

    async def _admit_live_voice_run(
        self, binding, proposal, idempotency_key: str
    ) -> dict[str, str]:
        """Enter delegated speech through the selected Agent's normal PAO ingress."""

        from orchestrator.frontend_live_voice.protocol import LiveVoiceError

        try:
            self._require_live_voice_session_scope(owner_id=binding.owner_id, agent_id=binding.agent_id,
                session_id=binding.session_id, context_generation=binding.context_generation)
        except LiveVoiceError as exc:
            # This check is strictly before invoking the Worker. Its code can
            # close an admission receipt as rejected, unlike an uncertain RPC.
            raise LiveVoiceError("live_admission_scope_changed", 409) from exc
        from orchestrator.phone_context_handoff import PhoneContextError, load_handoff
        try:
            snapshot = load_handoff(self.session_store, str(proposal.phone_context_handoff_id or ""),
                owner_id=binding.owner_id, agent_id=binding.agent_id,
                session_id=binding.session_id, context_generation=binding.context_generation)
            for key, value in (("call_id", binding.call_id), ("call_epoch", binding.call_epoch),
                ("delegation_id", proposal.delegation_id), ("proposal_version", proposal.version),
                ("proposal_digest", proposal.digest)):
                if str(snapshot.get(key)) != str(value):
                    raise PhoneContextError("phone_context_scope_changed", source=binding.session_id)
        except PhoneContextError as exc:
            raise LiveVoiceError(exc.code, 409) from exc
        runtime = self._runtime_map().get(binding.agent_id)
        if runtime is None:
            raise LiveVoiceError("live_agent_unavailable", 503)
        try:
            request_id = await runtime.enqueue_request(
                runtime._primary_chat_id(),
                proposal.execution_text or proposal.text,
                "session-api",
                proposal.text[:160],
                deliver_to_telegram=True,
                idempotency_key=idempotency_key,
                request_metadata={
                    "session_id": binding.session_id,
                    "owner_id": binding.owner_id,
                    "session_surface": "workbench",
                    "session_channel_key": "default",
                    "session_message_text": proposal.text,
                    "session_message_display_text": proposal.text,
                    "session_context_generation": binding.context_generation,
                    "live_voice": {
                        "phone_context_handoff_id": proposal.phone_context_handoff_id,
                        "call_id": binding.call_id,
                        "call_epoch": binding.call_epoch,
                        "delegation_id": proposal.delegation_id,
                        "proposal_version": proposal.version,
                        "proposal_digest": proposal.digest,
                    },
                },
            )
            if not request_id:
                raise LiveVoiceError("live_admission_rejected", 409)
            run = self.session_store.get_run_by_request(str(request_id))
        except LiveVoiceError:
            raise
        except Exception as exc:
            raise LiveVoiceError("live_outcome_unknown", 502) from exc
        if (
            run["session_id"] != binding.session_id
            or run["agent_id"] != binding.agent_id
            or int(run["context_generation"]) != binding.context_generation
        ):
            raise LiveVoiceError("live_scope_changed", 409)
        return {
            "request_id": str(request_id),
            "run_id": str(run["run_id"]),
            "message_id": str(run["user_message_id"]),
        }

    async def _live_voice_action_operation(self, binding, operation: str, **payload) -> dict[str, Any]:
        from orchestrator.frontend_live_voice.protocol import LiveVoiceError

        runtime = self._runtime_map().get(binding.agent_id)
        if runtime is None:
            raise LiveVoiceError("live_agent_unavailable", 503)
        params = {"scope": binding.public_scope(), "owner_id": binding.owner_id, **payload}
        operation_port = getattr(runtime, "phone_action_operation", None)
        if callable(operation_port):
            return dict(await operation_port(operation, params))
        from orchestrator.frontend_live_voice.worker_actions import handle_phone_action_operation

        return await handle_phone_action_operation(runtime, operation, params)

    async def _judge_live_voice_action(self, binding, state) -> dict[str, Any]:
        return await self._live_voice_action_operation(binding, "judge", state=state)

    async def _render_live_voice_speech(self, binding, state) -> dict[str, Any]:
        return await self._live_voice_action_operation(binding, "speak", state=state)

    async def _inspect_live_voice_action_results(self, binding, request_id, actions) -> dict[str, Any]:
        return await self._live_voice_action_operation(binding, "inspect", request_id=request_id, actions=actions)

    async def _cancel_live_voice_action(self, binding, run_id) -> dict[str, Any]:
        run = self.session_store.get_run(run_id, owner_id=binding.owner_id)
        return await self._live_voice_action_operation(binding, "cancel", request_id=run["request_id"])

    async def _poll_live_voice_run_activity(
        self, binding, request_id: str, after_sequence: int, limit: int
    ) -> dict[str, Any]:
        """Read the selected Agent's existing safe activity projection for GPT-Live."""

        from orchestrator.frontend_live_voice.protocol import LiveVoiceError

        runtime = self._runtime_map().get(binding.agent_id)
        poll = getattr(runtime, "poll_request_activity", None) if runtime is not None else None
        if not callable(poll):
            return {"ok": False, "error_code": "request_activity_unavailable"}
        try:
            run = self.session_store.get_run_by_request(
                request_id,
                owner_id=binding.owner_id,
                agent_id=binding.agent_id,
            )
        except Exception as exc:
            raise LiveVoiceError("live_run_not_found", 404) from exc
        if (
            run["session_id"] != binding.session_id
            or int(run["context_generation"]) != binding.context_generation
        ):
            raise LiveVoiceError("live_scope_changed", 409)
        result = await poll(
            request_id,
            after_sequence=max(0, int(after_sequence)),
            limit=max(1, min(int(limit), 100)),
        )
        return dict(result) if isinstance(result, Mapping) else {
            "ok": False,
            "error_code": "request_activity_unavailable",
        }

    def _agent_history_cursor_key(self) -> bytes:
        """Bind opaque paging tokens to this Function instance's authority."""

        material = self.admin_token or (
            f"{getattr(self.global_config, 'instance_id', '')}:{self.config_path}"
        )
        return hashlib.sha256(
            ("agent-history-cursor-v1\\x00" + material).encode("utf-8")
        ).digest()

    def _encode_agent_history_cursor(
        self,
        *,
        owner_id: str,
        agent_id: str,
        boundary: Mapping[str, Any],
        query_scope: str | None = None,
    ) -> str:
        payload = {
            "version": 1,
            "instance_id": str(getattr(self.global_config, "instance_id", "")),
            "owner_id": str(owner_id),
            "agent_id": str(agent_id).lower(),
            "before": dict(boundary),
        }
        if query_scope is not None:
            payload["query_scope"] = query_scope
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        signature = base64.urlsafe_b64encode(
            hmac.new(
                self._agent_history_cursor_key(), body.encode("ascii"), hashlib.sha256
            ).digest()
        ).decode("ascii").rstrip("=")
        return f"v1.{body}.{signature}"

    def _decode_agent_history_cursor(
        self,
        value: str,
        *,
        owner_id: str,
        agent_id: str,
        query_scope: str | None = None,
    ) -> dict[str, Any]:
        pieces = str(value or "").split(".")
        if len(pieces) != 3 or pieces[0] != "v1" or not all(pieces[1:]):
            raise ValueError("agent history cursor is invalid")
        body, signature = pieces[1:]
        try:
            supplied = base64.urlsafe_b64decode(
                signature + "=" * (-len(signature) % 4)
            )
        except (ValueError, binascii.Error) as exc:
            raise ValueError("agent history cursor is invalid") from exc
        expected = hmac.new(
            self._agent_history_cursor_key(), body.encode("ascii"), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError("agent history cursor is invalid")
        try:
            decoded = json.loads(
                base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
            )
        except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
            raise ValueError("agent history cursor is invalid") from exc
        if (
            not isinstance(decoded, dict)
            or decoded.get("version") != 1
            or decoded.get("instance_id")
            != str(getattr(self.global_config, "instance_id", ""))
            or decoded.get("owner_id") != str(owner_id)
            or decoded.get("agent_id") != str(agent_id).lower()
            or decoded.get("query_scope") != query_scope
            or not isinstance(decoded.get("before"), dict)
        ):
            raise ValueError("agent history cursor is invalid")
        return dict(decoded["before"])

    def _persistent_session_v1_ready(self) -> bool:
        return bool(
            PERSISTENT_SESSION_V1_QUALIFIED
            and getattr(self.global_config, "persistent_session_v1", False)
        )

    def _native_audio_chat_v1_ready(self) -> bool:
        return bool(
            self._persistent_session_v1_ready()
            and NATIVE_AUDIO_CHAT_V1_QUALIFIED
            and getattr(self.global_config, "native_audio_chat_v1", False)
        )

    def _runtime_native_audio_ready(
        self, runtime: Any, *, terminal: str | None = None
    ) -> bool:
        if not self._native_audio_chat_v1_ready():
            return False
        proxy_ready = getattr(runtime, "native_audio_ready", None)
        if getattr(runtime, "is_function_worker_proxy", False) and callable(proxy_ready):
            return bool(proxy_ready(terminal))
        manager = getattr(runtime, "voice_manager", None)
        native_enabled = getattr(manager, "native_audio_enabled", None)
        if not callable(native_enabled):
            return False
        try:
            enabled = bool(native_enabled(terminal))
        except TypeError:
            enabled = bool(native_enabled())
        if not enabled:
            return False
        from orchestrator.runtime_media import _backend_supports_native_audio_chat

        backend = getattr(
            getattr(runtime, "backend_manager", None), "current_backend", None
        )
        return _backend_supports_native_audio_chat(
            runtime, backend, terminal=terminal
        )

    async def handle_v1_session_not_ready(self, request):
        del request
        return web.json_response(
            {
                "ok": False,
                "code": "session_api_not_ready",
                "error": "Persistent Session API v1 has not passed qualification.",
            },
            status=503,
        )

    @staticmethod
    def _v1_error(error: Exception, *, status: int | None = None):
        resolved_status = status
        if resolved_status is None:
            if isinstance(error, (SessionNotFound, ConfirmationNotFoundError)):
                resolved_status = 404
            elif isinstance(
                error,
                (
                    SessionConflict,
                    IdempotencyConflict,
                    ConfirmationConflictError,
                    ConfirmationExpiredError,
                    ConfirmationSupersededError,
                ),
            ):
                resolved_status = 409
            elif isinstance(error, SysCommandContractError):
                resolved_status = (
                    413 if error.error_code == "sys_prompt_too_large" else 400
                )
            elif isinstance(error, SteerCommandContractError):
                resolved_status = error.status
            elif isinstance(error, (ValueError, TypeError)):
                resolved_status = 400
            else:
                resolved_status = 500
        return web.json_response(
            {
                "ok": False,
                "error": str(error),
                "code": str(
                    getattr(
                        error,
                        "error_code",
                        getattr(error, "code", "invalid_request"),
                    )
                ),
            },
            status=resolved_status,
        )

    # ---- Runtime Settings Phase 1 (admin-authenticated, owner-scoped) -------

    def _settings_root(self):
        """The one settings directory REST and the Supervisor must agree on."""

        bridge_home = getattr(getattr(self, "global_config", None), "bridge_home", None)
        if bridge_home:
            return Path(bridge_home)
        config_path = getattr(self, "config_path", None)
        return Path(config_path).parent if config_path else None

    async def handle_v1_settings_get(self, request):
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "error": "admin auth failed"}, status=403)
        if self._v1_owner_id(request) is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        from orchestrator.runtime_settings import snapshot

        return web.json_response({"ok": True, "settings": snapshot(root=self._settings_root())})

    async def handle_v1_settings_patch(self, request):
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "error": "admin auth failed"}, status=403)
        if self._v1_owner_id(request) is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        from orchestrator.runtime_settings import (
            ERR_REVISION_CONFLICT,
            SettingsError,
            apply_updates,
        )

        try:
            payload = await request.json()
        except Exception as exc:
            return self._v1_error(ValueError("invalid JSON body"), status=400)
        updates = payload.get("updates") if isinstance(payload, dict) else None
        if not isinstance(updates, dict) or not updates:
            return self._v1_error(
                ValueError("body must carry a non-empty 'updates' object"), status=400
            )
        expected = payload.get("expected_revision")
        if expected is not None and not isinstance(expected, str):
            return self._v1_error(
                ValueError("'expected_revision' must be a string when provided"), status=400
            )
        try:
            settings = apply_updates(
                updates,
                expected_revision=expected,
                root=self._settings_root(),
            )
        except SettingsError as exc:
            status = 409 if exc.code == ERR_REVISION_CONFLICT else 422
            return self._v1_error(ValueError(str(exc)), status=status)
        return web.json_response({"ok": True, "settings": settings})

    async def handle_v1_settings_reset(self, request):
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "error": "admin auth failed"}, status=403)
        if self._v1_owner_id(request) is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        from orchestrator.runtime_settings import (
            ERR_REVISION_CONFLICT,
            ERR_REVISION_INVALID,
            SettingsError,
            reset_settings,
        )

        try:
            payload = await request.json()
        except Exception:
            return self._v1_error(ValueError("invalid JSON body"), status=400)
        if not isinstance(payload, dict):
            return self._v1_error(ValueError("body must be a JSON object"), status=400)
        scope = payload.get("scope")
        if scope not in ("key", "group", "all"):
            return self._v1_error(
                ValueError("'scope' must be one of 'key', 'group', 'all'"), status=400
            )
        target = payload.get("target")
        if scope == "all":
            if target is not None:
                return self._v1_error(
                    ValueError("'target' must be omitted or null for scope 'all'"), status=400
                )
            target = None
        elif scope in ("key", "group") and (not isinstance(target, str) or not target.strip()):
            return self._v1_error(
                ValueError("'target' must be a non-empty string for scope key/group"), status=400
            )
        expected = payload.get("expected_revision")
        if expected is not None and not isinstance(expected, str):
            return self._v1_error(
                ValueError("'expected_revision' must be a string when provided"), status=400
            )
        try:
            settings = reset_settings(scope, target, expected_revision=expected,
                                      root=self._settings_root())
        except SettingsError as exc:
            # Every SettingsError code maps to a clean 4xx; a raw ValueError
            # must never escape as a 500.  The stable code rides along on the
            # error body so clients can branch on it.
            status = {
                ERR_REVISION_CONFLICT: 409,
                ERR_REVISION_INVALID: 400,
            }.get(exc.code, 422)
            return web.json_response(
                {"ok": False, "error": str(exc), "code": exc.code},
                status=status,
            )
        return web.json_response({"ok": True, "settings": settings})

    async def handle_v1_capabilities(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        from orchestrator.host_identity import storage_identity
        capabilities: dict[str, Any] = {
            "ok": True,
            "storage_identity": storage_identity(),
            "message_source": public_source_capabilities(),
            "private_authorization": public_private_authorization_capabilities(),
            "private_authorization_proof_version": 1,
            "settings": self._frontend_settings_capability(),
            "agent_deletion": {
                "version": "1.0",
                "supported": True,
                "preview": True,
                "quarantine": True,
            },
        }
        if self._persistent_session_v1_ready():
            from orchestrator.frontend_connector_registry import (
                connector_registry_snapshot,
            )
            from orchestrator.frontend_contracts import (
                COMMAND_INVOCATION_VERSION,
                DELIVERY_INTENT_VERSION,
                DELIVERY_RECEIPT_VERSION,
                FRONTEND_INGRESS_VERSION,
                MEDIA_GROUP_VERSION,
                RELAY_ENVELOPE_VERSION,
                TOOL_INTERACTION_VERSION,
            )

            frontend_contract_versions = {
                "ingress": FRONTEND_INGRESS_VERSION,
                "delivery_intent": DELIVERY_INTENT_VERSION,
                "delivery_receipt": DELIVERY_RECEIPT_VERSION,
                "media_group": MEDIA_GROUP_VERSION,
                "command_invocation": COMMAND_INVOCATION_VERSION,
                "relay_envelope": RELAY_ENVELOPE_VERSION,
                "tool_interaction": TOOL_INTERACTION_VERSION,
            }
            capabilities.update(
                {
                    "session_api_version": "1.0",
                    "event_schema_version": "1.0",
                    "control_schema_version": "1.0",
                    "attachment_schema_version": "1.1",
                    "attachment_catalogue": {"version": 1, "incremental": True, "historical_source": True},
                    "file_content": {"version": 1, "read_only": True, "explicit_media_processing": True},
                    "standby": {"version": 1, "control_available": True, "media_available": False, "armed_available": False},
                    "agent_history_search": {"version": "1.0", "candidate_filter": "literal_superset_v1", "method": "POST", "max_scan_rows": 4000},
                    "message_content_schema_version": "1.2",
                    "attachment_upload_transport": (
                        "direct-multipart-or-octet-stream"
                    ),
                    "approval_schema_version": "1.0",
                    "fencing_schema_version": "1.0",
                    "compatibility_policy": "capabilities-and-advertised-limits",
                    "durability": "sqlite-wal",
                    "frontend_contract_versions": frontend_contract_versions,
                    "frontend_connector_registry": connector_registry_snapshot(),
                    "tui_session_ingress": {
                        "version": 1,
                        "primary_session": True,
                        "text_runs": True,
                        "attachment_runs": True,
                        "workzone_attachment_runs": True,
                        "command_invocations": True,
                    },
                    "controls": [
                        "fresh",
                        "archive",
                        "promotion",
                        "event_consumer_ack",
                        "cancel",
                        "attachments",
                        "approvals",
                        "fencing",
                        "restart_interruption",
                        "agent_deletion",
                    ],
                    "event_delivery": "cursor-polling-at-least-once",
                    "max_message_chars": MAX_SESSION_MESSAGE_CHARS,
                    "limits": {
                        "max_message_chars": MAX_SESSION_MESSAGE_CHARS,
                        "max_attachments_per_message": MAX_SESSION_ATTACHMENTS_PER_MESSAGE,
                        "max_attachment_bytes": MAX_SESSION_ATTACHMENT_BYTES,
                        "max_total_attachment_bytes_per_message": MAX_SESSION_ATTACHMENT_TOTAL_BYTES,
                        "max_sessions_page_size": 100,
                        "max_messages_page_size": 200,
                        "max_events_page_size": 2000,
                        "agent_history": {
                            "version": "1.0",
                            "scope": "owner_agent",
                            "includes_archived_sessions": True,
                            "opaque_cursor": True,
                            "max_page_size": 200,
                        },
                    },
                    "frontend_connector": {
                        "version": "1.2",
                        "event_source": "persistent_session_events",
                        "contract_versions": frontend_contract_versions,
                        "message_content_schema_version": "1.2",
                        "message_display_projection": {
                            "version": "1.0",
                            "field": "message.display_text",
                            "canonical_input": "message.content",
                            "binding": "server-message-id",
                            "fallback": "canonical-text",
                        },
                        "multi_attachment": True,
                        "assistant_multi_attachment": True,
                        "assistant_attachment_delivery": "terminal-message-projection",
                        "atomic_run_admission": True,
                        "attachment_stage_idempotency": True,
                        "unbound_attachment_discard": True,
                        "preserves_attachment_order": True,
                        "content_types": ["text", "attachment", "audio"],
                        "attachment_modalities": [
                            "image",
                            "audio",
                            "video",
                            "document",
                        ],
                        "attachment_upload_transport": (
                            "direct-multipart-or-octet-stream"
                        ),
                        "feed": {
                            "version": "2.0",
                            "transport": "cursor-polling",
                            "durable": True,
                            "ephemeral": True,
                            "answer_preview": True,
                        },
                    },
                }
            )
            if self._native_audio_chat_v1_ready():
                capabilities.update(
                    {
                        "audio_turn_schema_version": "1.0",
                        "media_output_schema_version": "1.0",
                        "voice_control_schema_version": "1.0",
                        "audio": {
                            "input": True,
                            "output": True,
                            "semantic_roles": [
                                "voice_message",
                                "audio_attachment",
                            ],
                            "event_delivery": "ordered-at-least-once",
                            "volatile_audio_delta": False,
                            "retention_min_seconds": 60,
                            "retention_default_seconds": 3600,
                            "retention_indefinite": True,
                        },
                    }
                )
        if hasattr(self, "live_voice_manager") and self.live_voice_manager.available:
            capabilities["live_voice"] = {
                "version": "1.0",
                "available": True,
                "protocol_version": "1.0",
            }
        capabilities["message_freshness"] = {
            "version": "1.0",
            "capability": "message_freshness_v1",
            "required_fields": ["originated_at"],
            "missing_required_field_error_code": "frontend_message_protocol_incompatible",
            "time_format": "rfc3339_utc",
            "pending_receipt_supported": True,
            "decisions_supported": ["confirm", "discard"],
            "states": [
                "awaiting_confirmation",
                "confirming",
                "confirmed",
                "discarded",
                "expired",
                "superseded",
            ],
            "thresholds_seconds": {
                "telegram": FRESHNESS_TELEGRAM_SECONDS,
                "workbench_local": FRESHNESS_WORKBENCH_LOCAL_SECONDS,
                "workbench_remote": FRESHNESS_WORKBENCH_REMOTE_SECONDS,
                "hchat": FRESHNESS_HCHAT_SECONDS,
            },
            "confirmation_expiry_seconds": CONFIRMATION_EXPIRY_SECONDS,
        }
        return web.json_response(capabilities)

    async def handle_v2_frontend_capabilities(self, request):
        """Expose the FC contract version without changing the v1 capability API."""

        response = await self.handle_v1_capabilities(request)
        if response.status != 200:
            return response
        try:
            capabilities = json.loads(response.body.decode("utf-8"))
        except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
            return self._v1_error(ValueError("capability response is invalid"), status=500)
        if not isinstance(capabilities, dict) or "frontend_contract_versions" not in capabilities:
            return self._v1_error(
                ValueError("frontend connector contract is not ready"), status=503
            )
        capabilities["frontend_contract_protocol"] = {
            "type": "hashi.frontend-contracts",
            "version": 2,
            "event_source": "persistent_session_events",
        }
        return web.json_response(capabilities)

    async def handle_command_catalog(self, request):
        """Expose the authoritative command scope catalog to both panels.

        Read-only metadata: it describes where a retained command belongs and
        which panel actions it offers.  It grants no execution authority; the
        normal admission, permission and confirmation paths still gate every
        invocation.
        """

        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        from orchestrator.command_registry import load_runtime_commands
        from orchestrator.command_scopes import (
            build_command_catalog,
            resolve_agent_availability,
        )

        locale = (request.query.get("locale") or "").strip() or None
        panel = (request.query.get("panel") or "").strip() or None
        agent_id = (request.query.get("agent_id") or "").strip() or None
        agent_runtime = None
        if agent_id is not None:
            agent_runtime = self._runtime_map().get(agent_id)
            if agent_runtime is None:
                return web.json_response(
                    {"ok": False, "error_code": "agent_not_found"}, status=404
                )
        # The per-Agent panel must offer what *this* Agent may actually run.
        # Reuse the runtime's own judgement -- its advertised capability for a
        # Worker-hosted Agent, its command policy for an in-process one --
        # instead of describing either again here, so a policy or capability
        # change can never leave the panel showing a button the backend
        # refuses.
        agent_available = resolve_agent_availability(agent_runtime)
        try:
            payload = build_command_catalog(
                locale=locale,
                panel=panel,
                runtime_commands=load_runtime_commands(),
                agent_available=agent_available,
            )
        except ValueError as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error_code": "command_catalog_query_invalid",
                    "error": str(exc),
                },
                status=400,
            )
        if agent_id is not None:
            payload["agent_id"] = agent_id
            payload["agent_available"] = agent_available is not None
        return web.json_response(
            payload, headers={"Cache-Control": "private, no-store"}
        )

    async def handle_v1_agent_settings_privacy_get(self, request):
        if self._strict_authenticated_owner(request) is None:
            return web.json_response(
                {"ok": False, "error_code": "not_authenticated"}, status=401
            )
        runtime, target, error = self._frontend_settings_target(
            request, request.query.get("instance_id")
        )
        if error is not None:
            return error
        manager = getattr(runtime, "backend_manager", None)
        config = getattr(runtime, "config", None)
        backend = str(getattr(config, "active_backend", "") or "")
        if manager is None or not backend:
            return web.json_response(
                {"ok": False, "error_code": "privacy_settings_unavailable"},
                status=503,
            )
        from orchestrator.flexible_backend_registry import get_supported_privacy_levels
        from orchestrator.runtime_privacy import current_privacy_level

        return web.json_response(
            {
                "ok": True,
                "contract": {"type": "hashi.frontend-settings", "version": 1},
                "target": target,
                "authority": "HASHI privacy policy",
                "privacy": {
                    "current_level": int(current_privacy_level(runtime)),
                    "backend": backend,
                    "supported_levels": list(get_supported_privacy_levels(backend)),
                },
            },
            headers={"Cache-Control": "private, no-store"},
        )

    async def handle_v1_agent_settings_privacy_set(self, request):
        runtime, target, envelope, error = await self._frontend_settings_envelope(
            request, operation="privacy.set_level"
        )
        if error is not None:
            return error
        payload = envelope["payload"]
        level = payload.get("level")
        expected_level = payload.get("expected_current_level")
        if (
            isinstance(level, bool)
            or not isinstance(level, int)
            or level not in {0, 1, 2}
            or isinstance(expected_level, bool)
            or not isinstance(expected_level, int)
            or expected_level not in {0, 1, 2}
        ):
            return web.json_response(
                {"ok": False, "error_code": "privacy_level_invalid"}, status=400
            )
        from orchestrator.runtime_privacy import (
            _set_level,
            _verify_level_two_detector,
            current_privacy_level,
        )
        from orchestrator.privacy_levels import PrivacyPolicyError

        current_level = int(current_privacy_level(runtime))
        if current_level != expected_level:
            return web.json_response(
                {
                    "ok": False,
                    "error_code": "privacy_state_changed",
                    "current_level": current_level,
                },
                status=409,
            )
        confirm_downgrade = payload.get("confirm_downgrade", False)
        accept_level_two_risk = payload.get("accept_level_two_risk", False)
        if not isinstance(confirm_downgrade, bool) or not isinstance(
            accept_level_two_risk, bool
        ):
            return web.json_response(
                {"ok": False, "error_code": "privacy_confirmation_invalid"},
                status=400,
            )
        if level < current_level and not confirm_downgrade:
            return web.json_response(
                {"ok": False, "error_code": "privacy_downgrade_confirmation_required"},
                status=409,
            )
        if level == 2 and current_level < 2 and not accept_level_two_risk:
            return web.json_response(
                {"ok": False, "error_code": "privacy_level_two_acceptance_required"},
                status=409,
            )
        try:
            if level == 2 and current_level < 2:
                await _verify_level_two_detector()
            notice = _set_level(
                runtime,
                level,
                confirmed=confirm_downgrade,
                expected_current_level=expected_level,
            )
        except PrivacyPolicyError as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error_code": "privacy_policy_rejected",
                    "error": str(exc)[:240],
                },
                status=409,
            )
        except OSError:
            return web.json_response(
                {"ok": False, "error_code": "settings_persistence_uncertain"},
                status=503,
            )
        except (TypeError, ValueError) as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error_code": "privacy_level_invalid",
                    "error": str(exc)[:240],
                },
                status=400,
            )
        backend = str(getattr(runtime.config, "active_backend", "") or "")
        from orchestrator.flexible_backend_registry import get_supported_privacy_levels
        from orchestrator.runtime_privacy import current_privacy_level

        return web.json_response(
            {
                "ok": True,
                "contract": {"type": "hashi.frontend-settings", "version": 1},
                "request_id": envelope["request_id"],
                "target": target,
                "authority": "HASHI privacy policy",
                "notice": notice,
                "privacy": {
                    "current_level": int(current_privacy_level(runtime)),
                    "backend": backend,
                    "supported_levels": list(get_supported_privacy_levels(backend)),
                },
            },
            headers={"Cache-Control": "private, no-store"},
        )

    async def handle_v1_agent_settings_activity_get(self, request):
        if self._strict_authenticated_owner(request) is None:
            return web.json_response(
                {"ok": False, "error_code": "not_authenticated"}, status=401
            )
        runtime, target, error = self._frontend_settings_target(
            request, request.query.get("instance_id")
        )
        if error is not None:
            return error
        request_id = f"read-{uuid4().hex}"
        response = await self.handle_agent_scheduler_jobs(
            _FrontendSettingsRequest(name=runtime.name, source_request=request)
        )
        return self._frontend_settings_scheduler_response(
            response, target=target, request_id=request_id
        )

    async def handle_v1_agent_settings_activity_create(self, request):
        runtime, target, envelope, error = await self._frontend_settings_envelope(
            request, operation="activity.scheduler.create"
        )
        if error is not None:
            return error
        payload = dict(envelope["payload"])
        response = await self.handle_agent_scheduler_create(
            _FrontendSettingsRequest(
                name=runtime.name,
                payload=payload,
                source_request=request,
            )
        )
        return self._frontend_settings_scheduler_response(
            response, target=target, request_id=envelope["request_id"]
        )

    async def handle_v1_agent_settings_activity_update(self, request):
        runtime, target, envelope, error = await self._frontend_settings_envelope(
            request, operation="activity.scheduler.update"
        )
        if error is not None:
            return error
        job_id = str(request.match_info.get("job_id") or "").strip()
        if not job_id:
            return web.json_response(
                {"ok": False, "error_code": "scheduler_job_id_required"},
                status=400,
            )
        response = await self.handle_agent_scheduler_update(
            _FrontendSettingsRequest(
                name=runtime.name,
                job_id=job_id,
                payload=dict(envelope["payload"]),
                source_request=request,
            )
        )
        return self._frontend_settings_scheduler_response(
            response, target=target, request_id=envelope["request_id"]
        )

    async def handle_v1_agent_settings_activity_delete(self, request):
        runtime, target, envelope, error = await self._frontend_settings_envelope(
            request, operation="activity.scheduler.delete"
        )
        if error is not None:
            return error
        payload = dict(envelope["payload"])
        if payload.pop("explicit_user_confirmation", None) is not True:
            return web.json_response(
                {"ok": False, "error_code": "explicit_user_confirmation_required"},
                status=403,
            )
        payload["authorization"] = "explicit_user_authorization"
        job_id = str(request.match_info.get("job_id") or "").strip()
        if not job_id:
            return web.json_response(
                {"ok": False, "error_code": "scheduler_job_id_required"},
                status=400,
            )
        response = await self.handle_agent_scheduler_delete(
            _FrontendSettingsRequest(
                name=runtime.name,
                job_id=job_id,
                payload=payload,
                source_request=request,
            )
        )
        return self._frontend_settings_scheduler_response(
            response, target=target, request_id=envelope["request_id"]
        )
    def _frontend_settings_permission_config(self, runtime, *, raw_config=None):
        """Resolve the selected Agent's active HASHI filesystem scope."""
        from orchestrator.config import VALID_ACCESS_SCOPES
        from orchestrator.config_json import read_config_json
        from orchestrator.flexible_backend_registry import (
            canonical_backend_engine,
            public_backend_engine,
        )

        manager = getattr(runtime, "backend_manager", None)
        manager_config = getattr(manager, "config", None)
        engine = canonical_backend_engine(
            getattr(manager_config, "active_backend", None)
            or getattr(getattr(runtime, "config", None), "active_backend", None)
        )
        if manager is None or not engine:
            raise ValueError("permissions_settings_unavailable")
        document = raw_config if raw_config is not None else read_config_json(self.config_path)
        agent = next(
            (row for row in document.get("agents", [])
             if isinstance(row, dict)
             and str(row.get("name") or "").strip().casefold()
             == str(runtime.name).strip().casefold()),
            None,
        )
        if agent is None:
            raise ValueError("agent_not_found")
        backend_row = next(
            (row for row in (agent.get("allowed_backends") or [])
             if canonical_backend_engine(
                 row.get("engine") if isinstance(row, dict) else row
             ) == engine),
            None,
        )
        if backend_row is None:
            raise ValueError("permissions_settings_unavailable")
        configured_scope = backend_row.get("access_scope") if isinstance(backend_row, dict) else None
        scope = str(configured_scope or agent.get("access_scope") or "project").strip().casefold()
        adapter = getattr(getattr(manager, "current_backend", None), "config", None)
        live_scope = str(getattr(adapter, "access_scope", scope) or scope).strip().casefold()
        if scope not in VALID_ACCESS_SCOPES or live_scope not in VALID_ACCESS_SCOPES:
            raise ValueError("permissions_settings_unavailable")
        if scope != live_scope:
            raise RuntimeError("permissions_state_changed")
        return {
            "backend": public_backend_engine(engine),
            "access_scope": scope,
            "supported_access_scopes": ["workspace", "project", "drive"],
        }

    async def handle_v1_agent_settings_permissions_get(self, request):
        if self._strict_authenticated_owner(request) is None:
            return web.json_response(
                {"ok": False, "error_code": "not_authenticated"}, status=401
            )
        runtime, target, error = self._frontend_settings_target(
            request, request.query.get("instance_id")
        )
        if error is not None:
            return error
        try:
            permissions = self._frontend_settings_permission_config(runtime)
        except ValueError as exc:
            code = str(exc)
            return web.json_response(
                {"ok": False, "error_code": code},
                status=404 if code == "agent_not_found" else 503,
            )
        except RuntimeError:
            return web.json_response(
                {"ok": False, "error_code": "permissions_state_changed"}, status=409
            )
        return web.json_response(
            {
                "ok": True,
                "contract": {"type": "hashi.frontend-settings", "version": 1},
                "target": target,
                "authority": "HASHI Agent access policy",
                "permissions": permissions,
            },
            headers={"Cache-Control": "private, no-store"},
        )

    async def handle_v1_agent_settings_permissions_set(self, request):
        runtime, target, envelope, error = await self._frontend_settings_envelope(
            request, operation="permissions.set_access_scope"
        )
        if error is not None:
            return error
        payload = envelope["payload"]
        if set(payload) != {
            "backend", "expected_current_scope", "access_scope", "confirm_scope_expansion"
        }:
            return web.json_response(
                {"ok": False, "error_code": "permissions_payload_invalid"}, status=400
            )
        from orchestrator.config import VALID_ACCESS_SCOPES
        from orchestrator.config_json import (
            ConfigConflictError,
            ConfigDurabilityError,
            read_config_json,
        )
        from orchestrator.flexible_backend_registry import canonical_backend_engine

        new_scope = str(payload.get("access_scope") or "").strip().casefold()
        expected_scope = str(payload.get("expected_current_scope") or "").strip().casefold()
        supplied_backend = canonical_backend_engine(payload.get("backend"))
        confirm_expansion = payload.get("confirm_scope_expansion")
        if (new_scope not in VALID_ACCESS_SCOPES or expected_scope not in VALID_ACCESS_SCOPES
                or not supplied_backend or not isinstance(confirm_expansion, bool)):
            return web.json_response(
                {"ok": False, "error_code": "permissions_payload_invalid"}, status=400
            )

        manager = getattr(runtime, "backend_manager", None)
        manager_config = getattr(manager, "config", None)
        manager_backends = getattr(manager_config, "allowed_backends", None)
        active_backend = canonical_backend_engine(getattr(manager_config, "active_backend", None))
        switch_backend = getattr(manager, "switch_backend", None)
        if (manager is None or not callable(switch_backend)
                or not isinstance(manager_backends, list) or supplied_backend != active_backend):
            return web.json_response(
                {"ok": False, "error_code": "permissions_settings_unavailable"}, status=503
            )

        async with self._agent_config_lock:
            try:
                document = read_config_json(self.config_path)
            except (OSError, ValueError):
                return web.json_response(
                    {"ok": False, "error_code": "permissions_settings_unavailable"}, status=503
                )
            agent = next(
                (row for row in document.get("agents", [])
                 if isinstance(row, dict)
                 and str(row.get("name") or "").strip().casefold() == target["agent_id"]),
                None,
            )
            if agent is None:
                return web.json_response(
                    {"ok": False, "error_code": "agent_not_found"}, status=404
                )
            backend_rows = agent.get("allowed_backends")
            if not isinstance(backend_rows, list):
                return web.json_response(
                    {"ok": False, "error_code": "permissions_settings_unavailable"}, status=503
                )
            row_index = next(
                (i for i, row in enumerate(backend_rows)
                 if canonical_backend_engine(
                     row.get("engine") if isinstance(row, dict) else row
                 ) == active_backend),
                None,
            )
            manager_index = next(
                (i for i, row in enumerate(manager_backends)
                 if isinstance(row, dict)
                 and canonical_backend_engine(row.get("engine")) == active_backend),
                None,
            )
            if row_index is None or manager_index is None:
                return web.json_response(
                    {"ok": False, "error_code": "permissions_settings_unavailable"}, status=503
                )

            raw_row = backend_rows[row_index]
            raw_scope = raw_row.get("access_scope") if isinstance(raw_row, dict) else None
            current_scope = str(raw_scope or agent.get("access_scope") or "project").strip().casefold()
            if current_scope not in VALID_ACCESS_SCOPES:
                return web.json_response(
                    {"ok": False, "error_code": "permissions_settings_unavailable"}, status=503
                )
            try:
                live = self._frontend_settings_permission_config(runtime, raw_config=document)
            except (ValueError, RuntimeError):
                return web.json_response(
                    {"ok": False, "error_code": "permissions_state_changed"}, status=409
                )
            if (live["backend"] != payload["backend"] or current_scope != expected_scope
                    or live["access_scope"] != expected_scope):
                return web.json_response(
                    {"ok": False, "error_code": "permissions_state_changed",
                     "permissions": live},
                    status=409,
                )
            rank = {"workspace": 0, "project": 1, "drive": 2}
            if rank[new_scope] > rank[current_scope] and not confirm_expansion:
                return web.json_response(
                    {"ok": False,
                     "error_code": "permission_scope_expansion_confirmation_required"},
                    status=409,
                )
            if new_scope == current_scope:
                return web.json_response(
                    {"ok": True, "request_id": envelope["request_id"],
                     "target": target, "permissions": live},
                    headers={"Cache-Control": "private, no-store"},
                )

            if isinstance(raw_row, dict):
                raw_row["access_scope"] = new_scope
            else:
                backend_rows[row_index] = {"engine": raw_row, "access_scope": new_scope}
            manager_row = manager_backends[manager_index]
            had_scope = "access_scope" in manager_row
            old_manager_scope = manager_row.get("access_scope")
            manager_row["access_scope"] = new_scope
            previous_model = getattr(manager, "_active_model_override", None)
            try:
                applied = await switch_backend(active_backend, target_model=previous_model)
            except Exception:
                applied = False
            if not applied:
                if had_scope:
                    manager_row["access_scope"] = old_manager_scope
                else:
                    manager_row.pop("access_scope", None)
                return web.json_response(
                    {"ok": False, "error_code": "permissions_runtime_apply_failed"}, status=503
                )
            try:
                from orchestrator.agent_config_json import write_agent_config_json

                write_agent_config_json(self.config_path, document)
            except ConfigDurabilityError:
                return web.json_response(
                    {"ok": False, "error_code": "settings_persistence_uncertain"}, status=503
                )
            except (ConfigConflictError, OSError, ValueError) as exc:
                if had_scope:
                    manager_row["access_scope"] = old_manager_scope
                else:
                    manager_row.pop("access_scope", None)
                try:
                    rolled_back = bool(
                        await switch_backend(active_backend, target_model=previous_model)
                    )
                except Exception:
                    rolled_back = False
                if not rolled_back:
                    return web.json_response(
                        {"ok": False, "error_code": "settings_persistence_uncertain"},
                        status=503,
                    )
                code = ("permissions_state_changed" if isinstance(exc, ConfigConflictError)
                        else "permissions_persistence_failed")
                return web.json_response({"ok": False, "error_code": code},
                                         status=409 if code == "permissions_state_changed" else 503)

        permissions = {
            "backend": payload["backend"],
            "access_scope": new_scope,
            "supported_access_scopes": ["workspace", "project", "drive"],
        }
        return web.json_response(
            {"ok": True, "contract": {"type": "hashi.frontend-settings", "version": 1},
             "request_id": envelope["request_id"], "target": target,
             "authority": "HASHI Agent access policy", "permissions": permissions},
            headers={"Cache-Control": "private, no-store"},
        )

    async def handle_v1_agents(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        agents = [
            {
                "agent_id": runtime.name,
                "display_name": runtime.get_display_name()
                if hasattr(runtime, "get_display_name")
                else runtime.name,
                "available": bool(getattr(runtime, "backend_ready", True)),
                "native_audio_chat": self._runtime_native_audio_ready(runtime),
            }
            for runtime in self._runtime_list()
        ]
        return web.json_response({"ok": True, "agents": agents})

    def _roster_group_store(self) -> RosterGroupStore:
        """One store per instance root; membership is checked against live Agents."""
        store = getattr(self, "_roster_groups", None)
        if store is None:
            store = RosterGroupStore(
                state_dir=self.config_path.parent / "state",
                known_agents=lambda: [runtime.name for runtime in self._runtime_list()],
            )
            self._roster_groups = store
        return store

    @staticmethod
    def _roster_group_failure(exc: Exception) -> web.Response:
        if isinstance(exc, RosterGroupError):
            return web.json_response(exc.payload(), status=exc.status)
        return web.json_response(
            {"ok": False, "error_code": "roster_storage_unavailable",
             "error": "Groups are unavailable."},
            status=503,
        )

    async def handle_v1_roster_groups_get(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            document = self._roster_group_store().read()
        except Exception as exc:
            return self._roster_group_failure(exc)
        # Tell the caller whether this credential may change the groups, so a
        # Workbench can disable its controls instead of failing on save.
        can_write = False
        try:
            can_write = bool(self._check_admin_auth(request))
        except Exception:
            can_write = False
        return web.json_response({"ok": True, **document, "can_write": can_write})

    async def handle_v1_roster_groups_put(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        # These groups are read by every frontend of this instance, so writing
        # them is an instance-administrator action, judged by the same check the
        # other privileged instance operations use.
        try:
            permitted = bool(self._check_admin_auth(request))
        except Exception:
            permitted = False
        if not permitted:
            return web.json_response(
                {"ok": False, "error_code": "roster_admin_required",
                 "error": "Only an instance administrator may change the shared Agent groups."},
                status=403,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error_code": "roster_invalid",
                 "error": "Groups request is not valid JSON."},
                status=400,
            )
        try:
            document = self._roster_group_store().replace(payload)
        except Exception as exc:
            return self._roster_group_failure(exc)
        return web.json_response({"ok": True, **document})

    async def handle_v1_agent_primary_session(self, request):
        """Resolve the owner-scoped conversation shared by interactive frontends."""

        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            agent_id = str(request.match_info.get("agent_id") or "").strip().lower()
            if agent_id not in self._runtime_map():
                raise SessionNotFound("agent not found")
            session = self.session_store.resolve_primary_session(
                owner_id=owner, agent_id=agent_id, establish=True
            )
            return web.json_response({"ok": True, "session": session})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_sessions_create(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            agent_id = (
                str(payload.get("agent_id") or payload.get("agent") or "")
                .strip()
                .lower()
            )
            if agent_id not in self._runtime_map():
                raise SessionNotFound("agent not found")
            provided_title = str(payload.get("title") or "").strip()
            session = self.session_store.create_session(
                owner_id=owner,
                agent_id=agent_id,
                title=provided_title or None,
                title_source="user" if provided_title else "system",
            )
            surface = str(payload.get("surface") or "").strip().lower()
            channel_key = str(
                payload.get("channel_key") or payload.get("client_id") or ""
            ).strip()
            if surface and channel_key:
                self.session_store.bind_channel(
                    owner_id=owner,
                    agent_id=agent_id,
                    surface=surface,
                    channel_key=channel_key,
                    session_id=session["session_id"],
                )
            return web.json_response({"ok": True, "session": session}, status=201)
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_sessions_list(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            rows = await asyncio.to_thread(
                self.session_store.list_sessions,
                owner_id=owner,
                agent_id=str(request.query.get("agent_id") or "") or None,
                include_archived=str(
                    request.query.get("include_archived") or ""
                ).lower()
                in {"1", "true", "yes"},
                limit=int(request.query.get("limit") or 100),
            )
            return web.json_response(
                {"ok": True, "sessions": rows, "next_cursor": None}
            )
        except Exception as exc:
            return self._v1_error(exc)

    def _file_content_owner(self):
        from orchestrator.file_content_service import FileContentService
        service = getattr(self, "_file_content_service", None)
        if service is None:
            service = self._file_content_service = FileContentService()
        return service

    async def handle_v1_file_content_capabilities(self, request):
        if self._v1_owner_id(request) is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            return web.json_response({"ok": True, **await asyncio.to_thread(self._file_content_owner().capabilities)})
        except Exception:
            return web.json_response({"ok": False, "error_code": "fileshare_processing_unavailable"}, status=503)

    async def handle_v1_file_content(self, request):
        from orchestrator.file_content_service import FileContentError
        if not self._check_admin_auth(request) or self._v1_owner_id(request) is None:
            return web.json_response({"ok": False, "error_code": "fileshare_processing_denied"}, status=403)
        try:
            result = await self._file_content_owner().process_request(request)
            return web.json_response({"ok": True, "instance_id": self.session_store.instance_id, **result})
        except FileContentError as error:
            return web.json_response({"ok": False, "error_code": error.code, "code": error.code}, status=error.status)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"ok": False, "error_code": "fileshare_content_limit"}, status=413)
        except Exception:
            return web.json_response({"ok": False, "error_code": "fileshare_processing_failed"}, status=500)

    async def handle_v1_attachment_catalogue_source(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            agents = self._load_agent_rows(include_inactive=self._check_admin_auth(request))
            if self._is_governed_profile():
                user = self._enterprise_user_from_request(request)
                if user is None:
                    return self._v1_error(ValueError("not authenticated"), status=401)
                agents = self._filter_enterprise_agent_rows_for_user(user, agents)
            source = await asyncio.to_thread(self.session_store.attachment_catalogue_source,
                owner_id=owner, agent_ids=[str(row["name"]) for row in agents],
                session_id=request.query.get("session_id"), message_id=request.query.get("message_id"),
                attachment_id=request.query.get("attachment_id"))
            messages = await asyncio.to_thread(build_agent_history_projection,
                self.session_store, messages=source["messages"], owner_id=owner)
            from orchestrator.attachment_catalogue import source_identity
            names = {str(row["name"]): str(row.get("display_name") or row["name"]) for row in agents}
            identity = source_identity(agent_id=source["agent_id"], session_id=source["session_id"],
                                       agent_name=names.get(source["agent_id"]))
            messages = [{**row, **identity} for row in messages]
            result = {**source, "messages": messages, "instance_id": self.session_store.instance_id}
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 2 * 1024 * 1024:
                raise ValueError("attachment source context exceeds its limit")
            if not any(row.get("message_id") == source["target_message_id"] for row in messages):
                raise LookupError("attachment source unavailable")
            return web.json_response({"ok": True, **result})
        except LookupError:
            return web.json_response({"ok": False, "error_code": "fileshare_source_unavailable"}, status=404)
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_attachment_catalogue(self, request):
        """One bounded durable feed; the browser need not visit any Agent."""
        from orchestrator import attachment_catalogue
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            rows = self._load_agent_rows(include_inactive=self._check_admin_auth(request))
            if self._is_governed_profile():
                user = self._enterprise_user_from_request(request)
                if user is None:
                    return self._v1_error(ValueError("not authenticated"), status=401)
                rows = self._filter_enterprise_agent_rows_for_user(user, rows)
            agents = sorted({str(row["name"]) for row in rows})
            names = {str(row["name"]): str(row.get("display_name") or row["name"]) for row in rows}
            instance = self.session_store.instance_id
            key = self._agent_history_cursor_key()
            cursor = request.query.get("cursor")
            after = attachment_catalogue.decode_cursor(cursor, instance=instance, owner=owner,
                agents=agents, key=key) if cursor else 0
            limit = int(request.query.get("limit") or 50)
            page = await asyncio.to_thread(self.session_store.attachment_catalogue_page,
                owner_id=owner, agent_ids=agents, after=after, limit=limit)
            def project():
                projected = []
                size = 0
                next_after = page["next_after"]
                complete = page["complete"]
                messages = page["messages"]
                rows = iter_agent_history_projection(
                    self.session_store, messages=messages, owner_id=owner,
                    catalogue_snapshot=True,
                )
                for message, row in zip(messages, rows, strict=True):
                    row.update(attachment_catalogue.source_identity(
                        agent_id=message["agent_id"], session_id=message["session_id"],
                        agent_name=names.get(message["agent_id"])))
                    encoded_size = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                    if size + encoded_size > 2 * 1024 * 1024:
                        if not projected:
                            raise ValueError("attachment catalogue item exceeds its limit")
                        return projected, int(message["catalogue_sequence"]) - 1, False
                    size += encoded_size
                    projected.append(row)
                return projected, next_after, complete
            messages, next_after, complete = await asyncio.to_thread(project)
            return web.json_response({"ok": True, "catalogue_version": 1, "instance_id": instance,
                "messages": messages, "history_complete": complete,
                "next_cursor": attachment_catalogue.encode_cursor(next_after, instance=instance,
                    owner=owner, agents=agents, key=key)})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_agent_history(self, request):
        """Return one owner-scoped, cross-Session presentation history page."""

        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            agent_id = str(request.match_info.get("agent_id") or "").strip().lower()
            if agent_id not in self._runtime_map():
                raise SessionNotFound("agent not found")
            raw_limit = request.query.get("limit")
            limit = 80 if raw_limit in {None, ""} else int(raw_limit)
            if not 1 <= limit <= 200:
                raise ValueError("history limit must be between 1 and 200")
            cursor = str(request.query.get("cursor") or "").strip() or None
            before_session_id = (
                str(request.query.get("before_session_id") or "").strip() or None
            )
            raw_before_ordinal = request.query.get("before_ordinal")
            if (before_session_id is None) != (raw_before_ordinal is None):
                raise ValueError("history anchor requires Session and ordinal")
            if cursor is not None and before_session_id is not None:
                raise ValueError("history cursor and anchor cannot be combined")
            if cursor is not None and len(cursor) > 512:
                raise ValueError("agent history cursor is invalid")
            if before_session_id is not None:
                if len(before_session_id) > 256:
                    raise ValueError("agent history anchor is invalid")
                before = await asyncio.to_thread(
                    self.session_store.agent_history_anchor,
                    owner_id=owner,
                    agent_id=agent_id,
                    session_id=before_session_id,
                    ordinal=int(raw_before_ordinal),
                )
            elif cursor is not None:
                before = self._decode_agent_history_cursor(
                    cursor,
                    owner_id=owner,
                    agent_id=agent_id,
                )
            else:
                before = None
            page = await asyncio.to_thread(
                self.session_store.agent_history_page,
                owner_id=owner,
                agent_id=agent_id,
                before=before,
                limit=limit,
            )
            next_boundary = page["next_boundary"]
            next_cursor = (
                self._encode_agent_history_cursor(
                    owner_id=owner,
                    agent_id=agent_id,
                    boundary=next_boundary,
                )
                if next_boundary is not None
                else None
            )
            return web.json_response(
                {
                    "ok": True,
                    "messages": await asyncio.to_thread(
                        build_agent_history_projection,
                        self.session_store,
                        messages=page["messages"],
                        owner_id=owner,
                    ),
                    "history_complete": bool(page["history_complete"]),
                    "next_cursor": next_cursor,
                }
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_agent_history_search(self, request):
        """Read-only bounded candidate filtering; query text stays out of URLs."""
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            if request.content_type != "application/json":
                raise ValueError("history search requires JSON")
            chunks, size = [], 0
            async for chunk in request.content.iter_chunked(4096):
                size += len(chunk)
                if size > 4096:
                    return self._v1_error(ValueError("history search body exceeds limit"), status=413)
                chunks.append(chunk)
            def unique_object(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("history search JSON has duplicate keys")
                    result[key] = value
                return result
            try:
                payload = json.loads(b"".join(chunks).decode("utf-8"), object_pairs_hook=unique_object)
            except (ValueError, UnicodeError, RecursionError) as error:
                raise ValueError("history search JSON is invalid") from error
            if (not isinstance(payload, dict) or "query" not in payload
                    or payload.keys() - {"query", "cursor", "limit"}):
                raise ValueError("history search fields are invalid")
            from orchestrator.history_search import literal_candidate
            query = payload["query"]
            literal_candidate(query)
            agent = str(request.match_info.get("agent_id") or "").strip().lower()
            if agent not in self._runtime_map():
                raise SessionNotFound("agent not found")
            limit = payload.get("limit", 200)
            if type(limit) is not int or not 1 <= limit <= 200:
                raise ValueError("history search limit is invalid")
            cursor = payload.get("cursor")
            if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 2048):
                raise ValueError("history search cursor is invalid")
            query_scope = hmac.new(self._agent_history_cursor_key(),
                                   b"history-search\\0" + query.encode("utf-8"), hashlib.sha256).hexdigest()
            before = self._decode_agent_history_cursor(
                cursor, owner_id=owner, agent_id=agent, query_scope=query_scope) if cursor else None
            page = await asyncio.to_thread(self.session_store.agent_history_page,
                owner_id=owner, agent_id=agent, before=before, limit=limit, candidate_query=query)
            messages = await asyncio.to_thread(build_agent_history_projection,
                self.session_store, messages=page["messages"], owner_id=owner)
            next_cursor = self._encode_agent_history_cursor(
                owner_id=owner, agent_id=agent, boundary=page["next_boundary"],
                query_scope=query_scope) if page["next_boundary"] is not None else None
            return web.json_response({"ok": True, "candidate_filter_version": 1,
                "messages": messages, "history_complete": page["history_complete"],
                "next_cursor": next_cursor, "scanned_messages": page["scanned_messages"]},
                headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_get(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            session = await asyncio.to_thread(
                self.session_store.get_session,
                request.match_info["session_id"], owner_id=owner
            )
            return web.json_response({"ok": True, "session": session})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_patch(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            expected = payload.get("expected_revision")
            if expected is None:
                expected = str(request.headers.get("If-Match") or "").strip('"')
            if expected in {None, ""}:
                raise ValueError("expected_revision or If-Match is required")
            session = self.session_store.update_session(
                request.match_info["session_id"],
                owner_id=owner,
                expected_revision=int(expected),
                title=payload.get("title"),
                status=payload.get("status"),
            )
            response = web.json_response({"ok": True, "session": session})
            response.headers["ETag"] = f'"{session["revision"]}"'
            return response
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_delete(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            self.session_store.get_session(
                request.match_info["session_id"], owner_id=owner
            )
            session = self.session_store.archive_session(
                request.match_info["session_id"], deleted=True
            )
            return web.json_response(
                {"ok": True, "session": session, "records_deleted": False}
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_snapshot(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            return web.json_response(
                {
                    "ok": True,
                    "snapshot": self.session_store.snapshot(
                        request.match_info["session_id"], owner_id=owner
                    ),
                }
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_messages(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            rows = await asyncio.to_thread(
                self.session_store.messages,
                request.match_info["session_id"],
                owner_id=owner,
                after_ordinal=int(request.query.get("after_ordinal") or 0),
                limit=int(request.query.get("limit") or 200),
            )
            return web.json_response(
                {"ok": True, "messages": rows, "next_cursor": None}
            )
        except Exception as exc:
            return self._v1_error(exc)

    def _begin_session_voice_transcription(
        self,
        *,
        runtime,
        canonical_content: dict[str, Any],
        terminal: str | None = None,
    ) -> dict[str, Any] | None:
        if getattr(runtime, "is_function_worker_proxy", False):
            # The canonical content and its lifecycle cross the route boundary;
            # transcription state must stay with the active Function Worker.
            return None
        voice_parts = [
            dict(part)
            for part in canonical_content.get("parts", ())
            if isinstance(part, dict)
            and part.get("type") == "media"
            and part.get("modality") == "audio"
            and part.get("semantic_role") == "voice_message"
        ]
        if not voice_parts:
            return None
        registry = getattr(runtime, "_native_voice_transcripts", None)
        if not isinstance(registry, dict):
            registry = {}
            runtime._native_voice_transcripts = registry
        attachment_ids = [str(part["attachment_id"]) for part in voice_parts]
        existing_states = [registry.get(item) for item in attachment_ids]
        if existing_states and all(
            isinstance(item, dict) and item is existing_states[0]
            for item in existing_states
        ):
            return existing_states[0]

        async def _transcribe_part(part: dict[str, Any]) -> dict[str, Any]:
            from orchestrator.voice_transcriber import get_transcriber
            from orchestrator.voice_transcription_result import transcribe_audio

            result = await transcribe_audio(get_transcriber(), Path(str(part["local_ref"])))
            return result.attachment_result(str(part["attachment_id"]))

        async def _transcribe() -> list[dict[str, Any]]:
            return list(
                await asyncio.gather(
                    *(_transcribe_part(part) for part in voice_parts)
                )
            )

        manager = getattr(runtime, "voice_manager", None)
        native_enabled = getattr(manager, "native_audio_enabled", None)
        native_authorized = False
        if callable(native_enabled):
            try:
                native_authorized = bool(native_enabled(terminal))
            except TypeError:
                native_authorized = bool(native_enabled())

        state: dict[str, Any] = {
            "task": asyncio.create_task(_transcribe()),
            "ready_event": asyncio.Event(),
            "release_event": asyncio.Event(),
            "gate_lock": asyncio.Lock(),
            "status": "pending",
            "attachment_id": attachment_ids[0],
            "attachment_ids": attachment_ids,
            "transcript_decisions": {},
            "native_audio_authorized": native_authorized,
            "safe_voice": bool(
                getattr(runtime, "_safevoice_enabled", False)
                and not native_authorized
            ),
            "confirmation_requested": False,
            "confirmation_presented": False,
            "native_audio_completed": False,
            "text": "",
        }
        for attachment_id in attachment_ids:
            registry[attachment_id] = state
        return state

    def _bind_session_voice_transcription(
        self,
        *,
        runtime,
        state: dict[str, Any] | None,
        request_id: str,
    ) -> None:
        if getattr(runtime, "is_function_worker_proxy", False):
            return
        if state is None:
            return
        registry = getattr(runtime, "_native_voice_transcripts", None)
        if not isinstance(registry, dict):
            registry = {}
            runtime._native_voice_transcripts = registry
        state["request_id"] = str(request_id)
        registry[str(request_id)] = state

        async def _request_confirmation() -> None:
            recorded = self.session_store.require_voice_transcript_confirmation(
                request_id=str(request_id)
            )
            state["status"] = "pending_confirmation"
            decisions = state.get("transcript_decisions")
            if isinstance(decisions, dict):
                for transcript_id, decision in tuple(decisions.items()):
                    if decision == "ready":
                        decisions[transcript_id] = "pending_confirmation"
                decisions[str(recorded["transcript_id"])] = "pending_confirmation"

        async def _auto_release() -> None:
            recorded = self.session_store.release_ready_voice_transcript(
                request_id=str(request_id)
            )
            decisions = state.get("transcript_decisions")
            if isinstance(decisions, dict):
                for transcript_id, decision in tuple(decisions.items()):
                    if decision == "ready":
                        decisions[transcript_id] = "released"
                decisions[str(recorded["transcript_id"])] = "released"

        state["request_confirmation"] = _request_confirmation
        state["auto_release"] = _auto_release
        if state.get("finalizer_started"):
            return
        state["finalizer_started"] = True

        async def _finalize() -> None:
            from orchestrator.voice_transcription_result import first_transcription_failure, transcription_failure

            try:
                results = list(await state["task"])
                failure = first_transcription_failure(results)
                state["failure"] = failure.as_dict() if failure else None
                unavailable = any(not str(item.get("text") or "") for item in results)
                state["text"] = "\n".join(
                    str(item.get("text") or "").strip()
                    for item in results
                    if str(item.get("text") or "").strip()
                )
                async with state["gate_lock"]:
                    successful_state = state_after_transcription(state)
                    state["status"] = (
                        "unavailable" if unavailable else successful_state
                    )
                for result in results:
                    part_text = str(result.get("text") or "").strip()
                    part_state = (
                        "unavailable"
                        if not part_text
                        else successful_state
                    )
                    recorded = self.session_store.record_voice_transcript(
                        request_id=str(request_id),
                        attachment_id=str(result["attachment_id"]),
                        text=part_text,
                        provenance="local_stt",
                        safe_voice_state=part_state,
                        **({"failure": result["failure"]} if result.get("failure") else {}),
                    )
                    state["transcript_decisions"][
                        str(recorded["transcript_id"])
                    ] = part_state
            except asyncio.CancelledError:
                raise
            except Exception as error:
                state["text"] = ""
                state["status"] = "unavailable"
                state["failure"] = transcription_failure(error, phase="record").as_dict()
                for attachment_id in state.get("attachment_ids") or [
                    state["attachment_id"]
                ]:
                    try:
                        self.session_store.record_voice_transcript(
                            request_id=str(request_id),
                            attachment_id=str(attachment_id),
                            text="",
                            provenance="local_stt",
                            safe_voice_state="unavailable",
                            failure=state["failure"],
                        )
                    except Exception:
                        pass
            finally:
                ready = state.get("ready_event")
                if isinstance(ready, asyncio.Event):
                    ready.set()
                if state.get("status") in {
                    "released",
                    "discarded",
                    "unavailable",
                }:
                    release = state.get("release_event")
                    if isinstance(release, asyncio.Event):
                        release.set()

        task = asyncio.create_task(
            _finalize(),
            name=f"session-voice-transcript:{request_id}",
        )
        self._audio_transcript_tasks.add(task)
        task.add_done_callback(self._audio_transcript_tasks.discard)

    async def _execute_session_run_from_payload(
        self,
        session: dict[str, Any],
        owner: str,
        payload: dict[str, Any],
        *,
        request=None,
        confirmation_id: str | None = None,
        confirmed_at: str | None = None,
        validate_only: bool = False,
    ) -> dict[str, Any] | web.Response:
        runtime = self._runtime_map().get(session["agent_id"])
        if runtime is None:
            raise SessionNotFound("agent runtime not found")
        message = payload.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            raise ValueError("message.content must be a list")
        message_context = payload.get("message_context")
        if message_context is not None and not isinstance(message_context, Mapping):
            raise ValueError("message_context must be an object")
        display_text = None
        if "display_text" in message:
            display_text = message["display_text"]
            if not isinstance(display_text, str):
                raise ValueError("message.display_text must be a string")
            if len(display_text) > MAX_SESSION_MESSAGE_CHARS:
                raise ValueError(
                    "message.display_text exceeds the configured message limit"
                )
        text_blocks = [
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        text = "\n".join(part for part in text_blocks if part).strip()
        audio_blocks = [
            dict(block)
            for block in content
            if isinstance(block, dict) and block.get("type") == "audio"
        ]
        attachment_blocks = [
            dict(block)
            for block in content
            if isinstance(block, dict)
            and str(block.get("type") or "").strip().casefold()
            in {"attachment", "audio"}
        ]
        surface = str(payload.get("surface") or "session-api").strip().lower()
        if (
            not surface
            or len(surface) > 80
            or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789._-"
                for character in surface
            )
        ):
            raise ValueError("surface must be a lowercase protocol identifier")
        if audio_blocks and not self._native_audio_chat_v1_ready():
            raise SessionConflict("native audio Session Turns are not enabled")
        if audio_blocks and not self._runtime_native_audio_ready(
            runtime, terminal=surface
        ) and any(
            str(block.get("semantic_role") or "audio_attachment") != "voice_message"
            for block in audio_blocks
        ):
            raise SessionConflict(
                "native audio is not enabled or qualified for this Agent"
            )
        if len(attachment_blocks) > MAX_SESSION_ATTACHMENTS_PER_MESSAGE:
            raise ValueError("message exceeds the configured attachment count limit")
        if not text and not attachment_blocks:
            raise ValueError(
                "message requires text or a committed attachment content part"
            )
        idempotency_key = str(
            payload.get("idempotency_key")
            or (request.headers.get("Idempotency-Key") if request else "")
            or ""
        ).strip()
        if not idempotency_key:
            raise ValueError("idempotency_key is required")
        client_id = str(
            (request.headers.get("X-Client-Id") if request else "")
            or payload.get("client_id")
            or "default"
        )
        supplied_delivery_policy = payload.get("delivery_policy")
        tui_metadata: dict[str, Any] = {}
        response_preferences = dict(payload.get("response_preferences") or {})
        if surface == "tui":
            if payload.get("message_source") is not None:
                raise ValueError("TUI source is asserted by the connector endpoint")
            if supplied_delivery_policy is None:
                from orchestrator.frontend_delivery import tui_run_delivery_policy

                supplied_delivery_policy = tui_run_delivery_policy(
                    telegram_mirror=True, client_id=client_id
                )
            policy = normalize_tui_run_delivery_policy(
                supplied_delivery_policy, client_id=client_id
            )
            tui_metadata = {
                FRONTEND_CLIENT_METADATA_KEY: {
                    "kind": "tui", "client_id": client_id,
                },
                "ui_locale": normalize_locale(payload.get("ui_locale")),
            }
        elif supplied_delivery_policy is not None:
            if surface not in {"workbench", "external", "session-api"}:
                raise ValueError(
                    "delivery_policy is supported only for surface=tui or an external frontend"
                )
            policy = normalize_frontend_run_delivery_policy(
                supplied_delivery_policy,
                connector_id="session_api",
                client_id=client_id,
            )
            if any(
                target["connector_id"] != "telegram"
                or target["role"] != "mirror"
                for target in policy["targets"]
            ):
                raise ValueError(
                    "external frontend delivery_policy may only configure the Telegram mirror"
                )
            frontend_metadata = {
                "kind": "session_api",
                "client_id": client_id,
            }
            tui_metadata = {
                FRONTEND_CLIENT_METADATA_KEY: frontend_metadata,
            }
        canonical_parts: list[dict[str, Any]] = []
        total_attachment_bytes = 0
        for item_index, block in enumerate(content, start=1):
            if not isinstance(block, dict):
                raise ValueError("message content parts must be objects")
            block_type = str(block.get("type") or "").strip().casefold()
            if block_type == "text":
                canonical_parts.append(
                    {
                        "type": "text",
                        "item_index": item_index,
                        "text": str(block.get("text") or ""),
                    }
                )
            elif block_type in {"attachment", "audio"}:
                canonical_part = self.session_store.attachment_canonical_part(
                    session_id=session["session_id"],
                    owner_id=owner,
                    attachment_id=str(block.get("attachment_id") or ""),
                    item_index=item_index,
                    semantic_role=(
                        str(block.get("semantic_role") or "audio_attachment")
                        if block_type == "audio"
                        else str(block.get("semantic_role") or "") or None
                    ),
                    caption=str(block.get("caption") or ""),
                    detail=str(block.get("detail") or ""),
                )
                if block_type == "audio" and canonical_part["modality"] != "audio":
                    raise ValueError("audio content requires an audio attachment")
                if (
                    canonical_part["modality"] == "audio"
                    and canonical_part.get("semantic_role") == "voice_message"
                    and not self._native_audio_chat_v1_ready()
                ):
                    raise SessionConflict("native voice Session Turns are not enabled")
                total_attachment_bytes += int(canonical_part["size_bytes"])
                if total_attachment_bytes > MAX_SESSION_ATTACHMENT_TOTAL_BYTES:
                    raise ValueError(
                        "message exceeds the configured total attachment size limit"
                    )
                canonical_parts.append(canonical_part)
            else:
                raise ValueError(f"unsupported message content type {block_type!r}")
        canonical_content = canonical_request_content(canonical_parts)
        source_declaration = payload.get("message_source")
        normalized_source_declaration = None
        if source_declaration is not None:
            normalized_source_declaration = normalize_external_source(
                source_declaration
            )
        proofs = payload.get("private_authorization_proofs")
        binding = payload.get("private_authorization_binding")
        authorization_metadata: dict[str, Any] = {}
        if isinstance(proofs, list):
            authorization_metadata[PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY] = [
                dict(item) for item in proofs if isinstance(item, Mapping)
            ]
        if isinstance(binding, Mapping):
            authorization_metadata[PRIVATE_AUTHORIZATION_BINDING_METADATA_KEY] = (
                dict(binding)
            )
        supplied_metadata = payload.get("request_metadata")
        if isinstance(supplied_metadata, Mapping):
            connector_evidence = supplied_metadata.get(
                CONNECTOR_EVIDENCE_METADATA_KEY
            )
            if connector_evidence is not None:
                if not isinstance(connector_evidence, Mapping):
                    raise ValueError("connector evidence must be an object")
                authorization_metadata[CONNECTOR_EVIDENCE_METADATA_KEY] = dict(
                    connector_evidence
                )
        if validate_only:
            return {
                "runtime": runtime,
                "message": message,
                "content": content,
                "display_text": display_text,
                "text": text,
                "attachment_blocks": attachment_blocks,
                "idempotency_key": idempotency_key,
                "canonical_content": canonical_content,
            }
        from orchestrator import runtime_transfer

        transfer_session_metadata = {
            "session_id": session["session_id"],
            "owner_id": owner,
            "session_surface": surface,
            "session_channel_key": client_id,
        }
        transfer_request_fingerprint = {
            "kind": "session-run",
            "payload_sha256": hashlib.sha256(
                json.dumps(
                    payload,
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        }
        if runtime_transfer.session_request_requires_transfer_fence(
            canonical_content
        ):
            redirect = runtime_transfer.authoritative_transfer_redirect_snapshot(
                runtime
            )
            if redirect is not None:
                transfer_response = self._transfer_redirect_response(
                    runtime,
                    source="session-api",
                    session_metadata=transfer_session_metadata,
                    idempotency_key=idempotency_key,
                    request_fingerprint=transfer_request_fingerprint,
                    redirect=redirect,
                )
                if transfer_response is not None:
                    return transfer_response
        if attachment_blocks and is_steer_command_line(text):
            # The Workbench sends files through this authenticated Session API:
            # a /steer that carries attachments stays the command and keeps the
            # attachments it has already committed.  It sits behind the same
            # transfer fence and admits through the Session's idempotency and
            # context-generation protection before anything interrupts a turn.
            return await self._execute_session_steer_command(
                runtime=runtime,
                session=session,
                owner=owner,
                text=text,
                surface=surface,
                client_id=client_id,
                canonical_content=canonical_content,
                idempotency_key=idempotency_key,
                expected_context_generation=payload.get(
                    "session_context_generation"
                ),
            )
        transcript_state = self._begin_session_voice_transcription(
            runtime=runtime,
            canonical_content=canonical_content,
            terminal=surface,
        )
        try:
            req_meta = {
                "session_id": session["session_id"],
                "owner_id": owner,
                "session_surface": surface,
                "session_channel_key": client_id,
                "execution_mode": payload.get("execution_mode"),
                "parent_run_id": payload.get("parent_run_id"),
                "session_message_text": text,
                "session_message_display_text": display_text,
                "session_message_content": content,
                "session_message_context": (
                    dict(message_context) if isinstance(message_context, Mapping) else None
                ),
                "session_context_generation": payload.get(
                    "session_context_generation"
                ),
                "response_preferences": response_preferences,
                **(
                    {
                        MESSAGE_SOURCE_CLAIM_METADATA_KEY: (
                            normalized_source_declaration
                        )
                    }
                    if normalized_source_declaration is not None
                    else {}
                ),
                **authorization_metadata,
                **tui_metadata,
            }
            if confirmation_id is not None:
                req_meta["ingress_confirmation_id"] = confirmation_id
            if confirmed_at is not None:
                req_meta["confirmed_at"] = confirmed_at

            request_id = await runtime.enqueue_request(
                runtime._primary_chat_id(),
                text,
                "tui" if surface == "tui" else "session-api",
                text[:160],
                deliver_to_telegram=True,
                idempotency_key=idempotency_key,
                request_metadata=req_meta,
                request_content=canonical_content,
            )
        except Exception as exc:
            if transcript_state is not None:
                transcript_state["task"].cancel()
            redirect = runtime_transfer.transfer_redirect_from_exception(exc)
            if redirect is not None:
                transfer_response = self._transfer_redirect_response(
                    runtime,
                    source="session-api",
                    session_metadata=transfer_session_metadata,
                    idempotency_key=idempotency_key,
                    request_fingerprint=transfer_request_fingerprint,
                    redirect=redirect,
                )
                if transfer_response is not None:
                    return transfer_response
            raise
        if not request_id:
            if transcript_state is not None:
                transcript_state["task"].cancel()
            raise SessionConflict("request was not accepted")
        self._bind_session_voice_transcription(
            runtime=runtime,
            state=transcript_state,
            request_id=str(request_id),
        )
        run = self.session_store.get_run_by_request(request_id)
        return {
            "session_id": session["session_id"],
            "run_id": run["run_id"],
            "message_id": run["user_message_id"],
            "request_id": request_id,
            "state": run["state"],
        }

    @staticmethod
    def _steer_command_media(
        canonical_content: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Describe already committed Session attachments for ``/steer``."""

        media: list[dict[str, Any]] = []
        for part in canonical_content.get("parts") or ():
            if not isinstance(part, Mapping) or part.get("type") != "media":
                continue
            kind = (
                str(part.get("kind") or part.get("modality") or "document")
                .strip()
                .casefold()
            )
            media.append(
                {
                    "attachment_id": str(part.get("attachment_id") or ""),
                    "local_path": str(part.get("local_ref") or ""),
                    "media_kind": "photo" if kind == "image" else (kind or "document"),
                    "filename": str(part.get("filename") or "attachment"),
                    "mime_type": str(part.get("mime_type") or ""),
                }
            )
        return media

    @staticmethod
    def _steer_command_request_id(slash_result: Mapping[str, Any]) -> str:
        request_id = str(slash_result.get("derived_request_id") or "").strip()
        if request_id:
            return request_id
        result = slash_result.get("result")
        if isinstance(result, Mapping):
            request_id = str(result.get("request_id") or "").strip()
            if request_id:
                return request_id
            new_run = result.get("new_run")
            if isinstance(new_run, Mapping):
                return str(new_run.get("request_id") or "").strip()
        return ""

    async def _execute_session_steer_command(
        self,
        *,
        runtime: Any,
        session: Mapping[str, Any],
        owner: str,
        text: str,
        surface: str,
        client_id: str,
        canonical_content: Mapping[str, Any],
        idempotency_key: str = "",
        expected_context_generation: Any = None,
    ) -> dict[str, Any]:
        """Run a Session API ``/steer`` that carries committed attachments.

        The Session admission protection that guards an ordinary message guards
        this command first: a stale context generation is refused, and an
        Idempotency-Key that already admitted a Run returns that Run instead of
        interrupting the active turn a second time.
        """

        session_id = session["session_id"]

        def admitted_run() -> dict[str, Any] | None:
            """Judge this request against the Session as it stands right now.

            Read fresh, so the same check can run again once the command owns
            its lock: a generation switch or a concurrent retry that landed
            while this request waited is what decides the request, not the
            snapshot taken when it arrived.
            """

            return admit_session_steer(
                self.session_store,
                session_id=session_id,
                owner_id=owner,
                expected_context_generation=expected_context_generation,
                idempotency_key=idempotency_key,
            )

        replay = admitted_run()
        if replay is not None:
            return {"session_id": session_id, **replay}
        tui = surface == "tui"
        try:
            slash_result = await try_execute_slash_command_text(
                runtime,
                text,
                source_channel="tui_session_command" if tui else "session_api_command",
                session_metadata={
                    "session_id": session_id,
                    "owner_id": owner,
                    # The command surface is the Session API connector, exactly as
                    # for a text-only Session command invocation.
                    "connector_id": "tui" if tui else "session_api",
                    "session_surface": "tui" if tui else "session-api",
                    "session_channel_key": client_id,
                    "_hashi_command_media": self._steer_command_media(
                        canonical_content
                    ),
                    "_hashi_command_idempotency_key": str(idempotency_key),
                    # A Function Worker owns the command lock, so the admission
                    # facts travel with the command and are judged again there.
                    "_hashi_expected_context_generation": (
                        expected_context_generation
                    ),
                },
                admission_guard=admitted_run,
            )
        except Exception as exc:
            # A Worker judges the same admission under its own command lock;
            # its typed refusal must reach the caller as the Session conflict
            # it is, not as an unrelated server failure.
            from orchestrator.function_worker_protocol import (
                FunctionWorkerRemoteError,
            )

            remote = (
                exc.error
                if isinstance(exc, FunctionWorkerRemoteError)
                and isinstance(exc.error, Mapping)
                else {}
            )
            if remote.get("type") == "SessionConflict":
                raise SessionConflict(
                    str(remote.get("message") or "session_conflict")
                ) from exc
            raise
        if slash_result is None:
            raise SteerCommandContractError(
                "steer_unavailable", "steer command is unavailable", status=400
            )
        if slash_result.get("ok") is not True:
            error_code = str(
                slash_result.get("error_code")
                or slash_result.get("error")
                or "steer_failed"
            )
            error_message = str(
                slash_result.get("error_message")
                or slash_result.get("error")
                or error_code
            )
            raise SteerCommandContractError(error_code, error_message, status=409)
        request_id = self._steer_command_request_id(slash_result)
        if not request_id:
            raise SessionConflict("steer command did not queue a request")
        run = self.session_store.get_run_by_request(request_id)
        return {
            "session_id": session["session_id"],
            "run_id": run["run_id"],
            "message_id": run["user_message_id"],
            "request_id": request_id,
            "state": run["state"],
        }

    async def handle_v1_session_runs_create(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Session Run request body must be an object")
            session = self.session_store.get_session(
                request.match_info["session_id"], owner_id=owner, include_deleted=False
            )
            surface = str(payload.get("surface") or "session-api").strip().lower()
            is_loopback = is_request_loopback(request)
            # TUI is intentionally outside the network freshness policy.  The
            # exemption comes from Remote-sealed connector evidence on the
            # loopback hop, never from caller-owned surface/client ID strings.
            message = payload.get("message")
            message_content = (
                message.get("content")
                if isinstance(message, Mapping)
                else None
            )
            tui_prompt = "\n".join(
                str(block.get("text") or "")
                for block in (message_content or ())
                if isinstance(block, Mapping) and block.get("type") == "text"
            )
            supplied_metadata = payload.get("request_metadata")
            connector_claims = verify_connector_evidence(
                self.config_path.parent,
                evidence=(
                    supplied_metadata.get(CONNECTOR_EVIDENCE_METADATA_KEY)
                    if isinstance(supplied_metadata, Mapping)
                    else None
                ),
                prompt=tui_prompt,
            )
            origin_evidence = (
                connector_claims.get("_origin_instance_evidence")
                if isinstance(connector_claims, Mapping)
                else None
            )
            trusted_local_tui = bool(
                is_loopback
                and surface == "tui"
                and isinstance(connector_claims, Mapping)
                and connector_claims.get(MESSAGE_SOURCE_RESERVED_METADATA_KEY)
                == "tui"
                and isinstance(origin_evidence, Mapping)
                and str(origin_evidence.get("id") or "").strip()
                and str(origin_evidence.get("assurance") or "").strip()
                == "shared_network_hmac"
            )
            # Remote Workbench authentication terminates at the Remote
            # gateway, which then relays over loopback.  Only its locally
            # sealed connector evidence may retain the remote 60-second
            # freshness window; caller-owned surface or metadata cannot.
            trusted_remote_workbench = bool(
                is_loopback
                and isinstance(connector_claims, Mapping)
                and connector_claims.get(NETWORK_INGRESS_SCOPE_CLAIM_KEY)
                == REMOTE_WORKBENCH_INGRESS_SCOPE
                and isinstance(origin_evidence, Mapping)
                and str(origin_evidence.get("id") or "").strip()
                and str(origin_evidence.get("assurance") or "").strip()
                == "shared_network_hmac"
            )
            originated_at = payload.get("originated_at") or (
                message.get("originated_at") if isinstance(message, dict) else None
            )
            is_remote = not is_loopback or trusted_remote_workbench
            freshness = (
                None
                if trusted_local_tui
                else classify_freshness(
                    ingress_type="workbench",
                    originated_at=originated_at,
                    is_remote=is_remote,
                )
            )
            # A Session API client that omits the required original-send time
            # is speaking an older frontend protocol.  That is not evidence of
            # delay, so do not create a misleading confirmation or a Run.
            if freshness is not None and freshness.reason == "timestamp_missing":
                return web.json_response(
                    {
                        "ok": False,
                        "accepted": False,
                        "code": "frontend_message_protocol_incompatible",
                        "error": (
                            "This frontend message protocol is incompatible: "
                            "originated_at is required."
                        ),
                        "freshness_reason": freshness.reason,
                    },
                    status=409,
                    headers={"Cache-Control": "no-store"},
                )
            if freshness is not None and not freshness.is_fresh:
                prepared = await self._execute_session_run_from_payload(
                    session,
                    owner,
                    payload,
                    request=request,
                    validate_only=True,
                )
                text = prepared["text"]
                display_text = prepared["display_text"]
                idempotency_key = prepared["idempotency_key"]
                canonical_content = prepared["canonical_content"]

                digest_payload = {
                    "session_id": session["session_id"],
                    "owner_id": owner,
                    "payload": payload,
                }
                payload_digest = "sha256:" + hashlib.sha256(
                    json.dumps(
                        digest_payload,
                        sort_keys=True,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                ).hexdigest()

                canonical_parts = (
                    list(canonical_content.get("parts") or [])
                    if isinstance(canonical_content, Mapping)
                    else []
                )
                canonical_attachments = [
                    part
                    for part in canonical_parts
                    if isinstance(part, Mapping)
                    and str(part.get("type") or "") == "media"
                ]
                display_metadata = {
                    "text": text if text else (display_text or ""),
                    "attachment_count": len(canonical_attachments),
                    "attachment_names": [
                        str(part.get("filename") or "attachment")
                        for part in canonical_attachments
                    ],
                }
                source_message_id = str(
                    payload.get("source_message_id")
                    or (
                        message.get("client_message_id")
                        if isinstance(message, dict)
                        else None
                    )
                    or idempotency_key
                )
                expires_at = freshness.expires_at.isoformat().replace("+00:00", "Z")

                conf = self.ingress_confirmation.register_pending(
                    session_id=session["session_id"],
                    owner_id=owner,
                    agent_id=session["agent_id"],
                    connector_id="session_api",
                    transport="workbench_remote" if is_remote else "workbench_local",
                    source_message_id=source_message_id,
                    idempotency_key=idempotency_key,
                    payload_digest=payload_digest,
                    message_kind="frontend_message",
                    context_generation=session.get("context_generation", 1),
                    originated_at=originated_at,
                    received_at=freshness.received_at,
                    threshold_seconds=freshness.threshold_seconds,
                    reason=freshness.reason,
                    delay_seconds=freshness.delay_seconds,
                    expires_at=expires_at,
                    payload=payload,
                    display_metadata=display_metadata,
                )
                if conf["state"] == "confirmed" and conf.get("run_id"):
                    run = self.session_store.get_run(conf["run_id"], owner_id=owner)
                    return web.json_response(
                        {
                            "ok": True,
                            "accepted": True,
                            "session_id": session["session_id"],
                            "run_id": run["run_id"],
                            "message_id": run["user_message_id"],
                            "request_id": run["request_id"],
                            "state": run["state"],
                            "replayed": True,
                        },
                        status=202,
                        headers={"Cache-Control": "no-store"},
                    )
                public_conf = self.ingress_confirmation.public_record(conf)
                waiting = conf["state"] in {
                    "awaiting_confirmation",
                    "confirming",
                }
                return web.json_response(
                    {
                        "ok": True,
                        "accepted": False,
                        "session_id": session["session_id"],
                        "state": conf["state"],
                        "confirmation_required": waiting,
                        "confirmation": {
                            **public_conf,
                            "id": conf["confirmation_id"],
                        },
                    },
                    status=202,
                    headers={"Cache-Control": "no-store"},
                )

            # Fresh messages (including the always-local TUI) execute normally.
            result = await self._execute_session_run_from_payload(
                session, owner, payload, request=request
            )
            if isinstance(result, web.Response):
                return result
            return web.json_response(
                {
                    "ok": True,
                    "session_id": session["session_id"],
                    "run_id": result["run_id"],
                    "message_id": result["message_id"],
                    "request_id": result["request_id"],
                    "state": result["state"],
                },
                status=202,
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_ingress_confirmations_list(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            session_id = request.match_info["session_id"]
            session = self.session_store.get_session(
                session_id, owner_id=owner, include_deleted=False
            )
            limit = int(request.query.get("limit", 50))
            confirmations = self.ingress_confirmation.list(
                session_id=session["session_id"],
                owner_id=owner,
                limit=limit,
            )
            return web.json_response(
                {
                    "ok": True,
                    "session_id": session_id,
                    "confirmations": [
                        self.ingress_confirmation.public_record(item)
                        for item in confirmations
                    ],
                },
                headers={"Cache-Control": "no-store"},
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_ingress_confirmation_get(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            session_id = request.match_info["session_id"]
            confirmation_id = request.match_info["confirmation_id"]
            session = self.session_store.get_session(
                session_id, owner_id=owner, include_deleted=False
            )
            confirmation = self.ingress_confirmation.get(
                confirmation_id=confirmation_id,
                owner_id=owner,
                session_id=session["session_id"],
            )
            return web.json_response(
                {
                    "ok": True,
                    "session_id": session_id,
                    "confirmation": self.ingress_confirmation.public_record(
                        confirmation
                    ),
                },
                headers={"Cache-Control": "no-store"},
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_ingress_confirmation_decide(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            session_id = request.match_info["session_id"]
            confirmation_id = request.match_info["confirmation_id"]
            session = self.session_store.get_session(
                session_id, owner_id=owner, include_deleted=False
            )
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("decision request body must be an object")
            if set(body) != {"decision"}:
                raise ValueError("decision request may contain only 'decision'")
            decision = str(body.get("decision") or "").strip().lower()
            if decision not in {"confirm", "discard"}:
                raise ValueError("decision must be either 'confirm' or 'discard'")
            # The route's Session is part of the authority boundary.  Owning
            # two Sessions must not let a caller decide a confirmation from
            # one by presenting its ID through the other Session's endpoint.
            self.ingress_confirmation.get(
                confirmation_id=confirmation_id,
                owner_id=owner,
                session_id=session["session_id"],
            )

            if decision == "discard":
                record = await self.ingress_confirmation.decide_async(
                    confirmation_id=confirmation_id,
                    decision="discard",
                    owner_id=owner,
                )
                if str(record.get("message_kind") or "").startswith("hchat_"):
                    self._hchat_status_recovery_event.set()
                return web.json_response(
                    {
                        "ok": True,
                        "session_id": session_id,
                        "confirmation_id": confirmation_id,
                        "state": record["state"],
                        "decision": record["decision"],
                        "run_id": None,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            # decision == 'confirm'
            async def _execute_confirmed_run(rec):
                if str(rec.get("message_kind") or "").startswith("hchat_"):
                    saved_payload = rec.get("payload") or {}
                    if saved_payload.get("execution_kind") == "exchange_inbox":
                        result = await (await self._get_exchange_ingress_service()).confirm_pending(
                            str(saved_payload.get("inbox_key") or ""),
                            confirmation_id=str(rec.get("confirmation_id") or ""),
                        )
                        return result.run_id
                    runtime_payload = saved_payload.get("runtime_payload")
                    enqueue_kwargs = saved_payload.get("enqueue_kwargs")
                    if not isinstance(runtime_payload, Mapping) and isinstance(
                        enqueue_kwargs, Mapping
                    ):
                        exchange_kind = str(
                            enqueue_kwargs.get("exchange_kind") or "message"
                        )
                        protocol_message_id = str(
                            enqueue_kwargs.get("message_id")
                            or saved_payload.get("message_id")
                            or ""
                        )
                        from_instance = str(
                            enqueue_kwargs.get("from_instance") or ""
                        ).strip().upper()
                        from_agent = str(
                            enqueue_kwargs.get("from_agent") or ""
                        ).strip().casefold()
                        target_instance = str(
                            enqueue_kwargs.get("to_instance")
                            or getattr(self.global_config, "instance_id", "")
                        ).strip().upper()
                        target_agent = str(
                            enqueue_kwargs.get("to_agent")
                            or saved_payload.get("to_agent")
                            or ""
                        ).strip().casefold()
                        authenticated_peer = str(
                            enqueue_kwargs.get("authenticated_peer") or ""
                        ).strip().upper()
                        route_trace = [
                            str(item).strip().upper()
                            for item in enqueue_kwargs.get("route_trace") or ()
                            if str(item).strip().upper()
                            not in {from_instance, target_instance}
                        ]
                        hchat_claim = {
                            "from_agent": from_agent,
                            "from_instance": from_instance,
                            "to_agent": target_agent,
                            "to_instance": target_instance,
                            "authenticated_peer": authenticated_peer,
                            "network_authentication": str(
                                enqueue_kwargs.get("network_authentication")
                                or "not_verified"
                            ),
                            "sender_assurance": (
                                "shared_network_member_declared"
                                if authenticated_peer
                                else "declared"
                            ),
                            "relay_chain": route_trace,
                            "origin_instance": {
                                "id": from_instance,
                                "assurance": (
                                    "shared_network_hmac"
                                    if authenticated_peer == from_instance
                                    else "declared"
                                ),
                            },
                            "message_id": protocol_message_id,
                            "idempotency_key": saved_payload.get("idempotency_key"),
                            "payload_digest": (
                                enqueue_kwargs.get("payload_digest")
                                or saved_payload.get("payload_digest")
                            ),
                            "originated_at": saved_payload.get("originated_at"),
                            "message_type": (
                                "agent_reply"
                                if exchange_kind == "reply"
                                else "agent_message"
                            ),
                        }
                        claims: dict[str, Any] = {
                            MESSAGE_SOURCE_RESERVED_METADATA_KEY: "hchat",
                            HCHAT_CONTEXT_METADATA_KEY: hchat_claim,
                        }
                        protocol_attachments = enqueue_kwargs.get("attachments")
                        if protocol_attachments:
                            claims[HCHAT_ATTACHMENT_CLAIM_KEY] = (
                                canonical_hchat_attachment_manifest(
                                    protocol_attachments
                                )
                            )
                        private_proofs = [
                            dict(item)
                            for item in enqueue_kwargs.get(
                                "private_authorization_proofs"
                            )
                            or ()
                            if isinstance(item, Mapping)
                        ]
                        if private_proofs:
                            from orchestrator.private_authorization import (
                                authorization_content_sha256,
                            )

                            content_text = str(
                                enqueue_kwargs.get("authorization_content_text")
                                if enqueue_kwargs.get(
                                    "authorization_content_text"
                                )
                                is not None
                                else saved_payload.get("prompt_text") or ""
                            )
                            claims[PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY] = (
                                private_proofs
                            )
                            claims[PRIVATE_AUTHORIZATION_BINDING_METADATA_KEY] = {
                                "message_id": protocol_message_id,
                                "from_instance": from_instance,
                                "from_agent": from_agent,
                                "to_instance": target_instance,
                                "to_agent": target_agent,
                                "content_sha256": authorization_content_sha256(
                                    content_text
                                ),
                                "resources": list(
                                    enqueue_kwargs.get("authorization_resources")
                                    or ()
                                ),
                            }
                        from orchestrator.message_context import (
                            seal_connector_evidence,
                        )

                        prompt_text = str(saved_payload.get("prompt_text") or "")
                        evidence = seal_connector_evidence(
                            self.config_path.parent,
                            claims=claims,
                            prompt=prompt_text,
                        )
                        metadata = {
                            "system_exchange": True,
                            "system_exchange_kind": exchange_kind,
                            "system_exchange_terminal": exchange_kind == "reply",
                            "protocol_message_id": protocol_message_id,
                            "protocol_conversation_id": str(
                                enqueue_kwargs.get("conversation_id") or ""
                            ),
                            "protocol_from_instance": from_instance,
                            "protocol_from_agent": from_agent,
                            "connector_id": "remote",
                            "ingress_transport": "remote.protocol",
                            "owner_id": rec.get("owner_id"),
                            "session_id": rec.get("session_id"),
                            "session_surface": "workbench",
                            "session_channel_key": "default",
                        }
                        if evidence is not None:
                            metadata[CONNECTOR_EVIDENCE_METADATA_KEY] = evidence
                        runtime_payload = {
                            "text": prompt_text,
                            "source": f"protocol:{exchange_kind}",
                            "request_metadata": metadata,
                            "idempotency_key": saved_payload.get(
                                "idempotency_key"
                            ),
                        }
                        if protocol_attachments:
                            runtime_payload["remote_attachments"] = claims[
                                HCHAT_ATTACHMENT_CLAIM_KEY
                            ]
                        saved_payload = dict(saved_payload)
                        saved_payload["runtime_payload"] = runtime_payload
                        rec = dict(rec)
                        rec["payload"] = saved_payload
                    if (
                        rec.get("message_kind") == "hchat_request"
                        and isinstance(runtime_payload, Mapping)
                        and runtime_payload.get("remote_attachments") is not None
                    ):
                        agent_id = str(saved_payload.get("to_agent") or "").strip()
                        runtime = self._runtime_map().get(agent_id)
                        if runtime is None:
                            raise ValueError(
                                f"Agent runtime {agent_id!r} not found for confirmed HChat execution"
                            )
                        text = str(runtime_payload.get("text") or "")
                        source = str(runtime_payload.get("source") or "protocol:message")
                        metadata = dict(runtime_payload.get("request_metadata") or {})
                        idempotency_key = str(
                            saved_payload.get("idempotency_key") or ""
                        ).strip()
                        if not idempotency_key:
                            raise ValueError("confirmed HChat attachment idempotency key is missing")
                        attachments = canonical_hchat_attachment_manifest(
                            runtime_payload.get("remote_attachments")
                        )
                        claims = verify_connector_evidence(
                            self.config_path.parent,
                            evidence=metadata.get(CONNECTOR_EVIDENCE_METADATA_KEY),
                            prompt=text,
                        )
                        if (
                            not isinstance(claims, Mapping)
                            or canonical_hchat_attachment_manifest(
                                claims.get(HCHAT_ATTACHMENT_CLAIM_KEY)
                            )
                            != attachments
                        ):
                            raise ValueError(
                                "confirmed HChat attachment manifest does not match signed evidence"
                            )
                        (
                            canonical_content,
                            staged_attachment_ids,
                            resolved_session,
                            resolved_owner,
                        ) = await asyncio.to_thread(
                            self._stage_hchat_remote_attachments,
                            runtime=runtime,
                            text=text,
                            session_metadata=metadata,
                            idempotency_key=idempotency_key,
                            attachments=attachments,
                        )
                        try:
                            request_id = await runtime.enqueue_api_text(
                                text,
                                source=source,
                                deliver_to_telegram=True,
                                request_metadata=metadata,
                                request_content=canonical_content,
                                idempotency_key=idempotency_key,
                            )
                        except Exception:
                            existing = await asyncio.to_thread(
                                self.session_store.find_run_by_idempotency,
                                session_id=resolved_session["session_id"],
                                owner_id=resolved_owner,
                                idempotency_key=idempotency_key,
                            )
                            if existing is None:
                                await asyncio.to_thread(
                                    self.session_store.discard_unbound_attachments,
                                    session_id=resolved_session["session_id"],
                                    owner_id=resolved_owner,
                                    attachment_ids=staged_attachment_ids,
                                )
                                raise
                            request_id = str(existing["request_id"])
                        if not request_id:
                            raise RuntimeError(
                                "Agent runtime did not accept confirmed HChat attachment message"
                            )
                        run = self.session_store.get_run_by_request(
                            str(request_id),
                            owner_id=resolved_owner,
                            agent_id=agent_id,
                        )
                        return str(run.get("run_id") or "") or None
                    from orchestrator.hchat_freshness_gate import (
                        execute_confirmed_hchat,
                    )

                    return await execute_confirmed_hchat(
                        rec,
                        runtime_map_fn=self._runtime_map,
                        session_store=self.session_store,
                        hashi_root=self.config_path.parent,
                    )
                saved_payload = rec["payload"]
                exec_result = await self._execute_session_run_from_payload(
                    session,
                    owner,
                    saved_payload,
                    # Decision-request headers must not replace the immutable
                    # client identity or idempotency data captured on arrival.
                    request=None,
                    confirmation_id=rec["confirmation_id"],
                    confirmed_at=self.ingress_confirmation._now_iso(),
                )
                if isinstance(exec_result, web.Response):
                    raise ValueError("Unexpected response during run execution")
                return exec_result["run_id"]

            record = await self.ingress_confirmation.decide_async(
                confirmation_id=confirmation_id,
                decision="confirm",
                owner_id=owner,
                execute_fn=_execute_confirmed_run,
            )
            if str(record.get("message_kind") or "").startswith("hchat_"):
                self._hchat_status_recovery_event.set()
            run_payload: dict[str, Any] = {}
            if record.get("run_id"):
                if str(record.get("message_kind") or "").startswith("hchat_"):
                    # Some authenticated transports retain a transport-scoped
                    # execution owner.  The confirmation owner may see the
                    # release result, but must not receive another owner's Run.
                    run_payload = {"run_id": record["run_id"]}
                else:
                    run = self.session_store.get_run(record["run_id"], owner_id=owner)
                    run_payload = {
                        "run_id": run["run_id"],
                        "request_id": run["request_id"],
                        "message_id": run["user_message_id"],
                        "run_state": run["state"],
                    }
            return web.json_response(
                {
                    "ok": True,
                    "session_id": session_id,
                    "confirmation_id": confirmation_id,
                    "state": record["state"],
                    "decision": record["decision"],
                    **run_payload,
                },
                status=202 if record["state"] == "confirming" else 200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_command_invocation(self, request):
        """Admit one typed command against an owner-scoped, generation-bound Session."""

        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            if not isinstance(payload, Mapping):
                raise ValueError("command invocation must be an object")
            allowed_fields = {
                "command",
                "arguments",
                "client_id",
                "request_id",
                "ui_locale",
                "context_generation",
                "request_metadata",
                # Optional panel declaration: when a frontend says which panel
                # issued the command, the backend enforces that panel's scope
                # boundary.  Omitting it keeps every existing caller unchanged.
                "panel_scope",
            }
            if set(payload) - allowed_fields:
                raise ValueError("command invocation contains unsupported fields")
            command = str(payload.get("command") or "").strip().casefold()
            arguments = payload.get("arguments", [])
            client_id = str(payload.get("client_id") or "").strip()
            request_id = str(payload.get("request_id") or "").strip()
            ui_locale = str(payload.get("ui_locale") or "en").strip()
            context_generation = payload.get("context_generation")
            from orchestrator.command_interactions import ID_PATTERN

            if not command or len(command) > 128 or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789_.:-"
                for character in command
            ):
                raise ValueError("command name is invalid")
            if not isinstance(arguments, list) or any(
                not isinstance(argument, str) for argument in arguments
            ):
                raise ValueError("command arguments are invalid")
            evidence_arguments = list(arguments)
            if command == "sys":
                arguments = normalize_sys_arguments(arguments)
            elif command == "steer":
                # One opaque sentence: the word-count and short-argument
                # ceilings belong to tokenized commands, not to /steer.
                arguments = normalize_steer_arguments(arguments)
            if command not in {"sys", "steer"} and (
                len(arguments) > 64
                or any(len(argument) > 4096 for argument in arguments)
            ):
                # Bound the payload before any formatting or parsing work.  This
                # handler runs on the shared API event loop, so an oversized
                # argument must be refused cheaply instead of being serialized
                # and re-parsed first.
                raise ValueError("command arguments are invalid")
            # Authorization must judge the exact command the handler executes.
            # This endpoint re-serializes the arguments into one slash command
            # line that the executor parses again, so gate on that re-parsed
            # form: whitespace a raw argument list hides must not reach the gate
            # as "no target" while the handler resolves a real sibling Agent.
            from orchestrator.admin_local_testing import _format_slash_command_line

            command_line = _format_slash_command_line(command, arguments)
            gated_command, gated_arguments = parse_slash_command_text(command_line)
            if not ID_PATTERN.fullmatch(client_id) or not ID_PATTERN.fullmatch(
                request_id
            ):
                raise ValueError("command invocation identity is invalid")
            if not ui_locale or len(ui_locale) > 24 or any(
                ord(character) < 32 for character in ui_locale
            ):
                raise ValueError("command locale is invalid")
            panel_scope = payload.get("panel_scope")
            if panel_scope is not None:
                if not isinstance(panel_scope, str):
                    raise ValueError("command panel scope is invalid")
                panel_scope = panel_scope.strip().casefold()
                if panel_scope not in {"agent", "global"}:
                    raise ValueError("command panel scope is invalid")
            if (
                not isinstance(context_generation, int)
                or isinstance(context_generation, bool)
                or context_generation < 1
            ):
                raise ValueError("command context generation is invalid")

            if panel_scope is not None:
                # Judge the re-parsed form, so whitespace cannot hide a
                # global-only argument from this boundary.
                from orchestrator.command_scopes import check_panel_scope

                violation = check_panel_scope(
                    gated_command or command, gated_arguments, panel_scope
                )
                if violation is not None:
                    return web.json_response(
                        {
                            "ok": False,
                            "error_code": violation,
                            "panel_scope": panel_scope,
                        },
                        status=400,
                    )

            session_id = str(request.match_info.get("session_id") or "")
            session = self.session_store.get_session(
                session_id, owner_id=owner, include_deleted=False
            )
            if int(session.get("context_generation") or 0) != context_generation:
                raise SessionConflict("session context changed before command admission")
            runtime = self._runtime_map().get(str(session.get("agent_id") or ""))
            if runtime is None:
                raise SessionNotFound("agent runtime not found")
            if panel_scope is not None:
                # The per-Agent panel speaks for one Agent.  Actions that name
                # their target (``/clone``, ``/move``) must name *this* Session's
                # Agent; the identity is only known after the Session resolves,
                # which is still before any command executes.
                from orchestrator.command_scopes import check_panel_agent_target

                target_violation = check_panel_agent_target(
                    gated_command or command,
                    gated_arguments,
                    panel_scope,
                    str(session.get("agent_id") or ""),
                )
                if target_violation is not None:
                    return web.json_response(
                        {
                            "ok": False,
                            "error_code": target_violation,
                            "panel_scope": panel_scope,
                        },
                        status=400,
                    )
            if command == "forget":
                denied = self._guard_agent_management_access(request, str(session["agent_id"]))
                if denied is not None:
                    return denied
            denied = self._guard_config_transfer_command(
                request,
                str(session["agent_id"]),
                gated_command or command,
                gated_arguments,
            )
            if denied is not None:
                return denied

            request_metadata = payload.get("request_metadata")
            connector_claims = None
            if request_metadata is not None:
                if not isinstance(request_metadata, Mapping):
                    raise ValueError("command request metadata is invalid")
                if set(request_metadata) - {CONNECTOR_EVIDENCE_METADATA_KEY}:
                    raise ValueError("command request metadata contains unsupported fields")
                evidence = request_metadata.get(CONNECTOR_EVIDENCE_METADATA_KEY)
                if evidence is not None:
                    from orchestrator.message_context import verify_connector_evidence

                    prompt_binding = json.dumps(
                        {"command": command, "arguments": evidence_arguments},
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    connector_claims = verify_connector_evidence(
                        self.config_path.parent,
                        evidence=evidence,
                        prompt=prompt_binding,
                    )
                    origin = (
                        connector_claims.get("_origin_instance_evidence")
                        if isinstance(connector_claims, Mapping)
                        else None
                    )
                    if (
                        not isinstance(connector_claims, Mapping)
                        or connector_claims.get("_message_source_reserved") != "tui"
                        or not isinstance(origin, Mapping)
                        or origin.get("assurance") != "shared_network_hmac"
                        or not re.fullmatch(
                            r"[A-Z0-9][A-Z0-9_-]{0,31}",
                            str(origin.get("id") or "").strip().upper(),
                        )
                    ):
                        return self._v1_error(
                            ValueError("TUI command relay evidence is invalid"),
                            status=403,
                        )

            connector_id = "tui" if connector_claims is not None else "session_api"
            compatibility_adapter_id = f"{connector_id}.command"
            frontend_command = normalize_compatibility_operation(
                compatibility_adapter_id,
                {
                    "kind": "command",
                    "name": command,
                    "arguments": arguments,
                },
            )
            from orchestrator.frontend_connector_registry import (
                get_connector_customization,
            )

            local_override = get_connector_customization(
                connector_id,
                kind="command_override",
                key=command,
            )
            if local_override and local_override.get("route") == "connector_local":
                raise ValueError(
                    f"registered Connector-local command /{command} "
                    f"must be handled by {connector_id}"
                )

            if command == "telegram":
                return web.json_response(
                    {
                        "ok": False,
                        "accepted": False,
                        "slash_command": False,
                        "command_compatibility_required": True,
                        "code": "command_compatibility_required",
                    }
                )
            from orchestrator.slash_command_audit import is_supported_slash_command

            if not is_supported_slash_command(runtime, command):
                return web.json_response(
                    {
                        "ok": False,
                        "accepted": False,
                        "slash_command": False,
                        "command_not_found": True,
                        "code": "command_not_found",
                    }
                )

            actor = getattr(self.global_config, "authorized_id", None)
            checker = getattr(runtime, "_is_authorized_user", None)
            if type(actor) is not int or (
                callable(checker) and not checker(actor)
            ):
                return self._v1_error(
                    ValueError("command actor is not authorized"), status=403
                )
            from orchestrator import command_interaction_bridge

            instance_id = str(
                getattr(self.global_config, "instance_id", "") or ""
            ).strip().upper()
            command_surface = "tui" if connector_id == "tui" else "session-api"
            ingress_transport = (
                "tui-session-command"
                if connector_id == "tui"
                else "session-api-command"
            )
            source_channel = (
                "tui_session_command"
                if connector_id == "tui"
                else "session_api_command"
            )
            connection_binding = hashlib.sha256(
                f"{ingress_transport}-v1\0{instance_id}\0{session_id}\0{client_id}".encode(
                    "utf-8"
                )
            ).hexdigest()
            operation = {
                "version": 1,
                "op": "open",
                "client_id": client_id,
                "request_id": request_id,
                "ui_locale": ui_locale,
                "command": command_line,
            }
            metadata = {
                "actor_id": actor,
                "instance_id": instance_id,
                "session_surface": command_surface,
                "session_channel_key": client_id,
                "owner_id": owner,
                "session_id": session_id,
                "context_generation": context_generation,
                "connection_binding": connection_binding,
                "connector_id": connector_id,
                "ingress_transport": ingress_transport,
                "source_channel": source_channel,
                "frontend_operation": frontend_command["operation"],
                "fc_compatibility_adapter_id": compatibility_adapter_id,
                **({"_hashi_forget_authenticated": True} if command == "forget" else {}),
            }
            if connector_claims is not None:
                metadata["origin_instance"] = str(
                    connector_claims["_origin_instance_evidence"]["id"]
                ).strip().upper()
            command_invocation = (
                command_interaction_bridge.build_frontend_command_invocation(
                    {"client_id": client_id, "request_id": request_id},
                    metadata,
                    actor=actor,
                    command_name=command,
                    arguments=arguments,
                )
            )
            request_digest = hashlib.sha256(
                json.dumps(
                    {
                        "arguments": arguments,
                        "client_id": client_id,
                        "command": command,
                        "context_generation": context_generation,
                        "connector_id": connector_id,
                        "origin_instance": metadata.get("origin_instance")
                        or instance_id,
                        "session_id": session_id,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            reservation = self.session_store.reserve_frontend_command_invocation(
                session_id=session_id,
                owner_id=owner,
                client_id=client_id,
                request_id=request_id,
                request_digest=request_digest,
                context_generation=context_generation,
                invocation=command_invocation,
                record_input=True,
            )
            if reservation["state"] == "completed":
                replay = dict(reservation["response"])
                replay["command_event_id"] = reservation.get("event_id")
                replay["replayed"] = True
                replay_status = int(replay.get("http_status") or 200)
                return web.json_response(replay, status=replay_status)
            if reservation["state"] == "pending":
                return web.json_response(
                    {
                        "ok": False,
                        "accepted": None,
                        "slash_command": True,
                        "outcome_unknown": True,
                        "code": "command_outcome_unknown",
                        "command": command,
                        "session_id": session_id,
                        "context_generation": context_generation,
                    },
                    status=409,
                )
            result = None
            if getattr(self, "permission_control", None) is not None:
                from orchestrator.permissions.frontend_binding import dispatch_permission_operation

                result = await dispatch_permission_operation(
                    self, request, runtime, operation, metadata,
                )
            if result is None:
                result = await command_interaction_bridge.dispatch_command_interaction(
                    runtime, operation, metadata
                )
            response = dict(result) if isinstance(result, Mapping) else {
                "ok": False,
                "error_code": "command_invocation_response_invalid",
            }
            response.update(
                {
                    "slash_command": True,
                    "command": command,
                    "agent": str(session.get("agent_id") or ""),
                    "session_id": session_id,
                    "context_generation": context_generation,
                }
            )
            response.setdefault("command_invocation", command_invocation)
            completion = self.session_store.complete_frontend_command_invocation(
                session_id=session_id,
                owner_id=owner,
                client_id=client_id,
                request_id=request_id,
                request_digest=request_digest,
                response=response,
            )
            response = dict(completion["response"])
            response["command_event_id"] = completion.get("event_id")
            response["replayed"] = bool(completion.get("replayed"))
            status = int(response.get("http_status") or 200)
            if status < 200 or status > 599:
                status = 200 if response.get("ok") else 400
            return web.json_response(response, status=status)
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_run_get(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            run = await asyncio.to_thread(
                self.session_store.get_run,
                request.match_info["run_id"], owner_id=owner
            )
            if run["session_id"] != request.match_info["session_id"]:
                raise SessionNotFound("run not found in Session")
            final_message = None
            if run.get("final_message_id"):
                final_message = await asyncio.to_thread(
                    self.session_store.get_message,
                    run["final_message_id"],
                    session_id=run["session_id"],
                    owner_id=owner,
                )
            return web.json_response(
                {"ok": True, "run": run, "final_message": final_message}
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_run_by_idempotency(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            idempotency_key = str(request.query.get("idempotency_key") or "").strip()
            if not idempotency_key or len(idempotency_key) > 400:
                raise ValueError("idempotency_key query parameter is required")
            run = await asyncio.to_thread(
                self.session_store.find_run_by_idempotency,
                session_id=request.match_info["session_id"],
                owner_id=owner,
                idempotency_key=idempotency_key,
            )
            return web.json_response(
                {
                    "ok": True,
                    "session_id": request.match_info["session_id"],
                    "idempotency_key": idempotency_key,
                    "run": run,
                },
                headers={"Cache-Control": "no-store"},
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_run_cancel(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            normalize_compatibility_operation(
                "session_api.control",
                {
                    "kind": "control",
                    "action": "cancel",
                    "target_run_id": request.match_info["run_id"],
                    "text": str(payload.get("reason") or "cancelled_by_user"),
                },
            )
            run = self.session_store.get_run(
                request.match_info["run_id"], owner_id=owner
            )
            if run["session_id"] != request.match_info["session_id"]:
                raise SessionNotFound("run not found in Session")
            response = await self._cancel_selected_run(
                run, owner_id=owner,
                reason=str(payload.get("reason") or "cancelled_by_user")[:160],
                source="session_api.run_cancel",
            )
            if response.status not in {200, 202}:
                return response
            result = json.loads(response.text)
            return web.json_response(
                {"ok": True, "run": self.session_store.get_run(run["run_id"], owner_id=owner),
                 "cancellation": result}, status=response.status,
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_events(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            consumer_id = str(request.query.get("consumer_id") or "").strip()
            if consumer_id:
                delivery = await asyncio.to_thread(
                    self.session_store.poll_event_consumer,
                    session_id=request.match_info["session_id"],
                    owner_id=owner,
                    consumer_id=consumer_id,
                    limit=int(request.query.get("limit") or 500),
                )
                return web.json_response({"ok": True, **delivery})
            rows = await asyncio.to_thread(
                self.session_store.events,
                request.match_info["session_id"],
                owner_id=owner,
                after_sequence=int(request.query.get("after_sequence") or 0),
                limit=int(request.query.get("limit") or 500),
                run_id=request.query.get("run_id"),
            )
            snapshot = await asyncio.to_thread(
                self.session_store.snapshot,
                request.match_info["session_id"], owner_id=owner
            )
            return web.json_response(
                {
                    "ok": True,
                    "events": rows,
                    "earliest_available_sequence": int(
                        snapshot["earliest_available_sequence"]
                    ),
                    "latest_sequence": int(snapshot["latest_sequence"]),
                }
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v2_frontend_feed(self, request):
        """Return the connector-neutral feed and accept only this endpoint's tasks."""

        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            from orchestrator.frontend_connector_registry import (
                canonical_connector_id,
                endpoint_id_for,
            )
            from orchestrator.frontend_projection import (
                poll_frontend_feed,
                project_ephemeral_feed,
            )

            surface = str(request.query.get("surface") or "backend-api").strip()
            connector_id = canonical_connector_id(
                surface,
                ingress_transport=surface,
                surface=surface,
            )
            if connector_id not in {
                "backend_api",
                "session_api",
                "tui",
                "external",
            }:
                raise ValueError("frontend feed surface is not a pull connector")
            channel_key = str(
                request.query.get("client_id")
                or request.headers.get("X-Client-Id")
                or "default"
            ).strip()
            if not channel_key or len(channel_key) > 512:
                raise ValueError("frontend feed client id is invalid")
            endpoint_id = endpoint_id_for(
                connector_id,
                ingress_transport=surface,
                channel_key=channel_key,
            )
            session_id = request.match_info["session_id"]
            feed = await self._frontend_read(
                "frontend.feed.poll",
                poll_frontend_feed,
                self.session_store,
                session_id,
                owner_id=owner,
                after_durable_sequence=int(
                    request.query.get("after_durable_sequence") or 0
                ),
                limit=int(request.query.get("limit") or 200),
                run_id=request.query.get("run_id"),
            )
            request_id = str(request.query.get("request_id") or "").strip()
            ephemeral_feed = {
                "ephemeral_events": [],
                "ephemeral_epoch": None,
                "ephemeral_watermark": max(
                    0, int(request.query.get("after_ephemeral_sequence") or 0)
                ),
                "ephemeral_latest_sequence": 0,
                "ephemeral_has_more": False,
                "ephemeral_replay_complete": True,
                "ephemeral_gap": False,
                "ephemeral_reset": False,
                "ephemeral_available": False,
            }
            if request_id:
                ephemeral_feed.update(
                    ephemeral_replay_complete=False,
                    ephemeral_gap=True,
                )
                run = await self._frontend_read(
                    "frontend.run.by_request",
                    self.session_store.get_run_by_request,
                    request_id,
                    owner_id=owner,
                )
                if run["session_id"] != session_id:
                    raise SessionNotFound("request activity not found")
                requested_run_id = str(request.query.get("run_id") or "").strip()
                if requested_run_id and requested_run_id != run["run_id"]:
                    raise SessionNotFound("request activity not found")
                runtime = self._runtime_map().get(str(run["agent_id"]))
                poll_activity = getattr(runtime, "poll_request_activity", None)
                activity_store = getattr(runtime, "request_activity", None)

                async def _poll_activity(after_sequence: int) -> dict[str, Any]:
                    if callable(poll_activity):
                        return dict(
                            await poll_activity(
                                request_id,
                                after_sequence=after_sequence,
                                limit=int(request.query.get("limit") or 200),
                            )
                            or {}
                        )
                    if activity_store is not None:
                        return dict(
                            activity_store.poll(
                                request_id,
                                after_sequence=after_sequence,
                                limit=int(request.query.get("limit") or 200),
                            )
                            or {}
                        )
                    return {}

                after_ephemeral = max(
                    0, int(request.query.get("after_ephemeral_sequence") or 0)
                )
                expected_epoch_raw = str(
                    request.query.get("ephemeral_epoch") or ""
                ).strip()
                expected_epoch = (
                    max(0, int(expected_epoch_raw))
                    if expected_epoch_raw
                    else None
                )
                activity = await _poll_activity(after_ephemeral)
                current_epoch = int(activity.get("ephemeral_epoch") or 0)
                epoch_reset = (
                    expected_epoch is not None
                    and current_epoch > 0
                    and expected_epoch != current_epoch
                )
                if epoch_reset and after_ephemeral:
                    activity = await _poll_activity(0)
                if activity.get("ok"):
                    ephemeral_feed = {
                        **project_ephemeral_feed(
                            session_id,
                            activity,
                            after_ephemeral_sequence=(0 if epoch_reset else after_ephemeral),
                            epoch_reset=epoch_reset,
                            request_id=request_id,
                            run_id=str(run["run_id"]),
                        ),
                        "ephemeral_available": True,
                    }
                elif current_epoch:
                    ephemeral_feed.update(
                        ephemeral_epoch=current_epoch,
                        ephemeral_reset=epoch_reset,
                    )
            worker_id = f"feed:{connector_id}:{endpoint_id}"
            accepted_event_ids = await self._frontend_read(
                "frontend.feed.deliveries",
                self._confirm_feed_deliveries,
                session_id=session_id,
                owner_id=owner,
                events=feed["durable_events"],
                connector_id=connector_id,
                endpoint_id=endpoint_id,
                worker_id=worker_id,
            )
            return web.json_response(
                {
                    "ok": True,
                    **feed,
                    **ephemeral_feed,
                    "connector_id": connector_id,
                    "endpoint_id": endpoint_id,
                    "accepted_event_ids": accepted_event_ids,
                }
            )
        except FrontendReadBusy as exc:
            return self._frontend_read_busy_response(exc)
        except Exception as exc:
            return self._v1_error(exc)

    def _confirm_feed_deliveries(
        self,
        *,
        session_id: str,
        owner_id: str,
        events: list,
        connector_id: str,
        endpoint_id: str,
        worker_id: str,
    ) -> list[str]:
        """Claim, receipt and complete every delivered event in one bounded call.

        Previously this ran 3 transactions per event directly on the event
        loop; a 200-event history meant 600 loop-blocking transactions.
        """

        accepted: list[str] = []
        for event in events:
            claims = self.session_store.claim_delivery_outbox(
                session_id=session_id,
                owner_id=owner_id,
                worker_id=worker_id,
                event_id=event["event_id"],
                connector_id=connector_id,
                endpoint_id=endpoint_id,
                limit=1,
                lease_seconds=30,
            )
            if not claims:
                continue
            claim = claims[0]
            self.session_store.record_frontend_delivery_receipt(
                session_id=session_id,
                owner_id=owner_id,
                receipt={
                    "type": "hashi.delivery-receipt",
                    "version": 1,
                    "event_id": event["event_id"],
                    "endpoint_id": endpoint_id,
                    "status": "accepted",
                    "proof": None,
                },
            )
            self.session_store.complete_delivery_outbox(
                outbox_id=claim["outbox_id"],
                lease_token=claim["lease_token"],
                status="completed",
            )
            accepted.append(event["event_id"])
        return accepted

    async def handle_v1_event_consumer_create(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            consumer = self.session_store.create_event_consumer(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                consumer_id=str(payload.get("consumer_id") or "") or None,
            )
            return web.json_response({"ok": True, "consumer": consumer}, status=201)
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_event_consumer_ack(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            if "sequence" not in payload:
                raise ValueError("sequence is required")
            sequence = int(payload["sequence"])
            matching_events = self.session_store.events(
                request.match_info["session_id"],
                owner_id=owner,
                after_sequence=max(0, sequence - 1),
                limit=1,
            )
            if (
                not matching_events
                or int(matching_events[0].get("sequence") or 0) != sequence
            ):
                raise ValueError("acknowledged event sequence is unavailable")
            normalize_compatibility_operation(
                "session_api.ack",
                {
                    "kind": "ack",
                    "event_id": matching_events[0]["event_id"],
                    "state": "received",
                },
            )
            consumer = self.session_store.acknowledge_event_consumer(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                consumer_id=request.match_info["consumer_id"],
                sequence=sequence,
            )
            return web.json_response({"ok": True, "consumer": consumer})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_session_fresh(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            normalize_compatibility_operation(
                "session_api.control",
                {"kind": "control", "action": "fresh"},
            )
            self.session_store.get_session(
                request.match_info["session_id"], owner_id=owner
            )
            session = self.session_store.start_fresh_generation(
                request.match_info["session_id"], reason="session_api"
            )
            return web.json_response({"ok": True, "session": session})
        except Exception as exc:
            return self._v1_error(exc)

    def _v1_stage_attachment(
        self, *, session_id: str, owner_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Apply the same Session retention policy to upload and Workzone media."""

        media_type = str(payload.get("media_type") or "application/octet-stream")
        session = self.session_store.get_session(
            session_id, owner_id=owner_id, include_deleted=False
        )
        default_retention: int | str = getattr(
            self.global_config, "native_audio_retention_seconds", 3600
        )
        runtime = self._runtime_map().get(session["agent_id"])
        manager = getattr(runtime, "voice_manager", None)
        policy_resolver = getattr(manager, "native_policy_for_terminal", None)
        policy = (
            policy_resolver(str(session.get("surface") or "session-api"))
            if callable(policy_resolver)
            else getattr(manager, "native_policy", None)
        )
        if isinstance(policy, Mapping):
            default_retention = policy.get("retention_seconds", default_retention)
        requested_retention = payload.get("retention_seconds", default_retention)
        retention_indefinite = bool(
            payload.get("retention_indefinite", False)
        ) or str(requested_retention).strip().casefold() in {
            "indefinite",
            "forever",
        }
        retention_seconds = (
            3600 if retention_indefinite
            else max(60, int(requested_retention or 3600))
        )
        return self.session_store.stage_attachment(
            session_id=session_id,
            owner_id=owner_id,
            filename=str(payload.get("filename") or "attachment"),
            media_type=media_type,
            size_bytes=int(payload.get("size_bytes") or 0),
            sha256=str(payload.get("sha256") or ""),
            semantic_role=str(payload.get("semantic_role") or ""),
            duration_ms=payload.get("duration_ms"),
            retention_seconds=retention_seconds,
            retention_indefinite=retention_indefinite,
            idempotency_key=str(payload.get("idempotency_key") or "") or None,
        )

    async def handle_v1_attachment_stage(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            media_type = str(payload.get("media_type") or "").strip().casefold()
            semantic_role = (
                str(payload.get("semantic_role") or "").strip().casefold()
            )
            voice_message = media_type.startswith("audio/") and (
                semantic_role == "voice_message"
            )
            if not voice_message:
                session = self.session_store.get_session(
                    request.match_info["session_id"],
                    owner_id=owner,
                    include_deleted=False,
                )
                runtime = self._runtime_map().get(session["agent_id"])
                if runtime is not None:
                    from orchestrator import runtime_transfer

                    redirect = (
                        runtime_transfer.authoritative_transfer_redirect_snapshot(
                            runtime
                        )
                    )
                    if redirect is not None:
                        transfer_response = self._transfer_redirect_response(
                            runtime,
                            source="session-api",
                            session_metadata={
                                "session_id": session["session_id"],
                                "owner_id": owner,
                                "session_surface": str(
                                    session.get("surface") or "session-api"
                                ),
                                "session_channel_key": str(
                                    request.headers.get("X-Client-Id") or "default"
                                ),
                            },
                            idempotency_key=(
                                str(payload.get("idempotency_key") or "").strip()
                                or None
                            ),
                            request_fingerprint={
                                "kind": "attachment-stage",
                                "payload_sha256": hashlib.sha256(
                                    json.dumps(
                                        payload,
                                        ensure_ascii=True,
                                        sort_keys=True,
                                        separators=(",", ":"),
                                    ).encode("utf-8")
                                ).hexdigest(),
                            },
                            redirect=redirect,
                        )
                        if transfer_response is not None:
                            return transfer_response
            attachment = self._v1_stage_attachment(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                payload=payload,
            )
            return web.json_response({"ok": True, "attachment": attachment}, status=201)
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_workzone_attachment_stage(self, request):
        """Resolve a target Agent Workzone reference into one managed Session asset."""

        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            if not isinstance(payload, Mapping):
                raise ValueError("workzone attachment payload must be an object")
            reference = str(payload.get("reference") or "")
            if len(reference.encode("utf-8")) > 4096 or "\x00" in reference:
                raise ValueError("invalid Workzone attachment reference")
            session_id = request.match_info["session_id"]
            session = self.session_store.get_session(
                session_id, owner_id=owner, include_deleted=False
            )
            runtime = self._runtime_map().get(session["agent_id"])
            if runtime is None:
                raise SessionNotFound("agent not found")
            content, filename, media_type = self._resolve_workzone_attachment(
                runtime, reference
            )
            attachment = self._v1_stage_attachment(
                session_id=session_id,
                owner_id=owner,
                payload={
                    "filename": filename,
                    "media_type": media_type,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                },
            )
            attachment_id = str(attachment["attachment_id"])
            self.session_store.upload_attachment_bytes(
                session_id=session_id, owner_id=owner,
                attachment_id=attachment_id, payload=content,
            )
            committed = self.session_store.commit_attachment(
                session_id=session_id, owner_id=owner,
                attachment_id=attachment_id,
            )
            return web.json_response({"ok": True, "attachment": committed}, status=201)
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_attachment_discard(self, request):
        """Discard a known failed batch only before any asset is bound."""
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            session_id = request.match_info["session_id"]
            self.session_store.get_session(session_id, owner_id=owner, include_deleted=False)
            payload = await request.json()
            ids = payload.get("attachment_ids") if isinstance(payload, Mapping) else None
            if (not isinstance(ids, list) or not ids or len(ids) > MAX_SESSION_ATTACHMENTS_PER_MESSAGE
                    or any(not isinstance(value, str) or not value.strip() for value in ids)):
                raise ValueError("attachment_ids must be a bounded, nonempty list of attachment identities")
            discarded = await asyncio.to_thread(
                self.session_store.discard_unbound_attachments,
                session_id=session_id, owner_id=owner, attachment_ids=ids,
            )
            return web.json_response({"ok": True, "attachment_ids": discarded})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_attachment_commit(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            attachment = self.session_store.commit_attachment(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                attachment_id=request.match_info["attachment_id"],
            )
            return web.json_response({"ok": True, "attachment": attachment})
        except Exception as exc:
            return self._v1_error(exc)

    async def _v1_attachment_upload_payload(self, request) -> bytes:
        content_type = str(getattr(request, "headers", {}).get("Content-Type") or "")
        if content_type.casefold().startswith("multipart/"):
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if str(getattr(part, "name", "") or "") in {
                    "audio",
                    "content",
                    "file",
                }:
                    return bytes(await part.read(decode=False))
            raise ValueError("multipart upload requires a file or content field")
        read = getattr(request, "read", None)
        if not callable(read):
            raise ValueError("request body is unavailable")
        return bytes(await read())

    async def handle_v1_attachment_upload(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            attachment = self.session_store.upload_attachment_bytes(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                attachment_id=request.match_info["attachment_id"],
                payload=await self._v1_attachment_upload_payload(request),
            )
            return web.json_response({"ok": True, "attachment": attachment})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_attachment_get(self, request):
        """Return owner-scoped managed bytes for one committed attachment."""

        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            metadata, payload = self.session_store.attachment_bytes(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                attachment_id=request.match_info["attachment_id"],
            )
            filename = str(metadata.get("filename") or "attachment").strip()
            from urllib.parse import quote

            try:
                filename.encode("ascii")
                escaped = filename.replace('"', '\\"')
                disposition = f'attachment; filename="{escaped}"'
            except UnicodeEncodeError:
                disposition = (
                    "attachment; filename*=UTF-8''" + quote(filename)
                )
            return web.Response(
                body=payload,
                content_type=str(
                    metadata.get("media_type")
                    or metadata.get("mime_type")
                    or "application/octet-stream"
                ),
                headers={
                    "Cache-Control": "private, no-store",
                    "Content-Disposition": disposition,
                    "X-Content-SHA256": str(metadata.get("sha256") or ""),
                    "X-Attachment-Id": str(metadata.get("attachment_id") or ""),
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_audio_asset_get(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        if not self._native_audio_chat_v1_ready():
            return self._v1_error(
                SessionConflict("native audio asset retrieval is not enabled"),
                status=503,
            )
        try:
            metadata, payload = self.session_store.audio_asset_bytes(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                asset_id=request.match_info["asset_id"],
            )
            return web.Response(
                body=payload,
                content_type=metadata["mime_type"],
                headers={
                    "Cache-Control": "private, no-store",
                    "X-Content-SHA256": metadata["sha256"],
                    "X-Audio-Asset-Id": metadata["asset_id"],
                },
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_audio_asset_archive(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        if not self._native_audio_chat_v1_ready():
            return self._v1_error(
                SessionConflict("native audio archive is not enabled"), status=503
            )
        try:
            asset = self.session_store.archive_audio_asset(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                asset_id=request.match_info["asset_id"],
            )
            return web.json_response({"ok": True, "asset": asset})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_voice_transcript_decide(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        if not self._native_audio_chat_v1_ready():
            return self._v1_error(
                SessionConflict("native voice transcript control is not enabled"),
                status=503,
            )
        try:
            payload = await request.json()
            decision = str(payload.get("decision") or "").strip().casefold()
            if decision not in {"confirm", "discard", "keep"}:
                raise ValueError("decision must be confirm, discard or keep")
            context_generation = payload.get("session_context_generation")
            if not isinstance(context_generation, int) or isinstance(
                context_generation, bool
            ) or context_generation < 1:
                raise ValueError("session_context_generation must be a positive integer")
            normalize_compatibility_operation(
                "session_api.action",
                {
                    "kind": "action",
                    "action_id": (
                        f"{request.match_info['transcript_id']}.{decision}"
                    ),
                    "revision": context_generation,
                },
            )
            transcript = self.session_store.decide_voice_transcript_by_id(
                session_id=request.match_info["session_id"],
                owner_id=owner,
                transcript_id=request.match_info["transcript_id"],
                confirmed=decision == "confirm",
                expected_context_generation=context_generation,
                keep_draft=decision == "keep",
            )
            session = self.session_store.get_session(
                request.match_info["session_id"],
                owner_id=owner,
                include_deleted=False,
            )
            runtime = self._runtime_map().get(session["agent_id"])
            remote_decider = getattr(runtime, "decide_native_voice_transcript", None)
            if getattr(runtime, "is_function_worker_proxy", False) and callable(
                remote_decider
            ):
                await remote_decider(
                    request_id=str(transcript.get("request_id") or ""),
                    transcript_id=str(transcript["transcript_id"]),
                    decision=decision,
                )
                return web.json_response(
                    {
                        "ok": True,
                        "state": (
                            "confirmed" if decision == "confirm"
                            else "draft" if decision == "keep" else "discarded"
                        ),
                        "accepted": decision == "confirm",
                        "request_id": str(transcript.get("request_id") or ""),
                        "run_id": str(transcript.get("run_id") or ""),
                        "session_id": str(session["session_id"]),
                        "context_generation": int(session["context_generation"]),
                        "transcript": {
                            "transcript_id": transcript["transcript_id"],
                            "safe_voice_state": transcript["safe_voice_state"],
                        },
                    }
                )
            registry = getattr(runtime, "_native_voice_transcripts", None)
            state = (
                registry.get(str(transcript.get("request_id") or ""))
                if isinstance(registry, dict)
                else None
            )
            if isinstance(state, dict):
                decisions = state.get("transcript_decisions")
                if isinstance(decisions, dict):
                    decisions[str(transcript["transcript_id"])] = (
                        "released" if decision == "confirm"
                        else "draft" if decision == "keep" else "discarded"
                    )
                if decision == "discard":
                    state["status"] = "discarded"
                elif isinstance(decisions, dict) and decisions and all(
                    value in {"released", "draft"} for value in decisions.values()
                ):
                    state["status"] = (
                        "draft" if "draft" in decisions.values() else "released"
                    )
                release = state.get("release_event")
                if (
                    isinstance(release, asyncio.Event)
                    and state.get("status") in {"released", "discarded", "draft", "unavailable"}
                ):
                    release.set()
            return web.json_response(
                {
                    "ok": True,
                    "state": (
                            "confirmed" if decision == "confirm"
                            else "draft" if decision == "keep" else "discarded"
                        ),
                    "accepted": decision == "confirm",
                    "request_id": str(transcript.get("request_id") or ""),
                    "run_id": str(transcript.get("run_id") or ""),
                    "session_id": str(session["session_id"]),
                    "context_generation": int(session["context_generation"]),
                    "transcript": {
                        "transcript_id": transcript["transcript_id"],
                        "safe_voice_state": transcript["safe_voice_state"],
                    },
                }
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_approval_decide(self, request):
        owner = self._strict_authenticated_owner(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
            decision = str(payload.get("decision") or "").strip().casefold()
            if decision not in {"approved", "denied"}:
                raise ValueError("decision must be approved or denied")
            normalize_compatibility_operation(
                "session_api.action",
                {
                    "kind": "action",
                    "action_id": (
                        f"{request.match_info['approval_id']}.{decision}"
                    ),
                    "revision": 1,
                },
            )
            approval = self.session_store.decide_approval(
                approval_id=request.match_info["approval_id"],
                owner_id=owner,
                decision=decision,
            )
            return web.json_response({"ok": True, "approval": approval})
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_promotion_get(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            agent_id = str(request.match_info["agent_id"]).lower()
            if agent_id not in self._runtime_map():
                raise SessionNotFound("agent not found")
            return web.json_response(
                {
                    "ok": True,
                    "promotion": self.session_store.promotion_status(agent_id=agent_id),
                }
            )
        except Exception as exc:
            return self._v1_error(exc)

    async def handle_v1_promotion_post(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            from orchestrator import runtime_session

            payload = await request.json()
            agent_id = str(request.match_info["agent_id"]).lower()
            runtime = self._runtime_map().get(agent_id)
            if runtime is None:
                raise SessionNotFound("agent not found")
            action = str(payload.get("action") or "status").strip().lower()
            if action in {"now", "all_now"}:
                session_ids = None
                if action == "now":
                    session_id = str(payload.get("session_id") or "").strip()
                    if not session_id:
                        raise ValueError("session_id is required for action=now")
                    self.session_store.get_session(session_id, owner_id=owner)
                    session_ids = [session_id]
                result = runtime_session.promote_sessions(
                    runtime, session_ids=session_ids, trigger="session_api"
                )
                return web.json_response({"ok": True, "result": result})
            if action == "configure":
                schedule = self.session_store.set_promotion_schedule(
                    agent_id=agent_id,
                    enabled=payload.get("enabled"),
                    local_time=payload.get("local_time"),
                    timezone_name=payload.get("timezone"),
                )
                return web.json_response({"ok": True, "schedule": schedule})
            raise ValueError("action must be now, all_now, or configure")
        except Exception as exc:
            return self._v1_error(exc)

    def _classify_upload(
        self, filename: str, declared_media_type: str = "", content_type: str = ""
    ) -> str:
        if declared_media_type:
            return declared_media_type.lower()

        mime = content_type or mimetypes.guess_type(filename)[0] or ""
        suffix = Path(filename).suffix.lower()
        if mime.startswith("image/"):
            if suffix == ".webp":
                return "sticker"
            return "photo"
        if mime.startswith("audio/"):
            if suffix == ".ogg":
                return "voice"
            return "audio"
        if mime.startswith("video/"):
            return "video"
        return "document"

    def _save_upload(
        self,
        runtime,
        *,
        filename: str,
        payload: bytes,
    ) -> tuple[Path, str]:
        filename = filename or f"upload_{uuid4().hex}"
        safe_name = f"{uuid4().hex}_{Path(filename).name}"
        local_path = runtime.media_dir / safe_name
        local_path.write_bytes(payload)
        return local_path, filename

    def _decode_tui_attachment(self, attachment: Mapping[str, Any]) -> tuple[bytes, str, str]:
        filename = Path(str(attachment.get("filename") or "")).name
        if not filename or filename != str(attachment.get("filename") or ""):
            raise ValueError("invalid attachment filename")
        try:
            payload = base64.b64decode(
                str(attachment.get("content_b64") or ""), validate=True
            )
        except (ValueError, binascii.Error):
            raise ValueError("invalid attachment encoding") from None
        if not payload or len(payload) > 25 * 1024 * 1024:
            raise ValueError("attachment must contain at most 25 MiB")
        declared_size = attachment.get("size_bytes")
        if declared_size is not None and int(declared_size) != len(payload):
            raise ValueError("attachment size mismatch")
        digest = hashlib.sha256(payload).hexdigest()
        declared_digest = str(attachment.get("sha256") or "")
        if declared_digest and declared_digest != digest:
            raise ValueError("attachment digest mismatch")
        media_type = str(attachment.get("media_type") or "application/octet-stream")
        return payload, filename, media_type

    def _resolve_workzone_attachment(self, runtime: Any, reference: str) -> tuple[bytes, str, str]:
        from orchestrator.workzone import active_workzone_slots, normalize_workzone_state

        raw_reference = str(reference or "").strip()
        relative = Path(raw_reference)
        if (
            not raw_reference
            or relative.is_absolute()
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise ValueError("Workzone attachment must be a relative file reference")
        state = getattr(runtime, "_workzone_state", None)
        if state is None:
            state = dict(getattr(runtime, "metadata", {}) or {}).get("workzone_state")
        slots = active_workzone_slots(normalize_workzone_state(state), available_only=True)
        if not slots:
            raise ValueError("no enabled Workzone is available for this Agent")
        for slot in slots:
            root = Path(str(slot.get("path") or "")).resolve()
            candidate = (root / relative).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                try:
                    if candidate.stat().st_size > 25 * 1024 * 1024:
                        raise ValueError("Workzone attachment exceeds the 25 MiB limit")
                    payload = candidate.read_bytes()
                except OSError:
                    raise ValueError("Workzone attachment could not be read") from None
                return (
                    payload,
                    candidate.name,
                    mimetypes.guess_type(candidate.name)[0] or "application/octet-stream",
                )
        raise ValueError("Workzone attachment was not found in an enabled Workzone")

    async def handle_tui_voice(self, request):
        """Read or change the selected Agent's shared semantic voice profile."""

        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "code": "invalid_json", "error": "invalid JSON body"},
                status=400,
            )
        runtime = self._runtime_map().get(str(payload.get("agent") or ""))
        if runtime is None:
            return web.json_response(
                {"ok": False, "code": "agent_not_found", "error": "agent not found"},
                status=404,
            )
        profile = str(payload.get("profile") or "").strip().casefold()
        method_name = "set_tui_voice_profile" if profile else "tui_voice_state"
        method = getattr(runtime, method_name, None)
        if not callable(method):
            return web.json_response(
                {"ok": False, "code": "voice_unavailable", "error": "voice controls are unavailable"},
                status=503,
            )
        try:
            result = method(profile) if profile else method()
            if inspect.isawaitable(result):
                result = await result
        except ValueError as exc:
            return web.json_response(
                {"ok": False, "code": "invalid_voice_profile", "error": str(exc)},
                status=400,
            )
        except RuntimeError as exc:
            return web.json_response(
                {"ok": False, "code": "voice_update_failed", "error": str(exc)},
                status=503,
            )
        state = dict(result or {})
        return web.json_response({"ok": True, **state})

    async def handle_tui_speech(self, request):
        """Generate Workbench audio plus any enabled owner-mirror presentation."""
        from orchestrator.speech_tasks import SpeechTaskError

        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "code": "invalid_json", "error": "invalid JSON body"},
                status=400,
            )
        runtime = self._runtime_map().get(str(payload.get("agent") or ""))
        if runtime is None:
            return web.json_response(
                {"ok": False, "code": "agent_not_found", "error": "agent not found"},
                status=404,
            )
        text = str(payload.get("text") or "").strip()
        request_id = str(payload.get("request_id") or "").strip()
        source_language = str(payload.get("source_language") or "").strip()
        operation = payload.get("operation", "generate")
        performance_context = payload.get("performance_context")
        retry_of = payload.get("retry_of")
        if retry_of is not None and (not isinstance(retry_of, str) or not retry_of or len(retry_of) > 160):
            return web.json_response({"ok": False, "code": "invalid_speech_request"}, status=400)
        if (operation not in {"generate", "prepare", "start_generate", "start_prepare", "status", "cancel"}
                or (performance_context is not None and not isinstance(performance_context, dict))):
            return web.json_response({"ok": False, "code": "invalid_speech_request"}, status=400)
        if (
            (not text and operation not in {"status", "cancel"})
            or (operation not in {"prepare", "start_prepare"} and len(text) > 20_000)
            or not request_id
            or len(request_id) > 160
            or (
                source_language
                and not re.fullmatch(r"[A-Za-z0-9_-]{1,35}", source_language)
            )
        ):
            return web.json_response(
                {"ok": False, "code": "invalid_speech_request", "error": "valid text and request_id are required"},
                status=400,
            )
        method = getattr(runtime, "synthesize_tui_speech", None)
        if not callable(method):
            return web.json_response(
                {"ok": False, "code": "tts_unavailable", "error": "TTS is unavailable for this Agent"},
                status=503,
            )
        try:
            kwargs = {}
            if operation != "generate":
                kwargs["operation"] = operation
            if performance_context is not None:
                kwargs["performance_context"] = performance_context
            if retry_of is not None:
                kwargs["retry_of"] = retry_of
            result = method(text, request_id, source_language or None, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except SpeechTaskError as exc:
            return web.json_response({"ok": False, "code": exc.code, "error": str(exc)},
                                     status=404 if exc.code == "speech_task_not_found" else 409)
        except ValueError as exc:
            if str(exc) == "speech_split_required":
                return web.json_response({"ok": False, "code": "speech_split_required"}, status=422)
            return web.json_response({"ok": False, "code": "invalid_speech_request"}, status=400)
        except VoiceSynthesisError as exc:
            logging.getLogger("BridgeU.Workbench").warning(
                "TUI speech generation failed: agent=%s code=%s reason=%s",
                getattr(runtime, "name", "unknown"),
                exc.code,
                safe_voice_error_detail(exc),
            )
            return web.json_response(
                {
                    "ok": False,
                    "code": exc.code,
                    "error": safe_voice_error_detail(exc),
                    "provider_failures": [
                        failure.as_dict() for failure in exc.failures
                    ],
                },
                status=503,
            )
        except Exception as exc:
            detail = safe_voice_error_detail(exc)
            logging.getLogger("BridgeU.Workbench").warning(
                "TUI speech generation failed: agent=%s error_type=%s reason=%s",
                getattr(runtime, "name", "unknown"),
                type(exc).__name__,
                detail,
            )
            return web.json_response(
                {"ok": False, "code": "tts_generation_failed", "error": detail},
                status=503,
            )
        response = dict(result or {})
        if response.get("task_error"):
            code = response["task_error"]
            return web.json_response({"ok": False, "code": code, "error": code,
                                      "accepted": response.get("accepted"),
                                      "retryable": response.get("retryable", False)},
                                     status=404 if code == "speech_task_not_found" else 422 if code == "speech_split_required" else 429 if code == "speech_queue_full" else 409)
        if len(str(response.get("content_b64") or "")) > 4_200_000:
            return web.json_response(
                {"ok": False, "code": "speech_asset_too_large", "error": "generated speech is too large"},
                status=502,
            )
        return web.json_response({"ok": True, **response})

    @staticmethod
    def _path_has_symlink_component(path: Path) -> bool:
        current = path.expanduser().absolute()
        while True:
            if current.is_symlink():
                return True
            parent = current.parent
            if parent == current:
                return False
            current = parent

    def _stage_hchat_remote_attachments(
        self,
        *,
        runtime: Any,
        text: str,
        session_metadata: dict[str, Any],
        idempotency_key: str,
        attachments: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[str], dict[str, Any], str]:
        manifest = canonical_hchat_attachment_manifest(attachments)
        instance_id = str(
            getattr(self.global_config, "instance_id", "HASHI") or "HASHI"
        ).strip().casefold()
        remote_root = (
            self.config_path.parent
            / "state"
            / "remote_attachments"
            / instance_id
            / "messages"
        ).resolve(strict=True)
        resolved_sources: list[Path] = []
        for item in manifest:
            source_path = Path(str(item["stored_path"]))
            if self._path_has_symlink_component(source_path):
                raise ValueError("HChat attachment path contains a symlink")
            try:
                resolved = source_path.resolve(strict=True)
                observed_size = resolved.stat().st_size
            except OSError as exc:
                raise ValueError("HChat attachment is unavailable") from exc
            if not resolved.is_relative_to(remote_root) or not resolved.is_file():
                raise ValueError("HChat attachment is outside the verified inbox")
            if observed_size != int(item["size_bytes"]):
                raise ValueError("HChat attachment size changed after receipt")
            resolved_sources.append(resolved)

        owner_id = SessionStore.owner_id_for(
            self.global_config,
            str(session_metadata.get("owner_id") or "") or None,
        )
        surface = str(session_metadata.get("session_surface") or "remote")
        channel_key = str(session_metadata.get("session_channel_key") or "default")
        session = self.session_store.resolve_session(
            owner_id=owner_id,
            agent_id=str(runtime.name),
            surface=surface,
            channel_key=channel_key,
            explicit_session_id=(
                str(session_metadata.get("session_id") or "").strip() or None
            ),
        )
        session_metadata.update(
            {
                "session_id": session["session_id"],
                "owner_id": owner_id,
                "session_surface": surface,
                "session_channel_key": channel_key,
                "session_message_text": text,
            }
        )

        attachment_ids: list[str] = []
        parts: list[dict[str, Any]] = [
            {"type": "text", "item_index": 1, "text": text}
        ]
        session_blocks: list[dict[str, Any]] = (
            [{"type": "text", "text": text}] if text else []
        )
        try:
            for item_index, (item, source_path) in enumerate(
                zip(manifest, resolved_sources, strict=True), start=2
            ):
                stage_key = hashlib.sha256(
                    (
                        "hchat-ingress\x00"
                        + idempotency_key
                        + "\x00"
                        + str(item["attachment_id"])
                    ).encode("utf-8")
                ).hexdigest()
                staged = self.session_store.stage_attachment(
                    session_id=session["session_id"],
                    owner_id=owner_id,
                    filename=str(item["filename"]),
                    media_type="application/octet-stream",
                    size_bytes=int(item["size_bytes"]),
                    sha256=str(item["sha256"]),
                    retention_seconds=24 * 60 * 60,
                    idempotency_key=f"hchat-ingress:{stage_key}",
                    attachment_policy="hchat",
                )
                attachment_id = str(staged["attachment_id"])
                attachment_ids.append(attachment_id)
                self.session_store.upload_attachment_file(
                    session_id=session["session_id"],
                    owner_id=owner_id,
                    attachment_id=attachment_id,
                    source_path=source_path,
                )
                self.session_store.commit_attachment(
                    session_id=session["session_id"],
                    owner_id=owner_id,
                    attachment_id=attachment_id,
                )
                part = self.session_store.attachment_canonical_part(
                    session_id=session["session_id"],
                    owner_id=owner_id,
                    attachment_id=attachment_id,
                    item_index=item_index,
                    caption=str(item.get("caption") or ""),
                )
                modality = modality_for_attachment(
                    "",
                    mime_type=str(item["mime_type"]),
                    filename=str(item["filename"]),
                )
                part.update(
                    {
                        "modality": modality,
                        "kind": modality,
                        "mime_type": str(item["mime_type"]),
                    }
                )
                if modality == "audio":
                    part["semantic_role"] = "audio_attachment"
                else:
                    part.pop("semantic_role", None)
                    part.pop("duration_ms", None)
                parts.append(part)
                session_block = {
                    "type": "audio" if modality == "audio" else "attachment",
                    "attachment_id": attachment_id,
                }
                if item.get("caption"):
                    session_block["caption"] = str(item["caption"])
                if modality == "audio":
                    session_block["semantic_role"] = "audio_attachment"
                session_blocks.append(session_block)
            session_metadata["session_message_content"] = session_blocks
            return (
                canonical_request_content(parts),
                attachment_ids,
                session,
                owner_id,
            )
        except Exception:
            try:
                self.session_store.discard_unbound_attachments(
                    session_id=session["session_id"],
                    owner_id=owner_id,
                    attachment_ids=attachment_ids,
                )
            except Exception:
                logger.warning(
                    "Failed to clean an unbound HChat attachment intake batch",
                    exc_info=True,
                )
            raise

    def _transfer_redirect_response(
        self,
        runtime: Any,
        *,
        source: str,
        session_metadata: Mapping[str, Any],
        request_fingerprint: Mapping[str, Any],
        idempotency_key: str | None,
        redirect: Mapping[str, Any] | None = None,
    ) -> web.Response | None:
        """Persist one canonical post-transfer rejection and return HTTP 409."""

        from orchestrator import runtime_session, runtime_transfer
        from orchestrator.frontend_command_admission import (
            reserve_frontend_command_in_store,
        )
        from orchestrator.frontend_connector_registry import (
            canonical_connector_id,
            endpoint_id_for,
            require_connector_operation,
        )
        from orchestrator.frontend_contracts import normalize_admission_receipt

        snapshot = dict(redirect or {}) or runtime_transfer.transfer_redirect_snapshot(
            runtime
        )
        if not snapshot:
            return None
        outcome_unknown = str(snapshot.get("status") or "") == "unknown"
        rejection_reason = (
            "session_transfer_outcome_unknown"
            if outcome_unknown
            else "session_transferred"
        )
        adapter = SimpleNamespace(
            name=str(runtime.name),
            global_config=self.global_config,
            session_store=self.session_store,
        )
        metadata = dict(session_metadata)
        channel_key = str(metadata.get("session_channel_key") or "default")
        session, owner, surface, channel_key = runtime_session.resolve_request_session(
            adapter,
            source=source,
            chat_id=channel_key,
            metadata=metadata,
        )
        connector_id = canonical_connector_id(
            source,
            ingress_transport=source,
            surface=surface,
        )
        require_connector_operation(connector_id, "ingress", "command")
        endpoint_id = endpoint_id_for(
            connector_id,
            ingress_transport=surface,
            channel_key=channel_key,
        )
        identity_payload = {
            "idempotency_key": str(idempotency_key or ""),
            "request": dict(request_fingerprint),
            "session_id": str(session["session_id"]),
            "context_generation": int(session["context_generation"]),
            "transfer": snapshot,
        }
        identity_json = json.dumps(
            identity_payload,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
        request_digest = hashlib.sha256(identity_json.encode("utf-8")).hexdigest()
        request_identity = (
            {
                "session_id": str(session["session_id"]),
                "idempotency_key": str(idempotency_key),
            }
            if idempotency_key
            else identity_payload
        )
        request_identity_digest = hashlib.sha256(
            json.dumps(
                request_identity,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        request_id = f"transfer_redirect_{request_identity_digest[:32]}"
        actor_digest = "sha256:" + hashlib.sha256(owner.encode("utf-8")).hexdigest()
        invocation = {
            "type": "hashi.frontend-command",
            "version": 2,
            "invocation_id": f"transferctl_{request_identity_digest[:32]}",
            "request_id": request_id,
            "connector_id": connector_id,
            "endpoint_id": endpoint_id,
            "session_id": str(session["session_id"]),
            "context_generation": int(session["context_generation"]),
            "command": (
                "transfer-outcome-unknown"
                if outcome_unknown
                else "transfer-redirect"
            ),
            "issued_action_id": None,
            "revision": None,
            "arguments": [
                str(snapshot["transfer_id"]),
                str(snapshot["target_agent"]),
                str(snapshot["target_instance"]),
            ],
            "actor_digest": actor_digest,
            "idempotency_digest": f"sha256:{request_digest}",
            "authorization": {
                "decision": "allowed",
                "scope": (
                    "session-transfer-outcome-unknown"
                    if outcome_unknown
                    else "session-transfer-redirect"
                ),
            },
        }
        try:
            reservation = reserve_frontend_command_in_store(
                self.session_store,
                session_id=str(session["session_id"]),
                owner_id=owner,
                client_id=f"{connector_id}_transfer:{endpoint_id}",
                request_id=request_id,
                context_generation=int(session["context_generation"]),
                payload=identity_payload,
                invocation=invocation,
            )
        except IdempotencyConflict:
            conflict = normalize_admission_receipt(
                {
                    "type": "hashi.admission-receipt",
                    "version": 1,
                    "status": "conflict",
                    "session_id": str(session["session_id"]),
                    "run_id": None,
                    "request_id": request_id,
                    "idempotency_digest": f"sha256:{request_digest}",
                    "replayed": False,
                    "reason": "idempotency_conflict",
                }
            )
            return web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "idempotency key is already bound to another request",
                    "error_code": "idempotency_conflict",
                    "admission": conflict,
                },
                status=409,
            )
        redirect_text = runtime_transfer.transfer_redirect_text_from_snapshot(snapshot)
        result = {
            "ok": False,
            "accepted": False,
            "state": "rejected",
            "error": redirect_text,
            "error_code": rejection_reason,
            "transfer_id": str(snapshot["transfer_id"]),
            "target_agent": str(snapshot["target_agent"]),
            "target_instance": str(snapshot["target_instance"]),
        }
        if not outcome_unknown:
            result["redirect"] = {
                "transfer_id": str(snapshot["transfer_id"]),
                "target_agent": str(snapshot["target_agent"]),
                "target_instance": str(snapshot["target_instance"]),
            }
        replayed = reservation.state == "completed"
        command_event_id = reservation.event_id
        if reservation.state == "reserved":
            completed = reservation.complete(result)
            command_event_id = str(completed.get("event_id") or "") or None
        elif reservation.state == "completed" and reservation.response is not None:
            result = dict(reservation.response)
        elif reservation.state == "pending":
            result.update(
                accepted=None,
                state="pending",
                error="Transfer redirect result is already being recorded.",
            )

        from orchestrator.frontend_delivery import freeze_run_delivery_route
        from orchestrator.frontend_projection import (
            build_frontend_presentation_context,
        )

        message_context = build_frontend_presentation_context(
            text=redirect_text,
            content_format="plain-text",
            presentation_channel="status",
            message_context={
                "transfer_id": str(snapshot["transfer_id"]),
                "target_agent": str(snapshot["target_agent"]),
                "target_instance": str(snapshot["target_instance"]),
            },
        )
        delivery_route = freeze_run_delivery_route(
            message_source_id=connector_id,
            session_surface=surface,
            session_channel_key=channel_key,
            chat_id=channel_key,
            telegram_requested=False,
        )
        publication = self.session_store.append_presentation_message(
            session_id=str(session["session_id"]),
            owner_id=owner,
            agent_id=str(runtime.name),
            role="assistant",
            text=redirect_text,
            source="workbench.transfer-redirect",
            idempotency_key=(
                f"{surface}:{channel_key}:publication:{request_id}"
            ),
            content_format="plain-text",
            presentation_channel="status",
            history_eligible=False,
            message_context=message_context,
            outbox=True,
            delivery_route=delivery_route,
        )
        admission = normalize_admission_receipt(
            {
                "type": "hashi.admission-receipt",
                "version": 1,
                "status": "rejected",
                "session_id": str(session["session_id"]),
                "run_id": None,
                "request_id": request_id,
                "idempotency_digest": f"sha256:{request_digest}",
                "replayed": replayed,
                "reason": rejection_reason,
            }
        )
        result.update(
            admission=admission,
            session_id=str(session["session_id"]),
            request_id=request_id,
            canonical_result={
                "event_id": command_event_id,
                "message_id": str(publication["message_id"]),
                "message_event_id": str(publication["delivery_event_id"]),
            },
        )
        return web.json_response(result, status=409)

    @staticmethod
    def _is_direct_loopback_request(request) -> bool:
        if not is_request_loopback(request):
            return False
        headers = getattr(request, "headers", None) or {}
        return not any(
            name in headers
            for name in ("Forwarded", "X-Forwarded-For", "X-Real-IP")
        )

    def _agentpresence_ingress_rejection(
        self,
        request,
        *,
        source: Any,
        surface: Any,
        instance_id: Any,
    ):
        """Scope local AP ingress strictly to direct loopback and exact instance."""
        source_norm = str(source or "").strip().casefold()
        surface_norm = str(surface or "").strip().casefold()
        claims_agentpresence = "agentpresence" in {source_norm, surface_norm}
        if not claims_agentpresence:
            return None
        if not self._is_direct_loopback_request(request):
            return web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "Agent Presence is restricted to direct localhost requests",
                    "error_code": "agentpresence_local_control_required",
                },
                status=403,
            )
        if source_norm != "agentpresence" or surface_norm != "agentpresence":
            return web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "Agent Presence source and surface must match",
                    "error_code": "agentpresence_source_mismatch",
                },
                status=400,
            )
        expected_instance = str(
            getattr(self.global_config, "instance_id", "") or ""
        ).strip().upper()
        requested_instance = str(instance_id or "").strip().upper()
        if not expected_instance or requested_instance != expected_instance:
            return web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "Agent Presence instance binding does not match",
                    "error_code": "agentpresence_instance_mismatch",
                },
                status=409,
            )
        return None

    def _agentpresence_runtime(self, runtime_map):
        """Resolve AP ingress through HASHI-owned instance configuration."""
        from orchestrator.agent_presence_settings import get_default_agent

        bridge_home = getattr(self.global_config, "bridge_home", None)
        try:
            agent_name = get_default_agent(bridge_home) if bridge_home else ""
        except (OSError, TypeError, ValueError):
            return None, None, web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "Agent Presence Agent settings are unavailable",
                    "error_code": "agentpresence_agent_config_unavailable",
                },
                status=503,
            )
        if not agent_name:
            return None, None, web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "No default Agent is configured for Agent Presence",
                    "error_code": "agentpresence_agent_unconfigured",
                },
                status=409,
            )
        runtime = next(
            (
                candidate
                for name, candidate in runtime_map.items()
                if str(name).casefold() == agent_name.casefold()
            ),
            None,
        )
        if runtime is None:
            return agent_name, None, web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "The default Agent for Agent Presence is unavailable",
                    "error_code": "agentpresence_agent_unavailable",
                },
                status=409,
            )
        return str(getattr(runtime, "name", None) or agent_name), runtime, None

    def _agentpresence_current_session_metadata(self, request, runtime):
        """Freeze HASHI's current Conversation without accepting an AP route."""
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return None, web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "Agent Presence Session owner is unavailable",
                    "error_code": "agentpresence_session_unavailable",
                },
                status=503,
            )
        try:
            session = self.session_store.resolve_primary_session(
                owner_id=owner_id,
                agent_id=str(getattr(runtime, "name", "") or ""),
                establish=True,
            )
        except (OSError, TypeError, ValueError, SessionConflict, SessionNotFound):
            logger.warning("Agent Presence current Session resolution failed")
            return None, web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": "The current Agent Session is unavailable",
                    "error_code": "agentpresence_session_unavailable",
                },
                status=503,
            )
        return {
            "session_id": str(session["session_id"]),
            "owner_id": owner_id,
            # Keep AP as the authenticated Connector identity while the exact
            # HASHI-owned primary Conversation is frozen above.
            "session_surface": "agentpresence",
            "session_channel_key": "default",
            "session_context_generation": int(session["context_generation"]),
            AGENTPRESENCE_AUTHENTICATED_METADATA_KEY: True,
            MESSAGE_SOURCE_RESERVED_METADATA_KEY: "agentpresence",
        }, None

    async def _agentpresence_voice_confirmation_transport(
        self,
        runtime,
        *,
        op: str,
        idempotency_key: str | None = None,
        pending_id: str | None = None,
        decision: str | None = None,
    ) -> dict[str, Any]:
        """Use the selected Worker's typed Safe Voice lane for authenticated AP."""
        from orchestrator.voice_confirmation_transport import (
            encode_voice_confirmation_request,
        )

        try:
            text = encode_voice_confirmation_request(
                op=op,
                idempotency_key=idempotency_key,
                pending_id=pending_id,
                decision=decision,
            )
        except ValueError:
            return {
                "ok": False,
                "accepted": False,
                "error_code": "voice_confirmation_request_invalid",
                "http_status": 400,
            }
        result = await try_execute_slash_command_text(
            runtime,
            text,
            source_channel="agentpresence_api",
        )
        if not isinstance(result, Mapping):
            return {
                "ok": False,
                "accepted": None,
                "error_code": "voice_confirmation_outcome_unknown",
                "http_status": 503,
            }
        return dict(result)

    async def handle_agentpresence_voice_decision(self, request):
        """Confirm or discard one AP transcript after AP token authentication."""
        payload = await request.json()
        source = str(payload.get("source") or "").strip()
        surface = str(payload.get("surface") or "").strip()
        ingress_rejection = self._agentpresence_ingress_rejection(
            request,
            source=source,
            surface=surface,
            instance_id=payload.get("instance_id"),
        )
        if ingress_rejection is not None:
            return ingress_rejection
        _agent_name, runtime, route_rejection = self._agentpresence_runtime(
            self._runtime_map()
        )
        if route_rejection is not None:
            return route_rejection
        result = await self._agentpresence_voice_confirmation_transport(
            runtime,
            op="decide",
            pending_id=str(payload.get("pending_id") or ""),
            decision=str(payload.get("decision") or ""),
        )
        status = int(
            result.pop("http_status", 200 if result.get("ok") is True else 503)
        )
        if result.get("ok") is True:
            result["accepted"] = result.get("state") == "confirmed"
        elif "accepted" not in result:
            result["accepted"] = False
        return web.json_response(result, status=status)

    def _chat_admission_failure_response(self, runtime, error=None, *, request_ids=()):
        from orchestrator.frontend_failures import AdmissionReceiptUnavailable, frontend_failure

        failure = frontend_failure(
            error if error is not None else AdmissionReceiptUnavailable(),
            phase="admit", submission_state="unconfirmed",
        )
        message = failure.render(locale=preferred_locale(runtime))
        logger.error("Chat admission unconfirmed: %s", failure.diagnostic())
        return web.json_response({
            "ok": False, "accepted": None, "state": "unknown", "retry_safe": False,
            "error_code": "chat_admission_unconfirmed", "cause_code": failure.reason,
            "error": message, "message": message, "diagnostic_ref": failure.reference,
            "failure": failure.diagnostic(), **({"request_ids": list(request_ids)} if request_ids else {}),
        }, status=503)

    def _chat_accepted_identity(self, request_id, *, owner_id, agent_id,
                                identity_fields=("session_id", "run_id", "message_id")):
        try:
            run = self.session_store.get_run_by_request(
                request_id, owner_id=owner_id, agent_id=agent_id,
            )
        except SessionNotFound:
            return {}  # Legacy runtimes may not expose the richer identity.
        except Exception as exc:
            from orchestrator.operation_failures import operation_failure

            failure = operation_failure(exc, operation="chat_identity", phase="read")
            logger.error("Accepted chat identity unavailable: %s", failure.diagnostic())
            return {"warning_code": "chat_identity_read_failed",
                    "identity_warning": failure.diagnostic()}
        result = {key: run[key] for key in ("session_id", "run_id", "context_generation") if key in run}
        if "user_message_id" in run:
            result["message_id"] = run["user_message_id"]
        return {key: result[key] for key in identity_fields if key in result}

    @staticmethod
    def _has_admission_request_id(request_id):
        return isinstance(request_id, str) and bool(request_id.strip())

    async def handle_agentpresence_draft(self, request):
        """Admit an AP draft only while its original conversation is current."""
        try:
            payload = await request.json()
        except (ValueError, TypeError):
            return web.json_response(
                {"ok": False, "accepted": False, "error_code": "agentpresence_draft_scope_invalid"},
                status=400,
            )
        if (not isinstance(payload, Mapping)
                or payload.get("source") != "agentpresence"
                or payload.get("surface") != "agentpresence"
                or "expected_session_id" not in payload
                or "expected_context_generation" not in payload):
            return web.json_response(
                {"ok": False, "accepted": False, "error_code": "agentpresence_draft_scope_invalid"},
                status=400,
            )
        return await self.handle_chat(request)

    @staticmethod
    def _command_contract_rejection(exc: SteerCommandContractError):
        """Report a /steer contract rejection as itself, never a server error."""
        return web.json_response(
            {
                "ok": False,
                "accepted": False,
                "error": exc.error_message,
                "error_code": exc.error_code,
                "request_outcome": exc.request_outcome,
            },
            status=exc.status,
        )

    async def handle_chat(self, request):
        runtime_map = self._runtime_map()

        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            fields = {}
            uploads = []
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.filename:
                    chunks = bytearray()
                    while True:
                        chunk = await part.read_chunk()
                        if not chunk:
                            break
                        chunks.extend(chunk)
                    uploads.append(
                        {
                            "filename": part.filename,
                            "content_type": part.headers.get("Content-Type", ""),
                            "payload": bytes(chunks),
                        }
                    )
                else:
                    fields[part.name] = await part.text()

            source = str(fields.get("source") or "api").strip() or "api"
            surface = str(fields.get("surface") or "workbench").strip() or "workbench"
            agentpresence_ingress = source.casefold() == "agentpresence"
            ingress_rejection = self._agentpresence_ingress_rejection(
                request,
                source=source,
                surface=surface,
                instance_id=fields.get("instance_id"),
            )
            if ingress_rejection is not None:
                return ingress_rejection

            if agentpresence_ingress:
                agent_name, runtime, route_rejection = self._agentpresence_runtime(
                    runtime_map
                )
                if route_rejection is not None:
                    return route_rejection
                agentpresence_session_metadata, route_rejection = (
                    self._agentpresence_current_session_metadata(request, runtime)
                )
                if route_rejection is not None:
                    return route_rejection
            else:
                agentpresence_session_metadata = None
                agent_name = fields.get("agent") or fields.get("agentId")
                runtime = runtime_map.get(agent_name)
                if runtime is None:
                    return web.json_response(
                        {"ok": False, "error": "agent not found"}, status=404
                    )

            text = fields.get("text", "").strip()
            caption = fields.get("caption", "").strip()
            emoji = fields.get("sticker_emoji", "").strip()
            declared_media_type = fields.get("media_type", "").strip()
            session_metadata = {
                "session_id": fields.get("session_id") or None,
                "owner_id": self._v1_owner_id(request),
                "session_surface": "agentpresence" if agentpresence_ingress else surface,
                "session_channel_key": (
                    "default"
                    if agentpresence_ingress
                    else fields.get("client_id") or "default"
                ),
            }
            if not agentpresence_ingress and fields.get("session_context_generation"):
                try:
                    generation = int(fields["session_context_generation"])
                    if generation < 1:
                        raise ValueError("invalid generation")
                    session_metadata["session_context_generation"] = generation
                except ValueError:
                    return web.json_response({"ok": False, "accepted": False,
                        "error_code": "voice_session_changed"}, status=409)
            if agentpresence_session_metadata is not None:
                session_metadata.update(agentpresence_session_metadata)
            source_declaration_text = str(fields.get("message_source") or "").strip()
            if source_declaration_text and not agentpresence_ingress:
                try:
                    source_declaration = json.loads(source_declaration_text)
                    session_metadata[MESSAGE_SOURCE_CLAIM_METADATA_KEY] = (
                        normalize_external_source(source_declaration)
                    )
                except (json.JSONDecodeError, ValueError) as exc:
                    return web.json_response(
                        {
                            "ok": False,
                            "error": str(exc),
                            "error_code": "invalid_message_source",
                        },
                        status=400,
                    )
            base_idempotency_key = (
                str(fields.get("idempotency_key") or "").strip() or None
            )
            for upload in uploads:
                upload["media_kind"] = self._classify_upload(
                    upload["filename"],
                    declared_media_type,
                    upload["content_type"],
                )
            if (text and not uploads) or any(
                upload["media_kind"] != "voice" for upload in uploads
            ):
                transfer_response = self._transfer_redirect_response(
                    runtime,
                    source=source,
                    session_metadata=session_metadata,
                    idempotency_key=base_idempotency_key,
                    request_fingerprint={
                        "kind": "multipart",
                        "text_sha256": hashlib.sha256(
                            text.encode("utf-8")
                        ).hexdigest(),
                        "uploads": [
                            {
                                "filename": str(upload["filename"]),
                                "content_type": str(upload["content_type"]),
                                "media_kind": str(upload["media_kind"]),
                                "sha256": hashlib.sha256(
                                    upload["payload"]
                                ).hexdigest(),
                            }
                            for upload in uploads
                        ],
                    },
                )
                if transfer_response is not None:
                    return transfer_response

            if uploads and is_steer_command_line(text):
                # /steer carries an optional sentence AND attachments into the
                # steered turn; it is still the command, never a media caption.
                steer_media = []
                steer_paths = []
                for upload in uploads:
                    local_path, original_name = self._save_upload(
                        runtime,
                        filename=upload["filename"],
                        payload=upload["payload"],
                    )
                    steer_paths.append(local_path)
                    steer_media.append(
                        {
                            "local_path": str(local_path),
                            "media_kind": str(upload["media_kind"]),
                            "filename": original_name,
                            "mime_type": str(upload["content_type"] or ""),
                        }
                    )
                try:
                    slash_result = await try_execute_slash_command_text(
                        runtime,
                        text,
                        source_channel="api_chat",
                        session_metadata={
                            **session_metadata,
                            "_hashi_command_media": steer_media,
                        },
                    )
                except SteerCommandContractError as exc:
                    for path in steer_paths:
                        path.unlink(missing_ok=True)
                    return self._command_contract_rejection(exc)
                if slash_result is not None:
                    slash_result["agent"] = agent_name
                    slash_result["slash_command"] = True
                    if not slash_result.get("ok"):
                        for path in steer_paths:
                            path.unlink(missing_ok=True)
                    status = 200 if slash_result.get("ok") else 400
                    return web.json_response(slash_result, status=status)
                for path in steer_paths:
                    path.unlink(missing_ok=True)
                return web.json_response(
                    {
                        "ok": False,
                        "error": "steer command is unavailable",
                        "error_code": "steer_unavailable",
                    },
                    status=400,
                )

            request_ids = []
            if text and not uploads:
                if re.match(r"^/forget(?:@[A-Za-z0-9_]+)?(?:\s|$)", text, re.IGNORECASE):
                    denied = self._guard_agent_management_access(request, str(agent_name))
                    if denied is not None:
                        return denied
                    session_metadata["_hashi_forget_authenticated"] = True
                denied = self._guard_config_transfer_text(
                    request, str(agent_name), text
                )
                if denied is not None:
                    return denied
                try:
                    slash_result = await try_execute_slash_command_text(
                        runtime,
                        text,
                        source_channel="api_chat",
                        session_metadata=session_metadata,
                    )
                except SteerCommandContractError as exc:
                    return self._command_contract_rejection(exc)
                if slash_result is not None:
                    slash_result["agent"] = agent_name
                    slash_result["slash_command"] = True
                    status = 200 if slash_result.get("ok") else 400
                    return web.json_response(slash_result, status=status)
                try:
                    request_id = await runtime.enqueue_api_text(
                        text,
                        source=source,
                        deliver_to_telegram=True,
                        request_metadata=session_metadata,
                        idempotency_key=base_idempotency_key,
                    )
                except Exception as exc:
                    from orchestrator import runtime_transfer

                    redirect = runtime_transfer.transfer_redirect_from_exception(exc)
                    if redirect is None:
                        return self._chat_admission_failure_response(runtime, exc, request_ids=request_ids)
                    return self._transfer_redirect_response(
                        runtime,
                        source=source,
                        session_metadata=session_metadata,
                        idempotency_key=base_idempotency_key,
                        request_fingerprint={
                            "kind": "text",
                            "text_sha256": hashlib.sha256(
                                text.encode("utf-8")
                            ).hexdigest(),
                        },
                        redirect=redirect,
                    )
                if not self._has_admission_request_id(request_id):
                    return self._chat_admission_failure_response(runtime, request_ids=request_ids)
                request_ids.append(request_id)

            for upload_index, upload in enumerate(uploads):
                local_path, original_name = self._save_upload(
                    runtime,
                    filename=upload["filename"],
                    payload=upload["payload"],
                )
                media_kind = str(upload["media_kind"])
                try:
                    request_id = await runtime.enqueue_api_media(
                        local_path=local_path,
                        media_kind=media_kind,
                        filename=original_name,
                        caption=caption or text,
                        emoji=emoji,
                        source=source,
                        request_metadata=session_metadata,
                        idempotency_key=(
                            f"{base_idempotency_key}:{upload_index}"
                            if base_idempotency_key
                            else None
                        ),
                    )
                except Exception as exc:
                    from orchestrator import runtime_transfer

                    redirect = runtime_transfer.transfer_redirect_from_exception(exc)
                    if redirect is not None and media_kind != "voice":
                        local_path.unlink(missing_ok=True)
                        return self._transfer_redirect_response(
                            runtime,
                            source=source,
                            session_metadata=session_metadata,
                            idempotency_key=(
                                f"{base_idempotency_key}:{upload_index}"
                                if base_idempotency_key
                                else None
                            ),
                            request_fingerprint={
                                "kind": "media",
                                "filename": str(original_name),
                                "media_kind": media_kind,
                                "sha256": hashlib.sha256(
                                    upload["payload"]
                                ).hexdigest(),
                            },
                            redirect=redirect,
                        )
                    from orchestrator.runtime_media import VoiceIngressError
                    remote = getattr(exc, "error", {})
                    code = str(exc) if isinstance(exc, VoiceIngressError) else (
                        str(remote.get("message", "")) if isinstance(remote, dict)
                        and remote.get("type") == "VoiceIngressError" else "")
                    statuses = {"voice_safe_confirmation_required": 409,
                        "voice_transcription_unavailable": 503, "voice_transcription_empty": 422,
                        "voice_session_changed": 409}
                    if isinstance(exc, SessionConflict) and str(exc) == "session_context_generation_changed":
                        code = "voice_session_changed"
                    if isinstance(remote, dict) and remote.get("type") == "SessionConflict" and remote.get("message") == "session_context_generation_changed":
                        code = "voice_session_changed"
                    if media_kind == "voice" and code in statuses:
                        local_path.unlink(missing_ok=True)
                        if (
                            agentpresence_ingress
                            and code == "voice_safe_confirmation_required"
                        ):
                            confirmation_result = (
                                await self._agentpresence_voice_confirmation_transport(
                                    runtime,
                                    op="read",
                                    idempotency_key=(
                                        f"{base_idempotency_key}:{upload_index}"
                                        if base_idempotency_key
                                        else None
                                    ),
                                )
                            )
                            confirmation_status = int(
                                confirmation_result.pop(
                                    "http_status",
                                    200
                                    if confirmation_result.get("ok") is True
                                    else 503,
                                )
                            )
                            confirmation = confirmation_result.get("confirmation")
                            if (
                                confirmation_result.get("ok") is True
                                and isinstance(confirmation, Mapping)
                            ):
                                return web.json_response(
                                    {
                                        "ok": True,
                                        "accepted": False,
                                        "confirmation_required": True,
                                        "voice_confirmation": dict(confirmation),
                                    }
                                )
                            confirmation_result.setdefault("accepted", False)
                            return web.json_response(
                                confirmation_result, status=confirmation_status
                            )
                        rejection = {"ok": False,
                            "accepted": None if request_ids else False,
                            "error_code": code}
                        from orchestrator.voice_transcription_result import TranscriptionFailed, TranscriptionFailure
                        from orchestrator.frontend_failures import frontend_failure

                        failure = TranscriptionFailure.from_dict(getattr(exc, "failure", None))
                        if failure is not None:
                            public = frontend_failure(TranscriptionFailed(failure), phase="transcribe",
                                submission_state="unconfirmed" if request_ids else "not_submitted")
                            rejection.update({"transcription_failure": failure.as_dict(),
                                "cause_code": failure.code, "diagnostic_ref": failure.reference,
                                "message": public.render(locale=preferred_locale(runtime))})
                        if request_ids:
                            # Earlier files in this multipart request have
                            # already crossed admission. Do not invite replay
                            # by describing the whole upload as unaccepted.
                            rejection["request_ids"] = request_ids
                        return web.json_response(rejection, status=statuses[code])
                    return self._chat_admission_failure_response(runtime, exc, request_ids=request_ids)
                if not self._has_admission_request_id(request_id):
                    return self._chat_admission_failure_response(runtime, request_ids=request_ids)
                request_ids.append(request_id)

            if not request_ids:
                return web.json_response(
                    {"ok": False, "error": "empty payload"}, status=400
                )

            accepted_identity = self._chat_accepted_identity(
                request_ids[0], owner_id=self._v1_owner_id(request), agent_id=agent_name,
                identity_fields=("session_id", "run_id", "context_generation"),
            )
            return web.json_response(
                {"ok": True, "request_id": request_ids[0], "request_ids": request_ids, **accepted_identity}
            )

        payload = await request.json()
        source = str(payload.get("source") or "api").strip() or "api"
        surface = str(payload.get("surface") or "workbench").strip() or "workbench"
        agentpresence_ingress = source.casefold() == "agentpresence"
        ingress_rejection = self._agentpresence_ingress_rejection(
            request,
            source=source,
            surface=surface,
            instance_id=payload.get("instance_id"),
        )
        if ingress_rejection is not None:
            return ingress_rejection

        text = (payload.get("text") or "").strip()
        attachment_spec = payload.get("attachment")
        workzone_ref = str(payload.get("workzone_ref") or "").strip()
        if agentpresence_ingress:
            agent_name, runtime, route_rejection = self._agentpresence_runtime(
                runtime_map
            )
            if route_rejection is not None:
                return route_rejection
            agentpresence_session_metadata, route_rejection = (
                self._agentpresence_current_session_metadata(request, runtime)
            )
            if route_rejection is not None:
                return route_rejection
            # Saved drafts may restrict admission to their original conversation.
            # These fields never select a target; HASHI still resolves its own route.
            expected_session = payload.get("expected_session_id")
            expected_generation = payload.get("expected_context_generation")
            if "expected_session_id" in payload or "expected_context_generation" in payload:
                if (not isinstance(expected_session, str) or not expected_session
                        or type(expected_generation) is not int or expected_generation < 1):
                    return web.json_response(
                        {"ok": False, "accepted": False, "error_code": "agentpresence_draft_scope_invalid"},
                        status=400,
                    )
                if (expected_session != agentpresence_session_metadata["session_id"]
                        or expected_generation != agentpresence_session_metadata["session_context_generation"]):
                    return web.json_response(
                        {"ok": False, "accepted": False, "error_code": "agentpresence_draft_session_changed"},
                        status=409,
                    )
        else:
            agentpresence_session_metadata = None
            agent_name = payload.get("agent") or payload.get("agentId")
            runtime = runtime_map.get(agent_name)
        if runtime is None:
            from orchestrator.agent_move.service import moved_agent_destination

            moved = moved_agent_destination(self.config_path.parent, agent_name)
            if moved:
                return web.json_response(
                    {
                        "ok": False,
                        "error": (
                            f"agent '{agent_name}' moved to {moved['address']}; "
                            "refresh the Agent directory"
                        ),
                        "error_code": "agent_moved",
                        "moved_to": moved["address"],
                    },
                    status=410,
                )
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        if not text and not isinstance(attachment_spec, Mapping) and not workzone_ref:
            return web.json_response(
                {"ok": False, "error": "text is required"}, status=400
            )

        if source.casefold().startswith(("bridge-transfer:", "bridge-fork:")):
            return web.json_response(
                {
                    "ok": False,
                    "error": "source is reserved for internal bridge handoff",
                    "error_code": "reserved_internal_source",
                },
                status=400,
            )

        # Auto-learn reply route from hchat messages (updates contacts.json)
        reply_route = payload.get("reply_route")
        if reply_route and isinstance(reply_route, dict):
            self._learn_reply_route(text, reply_route)

        supplied_metadata = payload.get("request_metadata")
        session_metadata = {
            "session_id": payload.get("session_id") or None,
            "owner_id": self._v1_owner_id(request),
            "session_surface": surface,
            "session_channel_key": payload.get("client_id") or "default",
        }
        if isinstance(supplied_metadata, dict):
            # Connector-owned facts are rebuilt below.  Public callers cannot
            # smuggle a previous PCM snapshot or a fabricated verification
            # result through the general compatibility metadata bag.
            protected_keys = {
                CONNECTOR_EVIDENCE_METADATA_KEY,
                AGENTPRESENCE_AUTHENTICATED_METADATA_KEY,
                MESSAGE_CONTEXT_METADATA_KEY,
                MESSAGE_SOURCE_CLAIM_METADATA_KEY,
                MESSAGE_SOURCE_RESERVED_METADATA_KEY,
                HCHAT_CONTEXT_METADATA_KEY,
                PRIVATE_AUTHORIZATION_RESULTS_METADATA_KEY,
                PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY,
                PRIVATE_AUTHORIZATION_BINDING_METADATA_KEY,
                RUN_DELIVERY_ROUTE_METADATA_KEY,
            }
            session_metadata.update(
                {
                    key: value
                    for key, value in supplied_metadata.items()
                    if key not in protected_keys and not str(key).startswith("_")
                }
            )
            connector_evidence = supplied_metadata.get(
                CONNECTOR_EVIDENCE_METADATA_KEY
            )
            if isinstance(connector_evidence, Mapping):
                # This is still untrusted here.  PAO verifies its HMAC and
                # prompt binding during admission before applying any claim.
                session_metadata[CONNECTOR_EVIDENCE_METADATA_KEY] = dict(
                    connector_evidence
                )
        if agentpresence_session_metadata is not None:
            session_metadata.update(agentpresence_session_metadata)
        telegram_mirror = True
        supplied_delivery_policy = payload.get("delivery_policy")
        if agentpresence_ingress:
            if supplied_delivery_policy is not None:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "delivery_policy is not accepted from Agent Presence",
                        "error_code": "invalid_delivery_policy_source",
                    },
                    status=400,
                )
        elif source.casefold() == "tui":
            client_id = str(payload.get("client_id") or "").strip()
            try:
                _normalized_policy = normalize_tui_run_delivery_policy(
                    supplied_delivery_policy,
                    client_id=client_id,
                )
            except ValueError as exc:
                return web.json_response(
                    {
                        "ok": False,
                        "error": str(exc),
                        "error_code": "invalid_tui_delivery_policy",
                    },
                    status=400,
                )
            response_preferences = session_metadata.get("response_preferences")
            response_preferences = (
                dict(response_preferences)
                if isinstance(response_preferences, Mapping)
                else {}
            )
            # The TUI continues to use the established shared Workbench
            # Conversation binding. Client identity scopes presentation only;
            # FC applies the owner mirror switch to every ingress.
            session_metadata.update(
                {
                    "session_surface": "workbench",
                    "session_channel_key": "default",
                    "ui_locale": normalize_locale(payload.get("ui_locale")),
                    "response_preferences": response_preferences,
                    FRONTEND_CLIENT_METADATA_KEY: {
                        "kind": "tui", "client_id": client_id,
                    },
                    MESSAGE_SOURCE_RESERVED_METADATA_KEY: "tui",
                }
            )
        elif supplied_delivery_policy is not None:
            return web.json_response(
                {
                    "ok": False,
                    "error": "delivery_policy is supported only for source=tui",
                    "error_code": "invalid_delivery_policy_source",
                },
                status=400,
            )
        else:
            declaration = payload.get("message_source")
            if declaration is not None:
                try:
                    session_metadata[MESSAGE_SOURCE_CLAIM_METADATA_KEY] = (
                        normalize_external_source(declaration)
                    )
                except ValueError as exc:
                    return web.json_response(
                        {
                            "ok": False,
                            "error": str(exc),
                            "error_code": "invalid_message_source",
                        },
                        status=400,
                    )
        proofs = payload.get("private_authorization_proofs")
        binding = payload.get("private_authorization_binding")
        if isinstance(proofs, list):
            session_metadata[PRIVATE_AUTHORIZATION_PROOFS_METADATA_KEY] = [
                dict(item) for item in proofs if isinstance(item, Mapping)
            ]
        if isinstance(binding, Mapping):
            session_metadata[PRIVATE_AUTHORIZATION_BINDING_METADATA_KEY] = dict(binding)
        remote_attachments = payload.get("remote_attachments")

        # HChat is a network ingress even when its final hop is the local
        # Workbench compatibility API.  Fence it before redirects, attachment
        # staging, slash-command handling, Run creation, or Agent admission.
        source_norm = source.casefold()
        verified_hchat_context = None
        normalized_remote_attachments = None
        if remote_attachments is not None:
            # Authentication and the signed manifest must be valid before an
            # untrusted caller is allowed to create a durable confirmation
            # card.  File staging and content reads remain after freshness.
            if isinstance(attachment_spec, Mapping) or workzone_ref:
                return web.json_response(
                    {"ok": False, "error": "exactly one attachment source is required"},
                    status=400,
                )
            attachment_claims = verify_connector_evidence(
                self.config_path.parent,
                evidence=session_metadata.get(CONNECTOR_EVIDENCE_METADATA_KEY),
                prompt=text,
            )
            attachment_context = (
                attachment_claims.get(HCHAT_CONTEXT_METADATA_KEY)
                if isinstance(attachment_claims, Mapping)
                else None
            )
            if (
                source_norm != "protocol:message"
                or not isinstance(attachment_claims, Mapping)
                or attachment_claims.get(MESSAGE_SOURCE_RESERVED_METADATA_KEY)
                != "hchat"
                or not isinstance(attachment_context, Mapping)
                or str(attachment_context.get("network_authentication") or "")
                != "shared_network_hmac"
            ):
                return web.json_response(
                    {
                        "ok": False,
                        "error": "verified HChat attachment evidence is required",
                        "error_code": "hchat_attachment_evidence_required",
                    },
                    status=401,
                )
            try:
                normalized_remote_attachments = canonical_hchat_attachment_manifest(
                    remote_attachments
                )
                signed_manifest = canonical_hchat_attachment_manifest(
                    attachment_claims.get(HCHAT_ATTACHMENT_CLAIM_KEY)
                )
            except ValueError as exc:
                return web.json_response(
                    {
                        "ok": False,
                        "error": str(exc),
                        "error_code": "invalid_hchat_attachment_manifest",
                    },
                    status=400,
                )
            if signed_manifest != normalized_remote_attachments:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "HChat attachment manifest does not match signed evidence",
                        "error_code": "hchat_attachment_manifest_mismatch",
                    },
                    status=401,
                )
            if not str(payload.get("idempotency_key") or "").strip():
                return web.json_response(
                    {"ok": False, "error": "idempotency_key is required"},
                    status=400,
                )
            verified_hchat_context = dict(attachment_context)
        if verified_hchat_context is None:
            connector_claims = verify_connector_evidence(
                self.config_path.parent,
                evidence=session_metadata.get(CONNECTOR_EVIDENCE_METADATA_KEY),
                prompt=text,
            )
            claimed_context = (
                connector_claims.get(HCHAT_CONTEXT_METADATA_KEY)
                if isinstance(connector_claims, Mapping)
                else None
            )
            if isinstance(claimed_context, Mapping):
                verified_hchat_context = dict(claimed_context)
        is_hchat_ingress = bool(
            source_norm == "hchat"
            or source_norm.startswith("protocol:")
            or verified_hchat_context is not None
        )
        if is_hchat_ingress:
            from orchestrator.hchat_freshness_gate import (
                _resolve_hchat_owner,
                check_hchat_freshness_and_register,
                hchat_payload_digest,
                is_hchat_terminal_reply,
            )

            if verified_hchat_context is None:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "verified HChat connector evidence is required",
                        "error_code": "hchat_connector_evidence_required",
                    },
                    status=401,
                )
            context = dict(verified_hchat_context)
            message_id = str(
                payload.get("message_id")
                or context.get("message_id")
                or session_metadata.get("protocol_message_id")
                or ""
            ).strip()
            idempotency_key = str(
                payload.get("idempotency_key") or f"hchat:{message_id}"
            ).strip()
            if not message_id or idempotency_key != f"hchat:{message_id}":
                return web.json_response(
                    {
                        "ok": False,
                        "error": "valid HChat message_id and matching idempotency_key are required",
                        "error_code": "invalid_hchat_identity",
                    },
                    status=400,
                )
            originated_at = payload.get("originated_at") or context.get(
                "originated_at"
            )
            from_agent = str(context.get("from_agent") or "unknown").strip().casefold()
            from_instance = str(
                context.get("from_instance") or "UNKNOWN"
            ).strip().upper()
            message_type = str(
                payload.get("message_type")
                or context.get("message_type")
                or session_metadata.get("system_exchange_kind")
                or ""
            )
            conversation_id = str(
                context.get("conversation_id")
                or session_metadata.get("protocol_conversation_id")
                or ""
            ).strip()
            in_reply_to = str(context.get("in_reply_to") or "").strip()
            to_instance = str(
                context.get("to_instance")
                or getattr(self.global_config, "instance_id", "")
                or ""
            ).strip().upper()
            is_reply = is_hchat_terminal_reply(message_type, text)
            try:
                owner_id = _resolve_hchat_owner(
                    self.session_store,
                    to_agent=agent_name,
                    preferred_owner_id=SessionStore.owner_id_for(self.global_config),
                )
            except ValueError as exc:
                return web.json_response(
                    {
                        "ok": False,
                        "error": str(exc),
                        "error_code": "hchat_owner_unavailable",
                    },
                    status=409,
                )
            target_session = self.session_store.resolve_primary_session(
                owner_id=owner_id,
                agent_id=agent_name,
                establish=True,
            )
            if message_type.strip().casefold() == "delivery_status":
                from orchestrator.hchat_delivery_status import (
                    decode_delivery_status,
                    delivery_status_display_text,
                    delivery_status_matches_outbound_correlation,
                    delivery_status_message_id,
                )
                from orchestrator.message_freshness import parse_rfc3339_utc
                from remote.protocol_outbound import get_outbound_correlation

                try:
                    status_notice = decode_delivery_status(text)
                except ValueError as exc:
                    return web.json_response(
                        {
                            "ok": False,
                            "error": str(exc),
                            "error_code": "invalid_hchat_delivery_status",
                        },
                        status=400,
                    )
                if (
                    status_notice is None
                    or not conversation_id
                    or not in_reply_to
                    or parse_rfc3339_utc(str(originated_at or "")) is None
                    or status_notice["original_message_id"] != in_reply_to
                    or message_id
                    != delivery_status_message_id(
                        in_reply_to,
                        status_notice["state"],
                    )
                ):
                    return web.json_response(
                        {
                            "ok": False,
                            "error": "HChat delivery status identity is invalid",
                            "error_code": "invalid_hchat_delivery_status",
                        },
                        status=400,
                    )
                correlation = get_outbound_correlation(
                    in_reply_to,
                    local_instance=to_instance,
                )
                if not delivery_status_matches_outbound_correlation(
                    correlation,
                    conversation_id=conversation_id,
                    from_instance=from_instance,
                    from_agent=from_agent,
                    to_instance=to_instance,
                    to_agent=agent_name,
                ):
                    return web.json_response(
                        {
                            "ok": False,
                            "error": (
                                "HChat delivery status does not match a local "
                                "outbound message"
                            ),
                            "error_code": "hchat_delivery_status_correlation_mismatch",
                        },
                        status=409,
                    )
                visible_text = str(
                    session_metadata.get("system_exchange_terminal_text")
                    or delivery_status_display_text(status_notice)
                ).strip()
                displayed = self.session_store.append_presentation_message(
                    session_id=target_session["session_id"],
                    owner_id=owner_id,
                    agent_id=agent_name,
                    role="assistant",
                    text=visible_text,
                    source="hchat-status",
                    idempotency_key=f"hchat-status:{message_id}",
                    presentation_channel="hchat-status",
                    history_eligible=False,
                    message_context={
                        "system_exchange": True,
                        "system_exchange_kind": "status",
                        "system_exchange_terminal": True,
                        "hchat_message_id": message_id,
                        "hchat_original_message_id": status_notice[
                            "original_message_id"
                        ],
                        "hchat_delivery_status": status_notice["state"],
                        "hchat_from_agent": from_agent,
                        "hchat_from_instance": from_instance,
                    },
                )
                return web.json_response(
                    {
                        "ok": True,
                        "accepted": True,
                        "state": "displayed",
                        "delivery_status": status_notice["state"],
                        "session_id": target_session["session_id"],
                        "message_id": displayed["message_id"],
                    }
                )
            logical_digest = hchat_payload_digest(
                message_id=message_id,
                originated_at=originated_at,
                from_agent=from_agent,
                from_instance=from_instance,
                to_agent=agent_name,
                is_reply=is_reply,
                text=text,
                attachment_binding=normalized_remote_attachments or [],
            )
            declared_digest = str(context.get("payload_digest") or "").strip().casefold()
            if declared_digest and declared_digest != logical_digest:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "HChat payload digest does not match the signed message",
                        "error_code": "hchat_payload_digest_mismatch",
                    },
                    status=409,
                )
            context.update(
                {
                    "message_id": message_id,
                    "originated_at": originated_at,
                    "message_type": "agent_reply" if is_reply else "agent_message",
                    "idempotency_key": idempotency_key,
                    "payload_digest": logical_digest,
                }
            )
            if is_reply:
                # A reply answers a message *we* sent, so only our own durable
                # record decides whether it starts work.  The claim carried by
                # the answer itself is overwritten, so neither the turn
                # metadata nor a delayed confirmation can re-decide it.
                from orchestrator.hchat_reply_policy import local_reply_policy_for

                decided_reply_policy = local_reply_policy_for(
                    in_reply_to,
                    local_instance=(
                        str(getattr(self.global_config, "instance_id", "") or "")
                        .strip()
                        .upper()
                        or to_instance
                    ),
                    conversation_id=conversation_id,
                    from_instance=from_instance,
                    from_agent=from_agent,
                    to_agent=agent_name,
                )
                context["reply_policy"] = decided_reply_policy
            session_metadata.update(
                {
                    HCHAT_CONTEXT_METADATA_KEY: context,
                    "owner_id": owner_id,
                    "session_id": target_session["session_id"],
                    "session_surface": "workbench",
                    "session_channel_key": "default",
                }
            )
            runtime_payload = {
                "text": text,
                "source": source,
                "request_metadata": session_metadata,
                "idempotency_key": idempotency_key,
            }
            if remote_attachments is not None:
                runtime_payload["remote_attachments"] = normalized_remote_attachments
            pending_execution_payload = {"runtime_payload": runtime_payload}
            if is_reply:
                # The confirmation record must carry the decision this sender
                # actually made, otherwise a delayed act-on-reply degrades into
                # an archive when the user confirms it.
                pending_execution_payload["reply_policy"] = decided_reply_policy
            if not source_norm.startswith("protocol:"):
                pending_execution_payload["status_notification"] = {
                    "to_agent": from_agent,
                    "target_instance": from_instance,
                    "from_agent": str(agent_name or "").strip().casefold(),
                    "source_instance": str(
                        context.get("to_instance")
                        or getattr(self.global_config, "instance_id", "")
                    ).strip().upper(),
                    "conversation_id": str(
                        context.get("conversation_id") or ""
                    ).strip(),
                }
            try:
                is_fresh, confirmation = check_hchat_freshness_and_register(
                    store=self.session_store,
                    originated_at=originated_at,
                    is_remote=True,
                    to_agent=agent_name,
                    from_agent=from_agent,
                    from_instance=from_instance,
                    message_id=message_id,
                    text=text,
                    is_reply=is_reply,
                    transport="workbench_api",
                    connector_id="hchat_workbench",
                    owner_id=owner_id,
                    idempotency_key=idempotency_key,
                    canonical_text=text,
                    attachment_binding=normalized_remote_attachments or [],
                    payload_to_execute=pending_execution_payload,
                )
            except (ValueError, ConfirmationConflictError) as exc:
                return web.json_response(
                    {
                        "ok": False,
                        "error": str(exc),
                        "error_code": "hchat_freshness_rejected",
                    },
                    status=409,
                )
            if confirmation is not None:
                self._hchat_status_recovery_event.set()
            if not is_fresh and confirmation is not None:
                confirmation_state = str(confirmation.get("state") or "")
                waiting = confirmation_state in {
                    "awaiting_confirmation",
                    "confirming",
                }
                accepted = confirmation_state == "confirmed"
                return web.json_response(
                    {
                        "ok": True,
                        "accepted": accepted,
                        "state": confirmation_state,
                        "confirmation_required": waiting,
                        "confirmation_id": confirmation["confirmation_id"],
                        "confirmation": self.ingress_confirmation.public_record(
                            confirmation
                        ),
                        **(
                            {"run_id": confirmation.get("run_id")}
                            if accepted and confirmation.get("run_id")
                            else {}
                        ),
                    },
                    status=202 if waiting else 200,
                    headers={"Cache-Control": "no-store"},
                )
            if is_reply:
                from orchestrator.hchat_reply_policy import (
                    ACT_ON_REPLY_INSTRUCTION,
                    REPLY_POLICY_ACT_ON_REPLY,
                )

                reply_policy = decided_reply_policy
                if reply_policy == REPLY_POLICY_ACT_ON_REPLY:
                    act_metadata = dict(session_metadata)
                    act_metadata["hchat_act_on_reply"] = True
                    request_id = await runtime.enqueue_api_text(
                        f"{ACT_ON_REPLY_INSTRUCTION}\n\n{text}",
                        source=source,
                        request_metadata=act_metadata,
                        idempotency_key=idempotency_key,
                    )
                    return web.json_response(
                        {
                            "ok": bool(request_id),
                            "accepted": bool(request_id),
                            "state": "queued" if request_id else "rejected",
                            "request_id": request_id,
                            "act_on_reply": True,
                        },
                        status=200 if request_id else 409,
                    )
                resolved_owner = _resolve_hchat_owner(
                    self.session_store,
                    to_agent=agent_name,
                    preferred_owner_id=owner_id,
                )
                reply_session = self.session_store.resolve_primary_session(
                    owner_id=resolved_owner,
                    agent_id=agent_name,
                    establish=True,
                )
                displayed = self.session_store.append_presentation_message(
                    session_id=reply_session["session_id"],
                    owner_id=resolved_owner,
                    agent_id=agent_name,
                    role="assistant",
                    text=str(
                        session_metadata.get("system_exchange_terminal_text")
                        or text
                    ),
                    source="hchat-reply",
                    idempotency_key=f"hchat-display:{message_id}",
                    presentation_channel="hchat-reply",
                    history_eligible=True,
                    message_context={
                        "system_exchange": True,
                        "system_exchange_kind": "reply",
                        "system_exchange_terminal": True,
                        "hchat_message_id": message_id,
                        "hchat_from_agent": from_agent,
                        "hchat_from_instance": from_instance,
                        "hchat_reply_archived": True,
                    },
                )
                return web.json_response(
                    {
                        "ok": True,
                        "accepted": True,
                        "state": "displayed",
                        "session_id": reply_session["session_id"],
                        "message_id": displayed["message_id"],
                    }
                )

        attachment_kind = None
        if isinstance(attachment_spec, Mapping):
            attachment_kind = self._classify_upload(
                str(attachment_spec.get("filename") or "attachment"),
                content_type=str(
                    attachment_spec.get("media_type") or "application/octet-stream"
                ),
            )
        elif workzone_ref:
            attachment_kind = self._classify_upload(Path(workzone_ref).name)
        nonvoice_request = (
            remote_attachments is None
            and (
                (attachment_kind is not None and attachment_kind != "voice")
                or (bool(text) and attachment_kind is None)
            )
        )
        if nonvoice_request:
            attachment_fingerprint = None
            if isinstance(attachment_spec, Mapping):
                attachment_fingerprint = {
                    "filename": str(attachment_spec.get("filename") or ""),
                    "media_type": str(attachment_spec.get("media_type") or ""),
                    "size_bytes": attachment_spec.get("size_bytes"),
                    "sha256": str(attachment_spec.get("sha256") or "")
                    or hashlib.sha256(
                        str(attachment_spec.get("content_b64") or "").encode("utf-8")
                    ).hexdigest(),
                }
            transfer_response = self._transfer_redirect_response(
                runtime,
                source=source,
                session_metadata=session_metadata,
                idempotency_key=(
                    str(payload.get("idempotency_key") or "").strip() or None
                ),
                request_fingerprint={
                    "kind": "media" if attachment_kind else "text",
                    "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "attachment": attachment_fingerprint,
                    "workzone_ref_sha256": (
                        hashlib.sha256(workzone_ref.encode("utf-8")).hexdigest()
                        if workzone_ref
                        else ""
                    ),
                },
            )
            if transfer_response is not None:
                return transfer_response
        if remote_attachments is not None:
            if isinstance(attachment_spec, Mapping) or workzone_ref:
                return web.json_response(
                    {"ok": False, "error": "exactly one attachment source is required"},
                    status=400,
                )
            evidence = session_metadata.get(CONNECTOR_EVIDENCE_METADATA_KEY)
            claims = verify_connector_evidence(
                self.config_path.parent,
                evidence=evidence,
                prompt=text,
            )
            if (
                source.casefold() != "protocol:message"
                or not isinstance(claims, Mapping)
                or claims.get(MESSAGE_SOURCE_RESERVED_METADATA_KEY) != "hchat"
                or not isinstance(claims.get(HCHAT_CONTEXT_METADATA_KEY), Mapping)
                or str(
                    claims[HCHAT_CONTEXT_METADATA_KEY].get(
                        "network_authentication"
                    )
                    or ""
                )
                != "shared_network_hmac"
            ):
                return web.json_response(
                    {
                        "ok": False,
                        "error": "verified HChat attachment evidence is required",
                        "error_code": "hchat_attachment_evidence_required",
                    },
                    status=401,
                )
            try:
                normalized_remote_attachments = canonical_hchat_attachment_manifest(
                    remote_attachments
                )
                signed_manifest = canonical_hchat_attachment_manifest(
                    claims.get(HCHAT_ATTACHMENT_CLAIM_KEY)
                )
            except ValueError as exc:
                return web.json_response(
                    {
                        "ok": False,
                        "error": str(exc),
                        "error_code": "invalid_hchat_attachment_manifest",
                    },
                    status=400,
                )
            if signed_manifest != normalized_remote_attachments:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "HChat attachment manifest does not match signed evidence",
                        "error_code": "hchat_attachment_manifest_mismatch",
                    },
                    status=401,
                )
            idempotency_key = str(payload.get("idempotency_key") or "").strip()
            if not idempotency_key:
                return web.json_response(
                    {"ok": False, "error": "idempotency_key is required"},
                    status=400,
                )
            # HChat signs the declared MIME together with the content digest.
            # Fence only attachments whose signed MIME is explicit and whose
            # canonical modality is non-audio. Opaque binary and audio batches
            # retain the existing admission path, so this does not infer voice
            # semantics from a filename or alter the voice ingress contract.
            explicit_nonvoice_attachment = any(
                str(item["mime_type"]) != "application/octet-stream"
                and modality_for_attachment(
                    "",
                    mime_type=str(item["mime_type"]),
                    filename=str(item["filename"]),
                )
                != "audio"
                for item in normalized_remote_attachments
            )
            if explicit_nonvoice_attachment:
                transfer_response = self._transfer_redirect_response(
                    runtime,
                    source=source,
                    session_metadata=session_metadata,
                    idempotency_key=idempotency_key,
                    request_fingerprint={
                        "kind": "remote_attachments",
                        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        "attachments": [
                            {
                                "attachment_id": str(item["attachment_id"]),
                                "filename": str(item["filename"]),
                                "mime_type": str(item["mime_type"]),
                                "size_bytes": int(item["size_bytes"]),
                                "sha256": str(item["sha256"]),
                                "caption": item.get("caption"),
                            }
                            for item in normalized_remote_attachments
                        ],
                    },
                )
                if transfer_response is not None:
                    return transfer_response
            try:
                (
                    canonical_content,
                    staged_attachment_ids,
                    resolved_session,
                    resolved_owner,
                ) = await asyncio.to_thread(
                    self._stage_hchat_remote_attachments,
                    runtime=runtime,
                    text=text,
                    session_metadata=session_metadata,
                    idempotency_key=idempotency_key,
                    attachments=normalized_remote_attachments,
                )
            except (OSError, TypeError, ValueError, SessionConflict) as exc:
                return web.json_response(
                    {
                        "ok": False,
                        "error": str(exc),
                        "error_code": "hchat_attachment_rejected",
                    },
                    status=400,
                )
            try:
                request_id = await runtime.enqueue_api_text(
                    text,
                    source=source,
                    deliver_to_telegram=telegram_mirror,
                    request_metadata=session_metadata,
                    request_content=canonical_content,
                    idempotency_key=idempotency_key,
                )
            except Exception as exc:
                existing = await asyncio.to_thread(
                    self.session_store.find_run_by_idempotency,
                    session_id=resolved_session["session_id"],
                    owner_id=resolved_owner,
                    idempotency_key=idempotency_key,
                )
                if existing is None:
                    await asyncio.to_thread(
                        self.session_store.discard_unbound_attachments,
                        session_id=resolved_session["session_id"],
                        owner_id=resolved_owner,
                        attachment_ids=staged_attachment_ids,
                    )
                    return web.json_response(
                        {
                            "ok": False,
                            "error": str(exc),
                            "error_code": "hchat_attachment_enqueue_failed",
                        },
                        status=503,
                    )
                request_id = str(existing["request_id"])
            if not request_id:
                existing = await asyncio.to_thread(
                    self.session_store.find_run_by_idempotency,
                    session_id=resolved_session["session_id"],
                    owner_id=resolved_owner,
                    idempotency_key=idempotency_key,
                )
                if existing is None:
                    await asyncio.to_thread(
                        self.session_store.discard_unbound_attachments,
                        session_id=resolved_session["session_id"],
                        owner_id=resolved_owner,
                        attachment_ids=staged_attachment_ids,
                    )
                    return web.json_response(
                        {"ok": False, "error": "attachment request was not accepted"},
                        status=409,
                    )
                request_id = str(existing["request_id"])
            response_payload = {"ok": True, "request_id": request_id}
            try:
                run = self.session_store.get_run_by_request(
                    request_id,
                    owner_id=resolved_owner,
                    agent_id=agent_name,
                )
                response_payload.update(
                    {
                        "session_id": run["session_id"],
                        "run_id": run["run_id"],
                        "message_id": run["user_message_id"],
                    }
                )
            except SessionNotFound:
                pass
            return web.json_response(response_payload)
        if isinstance(attachment_spec, Mapping) or workzone_ref:
            if isinstance(attachment_spec, Mapping) and workzone_ref:
                return web.json_response(
                    {"ok": False, "error": "exactly one attachment source is required"},
                    status=400,
                )
            admission_started = False
            try:
                if isinstance(attachment_spec, Mapping):
                    media_payload, filename, declared_type = self._decode_tui_attachment(
                        attachment_spec
                    )
                else:
                    media_payload, filename, declared_type = self._resolve_workzone_attachment(
                        runtime, workzone_ref
                    )
                local_path, original_name = self._save_upload(
                    runtime, filename=filename, payload=media_payload
                )
                media_kind = self._classify_upload(
                    original_name,
                    declared_media_type="",
                    content_type=declared_type,
                )
                if is_steer_command_line(text):
                    try:
                        slash_result = await try_execute_slash_command_text(
                            runtime,
                            text,
                            source_channel=(
                                "tui" if source.casefold() == "tui" else "api_chat"
                            ),
                            session_metadata={
                                **session_metadata,
                                "_hashi_command_media": [
                                    {
                                        "local_path": str(local_path),
                                        "media_kind": media_kind,
                                        "filename": original_name,
                                        "mime_type": str(declared_type or ""),
                                    }
                                ],
                            },
                        )
                    except SteerCommandContractError as exc:
                        local_path.unlink(missing_ok=True)
                        return self._command_contract_rejection(exc)
                    if slash_result is not None:
                        slash_result["agent"] = agent_name
                        slash_result["slash_command"] = True
                        if not slash_result.get("ok"):
                            local_path.unlink(missing_ok=True)
                        status = 200 if slash_result.get("ok") else 400
                        return web.json_response(slash_result, status=status)
                    local_path.unlink(missing_ok=True)
                    return web.json_response(
                        {
                            "ok": False,
                            "error": "steer command is unavailable",
                            "error_code": "steer_unavailable",
                        },
                        status=400,
                    )
                admission_started = True
                request_id = await runtime.enqueue_api_media(
                    local_path=local_path,
                    media_kind=media_kind,
                    filename=original_name,
                    caption=text,
                    source=source,
                    deliver_to_telegram=telegram_mirror,
                    request_metadata=session_metadata,
                    idempotency_key=str(payload.get("idempotency_key") or "") or None,
                )
            except (OSError, TypeError, ValueError) as exc:
                if admission_started:
                    return self._chat_admission_failure_response(runtime, exc)
                return web.json_response(
                    {"ok": False, "error": str(exc), "error_code": "attachment_rejected"},
                    status=400,
                )
            except Exception as exc:
                return self._chat_admission_failure_response(runtime, exc)
            if not self._has_admission_request_id(request_id):
                return self._chat_admission_failure_response(runtime)
            response_payload = {"ok": True, "request_id": request_id}
            response_payload.update(self._chat_accepted_identity(
                request_id, owner_id=self._v1_owner_id(request), agent_id=agent_name,
            ))
            return web.json_response(response_payload)
        if re.match(r"^/forget(?:@[A-Za-z0-9_]+)?(?:\s|$)", text, re.IGNORECASE):
            denied = self._guard_agent_management_access(request, str(agent_name))
            if denied is not None:
                return denied
            session_metadata["_hashi_forget_authenticated"] = True
        denied = self._guard_config_transfer_text(request, str(agent_name), text)
        if denied is not None:
            return denied
        try:
            slash_result = await try_execute_slash_command_text(
                runtime,
                text,
                source_channel="tui" if source.casefold() == "tui" else "api_chat",
                session_metadata=session_metadata,
            )
        except SteerCommandContractError as exc:
            return self._command_contract_rejection(exc)
        if slash_result is not None:
            slash_result["agent"] = agent_name
            slash_result["slash_command"] = True
            status = 200 if slash_result.get("ok") else 400
            return web.json_response(slash_result, status=status)

        text_idempotency_key = (
            str(payload.get("idempotency_key") or "").strip() or None
        )
        try:
            request_id = await runtime.enqueue_api_text(
                text,
                source=source,
                deliver_to_telegram=telegram_mirror,
                request_metadata=session_metadata,
                idempotency_key=text_idempotency_key,
            )
        except Exception as exc:
            from orchestrator import runtime_transfer

            redirect = runtime_transfer.transfer_redirect_from_exception(exc)
            if redirect is None:
                return self._chat_admission_failure_response(runtime, exc)
            return self._transfer_redirect_response(
                runtime,
                source=source,
                session_metadata=session_metadata,
                idempotency_key=text_idempotency_key,
                request_fingerprint={
                    "kind": "text",
                    "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                },
                redirect=redirect,
            )
        if not self._has_admission_request_id(request_id):
            return self._chat_admission_failure_response(runtime)
        response_payload = {"ok": True, "request_id": request_id}
        response_payload.update(self._chat_accepted_identity(
            request_id, owner_id=self._v1_owner_id(request), agent_id=agent_name,
        ))
        return web.json_response(response_payload)

    async def handle_message_source_capabilities(self, _request):
        """Publish the single source-name contract used by admission validation."""

        return web.json_response(
            {
                "ok": True,
                "message_source": public_source_capabilities(),
                "private_authorization": (
                    public_private_authorization_capabilities()
                ),
            }
        )

    async def handle_hchat_exchange(self, request):
        payload = await request.json()
        to_agent = (payload.get("to_agent") or "").strip().lower()
        to_instance = (payload.get("to_instance") or "").strip().upper()
        from_agent = (payload.get("from_agent") or "").strip().lower()
        from_instance = (payload.get("from_instance") or "").strip().upper()
        text = (payload.get("text") or "").strip()
        reply_route = payload.get("reply_route")
        message_id = str(payload.get("message_id") or "").strip()
        originated_at = payload.get("originated_at")
        idempotency_key = str(payload.get("idempotency_key") or "").strip()
        conversation_id = str(payload.get("conversation_id") or "").strip()
        message_type = str(payload.get("message_type") or "agent_message").strip()
        in_reply_to = str(payload.get("in_reply_to") or "").strip()

        if (
            not to_agent
            or not to_instance
            or not from_agent
            or not from_instance
            or not text
            or not message_id
            or not originated_at
            or idempotency_key != f"hchat:{message_id}"
        ):
            return web.json_response(
                {"ok": False, "error": "missing required fields"}, status=400
            )

        local_instance = str(
            getattr(self.global_config, "instance_id", None) or "HASHI"
        ).upper()

        if to_instance == local_instance:
            gate_result = self._enterprise_channel_gate().check_ingress(
                "hchat",
                actor_id=from_agent,
                agent_id=to_agent,
                audit_context={
                    "from_agent": from_agent,
                    "from_instance": from_instance,
                    "to_agent": to_agent,
                    "to_instance": to_instance,
                    "exchange": True,
                },
            )
            if not gate_result.allowed:
                return web.json_response(
                    {
                        "ok": False,
                        "error": f"hchat ingress denied: {gate_result.reason}",
                    },
                    status=403,
                )
            # Target is this instance: deliver directly to avoid blocking the event loop
            # with a synchronous HTTP self-call (which would deadlock for 10s and cause
            # the sender to fall back to Remote, resulting in duplicate delivery).
            runtime_map = self._runtime_map()
            runtime = runtime_map.get(to_agent)
            if runtime is None:
                from orchestrator.agent_move.service import moved_agent_destination

                moved = moved_agent_destination(self.config_path.parent, to_agent)
                if moved:
                    return web.json_response(
                        {
                            "ok": False,
                            "error": (
                                f"agent '{to_agent}' moved to {moved['address']}; "
                                "refresh the Agent directory"
                            ),
                            "error_code": "agent_moved",
                            "moved_to": moved["address"],
                        },
                        status=410,
                    )
                return web.json_response(
                    {
                        "ok": False,
                        "error": f"agent '{to_agent}' not found on {local_instance}",
                    },
                    status=404,
                )
            from tools.hchat_send import format_hchat_message

            message_text = (
                text
                if message_type.casefold() == "delivery_status"
                else format_hchat_message(from_agent, from_instance, text)
            )
            if reply_route and isinstance(reply_route, dict):
                self._learn_reply_route(message_text, reply_route)
            if message_type.casefold() == "delivery_status":
                from orchestrator.hchat_delivery_status import (
                    decode_delivery_status,
                    delivery_status_display_text,
                    delivery_status_matches_outbound_correlation,
                    delivery_status_message_id,
                )
                from orchestrator.hchat_freshness_gate import _resolve_hchat_owner
                from orchestrator.message_freshness import parse_rfc3339_utc
                from remote.protocol_outbound import get_outbound_correlation

                try:
                    status_notice = decode_delivery_status(message_text)
                except ValueError as exc:
                    return web.json_response(
                        {"ok": False, "error": str(exc)}, status=400
                    )
                if (
                    status_notice is None
                    or not conversation_id
                    or not in_reply_to
                    or parse_rfc3339_utc(str(originated_at or "")) is None
                    or status_notice["original_message_id"] != in_reply_to
                    or message_id
                    != delivery_status_message_id(
                        in_reply_to,
                        status_notice["state"],
                    )
                ):
                    return web.json_response(
                        {
                            "ok": False,
                            "error": "invalid HChat delivery status identity",
                        },
                        status=400,
                    )
                correlation = get_outbound_correlation(
                    in_reply_to,
                    local_instance=local_instance,
                )
                if not delivery_status_matches_outbound_correlation(
                    correlation,
                    conversation_id=conversation_id,
                    from_instance=from_instance,
                    from_agent=from_agent,
                    to_instance=to_instance,
                    to_agent=to_agent,
                ):
                    return web.json_response(
                        {
                            "ok": False,
                            "error": (
                                "HChat delivery status does not match a local "
                                "outbound message"
                            ),
                        },
                        status=409,
                    )
                owner_id = _resolve_hchat_owner(
                    self.session_store,
                    to_agent=to_agent,
                )
                session = self.session_store.resolve_primary_session(
                    owner_id=owner_id,
                    agent_id=to_agent,
                    establish=True,
                )
                displayed = self.session_store.append_presentation_message(
                    session_id=session["session_id"],
                    owner_id=owner_id,
                    agent_id=to_agent,
                    role="assistant",
                    text=delivery_status_display_text(status_notice),
                    source="hchat-status",
                    idempotency_key=f"hchat-status:{message_id}",
                    presentation_channel="hchat-status",
                    history_eligible=False,
                    message_context={
                        "system_exchange": True,
                        "system_exchange_kind": "status",
                        "system_exchange_terminal": True,
                        "hchat_message_id": message_id,
                        "hchat_original_message_id": status_notice[
                            "original_message_id"
                        ],
                        "hchat_delivery_status": status_notice["state"],
                        "hchat_from_agent": from_agent,
                        "hchat_from_instance": from_instance,
                    },
                )
                return web.json_response(
                    {
                        "ok": True,
                        "relayed": True,
                        "exchange": True,
                        "state": "displayed",
                        "delivery_status": status_notice["state"],
                        "session_id": session["session_id"],
                        "message_id": displayed["message_id"],
                    }
                )
            from orchestrator.hchat_freshness_gate import is_hchat_terminal_reply
            from orchestrator.hchat_reply_policy import (
                local_reply_policy_for,
                normalize_reply_policy,
                wire_reply_policy,
            )

            is_reply = is_hchat_terminal_reply(message_type, text)
            if is_reply:
                # This is the fallback entry used when the protocol route is
                # unavailable.  It applies the same rule as every other
                # transport: our own send record decides what the answer means,
                # never a field carried by the answer itself.
                reply_policy = local_reply_policy_for(
                    in_reply_to,
                    local_instance=local_instance,
                    conversation_id=conversation_id,
                    from_instance=from_instance,
                    from_agent=from_agent,
                    to_agent=to_agent,
                )
            else:
                reply_policy = normalize_reply_policy(payload.get("reply_policy"))
            hchat_metadata = {
                HCHAT_CONTEXT_METADATA_KEY: {
                    "from_agent": from_agent,
                    "from_instance": from_instance,
                    "to_agent": to_agent,
                    "to_instance": to_instance,
                    "sender_assurance": "declared",
                    "network_authentication": "not_verified",
                    "relay_chain": [local_instance],
                    "message_id": message_id,
                    "originated_at": originated_at,
                    "message_type": message_type,
                    "conversation_id": conversation_id,
                    "in_reply_to": in_reply_to,
                    **(
                        {"reply_policy": wire_reply_policy(reply_policy)}
                        if wire_reply_policy(reply_policy)
                        else {}
                    ),
                }
            }
            from orchestrator import runtime_debug_reporting

            # Our own automatic debug report arriving as an inbound turn:
            # record the fact from the received body so the terminal filter
            # never answers a report with another report.
            runtime_debug_reporting.record_automatic_report_metadata(
                hchat_metadata, message_text
            )
            from orchestrator.hchat_freshness_gate import (
                _resolve_hchat_owner,
                check_hchat_freshness_and_register,
            )

            is_fresh, confirmation = check_hchat_freshness_and_register(
                store=self.session_store,
                originated_at=originated_at,
                is_remote=True,
                to_agent=to_agent,
                from_agent=from_agent,
                from_instance=from_instance,
                message_id=message_id,
                text=message_text,
                is_reply=is_reply,
                transport="workbench_exchange",
                connector_id="hchat_workbench_exchange",
                idempotency_key=idempotency_key,
                canonical_text=text,
                payload_to_execute={
                    "runtime_payload": {
                        "text": message_text,
                        "source": "hchat",
                        "request_metadata": hchat_metadata,
                        "idempotency_key": idempotency_key,
                    },
                    "status_notification": {
                        "to_agent": from_agent,
                        "target_instance": from_instance,
                        "from_agent": to_agent,
                        "source_instance": to_instance,
                        "conversation_id": str(
                            payload.get("conversation_id") or ""
                        ).strip(),
                    },
                    # A delayed confirmation releases the decision this sender
                    # already made, not a fresh guess at release time.
                    "reply_policy": reply_policy,
                },
            )
            if confirmation is not None:
                self._hchat_status_recovery_event.set()
            if not is_fresh and confirmation is not None:
                confirmation_state = str(confirmation.get("state") or "")
                waiting = confirmation_state in {
                    "awaiting_confirmation",
                    "confirming",
                }
                accepted = confirmation_state == "confirmed"
                return web.json_response(
                    {
                        "ok": True,
                        "relayed": True,
                        "exchange": True,
                        "accepted": accepted,
                        "state": confirmation_state,
                        "confirmation_required": waiting,
                        "confirmation_id": confirmation["confirmation_id"],
                        **(
                            {"run_id": confirmation.get("run_id")}
                            if accepted and confirmation.get("run_id")
                            else {}
                        ),
                    },
                    status=202 if waiting else 200,
                    headers={"Cache-Control": "no-store"},
                )
            if is_reply:
                from orchestrator.hchat_reply_policy import (
                    ACT_ON_REPLY_INSTRUCTION,
                    REPLY_POLICY_ACT_ON_REPLY,
                )

                if reply_policy == REPLY_POLICY_ACT_ON_REPLY:
                    act_metadata = dict(hchat_metadata)
                    act_metadata["hchat_act_on_reply"] = True
                    request_id = await runtime.enqueue_api_text(
                        f"{ACT_ON_REPLY_INSTRUCTION}\n\n{text}",
                        source="hchat",
                        request_metadata=act_metadata,
                        idempotency_key=idempotency_key,
                    )
                    return web.json_response(
                        {
                            "ok": bool(request_id),
                            "relayed": True,
                            "exchange": True,
                            "accepted": bool(request_id),
                            "state": "queued" if request_id else "rejected",
                            "request_id": request_id,
                            "act_on_reply": True,
                        },
                        status=200 if request_id else 409,
                    )
                owner_id = _resolve_hchat_owner(
                    self.session_store,
                    to_agent=to_agent,
                )
                session = self.session_store.resolve_primary_session(
                    owner_id=owner_id,
                    agent_id=to_agent,
                    establish=True,
                )
                displayed = self.session_store.append_presentation_message(
                    session_id=session["session_id"],
                    owner_id=owner_id,
                    agent_id=to_agent,
                    role="assistant",
                    text=text,
                    source="hchat-reply",
                    idempotency_key=f"hchat-display:{message_id}",
                    presentation_channel="hchat-reply",
                    history_eligible=True,
                    message_context={
                        "system_exchange": True,
                        "system_exchange_kind": "reply",
                        "system_exchange_terminal": True,
                        "hchat_message_id": message_id,
                        "hchat_from_agent": from_agent,
                        "hchat_from_instance": from_instance,
                        "hchat_reply_archived": True,
                    },
                )
                return web.json_response(
                    {
                        "ok": True,
                        "relayed": True,
                        "exchange": True,
                        "state": "displayed",
                        "session_id": session["session_id"],
                        "message_id": displayed["message_id"],
                    }
                )
            evidence = seal_connector_evidence(
                self.config_path.parent, claims=hchat_metadata, prompt=message_text
            )
            if evidence is not None:
                hchat_metadata[CONNECTOR_EVIDENCE_METADATA_KEY] = evidence
            elif wire_reply_policy(reply_policy):
                return web.json_response(
                    {"ok": False, "error": "HChat reply policy could not be handed to the Agent"},
                    status=503,
                )
            request_id = await runtime.enqueue_api_text(
                message_text,
                source="hchat",
                request_metadata=hchat_metadata,
                idempotency_key=idempotency_key,
            )
            return web.json_response(
                {
                    "ok": bool(request_id),
                    "relayed": True,
                    "exchange": True,
                    "state": "queued" if request_id else "rejected",
                    "request_id": request_id,
                },
                status=200 if request_id else 409,
            )

        gate_result = self._enterprise_channel_gate().check_egress(
            "hchat",
            actor_id=from_agent,
            agent_id=from_agent,
            audit_context={
                "from_agent": from_agent,
                "from_instance": from_instance,
                "to_agent": to_agent,
                "to_instance": to_instance,
                "exchange": True,
            },
        )
        if not gate_result.allowed:
            return web.json_response(
                {"ok": False, "error": f"hchat egress denied: {gate_result.reason}"},
                status=403,
            )

        # Target is a different instance: relay via send_hchat
        try:
            from orchestrator.hchat_reply_policy import wire_reply_policy
            from tools.hchat_send import send_hchat

            ok = send_hchat(
                to_agent,
                from_agent,
                text,
                target_instance=to_instance,
                source_instance=from_instance,
                reply_route_override=reply_route
                if isinstance(reply_route, dict)
                else None,
                message_id=message_id,
                conversation_id=conversation_id,
                message_type=message_type,
                in_reply_to=in_reply_to,
                originated_at=originated_at,
                idempotency_key=idempotency_key,
                reply_policy=wire_reply_policy(payload.get("reply_policy")),
            )
            if ok:
                return web.json_response(
                    {"ok": True, "relayed": True, "exchange": True}
                )
            return web.json_response(
                {"ok": False, "error": "exchange delivery failed"}, status=502
            )
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def handle_browser_chat_send(self, request):
        payload = await request.json()
        runtime_map = self._runtime_map()

        agent_name = (payload.get("agent") or payload.get("agentId") or "").strip()
        text = (payload.get("text") or "").strip()
        source = (payload.get("source") or "browser-api").strip()
        runtime = runtime_map.get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        if not text:
            return web.json_response(
                {"ok": False, "error": "text is required"}, status=400
            )

        loop = asyncio.get_running_loop()
        completion_future = loop.create_future()

        async def _listener(result: dict) -> None:
            if completion_future.done():
                return
            completion_future.set_result(result)

        request_id = await runtime.enqueue_api_text(
            text,
            source=source,
            deliver_to_telegram=True,
        )
        if request_id is None:
            return web.json_response(
                {"ok": False, "error": "failed to enqueue browser request"}, status=500
            )

        runtime.register_request_listener(request_id, _listener)

        result = await completion_future

        response_payload = {
            "ok": bool(result.get("success")),
            "request_id": request_id,
            "status": "completed" if result.get("success") else "failed",
            "text": result.get("text"),
            "error": result.get("error"),
            "source": result.get("source") or source,
            "summary": result.get("summary"),
        }
        return web.json_response(
            response_payload, status=200 if response_payload["ok"] else 502
        )

    async def handle_bridge_message(self, request):
        self._refresh_bridge_router()
        try:
            payload = await request.json()
            result = await self.bridge_router.send_message(payload)
            return web.json_response(result)
        except PermissionError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=403)
        except ValueError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        except RuntimeError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=409)

    async def handle_bridge_reply(self, request):
        self._refresh_bridge_router()
        try:
            payload = await request.json()
            result = await self.bridge_router.submit_reply(payload)
            return web.json_response(result)
        except PermissionError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=403)
        except ValueError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)

    def _validate_transfer_payload(self, payload: dict) -> dict:
        required = [
            "transfer_id",
            "source_agent",
            "source_instance",
            "target_agent",
            "target_instance",
            "created_at",
            "recent_context_block",
            "last_user_message",
            "last_assistant_message",
        ]
        missing = [key for key in required if not str(payload.get(key) or "").strip()]
        if missing:
            raise ValueError(f"missing transfer fields: {', '.join(missing)}")
        mode = str(payload.get("mode") or "transfer").strip().lower()
        if mode not in {"transfer", "fork"}:
            raise ValueError("mode must be transfer or fork")
        return {
            "transfer_id": str(payload["transfer_id"]).strip(),
            "mode": mode,
            "source_agent": str(payload["source_agent"]).strip(),
            "source_instance": str(payload["source_instance"]).strip(),
            "target_agent": str(payload["target_agent"]).strip(),
            "target_instance": str(payload["target_instance"]).strip(),
            "created_at": str(payload["created_at"]).strip(),
            "exchange_count": int(payload.get("exchange_count") or 0),
            "word_count": int(payload.get("word_count") or 0),
            "recent_context_block": str(payload["recent_context_block"]).strip(),
            "recent_rounds": payload.get("recent_rounds")
            if isinstance(payload.get("recent_rounds"), list)
            else [],
            "last_user_message": str(payload["last_user_message"]).strip(),
            "last_assistant_message": str(payload["last_assistant_message"]).strip(),
            "source_runtime": payload.get("source_runtime")
            if isinstance(payload.get("source_runtime"), dict)
            else {},
            "source_workspace_dir": str(
                payload.get("source_workspace_dir") or ""
            ).strip(),
            "source_transcript_path": str(
                payload.get("source_transcript_path") or ""
            ).strip(),
            "transfer_guidance": payload.get("transfer_guidance")
            if isinstance(payload.get("transfer_guidance"), dict)
            else {},
            "task_state": payload.get("task_state")
            if isinstance(payload.get("task_state"), dict)
            else {},
            "handoff_summary": str(payload.get("handoff_summary") or "").strip(),
            "memory_files": payload.get("memory_files")
            if isinstance(payload.get("memory_files"), dict)
            else {},
        }

    def _accept_prefix_for_mode(self, mode: str) -> str:
        return (
            self.FORK_ACCEPT_PREFIX if mode == "fork" else self.TRANSFER_ACCEPT_PREFIX
        )

    def _build_transfer_prompt(self, package: dict) -> str:
        mode = str(package.get("mode") or "transfer").strip().lower()
        action_label = "fork" if mode == "fork" else "transfer"
        intro = (
            "SYSTEM: This is a bridge-managed fork.\n"
            "You are receiving a parallel context branch. The source session remains active.\n"
            if mode == "fork"
            else "SYSTEM: This is a bridge-managed transfer.\n"
        )
        guidance = package.get("transfer_guidance") or {}
        task_state = package.get("task_state") or {}
        memory_files = package.get("memory_files") or {}
        memory_sections = []
        for name in ("project.md", "decisions.md", "tasks.md"):
            text = str(memory_files.get(name) or "").strip()
            if text:
                memory_sections.append(f"[{name}]\n{text}")
        memory_block = "\n\n".join(memory_sections).strip()
        handoff_summary = str(package.get("handoff_summary") or "").strip()
        return (
            intro
            + f"You are NOT {package['source_agent']}. Do not imitate that agent's identity, persona, or relationship style.\n"
            "Keep your own identity, permissions, and system instructions.\n\n"
            f"Continue the {action_label}ed work using the operational context below.\n\n"
            "--- TRANSFER METADATA ---\n"
            f"Mode: {mode}\n"
            f"Transfer ID: {package['transfer_id']}\n"
            f"From: {package['source_agent']}@{package['source_instance']}\n"
            f"To: {package['target_agent']}@{package['target_instance']}\n"
            f"Created at: {package['created_at']}\n"
            f"Recent exchanges captured: {package['exchange_count']}\n"
            f"Recent words captured: {package['word_count']}\n\n"
            "--- CONTEXT WEIGHTING RULES ---\n"
            f"- {guidance.get('recent_turn_weighting') or 'Prefer the newest exchanges for current intent, task state, and next actions.'}\n"
            f"- {guidance.get('older_turn_weighting') or 'Treat older exchanges as background only.'}\n"
            f"- {guidance.get('conflict_rule') or 'If there is any conflict, prefer the newer context.'}\n\n"
            "--- STRUCTURED TASK STATE ---\n"
            f"Latest user request: {task_state.get('latest_user_request') or package['last_user_message']}\n"
            f"Latest source reply: {task_state.get('latest_source_reply') or package['last_assistant_message']}\n"
            f"Recent exchange count retained: {task_state.get('recent_exchange_count') or package['exchange_count']}\n"
            f"Memory files available: {', '.join(task_state.get('memory_files_available') or []) or 'none'}\n\n"
            "--- HANDOFF SUMMARY ---\n"
            f"{handoff_summary or 'No handoff summary was available.'}\n\n"
            "--- MEMORY FILE CONTEXT ---\n"
            f"{memory_block or 'No project/decision/task memory files were available.'}\n\n"
            "--- CONTINUITY CONTEXT ---\n"
            "Last user message:\n"
            f"{package['last_user_message']}\n\n"
            "Last assistant message from source:\n"
            f"{package['last_assistant_message']}\n\n"
            f"{package['recent_context_block']}\n\n"
            "--- REQUIRED FIRST RESPONSE ---\n"
            f"Start your first reply with: {self._accept_prefix_for_mode(mode)}{package['transfer_id']}\n"
            "Then, in your own voice:\n"
            "1. State what task is currently in progress.\n"
            "2. Continue directly from the next unfinished step.\n"
            "3. Do not ask the user to restate context unless a critical field is missing."
        )

    async def _notify_transfer_chat(
        self, runtime, text: str, *, purpose: str
    ) -> dict[str, Any]:
        if not getattr(runtime, "telegram_connected", False):
            runtime.logger.warning(
                "Transfer system notification not delivered because Telegram is disconnected.",
                extra={"purpose": purpose},
            )
            return {"delivered": False, "reason": "telegram_disconnected", "chunks": 0}
        try:
            _, chunk_count = await runtime.send_long_message(
                chat_id=runtime._primary_chat_id(),
                text=text,
                request_id=f"transfer-{uuid4().hex[:8]}",
                purpose=purpose,
            )
            return {
                "delivered": chunk_count > 0,
                "reason": "sent" if chunk_count > 0 else "telegram_send_skipped",
                "chunks": chunk_count,
            }
        except Exception:
            runtime.logger.warning(
                "Failed to deliver transfer system notification.", exc_info=True
            )
            return {"delivered": False, "reason": "send_exception", "chunks": 0}

    def _classify_transfer_ack(
        self, transfer_id: str, result: dict[str, Any], *, mode: str = "transfer"
    ) -> dict[str, Any]:
        if not result.get("success"):
            return {
                "ok": False,
                "error": result.get("error") or "transfer bootstrap failed",
            }
        raw_text = str(result.get("text") or "").strip()
        if not raw_text:
            return {
                "ok": False,
                "error": "target completed transfer bootstrap without a visible reply",
            }
        expected = f"{self._accept_prefix_for_mode(mode)}{transfer_id}"
        if raw_text.startswith(expected):
            return {"ok": True, "raw_text": raw_text, "ack_mode": "explicit"}
        return {"ok": True, "raw_text": raw_text, "ack_mode": "implicit"}

    def _finalize_transfer_status(
        self, *notifications: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        names = ("incoming", "accepted")
        projected: dict[str, Any] = {}
        delivered_count = 0
        for index, name in enumerate(names):
            note = notifications[index] if index < len(notifications) else {}
            delivered = note.get("delivered") is True
            if delivered:
                delivered_count += 1
            try:
                chunks = max(0, int(note.get("chunks") or 0))
            except (TypeError, ValueError):
                chunks = 0
            projected[name] = {
                "delivered": delivered,
                "reason": str(note.get("reason") or "").strip(),
                "chunks": chunks,
            }
        if delivered_count == len(names):
            notification_status = "delivered"
        elif delivered_count:
            notification_status = "partial"
        else:
            notification_status = "not_delivered"
        return "accepted", {
            "channel": "telegram",
            "status": notification_status,
            **projected,
        }

    async def handle_bridge_transfer(self, request):
        return await self._handle_bridge_handoff(request, mode="transfer")

    async def handle_bridge_fork(self, request):
        return await self._handle_bridge_handoff(request, mode="fork")

    async def _handle_bridge_handoff(self, request, *, mode: str):
        payload = await request.json()
        payload["mode"] = mode
        try:
            package = self._validate_transfer_payload(payload)
        except ValueError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)

        current_instance = str(
            getattr(self.global_config, "instance_id", None) or "HASHI"
        ).upper()
        if str(package["target_instance"]).upper() != str(current_instance).upper():
            return web.json_response(
                {
                    "ok": False,
                    "error": f"target instance mismatch: this endpoint is {current_instance}",
                },
                status=409,
            )
        runtime = self._runtime_map().get(package["target_agent"])
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "target agent not found"}, status=404
            )
        if (
            package["source_agent"] == package["target_agent"]
            and package["source_instance"] == package["target_instance"]
        ):
            return web.json_response(
                {"ok": False, "error": f"cannot {mode} to the same agent"}, status=400
            )
        if not getattr(runtime, "startup_success", False):
            return web.json_response(
                {"ok": False, "error": "target runtime is offline"}, status=409
            )
        if (
            mode == "transfer"
            and getattr(runtime, "has_active_transfer", None)
            and runtime.has_active_transfer()
        ):
            return web.json_response(
                {"ok": False, "error": "target already has an active transfer"},
                status=409,
            )

        transfer_id = package["transfer_id"]
        self.transfer_store.create_transfer(package, status="received")
        self.transfer_store.append_event(
            transfer_id, "received", {"target_agent": package["target_agent"]}
        )
        incoming_notice = await self._notify_transfer_chat(
            runtime,
            (
                f"Incoming {'fork' if mode == 'fork' else 'transfer'} received from "
                f"{package['source_agent']}@{package['source_instance']}.\n"
                f"{'Fork' if mode == 'fork' else 'Transfer'} ID: {transfer_id}"
            ),
            purpose=f"{mode}-incoming",
        )
        self.transfer_store.append_event(
            transfer_id, "incoming_notice", incoming_notice
        )
        bridge_prompt = self._build_transfer_prompt(package)
        try:
            request_id = await runtime.enqueue_api_text(
                bridge_prompt,
                source=f"bridge-{mode}:{transfer_id}",
                deliver_to_telegram=True,
            )
        except Exception as exc:
            # The Worker may have durably admitted the Run before its RPC
            # response was interrupted.  Preserve the target receipt and make
            # the ambiguity explicit; never rewrite it as a definite failure
            # or retry the mutating enqueue here.
            error_text = f"{type(exc).__name__}: {exc}"
            self.transfer_store.update_transfer(
                transfer_id,
                status="received",
                error_code="enqueue_outcome_unknown",
                error_text=error_text,
            )
            self.transfer_store.append_event(
                transfer_id,
                "enqueue_outcome_unknown",
                {"error_type": type(exc).__name__, "error": str(exc)},
            )
            return web.json_response(
                {
                    "ok": False,
                    "error": "target enqueue outcome is unknown",
                    "error_code": "enqueue_outcome_unknown",
                    "transfer_id": transfer_id,
                },
                status=503,
            )
        if request_id is None:
            self.transfer_store.update_transfer(
                transfer_id,
                status="failed",
                error_code="enqueue_failed",
                error_text=f"failed to enqueue {mode} request on target",
            )
            self.transfer_store.append_event(
                transfer_id, "failed", {"reason": "enqueue_failed"}
            )
            await self._notify_transfer_chat(
                runtime,
                (
                    f"{'Fork' if mode == 'fork' else 'Transfer'} failed before enqueue.\n"
                    f"{'Fork' if mode == 'fork' else 'Transfer'} ID: {transfer_id}"
                ),
                purpose=f"{mode}-failed",
            )
            return web.json_response(
                {"ok": False, "error": f"failed to enqueue {mode} request on target"},
                status=409,
            )

        self.transfer_store.update_transfer(
            transfer_id, status="queued_on_target", request_id=request_id
        )
        self.transfer_store.append_event(
            transfer_id, "queued_on_target", {"request_id": request_id}
        )
        loop = asyncio.get_running_loop()
        ack_future = loop.create_future()

        async def _listener(result: dict) -> None:
            if ack_future.done():
                return
            ack_future.set_result(
                self._classify_transfer_ack(transfer_id, result, mode=mode)
            )

        runtime.register_request_listener(request_id, _listener)
        ack_result = await ack_future

        if not ack_result.get("ok"):
            error_text = str(ack_result.get("error") or f"{mode} failed")
            self.transfer_store.update_transfer(
                transfer_id,
                status="failed",
                error_code="target_ack_failed",
                error_text=error_text,
            )
            self.transfer_store.append_event(
                transfer_id, "failed", {"reason": error_text}
            )
            await self._notify_transfer_chat(
                runtime,
                (
                    f"{'Fork' if mode == 'fork' else 'Transfer'} failed.\n"
                    f"{'Fork' if mode == 'fork' else 'Transfer'} ID: {transfer_id}\n"
                    f"Reason: {error_text}"
                ),
                purpose=f"{mode}-failed",
            )
            return web.json_response(
                {"ok": False, "error": error_text, "transfer_id": transfer_id},
                status=409,
            )

        ack_text = str(ack_result.get("raw_text") or "")
        ack_mode = str(ack_result.get("ack_mode") or "explicit")
        accepted_notice = await self._notify_transfer_chat(
            runtime,
            (
                f"{'Fork' if mode == 'fork' else 'Transfer'} accepted from "
                f"{package['source_agent']}@{package['source_instance']}.\n"
                f"{'Fork' if mode == 'fork' else 'Transfer'} ID: {transfer_id}"
            ),
            purpose=f"{mode}-accepted",
        )
        self.transfer_store.append_event(
            transfer_id, "accepted_notice", accepted_notice
        )
        final_status, telegram_notification = self._finalize_transfer_status(
            incoming_notice, accepted_notice
        )
        self.transfer_store.update_transfer(
            transfer_id, status=final_status, ack_text=ack_text
        )
        self.transfer_store.append_event(
            transfer_id,
            "accepted",
            {
                "request_id": request_id,
                "ack_mode": ack_mode,
                "telegram_notification": telegram_notification,
            },
        )
        return web.json_response(
            {
                "ok": True,
                "transfer_id": transfer_id,
                "request_id": request_id,
                "status": final_status,
                "ack_mode": ack_mode,
                "telegram_notification": telegram_notification,
            }
        )

    async def handle_bridge_cos(self, request):
        """Handle cross-instance Chief of Staff query. Routes to Lily for precedent-based decision support."""
        payload = await request.json()
        question = str(payload.get("question") or "").strip()
        from_agent = str(payload.get("from_agent") or "").strip()
        if not question or not from_agent:
            return web.json_response(
                {"ok": False, "error": "question and from_agent required"}, status=400
            )

        lily_runtime = self._runtime_map().get("lily")
        if lily_runtime is None or not getattr(lily_runtime, "startup_success", False):
            return web.json_response(
                {"ok": False, "error": "lily is offline", "reason": "lily_offline"},
                status=503,
            )

        cos_result = await lily_runtime.cos_query(question)
        return web.json_response(
            {"ok": cos_result.get("answered", False), **cos_result}
        )

    async def handle_bridge_transfer_get(self, request):
        transfer_id = request.match_info["transfer_id"]
        record = self.transfer_store.get_transfer(transfer_id)
        if record is None:
            return web.json_response(
                {"ok": False, "error": "transfer not found"}, status=404
            )
        return web.json_response({"ok": True, "transfer": record})

    async def handle_bridge_spawn(self, request):
        return web.json_response(
            {
                "ok": False,
                "error": "spawn is reserved for a later phase and is not implemented in Phase 1",
            },
            status=501,
        )

    async def handle_bridge_thread(self, request):
        self._refresh_bridge_router()
        thread_id = request.match_info["thread_id"]
        thread = self.bridge_router.get_thread(thread_id)
        if thread is None:
            return web.json_response(
                {"ok": False, "error": "thread not found"}, status=404
            )
        return web.json_response({"ok": True, "thread": thread})

    async def handle_bridge_message_get(self, request):
        self._refresh_bridge_router()
        message_id = request.match_info["message_id"]
        message = self.bridge_router.get_message(message_id)
        if message is None:
            return web.json_response(
                {"ok": False, "error": "message not found"}, status=404
            )
        return web.json_response({"ok": True, "message": message})

    async def handle_bridge_capabilities(self, request):
        self._refresh_bridge_router()
        agent_name = request.match_info["agent"]
        capability = self.bridge_router.get_capability(agent_name)
        if capability is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        return web.json_response({"ok": True, "capability": capability})

    async def handle_admin_commands(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )

        name = request.match_info["name"]
        runtime = self._runtime_map().get(name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        commands = list(supported_commands(runtime))
        # ``supported_commands`` is this Agent's handler registry: what it could
        # dispatch *if* policy allowed.  A caller that has to choose which Agent
        # carries an instance command needs the other fact, or it hands the
        # command to an Agent whose own policy will refuse it.  Both are
        # reported; the evaluated list is omitted when nothing authoritative
        # can be said, so the caller falls back to the registry instead of
        # treating silence as a refusal.
        from orchestrator.command_scopes import resolve_agent_availability

        payload: dict[str, object] = {
            "ok": True,
            "agent": name,
            "commands": commands,
        }
        available = resolve_agent_availability(runtime)
        if available is not None:
            payload["available"] = [item for item in commands if available(item)]
        return web.json_response(payload)

    async def handle_admin_command(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )

        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return web.json_response(
                {"ok": False, "error": "not authenticated"}, status=401
            )
        payload = await request.json()
        agent_name = payload.get("agent") or payload.get("agentId")
        command = payload.get("command") or ""
        if not isinstance(command, str):
            command = ""
        elif not is_sys_command_line(command) and not is_steer_command_line(command):
            command = command.strip()
        chat_id = payload.get("chat_id")
        try:
            panel_scope = declared_panel_scope(payload)
        except ValueError:
            return web.json_response(
                {
                    "ok": False,
                    "error": "command panel scope is invalid",
                    "error_code": "command_panel_scope_invalid",
                },
                status=400,
            )

        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        if not command.strip():
            return web.json_response(
                {"ok": False, "error": "command is required"}, status=400
            )
        if panel_scope is not None:
            # A declared panel is a boundary, not a hint: refuse before the
            # command reaches the executor, exactly like the typed Session
            # boundary does for the v1 API.
            refusal = panel_scope_refusal(panel_scope, command, agent_name)
            if refusal is not None:
                return web.json_response(
                    {
                        "ok": False,
                        "error": refusal,
                        "error_code": refusal,
                        "panel_scope": panel_scope,
                    },
                    status=400,
                )

        from orchestrator.command_interaction_transport import is_forget_interaction
        forget_command = bool(re.match(r"^/?forget(?:@[A-Za-z0-9_]+)?(?:\s|$)", command, re.IGNORECASE)) or is_forget_interaction(command)
        if forget_command:
            denied = self._guard_agent_management_access(request, str(agent_name))
            if denied is not None:
                return denied
        result = None
        if getattr(self, "permission_control", None) is not None:
            from orchestrator.permissions.frontend_binding import try_permission_command

            result = await try_permission_command(
                self, request, runtime, command, owner_id=owner_id,
            )
        if result is None:
            result = await execute_local_command(
                runtime,
                command,
                chat_id=chat_id,
                session_metadata={
                    "connector_id": "backend_api",
                    "fc_compatibility_adapter_id": "backend_api.admin_command",
                    "_hashi_owner_id": owner_id,
                    **({"_hashi_forget_authenticated": True} if forget_command else {}),
                    # Only the encoded transport path needs it downstream: it is
                    # judged there, on the decoded command and the Session's own
                    # Agent.
                    **({"_hashi_panel_scope": panel_scope} if panel_scope else {}),
                },
            )
        status = 200 if result.get("ok") else 400
        result["agent"] = agent_name
        return web.json_response(result, status=status)

    async def handle_agent_command(self, request):
        """Handle /api/agents/{name}/command - simpler endpoint for frontend."""
        agent_name = request.match_info.get("name")
        payload = await request.json()
        command = payload.get("command") or ""
        if not isinstance(command, str):
            command = ""
        elif not is_sys_command_line(command) and not is_steer_command_line(command):
            command = command.strip()
        owner_id = self._v1_owner_id(request)
        if owner_id is None:
            return web.json_response(
                {"ok": False, "error": "not authenticated"}, status=401
            )
        try:
            panel_scope = declared_panel_scope(payload)
        except ValueError:
            return web.json_response(
                {
                    "ok": False,
                    "error": "command panel scope is invalid",
                    "error_code": "command_panel_scope_invalid",
                },
                status=400,
            )

        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        if not command.strip():
            return web.json_response(
                {"ok": False, "error": "command is required"}, status=400
            )
        if panel_scope is not None:
            refusal = panel_scope_refusal(panel_scope, command, agent_name)
            if refusal is not None:
                return web.json_response(
                    {
                        "ok": False,
                        "error": refusal,
                        "error_code": refusal,
                        "panel_scope": panel_scope,
                    },
                    status=400,
                )

        from orchestrator.command_interaction_transport import is_forget_interaction
        forget_command = bool(re.match(r"^/?forget(?:@[A-Za-z0-9_]+)?(?:\s|$)", command, re.IGNORECASE)) or is_forget_interaction(command)
        if forget_command:
            denied = self._guard_agent_management_access(request, str(agent_name))
            if denied is not None:
                return denied
        result = None
        if getattr(self, "permission_control", None) is not None:
            from orchestrator.permissions.frontend_binding import try_permission_command

            result = await try_permission_command(
                self, request, runtime, command, owner_id=owner_id,
            )
        if result is None:
            result = await execute_local_command(
                runtime,
                command,
                session_metadata={
                    "connector_id": "backend_api",
                    "fc_compatibility_adapter_id": "backend_api.agent_command",
                    "_hashi_owner_id": owner_id,
                    **({"_hashi_forget_authenticated": True} if forget_command else {}),
                    **({"_hashi_panel_scope": panel_scope} if panel_scope else {}),
                },
            )
        status_code = 200 if result.get("ok") else 400
        result["agent"] = agent_name
        return web.json_response(result, status=status_code)

    def _task_scheduler(self):
        kernel = getattr(self.orchestrator, "kernel", None)
        return getattr(self.orchestrator, "scheduler", None) or getattr(
            kernel, "scheduler", None
        )

    @staticmethod
    def _scheduler_job_kind_from_summary(summary: str) -> tuple[str, str]:
        value = str(summary or "").strip()
        for label, kind in (
            ("Cron Task [", "cron"),
            ("Cron Recovery [", "cron"),
            ("Heartbeat Task [", "heartbeat"),
            ("Heartbeat Recovery [", "heartbeat"),
            ("Nudge Task [", "nudge"),
        ):
            if value.startswith(label) and value.endswith("]"):
                return kind, value[len(label) : -1]
        return "", ""

    @staticmethod
    def _scheduler_last_run_at(value) -> str | None:
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(float(value)).astimezone().isoformat()
            except (OSError, OverflowError, ValueError):
                return None
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def _scheduler_job_record(self, *, agent_name: str, kind: str, job: dict, request=None) -> dict:
        from orchestrator.her_v2.request_policy import job_effort_policy
        from orchestrator.skill_manager import scheduler_job_deletion_revision

        task_id = str(job.get("id") or "")
        scheduler = self._task_scheduler()
        state = getattr(scheduler, "state", {}) if scheduler is not None else {}
        state_key = {"cron": "crons", "heartbeat": "heartbeats", "nudge": "nudges"}[
            kind
        ]
        last_run = (
            (state.get(state_key) or {}).get(task_id)
            if isinstance(state, dict)
            else None
        )
        pending_recovery = []
        recovery_batches = (
            (state.get("recovery_batches") or {}) if isinstance(state, dict) else {}
        )
        for batch in recovery_batches.values():
            if not isinstance(batch, dict) or batch.get("agent") != agent_name:
                continue
            if batch.get("status") not in {"pending", "running"}:
                continue
            for item in batch.get("items") or []:
                if (
                    isinstance(item, dict)
                    and str(item.get("task_id") or "") == task_id
                    and str(item.get("kind") or "") == kind
                ):
                    pending_recovery.append(
                        {
                            "batch_id": batch.get("batch_id"),
                            "status": batch.get("status"),
                            "missed_count": item.get("missed_count", 1),
                            "replayable_count": min(
                                max(1, int(item.get("missed_count", 1) or 1)),
                                max(1, int(item.get("replay_limit", 1) or 1)),
                                len(item.get("due_at") or []) or 1,
                            ),
                        }
                    )
        effort_policy = None
        if kind in {"cron", "heartbeat"}:
            try:
                effort_policy = job_effort_policy(job)
            except ValueError as exc:
                effort_policy = {
                    "effective": None,
                    "source": "invalid",
                    "applies_to": "her-v2",
                    "error": str(exc),
                }
        return {
            "kind": kind,
            "job_id": task_id,
            "enabled": bool(job.get("enabled", False)),
            "job": dict(job),
            **({"deletion_revision": scheduler_job_deletion_revision(job)}
               if request is not None and (
                   self._can_view_deletion_revision(request, agent_name)
                   or self._scheduler_tool_authenticated(request, agent_name, "hashi_scheduler_delete"))
               else {}),
            "last_run": last_run,
            "last_run_at": self._scheduler_last_run_at(last_run),
            "pending_recovery": pending_recovery,
            "her_v2_effort_policy": effort_policy,
        }

    def _scheduler_tool_run(self, request, agent_name: str, tool: str):
        from orchestrator.workbench_auth import scheduler_tool_token_claims
        from orchestrator.session_store import StaleFencingToken

        if self._is_governed_profile():
            return None
        token = getattr(request, "headers", {}).get("X-Hashi-Scheduler-Token", "")
        if not token:
            return None
        claims = scheduler_tool_token_claims(
            self.admin_token, token,
            instance_id=str(getattr(self.global_config, "instance_id", "")),
            agent_id=agent_name, audience=f"{request.scheme}://{request.host}", tool=tool,
        )
        if not claims or type(claims.get("fencing_token")) is not int:
            return None
        try:
            owner = SessionStore.owner_id_for(self.global_config)
            run = self.session_store.get_run_by_request(
                claims["request"], owner_id=owner, agent_id=agent_name,
            )
            if (run["run_id"] != claims.get("run_id")
                    or run["fencing_token"] != claims["fencing_token"]):
                return None
            binding = dict(
                run_id=run["run_id"], request_id=run["request_id"],
                session_id=run["session_id"], agent_id=agent_name, owner_id=owner,
                context_generation=run["context_generation"],
                fencing_token=claims["fencing_token"], worker_id=run["worker_id"],
            )
            with self.session_store.hold_active_run(**binding):
                return binding
        except (SessionNotFound, StaleFencingToken, TypeError, ValueError):
            return None

    def _scheduler_tool_authenticated(self, request, agent_name: str, tool: str) -> bool:
        return self._scheduler_tool_run(request, agent_name, tool) is not None

    def _scheduler_self_heartbeat_cancel_policy(self, runtime) -> tuple[str, str]:
        """Resolve ``scheduler.self_heartbeat_cancel`` for one Agent.

        The Agent's own declaration wins; otherwise the instance-level one
        applies.  An unreadable value can only narrow behaviour, never widen
        it, because the resolver falls back to ``restricted``.
        """
        agent_config = getattr(runtime, "config", None)
        return resolve_scheduler_self_scope_policy(
            agent_extra=getattr(agent_config, "extra", None),
            instance_scheduler=getattr(self.global_config, "scheduler", None),
        )

    async def handle_agent_scheduler_jobs(self, request):
        """List this agent's authoritative HASHI Scheduler jobs."""
        agent_name = request.match_info.get("name")
        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        skill_manager = getattr(runtime, "skill_manager", None)
        if skill_manager is None:
            return web.json_response(
                {"ok": False, "error": "skill manager unavailable"}, status=503
            )

        kind = str(request.query.get("kind") or "all").strip().lower()
        if kind not in {"all", "cron", "heartbeat", "nudge"}:
            return web.json_response(
                {"ok": False, "error": "kind must be all, cron, heartbeat, or nudge"},
                status=400,
            )
        enabled_filter = request.query.get("enabled")
        if enabled_filter is not None and enabled_filter not in {"true", "false"}:
            return web.json_response(
                {"ok": False, "error": "enabled must be true or false"}, status=400
            )
        enabled = None if enabled_filter is None else enabled_filter == "true"

        kinds = ("cron", "heartbeat", "nudge") if kind == "all" else (kind,)
        records = []
        for job_kind in kinds:
            for job in skill_manager.list_jobs(job_kind, agent_name=agent_name):
                if enabled is not None and bool(job.get("enabled", False)) != enabled:
                    continue
                records.append(
                    self._scheduler_job_record(
                        agent_name=agent_name,
                        kind=job_kind,
                        job=job,
                        request=request,
                    )
                )
        return web.json_response(
            {
                "ok": True,
                "authority": "HASHI Scheduler",
                "agent": agent_name,
                "jobs": records,
                "count": len(records),
            }
        )

    @staticmethod
    def _scheduler_task_id_valid(task_id: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", task_id or ""))

    async def handle_agent_scheduler_recovery_resolve(self, request):
        """Resolve one exact recovery batch through the Agent tool gateway."""

        agent_name = str(request.match_info.get("name") or "").strip()
        binding = mutation_authority(self, request, agent_name, "hashi_scheduler_recovery_resolve")
        batch_id = str(request.match_info.get("batch_id") or "").strip()
        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error": "request body must be an object"},
                status=400,
            )
        if payload.get("requested_by") != "hashi_tool_gateway":
            return web.json_response(
                {
                    "ok": False,
                    "error": "scheduler recovery decisions must come from the Agent tool gateway",
                },
                status=403,
            )
        scheduler = self._task_scheduler()
        resolver = getattr(scheduler, "resolve_recovery_batch", None)
        if not callable(resolver):
            return web.json_response(
                {"ok": False, "error": "scheduler recovery is unavailable"},
                status=503,
            )
        try:
            result = await invoke_async_mutation(self, binding, lambda: resolver(
                agent_name=agent_name,
                batch_id=batch_id,
                action=str(payload.get("action") or ""),
                counts=payload.get("counts"),
                runtime_map={agent_name: runtime},
            ))
        except KeyError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc)}, status=404
            )
        except ValueError as exc:
            return web.json_response(
                {"ok": False, "error": str(exc)}, status=400
            )
        return web.json_response(
            {
                "ok": True,
                "authority": "HASHI Scheduler",
                **dict(result or {}),
            }
        )

    async def handle_agent_scheduler_create(self, request):
        """Create one Agent-owned scheduler task through the typed API."""

        agent_name = request.match_info.get("name")
        binding = mutation_authority(self, request, agent_name, "hashi_scheduler_create")
        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        skill_manager = getattr(runtime, "skill_manager", None)
        if skill_manager is None:
            return web.json_response({"ok": False, "error": "skill manager unavailable"}, status=503)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "request body must be JSON"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "request body must be an object"}, status=400)
        kind = str(payload.get("kind") or "").strip().lower()
        if kind not in {"cron", "heartbeat", "nudge"}:
            return web.json_response({"ok": False, "error": "kind must be cron, heartbeat, or nudge"}, status=400)
        task_id = str(payload.get("task_id") or "").strip()
        if task_id and not self._scheduler_task_id_valid(task_id):
            return web.json_response({"ok": False, "error": "task_id has invalid characters"}, status=400)
        action = str(payload.get("action") or "enqueue_prompt").strip()
        if action != "enqueue_prompt":
            return web.json_response({"ok": False, "error": "Agent-managed tasks must use enqueue_prompt"}, status=400)
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            return web.json_response({"ok": False, "error": "enabled must be boolean"}, status=400)
        note = str(payload.get("note") or "").strip()
        try:
            if kind == "cron":
                schedule = str(payload.get("schedule") or "").strip()
                prompt = str(payload.get("prompt") or "").strip()
                if not schedule or not prompt:
                    raise ValueError("cron requires schedule and prompt")
                from orchestrator.scheduler import validate_cron_schedule
                from orchestrator.timezone_policy import canonical_timezone_name

                timezone_name = canonical_timezone_name(payload.get("timezone"))
                valid, error = validate_cron_schedule(schedule, timezone_name=timezone_name)
                if not valid:
                    raise ValueError(error or "invalid cron schedule")
                task_id = task_id or f"{agent_name}-cron-{uuid4().hex[:8]}"
                loop_max = payload.get("loop_max")
                loop_meta = None
                if loop_max is not None:
                    loop_meta = {"count": 0, "max": max(0, int(loop_max)), "task_summary": note}
                job = invoke_mutation(self, binding, lambda: skill_manager.upsert_cron_job(
                    task_id=task_id,
                    agent_name=agent_name,
                    schedule=schedule,
                    action=action,
                    enabled=enabled,
                    note=note,
                    prompt=prompt,
                    timezone_name=timezone_name,
                    loop_meta=loop_meta,
                ))
            elif kind == "heartbeat":
                prompt = str(payload.get("prompt") or "").strip()
                if not prompt:
                    raise ValueError("heartbeat requires prompt")
                interval_seconds = payload.get("interval_seconds")
                if interval_seconds is None and payload.get("interval_minutes") is not None:
                    interval_seconds = int(payload.get("interval_minutes")) * 60
                if interval_seconds is None:
                    raise ValueError("heartbeat requires interval_seconds or interval_minutes")
                interval_seconds = int(interval_seconds)
                if interval_seconds < 1:
                    raise ValueError("interval_seconds must be at least 1")
                task_id = task_id or f"{agent_name}-heartbeat-{uuid4().hex[:8]}"
                loop_max = payload.get("loop_max")
                loop_meta = None
                if loop_max is not None:
                    loop_meta = {"count": 0, "max": max(0, int(loop_max)), "task_summary": note}
                job = invoke_mutation(self, binding, lambda: skill_manager.upsert_heartbeat_job(
                    task_id=task_id,
                    agent_name=agent_name,
                    interval_seconds=interval_seconds,
                    prompt=prompt,
                    enabled=enabled,
                    action=action,
                    note=note,
                    loop_meta=loop_meta,
                    # Trusted provenance: only a scoped Agent tool-gateway Run can
                    # create a heartbeat the Agent may later close by itself.
                    created_via=(
                        CREATED_VIA_AGENT_TOOL_GATEWAY
                        if binding is not None
                        else CREATED_VIA_MANAGEMENT
                    ),
                ))
            else:
                exit_condition = str(payload.get("exit_condition") or "").strip()
                if not exit_condition:
                    raise ValueError("nudge requires exit_condition")
                interval_minutes = payload.get("interval_minutes")
                if interval_minutes is None and payload.get("interval_seconds") is not None:
                    interval_minutes = 1
                if interval_minutes is None:
                    raise ValueError("nudge requires interval_minutes or interval_seconds")
                interval_seconds = payload.get("interval_seconds")
                if interval_seconds is not None:
                    interval_seconds = int(interval_seconds)
                    if interval_seconds < 1:
                        raise ValueError("interval_seconds must be at least 1")
                max_nudges = max(0, int(payload.get("max_nudges", 0) or 0))
                task_id = task_id or f"{agent_name}-nudge-{uuid4().hex[:8]}"
                job = invoke_mutation(self, binding, lambda: skill_manager.create_nudge_job(
                    agent_name=agent_name,
                    interval_minutes=max(1, int(interval_minutes)),
                    exit_condition=exit_condition,
                    max_nudges=max_nudges,
                    task_id=task_id,
                    enabled=enabled,
                    interval_seconds=interval_seconds,
                ))
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except (ConfigConflictError, ConfigDurabilityError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=409)
        return web.json_response(
            {
                "ok": True,
                "authority": "HASHI Scheduler",
                "agent": agent_name,
                "kind": kind,
                "job": self._scheduler_job_record(agent_name=agent_name, kind=kind, job=job, request=request),
            },
            status=201,
        )

    async def handle_agent_scheduler_update(self, request):
        """Update one owned scheduler task without trusting a model-supplied agent."""

        agent_name = request.match_info.get("name")
        binding = mutation_authority(self, request, agent_name, "hashi_scheduler_update")
        job_id = str(request.match_info.get("job_id") or "").strip()
        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        skill_manager = getattr(runtime, "skill_manager", None)
        if skill_manager is None:
            return web.json_response({"ok": False, "error": "skill manager unavailable"}, status=503)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "request body must be JSON"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "request body must be an object"}, status=400)
        kind = str(payload.pop("kind") or "").strip().lower()
        if kind not in {"cron", "heartbeat", "nudge"}:
            return web.json_response({"ok": False, "error": "kind must be cron, heartbeat, or nudge"}, status=400)
        payload.pop("requested_by", None)
        existing = skill_manager.get_job(kind, job_id)
        if not existing or str(existing.get("agent") or "") != agent_name:
            return web.json_response({"ok": False, "error": "job not found for agent"}, status=404)
        if kind == "cron" and ("schedule" in payload or "timezone" in payload):
            from orchestrator.scheduler import validate_cron_schedule
            from orchestrator.timezone_policy import canonical_timezone_name

            schedule = str(payload.get("schedule") or existing.get("schedule") or "").strip()
            timezone_name = canonical_timezone_name(payload.get("timezone") or existing.get("timezone"))
            valid, error = validate_cron_schedule(schedule, timezone_name=timezone_name)
            if not valid:
                return web.json_response({"ok": False, "error": error or "invalid cron schedule"}, status=400)
        try:
            ok, message, job = invoke_mutation(self, binding, lambda: skill_manager.update_owned_job(
                kind, job_id, agent_name=agent_name, updates=payload
            ))
        except (ConfigConflictError, ConfigDurabilityError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=409)
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        if not ok or job is None:
            return web.json_response({"ok": False, "error": message}, status=404)
        return web.json_response(
            {
                "ok": True,
                "authority": "HASHI Scheduler",
                "agent": agent_name,
                "kind": kind,
                "job": self._scheduler_job_record(agent_name=agent_name, kind=kind, job=job, request=request),
            }
        )

    async def handle_agent_scheduler_conditional_delete(self, request):
        """Delete exactly one confirmed Scheduler definition, without stale writes."""
        from contextlib import nullcontext
        from orchestrator.session_store import StaleFencingToken
        from orchestrator.skill_manager import SchedulerJobChanged, scheduler_job_deletion_revision

        agent_name = str(request.match_info.get("name") or "").strip()
        binding = None
        if getattr(request, "headers", {}).get("X-Hashi-Scheduler-Token"):
            binding = self._scheduler_tool_run(request, agent_name, "hashi_scheduler_delete")
            if binding is None:
                return web.json_response({"ok": False, "error_code": "scheduler_run_not_active"}, status=401)
        else:
            denied = self._guard_agent_management_access(request, agent_name)
            if denied is not None:
                return denied
        runtime = self._runtime_map().get(agent_name.casefold())
        if runtime is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "request body must be an object"}, status=400)
        kind = str(payload.get("kind") or "").strip().lower()
        job_id = str(request.match_info.get("job_id") or "").strip()
        revision = payload.get("expected_revision")
        only_disabled = payload.get("only_disabled", False)
        if (kind not in {"cron", "heartbeat", "nudge"} or not self._scheduler_task_id_valid(job_id)
                or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)
                or type(only_disabled) is not bool):
            return web.json_response({"ok": False, "error": "invalid task confirmation"}, status=400)
        manager = getattr(runtime, "skill_manager", None)
        if manager is None:
            return web.json_response({"ok": False, "error": "skill manager unavailable"}, status=503)
        self_scope = False
        policy_source = "approval_required"
        if binding is not None:
            job = manager.get_job(kind, job_id)
            job_owner = str((job or {}).get("agent") or "").strip()
            if not job or job_owner.casefold() != agent_name.casefold():
                return web.json_response(
                    {"ok": False, "error_code": "job_not_found", "error": "task not found"},
                    status=404,
                )
            if scheduler_job_deletion_revision(job) != revision:
                return web.json_response(
                    {
                        "ok": False,
                        "error_code": "revision_mismatch",
                        "error": "task changed after this snapshot was read; re-read it before deleting",
                    },
                    status=409,
                )
            mode, mode_source = self._scheduler_self_heartbeat_cancel_policy(runtime)
            self_scope = self_scope_applies(
                kind=kind,
                caller_agent=agent_name,
                job_owner=job_owner,
                mode=mode,
                created_via=str(job.get(CREATED_VIA_FIELD) or ""),
            )
            if self_scope:
                policy_source = f"{mode_source}:{mode}"
        # The per-call user-request marker is the Agent-facing gate for every
        # deletion the Agent is not entitled to close by itself.  Eligibility is
        # decided here, by the server, from the persisted provenance - never by
        # the caller's claim.  Self-scope heartbeats need no marker.
        if not self_scope and payload.get("authorization") != "explicit_user_authorization":
            return web.json_response(
                {
                    "ok": False,
                    "error_code": "explicit_confirmation_required",
                    "error": "explicit confirmation required",
                    "message": (
                        "Deleting this task needs an explicit user request for this exact task. "
                        "Only a heartbeat this Agent created may be closed without one; "
                        "operator-created heartbeats, cron, nudge and other Agents' tasks keep "
                        "the owner decision."
                    ),
                },
                status=403,
            )
        scope = dict(operation="activity.scheduler.delete", agent_id=agent_name, kind=kind,
                     job_id=job_id, expected_revision=revision, only_disabled=only_disabled)
        if self_scope and not self._scheduler_self_scope_limiter.allow(agent_name, kind, job_id):
            return web.json_response(
                {
                    "ok": False,
                    "error_code": "self_scope_rate_limited",
                    "message": "Too many self-scope heartbeat deletions in a row; wait before retrying.",
                },
                status=429,
            )
        try:
            if self_scope:
                # Self-scope keeps the active Run fence; only the owner
                # decision is skipped.
                effect_guard = self.session_store.hold_active_run(**binding)
            elif binding is not None:
                effect_guard = self.session_store.hold_operation_approval(binding=binding, scope=scope)
            else:
                effect_guard = nullcontext()
            with effect_guard as approval:
                if binding is not None and not self_scope and not approval["authorized"]:
                    return web.json_response({
                        "ok": False, "error_code": "approval_required", "approval": approval,
                        "message": (f"Owner approval {approval['approval_id']} is {approval['state']}. "
                                    "Use the existing PAO owner decision endpoint; tool text is not approval."),
                        "decision_path": f"/api/v1/approvals/{approval['approval_id']}",
                    }, status=403)
                ok, message = manager.delete_owned_job_if_unchanged(
                    kind, job_id, agent_name=str(getattr(runtime, "name", agent_name)),
                    expected_revision=revision, only_disabled=only_disabled,
                )
        except StaleFencingToken:
            return web.json_response({"ok": False, "error_code": "scheduler_run_not_active"}, status=401)
        except (SchedulerJobChanged, ConfigConflictError):
            return web.json_response({"ok": False, "error_code": "snapshot_changed"}, status=409)
        except ConfigDurabilityError:
            return web.json_response({"ok": False, "error_code": "outcome_unknown"}, status=503)
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        if not ok:
            return web.json_response({"ok": False, "error_code": "job_not_found", "error": message}, status=404)
        if self_scope:
            logger.info(
                "scheduler self-scope delete agent=%s kind=%s job=%s policy_source=%s",
                agent_name, kind, job_id, policy_source,
            )
            self._append_enterprise_audit(
                event_type="scheduler",
                action="scheduler_job_delete",
                status="self_scope_allowed",
                actor_id=agent_name,
                context={
                    "self_scope": True,
                    "policy_source": policy_source,
                    "kind": kind,
                    "job_id": job_id,
                    "expected_revision": revision,
                    "run_id": binding.get("run_id") if binding else None,
                },
            )
        return web.json_response({
            "ok": True, "agent": agent_name, "kind": kind, "job_id": job_id,
            "self_scope": self_scope, "policy_source": policy_source,
        })

    async def handle_agent_scheduler_delete(self, request):
        """The legacy route has the same authentication and revision guarantees."""
        return await self.handle_agent_scheduler_conditional_delete(request)

    async def handle_agent_scheduler_status(self, request):
        """Return one authoritative job definition and persisted scheduler state."""
        agent_name = request.match_info.get("name")
        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        kind = str(request.query.get("kind") or "").strip().lower()
        job_id = str(request.query.get("job_id") or "").strip()
        if kind not in {"cron", "heartbeat", "nudge"}:
            return web.json_response(
                {"ok": False, "error": "kind must be cron, heartbeat, or nudge"},
                status=400,
            )
        if not job_id:
            return web.json_response(
                {"ok": False, "error": "job_id is required"}, status=400
            )
        skill_manager = getattr(runtime, "skill_manager", None)
        if skill_manager is None:
            return web.json_response(
                {"ok": False, "error": "skill manager unavailable"}, status=503
            )
        job = skill_manager.get_job(kind, job_id)
        if not job or job.get("agent") != agent_name:
            return web.json_response(
                {"ok": False, "error": "job not found for agent"}, status=404
            )
        return web.json_response(
            {
                "ok": True,
                "authority": "HASHI Scheduler",
                "agent": agent_name,
                "status": self._scheduler_job_record(
                    agent_name=agent_name,
                    kind=kind,
                    job=job,
                    request=request,
                ),
            }
        )

    async def handle_agent_scheduler_runs(self, request):
        """Return recent scheduler execution receipts for this agent."""
        from orchestrator import runtime_cross_session

        agent_name = request.match_info.get("name")
        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        kind = str(request.query.get("kind") or "all").strip().lower()
        job_id = str(request.query.get("job_id") or "").strip()
        if kind not in {"all", "cron", "heartbeat", "nudge"}:
            return web.json_response(
                {"ok": False, "error": "kind must be all, cron, heartbeat, or nudge"},
                status=400,
            )
        try:
            limit = max(1, min(50, int(request.query.get("limit") or 10)))
        except (TypeError, ValueError):
            return web.json_response(
                {"ok": False, "error": "limit must be an integer"}, status=400
            )

        runs = []
        for receipt in reversed(runtime_cross_session.load_receipts(runtime)):
            receipt_kind = str(receipt.get("activity_kind") or "").strip().lower()
            receipt_job_id = str(receipt.get("task_id") or "").strip()
            if receipt_kind not in {"cron", "heartbeat", "nudge"} or not receipt_job_id:
                if not str(receipt.get("source") or "").startswith("scheduler"):
                    continue
                receipt_kind, receipt_job_id = self._scheduler_job_kind_from_summary(
                    str(receipt.get("summary") or "")
                )
            if not receipt_kind:
                continue
            if kind != "all" and receipt_kind != kind:
                continue
            if job_id and receipt_job_id != job_id:
                continue
            runs.append(
                {
                    "kind": receipt_kind,
                    "job_id": receipt_job_id,
                    "request_id": receipt.get("request_id"),
                    "source": receipt.get("source"),
                    "status": receipt.get("status"),
                    "completion_status": receipt.get("completion_status"),
                    "stop_reason": receipt.get("stop_reason"),
                    "delivered": bool(receipt.get("delivered")),
                    "created_at": receipt.get("created_at"),
                    "updated_at": receipt.get("updated_at"),
                    "result": receipt.get("assistant_text"),
                    "error": receipt.get("error"),
                }
            )
            if len(runs) >= limit:
                break
        return web.json_response(
            {
                "ok": True,
                "authority": "HASHI Scheduler",
                "agent": agent_name,
                "runs": runs,
                "count": len(runs),
            }
        )

    async def handle_agent_run_job(self, request):
        """Run one cron/heartbeat job immediately for a specific agent."""
        agent_name = request.match_info.get("name")
        binding = mutation_authority(self, request, agent_name, "hashi_scheduler_rerun")
        payload = await request.json()
        kind = str(payload.get("kind") or "cron").strip().lower()
        job_id = str(payload.get("job_id") or payload.get("id") or "").strip()

        runtime = self._runtime_map().get(agent_name)
        if runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        if kind not in {"cron", "heartbeat"}:
            return web.json_response(
                {"ok": False, "error": "kind must be cron or heartbeat"}, status=400
            )
        if not job_id:
            return web.json_response(
                {"ok": False, "error": "job_id is required"}, status=400
            )
        if (
            payload.get("requested_by") == "hashi_tool_gateway"
            and payload.get("authorization") != "explicit_user_authorization"
        ):
            return web.json_response(
                {"ok": False, "error": "explicit single-job authorization is required"},
                status=403,
            )

        skill_manager = getattr(runtime, "skill_manager", None)
        if skill_manager is None:
            return web.json_response(
                {"ok": False, "error": "skill manager unavailable"}, status=503
            )
        job = skill_manager.get_job(kind, job_id)
        if not job or job.get("agent") != agent_name:
            return web.json_response(
                {"ok": False, "error": "job not found for agent"}, status=404
            )

        try:
            from orchestrator.skill_manager import scheduler_job_deletion_revision
            scope = {"operation": "activity.scheduler.run", "agent_id": agent_name,
                     "kind": kind, "job_id": job_id,
                     "expected_revision": scheduler_job_deletion_revision(job)}
            ok, message = await invoke_async_mutation(
                self, binding, lambda: runtime._run_job_now(job, kind=kind), scope=scope)
        except web.HTTPException:
            raise
        except Exception as e:
            return web.json_response(
                {"ok": False, "error": f"{type(e).__name__}: {e}"}, status=500
            )
        status_code = 200 if ok else 409
        return web.json_response(
            {
                "ok": ok,
                "agent": agent_name,
                "kind": kind,
                "job_id": job_id,
                "message": message,
            },
            status=status_code,
        )

    def _superloop_service(self, agent_name: str):
        from orchestrator.superloop_agent import SuperloopAgentService

        root = Path(getattr(self.global_config, "project_root", Path.cwd())) / "superloops"
        instance = str(getattr(self.global_config, "instance_id", "HASHI") or "HASHI")
        return SuperloopAgentService(root, agent_name=agent_name, instance=instance)

    async def handle_agent_superloops(self, request):
        agent_name = request.match_info.get("name")
        if self._runtime_map().get(agent_name) is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        include_deleted = str(request.query.get("include_deleted") or "").lower() == "true"
        try:
            loops = self._superloop_service(agent_name).list_loops(include_deleted=include_deleted)
        except (OSError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=503)
        return web.json_response(
            {
                "ok": True,
                "authority": "HASHI Superloop",
                "agent": agent_name,
                "loops": loops,
                "count": len(loops),
            }
        )

    async def handle_agent_superloop_create(self, request):
        agent_name = request.match_info.get("name")
        binding = mutation_authority(self, request, agent_name, "hashi_superloop_create")
        if self._runtime_map().get(agent_name) is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "request body must be JSON"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "request body must be an object"}, status=400)
        try:
            result = invoke_mutation(self, binding, lambda: self._superloop_service(agent_name).create_quickstart(
                str(payload.get("goal") or ""),
                task_title=str(payload.get("task_title") or "").strip() or None,
            ))
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except OSError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=503)
        return web.json_response(
            {"authority": "HASHI Superloop", "agent": agent_name, **result},
            status=201 if result.get("ok") else 409,
        )

    async def handle_agent_superloop_get(self, request):
        agent_name = request.match_info.get("name")
        loop_id = str(request.match_info.get("loop_id") or "").strip()
        if self._runtime_map().get(agent_name) is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        try:
            result = self._superloop_service(agent_name).get_loop(loop_id)
        except (FileNotFoundError, PermissionError):
            return web.json_response({"ok": False, "error": "loop not found for agent"}, status=404)
        except (TypeError, ValueError, OSError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(
            {"ok": True, "authority": "HASHI Superloop", "agent": agent_name, **result}
        )

    async def handle_agent_superloop_update(self, request):
        agent_name = request.match_info.get("name")
        binding = mutation_authority(self, request, agent_name, "hashi_superloop_update")
        loop_id = str(request.match_info.get("loop_id") or "").strip()
        if self._runtime_map().get(agent_name) is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "request body must be JSON"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "request body must be an object"}, status=400)
        action = str(payload.pop("action") or "").strip().lower()
        payload.pop("requested_by", None)
        try:
            result = invoke_mutation(self, binding, lambda: self._superloop_service(agent_name).update_loop(
                loop_id, action=action, arguments=payload
            ))
        except (FileNotFoundError, PermissionError):
            return web.json_response({"ok": False, "error": "loop not found for agent"}, status=404)
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except OSError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=503)
        return web.json_response(
            {"authority": "HASHI Superloop", "agent": agent_name, "loop_id": loop_id, **result},
            status=200 if result.get("ok", True) else 409,
        )

    async def handle_agent_superloop_delete(self, request):
        agent_name = request.match_info.get("name")
        binding = mutation_authority(self, request, agent_name, "hashi_superloop_delete")
        loop_id = str(request.match_info.get("loop_id") or "").strip()
        if self._runtime_map().get(agent_name) is None:
            return web.json_response({"ok": False, "error": "agent not found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if payload.get("authorization") != "explicit_user_authorization":
            return web.json_response({"ok": False, "error": "explicit loop deletion authorization is required"}, status=403)
        try:
            service = self._superloop_service(agent_name)
            service.get_loop(loop_id)  # Preserve ownership denial before requesting approval.
            result = invoke_mutation(self, binding, lambda: service.delete_loop(loop_id),
                                     scope={"operation": "activity.superloop.delete",
                                            "agent_id": agent_name, "loop_id": loop_id})
        except (FileNotFoundError, PermissionError):
            return web.json_response({"ok": False, "error": "loop not found for agent"}, status=404)
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(
            {"authority": "HASHI Superloop", "agent": agent_name, **result}
        )

    def _background_job_manager(self):
        kernel = getattr(self.orchestrator, "kernel", None)
        return getattr(kernel, "background_job_manager", None) or getattr(
            self.orchestrator, "background_job_manager", None
        )

    def _background_job_not_running_response(self):
        return web.json_response(
            {"ok": False, "error": "BackgroundJobManager is not running"}, status=503
        )

    def _runtime_for_background_job_agent(self, manager, agent: str):
        runtime = self._runtime_map().get(agent)
        if runtime is not None:
            return runtime
        kernel = getattr(manager, "kernel", None)
        for candidate in getattr(kernel, "runtimes", []) if kernel is not None else []:
            if getattr(candidate, "name", None) == agent:
                return candidate
        return None

    async def handle_background_jobs_start(self, request):
        manager = self._background_job_manager()
        if manager is None:
            return self._background_job_not_running_response()
        payload = await request.json()
        argv = payload.get("argv")
        raw_command = payload.get("command")
        shell = str(payload.get("shell") or "").strip() or None
        if argv is None and isinstance(raw_command, list):
            argv = raw_command
            command = None
        else:
            command = str(raw_command or "").strip() or None
        if argv is not None:
            if not isinstance(argv, list) or not all(
                isinstance(item, str) and item for item in argv
            ):
                return web.json_response(
                    {"ok": False, "error": "argv must be a non-empty string array"},
                    status=400,
                )
            if not argv:
                return web.json_response(
                    {"ok": False, "error": "argv must not be empty"}, status=400
                )
        if not argv and not command:
            return web.json_response(
                {"ok": False, "error": "argv or command is required"}, status=400
            )
        if argv and command:
            return web.json_response(
                {"ok": False, "error": "provide argv or command, not both"}, status=400
            )
        if argv and shell:
            return web.json_response(
                {"ok": False, "error": "shell is valid only with command mode"},
                status=400,
            )

        cwd = str(
            payload.get("cwd")
            or getattr(self.global_config, "project_root", "")
            or self.config_path.parent
        ).strip()
        agent = str(payload.get("agent") or "unknown").strip() or "unknown"
        origin = (
            payload.get("origin") if isinstance(payload.get("origin"), dict) else {}
        )
        origin.setdefault("source", "workbench_api:background_jobs")
        origin.setdefault("api_path", "/api/background-jobs")
        runtime = self._runtime_for_background_job_agent(manager, agent)
        meta = getattr(runtime, "current_request_meta", None) or {}
        if origin.get("chat_id") is None and meta.get("chat_id") is not None:
            origin["chat_id"] = meta.get("chat_id")
        if origin.get("chat_id") is None and runtime is not None:
            primary_chat_id = getattr(runtime, "_primary_chat_id", None)
            if callable(primary_chat_id):
                try:
                    origin["chat_id"] = primary_chat_id()
                except Exception:
                    pass
        if not origin.get("request_id") and meta.get("request_id"):
            origin["request_id"] = meta.get("request_id")
        if not origin.get("summary") and meta.get("summary"):
            origin["summary"] = meta.get("summary")
        try:
            record = await manager.start_job(
                agent=agent,
                cwd=cwd,
                argv=argv,
                command=command,
                shell=shell,
                origin=origin,
                notify_on_complete=bool(payload.get("notify_on_complete", True)),
                notify_on_failure=bool(payload.get("notify_on_failure", True)),
                trigger_agent_on_complete=bool(
                    payload.get("trigger_agent_on_complete", True)
                ),
                trigger_agent_on_failure=bool(
                    payload.get("trigger_agent_on_failure", True)
                ),
            )
        except FileNotFoundError as exc:
            return web.json_response(
                {"ok": False, "error": f"cwd not found: {exc}"}, status=400
            )
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=500
            )
        return web.json_response({"ok": True, "job": record.to_dict()}, status=201)

    async def handle_background_jobs_list(self, request):
        manager = self._background_job_manager()
        if manager is None:
            return self._background_job_not_running_response()
        query = getattr(request, "query", {}) or {}
        agent = str(query.get("agent") or "").strip() or None
        state = str(query.get("state") or "").strip()
        states = {item.strip() for item in state.split(",") if item.strip()} or None
        try:
            limit = max(1, min(int(query.get("limit") or 50), 200))
        except Exception:
            limit = 50
        jobs = [
            record.to_dict()
            for record in manager.list(agent=agent, states=states, limit=limit)
        ]
        return web.json_response({"ok": True, "jobs": jobs})

    async def handle_background_jobs_get(self, request):
        manager = self._background_job_manager()
        if manager is None:
            return self._background_job_not_running_response()
        job_id = str(request.match_info.get("job_id") or "").strip()
        record = manager.get(job_id)
        if record is None:
            return web.json_response(
                {"ok": False, "error": "job not found"}, status=404
            )
        return web.json_response({"ok": True, "job": record.to_dict()})

    async def handle_background_jobs_tail(self, request):
        manager = self._background_job_manager()
        if manager is None:
            return self._background_job_not_running_response()
        query = getattr(request, "query", {}) or {}
        job_id = str(request.match_info.get("job_id") or "").strip()
        stream = str(query.get("stream") or "stdout").strip().lower()
        if stream not in {"stdout", "stderr"}:
            return web.json_response(
                {"ok": False, "error": "stream must be stdout or stderr"}, status=400
            )
        try:
            lines = max(1, min(int(query.get("lines") or 80), 1000))
            text = manager.tail(job_id, stream=stream, lines=lines)
        except KeyError:
            return web.json_response(
                {"ok": False, "error": "job not found"}, status=404
            )
        return web.json_response(
            {"ok": True, "job_id": job_id, "stream": stream, "tail": text}
        )

    async def handle_background_jobs_cancel(self, request):
        manager = self._background_job_manager()
        if manager is None:
            return self._background_job_not_running_response()
        job_id = str(request.match_info.get("job_id") or "").strip()
        try:
            record = await manager.cancel(job_id)
        except KeyError:
            return web.json_response(
                {"ok": False, "error": "job not found"}, status=404
            )
        except Exception as exc:
            return web.json_response(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=500
            )
        return web.json_response({"ok": True, "job": record.to_dict()})

    async def handle_admin_smoke(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )

        payload = await request.json()
        runtime_map = self._runtime_map()

        requested_agent = payload.get("agent")
        requested_agents = payload.get("agents")
        if requested_agents:
            target_names = [name for name in requested_agents if name in runtime_map]
        elif requested_agent:
            target_names = [requested_agent] if requested_agent in runtime_map else []
        else:
            target_names = [rt.name for rt in self._runtime_list()]

        if not target_names:
            return web.json_response(
                {"ok": False, "error": "no matching agents"}, status=404
            )

        include_commands = bool(payload.get("include_commands", True))
        include_chat = bool(payload.get("include_chat", True))
        chat_text = (
            payload.get("chat_text") or "Smoke test ping. Reply with one short line."
        ).strip()
        timeout_s = float(payload.get("timeout_s", 45))
        timeout_s = max(5.0, min(timeout_s, 180.0))

        command_plan = payload.get("commands")
        results = []

        for name in target_names:
            runtime = runtime_map[name]
            agent_result = {"agent": name, "commands": [], "chat": None}

            if include_commands:
                commands = (
                    command_plan
                    if isinstance(command_plan, list) and command_plan
                    else self._default_smoke_commands(runtime)
                )
                for command in commands:
                    cmd_result = await execute_local_command(
                        runtime,
                        str(command),
                        session_metadata={
                            "connector_id": "backend_api",
                            "fc_compatibility_adapter_id": (
                                "backend_api.admin_command"
                            ),
                        },
                    )
                    agent_result["commands"].append(cmd_result)

            if include_chat:
                agent_row = next(
                    (row for row in self._load_agent_rows() if row["name"] == name),
                    None,
                )
                transcript_path = (
                    self._resolve_transcript_path(agent_row, runtime)
                    if agent_row
                    else Path(runtime.get_runtime_metadata()["transcript_path"])
                )
                response_path = Path(
                    getattr(runtime, "core_transcript_log_path", transcript_path)
                    or transcript_path
                )
                start_offset = (
                    response_path.stat().st_size if response_path.exists() else 0
                )
                request_id = await runtime.enqueue_api_text(
                    chat_text, source="api-smoke"
                )
                wait_result = await self._wait_for_assistant_reply(
                    response_path,
                    start_offset,
                    timeout_s,
                    expected_source=None if request_id else "api-smoke",
                    expected_prompt=None if request_id else chat_text,
                    expected_request_id=request_id or None,
                )
                wait_result["request_id"] = request_id
                wait_result["prompt"] = chat_text
                agent_result["chat"] = wait_result

            results.append(agent_result)

        all_ok = True
        for result in results:
            for cmd in result["commands"]:
                if not cmd.get("ok"):
                    all_ok = False
            if include_chat and result["chat"] and not result["chat"].get("received"):
                all_ok = False

        return web.json_response({"ok": all_ok, "results": results})

    async def handle_health(self, request):
        running_agents = [
            runtime.name for runtime in self._runtime_list() if runtime.startup_success
        ]
        orchestrator = self.orchestrator
        endpoint = None
        endpoint_registry = getattr(orchestrator, "endpoint_registry", None)
        if endpoint_registry is not None:
            try:
                endpoint = endpoint_registry.resolve(
                    "workbench",
                    expected_instance=getattr(self.global_config, "instance_id", None),
                )
            except ServiceEndpointError:
                endpoint = None
        payload = {
            "ok": True,
            "capabilities": [
                "message_freshness_v1",
                "hchat_delivery_status_v1",
                "frontend_events_sse_v1",
            ],
            "instance_id": getattr(self.global_config, "instance_id", None)
            or getattr(orchestrator, "instance_id", None)
            or "HASHI",
            "workbench_port": (
                endpoint.port
                if endpoint is not None
                else getattr(self, "bound_port", None)
                or getattr(self.global_config, "workbench_port", None)
            ),
            "workbench_endpoint": (
                endpoint.to_dict() if endpoint is not None else None
            ),
            "api_gateway_port": getattr(self.global_config, "api_gateway_port", None),
            "api_gateway_enabled": bool(getattr(orchestrator, "api_gateway", None)),
            "api_gateway_default_model": getattr(
                getattr(orchestrator, "api_gateway", None), "default_model", None
            ),
            "agents": running_agents,
        }
        startup = dict(getattr(orchestrator, "startup_status", {}) or {})
        # Health is a read-only projection. Connector and Remote lifecycle
        # owners update their own state; a status request must never perform
        # network probes, Agent-wide scans, task registration or activation.
        if startup:
            payload["ready"] = bool(startup.get("ready", False))
            payload["degraded"] = bool(startup.get("degraded", False))
            payload["status"] = str(startup.get("phase") or "starting")
            payload["issues"] = list(startup.get("issues") or ())
            payload["startup"] = startup
        else:
            # Compatibility for embedded/test kernels that predate the
            # explicit startup lifecycle contract.
            payload["ready"] = True
            payload["degraded"] = False
            payload["status"] = "ready"
            payload["issues"] = []
        remote_status = getattr(orchestrator, "remote_lifecycle_status", None)
        if isinstance(remote_status, dict):
            payload["remote"] = dict(remote_status)
        runtime = getattr(orchestrator, "runtime_fingerprint", None)
        if runtime is not None:
            payload["runtime"] = {
                "id": runtime.runtime_id,
                "python": runtime.python,
                "platform_abi": runtime.platform_abi,
                "core_api": runtime.core_api,
                "function_api": runtime.function_api,
                "worker_model": runtime.worker_model,
                "worker_protocol": runtime.worker_protocol,
                "generation_schema": runtime.generation_schema,
                "dependency_digest": runtime.dependency_digest,
                "core_source_digest": runtime.core_source_digest,
            }
        payload["kernel_pid"] = getattr(orchestrator, "kernel_pid", None)
        payload["shared_functions"] = {
            "pid": os.getpid(),
            "generation_id": getattr(orchestrator, "shared_generation_id", None),
            "adopted_at": getattr(orchestrator, "shared_adopted_at", None),
        }
        adoption = getattr(orchestrator, "function_release_adoption", None)
        if isinstance(adoption, dict):
            payload["shared_functions"]["adoption"] = dict(adoption)
            if adoption.get("status") == "fallback":
                reason_code = adoption.get("reason_code")
                reason = (
                    "source changes are uncommitted"
                    if reason_code == "source_uncommitted"
                    else "the new code failed startup checks"
                )
                payload["degraded"] = True
                payload["status"] = "degraded"
                payload["issues"].insert(
                    0,
                    {
                        "code": "function_release_fallback",
                        "severity": "warning",
                        "summary": (
                            "New code was not adopted because " + reason
                            + "; the previous version is online."
                        ),
                    },
                )
        generation = getattr(orchestrator, "function_generation", None)
        if isinstance(generation, dict):
            payload["function_generation"] = dict(generation)
        payload["function_workers"] = [
            {
                "agent": runtime.name,
                "pid": int(getattr(runtime, "worker_pid", 0) or 0),
                "generation_id": str(
                    getattr(runtime, "generation_id", "") or ""
                ),
                "phase": str(
                    getattr(runtime, "metadata", {}).get("worker_phase") or ""
                ),
                "adopted_at": getattr(runtime, "metadata", {}).get(
                    "worker_adopted_at"
                ),
                "accepting": bool(
                    getattr(runtime, "metadata", {}).get(
                        "worker_accepting", False
                    )
                ),
                "alive": bool(
                    getattr(getattr(runtime, "client", None), "process", None)
                    and runtime.client.process.is_alive()
                ),
                "telegram_ingress": (
                    getattr(
                        getattr(orchestrator, "function_workers", None),
                        "telegram_ingress_snapshot",
                        lambda _name: {"running": False, "connected": False, "offset": None},
                    )(runtime.name)
                ),
            }
            for runtime in self._runtime_list()
            if getattr(runtime, "is_function_worker_proxy", False)
        ]
        activity = getattr(
            getattr(orchestrator, "function_workers", None),
            "activity_snapshot",
            None,
        )
        if callable(activity):
            payload["function_worker_activity"] = activity()
        from orchestrator import frontend_database

        now_wall = time.time()
        host_resource_health = frontend_database.database_work_health_snapshot(
            wall_now=now_wall
        )
        worker_resource_health: dict[str, Any] = {}
        aggregated_resource_alerts: list[dict[str, Any]] = [
            dict(alert) for alert in host_resource_health.get("alerts", ())
        ]
        for runtime in self._runtime_list():
            if not getattr(runtime, "is_function_worker_proxy", False):
                continue
            worker_rh = (getattr(runtime, "metadata", {}) or {}).get("resource_health")
            if isinstance(worker_rh, dict):
                active_worker_alerts: list[dict[str, Any]] = []
                for alert in worker_rh.get("alerts") or ():
                    if not isinstance(alert, dict):
                        continue
                    expires_at = alert.get("expires_at")
                    if expires_at is not None:
                        try:
                            if float(expires_at) <= now_wall:
                                continue
                        except (TypeError, ValueError):
                            pass
                    entry = dict(alert)
                    entry.setdefault("agent", runtime.name)
                    active_worker_alerts.append(entry)
                    aggregated_resource_alerts.append(entry)
                worker_copy = dict(worker_rh)
                worker_copy["alerts"] = active_worker_alerts
                worker_resource_health[runtime.name] = worker_copy
        payload["resource_health"] = {
            "host": host_resource_health,
            "workers": worker_resource_health,
            "alerts": aggregated_resource_alerts,
            "alert_count": len(aggregated_resource_alerts),
        }
        if aggregated_resource_alerts:
            existing_issue_keys = {
                (issue.get("code"), issue.get("operation"), issue.get("agent"))
                for issue in payload["issues"]
                if isinstance(issue, dict)
            }
            for alert in aggregated_resource_alerts:
                key = (alert.get("code"), alert.get("operation"), alert.get("agent"))
                if key in existing_issue_keys:
                    continue
                existing_issue_keys.add(key)
                payload["issues"].append(
                    {
                        "code": str(alert.get("code") or "resource_alert"),
                        "category": str(alert.get("category") or "performance"),
                        "component": str(alert.get("component") or "database"),
                        "severity": str(alert.get("severity") or "warning"),
                        "operation": alert.get("operation"),
                        "agent": alert.get("agent"),
                        "summary": str(alert.get("summary") or "Abnormal resource usage detected."),
                        "details": dict(alert.get("details") or {}),
                    }
                )
        # Note: performance resource warnings are surfaced via WARNING logs,
        # payload["resource_health"], and payload["issues"] WITHOUT mutating
        # payload["ready"], payload["status"], or payload["degraded"] so
        # healthy services remain available to Workbench and API consumers.
        capability_broker = getattr(orchestrator, "capability_broker", None)
        payload["device_capabilities"] = (
            capability_broker.status()
            if capability_broker is not None
            else {
                "instance_id": payload["instance_id"],
                "capabilities": [],
                "leases": [],
            }
        )
        if self._is_governed_profile():
            payload["enterprise"] = self._enterprise_health_payload()
        return web.json_response(payload)

    async def handle_version(self, request):
        """Expose the same structured, path-free facts used by /version."""

        from orchestrator.version_info import collect_version_payload

        agent_name = str(request.query.get("agent") or "").strip() or None
        try:
            payload = await asyncio.to_thread(
                collect_version_payload,
                self.orchestrator,
                agent_name=agent_name,
            )
        except (OSError, ValueError) as exc:
            logging.getLogger("HASHI.Workbench.Version").warning(
                "Version fact collection failed: %s", exc
            )
            return web.json_response(
                {"ok": False, "error": "version_facts_unavailable"},
                status=503,
            )
        return web.json_response(payload)

    def _schedule_device_capability_topology_refresh(self) -> None:
        workers = getattr(self.orchestrator, "function_workers", None)
        if workers is None:
            return
        schedule = getattr(workers, "schedule_topology", None)
        if callable(schedule):
            schedule()
            return
        current = self._device_capability_topology_task
        if current is not None and not current.done():
            return

        async def refresh() -> None:
            try:
                await workers.broadcast_topology()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.getLogger("HASHI.Workbench.DeviceCapabilities").warning(
                    "Device capability topology refresh failed: %s",
                    type(exc).__name__,
                )

        task = asyncio.create_task(
            refresh(), name="hashi-device-capability-topology-refresh"
        )
        self._device_capability_topology_task = task

        def clear(completed: asyncio.Task) -> None:
            if self._device_capability_topology_task is completed:
                self._device_capability_topology_task = None

        task.add_done_callback(clear)

    async def handle_device_capability_register(self, request):
        broker = getattr(self.orchestrator, "capability_broker", None)
        if broker is None:
            return web.json_response(
                {"ok": False, "error": "Core capability broker is unavailable"},
                status=503,
            )
        try:
            payload = await request.json()
            registration = await asyncio.to_thread(
                broker.register,
                payload,
                bootstrap_token=request.headers.get(
                    "X-HASHI-Capability-Bootstrap",
                    "",
                ),
            )
        except (ValueError, TypeError, CapabilityBrokerError) as exc:
            return web.json_response(
                {"ok": False, "error": str(exc)},
                status=403,
            )
        self._schedule_device_capability_topology_refresh()
        return web.json_response(
            {"ok": True, "registration": registration.to_dict()},
            status=201,
        )

    async def handle_device_capability_heartbeat(self, request):
        broker = getattr(self.orchestrator, "capability_broker", None)
        if broker is None:
            return web.json_response(
                {"ok": False, "error": "Core capability broker is unavailable"},
                status=503,
            )
        authorization = str(request.headers.get("Authorization") or "")
        worker_token = (
            authorization.removeprefix("Bearer ").strip()
            if authorization.startswith("Bearer ")
            else ""
        )
        try:
            payload = await request.json()
            registration = await asyncio.to_thread(
                broker.heartbeat,
                str(payload.get("capability_id") or ""),
                worker_token=worker_token,
                identity=payload.get("identity") or {},
                ttl_seconds=float(payload.get("ttl_seconds") or 90),
            )
        except (ValueError, TypeError, CapabilityBrokerError) as exc:
            # A failed health probe can evict a previously advertised Worker.
            # The digest owner will suppress authentication failures that did
            # not change structural capability state.
            self._schedule_device_capability_topology_refresh()
            return web.json_response(
                {"ok": False, "error": str(exc)},
                status=403,
            )
        # A successful heartbeat extends only the broker-owned expiry.  It is
        # deliberately not a topology change and must not fan out to Agents.
        return web.json_response(
            {"ok": True, "registration": registration.to_dict()}
        )

    async def handle_device_capability_status(self, request):
        broker = getattr(self.orchestrator, "capability_broker", None)
        if broker is None:
            return web.json_response(
                {"ok": False, "error": "Core capability broker is unavailable"},
                status=503,
            )
        return web.json_response({"ok": True, **broker.status()})

    def _enterprise_health_payload(self) -> dict:
        policy_evaluator = self._enterprise_policy_evaluator()
        services = {
            "identity": self.identity_service is not None,
            "channel_registry": self.channel_registry is not None,
            "audit_ledger": self.audit_ledger is not None,
            "policy_evaluator": policy_evaluator is not None,
        }
        return {
            "profile": str(getattr(self.global_config, "deployment_profile", "") or ""),
            "organization_id": str(
                getattr(self.global_config, "organization_id", "") or ""
            ).strip()
            or None,
            "services": services,
            "ok": all(services.values()),
        }

    async def handle_jobs_import(self, request):
        """Import a job from a remote instance (cross-instance job transfer).

        Payload: {"kind": "cron"|"heartbeat", "job": {...}, "from_instance": "<INSTANCE>", "from_agent": "akane"}
        The job is imported as disabled so the recipient can review before enabling.
        """
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)

        kind = payload.get("kind", "")
        job = payload.get("job")
        if kind not in ("cron", "heartbeat") or not isinstance(job, dict):
            return web.json_response(
                {"ok": False, "error": "kind and job are required"}, status=400
            )

        # Find skill_manager from any running runtime
        skill_manager = None
        for runtime in self._runtime_list():
            sm = getattr(runtime, "skill_manager", None)
            if sm is not None:
                skill_manager = sm
                break
        if skill_manager is None:
            return web.json_response(
                {"ok": False, "error": "skill_manager unavailable"}, status=503
            )

        job["enabled"] = False  # always import as disabled
        ok, message = skill_manager.import_job(kind, job)
        return web.json_response(
            {"ok": ok, "message": message, "job_id": job.get("id")}
        )

    async def handle_admin_reboot_agent(self, request):
        """A local configuration save uses admin authority, independently of Telegram."""
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "error": "admin auth failed"}, status=403)
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        try:
            payload = await request.json()
        except (ValueError, TypeError):
            return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
        name = str(payload.get("agent") or "").strip()
        request_key = str(payload.get("request_key") or "").strip()
        runtime = self._runtime_map().get(name)
        if runtime is None or not request_key or len(request_key) > 200:
            return web.json_response({"ok": False, "error": "invalid agent or request key"}, status=400)
        if not getattr(runtime, "is_function_worker_proxy", False):
            return web.json_response({"ok": False, "error": "reboot unavailable"}, status=503)
        try:
            slash_response = await try_execute_slash_command_text(
                runtime,
                "/reboot min",
                source_channel="api_chat",
                session_metadata={
                    "_hashi_owner_id": owner,
                    "owner_id": owner,
                    "session_surface": "workbench",
                    "session_channel_key": "default",
                    "frontend_invocation_id": request_key,
                    "ui_locale": str(payload.get("locale") or "en"),
                },
            )
        except Exception:
            return web.json_response(
                {"ok": False, "accepted": False, "error": "reboot unavailable"},
                status=503,
            )
        if not isinstance(slash_response, dict) or slash_response.get("ok") is not True:
            error = (
                slash_response.get("error")
                if isinstance(slash_response, dict)
                else None
            )
            return web.json_response(
                {
                    "ok": False,
                    "accepted": False,
                    "error": error or "reboot command unavailable",
                },
                status=409 if isinstance(slash_response, dict) else 503,
            )
        result = slash_response.get("result")
        if not isinstance(result, dict):
            return web.json_response(
                {"ok": False, "accepted": False, "error": "reboot receipt unavailable"},
                status=503,
            )
        record = result.get("record") or {}
        accepted = result.get("accepted") is True and record.get("status") in {"accepted", "running", "succeeded"}
        rejection = (
            result.get("reason")
            or record.get("reason")
            or "reboot rejected"
        )
        public_error = "AGENT_BUSY" if rejection == "busy" else rejection
        return web.json_response({"ok": accepted, "accepted": accepted,
            "operation_id": record.get("id"), "status": record.get("status"),
            "operation": result.get("operation"),
            "error": None if accepted else public_error},
            status=200 if accepted else 409)

    async def handle_reboot_presentation_ack(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        manager = getattr(self.orchestrator, "reboot_manager", None)
        if manager is None:
            return web.json_response({"ok": False, "error": "reboot unavailable"}, status=503)
        try:
            payload = await request.json()
            if not isinstance(payload, dict) or not str(payload.get("agent_id") or "").strip():
                raise ValueError("agent_id is required")
            result = manager.acknowledge_start_presentation(
                request.match_info["operation_id"], owner_id=owner,
                agent_id=str(payload["agent_id"]), sequence=payload.get("sequence"),
                message_id=payload.get("message_id"),
            )
        except (ValueError, TypeError) as exc:
            return self._v1_error(exc)
        if result.get("acknowledged"):
            return web.json_response({"ok": True, **result})
        reason = result.get("reason") or "not_pending"
        status = 404 if reason == "not_found" else 400 if reason.startswith("invalid_") else 409
        return web.json_response({"ok": False, "error_code": reason}, status=status)

    def _cold_restart_receipts(self):
        from remote.restart_receipts import RestartReceiptReader
        return RestartReceiptReader(self.global_config.bridge_home,
            instance_id=str(self.global_config.instance_id))

    async def handle_reboot_operations(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        manager = getattr(self.orchestrator, "reboot_manager", None)
        if manager is None:
            return web.json_response({"ok": False, "error_code": "reboot_unavailable"}, status=503)
        operations = manager.visible_operations(owner_id=owner)
        operations.extend(await asyncio.to_thread(self._cold_restart_receipts().visible_operations, owner_id=owner))
        operations.sort(key=lambda row: (not row.get("terminal"), float(row.get("created_at") or 0)), reverse=True)
        response = web.json_response({"ok": True, "operations": operations})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def handle_chat_projection(self, request):
        """Read durable chat without crossing a fenced Agent command route."""
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        phase = "session"
        try:
            agent = str(request.match_info["name"])
            explicit = str(request.query.get("session_id") or "")
            session = self.session_store.get_session(explicit, owner_id=owner, agent_id=agent, include_deleted=False) if explicit else self.session_store.resolve_primary_session(owner_id=owner, agent_id=agent)
            phase = "validate"
            limit = int(request.query.get("limit", 50))
            if not 1 <= limit <= 200:
                raise ValueError("invalid projection limit")
            offset = int(request.query["offset"]) if "offset" in request.query else None
            cursor = int(request.query["message_cursor"]) if "message_cursor" in request.query else None
            history_generation = int(request.query["history_generation"]) if "history_generation" in request.query else None
            if any(value is not None and not 0 <= value <= 9007199254740991 for value in (offset, cursor)):
                raise ValueError("invalid projection cursor")
            if history_generation is not None and history_generation < 1:
                raise ValueError("invalid history generation")
            phase = "read"
            projection = build_chat_projection(self.session_store, session=session, owner_id=owner, limit=limit,
                offset=offset, after_message_ordinal=cursor, known_history_generation=history_generation, include_command_ui=True)
            response = web.json_response({"ok": True, "chat_projection_version": 2, "projection": projection})
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception as exc:
            from orchestrator.operation_failures import OperationRejected
            if isinstance(exc, (SessionNotFound, SessionConflict)) or (
                phase == "validate" and isinstance(exc, (ValueError, TypeError))
            ):
                return self._v1_error(exc)
            if phase == "read" and isinstance(exc, (ValueError, TypeError)):
                exc = OperationRejected("response_invalid")
            return self._admin_operation_failure_response(request, exc,
                operation="chat_projection", phase=phase, readonly=True,
                error_code="chat_projection_unavailable", status=503)

    async def handle_reboot_operation(self, request):
        owner = self._v1_owner_id(request)
        if owner is None:
            return self._v1_error(ValueError("not authenticated"), status=401)
        manager = getattr(self.orchestrator, "reboot_manager", None)
        if manager is None:
            return web.json_response({"ok": False, "error": "reboot unavailable"}, status=503)
        try:
            after = int(request.query.get("after_sequence", 0))
            agent = str(request.query.get("agent_id") or "").strip()
            if not agent or after < 0:
                raise ValueError("agent_id and non-negative after_sequence are required")
            operation_id = request.match_info["operation_id"]
            if operation_id.startswith("rst_"):
                operation = await asyncio.to_thread(self._cold_restart_receipts().operation,
                    operation_id, owner_id=owner, agent_id=agent)
            else:
                operation = manager.operation(operation_id, owner_id=owner, agent_id=agent,
                    after_sequence=after)
        except ValueError as exc:
            return self._v1_error(exc)
        if operation is None:
            return web.json_response({"ok": False, "error": "operation not found"}, status=404)
        response = web.json_response({"ok": True, "operation": operation})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def handle_admin_reboot_agent_status(self, request):
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "error": "admin auth failed"}, status=403)
        manager = getattr(self.orchestrator, "reboot_manager", None)
        if manager is None:
            return web.json_response({"ok": False, "error": "reboot unavailable"}, status=503)
        try:
            record = manager.receipts.get(request.match_info["operation_id"])
        except (OSError, ValueError):
            return web.json_response({"ok": False, "error": "receipt unavailable"}, status=503)
        if record is None:
            return web.json_response({"ok": False, "error": "operation not found"}, status=404)
        return web.json_response({"ok": True, "operation_id": record["id"],
            "status": record["status"], "targets": record["targets"], "reason": record.get("reason")})

    async def handle_admin_start_agent(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        if self.orchestrator is None:
            return web.json_response(
                {"ok": False, "error": "orchestrator unavailable"}, status=503
            )
        payload = await request.json()
        agent_name = payload.get("agent") or payload.get("agentId")
        if not agent_name:
            return web.json_response(
                {"ok": False, "error": "agent is required"}, status=400
            )
        ok, message = await self.orchestrator.start_agent(str(agent_name))
        status = 200 if ok else 400
        return web.json_response(
            {"ok": ok, "agent": agent_name, "message": message}, status=status
        )

    async def handle_admin_stop_agent(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        if self.orchestrator is None:
            return web.json_response(
                {"ok": False, "error": "orchestrator unavailable"}, status=503
            )
        payload = await request.json()
        agent_name = payload.get("agent") or payload.get("agentId")
        if not agent_name:
            return web.json_response(
                {"ok": False, "error": "agent is required"}, status=400
            )
        ok, message = await self.orchestrator.stop_agent(str(agent_name))
        if ok:
            # A stopped Agent is no longer a running runtime, so the health
            # projection must stop reporting it as online/connected.
            self._reconcile_startup_health("agent_stop")
        status = 200 if ok else 400
        return web.json_response(
            {"ok": ok, "agent": agent_name, "message": message}, status=status
        )

    async def handle_admin_shutdown(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        if self.orchestrator is None:
            return web.json_response(
                {"ok": False, "error": "orchestrator unavailable"}, status=503
            )
        payload = await request.json() if request.can_read_body else {}
        reason = str((payload or {}).get("reason") or "admin-api")
        self.orchestrator.request_shutdown(reason=reason)
        return web.json_response(
            {"ok": True, "message": f"Shutdown requested ({reason})."}
        )

    async def handle_admin_notify(self, request):
        if not self._check_admin_auth(request):
            return web.json_response(
                {"ok": False, "error": "admin auth failed"}, status=403
            )
        payload = await request.json() if request.can_read_body else {}
        origin = payload.get("origin")
        if origin is not None:
            from orchestrator.reboot_receipts import clean_origin

            try:
                origin = clean_origin(origin)
                publication_id = payload.get("publication_id")
                if not origin.get("session_id") or not isinstance(publication_id, str) or not 1 <= len(publication_id) <= 200:
                    raise ValueError("Session-bound notice identity is required")
            except (ValueError, TypeError) as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        agent_name = str(payload.get("agent") or payload.get("agentId") or "").strip()
        text = str(payload.get("text") or payload.get("message") or "").strip()
        message_key = str(payload.get("message_key") or "").strip()
        message_args = payload.get("message_args") or {}
        legacy_restart_prefixes = {
            "HASHI restart verified for ": "api.restart.completed",
            "HASHI restart failed for ": "api.restart.failed_notice",
        }
        if not message_key:
            for prefix, key in legacy_restart_prefixes.items():
                if text.startswith(prefix):
                    instance = (
                        text[len(prefix) :].split(".", 1)[0].split(" at ", 1)[0]
                    )
                    message_key = key
                    message_args = {"instance": instance.strip() or "HASHI"}
                    break
        if not agent_name:
            return web.json_response(
                {"ok": False, "error": "agent is required"}, status=400
            )
        runtime = self._runtime_map().get(agent_name)
        if origin is not None:
            # Admin transport authentication is not a substitute for the
            # frozen PAO scope. No Worker is needed to publish into that scope.
            owner = SessionStore.owner_id_for(self.global_config)
            if origin.get("owner_id") != owner:
                return web.json_response(
                    {"ok": False, "error": "notice owner does not match"}, status=403
                )
            try:
                session = self.session_store.get_session(
                    origin["session_id"], owner_id=owner, agent_id=agent_name,
                    include_deleted=False,
                )
            except SessionNotFound:
                return web.json_response(
                    {"ok": False, "error": "notice session not found"}, status=404
                )
            if (session["session_kind"] != SESSION_KIND_CONVERSATION
                    or session["status"] != "active"
                    or session["context_generation"] != origin["context_generation"]):
                return web.json_response(
                    {"ok": False, "error": "notice session context changed"}, status=409
                )
        elif runtime is None:
            return web.json_response(
                {"ok": False, "error": "agent not found"}, status=404
            )
        if message_key:
            allowed_keys = {
                "api.restart.completed",
                "api.restart.completed_degraded",
                "api.restart.failed_detail",
                "api.restart.qualification_failed",
                "api.restart.failed_notice",
            }
            if message_key not in allowed_keys:
                return web.json_response(
                    {"ok": False, "error": "message_key is not supported"},
                    status=400,
                )
            if not isinstance(message_args, Mapping):
                return web.json_response(
                    {"ok": False, "error": "message_args must be an object"},
                    status=400,
                )
            locale = normalize_locale(payload.get("ui_locale")) if origin else preferred_locale(runtime)
            if message_key in {"api.restart.completed", "api.restart.completed_degraded"}:
                from orchestrator.reboot_ui import render_restart_completion

                text = render_restart_completion(message_key, message_args, locale=locale)
            else:
                render_args = {"instance": str(message_args.get("instance") or "HASHI").strip()}
                if message_key == "api.restart.failed_detail":
                    render_args["stage"] = str(
                        message_args.get("stage") or "unknown stage"
                    ).strip()[:100]
                    render_args["reason"] = str(
                        message_args.get("reason")
                        or "restart verification did not confirm the new process"
                    ).strip()[:500]
                text = tr(message_key, locale=locale, **render_args)
        # Workbench renders Markdown for agent replies by default; callers may
        # opt back into plain text explicitly. Rendered system notices
        # (message_key receipts) stay plain text so machine-formatted restart
        # and failure text is never reinterpreted as Markdown.
        #
        # A missing field and an explicit value are different requests: only an
        # absent field may fall back to the stored format of an already
        # published notice, so pre-upgrade publishers that never sent this
        # field keep getting their original receipt instead of a 409.
        content_format = "markdown"
        content_format_supplied = "content_format" in payload
        if content_format_supplied:
            raw_content_format = payload.get("content_format")
            if not isinstance(raw_content_format, str):
                return web.json_response(
                    {
                        "ok": False,
                        "error": "content_format must be 'markdown' or 'plain-text'",
                    },
                    status=400,
                )
            requested_format = raw_content_format.strip().casefold()
            if requested_format not in _ADMIN_NOTIFY_CONTENT_FORMATS:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "content_format must be 'markdown' or 'plain-text'",
                    },
                    status=400,
                )
            content_format = requested_format
        if message_key:
            content_format = "plain-text"
        audio = payload.get("audio")
        from orchestrator.notify_attachments import notify_attachment_response

        file_notice = await notify_attachment_response(
            self,
            payload,
            agent_name,
            owner=(
                SessionStore.owner_id_for(self.global_config)
                if origin is not None
                else None
            ),
            origin=origin,
        )
        if file_notice is not None:
            return file_notice
        surface = str(payload.get("surface") or "").strip().casefold()
        mirror_agentpresence = payload.get("mirror_agentpresence")
        if mirror_agentpresence is not None and type(mirror_agentpresence) is not bool:
            return web.json_response(
                {"ok": False, "error": "mirror_agentpresence must be a boolean"},
                status=400,
            )
        mirror_requested = mirror_agentpresence is True
        workbench_only = bool(payload.get("workbench_only")) or surface == "workbench"
        if audio is not None:
            if origin is not None and origin.get("surface") == "telegram":
                return web.json_response(
                    {"ok": False, "error": "audio notifications are workbench-only"},
                    status=400,
                )
            if not isinstance(audio, Mapping):
                return web.json_response(
                    {"ok": False, "error": "audio must be an object"}, status=400
                )
            raw_b64 = audio.get("data_base64")
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                return web.json_response(
                    {"ok": False, "error": "audio.data_base64 is required"}, status=400
                )
            media_type = str(audio.get("media_type") or "").strip().casefold()
            if not media_type.startswith("audio/"):
                return web.json_response(
                    {"ok": False, "error": "audio.media_type must be an audio/* MIME type"},
                    status=400,
                )
            from orchestrator.audio_assets import (
                AudioAssetError,
                MAX_AUDIO_ASSET_BYTES,
                normalize_audio_format,
                validate_audio_signature,
            )

            try:
                audio_bytes = base64.b64decode(raw_b64, validate=True)
                if not audio_bytes or len(audio_bytes) > MAX_AUDIO_ASSET_BYTES:
                    raise AudioAssetError("audio payload size out of bounds")
                audio_format = normalize_audio_format(None, mime_type=media_type)
                declared_format = audio.get("format")
                if declared_format is not None and str(declared_format).strip():
                    if normalize_audio_format(declared_format) != audio_format:
                        raise AudioAssetError(
                            "audio.format does not match audio.media_type"
                        )
                validate_audio_signature(audio_bytes, audio_format)
            except (ValueError, AudioAssetError) as exc:
                return web.json_response(
                    {"ok": False, "error": str(exc)}, status=400
                )
            pub_id = str(payload.get("publication_id") or "").strip() or (
                f"admin-notify-{uuid4().hex}"
            )
            if len(pub_id) > 200:
                return web.json_response(
                    {"ok": False, "error": "publication_id is too long"}, status=400
                )
            raw_name = str(audio.get("filename") or f"voice-notice.{audio_format}").strip()
            safe_name = Path(raw_name).name or f"voice-notice.{audio_format}"
            semantic_role = str(audio.get("semantic_role") or "voice_message").strip().casefold()
            presentation_role = str(audio.get("presentation_role") or "voice").strip().casefold()
            owner = SessionStore.owner_id_for(self.global_config)
            target_runtime = runtime or SimpleNamespace(
                global_config=self.global_config,
                session_store=self.session_store,
                name=agent_name,
            )
            from orchestrator import runtime_session

            try:
                published = runtime_session.publish_frontend_media_notification(
                    target_runtime,
                    filename=safe_name,
                    media_type=media_type,
                    payload=audio_bytes,
                    sha256=hashlib.sha256(audio_bytes).hexdigest(),
                    caption=text,
                    publication_id=pub_id,
                    surface="workbench",
                    channel_key="workbench",
                    semantic_role=semantic_role,
                    presentation_role=presentation_role,
                    explicit_owner_id=owner,
                    explicit_session_id=origin["session_id"] if origin else None,
                    expected_context_generation=(
                        origin["context_generation"] if origin else None
                    ),
                    origin_only=True,
                )
            except (ValueError, AudioAssetError) as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
            except (SessionConflict, IdempotencyConflict) as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=409)
            mirror_receipt = {"status": "skipped", "reason": "not_requested"}
            if mirror_requested:
                mirror_receipt = await _admin_notice_mirror_receipt(
                    self.global_config,
                    agent_name,
                    published,
                    text,
                    audio=audio_bytes,
                    media_type=media_type,
                )
            return web.json_response(
                {
                    "ok": True,
                    "agent": agent_name,
                    "surface": "workbench",
                    "workbench_only": True,
                    "publication_id": pub_id,
                    "session_id": published["session_id"],
                    "message_id": published["message_id"],
                    "delivery_event_id": published["delivery_event_id"],
                    "attachment_id": published["attachment_id"],
                    "agentpresence_mirrored": (
                        mirror_receipt.get("status") == "delivered"
                    ),
                    "agentpresence_mirror": mirror_receipt,
                }
            )
        if not text:
            return web.json_response(
                {"ok": False, "error": "text is required"}, status=400
            )
        if workbench_only:
            if origin is not None and origin.get("surface") == "telegram":
                return web.json_response(
                    {"ok": False, "error": "workbench-only notifications cannot target telegram origin"},
                    status=400,
                )
            pub_id = str(payload.get("publication_id") or "").strip() or (
                f"admin-notify-{uuid4().hex}"
            )
            if len(pub_id) > 200:
                return web.json_response(
                    {"ok": False, "error": "publication_id is too long"}, status=400
                )
            owner = SessionStore.owner_id_for(self.global_config)
            target_runtime = runtime or SimpleNamespace(
                global_config=self.global_config,
                session_store=self.session_store,
                name=agent_name,
            )
            from orchestrator import runtime_session
            from orchestrator.frontend_delivery import freeze_run_delivery_route

            try:
                published = runtime_session.publish_frontend_message(
                    target_runtime,
                    role="assistant",
                    text=text,
                    source="frontend.runtime_notice",
                    publication_id=pub_id,
                    surface="workbench",
                    channel_key="workbench",
                    explicit_owner_id=owner,
                    explicit_session_id=origin["session_id"] if origin else None,
                    expected_context_generation=(
                        origin["context_generation"] if origin else None
                    ),
                    content_format=content_format,
                    # Without an explicit format, a retry of an already
                    # published ordinary notice keeps the format it was
                    # stored with; new notices still default to Markdown.
                    # System receipts (message_key) are pinned to plain text
                    # and must never inherit a stored Markdown format: that
                    # stays a genuine conflict, exactly as before.
                    adopt_stored_content_format=(
                        not content_format_supplied and not message_key
                    ),
                    presentation_channel="notification",
                    # A rendered receipt is HASHI's own status line, not the
                    # relayed agent's answer; label it at the publisher.
                    message_context=(
                        {"kind": _SYSTEM_RECEIPT_KIND} if message_key else None
                    ),
                    frozen_delivery_route=freeze_run_delivery_route(
                        message_source_id="workbench",
                        session_surface="workbench",
                        session_channel_key="workbench",
                        chat_id="workbench",
                        telegram_requested=False,
                        additional_mirrors=(),
                    ),
                )
            except SessionConflict as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=409)
            mirror_receipt = {"status": "skipped", "reason": "not_requested"}
            if mirror_requested:
                mirror_receipt = await _admin_notice_mirror_receipt(
                    self.global_config, agent_name, published, text
                )
            return web.json_response(
                {
                    "ok": True,
                    "agent": agent_name,
                    "surface": "workbench",
                    "workbench_only": True,
                    "publication_id": pub_id,
                    "session_id": published["session_id"],
                    "message_id": published["message_id"],
                    "delivery_event_id": published["delivery_event_id"],
                    "agentpresence_mirrored": (
                        mirror_receipt.get("status") == "delivered"
                    ),
                    "agentpresence_mirror": mirror_receipt,
                }
            )
        if origin:
            from html import escape
            from orchestrator.frontend_notice_delivery import deliver_notice
            from orchestrator.telegram_delivery_failover import send_runtime_notice

            result = await deliver_notice(
                self.orchestrator or self, agent_id=agent_name, origin=origin,
                text=escape(text), publication_id=publication_id, send_notice=send_runtime_notice,
                # A Remote restart receipt arrives with a message_key through
                # this origin branch; it is HASHI's own status line, not the
                # relayed agent's answer, so it keeps the same category.
                message_kind=_SYSTEM_RECEIPT_KIND if message_key else None,
            )
            return web.json_response({"ok": bool(result.get("sent")), "agent": agent_name,
                "message_id": result.get("message_id"), "delivery": result},
                status=200 if result.get("sent") else 503)
        chat_id = payload.get("chat_id")
        if chat_id is None:
            primary_chat_id = getattr(runtime, "_primary_chat_id", None)
            if callable(primary_chat_id):
                chat_id = primary_chat_id()
        if chat_id is None:
            return web.json_response(
                {"ok": False, "error": "chat_id is required"}, status=400
            )
        await runtime._send_text(int(chat_id), text)
        return web.json_response(
            {"ok": True, "agent": agent_name, "chat_id": int(chat_id)}
        )
# HASHI-Fingerprint: hfp_5536aae0751c41c2acb3188fe2d4a8c9


def _creation_allowed_backends(payload):
    """Optional backend list for the new Agent.

    ``None`` keeps the historical behaviour: every available backend is granted
    to the Agent.  A caller that names backends restricts the grant to those
    engines (plus the chosen default), which is how "tick a backend, get all of
    its models" is expressed without a per-model whitelist.
    """
    requested = payload.get("allowed_backends")
    if requested is None:
        return None
    if not isinstance(requested, list) or not requested:
        raise ValueError("allowed_backends must be a non-empty list of backend names")
    engines = []
    for entry in requested:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError("allowed_backends must be a list of backend names")
        engines.append(entry.strip())
    return tuple(dict.fromkeys(engines))
