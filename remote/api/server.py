"""
Hashi Remote API Server.

FastAPI application exposing endpoints for inter-HASHI communication:

  GET  /health          — instance info + peer list
  GET  /peers           — discovered LAN peers
  GET  /workbench/v1/status — authenticated Workbench gateway status
  *    /workbench/v1/proxy/api/* — authenticated local Workbench API relay
  POST /hchat           — receive hchat from remote, relay to local workbench
  POST /terminal/exec   — execute shell command (auth-gated)
  POST /files/push      — receive a file and atomically write it to a path
  GET  /files/stat      — inspect a remote file path and checksum
  POST /pair/request    — initiate pairing
  GET  /pair/status     — check pairing request status
  POST /pair/approve    — approve a pending pairing request
  POST /pair/reject     — reject a pending pairing request

Adapted from Lily Remote (agent/api/server.py) — screen/input endpoints
replaced with hchat relay and terminal execution.
"""

import asyncio
import base64
import binascii
import errno
import hashlib
import json
import logging
import os
import tempfile
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from starlette.websockets import WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

_ORIGINAL_URLOPEN = urllib_request.urlopen
_LOCAL_HTTP_LOCK = threading.Lock()
_LOCAL_HTTP_CLIENT: Any = None
_LOCAL_ASYNC_HTTP_CLIENT: Any = None
_CACHED_LOCAL_WORKBENCH_HOST: str | None = None
_HASHI_LIVENESS_LOCK = threading.Lock()
_HASHI_LIVENESS_STATE: dict[str, Any] = {
    "hashi_state": "unknown",
    "hashi_running": False,
    "checked_at": 0.0,
    "health": None,
}
_HASHI_LIVENESS_LISTENER: Any = None
HASHI_LIVENESS_CACHE_TTL_SECONDS = 5.0
# Aligned with the background probe cadence in remote/main.py
# (HASHI_LIVENESS_PROBE_SECONDS). Confirmed-inactive evidence stays
# authoritative for one full probe window so repeated requests never re-walk
# TCP hosts; once the window expires, one bounded fresh probe re-judges on
# real evidence (startup/recovery). Unknown is never forced into inactive.
HASHI_INACTIVE_FAST_FAIL_TTL_SECONDS = 5.0

from orchestrator.agent_move.package import (
    AGENT_MOVE_CAPABILITY,
    AGENT_TRANSFER_LIFECYCLE_CAPABILITY,
    AgentMoveError,
)
from orchestrator.agent_move.service import (
    MAX_PACKAGE_BYTES,
    activate_agent_move,
    commit_agent_move,
    get_agent_move_status,
    finalize_agent_move,
    moved_agent_destination,
    receiver_capabilities,
    resolve_agent_transfer_target,
    rollback_agent_move,
    stage_agent_move,
)
from orchestrator.agent_move.transport_crypto import (
    ENVELOPE_OVERHEAD_BYTES,
    ENVELOPE_SCHEME,
    decrypt_package_transport,
)
from orchestrator.frontend_delivery import (
    TUI_MUTATING_PROXY_OPERATIONS,
    normalize_tui_run_delivery_policy,
)
from orchestrator.log_controls import verbose_logs_enabled
from orchestrator.pathing import instance_runtime_dir
from orchestrator.process_execution import process_is_alive
from orchestrator.runtime_defaults import DEFAULT_WORKBENCH_PORT

from ..attachments import AttachmentStore, STREAM_ATTACHMENT_CHUNK_BYTES
from ..exchange_relay import (
    RELAY_PROXY_PREFIX,
    RELAY_STATUS_PATH,
    RelayForwardError,
    decode_forward_envelope,
    decode_relay_request,
    decode_relay_response,
    encode_relay_error,
    encode_relay_request,
    encode_relay_response,
    relay_path_allowed,
)
from ..audit.logger import get_audit_logger
from ..local_http import local_http_hosts, local_http_url
from .diag_logs import DiagLogsGate, build_diag_log_roots, install_diag_logs_routes
from .lan_readiness import LanReadinessCache, MAX_REPORT_BYTES
from . import firewall_policy
from . import peer_connectivity
from ..protocol_ack import ack_state_path, load_ack_state, record_protocol_ack
from ..protocol_outbound import (
    load_outbound_state,
    outbound_state_path,
    register_outbound_correlation,
)
from ..protocol_router import validate_protocol_envelope
from ..security.auth import (
    authenticate_request_detailed,
    get_shared_token,
    has_shared_token,
    is_lan_mode,
    is_loopback_request,
    protocol_auth_mode,
    set_lan_mode,
    set_pairing_manager,
    set_shared_token,
    try_authenticate_request,
    verify_protocol_request,
    verify_token,
)
from ..security.pairing import PairingManager, PairingState
from ..security.shared_token import (
    HEADER_AUTH_SCHEME,
    HEADER_FROM_INSTANCE,
    HEADER_NONCE,
    build_auth_headers,
    build_response_auth,
    load_shared_token,
)
from ..terminal.executor import TerminalExecutor

logger = logging.getLogger(__name__)

_WORKBENCH_GATEWAY_LOG_TOKEN = re.compile(r"[A-Za-z0-9_./:-]{1,200}\Z")


def _workbench_gateway_token(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if _WORKBENCH_GATEWAY_LOG_TOKEN.fullmatch(text) else None


def _workbench_gateway_error_facts(exc: BaseException) -> dict[str, Any]:
    """Project transport identity without logging endpoint or exception text."""
    reason = getattr(exc, "reason", None)
    cause = reason if isinstance(reason, BaseException) else exc.__cause__
    source = cause or exc
    errno = getattr(source, "errno", None)
    return {
        "exception_type": type(exc).__name__,
        "cause_type": type(cause).__name__ if cause else None,
        "cause_code": _workbench_gateway_token(getattr(source, "code", None)),
        "cause_errno": errno if isinstance(errno, int) else None,
        "cause_syscall": _workbench_gateway_token(getattr(source, "syscall", None)),
    }


_WORKBENCH_GATEWAY_VERBOSE_SUCCESS_EVENTS = frozenset(
    {
        "proxy_received",
        "proxy_authenticated",
        "forward_started",
        "local_request_started",
        "local_response_headers",
        "local_response_body_started",
        "local_response_body_completed",
        "proxy_response_ready",
        "asgi_response_started",
        "asgi_response_completed",
    }
)


_WORKBENCH_GATEWAY_SLOW_REQUEST_MS = 1000


# The six per-request relay steps that used to flood INFO on every healthy
# call.  They are dropped entirely unless the request was slow, failed, or
# full diagnostics were requested with ``HASHI_VERBOSE_LOGS=1``.
_WORKBENCH_GATEWAY_PROCESS_EVENTS = frozenset(
    {
        "asgi_response_started",
        "local_response_headers",
        "local_response_body_started",
        "local_response_body_completed",
        "proxy_response_ready",
        "asgi_response_completed",
    }
)


def _workbench_gateway_log_level(event: str, facts: dict[str, Any]) -> int | None:
    """Level for one gateway lifecycle fact; ``None`` means emit nothing."""

    status = facts.get("status")
    failure_status = (
        isinstance(status, int) and not isinstance(status, bool) and status >= 400
    )
    failure_fact = any(
        facts.get(key) is not None for key in ("error_code", "exception_type")
    )
    if (
        event in _WORKBENCH_GATEWAY_VERBOSE_SUCCESS_EVENTS
        and not failure_status
        and not failure_fact
    ):
        if verbose_logs_enabled():
            return logging.INFO
        duration = facts.get("duration_ms")
        slow = (
            isinstance(duration, (int, float))
            and not isinstance(duration, bool)
            and duration >= _WORKBENCH_GATEWAY_SLOW_REQUEST_MS
        )
        if slow:
            return logging.INFO
        if event in _WORKBENCH_GATEWAY_PROCESS_EVENTS:
            return None
        return logging.DEBUG
    return logging.INFO


def _workbench_gateway_log(event: str, **facts: Any) -> None:
    """Best-effort, content-free lifecycle evidence for the loopback relay."""
    try:
        level = _workbench_gateway_log_level(event, facts)
        if level is None or not logger.isEnabledFor(level):
            return
        record = {"event": event, **{key: value for key, value in facts.items() if value is not None}}
        logger.log(
            level,
            "workbench gateway %s",
            json.dumps(record, ensure_ascii=True, sort_keys=True),
        )
    except Exception:
        return


def _workbench_gateway_trace_facts(headers: dict[str, str]) -> dict[str, Any]:
    return {
        "correlation_id": _workbench_gateway_token(headers.get("x-hashi-correlation-id")),
        "trace_id": _workbench_gateway_token(headers.get("x-hashi-trace-id")),
        "span_id": _workbench_gateway_token(headers.get("x-hashi-span-id")),
        "interaction_id": _workbench_gateway_token(headers.get("x-hashi-interaction-id")),
    }


def _workbench_gateway_trace_headers(headers: dict[str, str]) -> dict[str, str]:
    forwarded = {}
    for source, target in (
        ("x-hashi-correlation-id", "x-hashi-correlation-id"),
        ("x-hashi-trace-id", "x-hashi-trace-id"),
    ):
        value = _workbench_gateway_token(headers.get(source))
        if value:
            forwarded[target] = value
    return forwarded


class WorkbenchGatewayTransportMiddleware:
    """Observe the Remote socket boundary without reading or copying payloads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = str(scope.get("path") or "")
        if scope.get("type") != "http" or not path.startswith("/workbench/v1/proxy/api/"):
            return await self.app(scope, receive, send)
        raw_headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers") or ()
        }
        trace_facts = _workbench_gateway_trace_facts(raw_headers)
        method = str(scope.get("method") or "")
        api_path = _workbench_gateway_token(path.removeprefix("/workbench/v1/proxy/api/"))
        started = time.monotonic()
        status = None
        response_bytes = 0
        terminal = False

        async def observed_receive():
            message = await receive()
            if message.get("type") == "http.disconnect":
                _workbench_gateway_log(
                    "asgi_client_disconnected", **trace_facts, method=method,
                    api_path=api_path, status=status,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            return message

        async def observed_send(message):
            nonlocal status, response_bytes, terminal
            if message.get("type") == "http.response.start":
                status = int(message.get("status") or 0)
                _workbench_gateway_log(
                    "asgi_response_started", **trace_facts, method=method,
                    api_path=api_path, status=status,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            if message.get("type") == "http.response.body":
                response_bytes += len(message.get("body") or b"")
            try:
                await send(message)
            except BaseException as exc:
                if not terminal:
                    terminal = True
                    _workbench_gateway_log(
                        "asgi_response_send_failed", **trace_facts, method=method,
                        api_path=api_path, status=status, response_bytes=response_bytes,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        **_workbench_gateway_error_facts(exc),
                    )
                raise
            if (
                message.get("type") == "http.response.body"
                and not message.get("more_body", False)
                and not terminal
            ):
                terminal = True
                _workbench_gateway_log(
                    "asgi_response_completed", **trace_facts, method=method,
                    api_path=api_path, status=status, response_bytes=response_bytes,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

        try:
            return await self.app(scope, observed_receive, observed_send)
        except BaseException as exc:
            if not terminal:
                terminal = True
                _workbench_gateway_log(
                    "asgi_request_failed", **trace_facts, method=method,
                    api_path=api_path, status=status, response_bytes=response_bytes,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    **_workbench_gateway_error_facts(exc),
                )
            raise

# These are set by main.py after startup
_instance_info: dict = {}
_peer_registry = None
_pairing_manager: Optional[PairingManager] = None
_terminal_executor: Optional[TerminalExecutor] = None
_protocol_manager = None
_exchange_transport = None
_lan_readiness_cache: Optional[LanReadinessCache] = None
_hashi_root: Optional[str] = None
_control_hashi_root: Optional[str] = None
_control_code_root: Optional[str] = None
_workbench_port: int = DEFAULT_WORKBENCH_PORT
_attachment_store: Optional[AttachmentStore] = None
_HCHAT_HEADER_RE = re.compile(r"^\[hchat from (?P<agent>\w+)(?:@(?P<instance>[\w-]+))?\]\s*(?P<body>.*)$", re.DOTALL)
API_PROTOCOL_CAPABILITIES = [
    "protocol_announce_v1",
    "protocol_directory_v1",
    "protocol_outbound_correlation_v1",
    "protocol_ack_v1",
    "protocol_reply_v1",
    "workbench_gateway_v1",
    "frontend_events_sse_v1",
    "version_query_v1",
    "tui_proxy_v1",
    "restart_origin_delivery_v1",
    AGENT_MOVE_CAPABILITY,
    AGENT_TRANSFER_LIFECYCLE_CAPABILITY,
]

_WORKBENCH_GATEWAY_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_WORKBENCH_SESSION_RUN_API_PATH = re.compile(r"^v1/sessions/[^/]+/runs/?$")
_WORKBENCH_ADMIN_COMMAND_PATH = "/api/admin/command"
_BRIDGE_HANDOFF_PROXY_TIMEOUT_SECONDS = 3590.0
# A request may declare the budget it needs on the request itself; this hop
# honours the declaration for the admin command route only, clamped to the same
# ceiling its own default already uses.
_WORKBENCH_GATEWAY_BUDGET_HEADER = "x-hashi-gateway-budget-ms"
_WORKBENCH_GATEWAY_MAX_TIMEOUT_SECONDS = 120.0
_WORKBENCH_GATEWAY_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "authorization",
        "content-type",
        "if-match",
        "if-none-match",
        "x-hashi-correlation-id",
        "x-hashi-interaction-id",
        "x-hashi-span-id",
        "x-hashi-trace-id",
        "x-workbench-session",
    }
)
_WORKBENCH_GATEWAY_RESPONSE_HEADERS = frozenset(
    {
        "cache-control",
        "content-disposition",
        "content-language",
        "content-type",
        "etag",
        "last-modified",
        "x-desktop-meta",
        "x-hashi-correlation-id",
        "x-hashi-gateway-request-id",
        "x-hashi-span-id",
        "x-hashi-trace-id",
    }
)

TUI_PROXY_OPERATIONS = {
    "health",
    "capabilities",
    "agents",
    "agent_overview",
    "scheduler_jobs",
    "background_jobs",
    "chat",
    "chat_attachment",
    "primary_session",
    "session_run",
    "session_command_invocation",
    "session_attachment_run",
    "session_workzone_attachment_run",
    "voice_state",
    "voice_profile",
    "speech",
    "run_info",
    "transcript_recent",
    "transcript_poll",
    "log_tail",
}
TUI_PROXY_MAX_TEXT_BYTES = 1_000_000
TUI_PROXY_MAX_RESPONSE_BYTES = 5_000_000
TUI_PROXY_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
# One deadline covers task preflight, runtime qualification, launch acceptance,
# and product readiness. A rejected launcher must never consume this window.
COLD_RESTART_TRANSACTION_TIMEOUT_SECONDS = 300.0
# The fixed Windows task must retire the old process before accepting the new Core.
WINDOWS_RESTART_LAUNCH_TIMEOUT_SECONDS = 90
RESTART_VERIFICATION_TIMEOUT_SECONDS = 300.0
_restart_launch_request: dict[str, Any] | None = None


def _protocol_capabilities_with_api_endpoints(capabilities: list[str]) -> list[str]:
    merged = []
    for item in list(capabilities or []) + API_PROTOCOL_CAPABILITIES:
        value = str(item or "").strip()
        if value and value not in merged:
            merged.append(value)
    return merged


def _protocol_api_state_summary() -> dict[str, Any]:
    instance_id = str(_instance_info.get("instance_id") or "hashi")
    outbound = load_outbound_state(outbound_state_path(instance_id))
    ack = load_ack_state(ack_state_path(instance_id))
    return {
        "outbound_correlation_count": len(outbound),
        "ack_count": len(ack),
    }


def _redacted_protocol_status() -> dict[str, Any]:
    status = _protocol_manager.get_protocol_status() if _protocol_manager is not None else {}
    capabilities = []
    remote_supervisor = {}
    if status:
        capabilities = list(status.get("capabilities") or [])
        remote_supervisor = dict(status.get("remote_supervisor") or {})
    discovery = dict(status.get("discovery") or {})
    credential = dict(status.get("credential") or {})
    capabilities = _protocol_capabilities_with_api_endpoints(capabilities)
    return {
        "protocol_version": status.get("protocol_version", "2.0"),
        "display_handle": getattr(_protocol_manager, "display_handle", f"@{str(_instance_info.get('instance_id') or 'hashi').lower()}"),
        "capabilities": capabilities,
        "remote_supervisor": remote_supervisor,
        "protocol_auth_mode": protocol_auth_mode(),
        "shared_token_configured": has_shared_token(),
        "discovery": discovery,
        "credential": {
            "configured": bool(credential.get("configured", has_shared_token())),
            "generation": int(credential.get("generation") or 1),
            "last_reload_at": int(credential.get("last_reload_at") or 0),
            "rehandshake_required": bool(credential.get("rehandshake_required")),
            "configuration_state": str(credential.get("configuration_state") or "unknown"),
            "configuration_error": str(credential.get("configuration_error") or ""),
        },
        "lan_mode": is_lan_mode(),
        "trusted_view": False,
    }


# ─────────────────────────────────────────────────────────────
# Pydantic models
# ─────────────────────────────────────────────────────────────

class HchatPayload(BaseModel):
    from_instance: str          # e.g. "HASHI9"
    from_agent: Optional[str] = None
    to_agent: str               # e.g. "lily"
    text: str                   # The message content (already formatted)
    message_id: str
    originated_at: str
    idempotency_key: str
    conversation_id: Optional[str] = None
    message_type: str = "agent_message"
    in_reply_to: Optional[str] = None
    to_instance: Optional[str] = None  # Final target when a configured exchange relays
    source_hchat_format: bool = False  # If True, text is raw hchat format
    reply_route: Optional[dict] = None  # Sender's routing info for reply delivery
    authorization_message_id: Optional[str] = None
    authorization_resources: list[str] = []
    private_authorization_proofs: list[dict[str, Any]] = []


class TerminalExecPayload(BaseModel):
    command: str
    cwd: Optional[str] = None


class FilePushPayload(BaseModel):
    dest_path: str
    content_b64: str
    sha256: Optional[str] = None
    overwrite: bool = False
    create_dirs: bool = True


class AgentMoveStagePayload(BaseModel):
    from_instance: str
    encryption: str
    package_b64: str
    sha256: str
    operation: str = "legacy_move"
    target_agent_id: Optional[str] = None


class AgentMoveResolvePayload(BaseModel):
    from_instance: str
    source_agent_id: str
    operation: str
    requested_agent_id: Optional[str] = None


class AgentMoveActionPayload(BaseModel):
    from_instance: str
    package_id: str


class HashiStartPayload(BaseModel):
    reason: Optional[str] = None


class HashiRestartPayload(BaseModel):
    detached: bool = False
    reason: Optional[str] = None
    target_instance: Optional[str] = None
    requester_agent: Optional[str] = None
    request_source: Optional[str] = None
    notify_agent: Optional[str] = None
    notify_via: Optional[str] = None
    notify_origin: Optional[dict[str, Any]] = None
    notify_locale: Optional[str] = None


class HashiRebootPayload(BaseModel):
    agent: str
    mode: str = "min"
    reason: Optional[str] = None
    fallback_restart: bool = True


class PairRequestPayload(BaseModel):
    client_id: str
    client_name: str


class ProtocolHandshakePayload(BaseModel):
    from_instance: str
    display_name: Optional[str] = None
    display_handle: Optional[str] = None
    protocol_version: str = "2.0"
    capabilities: list[str] = []
    hashi_version: Optional[str] = None
    agents: list[dict] = []
    agent_directory: dict = {}
    remote_port: Optional[int] = None          # Sender's own Hashi Remote port
    workbench_port: Optional[int] = None       # Sender's workbench port
    platform: Optional[str] = None             # Sender's platform
    host_identity: Optional[str] = None
    environment_kind: Optional[str] = None
    remote_supervisor: dict = {}
    address_candidates: list[dict] = []
    observed_candidates: list[dict] = []


class ProtocolMessagePayload(BaseModel):
    message_id: str
    idempotency_key: str
    conversation_id: str
    in_reply_to: Optional[str] = None
    from_instance: str
    from_agent: str
    to_instance: str
    to_agent: str
    body: dict
    hop_count: int = 0
    ttl: int = 8
    route_trace: list[str] = []
    message_type: str = "agent_message"
    originated_at: Optional[str] = None
    created_at: Optional[str] = None
    private_authorization_proofs: list[dict[str, Any]] = []
    authorization_resources: list[str] = []


class ProtocolOutboundRegisterPayload(BaseModel):
    message_id: str
    conversation_id: str
    from_instance: str
    from_agent: str
    to_instance: str
    to_agent: str
    state: str = "sending"
    result: Optional[dict] = None
    reply_policy: Optional[str] = None


class ProtocolAckPayload(BaseModel):
    message_id: str
    conversation_id: str
    from_instance: str
    to_instance: str
    state: str = "ack"
    details: Optional[dict] = None


class ExchangeMessagePayload(BaseModel):
    """Narrow local request; never exposes another Remote capability."""

    from_instance: str
    from_agent: str
    to_address: str
    text: str
    message_id: str
    originated_at: str
    idempotency_key: str
    conversation_id: Optional[str] = None
    message_type: str = "agent_message"
    in_reply_to: Optional[str] = None
    expires_in_seconds: int = 600
    authorization_resources: list[str] = []
    private_authorization_proofs: list[dict[str, Any]] = []


class TuiProxyRequest(BaseModel):
    """Loopback TUI request routed through an authenticated Remote peer."""

    target_instance: str
    operation: str
    agent: Optional[str] = None
    text: Optional[str] = None
    client_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    ui_locale: Optional[str] = None
    delivery_policy: Optional[dict[str, Any]] = None
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    request_id: Optional[str] = None
    command: Optional[str] = None
    arguments: Optional[list[str]] = None
    context_generation: Optional[int] = None
    voice_profile: Optional[str] = None
    attachment: Optional[dict[str, Any]] = None
    workzone_ref: Optional[str] = None
    originated_at: Optional[str] = None
    offset: int = 0
    history_generation: Optional[int] = None
    limit: int = 20


class ProtocolTuiRequest(BaseModel):
    """Authenticated peer-to-peer form of a restricted TUI request."""

    from_instance: str
    operation: str
    agent: Optional[str] = None
    text: Optional[str] = None
    client_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    ui_locale: Optional[str] = None
    delivery_policy: Optional[dict[str, Any]] = None
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    request_id: Optional[str] = None
    command: Optional[str] = None
    arguments: Optional[list[str]] = None
    context_generation: Optional[int] = None
    voice_profile: Optional[str] = None
    attachment: Optional[dict[str, Any]] = None
    workzone_ref: Optional[str] = None
    originated_at: Optional[str] = None
    offset: int = 0
    history_generation: Optional[int] = None
    limit: int = 20


class AttachmentUploadPayload(BaseModel):
    message_id: str
    from_instance: str
    attachment_id: str
    filename: str
    mime_type: Optional[str] = None
    content_b64: str
    sha256: Optional[str] = None


class AttachmentStreamBeginPayload(BaseModel):
    message_id: str
    from_instance: str
    attachment_id: str
    filename: str
    mime_type: Optional[str] = None
    size_bytes: int
    sha256: str


class AttachmentStreamFinishPayload(BaseModel):
    message_id: str
    from_instance: str
    pending_upload_id: str


class AttachmentCommitItem(BaseModel):
    attachment_id: str
    pending_upload_id: str
    filename: Optional[str] = None
    mime_type: Optional[str] = None
    size_bytes: Optional[int] = None
    sha256: Optional[str] = None
    caption: Optional[str] = None


class AttachmentCancelPayload(BaseModel):
    message_id: str
    from_instance: str
    pending_upload_ids: list[str]
    reason: Optional[str] = None


class ProtocolMessageWithAttachmentsPayload(BaseModel):
    message_id: str
    idempotency_key: str
    conversation_id: str
    in_reply_to: Optional[str] = None
    from_instance: str
    from_agent: str
    to_instance: str
    to_agent: str
    body: dict
    attachments: list[AttachmentCommitItem]
    hop_count: int = 0
    ttl: int = 8
    route_trace: list[str] = []
    message_type: str = "agent_message"
    originated_at: Optional[str] = None
    created_at: Optional[str] = None
    private_authorization_proofs: list[dict[str, Any]] = []
    authorization_resources: list[str] = []


# ─────────────────────────────────────────────────────────────
# App factory
# ─────────────────────────────────────────────────────────────

MAX_FILE_PUSH_BYTES = 256 * 1024 * 1024


async def _bounded_request_body(request: Request, *, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > int(limit):
            raise ValueError(f"request body exceeds max of {int(limit)} bytes")
    return bytes(body)


def _shared_token_response(
    request: Request,
    content: dict[str, Any],
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Authenticate a receiver response against its request nonce."""

    payload = dict(content)
    shared_token = get_shared_token()
    request_nonce = str(request.headers.get(HEADER_NONCE) or "").strip()
    if shared_token and request_nonce:
        payload["response_auth"] = build_response_auth(
            shared_token=shared_token,
            request_nonce=request_nonce,
            payload=payload,
        )
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


def _agent_move_response(
    request: Request,
    content: dict[str, Any],
    *,
    status_code: int = 200,
) -> JSONResponse:
    """Authenticate an Agent Move receiver response against its request nonce.

    Request HMAC protects the target from an impersonated source. This proof
    provides the other half of the exchange: the source must not disable its
    local Agent after accepting a forged success response from another host.
    """
    return _shared_token_response(request, content, status_code=status_code)


def _resolve_file_push_destination(dest_path: str) -> Path:
    raw = str(dest_path or "").strip()
    if not raw:
        raise ValueError("dest_path is required")
    if "\x00" in raw:
        raise ValueError("dest_path contains an invalid NUL byte")

    expanded = Path(raw).expanduser()
    if expanded.is_absolute():
        return expanded

    if _hashi_root:
        root = Path(_hashi_root).resolve()
        resolved = (root / expanded).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("relative dest_path must stay inside the Hashi root")
        return resolved

    raise ValueError("relative dest_path is not allowed because Hashi root is unavailable")


def _decode_file_push_content(payload: FilePushPayload) -> tuple[bytes, str]:
    try:
        data = base64.b64decode(payload.content_b64.encode("ascii"), validate=True)
    except Exception as exc:
        raise ValueError(f"content_b64 is not valid base64: {exc}") from exc

    if len(data) > MAX_FILE_PUSH_BYTES:
        raise ValueError(f"file exceeds max size of {MAX_FILE_PUSH_BYTES} bytes")

    digest = hashlib.sha256(data).hexdigest()
    expected = str(payload.sha256 or "").strip().lower()
    if expected and expected != digest:
        raise ValueError("sha256 mismatch")
    return data, digest


def _attachment_summary_lines(
    attachments: list[dict[str, Any]], *, message_id: str
) -> list[str]:
    lines = ["", "[Remote attachments]"]
    for item in attachments:
        filename = str(item.get("filename") or "attachment")
        size_bytes = int(item.get("size_bytes") or 0)
        mime_type = str(item.get("mime_type") or "application/octet-stream")
        attachment_id = str(item.get("attachment_id") or "attachment")
        attachment_ref = f"attachment:{message_id}:{attachment_id}"
        line = (
            f"- {filename} ({mime_type}, {size_bytes} bytes); "
            f"attachment_id={attachment_id}; attachment_ref={attachment_ref}"
        )
        if mime_type.casefold().startswith("image/"):
            line += f"; image_ref={attachment_ref}"
        lines.append(line)
    return lines


def _merge_attachment_text(
    body: dict[str, Any], attachments: list[dict[str, Any]], *, message_id: str
) -> dict[str, Any]:
    merged = dict(body or {})
    base_text = str((body or {}).get("text") or "").strip()
    attachment_block = "\n".join(
        _attachment_summary_lines(attachments, message_id=message_id)
    )
    merged["text"] = f"{base_text}{attachment_block}" if base_text else attachment_block.strip()
    merged["attachments"] = attachments
    return merged


def _post_json_with_optional_hmac(url: str, payload: dict[str, Any], *, timeout: int = 15) -> dict[str, Any]:
    body_bytes = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    shared_token = get_shared_token()
    if shared_token:
        headers.update(
            build_auth_headers(
                shared_token=shared_token,
                method="POST",
                path=urlsplit(url).path,
                from_instance=str(_instance_info.get("instance_id") or ""),
                body_bytes=body_bytes,
            )
        )
    req = urllib_request.Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            result = json.loads(body) if body else {}
        except Exception:
            raise
        if isinstance(result, dict):
            result["__http_status"] = exc.code
        return result


def _peer_has_completed_handshake(instance_id: str) -> tuple[bool, str, Any]:
    """Require a target whose Remote handshake has completed.

    Liveness and advertised capabilities are discovery hints, not additional
    authority. The actual authenticated request and response determine
    whether the target operation is currently available.
    """
    peer = (
        _peer_registry.get_peer(str(instance_id or "").upper())
        if _peer_registry
        else None
    )
    if peer is None:
        return False, "peer_not_found", None
    properties = dict(getattr(peer, "properties", None) or {})
    handshake_state = str(properties.get("handshake_state") or "").strip().lower()
    if handshake_state != "handshake_accepted":
        return False, "handshake_required", peer
    return True, "ok", peer


def _validate_tui_proxy_payload(payload: ProtocolTuiRequest) -> tuple[bool, str]:
    operation = str(payload.operation or "").strip().lower()
    if operation not in TUI_PROXY_OPERATIONS:
        return False, "operation_not_allowed"
    if operation in {
        "agent_overview",
        "scheduler_jobs",
        "background_jobs",
        "chat",
        "chat_attachment",
        "primary_session",
        "session_run",
        "session_command_invocation",
        "session_attachment_run",
        "session_workzone_attachment_run",
        "voice_state",
        "voice_profile",
        "speech",
        "transcript_recent",
        "transcript_poll",
    }:
        agent = str(payload.agent or "").strip()
        if not agent or len(agent) > 128 or any(ord(ch) < 32 for ch in agent):
            return False, "invalid_agent"
    if operation in {"chat", "chat_attachment", "session_run", "session_attachment_run", "session_workzone_attachment_run"}:
        text = str(payload.text or "")
        if operation in {"chat", "session_run"} and not text.strip():
            return False, "invalid_text"
        if len(text.encode("utf-8")) > TUI_PROXY_MAX_TEXT_BYTES:
            return False, "invalid_text"
        ui_locale = str(payload.ui_locale or "")
        if len(ui_locale) > 32 or any(ord(character) < 32 for character in ui_locale):
            return False, "invalid_ui_locale"
        if payload.delivery_policy is not None:
            try:
                normalize_tui_run_delivery_policy(
                    payload.delivery_policy,
                    client_id=str(payload.client_id or ""),
                )
            except ValueError:
                return False, "invalid_delivery_policy"
    if operation in {"session_run", "session_attachment_run", "session_workzone_attachment_run"}:
        session_id = str(payload.session_id or "").strip()
        if (
            not session_id
            or len(session_id) > 200
            or session_id in {".", ".."}
            or "/" in session_id
            or chr(92) in session_id
            or any(ord(character) < 33 for character in session_id)
        ):
            return False, "invalid_run_identity"
        key = str(payload.idempotency_key or "")
        if (
            not key
            or len(key) > 128
            or any(
                not (character.isalnum() or character in "._:-")
                for character in key
            )
        ):
            return False, "invalid_idempotency_key"
        if operation == "session_run" and (
            payload.attachment is not None or payload.workzone_ref is not None
        ):
            return False, "invalid_attachment_source"
        if payload.delivery_policy is None:
            return False, "invalid_delivery_policy"
    if operation == "session_command_invocation":
        session_id = str(payload.session_id or "").strip()
        request_id = str(payload.request_id or "").strip()
        client_id = str(payload.client_id or "").strip()
        command = str(payload.command or "").strip().casefold()
        arguments = payload.arguments
        if (
            not session_id
            or len(session_id) > 200
            or session_id in {".", ".."}
            or "/" in session_id
            or chr(92) in session_id
            or any(ord(character) < 33 for character in session_id)
        ):
            return False, "invalid_command_identity"
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,96}", request_id) or not re.fullmatch(
            r"[A-Za-z0-9_-]{16,96}", client_id
        ):
            return False, "invalid_command_identity"
        if not re.fullmatch(r"[a-z0-9_.:-]{1,128}", command):
            return False, "invalid_command"
        if (
            not isinstance(arguments, list)
            or len(arguments) > 64
            or any(
                not isinstance(value, str) or len(value) > 4096
                for value in arguments
            )
        ):
            return False, "invalid_command_arguments"
        generation = payload.context_generation
        if type(generation) is not int or generation < 1:
            return False, "invalid_command_identity"
        locale = str(payload.ui_locale or "")
        if len(locale) > 32 or any(ord(character) < 32 for character in locale):
            return False, "invalid_ui_locale"
    if operation in {"chat_attachment", "session_attachment_run", "session_workzone_attachment_run"}:
        if bool(payload.attachment) == bool(payload.workzone_ref):
            return False, "invalid_attachment_source"
        if operation == "session_attachment_run" and payload.workzone_ref is not None:
            return False, "invalid_attachment_source"
        if operation == "session_workzone_attachment_run" and payload.attachment is not None:
            return False, "invalid_attachment_source"
        if payload.workzone_ref is not None:
            reference = str(payload.workzone_ref or "")
            if (
                not reference
                or len(reference.encode("utf-8")) > 4096
                or "\x00" in reference
            ):
                return False, "invalid_workzone_ref"
            if operation == "session_workzone_attachment_run" and (
                reference.startswith(("/", "\\"))
                or "\\" in reference
                or ":" in reference
                or any(part in {"", ".", ".."} for part in reference.split("/"))
            ):
                return False, "invalid_workzone_ref"
        else:
            attachment = payload.attachment or {}
            filename = str(attachment.get("filename") or "")
            encoded = str(attachment.get("content_b64") or "")
            if (
                not filename
                or filename in {".", ".."}
                or Path(filename).name != filename
                or len(filename) > 255
                or any(character in filename for character in ("/", "\\"))
                or any(ord(character) < 32 for character in filename)
                or len(encoded) > ((TUI_PROXY_MAX_ATTACHMENT_BYTES + 2) // 3) * 4 + 16
            ):
                return False, "invalid_attachment"
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                return False, "invalid_attachment"
            if not decoded or len(decoded) > TUI_PROXY_MAX_ATTACHMENT_BYTES:
                return False, "invalid_attachment"
            declared_size = attachment.get("size_bytes")
            if operation == "session_attachment_run" and declared_size is None:
                return False, "invalid_attachment"
            if declared_size is not None:
                try:
                    parsed_size = int(declared_size)
                except (ValueError, TypeError, OverflowError):
                    return False, "invalid_attachment"
                if parsed_size != len(decoded):
                    return False, "attachment_size_mismatch"
            declared_sha = str(attachment.get("sha256") or "")
            if operation == "session_attachment_run" and not declared_sha:
                return False, "invalid_attachment"
            if declared_sha and declared_sha != hashlib.sha256(decoded).hexdigest():
                return False, "attachment_digest_mismatch"
    if operation == "speech":
        text = str(payload.text or "")
        request_id = str(payload.request_id or "").strip()
        if not text or len(text) > 20_000:
            return False, "invalid_speech_text"
        if (
            not request_id
            or len(request_id) > 160
            or any(ord(character) < 33 for character in request_id)
        ):
            return False, "invalid_request_id"
    if operation == "voice_profile":
        profile = str(payload.voice_profile or "").strip()
        if (
            not profile
            or len(profile) > 64
            or any(not (character.isalnum() or character in {"_", "-"}) for character in profile)
        ):
            return False, "invalid_voice_profile"
    if operation == "run_info":
        for value in (payload.session_id, payload.run_id):
            identifier = str(value or "").strip()
            if (
                not identifier
                or len(identifier) > 200
                or any(ord(character) < 33 for character in identifier)
            ):
                return False, "invalid_run_identity"
    if payload.offset < 0:
        return False, "invalid_offset"
    if payload.history_generation is not None and payload.history_generation < 1:
        return False, "invalid_history_generation"
    if payload.limit < 1 or payload.limit > 200:
        return False, "invalid_limit"
    return True, "ok"


def _local_tui_session_http_request(
    host: str,
    path: str,
    *,
    method: str,
    body: bytes | None = None,
    content_type: str = "application/json",
    timeout: int = 15,
) -> tuple[int, dict[str, Any]]:
    """Use one verified local host; never retry an uncertain write elsewhere."""

    request = urllib_request.Request(
        local_http_url(_workbench_port, path, host=host),
        data=body,
        headers={"Content-Type": content_type} if body is not None else {},
        method=method,
    )
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            raw = response.read(TUI_PROXY_MAX_RESPONSE_BYTES + 1)
            if len(raw) > TUI_PROXY_MAX_RESPONSE_BYTES:
                return 502, {"ok": False, "error": "workbench_response_too_large"}
            result = json.loads(raw.decode("utf-8"))
            if not isinstance(result, dict):
                return 502, {"ok": False, "error": "invalid_workbench_response"}
            return int(getattr(response, "status", 200)), result
    except HTTPError as exc:
        raw = exc.read(TUI_PROXY_MAX_RESPONSE_BYTES + 1)
        try:
            result = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            result = {"ok": False, "error": f"Workbench HTTP {exc.code}"}
        if not isinstance(result, dict):
            result = {"ok": False, "error": str(result)}
        result.setdefault("ok", False)
        return int(exc.code), result
    except (URLError, OSError, ValueError, UnicodeDecodeError) as exc:
        logger.warning(
            "TUI Session operation outcome unavailable: method=%s path=%s error=%s",
            method, path, type(exc).__name__,
        )
        if method != "GET":
            return 502, {
                "ok": False,
                "code": "request_outcome_unknown",
                "accepted": None,
                "error": "Local HASHI may have accepted the request; check its Session before retrying",
            }
        return 503, {"ok": False, "error": "local_workbench_unreachable"}


def _local_tui_session_attachment_run(
    payload: ProtocolTuiRequest, *, host: str, timeout: int
) -> tuple[int, dict[str, Any]]:
    """Stage immutable media and bind it to exactly one canonical TUI Run."""

    valid, reason = _validate_tui_proxy_payload(payload)
    if not valid:
        return 400, {"ok": False, "error": reason}
    agent = str(payload.agent or "").strip()
    session_id = str(payload.session_id or "").strip()
    local_instance = str(_instance_info.get("instance_id") or "").strip().upper()
    status, primary = _local_tui_session_http_request(
        host, f"/api/v1/agents/{quote(agent, safe='')}/primary-session",
        method="GET", timeout=timeout,
    )
    if status >= 400 or not primary.get("ok"):
        return status, primary
    session = primary.get("session")
    if not isinstance(session, dict) or (
        str(session.get("session_id") or "") != session_id
        or str(session.get("agent_id") or "").strip().lower() != agent.lower()
        or str(session.get("instance_id") or "").strip().upper() != local_instance
    ):
        return 409, {"ok": False, "error": "primary_session_mismatch"}

    session_path = f"/api/v1/sessions/{quote(session_id, safe='')}"
    workzone_source = (
        str(payload.operation or "").strip().lower()
        == "session_workzone_attachment_run"
    )
    if workzone_source:
        stage_path = f"{session_path}/attachments/from-workzone"
        stage_body = {"reference": str(payload.workzone_ref or "")}
    else:
        attachment = dict(payload.attachment or {})
        content = base64.b64decode(str(attachment["content_b64"]), validate=True)
        stage_path = f"{session_path}/attachments"
        stage_body = {
            "filename": str(attachment["filename"]),
            "media_type": str(attachment.get("media_type") or "application/octet-stream"),
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    status, staged = _local_tui_session_http_request(
        host, stage_path, method="POST",
        body=json.dumps(stage_body).encode("utf-8"), timeout=timeout,
    )
    if status >= 400 or not staged.get("ok"):
        return status, staged
    staged_attachment = staged.get("attachment")
    attachment_id = str(
        staged_attachment.get("attachment_id") or ""
        if isinstance(staged_attachment, dict) else ""
    )
    if (
        not attachment_id or len(attachment_id) > 200
        or attachment_id in {".", ".."}
        or any(ord(char) < 33 or char in "/\\" for char in attachment_id)
    ):
        return 502, {"ok": False, "code": "invalid_attachment_stage", "error": "Server returned an invalid attachment ID"}
    if workzone_source:
        if staged_attachment.get("state") != "committed":
            return 502, {"ok": False, "code": "invalid_attachment_stage", "error": "Workzone asset was not committed"}
    else:
        attachment_path = f"{session_path}/attachments/{quote(attachment_id, safe='')}"
        status, uploaded = _local_tui_session_http_request(
            host, f"{attachment_path}/content", method="PUT", body=content,
            content_type="application/octet-stream", timeout=max(timeout, 35),
        )
        if status >= 400 or not uploaded.get("ok"):
            return status, uploaded
        status, committed = _local_tui_session_http_request(
            host, f"{attachment_path}/commit", method="POST", body=b"{}",
            timeout=timeout,
        )
        if status >= 400 or not committed.get("ok"):
            return status, committed

    text = str(payload.text or "")
    message_content: list[dict[str, str]] = []
    if text.strip():
        message_content.append({"type": "text", "text": text})
    message_content.append({"type": "attachment", "attachment_id": attachment_id})
    body: dict[str, Any] = {
        "idempotency_key": str(payload.idempotency_key or ""),
        "originated_at": str(payload.originated_at or ""),
        "surface": "tui",
        "client_id": str(payload.client_id or ""),
        "ui_locale": str(payload.ui_locale or ""),
        "delivery_policy": dict(payload.delivery_policy or {}),
        "message": {"content": message_content},
    }
    from orchestrator.message_context import seal_connector_evidence

    evidence = seal_connector_evidence(
        Path(_hashi_root) if _hashi_root else Path.cwd(),
        claims={
            "_message_source_reserved": "tui",
            "_origin_instance_evidence": {
                "id": str(payload.from_instance or "").strip().upper(),
                "assurance": "shared_network_hmac",
            },
        },
        prompt=text,
    )
    if evidence is not None:
        body["request_metadata"] = {"_connector_evidence": evidence}
    return _local_tui_session_http_request(
        host, f"{session_path}/runs", method="POST",
        body=json.dumps(body).encode("utf-8"), timeout=max(timeout, 25),
    )


def _local_workbench_tui_request(
    payload: ProtocolTuiRequest,
    *,
    timeout: int = 15,
) -> tuple[int, dict[str, Any]]:
    """Execute one allowlisted TUI operation against this instance's Workbench."""
    operation = str(payload.operation or "").strip().lower()
    agent = str(payload.agent or "").strip()
    method = "GET"
    body_bytes: bytes | None = None
    path = "/api/health"
    if operation == "capabilities":
        path = "/api/v1/capabilities"
    elif operation == "agents":
        path = "/api/agents"
    elif operation == "agent_overview":
        path = f"/api/agents/{quote(agent, safe='')}/overview"
    elif operation == "scheduler_jobs":
        path = f"/api/agents/{quote(agent, safe='')}/scheduler/jobs"
    elif operation == "background_jobs":
        path = (
            f"/api/background-jobs?agent={quote(agent, safe='')}&limit="
            f"{int(payload.limit)}"
        )
    elif operation == "primary_session":
        path = f"/api/v1/agents/{quote(agent, safe='')}/primary-session"
    elif operation == "session_run":
        path = f"/api/v1/sessions/{quote(str(payload.session_id), safe='')}/runs"
        method = "POST"
        body = {
            "idempotency_key": str(payload.idempotency_key or ""),
            "originated_at": str(payload.originated_at or ""),
            "surface": "tui",
            "client_id": str(payload.client_id or ""),
            "ui_locale": str(payload.ui_locale or ""),
            "delivery_policy": dict(payload.delivery_policy or {}),
            "message": {
                "content": [{"type": "text", "text": str(payload.text or "")}]
            },
        }
        from orchestrator.message_context import seal_connector_evidence

        connector_evidence = seal_connector_evidence(
            Path(_hashi_root) if _hashi_root else Path.cwd(),
            claims={
                "_message_source_reserved": "tui",
                "_origin_instance_evidence": {
                    "id": str(payload.from_instance or "").strip().upper(),
                    "assurance": "shared_network_hmac",
                },
            },
            prompt=str(payload.text or ""),
        )
        if connector_evidence is not None:
            body["request_metadata"] = {
                "_connector_evidence": connector_evidence
            }
        body_bytes = json.dumps(body).encode("utf-8")
    elif operation == "session_command_invocation":
        path = (
            f"/api/v1/sessions/{quote(str(payload.session_id), safe='')}"
            "/commands"
        )
        method = "POST"
        command = str(payload.command or "").strip().casefold()
        arguments = list(payload.arguments or [])
        prompt_binding = json.dumps(
            {"command": command, "arguments": arguments},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        body = {
            "command": command,
            "arguments": arguments,
            "client_id": str(payload.client_id or ""),
            "request_id": str(payload.request_id or ""),
            "ui_locale": str(payload.ui_locale or "en"),
            "context_generation": payload.context_generation,
        }
        from orchestrator.message_context import seal_connector_evidence

        connector_evidence = seal_connector_evidence(
            Path(_hashi_root) if _hashi_root else Path.cwd(),
            claims={
                "_message_source_reserved": "tui",
                "_origin_instance_evidence": {
                    "id": str(payload.from_instance or "").strip().upper(),
                    "assurance": "shared_network_hmac",
                },
            },
            prompt=prompt_binding,
        )
        if connector_evidence is not None:
            body["request_metadata"] = {
                "_connector_evidence": connector_evidence
            }
        body_bytes = json.dumps(body).encode("utf-8")
    elif operation in {"chat", "chat_attachment"}:
        path = "/api/chat"
        method = "POST"
        body = {
            "agent": agent,
            "text": str(payload.text or ""),
            "originated_at": str(payload.originated_at or ""),
        }
        if operation == "chat_attachment":
            if payload.attachment is not None:
                body["attachment"] = dict(payload.attachment)
            else:
                body["workzone_ref"] = str(payload.workzone_ref or "")
        if payload.delivery_policy is not None:
            body.update(
                {
                    "source": "tui",
                    "client_id": str(payload.client_id or ""),
                    "ui_locale": str(payload.ui_locale or ""),
                    "delivery_policy": dict(payload.delivery_policy),
                }
            )
        from orchestrator.message_context import seal_connector_evidence

        connector_evidence = seal_connector_evidence(
            Path(_hashi_root) if _hashi_root else Path.cwd(),
            claims={
                "_message_source_reserved": "tui",
                "_origin_instance_evidence": {
                    "id": str(payload.from_instance or "").strip().upper(),
                    "assurance": "shared_network_hmac",
                },
            },
            prompt=str(payload.text or ""),
        )
        if connector_evidence is not None:
            body["request_metadata"] = {
                "_connector_evidence": connector_evidence
            }
        body_bytes = json.dumps(body).encode("utf-8")
    elif operation in {"voice_state", "voice_profile"}:
        path = "/api/tui/voice"
        method = "POST"
        body = {"agent": agent}
        if operation == "voice_profile":
            body["profile"] = str(payload.voice_profile or "")
        body_bytes = json.dumps(body).encode("utf-8")
    elif operation == "speech":
        path = "/api/tui/speech"
        method = "POST"
        body_bytes = json.dumps(
            {
                "agent": agent,
                "text": str(payload.text or ""),
                "request_id": str(payload.request_id or ""),
            }
        ).encode("utf-8")
    elif operation == "run_info":
        path = (
            f"/api/v1/sessions/{quote(str(payload.session_id), safe='')}/runs/"
            f"{quote(str(payload.run_id), safe='')}"
        )
    elif operation == "transcript_recent":
        path = f"/api/transcript/{quote(agent, safe='')}?limit={int(payload.limit)}"
    elif operation == "transcript_poll":
        path = (
            f"/api/transcript/{quote(agent, safe='')}/poll?offset="
            f"{int(payload.offset)}"
        )
        if payload.history_generation is not None:
            path += f"&history_generation={int(payload.history_generation)}"
    elif operation == "log_tail":
        root = Path(_hashi_root) if _hashi_root else None
        candidates = (
            (root / "logs" / "bridge.log", root / "bridge_launch.log")
            if root is not None else ()
        )
        log_path = next((item for item in candidates if item.is_file()), None)
        if log_path is None:
            return 404, {
                "ok": False,
                "code": "log_unavailable",
                "error": "No bounded host log is available on this instance",
            }
        try:
            size = log_path.stat().st_size
            requested_offset = min(max(0, int(payload.offset)), size)
            # An initial request returns only a bounded recent tail. Later
            # requests resume at the opaque byte cursor returned below.
            start = requested_offset or max(0, size - 65_536)
            with log_path.open("rb") as stream:
                stream.seek(start)
                raw = stream.read(65_536)
                cursor = stream.tell()
            if start > 0 and requested_offset == 0:
                raw = raw.split(b"\n", 1)[-1]
            lines = raw.decode("utf-8", errors="replace").splitlines()
            return 200, {
                "ok": True,
                "instance_id": str(_instance_info.get("instance_id") or "").upper(),
                "lines": lines[-max(1, min(int(payload.limit), 200)):],
                "offset": cursor,
            }
        except OSError as exc:
            logger.warning("TUI bounded log read failed: %s", exc)
            return 503, {
                "ok": False,
                "code": "log_read_failed",
                "error": "Host log could not be read",
            }

    hosts = local_http_hosts()
    if operation in TUI_MUTATING_PROXY_OPERATIONS:
        local_instance = str(_instance_info.get("instance_id") or "").strip().upper()
        verified_host = None
        for candidate in hosts:
            health_url = local_http_url(_workbench_port, "/api/health", host=candidate)
            try:
                with urllib_request.urlopen(
                    urllib_request.Request(health_url, method="GET"),
                    timeout=min(timeout, 5),
                ) as response:
                    health = json.loads(response.read(4097).decode("utf-8"))
                if (
                    isinstance(health, dict)
                    and health.get("ok") is True
                    and bool(local_instance)
                    and str(health.get("instance_id") or "").strip().upper()
                    == local_instance
                ):
                    verified_host = candidate
                    break
                logger.warning(
                    "TUI proxy local identity mismatch: expected=%s host=%s",
                    local_instance,
                    candidate,
                )
            except (HTTPError, URLError, OSError, ValueError, UnicodeDecodeError) as exc:
                logger.debug("TUI proxy local health unavailable: host=%s error=%s", candidate, exc)
        if verified_host is None:
            return 503, {
                "ok": False,
                "code": "local_workbench_identity_unverified",
                "error": "No local HASHI Session host passed instance verification",
            }
        hosts = (verified_host,)

    if operation in {"session_attachment_run", "session_workzone_attachment_run"}:
        status, result = _local_tui_session_attachment_run(
            payload, host=hosts[0], timeout=timeout
        )
        # Only a proxy-level operation_not_allowed proves that no canonical
        # write was attempted and that legacy fallback is safe.
        return status, {**result, "canonical_operation_attempted": True}

    last_error: Exception | None = None
    for host in hosts:
        url = local_http_url(_workbench_port, path, host=host)
        headers = (
            {"Content-Type": "application/json"}
            if body_bytes is not None
            else {}
        )
        request = urllib_request.Request(
            url,
            data=body_bytes,
            headers=headers,
            method=method,
        )
        try:
            with urllib_request.urlopen(request, timeout=timeout) as response:
                raw = response.read(TUI_PROXY_MAX_RESPONSE_BYTES + 1)
                if len(raw) > TUI_PROXY_MAX_RESPONSE_BYTES:
                    return 502, {
                        "ok": False,
                        "error": "workbench_response_too_large",
                    }
                result = json.loads(raw.decode("utf-8"))
                if not isinstance(result, dict):
                    return 502, {"ok": False, "error": "invalid_workbench_response"}
                return int(getattr(response, "status", 200)), result
        except HTTPError as exc:
            raw = exc.read(TUI_PROXY_MAX_RESPONSE_BYTES + 1)
            try:
                result = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, ValueError):
                result = {"ok": False, "error": f"Workbench HTTP {exc.code}"}
            if not isinstance(result, dict):
                result = {"ok": False, "error": str(result)}
            return int(exc.code), result
        except (URLError, OSError, ValueError) as exc:
            last_error = exc
            logger.debug(
                "TUI proxy local Workbench candidate failed: "
                "operation=%s url=%s error=%s",
                operation,
                url,
                exc,
            )
            if operation in TUI_MUTATING_PROXY_OPERATIONS:
                return 502, {
                    "ok": False,
                    "code": "request_outcome_unknown",
                    "accepted": None,
                    "error": "Local HASHI may have accepted the request; check its Session before retrying",
                }
    logger.warning(
        "TUI proxy local Workbench unavailable: operation=%s error=%s",
        operation,
        last_error,
    )
    return 503, {
        "ok": False,
        "error": "local_workbench_unreachable",
        "detail": str(last_error or "no route"),
    }


def _process_exists(pid: int) -> bool:
    return process_is_alive(pid)


def _read_hashi_pid_state() -> dict[str, Any]:
    state: dict[str, Any] = {
        "pid_file_exists": False,
        "pid": None,
        "pid_alive": False,
    }
    if not _control_hashi_root:
        return state
    pid_path = instance_runtime_dir(Path(_control_hashi_root)) / "process.pid"
    state["pid_file_exists"] = pid_path.exists()
    try:
        raw = pid_path.read_text(encoding="utf-8").strip()
        if not raw.isdigit():
            return state
        pid = int(raw)
    except Exception:
        return state
    state["pid"] = pid
    state["pid_alive"] = _process_exists(pid)
    return state


def _sanitize_rescue_reason(reason: str | None, *, limit: int = 500) -> dict[str, Any]:
    raw = "" if reason is None else str(reason)
    collapsed = " ".join(raw.replace("\r", " ").replace("\n", " ").split())
    trimmed = collapsed[:limit]
    return {
        "reason": trimmed,
        "provided": bool(raw.strip()),
        "truncated": len(collapsed) > limit,
        "original_length": len(collapsed),
    }


_RESTART_ID_RE = re.compile(r"^rst_[0-9]{8}T[0-9]{6}Z_[a-f0-9]{12}$")
_RUNTIME_VERSION_FIELDS = (
    "python",
    "platform_abi",
    "core_api",
    "function_api",
    "worker_model",
    "worker_protocol",
    "generation_schema",
    "dependency_digest",
    "core_source_digest",
)
_RESTART_STABLE_RUNTIME_FIELDS = tuple(
    field for field in _RUNTIME_VERSION_FIELDS if field != "dependency_digest"
)


def _utc_timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _new_restart_id() -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return f"rst_{stamp}_{uuid.uuid4().hex[:12]}"


def _restart_records_dir() -> Path:
    if not _control_hashi_root:
        raise ValueError("Hashi root is unavailable")
    return Path(_control_hashi_root) / "state" / "restarts"


def _restart_record_path(restart_id: str) -> Path:
    value = str(restart_id or "").strip()
    if not _RESTART_ID_RE.fullmatch(value):
        raise ValueError("invalid restart id")
    return _restart_records_dir() / f"{value}.json"


def _write_restart_record(record: dict[str, Any]) -> dict[str, Any]:
    from remote.restart_timing import advance_restart_timing
    value = advance_restart_timing(record)
    value["updated_at"] = _utc_timestamp()
    path = _restart_record_path(str(value.get("restart_id") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    from remote.restart_receipts import replace_restart_receipt
    replace_restart_receipt(temporary, path)
    return value


def _read_restart_record(restart_id: str) -> dict[str, Any]:
    path = _restart_record_path(restart_id)
    from remote.restart_receipts import read_restart_receipt_text
    try:
        value = json.loads(read_restart_receipt_text(path))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError("restart record is unreadable") from exc
    if not isinstance(value, dict) or value.get("restart_id") != restart_id:
        raise ValueError("restart record is invalid")
    return value


def _controlled_instance_id(status: dict[str, Any] | None = None) -> str:
    health = (status or {}).get("workbench_health") or {}
    value = str(health.get("instance_id") or "").strip().upper()
    if value:
        return value
    if _control_hashi_root:
        config_path = Path(_control_hashi_root) / "agents.json"
        try:
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            global_config = config.get("global") if isinstance(config, dict) else None
            value = str((global_config or {}).get("instance_id") or "").strip().upper()
        except (OSError, ValueError):
            value = ""
        if value:
            return value
    return str(_instance_info.get("instance_id") or "HASHI").strip().upper()


def _runtime_version(status: dict[str, Any]) -> dict[str, Any]:
    health = status.get("workbench_health") or {}
    runtime = health.get("runtime") or {}
    if not isinstance(runtime, dict):
        return {}
    return {
        key: runtime.get(key)
        for key in _RUNTIME_VERSION_FIELDS
        if runtime.get(key) not in (None, "")
    }


def _function_generation_id(status: dict[str, Any]) -> str:
    health = status.get("workbench_health") or {}
    function_generation = health.get("function_generation") or {}
    shared_functions = health.get("shared_functions") or {}
    return str(
        (function_generation or {}).get("generation_id")
        or (shared_functions or {}).get("generation_id")
        or ""
    ).strip()


def _status_kernel_pid(status: dict[str, Any]) -> int | None:
    value = status.get("pid")
    if not isinstance(value, int) or value <= 0:
        health = status.get("workbench_health") or {}
        value = health.get("kernel_pid") if isinstance(health, dict) else None
    return value if isinstance(value, int) and value > 0 else None


def _restart_runtime_contract_mismatches(
    expected: dict[str, Any], actual: dict[str, Any], *, qualified_target: bool = False
) -> list[str]:
    """Match a qualified destination exactly; retain legacy baseline tolerance.

    A qualified target is the admitted destination B, not the old runtime A.
    Its dependency digest must match too. Only a legacy pre-restart baseline
    may tolerate a dependency change during cold adoption.
    """
    fields = _RUNTIME_VERSION_FIELDS if qualified_target else _RESTART_STABLE_RUNTIME_FIELDS
    return [
        field
        for field in fields
        if (qualified_target or expected.get(field) not in (None, ""))
        and (expected.get(field) in (None, "") or actual.get(field) != expected.get(field))
    ]


def _restart_skipped_agent_names(startup: dict[str, Any]) -> list[str]:
    """Agents the backend preflight excluded from this startup round.

    StartupManager records them under ``skipped_agents`` and leaves them out of
    ``agent_states``, ``failed_agents`` and ``total``, so a restart that skipped
    an Agent would otherwise be reported as a complete roster.  They stay
    unavailable after the restart, so they count as degraded residue.
    """

    entries = startup.get("skipped_agents")
    names: list[str] = []
    if isinstance(entries, (list, tuple)):
        for entry in entries:
            if isinstance(entry, (list, tuple)) and entry:
                name = str(entry[0] or "").strip()
            elif isinstance(entry, dict):
                name = str(entry.get("name") or "").strip()
            elif isinstance(entry, str):
                name = entry.strip()
            else:
                name = ""
            if name and name not in names:
                names.append(name)
    return names


def _restart_backend_health(status: dict[str, Any]) -> tuple[bool, str]:
    health = status.get("workbench_health") or {}
    if not status.get("hashi_running") or not isinstance(health, dict):
        return False, "backend_unavailable"
    if health.get("ok") is not True:
        return False, "backend_unhealthy"
    if health.get("ready") is True:
        return True, "ready"
    startup = health.get("startup") or {}
    # `services_ready` is the startup terminal marker: it is published once
    # every configured Agent has finished and the local services are serving.
    # A degraded terminal state (some Agents failed, Backend API and services
    # are up) is therefore a finished restart, not a pending one: the remaining
    # Agents cannot recover by waiting, and reporting "the Backend API and
    # services did not become ready" would contradict a 200 OK from
    # /api/health.
    if startup.get("services_ready") is True:
        # Agents rejected by the backend preflight never reach `failed_agents`,
        # yet they remain unavailable after the restart: count them so their
        # absence is not mistaken for connector-only warnings.
        degraded_agents = int(startup.get("failed_agents") or 0) or len(
            _restart_skipped_agent_names(startup)
        )
        return True, (
            "degraded_agents_failed"
            if degraded_agents
            else "degraded_local_services_ready"
        )
    return False, "local_services_not_ready"


def _restart_degraded_summary(record: dict[str, Any]) -> dict[str, str] | None:
    """Describe the Agent failures that left a finished restart degraded.

    A degraded terminal state still restarted HASHI: the Backend API and the
    local services are serving and only some configured Agents are missing.
    Report that truthfully instead of a readiness failure.  Connector or
    service warnings without a failed Agent stay in the receipt diagnostics.
    """

    evidence = record.get("evidence") or {}
    if evidence.get("backend_health_ok") is not True:
        return None
    status = record.get("status") or {}
    health = status.get("workbench_health") or {}
    startup = health.get("startup") or {}
    if not isinstance(startup, dict):
        return None
    states = startup.get("agent_states")
    failed_names = (
        sorted(str(name) for name, state in states.items() if state == "failed")
        if isinstance(states, dict)
        else []
    )
    # Backend-preflight skips are unavailable too and are excluded from
    # `agent_states`/`failed_agents`/`total`: name them and count them in the
    # roster, otherwise a restart that skipped an Agent reads as fully ready.
    skipped_names = _restart_skipped_agent_names(startup)
    unavailable_names = sorted(set(failed_names) | set(skipped_names))
    failed_agents = max(
        int(startup.get("failed_agents") or 0), len(unavailable_names)
    )
    if failed_agents <= 0:
        return None
    total = int(startup.get("total") or 0) + len(
        [
            name
            for name in skipped_names
            if not (isinstance(states, dict) and name in states)
        ]
    )
    ready_value = startup.get("ready_agents")
    ready_agents = int(
        ready_value if ready_value is not None else max(total - failed_agents, 0)
    )
    return {
        "ready": str(ready_agents),
        "total": str(total),
        "failed": ", ".join(unavailable_names) or str(failed_agents),
    }


def _restart_evidence(
    status: dict[str, Any],
    *,
    old_pid: int | None,
    target_instance: str,
    expected_runtime: dict[str, Any],
    expected_generation: str,
    previous_runtime: dict[str, Any] | None = None,
    qualified_target: bool = False,
) -> dict[str, Any]:
    health = status.get("workbench_health") or {}
    new_pid = _status_kernel_pid(status)
    actual_instance = str(health.get("instance_id") or "").strip().upper()
    runtime_version = _runtime_version(status)
    previous = expected_runtime if previous_runtime is None else previous_runtime
    generation_id = _function_generation_id(status)
    backend_health_ok, backend_health_state = _restart_backend_health(status)
    runtime_contract_mismatches = _restart_runtime_contract_mismatches(
        expected_runtime, runtime_version, qualified_target=qualified_target
    )
    issues = (
        list(
            health.get("issues")
            or (health.get("startup") or {}).get("issues")
            or ()
        )
        if isinstance(health, dict)
        else []
    )
    warning_codes = [
        str(issue.get("code") or "").strip()
        for issue in issues
        if isinstance(issue, dict) and str(issue.get("code") or "").strip()
    ]
    return {
        "old_pid": old_pid,
        "old_pid_exited": bool(old_pid and not _process_exists(old_pid)),
        "new_pid": new_pid,
        "new_pid_alive": bool(new_pid and _process_exists(new_pid)),
        "new_pid_differs": bool(old_pid and new_pid and new_pid != old_pid),
        "backend_health_ok": backend_health_ok,
        "backend_health_state": backend_health_state,
        "warning_codes": warning_codes,
        "actual_instance": actual_instance or None,
        "instance_matches": actual_instance == target_instance,
        "runtime_version": runtime_version or None,
        "runtime_version_verified": bool(
            runtime_version and not runtime_contract_mismatches
        ),
        "runtime_version_changed": bool(
            previous and runtime_version != previous
        ),
        "runtime_contract_mismatches": runtime_contract_mismatches,
        "generation_id": generation_id or None,
        "generation_verified": bool(generation_id),
        "generation_changed": bool(
            expected_generation and generation_id != expected_generation
        ),
    }


def _restart_evidence_complete(evidence: dict[str, Any]) -> bool:
    return all(
        evidence.get(key) is True
        for key in (
            "old_pid_exited",
            "new_pid_alive",
            "new_pid_differs",
            "backend_health_ok",
            "instance_matches",
            "runtime_version_verified",
            "generation_verified",
        )
    )


def _hashi_start_command() -> list[str]:
    if not _control_hashi_root:
        raise ValueError("Hashi root is unavailable")
    root = Path(_control_code_root or _control_hashi_root)
    system = platform.system().lower()
    if system == "windows":
        actuator = root / "bin" / "hashi_restart_ctl.ps1"
        if actuator.exists():
            from remote.restart_runtime import (
                restart_runtime_data_root,
                selected_restart_python,
            )

            return [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(actuator), "start",
                "-Python", selected_restart_python(root),
                "-HashiRoot", str(_control_hashi_root),
                "-CodeRoot", str(root),
                "-RuntimeDataRoot", restart_runtime_data_root(),
            ]
        bat = root / "bin" / "bridge-u.bat"
        if bat.exists():
            return ["cmd.exe", "/c", str(bat), "--resume-last", "--no-pause"]
        ctl = root / "bin" / "bridge_ctl.ps1"
        if ctl.exists():
            return [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ctl),
                "-BridgeHome", str(_control_hashi_root),
                "-Action",
                "start",
                "-Resume",
            ]
    launcher = root / "bin" / "bridge-u.sh"
    if launcher.exists():
        return [str(launcher), "--bridge-home", str(_control_hashi_root), "--resume-last", "--api-gateway"]
    raise FileNotFoundError("No supported HASHI launcher found under bin/")


def _launch_hashi_process(
    cmd: list[str],
    *,
    log_name: str,
    detach_on_windows: bool = True,
) -> dict[str, Any]:
    if not _control_hashi_root:
        raise ValueError("Hashi root is unavailable")
    root = Path(_control_hashi_root)
    code_root = Path(_control_code_root or root)
    log_dir = root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / log_name
    log_handle = log_path.open("ab")
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.update(
        BRIDGE_HOME=str(root),
        BRIDGE_CODE_ROOT=str(code_root),
        PYTHONDONTWRITEBYTECODE="1",
    )
    kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
        "cwd": str(code_root),
        "stdout": log_handle,
        "stderr": subprocess.STDOUT,
    }
    if platform.system().lower() == "windows":
        env.setdefault("HASHI_ENABLE_LEGACY_FIXED_RUNTIME", "1")
        if detach_on_windows:
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess,
                "DETACHED_PROCESS",
                0,
            )
        else:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    finally:
        log_handle.close()
    return {
        "pid": proc.pid,
        "command": cmd,
        "log_path": str(log_path),
        "launcher_kind": Path(cmd[0]).name.lower(),
        "platform": platform.system().lower(),
    }


def _start_hashi_process() -> dict[str, Any]:
    return _launch_hashi_process(
        _hashi_start_command(),
        log_name="remote_rescue_hashi_start.log",
    )


class RestartLaunchError(RuntimeError):
    def __init__(self, stage: str, reason_code: str, message: str):
        super().__init__(message)
        self.stage = stage
        self.reason_code = reason_code


def _hashi_restart_command(
    *,
    action: str = "trigger",
    operation_id: str | None = None,
    receipt_path: Path | None = None,
    timeout_seconds: int | None = None,
    python_executable: str | None = None,
    runtime_data_root: str | None = None,
) -> list[str]:
    if not _control_hashi_root:
        raise ValueError("Hashi root is unavailable")
    root = Path(_control_hashi_root)
    code_root = Path(_control_code_root or root)
    if platform.system().lower() == "windows":
        restart_ctl = code_root / "bin" / "hashi_restart_ctl.ps1"
        if restart_ctl.exists():
            if python_executable is None or runtime_data_root is None:
                from remote.restart_runtime import (
                    restart_runtime_data_root as resolve_restart_runtime_data_root,
                    selected_restart_python,
                )

            if python_executable is None:
                python_executable = selected_restart_python(code_root)
            if runtime_data_root is None:
                runtime_data_root = resolve_restart_runtime_data_root()
            command = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(restart_ctl),
                action,
                "-Python",
                python_executable,
                "-HashiRoot",
                str(root),
                "-CodeRoot",
                str(code_root),
                "-RuntimeDataRoot",
                runtime_data_root,
            ]
            if operation_id:
                command.extend(["-OperationId", operation_id])
            if receipt_path is not None:
                command.extend(["-ReceiptPath", str(receipt_path)])
            if timeout_seconds is not None:
                command.extend(["-TimeoutSeconds", str(int(timeout_seconds))])
            return command
        ctl = code_root / "bin" / "bridge_ctl.ps1"
        if ctl.exists():
            return [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ctl),
                "-BridgeHome", str(root),
                "-Action",
                "restart",
                "-Resume",
                "-ApiGateway",
            ]
    launcher = code_root / "bin" / "bridge-u.sh"
    if launcher.exists():
        return [
            str(launcher),
            "--bridge-home", str(root),
            "--resume-last",
            "--api-gateway",
            "--force",
        ]
    raise FileNotFoundError("No supported HASHI restart launcher found under bin/")


def _restart_controller_environment() -> dict[str, str]:
    if not _control_hashi_root:
        raise ValueError("Hashi root is unavailable")
    root = Path(_control_hashi_root)
    code_root = Path(_control_code_root or root)
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    environment.update(
        BRIDGE_HOME=str(root),
        BRIDGE_CODE_ROOT=str(code_root),
        PYTHONDONTWRITEBYTECODE="1",
        HASHI_ENABLE_LEGACY_FIXED_RUNTIME="1",
    )
    return environment


def _precheck_hashi_restart() -> dict[str, str] | None:
    """Fail before deep qualification when the fixed Windows tasks are unusable."""

    if platform.system().lower() != "windows" or not _control_hashi_root:
        return None
    root = Path(_control_hashi_root)
    code_root = Path(_control_code_root or root)
    if not (code_root / "bin" / "hashi_restart_ctl.ps1").is_file():
        return None
    from remote.restart_runtime import (
        restart_runtime_data_root,
        selected_restart_python,
    )

    python_executable = selected_restart_python(code_root)
    runtime_data_root = restart_runtime_data_root()
    command = _hashi_restart_command(
        action="precheck",
        python_executable=python_executable,
        runtime_data_root=runtime_data_root,
    )
    try:
        result = subprocess.run(
            command,
            cwd=str(code_root),
            env=_restart_controller_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RestartLaunchError(
            "invalid_task_definition",
            "restart_task_precheck_timeout",
            "Fixed restart task precheck did not finish within 10 seconds",
        ) from exc
    if result.returncode:
        detail = " ".join(str(result.stdout or "").split())[-1000:]
        raise RestartLaunchError(
            "invalid_task_definition",
            "restart_task_definition_invalid",
            detail or f"Fixed restart task precheck exited with {result.returncode}",
        )
    return {
        "python_executable": python_executable,
        "runtime_data_root": runtime_data_root,
    }


def _qualified_restart_runtime(
    *,
    expected_functions_python: str | None = None,
) -> dict[str, Any] | None:
    from remote.restart_runtime import qualified_restart_runtime

    root = Path(_control_code_root or _control_hashi_root)
    if expected_functions_python is None:
        return qualified_restart_runtime(root)
    return qualified_restart_runtime(
        root, expected_functions_python=expected_functions_python
    )


def _restart_hashi_process() -> dict[str, Any]:
    request = _restart_launch_request
    if request is not None and sys.platform == "linux" and os.environ.get("HASHI_SERVICE_SOCKET"):
        # The service owner remains alive while its Core is replaced. No shell,
        # command, environment or new target is accepted from the caller.
        from remote.service_control import request_replacement
        return request_replacement(
            os.environ["HASHI_SERVICE_SOCKET"], _control_hashi_root, request["old_pid"]
        )
    if request is not None and platform.system().lower() == "windows":
        if not _control_hashi_root:
            raise RestartLaunchError(
                "launcher_rejected", "restart_root_unavailable", "Hashi root is unavailable"
            )
        root = Path(_control_hashi_root)
        code_root = Path(_control_code_root or root)
        operation_id = str(request["operation_id"])
        # Never stop a live instance with a shortened stop/start window.
        timeout_seconds = WINDOWS_RESTART_LAUNCH_TIMEOUT_SECONDS
        controller_timeout = timeout_seconds + 2  # Include the controller's receipt handoff.
        if time.monotonic() + controller_timeout > request["transaction_deadline"]:
            raise RestartLaunchError(
                "launcher_rejected",
                "restart_deadline_expired",
                "Insufficient time to launch the Windows restart controller",
            )
        receipt_path = (
            root / "state" / "instance" / "cold-restart" /
            f"receipt-{operation_id.lower()}.json"
        )
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.unlink(missing_ok=True)
        command_options: dict[str, Any] = {
            "operation_id": operation_id,
            "receipt_path": receipt_path,
            "timeout_seconds": timeout_seconds,
        }
        if request.get("python_executable"):
            command_options["python_executable"] = str(request["python_executable"])
        if request.get("runtime_data_root"):
            command_options["runtime_data_root"] = str(request["runtime_data_root"])
        command = _hashi_restart_command(**command_options)
        log_path = root / "logs" / "remote_rescue_hashi_restart.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log_handle:
            process = subprocess.Popen(
                command,
                cwd=str(code_root),
                env=_restart_controller_environment(),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                return_code = process.wait(timeout=controller_timeout)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.wait(timeout=5)
                raise RestartLaunchError(
                    "launcher_rejected",
                    "launch_acceptance_timeout",
                    "Cold restart controller did not confirm launch acceptance",
                ) from exc
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RestartLaunchError(
                "launcher_rejected",
                "launch_receipt_missing",
                f"Cold restart controller exited with {return_code} without a valid launch receipt",
            ) from exc
        if receipt.get("operation_id") != operation_id.lower():
            raise RestartLaunchError(
                "launcher_rejected",
                "launch_receipt_mismatch",
                "Cold restart launch receipt operation identity mismatch",
            )
        if return_code or receipt.get("state") != "launch_accepted":
            stage = str(receipt.get("failure_stage") or "launcher_rejected")
            raise RestartLaunchError(
                stage,
                "launch_rejected",
                str(receipt.get("error") or f"Cold restart controller exited with {return_code}"),
            )
        evidence = receipt.get("evidence") or {}
        core_pid = int(evidence.get("core_pid") or 0)
        if core_pid <= 0:
            raise RestartLaunchError(
                "new_process_failed_to_start",
                "core_pid_missing",
                "Launch receipt did not identify the admitted Core process",
            )
        return {
            "pid": core_pid,
            "controller_pid": process.pid,
            "controller_exit_code": return_code,
            "command": command,
            "log_path": str(log_path),
            "launcher_kind": Path(command[0]).name.lower(),
            "platform": platform.system().lower(),
            "acceptance_receipt": receipt,
        }

    command = _hashi_restart_command()
    controlled_restart = any(
        Path(value).name.casefold()
        in {"hashi_service_ctl.ps1", "hashi_restart_ctl.ps1"}
        for value in command
    )
    return _launch_hashi_process(
        command,
        log_name="remote_rescue_hashi_restart.log",
        detach_on_windows=not controlled_restart,
    )


def _append_rescue_audit(
    *,
    requester: str,
    reason: str | None,
    reason_truncated: bool = False,
    reason_original_length: int | None = None,
    outcome: str,
    command: list[str] | None = None,
    pid: int | None = None,
    log_path: str | None = None,
    status: dict[str, Any] | None = None,
    error: str | None = None,
    operation: str = "start",
    agent: str | None = None,
    mode: str | None = None,
    fallback_used: bool = False,
    restart_id: str | None = None,
    target_instance: str | None = None,
    requester_agent: str | None = None,
    request_source: str | None = None,
    old_pid: int | None = None,
    new_pid: int | None = None,
    failure_stage: str | None = None,
) -> None:
    if not _control_hashi_root:
        return
    audit_path = Path(_control_hashi_root) / "logs" / "remote_rescue_audit.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "requester": requester,
        "operation": str(operation or "unknown"),
        "agent": agent,
        "mode": mode,
        "fallback_used": bool(fallback_used),
        "restart_id": restart_id,
        "target_instance": target_instance,
        "requester_agent": requester_agent,
        "request_source": request_source,
        "old_pid": old_pid,
        "new_pid": new_pid,
        "failure_stage": failure_stage,
        "reason": reason,
        "reason_truncated": bool(reason_truncated),
        "reason_original_length": reason_original_length,
        "command": command,
        "pid": pid,
        "log_path": log_path,
        "outcome": outcome,
        "status_state": (status or {}).get("state"),
        "error": error,
    }
    with audit_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _read_rescue_log(name: str, tail: int = 120) -> dict[str, Any]:
    if not _control_hashi_root:
        raise ValueError("Hashi root is unavailable")
    root = Path(_control_hashi_root)
    files = {
        "start": root / "logs" / "remote_rescue_hashi_start.log",
        "restart": root / "logs" / "remote_rescue_hashi_restart.log",
        "audit": root / "logs" / "remote_rescue_audit.jsonl",
        "supervisor": root / "logs" / "hashi-remote-supervisor.log",
    }
    key = str(name or "start").strip().lower()
    if key not in files:
        raise ValueError("log name must be one of: start, restart, audit, supervisor")
    path = files[key]
    try:
        requested_tail = int(tail)
    except (TypeError, ValueError) as exc:
        raise ValueError("tail must be a positive integer") from exc
    if requested_tail <= 0:
        raise ValueError("tail must be a positive integer")
    effective_tail = min(requested_tail, 1000)
    truncated = requested_tail != effective_tail
    if not path.exists():
        return {
            "ok": True,
            "name": key,
            "path": str(path),
            "exists": False,
            "requested_tail": requested_tail,
            "effective_tail": effective_tail,
            "tail_truncated": truncated,
            "lines": [],
        }
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-effective_tail:]
    return {
        "ok": True,
        "name": key,
        "path": str(path),
        "exists": True,
        "requested_tail": requested_tail,
        "effective_tail": effective_tail,
        "tail_truncated": truncated,
        "lines": lines,
    }


def _authenticate_rescue_control(request: Request, *, body_bytes: bytes = b"") -> str:
    client_id, auth_reason = authenticate_request_detailed(
        request,
        body_bytes=body_bytes,
        allow_lan=True,
    )
    if client_id:
        return client_id
    detail = "Not authenticated" if auth_reason == "auth_required" else "Invalid or expired token"
    raise HTTPException(status_code=401, detail=detail)


def _workbench_health_url() -> str:
    return local_http_url(_workbench_port, "/api/health")


def _workbench_gateway_timeout() -> float:
    raw = str(
        os.getenv("HASHI_WORKBENCH_GATEWAY_TIMEOUT_SECONDS") or "30"
    ).strip()
    try:
        return max(1.0, min(float(raw), 120.0))
    except (TypeError, ValueError):
        return 30.0


def _workbench_gateway_declared_timeout(
    *, method: str, api_path: str, request_headers: dict[str, str] | None
) -> float | None:
    """The budget the caller declared for this one request, if it asked.

    A single heavy command (/hashideploy fetches, verifies and prepares before
    it answers) cannot fit the ordinary 30 s this hop grants, and the caller's
    own wider deadline cannot extend this hop's pacing. So the admin command
    route honours a declared budget, clamped to the same ceiling this module
    already applies, and only when the caller states one. Every other route
    keeps the budget this hop owns: a declared value there buys nothing.
    """

    if str(method or "").upper() != "POST":
        return None
    if str(api_path or "").strip().strip("/") != "admin/command":
        return None
    raw = str((request_headers or {}).get(_WORKBENCH_GATEWAY_BUDGET_HEADER) or "").strip()
    # isdigit() accepts non-ASCII digits such as the superscript "\u00b2", which
    # int() then refuses, and an absurdly long run of digits trips CPython's
    # int-string limit. Stay on bounded ASCII decimals so a malformed header
    # falls back to the route's own budget instead of raising inside the hop.
    if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        return None
    milliseconds = int(raw)
    if milliseconds <= 0:
        return None
    return max(1.0, min(milliseconds / 1000.0, _WORKBENCH_GATEWAY_MAX_TIMEOUT_SECONDS))


def _workbench_gateway_route_timeout(
    *, method: str, api_path: str, request_headers: dict[str, str] | None = None
) -> float | None:
    normalized_path = str(api_path or "").strip().strip("/")
    if str(method or "").upper() == "POST" and normalized_path in {
        "bridge/transfer",
        "bridge/fork",
    }:
        return _BRIDGE_HANDOFF_PROXY_TIMEOUT_SECONDS
    if str(method or "").upper() == "POST" and re.fullmatch(
        r"agents/[^/]+/active", normalized_path
    ):
        from orchestrator.agent_lifecycle import (
            AGENT_LIFECYCLE_REQUEST_TIMEOUT_SECONDS,
        )

        return float(AGENT_LIFECYCLE_REQUEST_TIMEOUT_SECONDS)
    return _workbench_gateway_declared_timeout(
        method=method, api_path=api_path, request_headers=request_headers
    )


def _workbench_admin_token() -> str:
    """Return the local Workbench token without exposing it remotely."""

    if not _control_hashi_root:
        return ""
    secrets_path = Path(_control_hashi_root) / "secrets.json"
    try:
        data = json.loads(secrets_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return ""
    return str((data or {}).get("workbench_admin_token") or "").strip()


def _workbench_gateway_caller_credential(headers: dict[str, str]) -> bool:
    """True when the caller already presents a credential of its own."""

    for name, value in headers.items():
        if name.lower() == "authorization" and str(value or "").strip():
            return True
    return False


def _workbench_gateway_preserves_caller_credential(
    *, method: str, upstream_path: str
) -> bool:
    """True only for the command proxy, which carries the target's own token.

    Every other relayed route is authenticated by this hop's management token,
    so its credential selection must stay exactly as it always was: the local
    admin token is what the instance judges. Workbench also sends a logged-in
    ``Authorization`` on the command-list request; letting that header stand
    alone there would demote the hop to an end-user credential the instance
    does not accept, and a working screen would start answering 403.
    """

    return (
        str(method or "").upper() == "POST"
        and upstream_path.split("?", 1)[0] == _WORKBENCH_ADMIN_COMMAND_PATH
    )


def _workbench_gateway_upstream_headers(
    request_headers: dict[str, str],
    *,
    preserve_caller_credential: bool = False,
) -> dict[str, str]:
    """Build the loopback Workbench headers for one relayed request.

    Remote authentication has already terminated at this gateway, so the local
    admin token normally accompanies the request. The one exception is the
    command proxy: there Workbench names the target instance's own admin token,
    and the instance reads ``X-Workbench-Token`` before ``Authorization``, so
    adding this hop's token beside the caller's one would make the instance
    judge this hop's secret instead of the caller's and refuse a request that
    was in fact authorised. In that case, and only when the caller presents a
    credential, the caller's header stands alone. Nothing is widened here: a
    request with no valid credential still fails at the instance.
    """

    headers = {
        name: value
        for name, value in request_headers.items()
        if name.lower() in _WORKBENCH_GATEWAY_REQUEST_HEADERS
    }
    if preserve_caller_credential and _workbench_gateway_caller_credential(headers):
        return headers
    admin_token = _workbench_admin_token()
    if admin_token:
        headers["X-Workbench-Token"] = admin_token
    return headers


def _validate_workbench_gateway_path(api_path: str) -> str:
    value = str(api_path or "").strip().lstrip("/")
    segments = value.split("/") if value else []
    if not value or any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError("invalid Workbench API path")
    return f"/api/{value}"


def _with_remote_workbench_ingress_evidence(
    *,
    method: str,
    api_path: str,
    body_bytes: bytes,
    authenticated_instance: str | None,
) -> bytes:
    """Seal the external network hop before relaying a Session Run locally.

    The Remote gateway has already authenticated the exact caller body.  The
    Workbench API sees only the following loopback hop, so it cannot otherwise
    distinguish a remote Workbench message (60-second window) from a local one
    (30-second window).  The marker is body-bound and signed with this
    instance's shared-network secret; any caller-supplied marker is replaced.
    """
    normalized_path = str(api_path or "").strip().strip("/")
    origin_id = str(authenticated_instance or "").strip().upper()
    if (
        str(method or "").upper() != "POST"
        or not _WORKBENCH_SESSION_RUN_API_PATH.fullmatch(normalized_path)
        or not origin_id
    ):
        return body_bytes
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return body_bytes
    if not isinstance(payload, dict):
        return body_bytes
    supplied_metadata = payload.get("request_metadata")
    if supplied_metadata is not None and not isinstance(supplied_metadata, dict):
        # Preserve the invalid shape so the local API remains the authority
        # that rejects it; do not silently repair caller input.
        return body_bytes
    message = payload.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    prompt = "\n".join(
        str(block.get("text") or "")
        for block in (content or ())
        if isinstance(block, dict) and block.get("type") == "text"
    )
    from orchestrator.message_context import (
        CONNECTOR_EVIDENCE_METADATA_KEY,
        NETWORK_INGRESS_SCOPE_CLAIM_KEY,
        REMOTE_WORKBENCH_INGRESS_SCOPE,
        seal_connector_evidence,
    )

    evidence = seal_connector_evidence(
        Path(_hashi_root) if _hashi_root else Path.cwd(),
        claims={
            NETWORK_INGRESS_SCOPE_CLAIM_KEY: REMOTE_WORKBENCH_INGRESS_SCOPE,
            "_origin_instance_evidence": {
                "id": origin_id,
                "assurance": "shared_network_hmac",
            },
        },
        prompt=prompt,
    )
    if evidence is None:
        # Failing closed leaves the stricter local 30-second policy in force.
        return body_bytes
    metadata = dict(supplied_metadata or {})
    metadata[CONNECTOR_EVIDENCE_METADATA_KEY] = evidence
    payload["request_metadata"] = metadata
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


class WorkbenchGatewayError(ConnectionError):
    def __init__(self, code: str, *, accepted: bool | None, retryable: bool, status: int, failure=None):
        self.code, self.accepted, self.retryable, self.status = code, accepted, retryable, status
        self.failure = failure
        super().__init__(code)


def _workbench_upstream_failure(error: Exception, *, method: str, phase: str, desktop=False):
    import errno
    import socket
    from http.client import HTTPException as HTTPClientError
    from orchestrator.operation_failures import OperationRejected, operation_failure

    source = error.reason if isinstance(error, URLError) and isinstance(error.reason, Exception) else error
    number = getattr(source, "errno", None)
    if phase == "read" and isinstance(source, HTTPClientError):
        reason = "response_invalid"
    elif phase == "validate":
        reason = "target_invalid"
    elif isinstance(source, ConnectionRefusedError) or number in {errno.ECONNREFUSED, 10061}:
        reason = "connection_refused"
    elif isinstance(source, socket.gaierror):
        reason = "name_not_resolved"
    elif isinstance(source, ConnectionResetError) or number in {errno.ECONNRESET, errno.ECONNABORTED, 10054}:
        reason = "connection_reset"
    else:
        reason = None
    not_started = phase == "validate" or (phase == "request" and reason in {"connection_refused", "name_not_resolved"})
    accepted = False if not_started else None
    unconfirmed = method not in {"GET", "HEAD"} and accepted is None
    failure = operation_failure(OperationRejected(reason) if reason else source,
        operation="workbench_gateway", phase=phase, unconfirmed=unconfirmed)
    return WorkbenchGatewayError(
        "request_outcome_unknown" if desktop and not not_started else "local_workbench_unavailable",
        accepted=accepted, retryable=not unconfirmed, status=502 if desktop and not not_started else 503,
        failure=failure,
    )


def _get_local_workbench_http_client():
    """Return a shared persistent HTTP/1.1 Keep-Alive client for loopback hops."""
    global _LOCAL_HTTP_CLIENT
    with _LOCAL_HTTP_LOCK:
        if _LOCAL_HTTP_CLIENT is None or getattr(_LOCAL_HTTP_CLIENT, "is_closed", False):
            import httpx

            _LOCAL_HTTP_CLIENT = httpx.Client(
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=60.0,
                ),
                follow_redirects=False,
                trust_env=False,
                # A stale keep-alive socket (e.g. HASHI restarted and the
                # pooled connection died) is retried once on a fresh
                # connection for idempotent methods instead of leaking the
                # dead socket into the request outcome.
                transport=httpx.HTTPTransport(retries=1),
            )
        return _LOCAL_HTTP_CLIENT


def _get_local_workbench_async_client():
    """Return a shared async HTTP/1.1 Keep-Alive client for SSE proxy streaming."""
    global _LOCAL_ASYNC_HTTP_CLIENT
    with _LOCAL_HTTP_LOCK:
        if _LOCAL_ASYNC_HTTP_CLIENT is None or getattr(
            _LOCAL_ASYNC_HTTP_CLIENT, "is_closed", False
        ):
            import httpx

            _LOCAL_ASYNC_HTTP_CLIENT = httpx.AsyncClient(
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=60.0,
                ),
                follow_redirects=False,
                trust_env=False,
                transport=httpx.AsyncHTTPTransport(retries=1),
            )
        return _LOCAL_ASYNC_HTTP_CLIENT


def set_hashi_liveness_listener(listener: Any) -> None:
    """Register an edge-triggered callback invoked when local HASHI state changes."""
    global _HASHI_LIVENESS_LISTENER
    with _HASHI_LIVENESS_LOCK:
        _HASHI_LIVENESS_LISTENER = listener


def reset_local_workbench_transport_state() -> None:
    """Reset cached loopback host and liveness state (for tests/restarts)."""
    global _CACHED_LOCAL_WORKBENCH_HOST
    with _LOCAL_HTTP_LOCK:
        _CACHED_LOCAL_WORKBENCH_HOST = None
    with _HASHI_LIVENESS_LOCK:
        _HASHI_LIVENESS_STATE.update(
            {
                "hashi_state": "unknown",
                "hashi_running": False,
                "checked_at": 0.0,
                "health": None,
            }
        )


def _derive_hashi_state(
    health: dict[str, Any] | None, *, pid_alive: bool | None = None
) -> str:
    if isinstance(health, dict) and health.get("ok") is True:
        return "active"
    if pid_alive is None:
        try:
            pid_alive = bool(_read_hashi_pid_state().get("pid_alive"))
        except Exception:
            pid_alive = False
    return "starting" if pid_alive else "inactive"


def record_hashi_liveness(
    *,
    hashi_state: str,
    health: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Update cached local HASHI state and notify discovery immediately on transitions."""
    ts = time.monotonic() if now is None else float(now)
    normalized = str(hashi_state or "unknown").strip().lower()
    if normalized not in {"active", "starting", "inactive", "unknown"}:
        normalized = "unknown"
    listener = None
    changed = False
    with _HASHI_LIVENESS_LOCK:
        previous = str(_HASHI_LIVENESS_STATE.get("hashi_state") or "unknown")
        _HASHI_LIVENESS_STATE["hashi_state"] = normalized
        _HASHI_LIVENESS_STATE["hashi_running"] = normalized == "active"
        _HASHI_LIVENESS_STATE["checked_at"] = ts
        if health is not None or normalized != "active":
            _HASHI_LIVENESS_STATE["health"] = health if normalized == "active" else None
        snapshot = dict(_HASHI_LIVENESS_STATE)
        if normalized != previous and normalized != "unknown":
            changed = True
            listener = _HASHI_LIVENESS_LISTENER
    if changed and callable(listener):
        try:
            listener(snapshot)
        except Exception:
            pass
    return snapshot


def peek_hashi_liveness_snapshot() -> dict[str, Any]:
    """Return the current in-memory local HASHI liveness snapshot without I/O."""
    with _HASHI_LIVENESS_LOCK:
        return dict(_HASHI_LIVENESS_STATE)


def get_hashi_liveness_snapshot(
    *, max_age_seconds: float | None = HASHI_LIVENESS_CACHE_TTL_SECONDS
) -> dict[str, Any]:
    """Return cached local HASHI liveness, refreshing if stale."""
    now = time.monotonic()
    with _HASHI_LIVENESS_LOCK:
        snap = dict(_HASHI_LIVENESS_STATE)
    age = now - float(snap.get("checked_at") or 0.0)
    if (
        snap.get("hashi_state") != "unknown"
        and max_age_seconds is not None
        and age <= max_age_seconds
    ):
        return snap
    return refresh_hashi_liveness()


def refresh_hashi_liveness(*, timeout: float = 0.8) -> dict[str, Any]:
    """Actively probe local HASHI loopback health + PID and update cached state."""
    health = _fetch_workbench_health(timeout=timeout)
    if isinstance(health, dict) and health.get("ok") is True:
        return record_hashi_liveness(hashi_state="active", health=health)
    state = _derive_hashi_state(None)
    return record_hashi_liveness(hashi_state=state, health=None)


def _ordered_local_workbench_hosts(*, max_fallbacks: int = 2) -> tuple[str, ...]:
    """Return loopback hosts with the cached working host first and bounded fallbacks."""
    raw = tuple(local_http_hosts())
    if not raw:
        return ("127.0.0.1",)
    with _LOCAL_HTTP_LOCK:
        cached = _CACHED_LOCAL_WORKBENCH_HOST
    ordered: list[str] = []
    if cached and cached in raw:
        ordered.append(cached)
    for host in raw:
        if host not in ordered:
            ordered.append(host)
    # Keep total candidate attempts tightly bounded (primary + at most max_fallbacks)
    # so an offline local HASHI fails in milliseconds instead of walking 11 dead
    # network interface aliases for 42+ seconds.
    if len(ordered) > 1 + max_fallbacks and urllib_request.urlopen is _ORIGINAL_URLOPEN:
        return tuple(ordered[: 1 + max_fallbacks])
    return tuple(ordered)


class _KeepAliveResponseAdapter:
    """Minimal urlopen-compatible wrapper around a persistent httpx.Response."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self.status = int(response.status_code)
        self.headers = response.headers

    def read(self, size: int = -1) -> bytes:
        data = self._response.content
        if size is not None and size >= 0:
            return data[:size]
        return data

    def __enter__(self) -> "_KeepAliveResponseAdapter":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _open_local_workbench_request(
    req: urllib_request.Request,
    *,
    timeout: float,
    connect_timeout: float | None = None,
):
    """Execute one loopback Workbench request via shared Keep-Alive httpx pool.

    Preserves monkeypatched ``urllib_request.urlopen`` in unit tests seamlessly.
    """
    if urllib_request.urlopen is not _ORIGINAL_URLOPEN:
        return urllib_request.urlopen(req, timeout=timeout)
    import httpx
    import io

    client = _get_local_workbench_http_client()
    eff_connect = min(float(timeout), 1.0 if connect_timeout is None else float(connect_timeout))
    httpx_timeout = httpx.Timeout(
        timeout=float(timeout),
        connect=max(0.1, eff_connect),
    )
    try:
        resp = client.request(
            method=req.get_method(),
            url=req.full_url,
            headers=dict(req.header_items()),
            content=req.data,
            timeout=httpx_timeout,
        )
    except httpx.ConnectTimeout as exc:
        raise TimeoutError(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise TimeoutError(str(exc)) from exc
    except httpx.ConnectError as exc:
        cause = exc.__cause__
        if isinstance(cause, OSError):
            raise URLError(cause) from exc
        raise URLError(ConnectionRefusedError(errno.ECONNREFUSED, str(exc))) from exc
    except httpx.HTTPError as exc:
        raise URLError(exc) from exc

    if resp.status_code >= 400:
        raise HTTPError(
            req.full_url,
            int(resp.status_code),
            resp.reason_phrase or "HTTP Error",
            resp.headers,
            io.BytesIO(resp.content),
        )
    return _KeepAliveResponseAdapter(resp)


def _workbench_gateway_failure_payload(error: WorkbenchGatewayError, *, method: str):
    from orchestrator.api_failures import operation_failure_payload
    from orchestrator.operation_failures import OperationRejected, operation_failure

    effect = "not_requested" if method in {"GET", "HEAD"} else "not_started" if error.accepted is False else "unconfirmed"
    failure = error.failure or operation_failure(OperationRejected("backend_unavailable"),
        operation="workbench_gateway", phase="validate" if error.accepted is False else "request",
        unconfirmed=effect == "unconfirmed")
    _workbench_gateway_log("operation_failed", **failure.diagnostic())
    with _HASHI_LIVENESS_LOCK:
        liveness = dict(_HASHI_LIVENESS_STATE)
    # Unknown is not evidence: only a confirmed probe may report inactive.
    # Never convert unknown into inactive, otherwise the Workbench could treat
    # an unverified failure as proof that the Core may be pulled up.
    hashi_state = str(liveness.get("hashi_state") or "unknown").strip().lower()
    if hashi_state not in {"active", "starting", "inactive", "unknown"}:
        hashi_state = "unknown"
    return {
        **operation_failure_payload(failure, error_code=error.code, effect_state=effect),
        "code": error.code,
        "detail": error.code,
        "error": error.code,
        "retryable": error.retryable,
        "remote_status": "ready",
        "remote_alive": True,
        "hashi_status": hashi_state,
        "hashi_running": hashi_state == "active",
        "can_start": bool(_control_hashi_root),
        "reason_code": "hashi_inactive" if hashi_state == "inactive" else "hashi_starting" if hashi_state == "starting" else error.code,
    }


def _desktop_workbench_host(
    instance_id: str, port: int, *, loopback_only: bool = False
) -> str:
    """Authenticate a bounded identity projection before non-replayable input.

    The verified host is tried first, then a bounded set of fallbacks under a
    shared deadline — never a per-request walk across every interface alias.
    """
    token = _workbench_admin_token()
    if not token:
        raise WorkbenchGatewayError("local_workbench_identity_unverified", accepted=False, retryable=True, status=503)
    if loopback_only:
        candidates = list(_relay_loopback_hosts())
    else:
        candidates = list(_ordered_local_workbench_hosts(max_fallbacks=2))
        visited = set(candidates)
        candidates.extend(host for host in local_http_hosts() if host not in visited)
    deadline = time.monotonic() + 3.0
    for host in candidates[: len(candidates) if len(candidates) <= 9 else 9]:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            break
        identity_url = local_http_url(port, "/api/v1/instance/identity", host=host)
        try:
            request = urllib_request.Request(identity_url, method="GET", headers={"X-Workbench-Token": token})
            with urllib_request.urlopen(request, timeout=min(1.0, remaining)) as response:
                if response.status != 200:
                    continue
                raw = response.read(1025)
            if len(raw) > 1024:
                continue
            identity = json.loads(raw)
        except (URLError, TimeoutError, OSError, ValueError):
            continue
        if (isinstance(identity, dict) and identity.get("ok") is True
            and identity.get("protocol") == "hashi-instance-identity-v1"
            and identity.get("instance_id") == instance_id
            and identity.get("workbench_port") == port):
            return host
    raise WorkbenchGatewayError("local_workbench_identity_unverified", accepted=False, retryable=True, status=503)


def _cache_local_workbench_host(host: str | None) -> None:
    global _CACHED_LOCAL_WORKBENCH_HOST
    with _LOCAL_HTTP_LOCK:
        _CACHED_LOCAL_WORKBENCH_HOST = host


def _clear_cached_local_workbench_host(host: str | None = None) -> None:
    global _CACHED_LOCAL_WORKBENCH_HOST
    with _LOCAL_HTTP_LOCK:
        if host is None or _CACHED_LOCAL_WORKBENCH_HOST == host:
            _CACHED_LOCAL_WORKBENCH_HOST = None


def _workbench_host_is_verified(host: str | None) -> bool:
    """Whether `host` is the loopback address already verified by an
    identity-matched, healthy /api/health probe — the only evidence that proves
    this controlled instance (not a foreign HASHI sharing the machine) is online."""
    if not host:
        return False
    with _LOCAL_HTTP_LOCK:
        return _CACHED_LOCAL_WORKBENCH_HOST == host


_INACTIVE_EVIDENCE_REFRESH_LOCK = threading.Lock()
_INACTIVE_EVIDENCE_REFRESHED_AT_MONO = 0.0


def _should_fast_fail_inactive_hashi(*, method: str, route_path: str) -> bool:
    if urllib_request.urlopen is not _ORIGINAL_URLOPEN:
        return False
    if method not in {"GET", "HEAD"} or route_path == "/api/health":
        return False
    now = time.monotonic()
    with _HASHI_LIVENESS_LOCK:
        state = str(_HASHI_LIVENESS_STATE.get("hashi_state") or "unknown")
        checked_at = float(_HASHI_LIVENESS_STATE.get("checked_at") or 0.0)
    if state != "inactive":
        # Unknown, starting and active are never forced into inactive.
        return False
    if now - checked_at <= HASHI_INACTIVE_FAST_FAIL_TTL_SECONDS:
        return True
    # Cached inactive evidence is older than one probe window: refresh once
    # with real bounded evidence (rate-limited to one probe per 0.5s) so a
    # HASHI that just started or recovered is re-judged on facts, without a
    # request stampede re-probing the local backend or re-walking TCP hosts.
    global _INACTIVE_EVIDENCE_REFRESHED_AT_MONO
    if not _INACTIVE_EVIDENCE_REFRESH_LOCK.acquire(blocking=False):
        # A refresh is already in flight; stay on the confirmed inactive path
        # this once — the refreshed snapshot governs the next request.
        with _HASHI_LIVENESS_LOCK:
            state = str(_HASHI_LIVENESS_STATE.get("hashi_state") or "unknown")
        return state == "inactive"
    try:
        if time.monotonic() - _INACTIVE_EVIDENCE_REFRESHED_AT_MONO >= 0.5:
            refresh_hashi_liveness(timeout=0.8)
            _INACTIVE_EVIDENCE_REFRESHED_AT_MONO = time.monotonic()
    finally:
        _INACTIVE_EVIDENCE_REFRESH_LOCK.release()
    with _HASHI_LIVENESS_LOCK:
        state = str(_HASHI_LIVENESS_STATE.get("hashi_state") or "unknown")
        checked_at = float(_HASHI_LIVENESS_STATE.get("checked_at") or 0.0)
    if state == "inactive" and (now - checked_at) > HASHI_INACTIVE_FAST_FAIL_TTL_SECONDS:
        # Refresh was rate-limited away (stampede) yet the confirmed state is
        # still inactive: stay on the fast-fail path; the next probe governs.
        return True
    return state == "inactive" and (now - checked_at) <= HASHI_INACTIVE_FAST_FAIL_TTL_SECONDS


async def _stream_workbench_gateway_sse(
    *,
    api_path: str,
    query: str,
    request_headers: dict[str, str],
    trace_headers: dict[str, str],
    trace_facts: dict[str, Any],
    route_started: float,
    safe_api_path: str | None,
) -> Response:
    """Pass through a live local Workbench SSE stream without buffering."""
    import httpx

    upstream_path = _validate_workbench_gateway_path(api_path)
    if query:
        upstream_path = f"{upstream_path}?{query}"
    route_path = upstream_path.split("?", 1)[0]
    if _should_fast_fail_inactive_hashi(method="GET", route_path=route_path):
        failure = _workbench_upstream_failure(
            ConnectionRefusedError(errno.ECONNREFUSED, "local HASHI inactive"),
            method="GET",
            phase="request",
        )
        return JSONResponse(
            status_code=503,
            content=_workbench_gateway_failure_payload(failure, method="GET"),
            headers={**trace_headers, "Cache-Control": "no-store"},
        )

    headers = _workbench_gateway_upstream_headers(request_headers)
    headers["Accept"] = "text/event-stream"

    client = _get_local_workbench_async_client()
    hosts = _ordered_local_workbench_hosts(max_fallbacks=2)
    last_exc: Exception | None = None
    hosts_attempted: set[str] = set()
    extended_count = 0

    def _stream_host_candidates():
        for host in hosts:
            yield host, False
        # Bounded extended discovery: when the fast candidates all fail, the
        # API may be bound to a later interface address. Probe at most six
        # extra aliases once; connect-only budget, streaming stays unbounded.
        for host in local_http_hosts():
            if host not in hosts_attempted:
                yield host, True

    attempt = 0
    for host, is_extended in _stream_host_candidates():
        if is_extended and extended_count >= 6:
            break
        attempt += 1
        if is_extended:
            extended_count += 1
        hosts_attempted.add(host)
        url = local_http_url(_workbench_port, upstream_path, host=host)
        stream_ctx = client.stream(
            "GET",
            url,
            headers=headers,
            timeout=httpx.Timeout(
                connect=(1.5 if attempt == 1 else 0.5),
                read=None,
                write=10.0,
                pool=5.0,
            ),
        )
        try:
            upstream_resp = await stream_ctx.__aenter__()
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            last_exc = exc
            _clear_cached_local_workbench_host(host)
            if _control_hashi_root and not _read_hashi_pid_state().get("pid_alive"):
                break
            continue

        if _workbench_host_is_verified(host):
            record_hashi_liveness(hashi_state="active")
        if upstream_resp.status_code != 200:
            try:
                content = await upstream_resp.aread()
                resp_headers = {
                    name.lower(): value
                    for name, value in upstream_resp.headers.items()
                    if name.lower() in _WORKBENCH_GATEWAY_RESPONSE_HEADERS
                }
            finally:
                await stream_ctx.__aexit__(None, None, None)
            resp_headers.update(trace_headers)
            return Response(
                content=content,
                status_code=int(upstream_resp.status_code),
                headers=resp_headers,
            )

        async def _iter_sse():
            try:
                async for chunk in upstream_resp.aiter_raw():
                    if chunk:
                        yield chunk
            except (httpx.HTTPError, OSError, asyncio.CancelledError):
                return
            finally:
                try:
                    await stream_ctx.__aexit__(None, None, None)
                except Exception:
                    pass

        _workbench_gateway_log(
            "proxy_response_ready",
            **trace_facts,
            method="GET",
            api_path=safe_api_path,
            status=200,
            duration_ms=int((time.monotonic() - route_started) * 1000),
            response_producer="local_workbench_sse",
        )
        return StreamingResponse(
            _iter_sse(),
            status_code=200,
            media_type="text/event-stream",
            headers={
                **trace_headers,
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    record_hashi_liveness(hashi_state=_derive_hashi_state(None), health=None)
    failure = _workbench_upstream_failure(
        last_exc or ConnectionRefusedError(errno.ECONNREFUSED, "local HASHI unavailable"),
        method="GET",
        phase="request",
    )
    return JSONResponse(
        status_code=503,
        content=_workbench_gateway_failure_payload(failure, method="GET"),
        headers={**trace_headers, "Cache-Control": "no-store"},
    )


def _forward_workbench_gateway_request(
    *,
    method: str,
    api_path: str,
    query: str,
    body_bytes: bytes,
    request_headers: dict[str, str],
    timeout: float | None = None,
    loopback_only: bool = False,
) -> tuple[int, bytes, dict[str, str]]:
    """Relay one authenticated request to this instance's loopback Workbench API.

    ``loopback_only`` keeps a relay-served request on 127.0.0.1/::1 only: the
    LAN interface candidates the ordinary local hop may fall back to are not
    this instance's loopback gateway.
    """
    from http.client import HTTPException as HTTPClientError

    normalized_method = str(method or "").upper()
    if normalized_method not in _WORKBENCH_GATEWAY_METHODS:
        raise ValueError("unsupported Workbench gateway method")
    upstream_path = _validate_workbench_gateway_path(api_path)
    if query:
        upstream_path = f"{upstream_path}?{query}"

    trace_facts = _workbench_gateway_trace_facts(request_headers)
    route_path = upstream_path.split("?", 1)[0]
    headers = _workbench_gateway_upstream_headers(
        request_headers,
        preserve_caller_credential=_workbench_gateway_preserves_caller_credential(
            method=normalized_method,
            upstream_path=upstream_path,
        ),
    )

    desktop_request = upstream_path.split("?", 1)[0].startswith("/api/v1/desktop/")
    speech_request = route_path == "/api/tui/speech" and normalized_method == "POST"
    if not desktop_request and _should_fast_fail_inactive_hashi(
        method=normalized_method, route_path=route_path
    ):
        fast_error = _workbench_upstream_failure(
            ConnectionRefusedError(errno.ECONNREFUSED, "local HASHI inactive"),
            method=normalized_method,
            phase="request",
        )
        _workbench_gateway_log(
            "forward_failed",
            **trace_facts,
            method=normalized_method,
            api_path=_workbench_gateway_token(route_path),
            duration_ms=0,
            error_code=fast_error.code,
            response_producer="remote_gateway_fast_fail",
            failure=fast_error.failure.diagnostic() if fast_error.failure else None,
        )
        raise fast_error

    if desktop_request:
        hosts = (
            _desktop_workbench_host(
                str(_instance_info.get("instance_id") or ""),
                _workbench_port,
                loopback_only=loopback_only,
            ),
        )
    elif loopback_only:
        hosts = _relay_loopback_hosts()
    else:
        hosts = _ordered_local_workbench_hosts(max_fallbacks=2)
    eff_timeout = _workbench_gateway_timeout() if timeout is None else timeout
    # One shared deadline bounds the whole operation: per-address timeouts must
    # not stack into a multiplied wait, while a single healthy address may
    # still consume the full business timeout (long polls / large reads).
    deadline = time.monotonic() + eff_timeout
    total_started = time.monotonic()
    _workbench_gateway_log(
        "forward_started",
        **trace_facts,
        method=normalized_method,
        api_path=_workbench_gateway_token(route_path),
        request_bytes=len(body_bytes),
        attempt_count=len(hosts),
        timeout_ms=int(1000 * eff_timeout),
    )
    last_error: WorkbenchGatewayError | None = None
    hosts_attempted: set[str] = set()
    extended_count = 0
    # Bounded extended discovery: only for idempotent reads after every fast
    # candidate failed, and capped so ordinary requests never re-walk all
    # interface aliases. This finds an API bound to the 4th..Nth address
    # without making each request traverse all of them.
    extended_cap = (
        0
        if desktop_request or loopback_only or normalized_method not in {"GET", "HEAD"}
        else 6
    )

    def _host_candidates():
        for host in hosts:
            yield host, False
        if extended_cap:
            for host in local_http_hosts():
                if host not in hosts_attempted:
                    yield host, True

    attempt = 0
    for host, is_extended in _host_candidates():
        if is_extended and extended_count >= extended_cap:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            last_error = _workbench_upstream_failure(
                TimeoutError("workbench gateway deadline exceeded"),
                method=normalized_method,
                phase="request",
                desktop=desktop_request,
            )
            break
        attempt += 1
        if is_extended:
            extended_count += 1
        hosts_attempted.add(host)
        attempt_timeout = min(remaining, 0.5) if is_extended else remaining
        connect_timeout = min(1.0 if attempt == 1 else 0.5, max(0.1, remaining))
        attempt_started = time.monotonic()
        try:
            url = local_http_url(_workbench_port, upstream_path, host=host)
            request_data = body_bytes if normalized_method != "GET" else None
            upstream = urllib_request.Request(url, data=request_data, headers=headers, method=normalized_method)
        except (ValueError, TypeError) as exc:
            raise _workbench_upstream_failure(exc, method=normalized_method, phase="validate") from None
        phase = "request"
        host_kind = "loopback_ipv6" if ":" in host else "loopback_ipv4" if host == "127.0.0.1" else "local_alias"
        _workbench_gateway_log(
            "local_request_started",
            **trace_facts,
            method=normalized_method,
            api_path=_workbench_gateway_token(route_path),
            attempt=attempt,
            host_kind=host_kind,
        )
        try:
            with _open_local_workbench_request(
                upstream,
                timeout=attempt_timeout,
                connect_timeout=connect_timeout,
            ) as response:
                phase = "read"
                if _workbench_host_is_verified(host):
                    record_hashi_liveness(hashi_state="active")
                _workbench_gateway_log(
                    "local_response_headers",
                    **trace_facts,
                    method=normalized_method,
                    api_path=_workbench_gateway_token(route_path),
                    attempt=attempt,
                    status=response.status,
                    response_producer="local_workbench",
                    duration_ms=int((time.monotonic() - attempt_started) * 1000),
                )
                response_headers = {
                    name.lower(): value
                    for name, value in response.headers.items()
                    if name.lower() in _WORKBENCH_GATEWAY_RESPONSE_HEADERS
                }
                _workbench_gateway_log(
                    "local_response_body_started",
                    **trace_facts,
                    method=normalized_method,
                    api_path=_workbench_gateway_token(route_path),
                    attempt=attempt,
                    status=response.status,
                    duration_ms=int((time.monotonic() - attempt_started) * 1000),
                )
                content = response.read()
                _workbench_gateway_log(
                    "local_response_body_completed",
                    **trace_facts,
                    method=normalized_method,
                    api_path=_workbench_gateway_token(route_path),
                    attempt=attempt,
                    status=response.status,
                    response_bytes=len(content),
                    duration_ms=int((time.monotonic() - attempt_started) * 1000),
                    response_producer="local_workbench",
                )
                return response.status, content, response_headers
        except HTTPError as exc:
            if _workbench_host_is_verified(host):
                record_hashi_liveness(hashi_state="active")
            _workbench_gateway_log(
                "local_response_headers",
                **trace_facts,
                method=normalized_method,
                api_path=_workbench_gateway_token(route_path),
                attempt=attempt,
                status=exc.code,
                response_producer="local_workbench",
                duration_ms=int((time.monotonic() - attempt_started) * 1000),
            )
            response_headers = {
                name.lower(): value
                for name, value in (exc.headers or {}).items()
                if name.lower() in _WORKBENCH_GATEWAY_RESPONSE_HEADERS
            }
            _workbench_gateway_log(
                "local_response_body_started",
                **trace_facts,
                method=normalized_method,
                api_path=_workbench_gateway_token(route_path),
                attempt=attempt,
                status=exc.code,
                duration_ms=int((time.monotonic() - attempt_started) * 1000),
            )
            try:
                content = exc.read()
            except (URLError, TimeoutError, OSError, HTTPClientError) as read_error:
                raise _workbench_upstream_failure(read_error, method=normalized_method, phase="read", desktop=desktop_request) from None
            _workbench_gateway_log(
                "local_response_body_completed",
                **trace_facts,
                method=normalized_method,
                api_path=_workbench_gateway_token(route_path),
                attempt=attempt,
                status=exc.code,
                response_bytes=len(content),
                duration_ms=int((time.monotonic() - attempt_started) * 1000),
                response_producer="local_workbench",
            )
            return exc.code, content, response_headers
        except (URLError, TimeoutError, OSError, HTTPClientError) as exc:
            _clear_cached_local_workbench_host(host)
            last_error = _workbench_upstream_failure(exc, method=normalized_method, phase=phase, desktop=desktop_request)
            _workbench_gateway_log(
                "local_request_failed",
                **trace_facts,
                method=normalized_method,
                api_path=_workbench_gateway_token(route_path),
                attempt=attempt,
                duration_ms=int((time.monotonic() - attempt_started) * 1000),
                **_workbench_gateway_error_facts(exc),
            )
            # Mutating requests may fail over only after a proved pre-connect
            # refusal/name-resolution failure. Missing acknowledgements are not replay permission.
            if desktop_request or speech_request or (normalized_method not in {"GET", "HEAD"} and last_error.accepted is None):
                break
            if (
                urllib_request.urlopen is _ORIGINAL_URLOPEN
                and _control_hashi_root
                and not _read_hashi_pid_state().get("pid_alive")
            ):
                break
            continue
    if not desktop_request and (last_error is None or last_error.accepted is False or normalized_method in {"GET", "HEAD"}):
        record_hashi_liveness(hashi_state=_derive_hashi_state(None), health=None)
    _workbench_gateway_log(
        "forward_failed",
        **trace_facts,
        method=normalized_method,
        api_path=_workbench_gateway_token(route_path),
        duration_ms=int((time.monotonic() - total_started) * 1000),
        error_code=last_error.code if last_error else "local_workbench_unavailable",
        response_producer="remote_gateway",
        failure=last_error.failure.diagnostic() if last_error and last_error.failure else None,
    )
    raise last_error or _workbench_upstream_failure(ConnectionError(), method=normalized_method, phase="request")


def _observe_detached_workbench_gateway(
    task: asyncio.Task,
    *,
    trace_facts: dict[str, Any],
    method: str,
    api_path: str | None,
    started: float,
) -> None:
    """Record how the loopback hop ended after its remote caller disappeared."""
    try:
        status, content, _headers = task.result()
    except asyncio.CancelledError:
        _workbench_gateway_log(
            "detached_forward_cancelled", **trace_facts, method=method,
            api_path=api_path, duration_ms=int((time.monotonic() - started) * 1000),
        )
    except Exception as exc:
        _workbench_gateway_log(
            "detached_forward_failed", **trace_facts, method=method,
            api_path=api_path, duration_ms=int((time.monotonic() - started) * 1000),
            **_workbench_gateway_error_facts(exc),
        )
    else:
        _workbench_gateway_log(
            "detached_forward_completed", **trace_facts, method=method,
            api_path=api_path, status=status, response_bytes=len(content),
            duration_ms=int((time.monotonic() - started) * 1000),
            response_producer="local_workbench",
        )


def _restart_failure_notice(record: dict[str, Any]) -> tuple[str, str]:
    phase = str(record.get("phase") or "unknown").strip().replace("_", " ")
    evidence = record.get("evidence") or {}
    if not evidence and phase == "runtime qualification":
        return phase, "the installed runtime could not be verified; no restart was attempted"
    if not evidence and phase in {"launch", "task definition precheck", "target validation", "launcher rejected"}:
        return phase, "the restart request could not be admitted"
    checks = (
        ("old_pid_exited", "the previous process did not exit"),
        ("new_pid_alive", "the new process is not alive"),
        ("new_pid_differs", "no replacement process was observed"),
        (
            "backend_health_ok",
            "the local Backend API and services did not become ready",
        ),
        ("instance_matches", "the restarted instance identity did not match"),
        (
            "runtime_version_verified",
            "the stable Core runtime contract changed unexpectedly",
        ),
        (
            "generation_verified",
            "the restarted instance did not publish a Function generation",
        ),
    )
    failures = [message for key, message in checks if evidence.get(key) is False]
    if failures:
        return phase, "; ".join(failures[:3])
    return phase, "restart verification did not confirm the new process"


def _restart_notice_fallback_text(
    message_key: str, message_args: dict[str, Any], *, locale: str | None = None
) -> str:
    if message_key in {"api.restart.completed", "api.restart.completed_degraded"}:
        from orchestrator.reboot_ui import render_restart_completion

        return render_restart_completion(message_key, message_args, locale=locale or "en")
    instance = message_args.get("instance") or "HASHI"
    if message_key == "api.restart.qualification_failed":
        return f"❌ {instance} could not verify the installed runtime. Restart was cancelled."
    stage = message_args.get("stage") or "unknown stage"
    reason = message_args.get("reason") or "restart verification failed"
    return f"❌ {instance} restart failed during {stage}: {reason}"


def _notify_restart_result(
    *,
    agent: str,
    record: dict[str, Any],
) -> dict[str, Any]:
    """Best-effort completion notice; delivery never changes restart truth."""

    normalized_agent = str(agent or "").strip()
    if not normalized_agent:
        return {"state": "not_requested"}
    if record.get("state") == "completed":
        from remote.restart_receipts import restart_completion_fields

        if "degraded" not in record:
            record = {**record, "degraded": _restart_degraded_summary(record)}
        message_key, message_args = restart_completion_fields(record)
    else:
        message_args = {"instance": str(record.get("target_instance") or "HASHI")}
        message_key = "api.restart.failed_detail"
        stage, reason = _restart_failure_notice(record)
        if record.get("phase") == "runtime_qualification":
            message_key = "api.restart.qualification_failed"
        message_args.update(stage=stage, reason=reason)
    notification = {
        "agent": normalized_agent,
        "message_key": message_key,
        "message_args": message_args,
    }
    origin = record.get("notify_origin")
    if origin:
        notification.update(origin=origin, ui_locale=record.get("notify_locale"),
                            publication_id=origin["notice_id"])
        source = str(origin["instance_id"]).upper()
        if source != str(_instance_info.get("instance_id") or "").upper():
            trusted, reason, _peer = _peer_has_completed_handshake(source)
            if not trusted or _protocol_manager is None or not get_shared_token():
                return {"state": "failed", "error": reason if not trusted else "trusted_route_unavailable"}
            urls = _protocol_manager.resolve_forward_urls(source, "/workbench/v1/proxy/api/admin/notify")
            if not urls:
                return {"state": "failed", "error": "peer_route_unavailable"}
            # Stable publication identity makes a lost ACK recoverable. Do not
            # fan out to alternate addresses in the same uncertain attempt.
            try:
                response = _post_json_with_optional_hmac(urls[0], notification, timeout=5)
            except Exception as exc:
                return {"state": "failed", "error": str(exc)}
            return ({"state": "delivered", "agent": normalized_agent}
                    if isinstance(response, dict) and response.get("ok") is True
                    else {"state": "failed", "error": "origin_publication_not_confirmed"})
    body = json.dumps(
        notification,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        status, content, _headers = _forward_workbench_gateway_request(
            method="POST",
            api_path="admin/notify",
            query="",
            body_bytes=body,
            request_headers={"content-type": "application/json"},
            timeout=5.0,
        )
        response = json.loads(content.decode("utf-8")) if content else {}
        if (
            not origin and status == 400
            and isinstance(response, dict)
            and response.get("error") == "message_key is not supported"
        ):
            fallback_body = json.dumps(
                {
                    "agent": normalized_agent,
                    "text": _restart_notice_fallback_text(
                        message_key, message_args, locale=record.get("notify_locale")
                    ),
                },
                separators=(",", ":"),
            ).encode("utf-8")
            status, content, _headers = _forward_workbench_gateway_request(
                method="POST",
                api_path="admin/notify",
                query="",
                body_bytes=fallback_body,
                request_headers={"content-type": "application/json"},
                timeout=5.0,
            )
            response = json.loads(content.decode("utf-8")) if content else {}
    except Exception as exc:
        return {"state": "failed", "error": str(exc)}
    if status >= 400 or not isinstance(response, dict) or response.get("ok") is not True:
        return {
            "state": "failed",
            "status": status,
            "error": str((response or {}).get("error") or f"HTTP {status}"),
        }
    return {
        "state": "delivered",
        "agent": normalized_agent,
        "chat_id": response.get("chat_id"),
    }


def _retry_restart_notification(record):
    """Recover only terminal notice intent; never launch or repeat a restart."""
    if not record.get("notify_origin") or record.get("state") not in {"completed", "failed", "rejected"}:
        return record
    delivery = record.get("notification") or {}
    if delivery.get("state") == "delivered" or float(delivery.get("next_attempt_at") or 0) > time.time():
        return record
    attempts = int(delivery.get("attempts") or 0)
    if attempts >= 8:
        return record
    record["notification"] = {"state": "pending", "attempts": attempts + 1,
                              "next_attempt_at": time.time() + min(300, 5 * 3 ** attempts)}
    record = _write_restart_record(record)
    result = _notify_restart_result(agent=record.get("notify_agent") or record.get("requester_agent"), record=record)
    record["notification"].update(result)
    return _write_restart_record(record)


_restart_notification_seen: dict[str, int] = {}
_restart_notification_due: dict[str, float] = {}


def _recover_restart_notifications():
    if not _control_hashi_root:
        return 300.0
    directory = _restart_records_dir()
    if not directory.exists():
        return 300.0
    paths = sorted(directory.glob("*.json"), key=lambda path: path.name)
    now = time.time()
    next_due: float | None = None
    live_names = {str(path.resolve()) for path in paths}
    for stale in set(_restart_notification_seen) - live_names:
        _restart_notification_seen.pop(stale, None)
        _restart_notification_due.pop(stale, None)
    # Receipt payloads are read only when new/changed or when their exact retry
    # deadline arrives. Historical delivered receipts are not reread forever.
    payload_reads = 0
    for path in paths:
        try:
            cache_key = str(path.resolve())
            stat = path.stat()
            due = float(_restart_notification_due.get(cache_key, 0.0) or 0.0)
            if (
                _restart_notification_seen.get(cache_key) == stat.st_mtime_ns
                and (not due or due > now)
            ):
                if due:
                    next_due = due if next_due is None else min(next_due, due)
                continue
            if payload_reads >= 512:
                # Preserve full durable coverage without an unbounded burst.
                # Already-processed paths will be cache hits on the next pass.
                resume_at = now + 1.0
                next_due = (
                    resume_at if next_due is None else min(next_due, resume_at)
                )
                continue
            payload_reads += 1
            if stat.st_size > 512 * 1024:
                _restart_notification_seen[cache_key] = stat.st_mtime_ns
                continue
            record = _retry_restart_notification(_read_restart_record(path.stem))
            try:
                _restart_notification_seen[cache_key] = path.stat().st_mtime_ns
            except OSError:
                _restart_notification_seen.pop(cache_key, None)
            delivery = dict(record.get("notification") or {})
            due = float(delivery.get("next_attempt_at") or 0.0)
            if (
                record.get("notify_origin")
                and record.get("state") in {"completed", "failed", "rejected"}
                and delivery.get("state") != "delivered"
                and int(delivery.get("attempts") or 0) < 8
                and due > now
            ):
                _restart_notification_due[cache_key] = due
                next_due = due if next_due is None else min(next_due, due)
            else:
                _restart_notification_due.pop(cache_key, None)
        except (ValueError, OSError, KeyError, TypeError):
            logger.warning("Restart notification remains pending: %s", path.stem)
    return max(1.0, min(300.0, (next_due - now) if next_due else 300.0))


@asynccontextmanager
async def _restart_notification_lifespan(_app):
    async def recover():
        while True:
            try:
                delay = await asyncio.to_thread(_recover_restart_notifications)
            except (ValueError, OSError):
                logger.warning("Restart notification recovery storage is unavailable")
                delay = 300.0
            await asyncio.sleep(max(1.0, float(delay or 300.0)))
    task = asyncio.create_task(recover())
    maintenance = await _start_firewall_maintenance()
    try:
        yield
    finally:
        task.cancel()
        await _stop_firewall_maintenance()
        await asyncio.gather(task, return_exceptions=True)


def _fetch_workbench_json(
    path: str,
    *,
    timeout: float = 1.0,
    required_instance_id: str = "",
) -> dict[str, Any] | None:
    normalized = path if str(path).startswith("/") else f"/{path}"
    expected = str(required_instance_id or "").strip().upper()
    hosts = list(_ordered_local_workbench_hosts(max_fallbacks=2))
    # Bounded extended discovery: the controlled Workbench API may be bound to a
    # later interface address (e.g. the 6th alias). Once the fast candidates are
    # exhausted, probe at most six extra aliases so identity verification and
    # caching still recover, mirroring the gateway's bounded extended pass.
    # Production-only (gated on the control root) so unit tests that stub the
    # host list never touch real interface enumeration.
    extended_hosts: tuple[str, ...] = ()
    if _control_hashi_root:
        extended_hosts = tuple(h for h in local_http_hosts() if h not in hosts)[:6]
    for attempt, host in enumerate([*hosts, *extended_hosts], start=1):
        req = urllib_request.Request(
            local_http_url(_workbench_port, normalized, host=host), method="GET"
        )
        try:
            with _open_local_workbench_request(
                req,
                timeout=timeout,
                connect_timeout=min(timeout, 0.8 if attempt == 1 else 0.4),
            ) as resp:
                value = json.loads(resp.read().decode("utf-8"))
                if expected and isinstance(value, dict):
                    actual = str(value.get("instance_id") or "").strip().upper()
                    if actual != expected:
                        # A foreign instance, or an older Core without the
                        # identity field, is not proof the controlled instance
                        # is reachable on this host. Keep scanning the bounded
                        # candidates instead of caching the first HTTP 200.
                        _workbench_gateway_log(
                            "local_health_identity_rejected",
                            expected_instance=expected,
                            actual_instance=actual or None,
                        )
                        _clear_cached_local_workbench_host(host)
                        continue
                _cache_local_workbench_host(host)
                return value if isinstance(value, dict) else None
        except Exception:
            _clear_cached_local_workbench_host(host)
            if (
                urllib_request.urlopen is _ORIGINAL_URLOPEN
                and _control_hashi_root
                and not _read_hashi_pid_state().get("pid_alive")
            ):
                break
            continue
    return None


def _fetch_workbench_health(timeout: float = 1.0) -> dict[str, Any] | None:
    expected = _controlled_instance_id()
    health = _fetch_workbench_json(
        "/api/health",
        timeout=timeout,
        required_instance_id=expected,
    )
    if isinstance(health, dict) and health.get("ok") is True:
        record_hashi_liveness(hashi_state="active", health=health)
    elif health is None:
        record_hashi_liveness(hashi_state=_derive_hashi_state(None), health=None)
    return health


def _request_workbench_agent_lifecycle(
    agent: str,
    *,
    action: str,
) -> dict[str, Any]:
    from orchestrator.agent_lifecycle import AGENT_LIFECYCLE_REQUEST_TIMEOUT_SECONDS

    normalized_action = str(action or "").strip().lower()
    if normalized_action not in {"start", "stop"}:
        raise AgentMoveError("unsupported Agent lifecycle action")
    body = json.dumps({"agent": str(agent)}, separators=(",", ":")).encode("utf-8")
    try:
        status, content, _headers = _forward_workbench_gateway_request(
            method="POST",
            api_path=f"admin/{normalized_action}-agent",
            query="",
            body_bytes=body,
            request_headers={"content-type": "application/json"},
            timeout=AGENT_LIFECYCLE_REQUEST_TIMEOUT_SECONDS,
        )
        payload = json.loads(content.decode("utf-8"))
    except Exception as exc:
        raise AgentMoveError(
            f"target Workbench could not {normalized_action} Agent '{agent}': {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise AgentMoveError("target Workbench returned an invalid lifecycle response")
    message = str(payload.get("message") or payload.get("error") or "")
    tolerated = (
        normalized_action == "start" and "already" in message.lower()
    ) or (
        normalized_action == "stop" and "not running" in message.lower()
    )
    if status >= 400 and not tolerated:
        raise AgentMoveError(
            f"target Workbench could not {normalized_action} Agent '{agent}': "
            f"{message or f'HTTP {status}'}"
        )
    return {
        "ok": True,
        "agent": str(agent),
        "action": normalized_action,
        "workbench_status": status,
        "message": message,
    }


def _request_workbench_reboot(
    *, agent: str, mode: str, timeout: float = 30.0
) -> tuple[int, dict[str, Any]]:
    """Request an ordinary hot reboot through loopback Workbench."""

    normalized_agent = str(agent or "").strip()
    normalized_mode = str(mode or "").strip().casefold()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", normalized_agent):
        raise ValueError("agent must be a configured HASHI Agent name")
    if normalized_mode != "min":
        raise ValueError("out-of-process reboot control supports mode=min only")
    body = json.dumps(
        {"agent": normalized_agent, "command": "/reboot min"}
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    admin_token = _workbench_admin_token()
    if admin_token:
        headers["X-Workbench-Token"] = admin_token
    last_error: Exception | None = None
    path = "/api/admin/command"
    for host in local_http_hosts():
        req = urllib_request.Request(
            local_http_url(_workbench_port, path, host=host),
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=max(0.5, float(timeout))) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return int(resp.status), dict(payload or {})
        except HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                payload = {"ok": False, "error": str(exc)}
            return int(exc.code), dict(payload or {})
        except (URLError, TimeoutError, OSError) as exc:
            last_error = exc
    raise ConnectionError(str(last_error or "local Workbench API is unavailable"))


def _hashi_control_status() -> dict[str, Any]:
    health = _fetch_workbench_health(timeout=1.0)
    pid_state = _read_hashi_pid_state()
    running = isinstance(health, dict) and health.get("ok") is True
    if running:
        state = "running"
    elif pid_state["pid_alive"]:
        state = "starting_or_stuck"
    elif pid_state["pid_file_exists"]:
        state = "stale_pid"
    else:
        state = "offline"
    return {
        "ok": True,
        "state": state,
        "hashi_running": running,
        "workbench_url": _workbench_health_url(),
        "workbench_health": health,
        **pid_state,
    }

FIREWALL_MAINTENANCE_INTERVAL_SECONDS = 120.0
_FIREWALL_MAINTENANCE_LOCK = asyncio.Lock()
# Module level on purpose: the lifespan owns this task, and the lifespan is a
# module level function. A dict keeps the existing "pop the task" style.
_FIREWALL_TASK: dict = {}


def _firewall_remote_port() -> Optional[int]:
    """The port this Remote instance is listening on, or ``None`` when unknown."""

    try:
        port = int((_instance_info or {}).get("remote_port") or 0)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


async def _start_firewall_maintenance() -> bool:
    """Own the maintenance loop from the app lifespan.

    Router startup handlers are never called once ``create_app`` supplies its
    own lifespan, so the loop has to hang off the lifespan that actually runs.
    """

    if os.name != "nt":
        return False
    if _FIREWALL_TASK.get("task") is not None:
        return True
    _FIREWALL_TASK["task"] = asyncio.create_task(
        firewall_maintenance_loop(
            root=Path(_hashi_root) if _hashi_root else Path.cwd(),
            port_getter=_firewall_remote_port,
            code_root=_control_code_root,
            hashi_root=_hashi_root or str(Path.cwd()),
        )
    )
    return True


async def _stop_firewall_maintenance() -> None:
    task = _FIREWALL_TASK.pop("task", None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def firewall_local_addresses() -> list:
    """Local unicast addresses; a failed enumeration must never break a tick."""

    try:
        return firewall_policy.usable_addresses(local_http_hosts())
    except Exception:  # noqa: BLE001 - enumeration is best effort
        return []


def firewall_address_texts(values, depth: int = 0) -> list:
    """Flatten production ``address_candidates`` payloads into host strings.

    Peers publish dictionaries (``{"host": …, "port": …}``), sometimes nested in
    ``addresses``/``candidates`` lists. ``usable_addresses`` only understands
    plain IP strings, so anything else used to read as "no paired peer" and a
    strict scope silently left the previous wide rule in place.
    """

    if depth > 3 or not values:
        return []
    if isinstance(values, dict):
        for key in ("host", "address", "ip", "value"):
            candidate = values.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return [candidate.strip()]
        for key in ("addresses", "candidates", "address_candidates"):
            nested = values.get(key)
            if nested:
                return firewall_address_texts(nested, depth + 1)
        return []
    if isinstance(values, (list, tuple, set)):
        texts: list = []
        for item in values:
            texts.extend(firewall_address_texts(item, depth + 1))
        return texts
    text = str(values).strip()
    return [text] if text else []


def firewall_paired_addresses() -> list:
    """Addresses of paired peers, used to narrow ``strict_paired`` rules."""

    manager, registry = _pairing_manager, _peer_registry
    if manager is None or registry is None:
        return []
    try:
        paired = {
            str(getattr(client, "instance_id", "") or "").strip().upper()
            for client in manager.get_paired_clients()
        }
        paired.discard("")
        if not paired:
            return []
        found: list = []
        for peer in registry.get_peers():
            identity = str(getattr(peer, "instance_id", "") or "").strip().upper()
            if identity not in paired:
                continue
            properties = getattr(peer, "properties", None) or {}
            found.extend(firewall_address_texts(properties.get("address_candidates")))
        return firewall_policy.usable_addresses(found)
    except Exception:  # noqa: BLE001 - pairing state is advisory for the rule scope
        return []


def plan_firewall_maintenance(
    *,
    root: Path,
    port,
    local_addresses=(),
    paired_addresses=(),
    now: Optional[float] = None,
    policy: Optional[str] = None,
    reconcile: bool = False,
) -> dict:
    """Read policy and state, then say whether this tick should rewrite rules.

    A missing policy file means "nobody asked Remote to own the rules", so the
    plan is a no-op instead of a silent host mutation on upgrade.
    """

    if policy is None:
        configured, policy, problem = firewall_policy.read_policy(root)
    else:
        # The caller already read the document; reuse it so a tick reads the
        # policy exactly once and a concurrent swap cannot look like "unset".
        configured, problem = True, ""
    if not configured:
        return {
            "action": "skip",
            "reason": "policy_unset",
            "policy": policy,
        }
    if problem:
        # A configured policy that cannot be read must not be replaced by the
        # default: that would widen rules the operator had narrowed.
        return {
            "action": "skip",
            "reason": problem,
            "policy": policy,
        }
    scope = firewall_policy.rule_scope(policy, port=port, paired_addresses=paired_addresses)
    digest = firewall_policy.fingerprint(
        policy=policy, scope=scope, local_addresses=local_addresses
    )
    decision = firewall_policy.maintenance_decision(
        policy=policy,
        scope=scope,
        fingerprint=digest,
        state=firewall_policy.load_state(root),
        now=now,
        reconcile=reconcile,
    )
    decision["scope"] = scope
    return decision


def run_firewall_repair(
    *,
    control_code_root,
    hashi_root,
    policy,
    scope=None,
    port=None,
    timeout: float = 180.0,
) -> dict:
    """Apply one decided scope through the ctl script's existing elevation path."""

    script = Path(control_code_root or hashi_root) / "bin" / "hashi_remote_ctl.ps1"
    if os.name != "nt" or not script.is_file():
        return {"ok": False, "error": "repair_unavailable"}
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "doctor",
        "-Repair",
        "-OutputFormat",
        "Json",
        "-HashiRoot",
        str(hashi_root),
        "-Policy",
        str(policy),
    ]
    if port:
        # The planned port must reach the rule writer; otherwise doctor derives
        # it from config and a moved listener keeps the old allowance behind.
        command += ["-Port", str(int(port))]
    addresses = (scope or {}).get("remote_address")
    if isinstance(addresses, (list, tuple)):
        flattened = [str(item).strip() for item in addresses if str(item or "").strip()]
        if flattened:
            # One argument for the whole list: repeating -PairedAddress for a
            # [string[]] switch is a duplicate parameter, so a strict scope with
            # several peers could never reach the rule writer.
            command += ["-PairedAddress", ",".join(flattened)]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"repair_failed:{type(exc).__name__}"}
    payload: dict = {"ok": False, "exit_code": int(result.returncode)}
    raw = (result.stdout or "").strip()
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        payload["result"] = parsed
        # Only a receipt that says the rules were repaired may advance
        # applied_at; a missing or silent receipt stays failed and retryable.
        # The doctor nests its verdict under "repair"; older receipts put
        # "repaired" at the top level, so accept either shape.
        receipt = parsed.get("repair")
        if not isinstance(receipt, dict):
            receipt = parsed
        payload["ok"] = bool(
            int(result.returncode) == 0 and receipt.get("repaired") is True
        )
        if not payload["ok"]:
            payload["error"] = "repair_not_confirmed"
    else:
        payload["error"] = "repair_receipt_missing"
    return payload


async def maintain_firewall_once(
    *,
    root: Path,
    port,
    code_root,
    hashi_root,
    runner=None,
    now: Optional[float] = None,
    reconcile: bool = False,
) -> dict:
    """One tick: plan, and when the plan says so, apply and record the outcome."""

    # One read decides both "is Remote asked to own the rules" and which mode
    # applies. ``is_configured()`` used to be a bare stat here, so a writer
    # swapping the document at that exact instant made the tick skip although
    # the policy was readable again immediately afterwards.
    configured, policy, problem = firewall_policy.read_policy(root)
    if not configured:
        # Nobody has asked Remote to own the rules, so do not even enumerate
        # interfaces: an unconfigured instance must look exactly as it did before.
        return {
            "action": "skip",
            "reason": "policy_unset",
            "policy": policy,
        }
    if problem:
        return {
            "action": "skip",
            "reason": problem,
            "policy": policy,
        }
    plan = plan_firewall_maintenance(
        root=root,
        port=port,
        local_addresses=firewall_local_addresses(),
        paired_addresses=firewall_paired_addresses(),
        now=now,
        policy=policy,
        reconcile=reconcile,
    )
    if plan.get("action") != "apply":
        return plan
    repair = runner or run_firewall_repair
    try:
        outcome = await asyncio.to_thread(
            repair,
            control_code_root=code_root,
            hashi_root=hashi_root,
            policy=plan["policy"],
            scope=plan.get("scope"),
            port=port,
        )
    except Exception as exc:  # noqa: BLE001 - a repair must never kill the loop
        outcome = {"ok": False, "error": f"repair_failed:{type(exc).__name__}"}
    ok = bool(isinstance(outcome, dict) and outcome.get("ok"))
    stamp = time.time() if now is None else float(now)
    firewall_policy.save_state(
        root,
        {
            "schema_version": firewall_policy.STATE_SCHEMA_VERSION,
            "policy": plan["policy"],
            "fingerprint": plan["fingerprint"],
            "result": "ok" if ok else "failed",
            "attempt_at": stamp,
            "applied_at": stamp if ok else 0.0,
            "reason": plan.get("reason"),
            "error": "" if ok else str((outcome or {}).get("error") or ""),
        },
    )
    return {**plan, "result": "ok" if ok else "failed", "outcome": outcome}


async def _firewall_maintenance_guarded(**kwargs) -> dict:
    """Serialise ticks so two triggers never rewrite the same rules at once."""

    async with _FIREWALL_MAINTENANCE_LOCK:
        return await maintain_firewall_once(**kwargs)


async def maintain_exchange_peer_firewall() -> dict:
    """Reconcile local policy through the same guarded entry as a periodic tick."""
    port = _firewall_remote_port()
    if os.name != "nt" or not port or not _hashi_root or not _control_code_root:
        return {"action": "skip", "reason": "local_maintenance_unavailable"}
    repair = asyncio.create_task(_firewall_maintenance_guarded(
        root=Path(_hashi_root), port=port, code_root=_control_code_root, hashi_root=_hashi_root,
        reconcile=True,
    ))
    try:
        return await asyncio.shield(repair)
    except asyncio.CancelledError:
        # A Windows runner already started cannot be cancelled by task
        # cancellation. Keep its existing maintenance lock until it settles.
        await asyncio.gather(repair, return_exceptions=True)
        raise


async def firewall_maintenance_loop(
    *,
    root: Path,
    port_getter,
    code_root,
    hashi_root,
    interval: float = FIREWALL_MAINTENANCE_INTERVAL_SECONDS,
) -> None:
    """Keep the rules aligned across start, IP change, port change and roaming."""

    while True:
        try:
            port = port_getter()
            if port:
                outcome = await _firewall_maintenance_guarded(
                    root=root,
                    port=port,
                    code_root=code_root,
                    hashi_root=hashi_root,
                )
                if outcome.get("action") == "apply":
                    logger.info(
                        "Remote firewall maintenance: %s -> %s",
                        outcome.get("reason"),
                        outcome.get("result"),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop outlives any single failure
            logger.warning("Remote firewall maintenance tick failed", exc_info=True)
        await asyncio.sleep(max(5.0, float(interval)))


# ── Exchange relay gateway forwarding ────────────────────────────────

EXCHANGE_RELAY_ENVELOPE_MAX_BYTES = 16 * 1024 * 1024 + 65_536


def _relay_config_peer(peer_registered_instance_id: str):
    """The configured Exchange peer for a registered instance id, or None."""
    if not _hashi_root:
        return None
    peer = str(peer_registered_instance_id or "").strip()
    if not peer:
        return None
    try:
        from orchestrator.exchange_config import load_exchange_config

        config = load_exchange_config(_hashi_root)
    except (OSError, ValueError):
        return None
    if not config.enabled:
        return None
    for item in config.connectivity_peers:
        if item.registered_instance_id == peer:
            return item
    return None


def _relay_peer_allowed(peer_registered_instance_id: str) -> bool:
    """True only for a configured Exchange coordination peer of this instance.

    The Exchange already enforces the per-direction relay grant; the target
    checks its own configuration too so a mis-scoped grant can never turn this
    instance into a gateway for an instance it was never paired with.
    """
    return _relay_config_peer(peer_registered_instance_id) is not None


def _relay_peer_public_instance_id(peer_registered_instance_id: str) -> str:
    """The peer's public instance id (what sessions and HAL name), else its registered id."""
    registered = str(peer_registered_instance_id or "").strip()
    peer = _relay_config_peer(registered)
    public = str(getattr(peer, "remote_instance_id", "") or "").strip().upper()
    return public or registered.upper()


def _relay_loopback_hosts() -> tuple[str, ...]:
    """Loopback-only host candidates for a relay-served target request.

    A paired peer's request is authenticated by Exchange and must be answered
    by this machine's local Workbench only: reusing the LAN interface
    candidates of the ordinary local hop would let a relayed call reach a
    different listener than the loopback gateway.
    """
    hosts = tuple(host for host in local_http_hosts() if _is_loopback_host(host))
    return hosts or ("127.0.0.1",)


def _is_loopback_host(host: str | None) -> bool:
    value = str(host or "").strip().strip("[]").lower()
    if not value:
        return False
    if value == "localhost":
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


async def _workbench_gateway_status_payload(
    authenticated_instance: str,
) -> dict[str, Any]:
    """The body ``GET /workbench/v1/status`` answers with, signed or relayed."""
    health = await asyncio.to_thread(_fetch_workbench_health, 1.0)
    hashi_status = _derive_hashi_state(health)
    record_hashi_liveness(hashi_state=hashi_status, health=health)
    return {
        "ok": True,
        "gateway": "workbench_v1",
        "authenticated_instance": authenticated_instance,
        "remote_status": "ready",
        "hashi_status": hashi_status,
        "hashi_running": hashi_status == "active",
        "can_start_hashi": bool(_control_hashi_root),
        "instance": {
            "instance_id": _instance_info.get("instance_id"),
            "display_name": _instance_info.get("display_name"),
            "hashi_version": _instance_info.get("hashi_version"),
            "platform": _instance_info.get("platform"),
            "remote_port": _instance_info.get("remote_port"),
            "workbench_port": _instance_info.get("workbench_port", _workbench_port),
            "hashi_status": hashi_status,
            "hashi_running": hashi_status == "active",
            "can_start_hashi": bool(_control_hashi_root),
        },
        "workbench_online": health is not None,
        "workbench_health": health,
    }


async def serve_exchange_relay_request(
    peer_registered_instance_id: str, payload: bytes
) -> bytes:
    """Answer one gateway request a paired peer sent over the Exchange relay.

    The path allow-list is enforced here again: the initiator already checked
    it, but the target is the side that would run the request, so it never
    trusts the envelope it received.
    """
    try:
        request = decode_relay_request(payload)
    except RelayForwardError as exc:
        return encode_relay_error(request_id="", code=exc.code)
    request_id = str(request["request_id"])
    if not _relay_peer_allowed(peer_registered_instance_id):
        return encode_relay_error(request_id=request_id, code="relay_peer_not_allowed")
    peer_instance_id = _relay_peer_public_instance_id(peer_registered_instance_id)
    path = request["path"]
    if not relay_path_allowed(path):
        return encode_relay_error(request_id=request_id, code="relay_path_not_allowed")
    method = request["method"]
    headers = request["headers"]
    body = request["body"]
    if path == RELAY_STATUS_PATH:
        try:
            content = await _workbench_gateway_status_payload(peer_instance_id)
        except Exception:  # noqa: BLE001 - a failure is a code, never this trace
            return encode_relay_error(request_id=request_id, code="relay_gateway_failed")
        return encode_relay_response(
            request_id=request_id,
            status=200,
            headers={"content-type": "application/json"},
            body=json.dumps(content, ensure_ascii=False).encode("utf-8"),
        )
    parsed = urlsplit(path)
    api_path = parsed.path[len(RELAY_PROXY_PREFIX) :]
    query = parsed.query
    normalized_api_path = str(api_path or "").strip().strip("/")
    # The direct gateway route enforces these two rules for every caller; a
    # relayed caller is no exception. Reuse the exact same rules instead of
    # silently accepting a route the direct path would refuse.
    if normalized_api_path == "v1/hal/peer":
        try:
            hal_body = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, ValueError):
            hal_body = None
        if not isinstance(hal_body, dict):
            return encode_relay_response(
                request_id=request_id,
                status=400,
                headers={"content-type": "application/json"},
                body=json.dumps(
                    {"ok": False, "error_code": "hal_peer_invalid"}, ensure_ascii=False
                ).encode("utf-8"),
            )
        hal_source = str(hal_body.get("source_instance") or "").strip().upper()
        hal_target = str(hal_body.get("target_instance") or "").strip().upper()
        local_instance = str(_instance_info.get("instance_id") or "").strip().upper()
        if (
            not hal_source
            or hal_source != peer_instance_id
            or not local_instance
            or hal_target != local_instance
            or hal_source == local_instance
        ):
            return encode_relay_response(
                request_id=request_id,
                status=403,
                headers={"content-type": "application/json"},
                body=json.dumps(
                    {"ok": False, "error_code": "hal_peer_identity_mismatch"},
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
    # Seal the network origin before the local Workbench hop sees a session
    # run, exactly as the direct gateway path does: the API must be able to
    # tell a relay-arrived request from a purely local one.
    upstream_body = _with_remote_workbench_ingress_evidence(
        method=method,
        api_path=api_path,
        body_bytes=body,
        authenticated_instance=peer_instance_id,
    )
    try:
        timeout = _workbench_gateway_route_timeout(
            method=method, api_path=api_path, request_headers=headers
        )
        status, content, response_headers = await asyncio.to_thread(
            _forward_workbench_gateway_request,
            method=method,
            api_path=api_path,
            query=query,
            body_bytes=upstream_body,
            request_headers=headers,
            timeout=timeout,
            loopback_only=True,
        )
    except ValueError:
        return encode_relay_error(
            request_id=request_id, code="relay_gateway_invalid_request"
        )
    except WorkbenchGatewayError as exc:
        failure = _workbench_gateway_failure_payload(exc, method=method)
        return encode_relay_response(
            request_id=request_id,
            status=int(getattr(exc, "status", 502) or 502),
            headers={"content-type": "application/json", "cache-control": "no-store"},
            body=json.dumps(failure, ensure_ascii=False).encode("utf-8"),
        )
    except ConnectionError as exc:
        failure = _workbench_upstream_failure(exc, method=method, phase="request")
        return encode_relay_response(
            request_id=request_id,
            status=503,
            headers={"content-type": "application/json", "cache-control": "no-store"},
            body=json.dumps(
                _workbench_gateway_failure_payload(failure, method=method),
                ensure_ascii=False,
            ).encode("utf-8"),
        )
    except Exception:  # noqa: BLE001 - a refusal the peer can act on, no trace
        return encode_relay_error(request_id=request_id, code="relay_gateway_failed")
    return encode_relay_response(
        request_id=request_id,
        status=int(status),
        headers=dict(response_headers or {}),
        body=content,
    )


def create_app(
    instance_info: dict,
    pairing_manager: PairingManager,
    terminal_executor: TerminalExecutor,
    peer_registry=None,
    protocol_manager=None,
    exchange_transport=None,
    lan_readiness_cache=None,
    workbench_port: int = DEFAULT_WORKBENCH_PORT,
    hashi_root: str = None,
    control_hashi_root: str = None,
    control_code_root: str = None,
    diag_logs_gate: Optional[DiagLogsGate] = None,
    diag_remote_log_file: str = None,
) -> FastAPI:
    """Create the FastAPI application with all context injected."""

    global _instance_info, _peer_registry, _pairing_manager, _terminal_executor
    global _workbench_port, _hashi_root, _control_hashi_root, _control_code_root, _protocol_manager, _exchange_transport, _attachment_store, _lan_readiness_cache

    _instance_info = instance_info
    _peer_registry = peer_registry
    _pairing_manager = pairing_manager
    _terminal_executor = terminal_executor
    _protocol_manager = protocol_manager
    _exchange_transport = exchange_transport
    if _exchange_transport is not None and hasattr(
        _exchange_transport, "set_relay_request_handler"
    ):
        _exchange_transport.set_relay_request_handler(serve_exchange_relay_request)
    _lan_readiness_cache = lan_readiness_cache
    _workbench_port = workbench_port
    _hashi_root = hashi_root
    _control_hashi_root = control_hashi_root or hashi_root
    _control_code_root = control_code_root or _control_hashi_root
    reset_local_workbench_transport_state()
    _attachment_store = AttachmentStore(
        root=Path(hashi_root) if hashi_root else Path.cwd(),
        instance_id=str(instance_info.get("instance_id") or "hashi"),
    )

    set_pairing_manager(pairing_manager)
    set_lan_mode(pairing_manager.lan_mode)
    set_shared_token(load_shared_token(Path(hashi_root) if hashi_root else None))

    app = FastAPI(
        title="Hashi Remote",
        description="HASHI inter-instance communication and control",
        version="1.0.0",
        docs_url="/docs",
        lifespan=_restart_notification_lifespan,
    )


    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(WorkbenchGatewayTransportMiddleware)

    # ── Health ──────────────────────────────────────────────

    @app.get("/health")
    async def health(request: Request):
        peers = []
        authenticated = try_authenticate_request(request, allow_loopback=True)
        if _peer_registry:
            if _protocol_manager:
                peers = [_protocol_manager.get_peer_view(p) for p in _peer_registry.get_peers()]
            else:
                peers = [p.to_dict() for p in _peer_registry.get_peers()]
        protocol_status_view = _protocol_manager.get_protocol_status() if _protocol_manager else {}
        local_network_profile = protocol_status_view.get("local_network_profile")
        discovery_status = dict(protocol_status_view.get("discovery") or {})
        health_state = (
            "ready"
            # Foreign advertisements can fail authentication without disabling
            # this local service. Keep peer trust failures in discovery.state;
            # readiness still requires every configured discovery backend.
            if not discovery_status or discovery_status.get("readiness") in {"ready", "disabled"}
            else "degraded"
        )
        with _HASHI_LIVENESS_LOCK:
            liveness = dict(_HASHI_LIVENESS_STATE)
        hashi_status = str(liveness.get("hashi_state") or "unknown")
        hashi_running = bool(liveness.get("hashi_running"))
        can_start_hashi = bool(_control_hashi_root)
        if not authenticated:
            instance_view = {
                "instance_id": _instance_info.get("instance_id"),
                "display_name": _instance_info.get("display_name"),
                "workbench_port": _instance_info.get("workbench_port"),
                "platform": _instance_info.get("platform"),
                "hashi_version": _instance_info.get("hashi_version"),
                "remote_port": _instance_info.get("remote_port"),
                "hashi_status": hashi_status,
                "hashi_running": hashi_running,
                "can_start_hashi": can_start_hashi,
            }
            if _protocol_manager:
                instance_view["capabilities"] = _protocol_capabilities_with_api_endpoints(
                    list(protocol_status_view.get("capabilities") or [])
                )
            return {
                "ok": True,
                "instance": instance_view,
                "hostname": socket.gethostname(),
                "platform": platform.system().lower(),
                "ts": time.time(),
                "peer_count": len(peers),
                "protocol_auth_mode": protocol_auth_mode(),
                "lan_mode": is_lan_mode(),
                "pairing_auto_approve": bool(
                    _pairing_manager and _pairing_manager.auto_approve
                ),
                "pairing_token_ttl_seconds": (
                    _pairing_manager.token_ttl_seconds if _pairing_manager else None
                ),
                "trusted_view": False,
                "shared_token_configured": has_shared_token(),
                "status": health_state,
                "remote_status": health_state,
                "hashi_status": hashi_status,
                "hashi_running": hashi_running,
                "can_start_hashi": can_start_hashi,
                "discovery": discovery_status,
                "lan_readiness": (
                    _lan_readiness_cache.projection() if _lan_readiness_cache else None
                ),
            }
        authenticated_instance_view = {
            **_instance_info,
            "hashi_status": hashi_status,
            "hashi_running": hashi_running,
            "can_start_hashi": can_start_hashi,
        }
        return {
            "ok": True,
            "status": health_state,
            "remote_status": health_state,
            "hashi_status": hashi_status,
            "hashi_running": hashi_running,
            "can_start_hashi": can_start_hashi,
            "instance": authenticated_instance_view,
            "hostname": socket.gethostname(),
            "platform": platform.system().lower(),
            "ts": time.time(),
            "local_network_profile": local_network_profile,
            "peers": peers,
            "protocol_auth_mode": protocol_auth_mode(),
            "lan_mode": is_lan_mode(),
            "pairing_auto_approve": bool(
                _pairing_manager and _pairing_manager.auto_approve
            ),
            "pairing_token_ttl_seconds": (
                _pairing_manager.token_ttl_seconds if _pairing_manager else None
            ),
            "trusted_view": True,
            "discovery": discovery_status,
            "lan_readiness": (
                _lan_readiness_cache.projection() if _lan_readiness_cache else None
            ),
            "credential": dict(protocol_status_view.get("credential") or {}),
        }


    @app.get("/firewall/policy")
    async def firewall_policy_get(request: Request):
        """Local-only view of the policy and the last maintenance outcome."""

        if not is_loopback_request(request):
            raise HTTPException(status_code=403, detail="firewall_policy_is_local_only")
        root = Path(_hashi_root) if _hashi_root else Path.cwd()
        state = firewall_policy.load_state(root)
        return {
            "ok": True,
            "policy": firewall_policy.load_policy(root),
            "configured": firewall_policy.is_configured(root),
            "policies": list(firewall_policy.POLICIES),
            "default_policy": firewall_policy.DEFAULT_POLICY,
            "last": {
                key: state.get(key)
                for key in ("result", "reason", "attempt_at", "applied_at", "fingerprint", "error")
            },
        }

    @app.post("/firewall/policy")
    async def firewall_policy_set(request: Request):
        """Store the policy and run one tick so the choice takes effect at once."""

        if not is_loopback_request(request):
            raise HTTPException(status_code=403, detail="firewall_policy_is_local_only")
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid_firewall_policy")
        requested = payload.get("policy") if isinstance(payload, dict) else None
        if firewall_policy.normalize_policy(requested) != str(requested or "").strip().lower():
            raise HTTPException(status_code=400, detail="invalid_firewall_policy")
        root = Path(_hashi_root) if _hashi_root else Path.cwd()
        stored = firewall_policy.save_policy(root, requested)
        port = _firewall_remote_port()
        if port:
            asyncio.create_task(
                _firewall_maintenance_guarded(
                    root=root,
                    port=port,
                    code_root=_control_code_root,
                    hashi_root=_hashi_root or str(root),
                )
            )
        return {"ok": True, "policy": stored}

    @app.post("/lan-readiness/report")
    async def lan_readiness_report(request: Request):
        """Accept an explicit, bounded local diagnostics report (Windows doctor).

        Loopback-or-HMAC only. Stores a validated snapshot for the read-only
        /health projection; a rejected or missing report never affects any
        other endpoint. No PowerShell, firewall scan or network probe runs on
        this path or on any later /health read.
        """
        if _lan_readiness_cache is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "lan_readiness_unavailable"},
            )
        authenticated = try_authenticate_request(request, allow_loopback=True)
        if not authenticated:
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "authentication_required"},
            )
        # Enforce the 32 KiB bound BEFORE accumulating an unbounded body.
        # A declared Content-Length rejects early; chunked uploads are read
        # through a bounded stream so a hostile client cannot force a large
        # in-memory buffer past the limit.
        content_length = request.headers.get("content-length")
        try:
            declared_length = int(content_length) if content_length is not None else -1
        except ValueError:
            declared_length = -1
        if declared_length > MAX_REPORT_BYTES:
            return JSONResponse(
                status_code=413,
                content={"ok": False, "error": "lan_readiness_report_too_large"},
            )
        raw_chunks: list[bytes] = []
        raw_size = 0
        try:
            async for chunk in request.stream():
                raw_chunks.append(chunk)
                raw_size += len(chunk)
                if raw_size > MAX_REPORT_BYTES:
                    return JSONResponse(
                        status_code=413,
                        content={"ok": False, "error": "lan_readiness_report_too_large"},
                    )
        except Exception:
            # A client abort or transport error is an empty report, not a crash.
            raw_chunks = []
        raw = b"".join(raw_chunks)
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeError, json.JSONDecodeError):
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "lan_readiness_report_invalid_json"},
            )
        try:
            projection = _lan_readiness_cache.update(payload)
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "invalid_lan_readiness_report",
                    "detail": str(exc)[:200],
                },
            )
        return {"ok": True, "lan_readiness": projection}

    app.include_router(peer_connectivity.create_router(
        instance_id=str(instance_info.get("instance_id") or "").strip().upper(),
        protocol_manager=protocol_manager,
        readiness_cache=lan_readiness_cache,
        read_body=_bounded_request_body,
        signed_response=_shared_token_response,
    ))

    @app.get("/version/v1")
    async def version_query(request: Request):
        """Return local Workbench facts only to a mutually authenticated peer."""

        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=b"",
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Version query authentication failed",
                    "code": reason,
                },
            )
        payload = await asyncio.to_thread(
            _fetch_workbench_json,
            "/api/version",
            timeout=3.0,
        )
        if not payload or payload.get("ok") is False:
            return _agent_move_response(
                request,
                status_code=503,
                content={
                    "ok": False,
                    "error": "Local Workbench version facts are unavailable",
                },
            )
        result = dict(payload)
        result["authenticated_instance"] = authenticated_instance
        result["authenticated_response_proof"] = True
        return _agent_move_response(request, result)

    # ── HASHI Workbench Gateway ─────────────────────────────

    @app.get("/workbench/v1/status")
    async def workbench_gateway_status(request: Request):
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=b"",
        )
        if not ok:
            return JSONResponse(status_code=401, content={
                "ok": False,
                "error_code": "auth_required" if reason == "auth_required" else "auth_failed",
                "failure_layer": "remote_authentication",
                "instance_id": _instance_info.get("instance_id"),
                "detail": "Shared request credentials are required." if reason == "auth_required"
                    else "Remote authentication failed. Check the connection credential, clock and signed request.",
            })
        return _shared_token_response(
            request,
            await _workbench_gateway_status_payload(str(authenticated_instance or "")),
        )

    @app.websocket("/workbench/v1/proxy/api/v1/translate/calls/{call_id}/media")
    async def workbench_gateway_translate_media_ws(socket: WebSocket, call_id: str):
        from types import SimpleNamespace
        import aiohttp

        req_adapter = SimpleNamespace(
            headers=socket.headers,
            method="GET",
            url=socket.url,
        )
        ok, reason, _authenticated_instance = verify_protocol_request(
            req_adapter,
            body_bytes=b"",
        )
        if not ok:
            await socket.send_denial_response(
                JSONResponse(
                    status_code=401,
                    content={
                        "ok": False,
                        "error_code": "auth_required" if reason == "auth_required" else "auth_failed",
                        "failure_layer": "remote_authentication",
                    },
                )
            )
            return

        if not _workbench_port:
            await socket.send_denial_response(
                JSONResponse(
                    status_code=503,
                    content={"ok": False, "error_code": "local_workbench_unavailable"},
                )
            )
            return

        request_headers = {name.lower(): value for name, value in socket.headers.items()}
        raw_upstream_headers = _workbench_gateway_upstream_headers(
            request_headers,
            preserve_caller_credential=False,
        )
        upstream_headers = {
            k: v for k, v in raw_upstream_headers.items()
            if k.lower() not in {"connection", "upgrade", "host"}
            and not k.lower().startswith("sec-websocket-")
        }
        query = socket.url.query
        upstream_path = f"/api/v1/translate/calls/{quote(call_id, safe='')}/media"
        if query:
            upstream_path = f"{upstream_path}?{query}"
        upstream_url = f"ws://127.0.0.1:{int(_workbench_port)}{upstream_path}"

        accepted = False
        try:
            async with aiohttp.ClientSession(trust_env=False) as http:
                try:
                    upstream_cm = http.ws_connect(
                        upstream_url,
                        headers=upstream_headers,
                        heartbeat=20,
                        max_msg_size=262144,
                    )
                    upstream = await upstream_cm.__aenter__()
                except aiohttp.WSServerHandshakeError as exc:
                    status = exc.status if exc.status in {400, 401, 403, 404, 409, 429, 503} else 502
                    await socket.send_denial_response(
                        JSONResponse(
                            status_code=status,
                            content={"ok": False, "error_code": "live_media_upstream_rejected"},
                        )
                    )
                    return
                try:
                    await socket.accept()
                    accepted = True

                    async def _incoming():
                        while True:
                            frame = await socket.receive()
                            if frame["type"] == "websocket.disconnect":
                                return
                            if frame.get("bytes") is not None:
                                data = frame["bytes"]
                                if len(data) > 262144:
                                    raise ValueError("media_frame_limit")
                                await upstream.send_bytes(data)
                            elif frame.get("text") is not None:
                                text = frame["text"]
                                if len(text.encode()) > 262144:
                                    raise ValueError("media_frame_limit")
                                await upstream.send_str(text)

                    async def _outgoing():
                        async for message in upstream:
                            if message.type == aiohttp.WSMsgType.BINARY:
                                await socket.send_bytes(message.data)
                            elif message.type == aiohttp.WSMsgType.TEXT:
                                await socket.send_text(message.data)
                            elif message.type in {aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE}:
                                return

                    tasks = [
                        asyncio.create_task(_incoming()),
                        asyncio.create_task(_outgoing()),
                    ]
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    await upstream_cm.__aexit__(None, None, None)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception:
            with __import__("contextlib").suppress(Exception):
                if accepted:
                    await socket.close(code=1011)
                else:
                    await socket.send_denial_response(
                        JSONResponse(
                            status_code=503,
                            content={"ok": False, "error_code": "local_workbench_unavailable"},
                        )
                    )
        finally:
            if accepted:
                with __import__("contextlib").suppress(Exception):
                    await socket.close()

    @app.api_route(
        "/workbench/v1/proxy/api/{api_path:path}",
        methods=sorted(_WORKBENCH_GATEWAY_METHODS),
    )
    async def workbench_gateway_proxy(request: Request, api_path: str):
        route_started = time.monotonic()
        body_bytes = await request.body()
        request_headers = {name.lower(): value for name, value in request.headers.items()}
        trace_facts = _workbench_gateway_trace_facts(request_headers)
        trace_headers = _workbench_gateway_trace_headers(request_headers)
        safe_api_path = _workbench_gateway_token(str(api_path or "").strip().strip("/"))
        _workbench_gateway_log(
            "proxy_received", **trace_facts, method=request.method,
            api_path=safe_api_path, request_bytes=len(body_bytes),
        )
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
        )
        if not ok:
            _workbench_gateway_log(
                "proxy_auth_failed", **trace_facts, method=request.method,
                api_path=safe_api_path, duration_ms=int((time.monotonic() - route_started) * 1000),
                error_code="auth_required" if reason == "auth_required" else "auth_invalid",
                response_producer="remote_gateway",
            )
            return JSONResponse(status_code=401, content={
                "ok": False,
                "error_code": "auth_required" if reason == "auth_required" else "auth_failed",
                "failure_layer": "remote_authentication",
                "instance_id": _instance_info.get("instance_id"),
                "detail": "Shared request credentials are required." if reason == "auth_required"
                    else "Remote authentication failed. Check the connection credential, clock and signed request.",
            })
        normalized_api_path = str(api_path or "").strip().strip("/")
        if normalized_api_path == "v1/hal/peer":
            try:
                hal_peer_body = json.loads(body_bytes)
            except (ValueError, UnicodeError):
                hal_peer_body = None
            if not isinstance(hal_peer_body, dict):
                return _shared_token_response(
                    request, {"ok": False, "error_code": "hal_peer_invalid"}, status_code=400,
                )
            source = str(hal_peer_body.get("source_instance") or "").strip().upper()
            target = str(hal_peer_body.get("target_instance") or "").strip().upper()
            local = str(_instance_info.get("instance_id") or "").strip().upper()
            if not source or source != authenticated_instance or not local or target != local or source == local:
                return _shared_token_response(
                    request, {"ok": False, "error_code": "hal_peer_identity_mismatch"}, status_code=403,
                )
        body_bytes = _with_remote_workbench_ingress_evidence(
            method=request.method,
            api_path=api_path,
            body_bytes=body_bytes,
            authenticated_instance=authenticated_instance,
        )
        _workbench_gateway_log(
            "proxy_authenticated", **trace_facts, method=request.method,
            api_path=safe_api_path,
        )
        normalized_rel_path = str(api_path or "").strip().strip("/")
        wants_sse = request.method.upper() == "GET" and (
            normalized_rel_path == "v2/frontend/events/stream"
            or "text/event-stream" in str(request_headers.get("accept") or "").lower()
        )
        if wants_sse:
            return await _stream_workbench_gateway_sse(
                api_path=api_path,
                query=request.url.query,
                request_headers=request_headers,
                trace_headers=trace_headers,
                trace_facts=trace_facts,
                route_started=route_started,
                safe_api_path=safe_api_path,
            )
        forward_task = asyncio.create_task(asyncio.to_thread(
            _forward_workbench_gateway_request,
            method=request.method,
            api_path=api_path,
            query=request.url.query,
            body_bytes=body_bytes,
            request_headers=request_headers,
            timeout=_workbench_gateway_route_timeout(
                method=request.method,
                api_path=api_path,
                request_headers=request_headers,
            ),
        ))
        try:
            status, content, headers = await asyncio.shield(forward_task)
        except asyncio.CancelledError:
            _workbench_gateway_log(
                "proxy_client_cancelled", **trace_facts, method=request.method,
                api_path=safe_api_path, duration_ms=int((time.monotonic() - route_started) * 1000),
                response_producer="client_transport",
            )
            forward_task.add_done_callback(
                lambda completed: _observe_detached_workbench_gateway(
                    completed,
                    trace_facts=trace_facts,
                    method=request.method,
                    api_path=safe_api_path,
                    started=route_started,
                )
            )
            raise
        except ValueError as exc:
            _workbench_gateway_log(
                "proxy_response_ready", **trace_facts, method=request.method,
                api_path=safe_api_path, status=400,
                duration_ms=int((time.monotonic() - route_started) * 1000),
                error_code="invalid_request", response_producer="remote_gateway",
            )
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": str(exc)},
                headers=trace_headers,
            )
        except WorkbenchGatewayError as exc:
            _workbench_gateway_log(
                "proxy_response_ready", **trace_facts, method=request.method,
                api_path=safe_api_path, status=exc.status,
                duration_ms=int((time.monotonic() - route_started) * 1000),
                error_code=exc.code, response_producer="remote_gateway",
            )
            return JSONResponse(status_code=exc.status,
                content=_workbench_gateway_failure_payload(exc, method=request.method),
                headers={**trace_headers, "Cache-Control": "no-store"})
        except ConnectionError as exc:
            failure = _workbench_upstream_failure(exc, method=request.method, phase="request")
            _workbench_gateway_log(
                "proxy_response_ready", **trace_facts, method=request.method,
                api_path=safe_api_path, status=503,
                duration_ms=int((time.monotonic() - route_started) * 1000),
                error_code="local_workbench_unavailable", response_producer="remote_gateway",
            )
            return JSONResponse(
                status_code=503,
                content=_workbench_gateway_failure_payload(failure, method=request.method),
                headers={**trace_headers, "Cache-Control": "no-store"},
            )
        headers = {**trace_headers, **headers}
        _workbench_gateway_log(
            "proxy_response_ready", **trace_facts, method=request.method,
            api_path=safe_api_path, status=status, response_bytes=len(content),
            duration_ms=int((time.monotonic() - route_started) * 1000),
            response_producer="local_workbench",
        )
        if normalized_api_path in {"bridge/transfer", "bridge/fork", "v1/hal/peer"}:
            try:
                payload = json.loads(content.decode("utf-8")) if content else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return _shared_token_response(
                    request,
                    {"ok": False, "error": "Local Workbench returned invalid JSON"},
                    status_code=502,
                    headers=trace_headers,
                )
            if not isinstance(payload, dict):
                return _shared_token_response(
                    request,
                    {"ok": False, "error": "Local Workbench returned invalid JSON"},
                    status_code=502,
                    headers=trace_headers,
                )
            return _shared_token_response(request, payload, status_code=status, headers=trace_headers)
        return Response(content=content, status_code=status, headers=headers)

    # ── Peers ────────────────────────────────────────────────

    @app.get("/peers")
    async def list_peers(request: Request):
        authenticated = try_authenticate_request(request, allow_loopback=True)
        peers = []
        if authenticated and _protocol_manager and str(request.query_params.get("refresh") or "").lower() in {"1", "true", "yes"}:
            await _protocol_manager.refresh_peer_liveness_for_status()
        if _peer_registry:
            if _protocol_manager:
                peers = [_protocol_manager.get_peer_view(p) for p in _peer_registry.get_peers()]
            else:
                peers = [p.to_dict() for p in _peer_registry.get_peers()]
        if not authenticated:
            return {"ok": True, "peers": [], "count": len(peers), "trusted_view": False}
        return {"ok": True, "peers": peers, "count": len(peers)}

    @app.get("/protocol/status")
    async def protocol_status(request: Request):
        if _protocol_manager is None:
            return {"ok": False, "error": "protocol manager unavailable"}
        authenticated = try_authenticate_request(request, allow_loopback=True)
        rescue_start_enabled = True  # Fixed lifecycle APIs use their existing authentication.
        if not authenticated:
            return {
                "ok": True,
                **_redacted_protocol_status(),
                "rescue_start_enabled": rescue_start_enabled,
                "rescue_restart_enabled": rescue_start_enabled,
                "rescue_reboot_enabled": rescue_start_enabled,
                "rescue_start_requirement": "authenticated_instance_control",
            }
        protocol_state = _protocol_manager.get_protocol_status()
        return {
            "ok": True,
            **protocol_state,
            "capabilities": _protocol_capabilities_with_api_endpoints(
                list((protocol_state or {}).get("capabilities") or [])
            ),
            "protocol_auth_mode": protocol_auth_mode(),
            "shared_token_configured": has_shared_token(),
            "lan_mode": is_lan_mode(),
            "protocol_api_state": _protocol_api_state_summary(),
            "rescue_start_enabled": rescue_start_enabled,
            "rescue_restart_enabled": rescue_start_enabled,
            "rescue_reboot_enabled": rescue_start_enabled,
            "rescue_start_requirement": "authenticated_instance_control",
            "trusted_view": True,
        }

    @app.post("/tui/proxy")
    async def tui_proxy(request: Request, payload: TuiProxyRequest):
        """Route a local TUI operation to a mutually authenticated peer."""
        if not is_loopback_request(request):
            logger.warning("TUI proxy rejected non-local caller: client=%s", request.client)
            return JSONResponse(status_code=403, content={"ok": False, "error": "loopback_required"})
        if _protocol_manager is None or not has_shared_token():
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "trusted_remote_unavailable"},
            )

        target_instance = str(payload.target_instance or "").strip().upper()
        local_instance = str(_instance_info.get("instance_id") or "").strip().upper()
        if not target_instance or target_instance == local_instance:
            return JSONResponse(status_code=400, content={"ok": False, "error": "invalid_remote_target"})
        handshaken, reason, _peer = _peer_has_completed_handshake(target_instance)
        if not handshaken:
            logger.warning("TUI proxy target rejected: target=%s reason=%s", target_instance, reason)
            return JSONResponse(status_code=409, content={"ok": False, "error": reason})

        protocol_payload = ProtocolTuiRequest(
            from_instance=local_instance,
            operation=payload.operation,
            agent=payload.agent,
            text=payload.text,
            client_id=payload.client_id,
            idempotency_key=payload.idempotency_key,
            ui_locale=payload.ui_locale,
            delivery_policy=payload.delivery_policy,
            session_id=payload.session_id,
            run_id=payload.run_id,
            request_id=payload.request_id,
            command=payload.command,
            arguments=payload.arguments,
            context_generation=payload.context_generation,
            voice_profile=payload.voice_profile,
            attachment=payload.attachment,
            workzone_ref=payload.workzone_ref,
            originated_at=payload.originated_at,
            offset=payload.offset,
            history_generation=payload.history_generation,
            limit=payload.limit,
        )
        valid, validation_error = _validate_tui_proxy_payload(protocol_payload)
        if not valid:
            return JSONResponse(status_code=400, content={"ok": False, "error": validation_error})

        candidate_urls = _protocol_manager.resolve_forward_urls(target_instance, "/protocol/tui")
        if not candidate_urls:
            return JSONResponse(status_code=503, content={"ok": False, "error": "peer_route_unavailable"})
        last_error: Exception | None = None
        normalized_operation = str(payload.operation or "").strip().lower()
        for url in candidate_urls:
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda u=url: _post_json_with_optional_hmac(
                        u,
                        protocol_payload.model_dump(),
                        timeout=(
                            130
                            if normalized_operation == "speech"
                            else 110
                            if normalized_operation == "session_attachment_run"
                            else 75
                            if normalized_operation == "session_workzone_attachment_run"
                            else 40
                            if normalized_operation == "chat_attachment"
                            else 45
                            if normalized_operation == "session_command_invocation"
                            else 20
                        ),
                    ),
                )
                status = int(result.pop("__http_status", 200)) if isinstance(result, dict) else 502
                if not isinstance(result, dict):
                    raise ValueError("invalid peer response")
                if normalized_operation == "session_command_invocation":
                    result["canonical_operation_attempted"] = True
                    nested_result = result.get("result")
                    if isinstance(nested_result, dict):
                        nested_result["canonical_operation_attempted"] = True
                actual_instance = str(result.get("target_instance") or "").strip().upper()
                if status < 400 and actual_instance != target_instance:
                    logger.error(
                        "TUI proxy identity mismatch: expected=%s actual=%s url=%s",
                        target_instance,
                        actual_instance or "missing",
                        url,
                    )
                    return JSONResponse(status_code=502, content={"ok": False, "error": "target_identity_mismatch"})
                if status < 400:
                    logger.info(
                        "TUI proxy operation completed: target=%s operation=%s",
                        target_instance,
                        payload.operation,
                    )
                else:
                    logger.warning(
                        "TUI proxy peer rejected operation: target=%s operation=%s status=%s error=%s",
                        target_instance,
                        payload.operation,
                        status,
                        result.get("error"),
                    )
                return JSONResponse(status_code=status, content=result)
            except Exception as exc:
                last_error = exc
                logger.warning("TUI proxy route failed: target=%s url=%s error=%s", target_instance, url, exc)
                if str(payload.operation or "").strip().lower() in TUI_MUTATING_PROXY_OPERATIONS:
                    return JSONResponse(
                        status_code=502,
                        content={
                            "ok": False,
                            "code": "request_outcome_unknown",
                            "accepted": None,
                            "target_instance": target_instance,
                            "error": "Peer may have accepted the request; check its Session before retrying",
                        },
                    )
        return JSONResponse(
            status_code=502,
            content={"ok": False, "error": "peer_proxy_failed", "detail": str(last_error or "no route")},
        )

    @app.post("/protocol/tui")
    async def protocol_tui(request: Request, payload: ProtocolTuiRequest):
        """Serve one restricted Workbench operation to an authenticated peer."""
        body_bytes = await request.body()
        ok, auth_reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            logger.warning("Protocol TUI request rejected: from=%s reason=%s", payload.from_instance, auth_reason)
            return JSONResponse(status_code=401, content={"ok": False, "error": auth_reason})

        source_instance = str(
            authenticated_instance or payload.from_instance or ""
        ).strip().upper()
        valid, validation_error = _validate_tui_proxy_payload(payload)
        if not valid:
            return JSONResponse(status_code=400, content={"ok": False, "error": validation_error})

        status, result = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: _local_workbench_tui_request(payload),
        )
        local_instance = str(_instance_info.get("instance_id") or "").strip().upper()
        if payload.operation == "health" and status < 400:
            workbench_instance = str(result.get("instance_id") or "").strip().upper()
            if workbench_instance != local_instance:
                logger.error(
                    "Protocol TUI local identity mismatch: remote=%s workbench=%s",
                    local_instance,
                    workbench_instance or "missing",
                )
                return JSONResponse(
                    status_code=502,
                    content={"ok": False, "error": "local_identity_mismatch", "target_instance": local_instance},
                )
        response = {
            "ok": status < 400,
            "target_instance": local_instance,
            "result": result,
        }
        if status >= 400:
            response["error"] = str(result.get("error") or f"workbench_http_{status}")
        logger.info(
            "Protocol TUI operation served: from=%s operation=%s status=%s",
            source_instance,
            payload.operation,
            status,
        )
        return JSONResponse(status_code=status, content=response)

    async def _handle_protocol_handshake_like(request: Request, payload: ProtocolHandshakePayload, *, endpoint_name: str):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"status": "handshake_reject", "reason": "protocol unavailable"})
        body_bytes = await request.body()
        ok, reason, _auth_identity = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            logger.warning("Protocol %s rejected: reason=%s from=%s", endpoint_name, reason, payload.from_instance)
            return JSONResponse(status_code=401, content={"status": "handshake_reject", "reason": reason})
        # Pass the sender's IP so we can register them as a peer (reverse registration)
        client_ip = request.client.host if request.client else None
        data = payload.model_dump()
        data["_client_ip"] = client_ip
        result = _protocol_manager.handle_handshake(data)
        status = 200 if str(result.get("status")) == "handshake_accept" else 409
        return _shared_token_response(request, result, status_code=status)

    @app.post("/protocol/handshake")
    async def protocol_handshake(request: Request, payload: ProtocolHandshakePayload):
        return await _handle_protocol_handshake_like(request, payload, endpoint_name="handshake")

    @app.post("/protocol/announce")
    async def protocol_announce(request: Request, payload: ProtocolHandshakePayload):
        return await _handle_protocol_handshake_like(request, payload, endpoint_name="announce")

    @app.get("/protocol/agents")
    async def protocol_agents(request: Request):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "protocol manager unavailable"})
        authenticated = try_authenticate_request(request, allow_loopback=True)
        if not authenticated:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "auth_required",
                    "code": "auth_required",
                },
            )
        return {"ok": True, "agents": _protocol_manager.get_local_agents_snapshot()}

    @app.get("/protocol/directory")
    async def protocol_directory(request: Request):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "protocol manager unavailable"})
        authenticated = try_authenticate_request(request, allow_loopback=True)
        if not authenticated:
            return JSONResponse(status_code=401, content={"ok": False, "error": "auth_required", "code": "auth_required"})
        agents = _protocol_manager.get_local_agents_snapshot()
        agent_directory = _protocol_manager.get_local_agent_directory_state()
        directory_state = str((agent_directory or {}).get("directory_state") or "")
        # An empty list is only a truthful answer when the directory is actually
        # readable. When it is not, say so instead of pretending "no agents".
        if directory_state in {"config_unreadable", "config_missing"} and not agents:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "error": "directory_unavailable",
                    "error_code": "directory_unavailable",
                    "directory_state": directory_state,
                    "directory_error_code": str(
                        (agent_directory or {}).get("error_code") or ""
                    ),
                    "instance_id": _instance_info.get("instance_id"),
                    "retryable": True,
                    "agents": [],
                },
            )
        return {
            "ok": True,
            "instance_id": _instance_info.get("instance_id"),
            "agents": agents,
            "agent_directory": agent_directory,
            "degraded": bool((agent_directory or {}).get("error_code")),
            "trusted_view": True,
        }

    @app.post("/protocol/message")
    async def protocol_message(request: Request, payload: ProtocolMessagePayload):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "protocol manager unavailable"})
        return await _dispatch_protocol_message(request, payload)

    @app.post("/protocol/reply")
    async def protocol_reply(request: Request, payload: ProtocolMessagePayload):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "protocol manager unavailable"})
        data = payload.model_dump()
        data["message_type"] = "agent_reply"
        return await _dispatch_protocol_message(request, ProtocolMessagePayload(**data))

    async def _dispatch_protocol_message(request: Request, payload: ProtocolMessagePayload):
        body_bytes = await request.body()
        ok, reason, _auth_identity = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            logger.warning("Protocol message rejected: reason=%s from=%s", reason, payload.from_instance)
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "message_type": "error",
                    "body": {
                        "code": reason,
                        "message": "Protocol authentication failed",
                        "retryable": reason == "auth_required",
                        "from_instance": payload.from_instance,
                        "to_instance": payload.to_instance,
                        "to_agent": payload.to_agent,
                    },
                },
            )
        try:
            max_allowed_ttl = int((_protocol_manager.get_protocol_status() or {}).get("max_allowed_ttl") or 8)
        except Exception:
            max_allowed_ttl = 8
        validation = validate_protocol_envelope(
            payload.model_dump(),
            local_instance=str(_instance_info.get("instance_id") or ""),
            max_allowed_ttl=max_allowed_ttl,
        )
        if not validation.ok:
            return JSONResponse(status_code=validation.status_code, content=validation.error)
        validation.payload["_network_authenticated_instance"] = str(
            _auth_identity or ""
        ).strip().upper()
        validation.payload["_network_authentication"] = "shared_network_hmac"
        status, result = await _protocol_manager.handle_protocol_message(validation.payload)
        return JSONResponse(status_code=status, content=result)

    @app.post("/protocol/outbound")
    async def protocol_outbound(request: Request, payload: ProtocolOutboundRegisterPayload):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "protocol manager unavailable"})
        body_bytes = await request.body()
        client_id, auth_reason = authenticate_request_detailed(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
            allow_loopback=True,
        )
        if not client_id:
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "Protocol outbound registration authentication failed", "code": auth_reason},
            )
        result = register_outbound_correlation(
            payload.model_dump(),
            local_instance=str(_instance_info.get("instance_id") or ""),
        )
        if not result.get("ok"):
            return JSONResponse(status_code=400, content=result)
        return result

    @app.post("/protocol/ack")
    async def protocol_ack(request: Request, payload: ProtocolAckPayload):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "protocol manager unavailable"})
        body_bytes = await request.body()
        client_id, auth_reason = authenticate_request_detailed(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
            allow_loopback=True,
        )
        if not client_id:
            return JSONResponse(status_code=401, content={"ok": False, "error": "Protocol ack authentication failed", "code": auth_reason})
        result = record_protocol_ack(
            payload.model_dump(),
            local_instance=str(_instance_info.get("instance_id") or ""),
        )
        if not result.get("ok"):
            return JSONResponse(status_code=400, content=result)
        return result

    # ── Independent Exchange transport (local HChat only) ──

    def _require_local_exchange_caller(
        request: Request,
        *,
        body_bytes: bytes,
        from_instance: str | None = None,
    ) -> str:
        if not is_loopback_request(request):
            raise HTTPException(status_code=403, detail="Local caller required")
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=from_instance,
        )
        if not ok:
            detail = (
                "Shared token required"
                if reason == "auth_required"
                else "Invalid shared-token proof"
            )
            raise HTTPException(status_code=401, detail=detail)
        local_instance = str(
            _instance_info.get("instance_id") or ""
        ).strip().upper()
        if (
            from_instance
            and str(from_instance).strip().upper() != local_instance
        ):
            raise HTTPException(
                status_code=403,
                detail="Exchange sender instance must be local",
            )
        return str(authenticated_instance or "")

    @app.get("/exchange/connectivity/status")
    async def exchange_connectivity_status(request: Request):
        if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(status_code=403, detail="Local caller required")
        caller = _require_local_exchange_caller(request, body_bytes=b"")
        if caller.upper() != str(instance_info.get("instance_id") or "").upper():
            raise HTTPException(status_code=403, detail="Local instance proof required")
        # Reading the directory is also the natural moment to refresh each
        # peer's relay evidence. The refresh only schedules bounded probes and
        # returns immediately, so the directory answer stays fast.
        refresh_evidence = getattr(_exchange_transport, "refresh_relay_evidence", None)
        if callable(refresh_evidence):
            try:
                await refresh_evidence()
            except Exception:  # noqa: BLE001 - a directory read never fails on this
                logger.warning("Exchange relay evidence refresh failed", exc_info=True)
        coordinator = getattr(_exchange_transport, "connectivity", None)
        return _shared_token_response(request, coordinator.status() if coordinator else {
            "schema_version": 1, "available": False, "peers": [],
        })

    @app.post("/exchange/relay/forward")
    async def exchange_relay_forward(request: Request):
        # Equal to the status route: only the loopback caller, never a local
        # LAN interface that happens to resolve as a "local alias".
        if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(status_code=403, detail="Local caller required")
        try:
            body_bytes = await _bounded_request_body(
                request, limit=EXCHANGE_RELAY_ENVELOPE_MAX_BYTES
            )
        except ValueError:
            return JSONResponse(status_code=413, content={
                "ok": False, "code": "relay_envelope_too_large",
            })
        caller = _require_local_exchange_caller(request, body_bytes=body_bytes)
        if caller.upper() != str(_instance_info.get("instance_id") or "").upper():
            raise HTTPException(status_code=403, detail="Local instance proof required")
        if _exchange_transport is None:
            return JSONResponse(status_code=503, content={
                "ok": False, "code": "EXCHANGE_DISABLED",
            })
        try:
            envelope = decode_forward_envelope(body_bytes)
        except RelayForwardError as exc:
            return JSONResponse(status_code=exc.status, content={
                "ok": False, "code": exc.code,
            })
        if envelope["target_instance"].upper() == str(
            _instance_info.get("instance_id") or ""
        ).strip().upper():
            return JSONResponse(status_code=400, content={
                "ok": False, "code": "relay_target_invalid",
            })
        request_id = f"relay_{uuid.uuid4().hex}"
        request_bytes = encode_relay_request(
            request_id=request_id,
            method=envelope["method"],
            path=envelope["path"],
            headers=envelope["headers"],
            body=envelope["body"],
        )
        try:
            response_payload = await _exchange_transport.relay_forward(
                target_instance=envelope["target_instance"],
                request_bytes=request_bytes,
                timeout=_workbench_gateway_timeout(),
            )
        except Exception as exc:  # noqa: BLE001 - mapped to a stable status/code
            code = str(getattr(exc, "code", "") or "RELAY_FORWARD_FAILED")
            status = {
                "RELAY_NOT_SUPPORTED": 501,
                "RELAY_TARGET_UNKNOWN": 403,
                "RELAY_TIMEOUT": 504,
                "EXCHANGE_UNAVAILABLE": 503,
                "EXCHANGE_DISABLED": 503,
            }.get(code, 502)
            return JSONResponse(status_code=status, content={"ok": False, "code": code})
        try:
            result = decode_relay_response(response_payload)
        except RelayForwardError as exc:
            return JSONResponse(status_code=exc.status, content={
                "ok": False, "code": exc.code,
            })
        # Correlation first: an answer that belongs to a different request is
        # invalid whatever it says, including its error branch.
        if result.get("request_id") != request_id:
            return JSONResponse(status_code=502, content={
                "ok": False, "code": "relay_response_invalid",
            })
        if result.get("error"):
            code = str(result["error"])
            status = 403 if code in {
                "relay_path_not_allowed",
                "relay_peer_not_allowed",
                "relay_method_not_allowed",
            } else 502
            return JSONResponse(status_code=status, content={"ok": False, "code": code})
        return _shared_token_response(request, {
            "v": 1,
            "status": result["status"],
            "headers": result["headers"],
            "body_b64": base64.b64encode(result["body"]).decode("ascii"),
        })

    @app.get("/exchange/status")
    async def exchange_status(request: Request):
        _require_local_exchange_caller(request, body_bytes=b"")
        if _exchange_transport is None:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "state": "disabled",
                    "error": "Exchange transport unavailable",
                },
            )
        return _exchange_transport.status()

    @app.post("/exchange/message")
    async def exchange_message(
        request: Request,
        payload: ExchangeMessagePayload,
    ):
        body_bytes = await request.body()
        _require_local_exchange_caller(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if _exchange_transport is None:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "state": "disabled",
                    "code": "EXCHANGE_DISABLED",
                },
            )
        if payload.idempotency_key != f"hchat:{payload.message_id}":
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "state": "rejected",
                    "code": "INVALID_MESSAGE",
                },
            )
        if payload.message_type not in {
            "agent_message",
            "agent_reply",
            "delivery_status",
        }:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "Unsupported HChat message_type",
                    "error_code": "invalid_message",
                },
            )
        if payload.authorization_resources or payload.private_authorization_proofs:
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "state": "rejected",
                    "code": "UNSUPPORTED_CAPABILITY",
                },
            )
        try:
            result = await _exchange_transport.send_message(
                from_agent=payload.from_agent,
                to_address=payload.to_address,
                text=payload.text,
                message_id=payload.message_id,
                originated_at=payload.originated_at,
                idempotency_key=payload.idempotency_key,
                conversation_id=payload.conversation_id,
                message_type=payload.message_type,
                in_reply_to=payload.in_reply_to,
                expires_in_seconds=payload.expires_in_seconds,
                authorization_resources=payload.authorization_resources,
                private_authorization_proofs=payload.private_authorization_proofs,
            )
            state = str(result.get("state") or "")
            retryable = bool(result.get("retryable"))
            status = (
                200
                if result.get("ok")
                else (
                    503
                    if retryable or state in {"delivery_unknown", "unknown"}
                    else 409
                )
            )
            return JSONResponse(
                status_code=status,
                content=result,
            )
        except Exception as exc:
            code = str(getattr(exc, "code", "INVALID_MESSAGE"))[:64]
            retryable = bool(getattr(exc, "retryable", False))
            status = (
                503
                if retryable or code in {"EXCHANGE_UNAVAILABLE", "EXCHANGE_DISABLED"}
                else (409 if code == "UNSUPPORTED_CAPABILITY" else 400)
            )
            return JSONResponse(
                status_code=status,
                content={
                    "ok": False,
                    "state": "rejected",
                    "code": code,
                    "retryable": retryable,
                },
            )

    @app.post("/attachments/upload")
    async def attachment_upload(request: Request, payload: AttachmentUploadPayload):
        if _attachment_store is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "attachment store unavailable"})
        body_bytes = await request.body()
        client_id, auth_reason = authenticate_request_detailed(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
            allow_lan=True,
        )
        if not client_id:
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "Attachment upload authentication failed", "code": auth_reason},
            )
        try:
            staged = _attachment_store.upload_pending(
                message_id=payload.message_id,
                from_instance=payload.from_instance,
                attachment_id=payload.attachment_id,
                filename=payload.filename,
                mime_type=payload.mime_type,
                content_b64=payload.content_b64,
                sha256=payload.sha256,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        logger.info(
            "Attachment staged by %s: message_id=%s attachment_id=%s",
            client_id,
            payload.message_id,
            payload.attachment_id,
        )
        return {"ok": True, "attachment": staged}

    @app.post("/attachments/v2/begin")
    async def attachment_stream_begin(
        request: Request, payload: AttachmentStreamBeginPayload
    ):
        if _attachment_store is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "attachment store unavailable"},
            )
        body_bytes = await request.body()
        ok, reason, _authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Attachment stream authentication failed",
                    "code": reason,
                },
            )
        try:
            staged = await asyncio.to_thread(
                _attachment_store.begin_stream_upload,
                message_id=payload.message_id,
                from_instance=payload.from_instance,
                attachment_id=payload.attachment_id,
                filename=payload.filename,
                mime_type=payload.mime_type,
                size_bytes=payload.size_bytes,
                sha256=payload.sha256,
            )
        except (OSError, ValueError) as exc:
            return JSONResponse(
                status_code=400, content={"ok": False, "error": str(exc)}
            )
        logger.info(
            "Attachment stream opened: message_id=%s attachment_id=%s bytes=%d",
            payload.message_id,
            payload.attachment_id,
            payload.size_bytes,
        )
        return {"ok": True, "attachment": staged}

    @app.put("/attachments/v2/chunk/{pending_upload_id}")
    async def attachment_stream_chunk(
        pending_upload_id: str,
        request: Request,
    ):
        if _attachment_store is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "attachment store unavailable"},
            )
        try:
            body_bytes = await _bounded_request_body(
                request, limit=STREAM_ATTACHMENT_CHUNK_BYTES
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=413, content={"ok": False, "error": str(exc)}
            )
        from_instance = str(request.headers.get(HEADER_FROM_INSTANCE) or "").strip()
        ok, reason, _authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=from_instance,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Attachment chunk authentication failed",
                    "code": reason,
                },
            )
        try:
            offset = int(str(request.query_params.get("offset") or ""))
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "chunk offset is required"},
            )
        try:
            staged = await asyncio.to_thread(
                _attachment_store.append_stream_chunk,
                pending_upload_id=pending_upload_id,
                from_instance=from_instance,
                offset=offset,
                payload=body_bytes,
            )
        except (OSError, ValueError) as exc:
            return JSONResponse(
                status_code=400, content={"ok": False, "error": str(exc)}
            )
        return {
            "ok": True,
            "pending_upload_id": pending_upload_id,
            "received_bytes": staged.get("received_bytes"),
        }

    @app.post("/attachments/v2/finish")
    async def attachment_stream_finish(
        request: Request, payload: AttachmentStreamFinishPayload
    ):
        if _attachment_store is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "attachment store unavailable"},
            )
        body_bytes = await request.body()
        ok, reason, _authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Attachment finish authentication failed",
                    "code": reason,
                },
            )
        try:
            staged = await asyncio.to_thread(
                _attachment_store.finish_stream_upload,
                message_id=payload.message_id,
                from_instance=payload.from_instance,
                pending_upload_id=payload.pending_upload_id,
            )
        except (OSError, ValueError) as exc:
            return JSONResponse(
                status_code=400, content={"ok": False, "error": str(exc)}
            )
        return {"ok": True, "attachment": staged}

    @app.post("/attachments/upload/cancel")
    async def attachment_upload_cancel(request: Request, payload: AttachmentCancelPayload):
        if _attachment_store is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "attachment store unavailable"})
        body_bytes = await request.body()
        client_id, auth_reason = authenticate_request_detailed(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
            allow_lan=True,
        )
        if not client_id:
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "Attachment cancel authentication failed", "code": auth_reason},
            )
        try:
            removed = _attachment_store.cancel_pending_uploads(
                message_id=payload.message_id,
                from_instance=payload.from_instance,
                pending_upload_ids=list(payload.pending_upload_ids or []),
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        logger.info(
            "Attachment pending uploads canceled by %s: message_id=%s removed=%d reason=%s",
            client_id,
            payload.message_id,
            removed,
            str(payload.reason or "").strip() or "unspecified",
        )
        return {"ok": True, "removed": removed}

    @app.post("/protocol/message-with-attachments")
    async def protocol_message_with_attachments(request: Request, payload: ProtocolMessageWithAttachmentsPayload):
        if _protocol_manager is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "protocol manager unavailable"})
        if _attachment_store is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "attachment store unavailable"})
        body_bytes = await request.body()
        ok, reason, _auth_identity = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            logger.warning(
                "Protocol attachment message rejected: reason=%s from=%s",
                reason,
                payload.from_instance,
            )
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "Protocol authentication failed", "code": reason},
            )
        try:
            normalized_attachments = await asyncio.to_thread(
                _attachment_store.commit_message,
                message_id=payload.message_id,
                from_instance=payload.from_instance,
                attachments=[item.model_dump() for item in payload.attachments],
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

        async def rollback_committed_attachments() -> None:
            await asyncio.to_thread(
                _attachment_store.rollback_message, payload.message_id
            )

        local_instance = str(_instance_info.get("instance_id") or "").strip().upper()
        if str(payload.to_instance or "").strip().upper() != local_instance:
            candidate_urls = _protocol_manager.resolve_forward_urls(
                str(payload.to_instance or "").strip().upper(),
                "/protocol/message-with-attachments",
            )
            if not candidate_urls:
                await rollback_committed_attachments()
                return JSONResponse(
                    status_code=404,
                    content={"ok": False, "error": f"Target instance '{payload.to_instance}' not in peer registry"},
                )
            try:
                forward_payload = payload.model_dump()
                forward_payload["body"] = _merge_attachment_text(
                    payload.body,
                    normalized_attachments,
                    message_id=payload.message_id,
                )
                forward_payload["attachments"] = normalized_attachments
            except Exception as exc:
                await rollback_committed_attachments()
                return JSONResponse(
                    status_code=400,
                    content={"ok": False, "error": f"Invalid attachment message: {exc}"},
                )
            last_exc = None
            for url in candidate_urls:
                try:
                    result = await asyncio.get_running_loop().run_in_executor(
                        None,
                        lambda u=url: _post_json_with_optional_hmac(u, forward_payload, timeout=15),
                    )
                    if _protocol_manager._response_is_error(result):
                        raise RuntimeError(result)
                    return JSONResponse(status_code=202, content=result)
                except Exception as exc:
                    last_exc = exc
                    logger.warning("Attachment forward via %s failed: %s", url, exc)
            await rollback_committed_attachments()
            return JSONResponse(
                status_code=502,
                content={"ok": False, "error": f"Failed to forward attachment message: {last_exc}"},
            )

        try:
            local_payload = ProtocolMessagePayload(
                message_id=payload.message_id,
                idempotency_key=payload.idempotency_key,
                conversation_id=payload.conversation_id,
                in_reply_to=payload.in_reply_to,
                from_instance=payload.from_instance,
                from_agent=payload.from_agent,
                to_instance=payload.to_instance,
                to_agent=payload.to_agent,
                body=_merge_attachment_text(
                    payload.body,
                    normalized_attachments,
                    message_id=payload.message_id,
                ),
                hop_count=payload.hop_count,
                ttl=payload.ttl,
                route_trace=payload.route_trace,
                message_type=payload.message_type,
                originated_at=payload.originated_at,
                created_at=payload.created_at,
                private_authorization_proofs=payload.private_authorization_proofs,
                authorization_resources=payload.authorization_resources,
            )
            local_data = local_payload.model_dump()
            # Preserve the sender-authored body for the private proof binding.  The
            # local prompt adds an attachment summary after transport validation;
            # that presentation-only expansion must not invalidate the proof.
            local_data["_private_authorization_content_text"] = str(
                (payload.body or {}).get("text") or ""
            )
            local_data["_network_authenticated_instance"] = str(
                _auth_identity or ""
            ).strip().upper()
            local_data["_network_authentication"] = "shared_network_hmac"
            local_data["_local_attachment_manifest_verified"] = True
        except Exception as exc:
            await rollback_committed_attachments()
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": f"Invalid attachment message: {exc}"},
            )
        try:
            status, result = await _protocol_manager.handle_protocol_message(local_data)
        except Exception as exc:
            await rollback_committed_attachments()
            logger.exception(
                "Attachment message delivery failed after commit: message_id=%s",
                payload.message_id,
            )
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": f"Local message delivery failed: {exc}"},
            )
        if status >= 400 or not isinstance(result, dict) or not result.get("ok"):
            await rollback_committed_attachments()
        if isinstance(result, dict):
            result = dict(result)
            if status < 400 and result.get("ok"):
                result["attachments"] = normalized_attachments
        return JSONResponse(status_code=status, content=result)

    @app.get("/attachments/message/{message_id}")
    async def attachment_message_manifest(request: Request, message_id: str):
        if _attachment_store is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "attachment store unavailable"})
        client_id, auth_reason = authenticate_request_detailed(request, body_bytes=b"", allow_lan=True)
        if not client_id:
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "Attachment manifest authentication failed", "code": auth_reason},
            )
        manifest = _attachment_store.get_message_manifest(message_id)
        if manifest is None:
            return JSONResponse(status_code=404, content={"ok": False, "error": "attachment message not found"})
        return {"ok": True, "manifest": manifest}

    # ── HChat relay ─────────────────────────────────────────

    @app.post("/hchat")
    async def receive_hchat(payload: HchatPayload, client_id: str = Depends(verify_token)):
        """
        Receive an hchat message from a remote HASHI instance and
        relay it into the local Workbench API.
        """
        audit = get_audit_logger()
        audit.log_hchat_received(
            from_instance=payload.from_instance,
            to_agent=payload.to_agent,
            text_snippet=payload.text,
        )

        if payload.idempotency_key != f"hchat:{payload.message_id}":
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "HChat idempotency_key does not match message_id",
                    "error_code": "invalid_message",
                },
            )

        local_instance_id = str(_instance_info.get("instance_id", "")).upper()
        requested_instance = (payload.to_instance or "").strip().upper()

        if requested_instance and requested_instance != local_instance_id:
            try:
                from tools.hchat_send import parse_hchat_message, send_hchat

                parsed = parse_hchat_message(
                    payload.text,
                    default_instance=payload.from_instance,
                )
                if payload.message_type == "delivery_status":
                    relay_from_agent = str(payload.from_agent or "").strip().casefold()
                    relay_source_instance = str(payload.from_instance or "").strip().upper()
                    relay_text = payload.text
                    if not relay_from_agent or not relay_source_instance:
                        return JSONResponse(
                            status_code=400,
                            content={
                                "ok": False,
                                "error": "Delivery status relay identity is required",
                            },
                        )
                else:
                    if not parsed:
                        return JSONResponse(
                            status_code=400,
                            content={
                                "ok": False,
                                "error": "Invalid exchange hchat format",
                            },
                        )
                    relay_from_agent = parsed["agent"]
                    relay_source_instance = (
                        parsed["instance_id"] or payload.from_instance
                    )
                    relay_text = parsed["body"]

                ok = send_hchat(
                    payload.to_agent,
                    relay_from_agent,
                    relay_text,
                    target_instance=requested_instance,
                    source_instance=relay_source_instance,
                    reply_route_override=payload.reply_route,
                    message_id=payload.message_id,
                    conversation_id=payload.conversation_id,
                    message_type=payload.message_type,
                    in_reply_to=payload.in_reply_to,
                    originated_at=payload.originated_at,
                    idempotency_key=payload.idempotency_key,
                )
                if ok:
                    logger.info(
                        "HChat exchange relayed: %s/%s → %s@%s via %s",
                        relay_source_instance,
                        relay_from_agent,
                        payload.to_agent,
                        requested_instance,
                        local_instance_id,
                    )
                    return {"ok": True, "relayed": True, "exchange": True}
                return JSONResponse(
                    status_code=502,
                    content={"ok": False, "error": "Exchange forwarding failed"},
                )
            except Exception as e:
                logger.exception("HChat exchange failed")
                return JSONResponse(
                    status_code=500,
                    content={"ok": False, "error": "Exchange forwarding error", "detail": str(e)},
                )

        moved = (
            moved_agent_destination(Path(_hashi_root), payload.to_agent)
            if _hashi_root
            else None
        )
        if moved:
            return JSONResponse(
                status_code=410,
                content={
                    "ok": False,
                    "error": (
                        f"agent '{payload.to_agent}' moved to {moved['address']}; "
                        "refresh the Agent directory"
                    ),
                    "error_code": "agent_moved",
                    "moved_to": moved["address"],
                },
            )

        # Format for workbench injection
        from tools.hchat_send import parse_hchat_message

        parsed_hchat = parse_hchat_message(
            payload.text, default_instance=payload.from_instance
        )
        claimed_agent = str(
            payload.from_agent
            or (parsed_hchat or {}).get("agent")
            or payload.from_instance.lower()
        ).strip().casefold()
        if payload.source_hchat_format:
            message_text = payload.text  # already formatted
        else:
            message_text = f"[hchat from {payload.from_instance.lower()}] {payload.text}"

        # POST to local Workbench API
        workbench_url = local_http_url(_workbench_port, "/api/chat")
        wb_payload = {
            "agent": payload.to_agent.lower(),
            "text": message_text,
            "source": "hchat",
            "message_id": payload.message_id,
            "originated_at": payload.originated_at,
            "idempotency_key": payload.idempotency_key,
            "conversation_id": payload.conversation_id,
            "message_type": payload.message_type,
            "in_reply_to": payload.in_reply_to,
            "hchat_context": {
                "from_agent": claimed_agent,
                "from_instance": payload.from_instance,
                "to_agent": payload.to_agent,
                "to_instance": local_instance_id,
                "authenticated_peer": str(client_id or ""),
                "network_authentication": "pairing_bearer",
                "sender_assurance": "authenticated_client_declared",
                "relay_chain": [],
                "message_id": payload.message_id,
                "originated_at": payload.originated_at,
                "message_type": payload.message_type,
                "conversation_id": payload.conversation_id,
                "in_reply_to": payload.in_reply_to,
            },
        }
        if payload.private_authorization_proofs:
            from orchestrator.private_authorization import (
                authorization_content_sha256,
            )

            wb_payload["private_authorization_proofs"] = list(
                payload.private_authorization_proofs
            )
            wb_payload["private_authorization_binding"] = {
                "message_id": str(payload.authorization_message_id or ""),
                "from_instance": payload.from_instance,
                "from_agent": claimed_agent,
                "to_instance": local_instance_id,
                "to_agent": payload.to_agent,
                "content_sha256": authorization_content_sha256(message_text),
                "resources": list(payload.authorization_resources),
            }
        from orchestrator.message_context import seal_connector_evidence

        connector_evidence = seal_connector_evidence(
            Path(_hashi_root) if _hashi_root else Path.cwd(),
            claims={
                "_message_source_reserved": "hchat",
                "_hchat_context": wb_payload["hchat_context"],
            },
            prompt=message_text,
        )
        if connector_evidence is not None:
            wb_payload["request_metadata"] = {
                "_connector_evidence": connector_evidence
            }
        if payload.reply_route:
            wb_payload["reply_route"] = payload.reply_route
        post_data = json.dumps(wb_payload).encode("utf-8")

        req = urllib_request.Request(
            workbench_url,
            data=post_data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib_request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if result.get("ok"):
                    logger.info("HChat relayed: %s → %s", payload.from_instance, payload.to_agent)
                    return JSONResponse(
                        status_code=int(getattr(resp, "status", 200)),
                        content={**result, "relayed": True},
                    )
                else:
                    logger.warning("Workbench rejected hchat: %s", result)
                    return JSONResponse(
                        status_code=502,
                        content={"ok": False, "error": "Workbench rejected message", "detail": result},
                    )
        except URLError as e:
            logger.error("Workbench unreachable: %s", e)
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "Local workbench unreachable", "detail": str(e)},
            )

    # ── Terminal exec ────────────────────────────────────────

    @app.post("/terminal/exec")
    async def terminal_exec(request: Request, payload: TerminalExecPayload):
        """Execute a shell command on this machine."""
        body_bytes = await request.body()
        client_id, auth_reason = authenticate_request_detailed(
            request,
            body_bytes=body_bytes,
            allow_lan=True,
        )
        if not client_id:
            detail = "Not authenticated" if auth_reason == "auth_required" else "Invalid or expired token"
            raise HTTPException(status_code=401, detail=detail)

        if not _terminal_executor:
            raise HTTPException(status_code=503, detail="Terminal executor not available")

        audit = get_audit_logger()
        allowed, auth_level = _terminal_executor.is_allowed(payload.command)
        audit.log_terminal_exec(client_id, payload.command, allowed)

        result = await _terminal_executor.execute(payload.command, cwd=payload.cwd)
        return result.to_dict()

    # ── HASHI process rescue control ─────────────────────────

    @app.get("/control/hashi/status")
    async def hashi_control_status(request: Request):
        """Report whether the local HASHI core appears reachable."""
        _authenticate_rescue_control(request)
        return _hashi_control_status()

    @app.get("/control/hashi/logs")
    async def hashi_control_logs(
        request: Request,
        name: str = "start",
        tail: int = 120,
    ):
        """Return a bounded tail of fixed HASHI Remote rescue logs."""
        _authenticate_rescue_control(request)
        try:
            return _read_rescue_log(name, tail=tail)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

    @app.get("/control/hashi/qualification")
    async def hashi_control_qualification(request: Request):
        """Inspect the fixed restart destination without stopping or starting Core."""
        _authenticate_rescue_control(request)
        root = str(_control_code_root or _control_hashi_root or "")
        try:
            qualified = await asyncio.to_thread(_qualified_restart_runtime)
        except Exception as exc:
            return JSONResponse(status_code=503, content={
                "ok": False, "phase": "runtime_qualification", "code_root": root,
                "error": str(exc),
            })
        return {"ok": True, "code_root": root, "runtime": qualified}

    @app.post("/control/hashi/start")
    async def hashi_control_start(request: Request, payload: HashiStartPayload):
        """
        Start the local HASHI core through a fixed launcher command.

        Authentication and a fixed instance-bound launcher authorize this
        operation. Generic terminal command levels do not gate lifecycle APIs.
        """
        body_bytes = await request.body()
        client_id = _authenticate_rescue_control(request, body_bytes=body_bytes)

        reason_meta = _sanitize_rescue_reason(payload.reason)
        current = _hashi_control_status()
        if current["hashi_running"] or current["pid_alive"]:
            _append_rescue_audit(
                requester=client_id,
                reason=reason_meta["reason"],
                reason_truncated=reason_meta["truncated"],
                reason_original_length=reason_meta["original_length"],
                outcome="already_running",
                pid=current.get("pid"),
                status=current,
            )
            return {
                "ok": True,
                "started": False,
                "already_running": True,
                "reason": reason_meta["reason"],
                "reason_truncated": reason_meta["truncated"],
                "status": current,
            }

        try:
            record_hashi_liveness(hashi_state="starting", health=None)
            started = _start_hashi_process()
        except Exception as exc:
            record_hashi_liveness(hashi_state=_derive_hashi_state(None), health=None)
            logger.exception("HASHI rescue start failed")
            _append_rescue_audit(
                requester=client_id,
                reason=reason_meta["reason"],
                reason_truncated=reason_meta["truncated"],
                reason_original_length=reason_meta["original_length"],
                outcome="failed",
                status=current,
                error=str(exc),
            )
            return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})

        deadline = time.monotonic() + 8.0
        status = _hashi_control_status()
        while not status["hashi_running"] and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            status = _hashi_control_status()

        logger.info("HASHI rescue start requested by %s reason=%s pid=%s", client_id, reason_meta["reason"], started["pid"])
        _append_rescue_audit(
            requester=client_id,
            reason=reason_meta["reason"],
            reason_truncated=reason_meta["truncated"],
            reason_original_length=reason_meta["original_length"],
            outcome="started",
            command=started["command"],
            pid=started["pid"],
            log_path=started["log_path"],
            status=status,
        )
        return {
            "ok": True,
            "started": True,
            "pid": started["pid"],
            "command": started["command"],
            "log_path": started["log_path"],
            "launcher_kind": started.get("launcher_kind"),
            "platform": started.get("platform"),
            "reason": reason_meta["reason"],
            "reason_truncated": reason_meta["truncated"],
            "status": status,
        }

    @app.post("/control/hashi/restart")
    async def hashi_control_restart(request: Request, payload: HashiRestartPayload):
        """Recover a stuck HASHI core through the independent Remote service."""

        from remote.restart_timing import start_restart_timing
        request_timing = start_restart_timing("admission_and_status_before")
        body_bytes = await request.body()
        client_id = _authenticate_rescue_control(request, body_bytes=body_bytes)
        if payload.notify_origin is not None:
            from orchestrator.reboot_receipts import clean_origin

            origin = payload.notify_origin
            source = str(origin.get("instance_id") or "").strip().upper()
            # Admission already verified and consumed this HMAC nonce. Never
            # verify it again (which would reject a valid request as replay).
            if not request.headers.get(HEADER_AUTH_SCHEME) or client_id.upper() != source:
                raise HTTPException(status_code=403, detail="Restart notification origin requires matching HMAC identity")
            try:
                clean_origin(origin)
                if (not origin.get("session_id") or not source or len(json.dumps(origin)) > 8192
                        or not isinstance(origin.get("notice_id"), str) or not 1 <= len(origin["notice_id"]) <= 200
                        or origin.get("agent_id") != payload.requester_agent):
                    raise ValueError("invalid restart notification identity")
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if payload.detached and payload.notify_origin is None:
            raise HTTPException(status_code=400, detail="Detached restart requires a bound origin")
        def already_active():
            current = getattr(app.state, "current_restart", None)
            return bool(current and not current[0].done() and not current[1]().get("completed_at"))
        if already_active():
            raise HTTPException(status_code=409, detail="Restart already in progress")
        before = await asyncio.to_thread(_hashi_control_status)
        if already_active():
            raise HTTPException(status_code=409, detail="Restart already in progress")
        reason_meta = _sanitize_rescue_reason(payload.reason)
        restart_id = _new_restart_id()
        target_instance = str(payload.target_instance or "").strip().upper()
        controlled_instance = _controlled_instance_id(before)
        old_pid = _status_kernel_pid(before)
        record = _write_restart_record(
            {
                "schema_version": 1,
                "lifecycle_timing": request_timing,
                "ok": False,
                "restart_id": restart_id,
                "state": "accepted",
                "phase": "target_validation",
                "target_instance": target_instance,
                "controlled_instance": controlled_instance,
                "requester": client_id,
                "requester_agent": str(payload.requester_agent or "").strip()
                or None,
                "request_source": str(payload.request_source or "").strip()
                or None,
                "notify_origin": payload.notify_origin,
                "notify_locale": payload.notify_locale,
                "notify_agent": payload.notify_agent,
                "reason": reason_meta["reason"],
                "reason_truncated": reason_meta["truncated"],
                "started_at": _utc_timestamp(),
                "status_before": before,
                "expected": {
                    "instance_id": controlled_instance,
                    "runtime_version": _runtime_version(before) or None,
                    "generation_id": _function_generation_id(before) or None,
                },
                "evidence": None,
                "error": None,
            }
        )
        if not target_instance or target_instance != controlled_instance:
            record.update(
                {
                    "state": "rejected",
                    "phase": "target_validation",
                    "completed_at": _utc_timestamp(),
                    "error": "restart_target_mismatch",
                }
            )
            record = _write_restart_record(record)
            _append_rescue_audit(
                requester=client_id,
                reason=reason_meta["reason"],
                reason_truncated=reason_meta["truncated"],
                reason_original_length=reason_meta["original_length"],
                outcome="rejected",
                status=before,
                error="restart_target_mismatch",
                operation="restart",
                restart_id=restart_id,
                target_instance=target_instance,
                requester_agent=record["requester_agent"],
                request_source=record["request_source"],
                old_pid=old_pid,
                failure_stage="target_validation",
            )
            if payload.notify_origin:
                record = await asyncio.to_thread(_retry_restart_notification, record)
            return JSONResponse(status_code=409, content=record)
        async def deliver_terminal_notice():
            nonlocal record
            if payload.notify_origin:
                record = await asyncio.to_thread(_retry_restart_notification, record)
            elif payload.notify_agent:
                record["notification"] = await asyncio.to_thread(
                    _notify_restart_result,
                    agent=payload.notify_agent,
                    record=record,
                )
                record = _write_restart_record(record)

        terminal_persisted = False
        async def execute():
            global _restart_launch_request
            nonlocal record, terminal_persisted
            transaction_deadline = (
                time.monotonic() + COLD_RESTART_TRANSACTION_TIMEOUT_SECONDS
            )
            launch_operation_id = uuid.uuid4().hex
            phase = "task_definition_precheck"
            record["phase"] = phase
            record["launch_operation_id"] = launch_operation_id
            record = _write_restart_record(record)
            try:
                restart_target = await asyncio.to_thread(_precheck_hashi_restart)
                restart_python = (
                    restart_target.get("python_executable")
                    if restart_target is not None
                    else None
                )
                phase = "runtime_qualification"
                record["phase"] = phase
                record = _write_restart_record(record)
                # Freeze the installer-qualified destination before any destructive
                # action. A cold restart can adopt an approved new Core generation;
                # comparing it to the still-running old generation is incorrect.
                if restart_python is None:
                    qualified = await asyncio.to_thread(_qualified_restart_runtime)
                else:
                    qualified = await asyncio.to_thread(
                        _qualified_restart_runtime,
                        expected_functions_python=restart_python,
                    )
                if qualified is not None:
                    record["expected"]["runtime_version"] = {
                        key: qualified[key] for key in _RUNTIME_VERSION_FIELDS
                    }
                    record["expected"]["runtime_source"] = "installer-qualified-target"
                record["phase"] = "launch"
                record = _write_restart_record(record)
                phase = "launch"
                remaining = transaction_deadline - time.monotonic()
                if remaining <= 0:
                    raise RestartLaunchError(
                        "launcher_rejected",
                        "restart_deadline_expired",
                        "Cold-restart deadline expired before process launch",
                    )
                _restart_launch_request = {
                    "old_pid": old_pid,
                    "operation_id": launch_operation_id,
                    "transaction_deadline": transaction_deadline,
                    "python_executable": restart_python or sys.executable,
                    "runtime_data_root": (
                        restart_target.get("runtime_data_root")
                        if restart_target is not None
                        else ""
                    ),
                }
                try:
                    record_hashi_liveness(hashi_state="starting", health=None)
                    started = await asyncio.to_thread(_restart_hashi_process)
                finally:
                    _restart_launch_request = None
            except Exception as exc:
                logger.exception("HASHI rescue restart failed")
                failure_stage = str(getattr(exc, "stage", phase))
                record.update(
                    {
                        "state": "failed",
                        "phase": failure_stage,
                        "completed_at": _utc_timestamp(),
                        "error": str(exc),
                        "exception_type": type(exc).__name__,
                        "reason_code": str(
                            getattr(exc, "reason_code", "restart_operation_failed")
                        ),
                    }
                )
                record = _write_restart_record(record)
                terminal_persisted = True
                _append_rescue_audit(
                    requester=client_id,
                    reason=reason_meta["reason"],
                    reason_truncated=reason_meta["truncated"],
                    reason_original_length=reason_meta["original_length"],
                    outcome="failed",
                    status=before,
                    error=str(exc),
                    operation="restart",
                    restart_id=restart_id,
                    target_instance=target_instance,
                    requester_agent=record["requester_agent"],
                    request_source=record["request_source"],
                    old_pid=old_pid,
                    failure_stage=failure_stage,
                )
                await deliver_terminal_notice()
                return JSONResponse(
                    status_code=500,
                    content=record,
                )
            record.update(
                {
                    "state": "verifying",
                    "phase": "terminal_verification",
                    "launcher": {
                        "pid": started["pid"],
                        "command": started["command"],
                        "log_path": started["log_path"],
                        "launcher_kind": started.get("launcher_kind"),
                        "platform": started.get("platform"),
                        "controller_pid": started.get("controller_pid"),
                        "controller_exit_code": started.get("controller_exit_code"),
                        "acceptance_receipt": started.get("acceptance_receipt"),
                    },
                }
            )
            record = _write_restart_record(record)
            status = await asyncio.to_thread(_hashi_control_status)
            evidence = _restart_evidence(
                status,
                old_pid=old_pid,
                target_instance=target_instance,
                expected_runtime=record["expected"]["runtime_version"] or {},
                expected_generation=record["expected"]["generation_id"] or "",
                previous_runtime=_runtime_version(before),
                qualified_target=record["expected"].get("runtime_source") == "installer-qualified-target",
            )
            # This phase cap is always nested inside the one transaction
            # deadline, so qualification, launch, and readiness waits cannot
            # accumulate. Tests and explicitly shorter operational policies may
            # reduce the readiness slice without invalidating launch itself.
            verification_deadline = min(
                transaction_deadline,
                time.monotonic() + max(0.0, RESTART_VERIFICATION_TIMEOUT_SECONDS),
            )
            while (
                not _restart_evidence_complete(evidence)
                and time.monotonic() < verification_deadline
            ):
                await asyncio.sleep(0.5)
                status = await asyncio.to_thread(_hashi_control_status)
                evidence = _restart_evidence(
                    status,
                    old_pid=old_pid,
                    target_instance=target_instance,
                    expected_runtime=record["expected"]["runtime_version"] or {},
                    expected_generation=record["expected"]["generation_id"] or "",
                    previous_runtime=_runtime_version(before),
                    qualified_target=record["expected"].get("runtime_source") == "installer-qualified-target",
                )
            completed = _restart_evidence_complete(evidence)
            record.update(
                {
                    "ok": completed,
                    "state": "completed" if completed else "failed",
                    "phase": "completed" if completed else "terminal_verification",
                    "completed_at": _utc_timestamp(),
                    "status": status,
                    "evidence": evidence,
                    "error": None
                    if completed
                    else "restart_terminal_verification_failed",
                }
            )
            degraded = _restart_degraded_summary(record) if completed else None
            if degraded is not None:
                # The restart itself is finished; this is what is not serving.
                record["degraded"] = degraded
            record = _write_restart_record(record)
            terminal_persisted = True
            _append_rescue_audit(
                requester=client_id,
                reason=reason_meta["reason"],
                reason_truncated=reason_meta["truncated"],
                reason_original_length=reason_meta["original_length"],
                outcome="completed" if completed else "verification_failed",
                command=started["command"],
                pid=started["pid"],
                log_path=started["log_path"],
                status=status,
                operation="restart",
                restart_id=restart_id,
                target_instance=target_instance,
                requester_agent=record["requester_agent"],
                request_source=record["request_source"],
                old_pid=old_pid,
                new_pid=evidence.get("new_pid"),
                failure_stage=None if completed else "terminal_verification",
            )
            await deliver_terminal_notice()
            if not completed:
                return JSONResponse(status_code=503, content=record)
            return record
        tasks = getattr(app.state, "restart_tasks", None)
        if tasks is None:
            tasks = app.state.restart_tasks = set()
        if not payload.detached:
            task = asyncio.current_task()
            tasks.add(task)
            app.state.current_restart = (task, lambda: record)
            try:
                return await execute()
            finally:
                tasks.discard(task)
        async def run_detached():
            nonlocal record
            try:
                await execute()
            except Exception:
                logger.exception("Detached restart observation or follow-up failed")
                if terminal_persisted:
                    # Delivery/audit errors cannot reverse a persisted outcome.
                    record["notification"] = {**(record.get("notification") or {}),
                        "state": "failed", "error_code": "restart_notification_failed"}
                    try:
                        _write_restart_record(record)
                    except Exception:
                        logger.exception("Could not persist restart follow-up warning")
                    return
                record.update(state="failed", phase="terminal_verification",
                    completed_at=_utc_timestamp(), error="restart_observation_failed")
                _write_restart_record(record)
        task = asyncio.create_task(run_detached())
        app.state.current_restart = (task, lambda: record)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return JSONResponse(status_code=202, content=record)

    @app.get("/control/hashi/restarts/{restart_id}")
    async def hashi_control_restart_record(request: Request, restart_id: str):
        """Return one authenticated, path-safe durable restart record."""

        _authenticate_rescue_control(request)
        try:
            return _read_restart_record(restart_id)
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": str(exc)},
            )
        except FileNotFoundError:
            return JSONResponse(
                status_code=404,
                content={"ok": False, "error": "restart record not found"},
            )

    @app.post("/control/hashi/reboot")
    async def hashi_control_reboot(request: Request, payload: HashiRebootPayload):
        """Supervise `/reboot min`, falling back only when HASHI is unreachable."""

        body_bytes = await request.body()
        client_id = _authenticate_rescue_control(request, body_bytes=body_bytes)
        reason_meta = _sanitize_rescue_reason(payload.reason)
        try:
            status_code, command_result = await asyncio.to_thread(
                _request_workbench_reboot,
                agent=payload.agent,
                mode=payload.mode,
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": str(exc)},
            )
        except ConnectionError as exc:
            if not payload.fallback_restart:
                _append_rescue_audit(
                    requester=client_id,
                    reason=reason_meta["reason"],
                    reason_truncated=reason_meta["truncated"],
                    reason_original_length=reason_meta["original_length"],
                    outcome="workbench_unreachable",
                    status=_hashi_control_status(),
                    error=str(exc),
                    operation="reboot",
                    agent=payload.agent,
                    mode=payload.mode,
                )
                return JSONResponse(
                    status_code=503,
                    content={"ok": False, "error": str(exc)},
                )
            try:
                started = _restart_hashi_process()
            except Exception as restart_exc:
                _append_rescue_audit(
                    requester=client_id,
                    reason=reason_meta["reason"],
                    reason_truncated=reason_meta["truncated"],
                    reason_original_length=reason_meta["original_length"],
                    outcome="fallback_restart_failed",
                    status=_hashi_control_status(),
                    error=str(restart_exc),
                    operation="reboot",
                    agent=payload.agent,
                    mode=payload.mode,
                    fallback_used=True,
                )
                return JSONResponse(
                    status_code=500,
                    content={"ok": False, "error": str(restart_exc)},
                )
            _append_rescue_audit(
                requester=client_id,
                reason=reason_meta["reason"],
                reason_truncated=reason_meta["truncated"],
                reason_original_length=reason_meta["original_length"],
                outcome="fallback_restart_launched",
                command=started["command"],
                pid=started["pid"],
                log_path=started["log_path"],
                status=_hashi_control_status(),
                error=str(exc),
                operation="reboot",
                agent=payload.agent,
                mode=payload.mode,
                fallback_used=True,
            )
            return {
                "ok": True,
                "hot_reboot_requested": False,
                "fallback_restart_launched": True,
                "pid": started["pid"],
                "command": started["command"],
                "log_path": started["log_path"],
                "reason": reason_meta["reason"],
            }

        if status_code < 200 or status_code >= 300 or not command_result.get("ok"):
            _append_rescue_audit(
                requester=client_id,
                reason=reason_meta["reason"],
                reason_truncated=reason_meta["truncated"],
                reason_original_length=reason_meta["original_length"],
                outcome="hot_reboot_rejected",
                status=_hashi_control_status(),
                error=str(command_result.get("error") or f"HTTP {status_code}"),
                operation="reboot",
                agent=payload.agent,
                mode=payload.mode,
            )
            return JSONResponse(
                status_code=502,
                content={
                    "ok": False,
                    "error": command_result.get("error") or "hot reboot rejected",
                    "workbench_status": status_code,
                },
            )
        _append_rescue_audit(
            requester=client_id,
            reason=reason_meta["reason"],
            reason_truncated=reason_meta["truncated"],
            reason_original_length=reason_meta["original_length"],
            outcome="hot_reboot_requested",
            status=_hashi_control_status(),
            operation="reboot",
            agent=payload.agent,
            mode=payload.mode,
        )
        return {
            "ok": True,
            "hot_reboot_requested": True,
            "fallback_restart_launched": False,
            "agent": payload.agent,
            "mode": payload.mode,
            "command_result": command_result,
            "reason": reason_meta["reason"],
        }

    # ── File push ────────────────────────────────────────────

    @app.post("/files/push")
    async def file_push(request: Request, payload: FilePushPayload):
        """
        Receive a file from another HASHI instance and atomically write it to
        the requested destination path.
        """
        body_bytes = await request.body()
        client_id, auth_reason = authenticate_request_detailed(request, body_bytes=body_bytes, allow_lan=True)
        if not client_id:
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "File transfer authentication failed", "code": auth_reason},
            )
        try:
            dest = _resolve_file_push_destination(payload.dest_path)
            data, digest = _decode_file_push_content(payload)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

        if dest.exists() and not payload.overwrite:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "error": "destination exists; pass overwrite=true to replace it"},
            )
        if dest.exists() and dest.is_dir():
            return JSONResponse(status_code=409, content={"ok": False, "error": "destination is a directory"})
        if not dest.parent.exists():
            if not payload.create_dirs:
                return JSONResponse(status_code=409, content={"ok": False, "error": "destination parent does not exist"})
            dest.parent.mkdir(parents=True, exist_ok=True)

        tmp_path = dest.with_name(f".{dest.name}.hashi-upload-{int(time.time() * 1000)}")
        try:
            tmp_path.write_bytes(data)
            tmp_path.replace(dest)
        except Exception as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
            return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})

        logger.info("File push from %s wrote %s (%d bytes)", client_id, dest, len(data))
        return {
            "ok": True,
            "dest_path": str(dest),
            "bytes_written": len(data),
            "sha256": digest,
            "overwritten": bool(payload.overwrite),
        }

    @app.get("/files/stat")
    async def file_stat(request: Request, path: str):
        """Return existence, size, and sha256 for a remote path."""
        client_id, auth_reason = authenticate_request_detailed(request, body_bytes=b"", allow_lan=True)
        if not client_id:
            return JSONResponse(
                status_code=401,
                content={"ok": False, "error": "File transfer authentication failed", "code": auth_reason},
            )
        try:
            target = _resolve_file_push_destination(path)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        if not target.exists():
            return {"ok": True, "exists": False, "path": str(target)}
        if target.is_dir():
            return {"ok": True, "exists": True, "path": str(target), "type": "directory"}
        data = target.read_bytes()
        return {
            "ok": True,
            "exists": True,
            "path": str(target),
            "type": "file",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    # ── Pairing ──────────────────────────────────────────────

    @app.post("/pair/request")
    async def pair_request(payload: PairRequestPayload):
        if _pairing_manager.is_auto_approved():
            # One-click mode issues a bearer immediately; protected endpoints
            # still require that token unless legacy LAN mode is enabled.
            token = _pairing_manager.approve_request_direct(
                payload.client_id, payload.client_name
            )
            paired = _pairing_manager.get_paired_client(payload.client_id)
            audit = get_audit_logger()
            audit.log_pairing_request(payload.client_id, payload.client_name, auto_approved=True)
            return {
                "ok": True,
                "auto_approved": True,
                "token": token,
                "expires_at": paired.expires_at if paired else None,
            }

        req = _pairing_manager.create_pairing_request(payload.client_id, payload.client_name)
        audit = get_audit_logger()
        audit.log_pairing_request(payload.client_id, payload.client_name, auto_approved=False)
        return {
            "ok": True,
            "auto_approved": False,
            "request_id": req.client_id,
            "challenge": req.challenge,
            "expires_at": req.expires_at,
        }

    @app.get("/pair/status/{client_id}")
    async def pair_status(client_id: str):
        req = _pairing_manager.get_request(client_id)
        if not req:
            paired = _pairing_manager.get_paired_client(client_id)
            if paired:
                return {
                    "ok": True,
                    "state": PairingState.APPROVED.value,
                    "client_id": client_id,
                    "expires_at": paired.expires_at,
                }
            raise HTTPException(status_code=404, detail="Pairing request not found")
        return {"ok": True, "state": req.state.value, "client_id": client_id}

    @app.post("/pair/approve/{client_id}")
    async def pair_approve(client_id: str, client_id_auth: str = Depends(verify_token)):
        token = _pairing_manager.approve_request(client_id)
        if not token:
            raise HTTPException(status_code=404, detail="Request not found or expired")
        paired = _pairing_manager.get_paired_client(client_id)
        return {
            "ok": True,
            "token": token,
            "expires_at": paired.expires_at if paired else None,
        }

    @app.post("/pair/reject/{client_id}")
    async def pair_reject(client_id: str, client_id_auth: str = Depends(verify_token)):
        ok = _pairing_manager.reject_request(client_id)
        return {"ok": ok}

    # ── Agent move receiver v1 ───────────────────────────────

    @app.get("/agent-move/v1/capabilities")
    async def agent_move_capabilities(request: Request):
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=b"",
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Agent move authentication failed",
                    "code": reason,
                },
            )
        if not _hashi_root:
            return _agent_move_response(
                request,
                status_code=503,
                content={"ok": False, "error": "HASHI root is unavailable"},
            )
        try:
            result = await asyncio.to_thread(receiver_capabilities, Path(_hashi_root))
        except AgentMoveError as exc:
            return _agent_move_response(
                request,
                status_code=503,
                content={"ok": False, "error": str(exc)},
            )
        result["instance_id"] = str(
            _instance_info.get("instance_id")
            or result.get("instance_id")
            or "HASHI"
        ).upper()
        result["authenticated_instance"] = authenticated_instance
        result["authenticated_response_proof"] = True
        return _agent_move_response(request, result)

    @app.post("/agent-move/v1/stage-stream")
    async def agent_move_stage_stream(request: Request, from_instance: str,
                                     sha256: str, operation: str = "move",
                                     target_agent_id: str = ""):
        # The query carries the signed control envelope. The body is separately
        # authenticated by GCM, bound to both peers and the signed package hash.
        ok, reason, sender = verify_protocol_request(
            request, body_bytes=b"", from_instance=from_instance)
        if not ok:
            return JSONResponse(status_code=401, content={"ok": False, "error": reason})
        if not _hashi_root:
            return _agent_move_response(request, status_code=503,
                                        content={"ok": False, "error": "HASHI root is unavailable"})
        from orchestrator.agent_move.transport_crypto import decrypt_package_file
        limit = MAX_PACKAGE_BYTES + ENVELOPE_OVERHEAD_BYTES
        try:
            length = request.headers.get("content-length")
            if length and (int(length) > limit or int(length) <= ENVELOPE_OVERHEAD_BYTES):
                raise AgentMoveError("Agent move transport envelope size is invalid")
            with tempfile.TemporaryDirectory(prefix="hashi-move-receive-") as directory:
                envelope, plaintext = Path(directory) / "wire.enc", Path(directory) / "package.hashi-agent"
                count = 0
                with envelope.open("xb") as writer:
                    os.chmod(envelope, 0o600)
                    async for chunk in request.stream():
                        count += len(chunk)
                        if count > limit:
                            raise AgentMoveError("Agent move transport exceeds receiver limit")
                        writer.write(chunk)
                if length and count != int(length):
                    raise AgentMoveError("Agent move transport envelope was truncated")
                await asyncio.to_thread(
                    decrypt_package_file, envelope, plaintext, max_plaintext_bytes=MAX_PACKAGE_BYTES,
                    shared_token=get_shared_token() or "",
                    source_instance=sender or from_instance,
                    target_instance=str(_instance_info.get("instance_id") or "HASHI"),
                    package_sha256=sha256)
                result = await asyncio.to_thread(
                    stage_agent_move, Path(_hashi_root), plaintext, expected_sha256=sha256,
                    source_instance=sender or from_instance,
                    target_instance=str(_instance_info.get("instance_id") or "HASHI"),
                    secret_passphrase=get_shared_token(),
                    operation=operation, target_agent_id=target_agent_id or None)
                return _agent_move_response(request, result)
        except (AgentMoveError, OSError, ValueError) as exc:
            return _agent_move_response(request, status_code=400,
                                        content={"ok": False, "error": str(exc), "code": getattr(exc, "code", None)})

    @app.post("/agent-move/v1/stage")
    async def agent_move_stage(request: Request, payload: AgentMoveStagePayload):
        body_bytes = await request.body()
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Agent move authentication failed",
                    "code": reason,
                },
            )
        if not _hashi_root:
            return _agent_move_response(
                request,
                status_code=503,
                content={"ok": False, "error": "HASHI root is unavailable"},
            )
        max_envelope_bytes = MAX_PACKAGE_BYTES + ENVELOPE_OVERHEAD_BYTES
        if len(payload.package_b64) > ((max_envelope_bytes + 2) // 3) * 4 + 4:
            return _agent_move_response(
                request,
                status_code=413,
                content={
                    "ok": False,
                    "error": "Agent move package exceeds the receiver size limit",
                },
            )
        try:
            envelope = base64.b64decode(payload.package_b64, validate=True)
        except (ValueError, binascii.Error):
            return _agent_move_response(
                request,
                status_code=400,
                content={"ok": False, "error": "Agent move package_b64 is invalid"},
            )
        if payload.encryption != ENVELOPE_SCHEME:
            return _agent_move_response(
                request,
                status_code=400,
                content={
                    "ok": False,
                    "error": "Encrypted Agent move transport is required",
                },
            )
        try:
            package_bytes = await asyncio.to_thread(
                decrypt_package_transport,
                envelope,
                shared_token=get_shared_token() or "",
                source_instance=authenticated_instance or payload.from_instance,
                target_instance=str(_instance_info.get("instance_id") or ""),
                package_sha256=payload.sha256,
            )
            result = await asyncio.to_thread(
                stage_agent_move,
                Path(_hashi_root),
                package_bytes,
                expected_sha256=payload.sha256,
                source_instance=authenticated_instance or payload.from_instance,
                target_instance=str(_instance_info.get("instance_id") or "HASHI"),
                secret_passphrase=get_shared_token(),
                operation=payload.operation,
                target_agent_id=payload.target_agent_id,
            )
            return _agent_move_response(request, result)
        except AgentMoveError as exc:
            status_code = 409 if "already" in str(exc).lower() else 400
            return _agent_move_response(
                request,
                status_code=status_code,
                content={"ok": False, "error": str(exc), "code": getattr(exc, "code", None)},
            )

    @app.post("/agent-move/v1/resolve")
    async def agent_move_resolve(request: Request, payload: AgentMoveResolvePayload):
        body_bytes = await request.body()
        ok, reason, _authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Agent transfer authentication failed",
                    "code": reason,
                },
            )
        if not _hashi_root:
            return _agent_move_response(
                request,
                status_code=503,
                content={"ok": False, "error": "HASHI root is unavailable"},
            )
        try:
            result = await asyncio.to_thread(
                resolve_agent_transfer_target,
                Path(_hashi_root),
                payload.source_agent_id,
                operation=payload.operation,
                requested_agent_id=payload.requested_agent_id,
            )
            return _agent_move_response(request, result)
        except AgentMoveError as exc:
            return _agent_move_response(
                request,
                status_code=409,
                content={"ok": False, "error": str(exc)},
            )

    async def _agent_move_action(
        request: Request,
        payload: AgentMoveActionPayload,
        action,
    ):
        body_bytes = await request.body()
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Agent move authentication failed",
                    "code": reason,
                },
            )
        if not _hashi_root:
            return _agent_move_response(
                request,
                status_code=503,
                content={"ok": False, "error": "HASHI root is unavailable"},
            )
        try:
            current = await asyncio.to_thread(
                get_agent_move_status,
                Path(_hashi_root),
                payload.package_id,
            )
            if str(current.get("source_instance") or "").upper() != str(
                authenticated_instance or payload.from_instance
            ).upper():
                return _agent_move_response(
                    request,
                    status_code=403,
                    content={
                        "ok": False,
                        "error": "Agent move belongs to another source instance",
                    },
                )
            kwargs = {}
            if action is commit_agent_move:
                kwargs["secret_passphrase"] = get_shared_token()
            result = await asyncio.to_thread(
                action,
                Path(_hashi_root),
                payload.package_id,
                **kwargs,
            )
            return _agent_move_response(request, result)
        except AgentMoveError as exc:
            return _agent_move_response(
                request,
                status_code=409,
                content={"ok": False, "error": str(exc)},
            )

    @app.post("/agent-move/v1/commit")
    async def agent_move_commit(request: Request, payload: AgentMoveActionPayload):
        return await _agent_move_action(request, payload, commit_agent_move)

    @app.post("/agent-move/v1/activate")
    async def agent_move_activate(request: Request, payload: AgentMoveActionPayload):
        return await _agent_move_action(request, payload, activate_agent_move)

    @app.post("/agent-move/v1/rollback")
    async def agent_move_rollback(request: Request, payload: AgentMoveActionPayload):
        return await _agent_move_action(request, payload, rollback_agent_move)

    async def _agent_move_runtime_action(
        request: Request,
        payload: AgentMoveActionPayload,
        *,
        action: str,
    ):
        body_bytes = await request.body()
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=body_bytes,
            from_instance=payload.from_instance,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Agent transfer authentication failed",
                    "code": reason,
                },
            )
        if not _hashi_root:
            return _agent_move_response(
                request,
                status_code=503,
                content={"ok": False, "error": "HASHI root is unavailable"},
            )
        try:
            current = await asyncio.to_thread(
                get_agent_move_status,
                Path(_hashi_root),
                payload.package_id,
            )
            if str(current.get("source_instance") or "").upper() != str(
                authenticated_instance or payload.from_instance
            ).upper():
                return _agent_move_response(
                    request,
                    status_code=403,
                    content={
                        "ok": False,
                        "error": "Agent transfer belongs to another source instance",
                    },
                )
            target_agent_id = str(
                current.get("target_agent_id") or current.get("agent_id") or ""
            )
            if action in {"start", "stop"}:
                lifecycle = await asyncio.to_thread(
                    _request_workbench_agent_lifecycle,
                    target_agent_id,
                    action=action,
                )
                result = {**current, "lifecycle": lifecycle}
            elif action == "finalize":
                health = await asyncio.to_thread(_fetch_workbench_health, 3.0)
                runtime_online = bool(
                    health
                    and target_agent_id in {
                        str(item) for item in health.get("agents", []) or []
                    }
                )
                result = await asyncio.to_thread(
                    finalize_agent_move,
                    Path(_hashi_root),
                    payload.package_id,
                    runtime_online=runtime_online,
                )
            else:  # pragma: no cover - routes below are fixed constants
                raise AgentMoveError("unsupported Agent transfer runtime action")
            return _agent_move_response(request, result)
        except AgentMoveError as exc:
            return _agent_move_response(
                request,
                status_code=409,
                content={"ok": False, "error": str(exc)},
            )

    @app.post("/agent-move/v1/start")
    async def agent_move_start(request: Request, payload: AgentMoveActionPayload):
        return await _agent_move_runtime_action(
            request,
            payload,
            action="start",
        )

    @app.post("/agent-move/v1/stop")
    async def agent_move_stop(request: Request, payload: AgentMoveActionPayload):
        return await _agent_move_runtime_action(
            request,
            payload,
            action="stop",
        )

    @app.post("/agent-move/v1/finalize")
    async def agent_move_finalize(request: Request, payload: AgentMoveActionPayload):
        return await _agent_move_runtime_action(
            request,
            payload,
            action="finalize",
        )

    @app.get("/agent-move/v1/status/{package_id}")
    async def agent_move_status(request: Request, package_id: str):
        ok, reason, authenticated_instance = verify_protocol_request(
            request,
            body_bytes=b"",
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "error": "Agent move authentication failed",
                    "code": reason,
                },
            )
        if not _hashi_root:
            return _agent_move_response(
                request,
                status_code=503,
                content={"ok": False, "error": "HASHI root is unavailable"},
            )
        try:
            result = await asyncio.to_thread(
                get_agent_move_status,
                Path(_hashi_root),
                package_id,
            )
        except AgentMoveError as exc:
            return _agent_move_response(
                request,
                status_code=404,
                content={"ok": False, "error": str(exc)},
            )
        if str(result.get("source_instance") or "").upper() != str(
            authenticated_instance or ""
        ).upper():
            return _agent_move_response(
                request,
                status_code=403,
                content={
                    "ok": False,
                    "error": "Agent move belongs to another source instance",
                },
            )
        return _agent_move_response(request, result)

    # ── Diagnostics: default-off read-only LAN log gate ────────────────────
    # Deliberately minimal: no token, no login flow. The switch is the whole
    # boundary; only the local machine may flip it, and it closes itself.
    install_diag_logs_routes(
        app,
        gate=diag_logs_gate
        or DiagLogsGate(
            log_roots=build_diag_log_roots(
                Path(hashi_root) if hashi_root else None,
                remote_log_file=(
                    Path(diag_remote_log_file) if diag_remote_log_file else None
                ),
            ),
            instance_id=str(instance_info.get("instance_id") or ""),
        ),
    )

    return app
# HASHI-Fingerprint: hfp_74f60e9736404b2cb1d7ad2d5990d98f
