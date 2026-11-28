"""Async client for direct or Hashi-Remote-proxied Workbench access."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote
from uuid import uuid4

import aiohttp

from orchestrator.frontend_delivery import (
    TUI_MUTATING_PROXY_OPERATIONS,
    frontend_run_delivery_policy,
)
from orchestrator.runtime_defaults import DEFAULT_WORKBENCH_LOCALHOST_URL
from orchestrator.slash_command_audit import parse_slash_command_text

logger = logging.getLogger(__name__)

TUI_TERMINAL_RUN_STATES = frozenset(
    {"completed", "failed", "stopped", "superseded", "interrupted"}
)
_TUI_COMMAND_TEXT = re.compile(r"/[A-Za-z][A-Za-z0-9_-]*(?:[ \t]+.*)?\Z")


def _originated_at_now() -> str:
    """Return the RFC 3339 timestamp required by Session Run admission."""

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def is_tui_slash_command(text: str) -> bool:
    """Return whether one single-line value is an unambiguous TUI command.

    Code comments and POSIX paths can begin with ``/`` too.  Treat only a
    command-shaped first line as a command so the TUI and its API client make
    the same ingress choice.
    """

    value = str(text or "")
    return (
        "\n" not in value
        and "\r" not in value
        and bool(_TUI_COMMAND_TEXT.fullmatch(value))
    )


def run_failure_text(payload: dict) -> str:
    """Return a user-visible terminal failure, or an empty string."""

    run = payload.get("run")
    if not isinstance(run, dict):
        return ""
    state = str(run.get("state") or "").strip().casefold()
    if state not in TUI_TERMINAL_RUN_STATES or state == "completed":
        return ""
    error = str(run.get("error_text") or "").strip()
    code = str(run.get("error_code") or "").strip()
    detail = error or code or state or "Request failed"
    return f"{code}: {detail}" if code and error and code not in error else detail


class TuiApiClient:
    """Talk to one Workbench while keeping transcript offsets instance-local.

    The launch instance uses local Workbench URLs directly. A switched peer
    uses only the launch instance's loopback Hashi Remote proxy; the TUI never
    connects to a peer Workbench port itself.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_WORKBENCH_LOCALHOST_URL,
        *,
        fallback_base_urls: list[str] | tuple[str, ...] | None = None,
        expected_instance_id: str | None = None,
        remote_url: str | None = None,
        target_instance: str | None = None,
    ):
        bases = [str(base_url or DEFAULT_WORKBENCH_LOCALHOST_URL).rstrip("/")]
        for candidate in fallback_base_urls or ():
            normalized = str(candidate or "").rstrip("/")
            if normalized and normalized not in bases:
                bases.append(normalized)
        self._bases = bases
        self.base = bases[0]
        self.expected_instance_id = str(expected_instance_id or target_instance or "").strip().upper()
        self.remote_url = str(remote_url or "").rstrip("/")
        self.target_instance = str(target_instance or "").strip().upper()
        self._offsets: dict[str, int | None] = {}
        self._history_generations: dict[str, int] = {}
        self._transcript_resets: set[str] = set()
        # Local administrator token (same one Workbench uses). Never logged.
        self.admin_token = ""

    @property
    def proxied(self) -> bool:
        return bool(self.remote_url and self.target_instance)

    async def _read_json_response(self, response: aiohttp.ClientResponse) -> dict:
        """Parse JSON when possible and preserve plain-text server errors."""
        body = await response.text()
        try:
            data = json.loads(body)
            return data if isinstance(data, dict) else {"ok": False, "error": "Invalid JSON object"}
        except json.JSONDecodeError:
            return {
                "ok": False,
                "error": body.strip() or f"HTTP {response.status}",
                "status": response.status,
            }

    def _admin_headers(self) -> dict[str, str]:
        """Administrator header for the management endpoints.

        Local instances accept loopback calls without a token; governed
        profiles refuse them, which the caller reports instead of guessing.
        """

        token = str(getattr(self, "admin_token", "") or "").strip()
        return {"X-Workbench-Token": token} if token else {}

    async def _direct_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        timeout: float = 10,
        pinned_base: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict:
        if pinned_base is not None and pinned_base not in self._bases:
            return {"ok": False, "code": "invalid_route", "error": "Unknown local HASHI route"}
        mutating = method.upper() not in {"GET", "HEAD", "OPTIONS"}
        if mutating and pinned_base is None and self.expected_instance_id:
            health = await self._direct_request("GET", "/api/health", timeout=min(timeout, 5))
            if not health.get("ok"):
                return health
            actual_instance = str(health.get("instance_id") or "").strip().upper()
            if actual_instance != self.expected_instance_id:
                return {
                    "ok": False,
                    "error": "instance_identity_mismatch",
                    "expected_instance_id": self.expected_instance_id,
                    "actual_instance_id": actual_instance,
                }
        ordered_bases = (
            [pinned_base]
            if pinned_base is not None
            else [self.base] if mutating
            else [self.base, *(base for base in self._bases if base != self.base)]
        )
        first_error: Exception | None = None
        timed_out = False
        first_error_base = ordered_bases[0]
        for base in ordered_bases:
            try:
                request_kwargs: dict = {"json": json_body}
                if extra_headers:
                    request_kwargs["headers"] = dict(extra_headers)
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                    async with session.request(
                        method, f"{base}{path}", **request_kwargs
                    ) as response:
                        data = await self._read_json_response(response)
                if response.status >= 400:
                    data.setdefault("ok", False)
                    data.setdefault("status", response.status)
                    return data
                if base != self.base:
                    logger.info("TUI selected local Workbench route: %s", base)
                    self.base = base
                return data
            except (aiohttp.ClientError, TimeoutError) as exc:
                if mutating and not isinstance(
                    exc, aiohttp.ClientConnectorError
                ):
                    logger.warning(
                        "TUI submission outcome unknown; not replaying on fallback: path=%s error=%s",
                        path,
                        type(exc).__name__,
                    )
                    return {
                        "ok": False,
                        "code": "request_outcome_unknown",
                        "accepted": None,
                        "error": "Submission outcome is unknown; check the conversation before retrying",
                    }
                timed_out = timed_out or isinstance(exc, TimeoutError)
                if first_error is None:
                    first_error = exc
                    first_error_base = base
                logger.debug("TUI Workbench route unavailable: url=%s%s error=%s", base, path, exc)
        logger.warning(
            "TUI Workbench request failed: url=%s path=%s error=%s",
            first_error_base,
            path,
            first_error,
        )
        return {
            "ok": False,
            "code": "request_timeout" if timed_out else "connection_unavailable",
            "error": f"Cannot connect to local HASHI at {first_error_base}: "
            f"{first_error or 'Workbench unavailable'}",
        }

    async def _direct_binary_request(
        self,
        method: str,
        path: str,
        *,
        payload: bytes,
        timeout: float = 10,
        pinned_base: str,
    ) -> dict:
        """Upload immutable bytes only to the already verified Session host."""

        if pinned_base not in self._bases:
            return {"ok": False, "code": "invalid_route", "error": "Unknown local HASHI route"}
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)
            ) as session:
                async with session.request(
                    method,
                    f"{pinned_base}{path}",
                    data=payload,
                    headers={"Content-Type": "application/octet-stream"},
                ) as response:
                    data = await self._read_json_response(response)
            if response.status >= 400:
                data.setdefault("ok", False)
                data.setdefault("status", response.status)
            return data
        except (aiohttp.ClientError, TimeoutError) as exc:
            if isinstance(exc, aiohttp.ClientConnectorError):
                return {
                    "ok": False,
                    "code": "connection_unavailable",
                    "error": "Cannot connect to the verified HASHI Session host",
                }
            return {
                "ok": False,
                "code": "request_outcome_unknown",
                "accepted": None,
                "error": "Attachment upload outcome is unknown; check the conversation before retrying",
            }

    async def _proxy_request(
        self,
        operation: str,
        *,
        agent: str | None = None,
        text: str | None = None,
        client_id: str | None = None,
        idempotency_key: str | None = None,
        ui_locale: str | None = None,
        delivery_policy: dict | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        request_id: str | None = None,
        command: str | None = None,
        arguments: list[str] | None = None,
        context_generation: int | None = None,
        voice_profile: str | None = None,
        attachment: dict | None = None,
        workzone_ref: str | None = None,
        originated_at: str | None = None,
        offset: int = 0,
        history_generation: int | None = None,
        limit: int = 20,
        timeout: float = 25,
    ) -> dict:
        payload = {
            "target_instance": self.target_instance,
            "operation": operation,
            "offset": int(offset),
            "limit": int(limit),
        }
        if agent is not None:
            payload["agent"] = agent
        if history_generation is not None:
            payload["history_generation"] = int(history_generation)
        if text is not None:
            payload["text"] = text
        if client_id is not None:
            payload["client_id"] = client_id
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        if ui_locale is not None:
            payload["ui_locale"] = ui_locale
        if delivery_policy is not None:
            payload["delivery_policy"] = dict(delivery_policy)
        if session_id is not None:
            payload["session_id"] = session_id
        if run_id is not None:
            payload["run_id"] = run_id
        if request_id is not None:
            payload["request_id"] = request_id
        if command is not None:
            payload["command"] = command
        if arguments is not None:
            payload["arguments"] = list(arguments)
        if context_generation is not None:
            payload["context_generation"] = int(context_generation)
        if voice_profile is not None:
            payload["voice_profile"] = voice_profile
        if attachment is not None:
            payload["attachment"] = dict(attachment)
        if workzone_ref is not None:
            payload["workzone_ref"] = str(workzone_ref)
        if originated_at is not None:
            payload["originated_at"] = str(originated_at)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.post(f"{self.remote_url}/tui/proxy", json=payload) as response:
                    envelope = await self._read_json_response(response)
            if response.status >= 400 or not envelope.get("ok"):
                result = envelope.get("result")
                if isinstance(result, dict):
                    result.setdefault("ok", False)
                    result.setdefault("status", response.status)
                    return result
                envelope.setdefault("ok", False)
                envelope.setdefault("status", response.status)
                return envelope
            actual = str(envelope.get("target_instance") or "").strip().upper()
            if actual != self.target_instance:
                logger.error(
                    "TUI proxy returned wrong instance: expected=%s actual=%s",
                    self.target_instance,
                    actual or "missing",
                )
                return {"ok": False, "error": "target_identity_mismatch"}
            result = envelope.get("result")
            if not isinstance(result, dict):
                return {"ok": False, "error": "invalid_proxy_response"}
            return result
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.warning(
                "TUI Remote proxy request failed: target=%s operation=%s error=%s",
                self.target_instance,
                operation,
                exc,
            )
            if operation in TUI_MUTATING_PROXY_OPERATIONS and not isinstance(
                exc, aiohttp.ClientConnectorError
            ):
                return {
                    "ok": False,
                    "code": "request_outcome_unknown",
                    "accepted": None,
                    "error": "Submission outcome is unknown; check the conversation before retrying",
                }
            return {
                "ok": False,
                "code": (
                    "request_timeout" if isinstance(exc, TimeoutError)
                    else "connection_unavailable"
                ),
                "error": str(exc),
            }

    async def health_info(self) -> dict:
        if self.proxied:
            data = await self._proxy_request("health", timeout=5)
        else:
            data = await self._direct_request("GET", "/api/health", timeout=2)
        actual = str(data.get("instance_id") or "").strip().upper()
        if data.get("ok") and self.expected_instance_id and actual != self.expected_instance_id:
            logger.error(
                "TUI Workbench identity mismatch: expected=%s actual=%s",
                self.expected_instance_id,
                actual or "missing",
            )
            return {
                "ok": False,
                "error": "instance_identity_mismatch",
                "expected_instance_id": self.expected_instance_id,
                "actual_instance_id": actual,
            }
        return data

    async def health(self) -> bool:
        return bool((await self.health_info()).get("ok"))

    async def agents_info(self) -> dict:
        """Return the full agent-directory response for transactional checks."""
        return (
            await self._proxy_request("agents")
            if self.proxied
            else await self._direct_request("GET", "/api/agents")
        )

    async def capabilities_info(self) -> dict:
        """Read optional Workbench capabilities without inferring from chat."""
        return (
            await self._proxy_request("capabilities", timeout=5)
            if self.proxied
            else await self._direct_request("GET", "/api/v1/capabilities", timeout=5)
        )

    async def log_tail(self, *, offset: int = 0, limit: int = 120) -> dict:
        """Read a bounded peer-owned host log tail through authenticated Remote."""
        if not self.proxied:
            return {"ok": False, "code": "local_log_owned_by_client", "error": "local log is read by the TUI client"}
        return await self._proxy_request(
            "log_tail",
            offset=max(0, int(offset)),
            limit=max(1, min(int(limit), 200)),
            timeout=5,
        )

    async def list_agents(self) -> list[dict]:
        data = await self.agents_info()
        agents = data.get("agents", [])
        return agents if isinstance(agents, list) else []

    async def agent_overview(self, agent: str) -> dict:
        """Read the canonical Workbench overview for one Agent."""
        if self.proxied:
            return await self._proxy_request("agent_overview", agent=agent, timeout=8)
        encoded_agent = quote(str(agent), safe="")
        return await self._direct_request(
            "GET", f"/api/agents/{encoded_agent}/overview", timeout=8
        )

    async def scheduler_jobs(self, agent: str) -> dict:
        """Read this Agent's authoritative HASHI Scheduler jobs."""
        if self.proxied:
            return await self._proxy_request("scheduler_jobs", agent=agent, timeout=8)
        encoded_agent = quote(str(agent), safe="")
        return await self._direct_request(
            "GET", f"/api/agents/{encoded_agent}/scheduler/jobs", timeout=8
        )

    async def background_jobs(self, agent: str, *, limit: int = 20) -> dict:
        """Read recent background jobs scoped to one Agent."""
        safe_limit = max(1, min(int(limit), 200))
        if self.proxied:
            return await self._proxy_request(
                "background_jobs", agent=agent, limit=safe_limit, timeout=8
            )
        encoded_agent = quote(str(agent), safe="")
        return await self._direct_request(
            "GET",
            f"/api/background-jobs?agent={encoded_agent}&limit={safe_limit}",
            timeout=8,
        )

    async def send_chat(
        self,
        agent: str,
        text: str,
        *,
        client_id: str | None = None,
        telegram_mirror: bool = True,
        ui_locale: str = "en",
        originated_at: str | None = None,
    ) -> dict:
        """Send a text message without bypassing the selected transport."""
        del telegram_mirror  # Legacy caller argument; FC owns mirror preferences.
        originated_at = str(originated_at or _originated_at_now())
        policy = (
            frontend_run_delivery_policy(
                connector_id="tui", client_id=client_id, targets=[]
            )
            if client_id
            else None
        )
        if client_id:
            capabilities = await self.capabilities_info()
            versions = capabilities.get("frontend_contract_versions")
            tui_ingress = capabilities.get("tui_session_ingress")
            is_slash_command = is_tui_slash_command(text)
            command_name, command_arguments = parse_slash_command_text(text)
            supports_canonical_ingress = (
                capabilities.get("ok")
                and capabilities.get("session_api_version")
                and isinstance(versions, dict)
                and versions.get("ingress") == 2
                and isinstance(tui_ingress, dict)
                and tui_ingress.get("version") == 1
                and tui_ingress.get("primary_session") is True
                and tui_ingress.get("text_runs") is True
                and (
                    not is_slash_command
                    or (
                        tui_ingress.get("command_invocations") is True
                        and bool(command_name)
                    )
                )
            )
            if supports_canonical_ingress:
                encoded_agent = quote(str(agent), safe="")
                primary = (
                    await self._proxy_request(
                        "primary_session", agent=agent, timeout=10
                    )
                    if self.proxied
                    else await self._direct_request(
                        "GET",
                        f"/api/v1/agents/{encoded_agent}/primary-session",
                        timeout=10,
                    )
                )
                if not primary.get("ok"):
                    if not (
                        self.proxied
                        and primary.get("error") == "operation_not_allowed"
                    ):
                        return primary
                else:
                    session = primary.get("session")
                    if not isinstance(session, dict):
                        session = {}
                    actual_instance = str(
                        session.get("instance_id") or ""
                    ).strip().upper()
                    if (
                        self.expected_instance_id
                        and actual_instance != self.expected_instance_id
                    ):
                        return {
                            "ok": False,
                            "error": "instance_identity_mismatch",
                            "expected_instance_id": self.expected_instance_id,
                            "actual_instance_id": actual_instance,
                        }
                    session_id = str(session.get("session_id") or "").strip()
                    if not session_id:
                        return {
                            "ok": False,
                            "code": "invalid_primary_session",
                            "error": "Server returned no primary Session",
                        }
                    context_generation = session.get("context_generation")
                    if is_slash_command and (
                        not isinstance(context_generation, int)
                        or isinstance(context_generation, bool)
                        or context_generation < 1
                    ):
                        return {
                            "ok": False,
                            "code": "invalid_primary_session",
                            "error": "Server returned no valid Session context generation",
                        }
                    bound_base = self.base
                    idempotency_key = f"tui-{uuid4().hex}"
                    if is_slash_command:
                        command_request_id = uuid4().hex
                        if self.proxied:
                            command_result = await self._proxy_request(
                                "session_command_invocation",
                                agent=agent,
                                client_id=client_id,
                                request_id=command_request_id,
                                command=command_name,
                                arguments=command_arguments,
                                context_generation=context_generation,
                                ui_locale=ui_locale,
                                session_id=session_id,
                                timeout=45,
                            )
                            if (
                                command_result.get("error") == "operation_not_allowed"
                                and command_result.get("canonical_operation_attempted")
                                is not True
                            ):
                                return await self._proxy_request(
                                    "chat",
                                    agent=agent,
                                    text=text,
                                    client_id=client_id,
                                    ui_locale=ui_locale,
                                    delivery_policy=policy,
                                    originated_at=originated_at,
                                )
                        else:
                            command_result = await self._direct_request(
                                "POST",
                                f"/api/v1/sessions/{quote(session_id, safe='')}/commands",
                                json_body={
                                    "command": command_name,
                                    "arguments": command_arguments,
                                    "client_id": client_id,
                                    "request_id": command_request_id,
                                    "ui_locale": ui_locale,
                                    "context_generation": context_generation,
                                },
                                timeout=45,
                                pinned_base=bound_base,
                            )
                        if not command_result.get("command_not_found"):
                            if command_result.get("command_compatibility_required"):
                                pass
                            else:
                                return command_result
                    if self.proxied:
                        return await self._proxy_request(
                            "session_run",
                            agent=agent,
                            text=text,
                            client_id=client_id,
                            ui_locale=ui_locale,
                            delivery_policy=policy,
                            session_id=session_id,
                            idempotency_key=idempotency_key,
                            originated_at=originated_at,
                            timeout=25,
                        )
                    return await self._direct_request(
                        "POST",
                        f"/api/v1/sessions/{quote(session_id, safe='')}/runs",
                        json_body={
                            "idempotency_key": idempotency_key,
                            "originated_at": originated_at,
                            "surface": "tui",
                            "client_id": client_id,
                            "ui_locale": ui_locale,
                            "delivery_policy": policy,
                            "message": {
                                "content": [{"type": "text", "text": text}]
                            },
                        },
                        timeout=25,
                        pinned_base=bound_base,
                    )
            if not capabilities.get("ok") and capabilities.get("status") != 404:
                return capabilities
        if self.proxied:
            return await self._proxy_request(
                "chat",
                agent=agent,
                text=text,
                client_id=client_id,
                ui_locale=ui_locale,
                delivery_policy=policy,
                originated_at=originated_at,
            )
        payload = {"agent": agent, "text": text}
        payload["originated_at"] = originated_at
        if policy is not None:
            payload.update(
                {
                    "source": "tui",
                    "client_id": client_id,
                    "ui_locale": ui_locale,
                    "delivery_policy": policy,
                }
            )
        return await self._direct_request(
            "POST",
            "/api/chat",
            json_body=payload,
            timeout=25,
        )

    async def send_chat_attachment(
        self,
        agent: str,
        text: str,
        *,
        attachment: dict | None = None,
        workzone_ref: str | None = None,
        client_id: str | None = None,
        telegram_mirror: bool = True,
        ui_locale: str = "en",
        originated_at: str | None = None,
    ) -> dict:
        """Submit one caption and one immutable attachment as one request."""
        del telegram_mirror  # Legacy caller argument; FC owns mirror preferences.
        originated_at = str(originated_at or _originated_at_now())
        if bool(attachment) == bool(workzone_ref):
            return {"ok": False, "code": "invalid_attachment", "error": "exactly one attachment source is required"}
        policy = frontend_run_delivery_policy(
            connector_id="tui", client_id=str(client_id or "tui-client"), targets=[],
        )
        if attachment is not None:
            capabilities = await self.capabilities_info()
            versions = capabilities.get("frontend_contract_versions")
            tui_ingress = capabilities.get("tui_session_ingress")
            canonical_attachment_ready = (
                capabilities.get("ok")
                and capabilities.get("session_api_version")
                and isinstance(versions, dict)
                and versions.get("ingress") == 2
                and isinstance(tui_ingress, dict)
                and tui_ingress.get("version") == 1
                and tui_ingress.get("primary_session") is True
                and tui_ingress.get("attachment_runs") is True
            )
            if canonical_attachment_ready:
                filename = str(attachment.get("filename") or "")
                media_type = str(attachment.get("media_type") or "")
                encoded = str(attachment.get("content_b64") or "")
                if (
                    not filename
                    or filename in {".", ".."}
                    or len(filename) > 255
                    or any(character in filename for character in ("/", "\\"))
                    or any(ord(character) < 32 for character in filename)
                    or len(encoded) > ((25 * 1024 * 1024 + 2) // 3) * 4 + 16
                ):
                    return {"ok": False, "code": "invalid_attachment", "error": "Invalid attachment"}
                try:
                    content = base64.b64decode(encoded, validate=True)
                    declared_size = int(attachment.get("size_bytes"))
                except (ValueError, TypeError, OverflowError, binascii.Error):
                    return {"ok": False, "code": "invalid_attachment", "error": "Invalid attachment"}
                if (
                    not content
                    or len(content) > 25 * 1024 * 1024
                    or len(content) != declared_size
                    or hashlib.sha256(content).hexdigest()
                    != str(attachment.get("sha256") or "").lower()
                ):
                    return {"ok": False, "code": "invalid_attachment", "error": "Attachment content changed"}
                frozen_attachment = {
                    "filename": filename,
                    "media_type": media_type,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "content_b64": encoded,
                }
                encoded_agent = quote(str(agent), safe="")
                primary = (
                    await self._proxy_request(
                        "primary_session", agent=agent, timeout=10
                    )
                    if self.proxied
                    else await self._direct_request(
                        "GET", f"/api/v1/agents/{encoded_agent}/primary-session",
                        timeout=10,
                    )
                )
                if not primary.get("ok"):
                    if not (
                        self.proxied
                        and primary.get("error") == "operation_not_allowed"
                    ):
                        return primary
                else:
                    session = primary.get("session")
                    if not isinstance(session, dict):
                        session = {}
                    actual_instance = str(session.get("instance_id") or "").strip().upper()
                    if self.expected_instance_id and actual_instance != self.expected_instance_id:
                        return {
                            "ok": False,
                            "error": "instance_identity_mismatch",
                            "expected_instance_id": self.expected_instance_id,
                            "actual_instance_id": actual_instance,
                        }
                    session_id = str(session.get("session_id") or "").strip()
                    if not session_id:
                        return {
                            "ok": False,
                            "code": "invalid_primary_session",
                            "error": "Server returned no primary Session",
                        }
                    if self.proxied:
                        result = await self._proxy_request(
                            "session_attachment_run",
                            agent=agent,
                            text=text,
                            client_id=str(client_id or "tui-client"),
                            ui_locale=ui_locale,
                            delivery_policy=policy,
                            session_id=session_id,
                            idempotency_key=f"tui-{uuid4().hex}",
                            attachment=frozen_attachment,
                            originated_at=originated_at,
                            timeout=120,
                        )
                        if (
                            result.get("error") != "operation_not_allowed"
                            or result.get("canonical_operation_attempted")
                        ):
                            return result
                    else:
                        bound_base = self.base
                        session_path = f"/api/v1/sessions/{quote(session_id, safe='')}"
                        staged = await self._direct_request(
                            "POST", f"{session_path}/attachments",
                            json_body={
                                "filename": filename,
                                "media_type": media_type,
                                "size_bytes": len(content),
                                "sha256": hashlib.sha256(content).hexdigest(),
                            },
                            timeout=25,
                            pinned_base=bound_base,
                        )
                        if not staged.get("ok"):
                            return staged
                        staged_attachment = staged.get("attachment")
                        attachment_id = str(
                            staged_attachment.get("attachment_id") or ""
                            if isinstance(staged_attachment, dict) else ""
                        )
                        if not attachment_id:
                            return {"ok": False, "code": "invalid_attachment_stage", "error": "Server returned no attachment ID"}
                        attachment_path = f"{session_path}/attachments/{quote(attachment_id, safe='')}"
                        uploaded = await self._direct_binary_request(
                            "PUT", f"{attachment_path}/content",
                            payload=content, timeout=35, pinned_base=bound_base,
                        )
                        if not uploaded.get("ok"):
                            return uploaded
                        committed = await self._direct_request(
                            "POST", f"{attachment_path}/commit",
                            json_body={}, timeout=15, pinned_base=bound_base,
                        )
                        if not committed.get("ok"):
                            return committed
                        message_content = []
                        if str(text).strip():
                            message_content.append({"type": "text", "text": str(text)})
                        message_content.append(
                            {"type": "attachment", "attachment_id": attachment_id}
                        )
                        return await self._direct_request(
                            "POST", f"{session_path}/runs",
                            json_body={
                                "idempotency_key": f"tui-{uuid4().hex}",
                                "originated_at": originated_at,
                                "surface": "tui",
                                "client_id": str(client_id or "tui-client"),
                                "ui_locale": ui_locale,
                                "delivery_policy": policy,
                                "message": {"content": message_content},
                            },
                            timeout=25,
                            pinned_base=bound_base,
                        )
            if not capabilities.get("ok") and capabilities.get("status") != 404:
                return capabilities
        if workzone_ref is not None:
            reference = str(workzone_ref)
            if (
                not reference
                or len(reference.encode("utf-8")) > 4096
                or reference.startswith(("/", "\\"))
                or "\\" in reference
                or ":" in reference
                or any(part in {"", ".", ".."} for part in reference.split("/"))
            ):
                return {"ok": False, "code": "invalid_workzone_ref", "error": "Invalid Workzone reference"}
            capabilities = await self.capabilities_info()
            versions = capabilities.get("frontend_contract_versions")
            tui_ingress = capabilities.get("tui_session_ingress")
            workzone_ready = (
                capabilities.get("ok")
                and capabilities.get("session_api_version")
                and isinstance(versions, dict)
                and versions.get("ingress") == 2
                and isinstance(tui_ingress, dict)
                and tui_ingress.get("version") == 1
                and tui_ingress.get("primary_session") is True
                and tui_ingress.get("workzone_attachment_runs") is True
            )
            if workzone_ready:
                encoded_agent = quote(str(agent), safe="")
                primary = (
                    await self._proxy_request(
                        "primary_session", agent=agent, timeout=10
                    )
                    if self.proxied
                    else await self._direct_request(
                        "GET", f"/api/v1/agents/{encoded_agent}/primary-session",
                        timeout=10,
                    )
                )
                if not primary.get("ok"):
                    if not (
                        self.proxied
                        and primary.get("error") == "operation_not_allowed"
                    ):
                        return primary
                else:
                    session = primary.get("session")
                    if not isinstance(session, dict):
                        session = {}
                    actual_instance = str(session.get("instance_id") or "").strip().upper()
                    if self.expected_instance_id and actual_instance != self.expected_instance_id:
                        return {
                            "ok": False,
                            "error": "instance_identity_mismatch",
                            "expected_instance_id": self.expected_instance_id,
                            "actual_instance_id": actual_instance,
                        }
                    session_id = str(session.get("session_id") or "").strip()
                    if not session_id:
                        return {
                            "ok": False,
                            "code": "invalid_primary_session",
                            "error": "Server returned no primary Session",
                        }
                    if self.proxied:
                        result = await self._proxy_request(
                            "session_workzone_attachment_run",
                            agent=agent,
                            text=text,
                            client_id=str(client_id or "tui-client"),
                            ui_locale=ui_locale,
                            delivery_policy=policy,
                            session_id=session_id,
                            idempotency_key=f"tui-{uuid4().hex}",
                            workzone_ref=reference,
                            originated_at=originated_at,
                            timeout=90,
                        )
                        if (
                            result.get("error") != "operation_not_allowed"
                            or result.get("canonical_operation_attempted")
                        ):
                            return result
                    else:
                        bound_base = self.base
                        session_path = f"/api/v1/sessions/{quote(session_id, safe='')}"
                        staged = await self._direct_request(
                            "POST", f"{session_path}/attachments/from-workzone",
                            json_body={"reference": reference}, timeout=35,
                            pinned_base=bound_base,
                        )
                        if not staged.get("ok"):
                            return staged
                        staged_attachment = staged.get("attachment")
                        attachment_id = str(
                            staged_attachment.get("attachment_id") or ""
                            if isinstance(staged_attachment, dict) else ""
                        )
                        if not attachment_id or staged_attachment.get("state") != "committed":
                            return {"ok": False, "code": "invalid_attachment_stage", "error": "Workzone asset was not committed"}
                        message_content = []
                        if str(text).strip():
                            message_content.append({"type": "text", "text": str(text)})
                        message_content.append(
                            {"type": "attachment", "attachment_id": attachment_id}
                        )
                        return await self._direct_request(
                            "POST", f"{session_path}/runs",
                            json_body={
                                "idempotency_key": f"tui-{uuid4().hex}",
                                "originated_at": originated_at,
                                "surface": "tui",
                                "client_id": str(client_id or "tui-client"),
                                "ui_locale": ui_locale,
                                "delivery_policy": policy,
                                "message": {"content": message_content},
                            },
                            timeout=25,
                            pinned_base=bound_base,
                        )
            if not capabilities.get("ok") and capabilities.get("status") != 404:
                return capabilities
        if self.proxied:
            return await self._proxy_request(
                "chat_attachment",
                agent=agent,
                text=text,
                client_id=client_id,
                ui_locale=ui_locale,
                delivery_policy=policy,
                attachment=attachment,
                workzone_ref=workzone_ref,
                originated_at=originated_at,
                timeout=35,
            )
        payload = {
            "agent": agent,
            "text": text,
            "originated_at": originated_at,
            "source": "tui",
            "client_id": client_id,
            "ui_locale": ui_locale,
            "delivery_policy": policy,
        }
        if attachment is not None:
            payload["attachment"] = dict(attachment)
        else:
            payload["workzone_ref"] = str(workzone_ref)
        return await self._direct_request(
            "POST", "/api/chat", json_body=payload, timeout=35
        )

    async def voice_state(self, agent: str) -> dict:
        if self.proxied:
            return await self._proxy_request(
                "voice_state", agent=agent, timeout=10
            )
        return await self._direct_request(
            "POST", "/api/tui/voice", json_body={"agent": agent}, timeout=10
        )

    async def set_voice_profile(self, agent: str, profile: str) -> dict:
        if self.proxied:
            return await self._proxy_request(
                "voice_profile",
                agent=agent,
                voice_profile=profile,
                timeout=15,
            )
        return await self._direct_request(
            "POST",
            "/api/tui/voice",
            json_body={"agent": agent, "profile": profile},
            timeout=15,
        )

    async def synthesize_speech(
        self, agent: str, text: str, *, request_id: str
    ) -> dict:
        """Generate audio on the selected instance without Connector delivery."""

        if self.proxied:
            return await self._proxy_request(
                "speech",
                agent=agent,
                text=text,
                request_id=request_id,
                timeout=130,
            )
        return await self._direct_request(
            "POST",
            "/api/tui/speech",
            json_body={"agent": agent, "text": text, "request_id": request_id},
            timeout=130,
        )

    async def run_info(self, session_id: str, run_id: str) -> dict:
        """Read the durable status of one directly submitted Session Run."""

        if self.proxied:
            return await self._proxy_request(
                "run_info",
                session_id=session_id,
                run_id=run_id,
                timeout=5,
            )
        encoded_session = quote(str(session_id), safe="")
        encoded_run = quote(str(run_id), safe="")
        return await self._direct_request(
            "GET",
            f"/api/v1/sessions/{encoded_session}/runs/{encoded_run}",
            timeout=5,
        )

    async def poll_transcript(self, agent: str) -> list[dict]:
        offset = self._offsets.get(agent, 0)
        if offset is None:
            # Agent selection starts an asynchronous recent-history load.  Do
            # not race that request from byte zero or the initial assistant
            # messages will be rendered twice.
            return []
        history_generation = self._history_generations.get(agent)
        if self.proxied:
            data = await self._proxy_request(
                "transcript_poll",
                agent=agent,
                offset=offset,
                history_generation=history_generation,
            )
        else:
            encoded_agent = quote(agent, safe="")
            generation_query = (
                f"&history_generation={history_generation}"
                if history_generation is not None
                else ""
            )
            data = await self._direct_request(
                "GET",
                f"/api/transcript/{encoded_agent}/poll?offset={offset}{generation_query}",
            )
        if not data.get("ok", True) and data.get("error"):
            logger.warning("TUI transcript poll failed: agent=%s error=%s", agent, data.get("error"))
            return []
        new_offset = data.get("offset", offset)
        reset = data.get("cursor_reset") is True and data.get("history_reset") is True
        if isinstance(new_offset, int) and (new_offset > offset or reset):
            self._offsets[agent] = new_offset
        new_history_generation = data.get("history_generation")
        if isinstance(new_history_generation, int) and new_history_generation >= 1:
            self._history_generations[agent] = new_history_generation
        if reset:
            self._transcript_resets.add(agent)
        messages = data.get("messages", [])
        return messages if isinstance(messages, list) else []

    async def get_recent_transcript(self, agent: str, limit: int = 20) -> list[dict]:
        if self.proxied:
            data = await self._proxy_request("transcript_recent", agent=agent, limit=limit)
        else:
            encoded_agent = quote(agent, safe="")
            data = await self._direct_request(
                "GET",
                f"/api/transcript/{encoded_agent}?limit={int(limit)}",
            )
        if not data.get("ok", True) and data.get("error"):
            logger.warning("TUI transcript load failed: agent=%s error=%s", agent, data.get("error"))
            return []
        offset = data.get("offset", 0)
        self._offsets[agent] = offset if isinstance(offset, int) else 0
        history_generation = data.get("history_generation")
        if isinstance(history_generation, int) and history_generation >= 1:
            self._history_generations[agent] = history_generation
        self._transcript_resets.discard(agent)
        messages = data.get("messages", [])
        return messages if isinstance(messages, list) else []

    def reset_offset(self, agent: str):
        self._offsets[agent] = None
        self._history_generations.pop(agent, None)
        self._transcript_resets.discard(agent)

    def consume_transcript_reset(self, agent: str) -> bool:
        if agent not in self._transcript_resets:
            return False
        self._transcript_resets.discard(agent)
        return True

    # -- HERV3 Provider administration ----------------------------------

    def _admin_unavailable(self) -> dict | None:
        """Provider administration edits the instance this TUI launched.

        A peer instance reached through the Remote proxy is refused rather
        than edited through the wrong API.
        """

        if self.proxied:
            return {
                "ok": False,
                "code": "admin_local_only",
                "error": (
                    "Provider configuration runs on the instance you launched; "
                    "open Workbench or the TUI on the target instance"
                ),
            }
        return None

    async def her_providers(self) -> dict:
        blocked = self._admin_unavailable()
        if blocked:
            return blocked
        return await self._direct_request(
            "GET",
            "/api/admin/her-providers",
            timeout=15,
            extra_headers=self._admin_headers(),
        )

    async def her_provider_create(self, payload: dict) -> dict:
        blocked = self._admin_unavailable()
        if blocked:
            return blocked
        return await self._direct_request(
            "POST",
            "/api/admin/her-providers",
            json_body=dict(payload),
            timeout=30,
            extra_headers=self._admin_headers(),
        )

    async def her_provider_update(self, name: str, payload: dict) -> dict:
        blocked = self._admin_unavailable()
        if blocked:
            return blocked
        return await self._direct_request(
            "PATCH",
            f"/api/admin/her-providers/{quote(name, safe='')}",
            json_body=dict(payload),
            timeout=30,
            extra_headers=self._admin_headers(),
        )

    async def her_provider_delete(self, name: str) -> dict:
        blocked = self._admin_unavailable()
        if blocked:
            return blocked
        return await self._direct_request(
            "DELETE",
            f"/api/admin/her-providers/{quote(name, safe='')}",
            timeout=20,
            extra_headers=self._admin_headers(),
        )

    async def her_provider_test(self, payload: dict) -> dict:
        blocked = self._admin_unavailable()
        if blocked:
            return blocked
        return await self._direct_request(
            "POST",
            "/api/admin/her-providers/test",
            json_body=dict(payload),
            timeout=25,
            extra_headers=self._admin_headers(),
        )
# HASHI-Fingerprint: hfp_ff0cc15568df495eafca50971c442310
