"""Operational host for one isolated HASHI Agent Function Worker.

This module is imported only inside a spawned worker process.  The stable Core
communicates with it through ``function_worker_protocol`` and never imports an
Agent runtime class into the live Core module space.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from orchestrator.kernel_artifact import GenerationModuleFinder
from orchestrator.function_generation import (
    FUNCTION_GENERATION_SCHEMA_VERSION,
    SourceManifest,
)
from orchestrator.function_worker_protocol import (
    FUNCTION_WORKER_PROTOCOL_VERSION,
    FunctionWorkerProtocolError,
    JsonConnectionPeer,
    json_value,
)
from orchestrator.pathing import build_bridge_paths
from orchestrator import reboot_capture
from orchestrator.reboot_adoption_bridge import bridge_legacy_broad_reboot
from orchestrator import runtime_background_status
from orchestrator.runtime_contract import (
    RuntimeFingerprint,
    admitted_process_runtime_fingerprint,
    compare_runtime_fingerprints,
    current_process_runtime,
    enforce_runtime_contract,
)
from orchestrator.service_endpoints import endpoint_from_snapshot
from orchestrator.lifecycle_timing import span, timed
from orchestrator.telegram_transport import LOCAL_MODE_TOKEN

logger = logging.getLogger("BridgeU.FunctionWorker")

WORKER_PREPARE_TIMEOUT_SECONDS = 180.0
WORKER_DRAIN_TIMEOUT_SECONDS = 120.0
MENU_SYNC_RETRY_INITIAL_SECONDS = 5.0
MENU_SYNC_RETRY_MAX_SECONDS = 60.0
# A forced reboot manifest carries prompts, never attachments. Every queued
# request is recorded: a truncated manifest silently drops work on the floor.
_REBOOT_RESUME_KEY = "reboot_resume_operation_id"


class FunctionWorkerStateError(RuntimeError):
    """An operation is invalid for the worker's current lifecycle phase."""


class _GenerationModuleFinder(GenerationModuleFinder):
    def __init__(self, *, generation_root, code_root, manifest):
        super().__init__(generation_root=generation_root, code_root=code_root,
                         manifest=manifest.to_dict())


class _WhatsAppMarker:
    def __init__(self, connected: bool) -> None:
        self._client = object() if connected else None


class WorkerSchedulerFacade:
    """Cached reads plus Core RPC for scheduler state owned outside the Worker."""

    def __init__(self, peer: JsonConnectionPeer, agent_name: str) -> None:
        self.peer = peer
        self.agent_name = agent_name
        self.snapshot: dict[str, Any] = {}

    def update(self, value: Mapping[str, Any] | None) -> None:
        self.snapshot = dict(value or {})

    def count_delayed_messages(self, agent_name: str) -> int:
        records = self.list_delayed_messages_now(agent_name)
        return len(records)

    def list_delayed_messages_now(self, agent_name: str) -> list[dict[str, Any]]:
        if str(agent_name) != self.agent_name:
            return []
        return [dict(item) for item in self.snapshot.get("delayed_messages", ())]

    async def list_delayed_messages(self, agent_name: str) -> list[dict[str, Any]]:
        result = await self.peer.request(
            "core.scheduler.list_delayed_messages",
            {"agent_name": str(agent_name)},
        )
        return [dict(item) for item in result or ()]

    async def schedule_delayed_message(
        self,
        *,
        agent_name: str,
        chat_id: int,
        prompt: str,
        delay_minutes: int,
        idempotency_key: str | None = None,
        request_metadata: Mapping[str, Any] | None = None,
        deliver_to_telegram: bool = True,
    ) -> dict[str, Any]:
        result = await self.peer.request(
            "core.scheduler.schedule_delayed_message",
            {
                "agent_name": agent_name,
                "chat_id": chat_id,
                "prompt": prompt,
                "delay_minutes": delay_minutes,
                "idempotency_key": idempotency_key,
                "request_metadata": (
                    dict(request_metadata) if request_metadata is not None else None
                ),
                "deliver_to_telegram": deliver_to_telegram,
            },
        )
        return dict(result or {})

    async def cancel_delayed_messages(
        self,
        agent_name: str,
        *,
        delay_ids: set[str] | list[str] | tuple[str, ...],
    ) -> list[dict[str, Any]]:
        result = await self.peer.request(
            "core.scheduler.cancel_delayed_messages",
            {
                "agent_name": str(agent_name),
                "delay_ids": sorted(str(item) for item in delay_ids),
            },
        )
        return [dict(item) for item in result or ()]

    def build_recovery_context(self, agent_name: str) -> str:
        if str(agent_name) != self.agent_name:
            return ""
        return str(self.snapshot.get("recovery_context") or "")


class WorkerServiceManagerFacade:
    """Worker control surface for shared Functions; legacy wire names stay stable."""

    def __init__(self, peer: JsonConnectionPeer) -> None:
        self.peer = peer
        self._api_gateway: dict[str, Any] = {
            "enabled": False,
            "running": False,
            "default_model": "",
            "default_model_catalogued": True,
            "available_models": [],
            "base_url": None,
            "port": None,
        }

    def update(self, value: Mapping[str, Any] | None) -> None:
        self._api_gateway = dict((value or {}).get("api_gateway") or {})

    def api_gateway_state_snapshot(self) -> dict[str, Any]:
        return dict(self._api_gateway)

    def api_gateway_status(self) -> dict[str, Any]:
        snapshot = self.api_gateway_state_snapshot()
        return {
            **snapshot,
            "enabled_flag": bool(snapshot.get("enabled")),
            "bind_host": (
                str(snapshot.get("base_url") or "")
                .removeprefix("http://")
                .split(":", 1)[0]
                or None
            ),
        }

    async def start_api_gateway_runtime(self) -> tuple[bool, str]:
        result = await self.peer.request("core.service.api_gateway.start", {})
        self.update({"api_gateway": result.get("snapshot") or {}})
        return bool(result["ok"]), str(result["message"])

    async def stop_api_gateway_runtime(self) -> tuple[bool, str]:
        result = await self.peer.request("core.service.api_gateway.stop", {})
        self.update({"api_gateway": result.get("snapshot") or {}})
        return bool(result["ok"]), str(result["message"])

    async def set_api_gateway_enabled(self, enabled: bool) -> tuple[bool, str]:
        if enabled:
            return await self.start_api_gateway_runtime()
        return await self.stop_api_gateway_runtime()

    async def set_api_gateway_default_model(self, model: str) -> tuple[bool, str]:
        result = await self.peer.request(
            "core.service.api_gateway.model",
            {"model": str(model)},
        )
        self.update({"api_gateway": result.get("snapshot") or {}})
        return bool(result["ok"]), str(result["message"])


class WorkerBackgroundJobManagerFacade:
    """Async JSON facade for the process-owned BackgroundJobManager."""

    def __init__(self, peer: JsonConnectionPeer) -> None:
        self.peer = peer

    @staticmethod
    def _record(value: Mapping[str, Any] | None):
        if value is None:
            return None
        from orchestrator.background_jobs import BackgroundJobRecord

        return BackgroundJobRecord(**dict(value))

    async def start_job(self, **kwargs: Any):
        result = await self.peer.request("core.background_jobs.start", kwargs)
        return self._record(result)

    async def get(self, job_id: str):
        result = await self.peer.request(
            "core.background_jobs.get",
            {"job_id": str(job_id)},
        )
        return self._record(result)

    async def list(
        self,
        *,
        agent: str | None = None,
        states: set[str] | None = None,
        limit: int = 50,
    ) -> list[Any]:
        result = await self.peer.request(
            "core.background_jobs.list",
            {
                "agent": agent,
                "states": sorted(states) if states else None,
                "limit": int(limit),
            },
        )
        return [self._record(item) for item in result or ()]

    async def tail(
        self,
        job_id: str,
        *,
        stream: str = "stdout",
        lines: int = 80,
    ) -> str:
        return str(
            await self.peer.request(
                "core.background_jobs.tail",
                {
                    "job_id": str(job_id),
                    "stream": str(stream),
                    "lines": int(lines),
                },
            )
        )

    async def cancel(
        self,
        job_id: str,
        *,
        grace_seconds: float = 2.0,
    ):
        result = await self.peer.request(
            "core.background_jobs.cancel",
            {
                "job_id": str(job_id),
                "grace_seconds": float(grace_seconds),
            },
        )
        return self._record(result)


def _registered_job_for(
    runtime: Any,
    kind: Any,
    job_id: str,
) -> dict[str, Any] | None:
    """This Worker's own definition of a scheduled job, or ``None``.

    The receiving boundary must not execute a job definition handed to it: it
    resolves the id against the registry this Agent owns and refuses anything
    whose owner is someone else.  Returning ``None`` is a refusal, never a
    fallback to the payload.
    """

    if not job_id:
        return None
    registry = getattr(runtime, "skill_manager", None)
    resolver = getattr(registry, "get_job", None)
    if not callable(resolver):
        return None
    try:
        job = resolver(str(kind or ""), job_id)
    except Exception:  # pragma: no cover - an unreadable registry is a refusal
        return None
    if not isinstance(job, Mapping):
        return None
    owner = str(getattr(runtime, "name", "") or "")
    if str(job.get("agent") or "") != owner:
        return None
    return dict(job)


class RemoteRuntimeReference:
    """Worker-side view of another Agent routed by the stable Core."""

    def __init__(
        self,
        peer: JsonConnectionPeer,
        metadata: Mapping[str, Any],
    ) -> None:
        self.peer = peer
        self.update(metadata)

    def update(self, metadata: Mapping[str, Any]) -> None:
        self.metadata = dict(metadata)
        self.name = str(self.metadata.get("name") or self.metadata.get("id") or "")
        self.startup_success = bool(self.metadata.get("startup_success", True))
        self.backend_ready = bool(self.metadata.get("online", True))
        self.telegram_connected = bool(self.metadata.get("telegram_connected", False))
        self.workspace_dir = Path(str(self.metadata.get("workspace_dir") or "."))
        self.session_id_dt = str(self.metadata.get("session_id") or "")
        active_backend = str(self.metadata.get("active_backend") or "unknown")
        self.config = SimpleNamespace(active_backend=active_backend)
        self.backend_manager = SimpleNamespace(active_backend=active_backend)
        org_id = self.metadata.get("org_id")
        self.org_id = None if org_id is None else str(org_id)

    def get_runtime_metadata(self) -> dict[str, Any]:
        return dict(self.metadata)

    def get_display_name(self) -> str:
        return str(self.metadata.get("display_name") or self.name)

    def get_agent_emoji(self) -> str:
        return str(self.metadata.get("emoji") or "🤖")

    def get_current_model(self) -> str:
        return str(self.metadata.get("model") or "unknown")

    def _primary_chat_id(self) -> int:
        return int(self.metadata.get("primary_chat_id") or 0)

    async def enqueue_api_text(
        self,
        text: str,
        source: str = "api",
        deliver_to_telegram: bool = True,
        *,
        chat_id: Any | None = None,
        request_metadata: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> str | None:
        result = await self.peer.request(
            "core.route.enqueue_api_text",
            {
                "agent_name": self.name,
                "text": text,
                "source": source,
                "deliver_to_telegram": bool(deliver_to_telegram),
                "chat_id": chat_id,
                "request_metadata": dict(request_metadata or {}),
                "idempotency_key": idempotency_key,
            },
        )
        return None if result is None else str(result)

    async def send_long_message(
        self,
        chat_id: int,
        text: str,
        request_id: str | None = None,
        purpose: str = "response",
        parse_mode: str | None = None,
        publication_key: str | None = None,
    ) -> tuple[float, int]:
        result = await self.peer.request(
            "core.route.send_long_message",
            {
                "agent_name": self.name,
                "chat_id": int(chat_id),
                "text": text,
                "request_id": request_id,
                "purpose": purpose,
                "parse_mode": parse_mode,
                **({"publication_key": publication_key} if publication_key else {}),
            },
        )
        values = list(result or (0.0, 0))
        return float(values[0]), int(values[1])

    async def _run_job_now(
        self,
        job: dict[str, Any],
        *,
        kind: str | None = None,
    ) -> tuple[bool, str]:
        """Run another Agent's job in *its* Worker, routed by the Core.

        A Worker holds a reference to its peers, not their runtimes, so a job
        owned by another Agent can only be started through the Core.  Routing
        it here keeps one path for the local and the remote case, and makes
        the dispatch result reportable instead of an AttributeError.
        """

        # Name the job; let the Core resolve what will actually run from the
        # Scheduler's registry.  Sending a definition would invite Core (or the
        # owning Worker) to trust text this side chose.
        result = await self.peer.request(
            "core.route.run_job",
            {
                "agent_name": self.name,
                "job_id": str(job.get("id") or ""),
                "kind": kind,
            },
        )
        values = list(result or (False, ""))
        if not values:
            return False, ""
        return bool(values[0]), str(values[1] if len(values) > 1 else "")

    async def set_command_menu(self, *, chat_id: int, locale: str) -> bool:
        return bool(
            await self.peer.request(
                "core.route.set_command_menu",
                {
                    "agent_name": self.name,
                    "chat_id": int(chat_id),
                    "locale": str(locale),
                },
            )
        )

    async def archive_hchat_reply(
        self,
        *,
        from_agent: str,
        from_instance: str = "",
        text: str,
        message_id: str = "",
    ) -> bool:
        """Store an HChat reply in the *owner's* Worker, routed by the Core.

        The reply belongs to the receiving Agent's session store, which lives
        in that Agent's Worker.  This side only holds a reference to it, so the
        write travels through the Core like every other cross-Worker call
        instead of assuming the owner's methods are local.
        """

        return bool(
            await self.peer.request(
                "core.route.archive_hchat_reply",
                {
                    "agent_name": self.name,
                    "from_agent": str(from_agent),
                    "from_instance": str(from_instance),
                    "text": str(text),
                    "message_id": str(message_id),
                },
            )
        )


class WorkerKernelFacade:
    """Narrow Core capability surface visible to functional Agent code."""

    is_function_worker_facade = True

    def __init__(
        self,
        *,
        peer: JsonConnectionPeer,
        paths: Any,
        global_cfg: Any,
        skill_manager: Any,
        agent_name: str,
        topology: Mapping[str, Any] | None = None,
    ) -> None:
        from orchestrator.config_admin import ConfigAdmin

        self.peer = peer
        self.paths = paths
        self.global_cfg = global_cfg
        self.global_config = global_cfg
        self.skill_manager = skill_manager
        self.agent_name = agent_name
        self.config_admin = ConfigAdmin(paths)
        self.scheduler = WorkerSchedulerFacade(peer, agent_name)
        self.service_manager = WorkerServiceManagerFacade(peer)
        self.background_job_manager = WorkerBackgroundJobManagerFacade(peer)
        self.runtimes: list[Any] = []
        self._runtime: Any | None = None
        self._remote_runtimes: dict[str, RemoteRuntimeReference] = {}
        self._startup_tasks: dict[str, object] = {}
        self._service_endpoints: dict[str, Any] = {}
        self._capabilities: dict[str, Any] = {}
        self.whatsapp: Any | None = None
        self.agent_directory: Any | None = None
        self._topology = dict(topology or {})

    @property
    def core_runtime_fingerprint(self):
        """Derive the Core receipt from authenticated PAO topology."""
        from orchestrator.runtime_contract import CORE_HOST_ROLE, RuntimeContractError
        raw = self._topology.get("core_runtime")
        if raw is None:
            return None
        observed = RuntimeFingerprint.from_mapping(raw)
        if observed.role != CORE_HOST_ROLE:
            raise RuntimeContractError("Topology Core runtime role mismatch")
        return observed

    def attach_runtime(self, runtime: Any) -> None:
        from orchestrator.agent_directory import AgentDirectory

        self._runtime = runtime
        self.agent_directory = AgentDirectory(
            self.paths.config_path,
            self.paths.bridge_home / "agent_capabilities.json",
            self.runtimes,
        )
        self.update_topology(self._topology)

    def update_topology(self, topology: Mapping[str, Any]) -> None:
        self._topology = dict(topology or {})
        self._service_endpoints = dict(
            self._topology.get("service_endpoints") or {}
        )
        self._capabilities = dict(self._topology.get("capabilities") or {})
        rows = {
            str(item.get("name") or item.get("id")): dict(item)
            for item in self._topology.get("runtimes", ())
            if isinstance(item, Mapping) and (item.get("name") or item.get("id"))
        }
        remote: dict[str, RemoteRuntimeReference] = {}
        for name, metadata in rows.items():
            if name == self.agent_name:
                continue
            reference = self._remote_runtimes.get(name)
            if reference is None:
                reference = RemoteRuntimeReference(self.peer, metadata)
            else:
                reference.update(metadata)
            remote[name] = reference
        self._remote_runtimes = remote
        views: list[Any] = []
        for name in rows:
            if name == self.agent_name and self._runtime is not None:
                views.append(self._runtime)
            elif name in remote:
                views.append(remote[name])
        if self._runtime is not None and self.agent_name not in rows:
            views.insert(0, self._runtime)
        self.runtimes[:] = views
        self._startup_tasks = {
            str(name): object()
            for name in self._topology.get("starting", ())
        }
        self.whatsapp = (
            _WhatsAppMarker(True)
            if bool(self._topology.get("whatsapp_connected"))
            else None
        )
        self.scheduler.update(self._topology.get("scheduler"))
        self.service_manager.update(self._topology.get("services"))
        if self.agent_directory is not None:
            self.agent_directory.runtimes = self.runtimes
            self.agent_directory.refresh()

    def resolve_service_endpoint(
        self,
        service: str,
        *,
        expected_instance: str | None = None,
    ) -> dict[str, Any]:
        endpoint = endpoint_from_snapshot(
            self._service_endpoints,
            service,
            expected_instance=(
                expected_instance
                or getattr(self.global_cfg, "instance_id", None)
                or "HASHI"
            ),
        )
        return endpoint.to_dict()

    def capability_status(self) -> dict[str, Any]:
        return dict(self._capabilities)

    def version_topology(self) -> dict[str, Any]:
        """Return the safe lifecycle facts broadcast by shared Functions."""

        return dict(self._topology)

    async def telegram_summary(self, owner_id: str, actor_id: int | None = None) -> dict[str, Any]:
        """One bounded read from the shared connector-status projection."""
        result = await self.peer.request(
            "core.telegram.summary", {"owner_id": str(owner_id), "actor_id": actor_id},
            timeout=1.0,
        )
        return dict(result) if isinstance(result, Mapping) else {"ok": False}

    async def agent_move_preflight(self, agent_name: str) -> dict[str, Any]:
        """Read only the cross-Agent state needed to guard a move."""

        result = await self.peer.request(
            "core.agent_move.preflight",
            {"agent_name": str(agent_name)},
        )
        return {
            "agent_name": str(result.get("agent_name") or agent_name),
            "busy": bool(result.get("busy", False)),
            "delayed_count": max(0, int(result.get("delayed_count") or 0)),
        }

    async def submit_agent_move(
        self,
        package_id: str,
        instances: Mapping[str, Any],
        *,
        origin: Mapping[str, Any] | None = None,
        locale: str | None = None,
    ) -> dict[str, Any]:
        """Hand terminal ownership to the persistent shared Functions manager."""

        result = await self.peer.request(
            "core.agent_move.submit",
            {
                "package_id": str(package_id),
                "instances": dict(instances),
                "origin": dict(origin or {}),
                "locale": str(locale or ""),
            },
        )
        return dict(result or {})

    async def agent_move_status(self, package_id: str) -> dict[str, Any] | None:
        result = await self.peer.request(
            "core.agent_move.status",
            {"package_id": str(package_id)},
        )
        return dict(result) if isinstance(result, Mapping) else None

    async def refresh_capability_status(self) -> dict[str, Any]:
        # The caller needs a live observation. Keep the catalogue on the
        # topology stream instead of caching a snapshot whose expiry goes stale.
        result = await self.peer.request("core.capability.status", {})
        return dict(result or {})

    async def invoke_capability(
        self,
        capability_kind: str,
        action: str,
        args: Mapping[str, Any] | None,
        *,
        task_id: str,
        request_id: str | None = None,
        authorization: str = "tool_registry",
        timeout_seconds: float = 60.0,
        lease_id: str | None = None,
    ) -> Any:
        return await self.peer.request(
            "core.capability.invoke",
            {
                "capability_kind": str(capability_kind),
                "action": str(action),
                "args": dict(args or {}),
                "task_id": str(task_id),
                "request_id": request_id,
                "authorization": str(authorization),
                "timeout_seconds": float(timeout_seconds),
                "lease_id": lease_id,
            },
            timeout=max(1.0, float(timeout_seconds) + 10.0),
        )

    async def acquire_capability_lease(
        self,
        capability_kind: str,
        *,
        action: str | None,
        task_id: str,
        window_id: str | None = None,
        ttl_seconds: float = 30.0,
    ) -> dict[str, Any]:
        result = await self.peer.request(
            "core.capability.acquire",
            {
                "capability_kind": str(capability_kind),
                "action": action,
                "task_id": str(task_id),
                "window_id": window_id,
                "ttl_seconds": float(ttl_seconds),
            },
        )
        return dict(result or {})

    async def handoff_capability_lease(
        self,
        source_lease_id: str,
        *,
        target_capability_kind: str,
        task_id: str,
        window_id: str | None = None,
    ) -> dict[str, Any]:
        result = await self.peer.request(
            "core.capability.handoff",
            {
                "source_lease_id": str(source_lease_id),
                "target_capability_kind": str(target_capability_kind),
                "task_id": str(task_id),
                "window_id": window_id,
            },
        )
        return dict(result or {})

    async def cancel_capability_task(self, task_id: str) -> int:
        return int(
            await self.peer.request(
                "core.capability.cancel",
                {"task_id": str(task_id)},
            )
        )

    async def release_capability_lease(
        self,
        lease_id: str,
        *,
        task_id: str,
    ) -> bool:
        return bool(
            await self.peer.request(
                "core.capability.release",
                {"lease_id": str(lease_id), "task_id": str(task_id)},
            )
        )

    def _runtime_map(self) -> dict[str, Any]:
        return {runtime.name: runtime for runtime in self.runtimes}

    def _notify_config_changed(self) -> None:
        try:
            asyncio.get_running_loop().create_task(
                self.peer.emit("core.config_changed", {"agent_name": self.agent_name})
            )
        except RuntimeError:
            pass

    def get_all_agents_raw(self) -> list[dict[str, Any]]:
        return self.config_admin.get_all_agents_raw()

    def configured_agent_names(self) -> list[str]:
        return self.config_admin.configured_agent_names()

    def get_startable_agent_names(self, exclude_name: str | None = None) -> list[str]:
        return self.config_admin.get_startable_agent_names(
            running=set(self._runtime_map()),
            starting=set(self._startup_tasks),
            exclude_name=exclude_name,
        )

    def set_agent_active(self, agent_name: str, active: bool) -> bool:
        result = self.config_admin.set_agent_active(agent_name, active)
        if result:
            self._notify_config_changed()
        return result

    def delete_agent_from_config(self, agent_name: str) -> bool:
        result = self.config_admin.delete_agent_from_config(agent_name)
        if result:
            self._notify_config_changed()
        return result

    def add_agent_to_config(
        self,
        agent_name: str,
        agent_cfg: dict | str | None = None,
        token: str | None = None,
    ) -> Any:
        result = self.config_admin.add_agent_to_config(agent_name, agent_cfg, token)
        if result is True or (isinstance(result, tuple) and result[0]):
            self._notify_config_changed()
        return result

    async def start_agent(self, agent_name: str) -> tuple[bool, str]:
        result = await self.peer.request(
            "core.start_agent",
            {"agent_name": str(agent_name), "requester": self.agent_name},
        )
        return bool(result[0]), str(result[1])

    async def stop_agent(
        self,
        agent_name: str,
        reason: str = "worker-command",
    ) -> tuple[bool, str]:
        result = await self.peer.request(
            "core.stop_agent",
            {
                "agent_name": str(agent_name),
                "reason": str(reason),
                "requester": self.agent_name,
            },
        )
        return bool(result[0]), str(result[1])

    async def request_telegram_disconnect(
        self,
        agent_name: str,
        *,
        owner_id: str,
    ) -> tuple[bool, str]:
        result = await self.peer.request(
            "core.telegram.disconnect",
            {"agent_name": str(agent_name), "owner_id": str(owner_id)},
        )
        return bool(result[0]), str(result[1])

    def request_restart(
        self,
        mode: str = "same",
        agent_name: str | None = None,
        agent_number: int | None = None,
    ) -> None:
        asyncio.get_running_loop().create_task(
            self.peer.emit(
                "core.restart_requested",
                {
                    "mode": str(mode),
                    "agent_name": agent_name or self.agent_name,
                    "agent_number": agent_number,
                },
            )
        )

    async def request_reboot(self, **request):
        return await self.peer.request("core.reboot.submit", request)

    async def reboot_status(self, **origin):
        return await self.peer.request("core.reboot.status", origin)

    async def request_remote_catch_up(
        self,
        *,
        owner_id: str,
        operation_id: str | None = None,
    ) -> dict:
        """Ask Core to bring this instance's Remote back onto the adopted code.

        The Worker cannot do it here: the Remote manager belongs to the shared
        runtime layer. /reboot already reaches it over this same audited
        channel, so the catch-up does too and the owner binding stays on Core.
        """

        result = await self.peer.request(
            "core.remote.catch_up",
            {"owner_id": str(owner_id), "operation_id": operation_id or None},
        )
        return result if isinstance(result, dict) else {}

    async def start_whatsapp_transport(
        self,
        persist_enabled: bool = True,
    ) -> tuple[bool, str]:
        result = await self.peer.request(
            "core.whatsapp.start",
            {"persist_enabled": bool(persist_enabled)},
        )
        return bool(result[0]), str(result[1])

    async def stop_whatsapp_transport(
        self,
        persist_enabled: bool = True,
    ) -> tuple[bool, str]:
        result = await self.peer.request(
            "core.whatsapp.stop",
            {"persist_enabled": bool(persist_enabled)},
        )
        return bool(result[0]), str(result[1])

    async def send_whatsapp_text(
        self,
        phone_number: str,
        text: str,
    ) -> tuple[bool, str]:
        result = await self.peer.request(
            "core.whatsapp.send",
            {"phone_number": str(phone_number), "text": str(text)},
        )
        return bool(result[0]), str(result[1])

    async def query_chief_of_staff(
        self,
        source_agent: str,
        question: str,
    ) -> dict[str, Any]:
        return dict(
            await self.peer.request(
                "core.cos.query",
                {
                    "source_agent": str(source_agent),
                    "question": str(question),
                },
                timeout=600.0,
            )
            or {}
        )


def _json_safe_backends(config: Any) -> list[dict[str, Any]]:
    """JSON-safe copy of the configured backends for instance services.

    The public metadata catalogue rewrites her-v2 rows for display; this raw
    view exists only so Core-side services (local model warm-up) can see the
    configured hli ``base_url``/``model`` pairs.  Anything not JSON-safe is
    dropped instead of breaking the metadata publication.
    """

    entries = getattr(config, "allowed_backends", None)
    if not isinstance(entries, (list, tuple)):
        return []
    safe: list[dict[str, Any]] = []
    for entry in entries:
        if isinstance(entry, dict):
            try:
                safe.append(json_value(entry, path="$.allowed_backends"))
            except FunctionWorkerProtocolError:
                continue
    return safe


class FunctionWorkerHost:
    def __init__(
        self,
        connection: Any,
        bootstrap: Mapping[str, Any],
    ) -> None:
        self.bootstrap = dict(bootstrap)
        self.agent_name = str(self.bootstrap.get("agent_name") or "")
        self.nonce = str(self.bootstrap.get("nonce") or "")
        self.code_root = Path(str(self.bootstrap["code_root"])).resolve()
        self.bridge_home = Path(str(self.bootstrap["bridge_home"])).resolve()
        self.generation_root = Path(
            str(self.bootstrap["generation_root"])
        ).resolve()
        self.expected_runtime = RuntimeFingerprint.from_mapping(
            self.bootstrap["runtime"]
        )
        self.manifest = SourceManifest.from_mapping(self.bootstrap["manifest"])
        self.peer = JsonConnectionPeer(
            connection,
            label=f"worker:{self.agent_name}:{os.getpid()}",
            request_handler=self.handle_request,
            event_handler=self.handle_event,
        )
        self.paths: Any | None = None
        self.runtime: Any | None = None
        self.facade: WorkerKernelFacade | None = None
        self.phase = "BOOTING"
        self.accepting = False
        self.started_at = datetime.now().astimezone().isoformat()
        self.started_wall_time = time.time()
        self.adopted_at: str | None = None
        self.was_telegram_connected = False
        self.connector_task: asyncio.Task[Any] | None = None
        self.connector_owner = False
        self.stop_event = asyncio.Event()
        self.audio_transcript_tasks: set[asyncio.Task[Any]] = set()
        self.legacy_reboot_bridge_task: asyncio.Task[Any] | None = None
        self.command_menu_task: asyncio.Task[Any] | None = None
        self.generation_finder: _GenerationModuleFinder | None = None
        self._resource_alert_listener: Any = None
        self._resource_metadata_publish_task: asyncio.Task[Any] | None = None
        self._peer_telegram_wake_tasks: set[asyncio.Task[Any]] = set()
        self._session_event_store_binding: tuple[Any, Any] | None = None
        self._session_event_emit_tasks: set[asyncio.Task[Any]] = set()

    @timed("worker.prepare")
    async def prepare(self) -> None:
        if not self.agent_name or not self.nonce:
            raise FunctionWorkerStateError("worker bootstrap identity is incomplete")
        if (
            int(self.bootstrap.get("protocol", -1))
            != FUNCTION_WORKER_PROTOCOL_VERSION
        ):
            raise FunctionWorkerStateError(
                "Function Worker bootstrap protocol does not match Core"
            )
        with span("worker.runtime_contract"):
            admitted = current_process_runtime()
            actual_runtime = (
                admitted_process_runtime_fingerprint(
                    admitted, code_root=self.code_root
                )
                if admitted is not None
                else enforce_runtime_contract(self.code_root)
            )
            compare_runtime_fingerprints(self.expected_runtime, actual_runtime)
            if actual_runtime.worker_protocol != FUNCTION_WORKER_PROTOCOL_VERSION:
                raise FunctionWorkerStateError(
                    "Function Worker protocol implementation does not match Core policy"
                )
            if actual_runtime.generation_schema != FUNCTION_GENERATION_SCHEMA_VERSION:
                raise FunctionWorkerStateError(
                    "Function generation schema implementation does not match Core policy"
                )
        with span("worker.import_runtime"):
            self._install_generation_import_paths()

            from orchestrator.config import ConfigManager
            from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
            from orchestrator.skill_manager import SkillManager

        with span("worker.load_config"):
            self.paths = build_bridge_paths(self.code_root, bridge_home=self.bridge_home, canonical_home=True)
            from orchestrator.agent_incarnation import ensure_agent_lifecycle_id

            ensure_agent_lifecycle_id(self.paths.config_path, self.agent_name)
            manager = ConfigManager(
                self.paths.config_path,
                self.paths.secrets_path,
                bridge_home=self.paths.bridge_home,
                code_root=self.paths.code_root,
            )
            global_cfg, agent_configs, secrets = manager.load()
            agent_cfg = next(
                (item for item in agent_configs if item.name == self.agent_name),
                None,
            )
            if agent_cfg is None:
                raise FunctionWorkerStateError(
                    f"Agent {self.agent_name!r} is not configured"
                )
        with span("worker.construct_runtime"):
            token = secrets.get(agent_cfg.telegram_token_key) or LOCAL_MODE_TOKEN
            skill_manager = SkillManager(self.paths.code_root, self.paths.tasks_path)
            runtime = FlexibleAgentRuntime(
                agent_cfg,
                global_cfg,
                token,
                secrets,
                skill_manager,
            )
        with span("worker.bind_runtime"):
            from orchestrator.execution_resources import execution_configuration
            execution_configuration(getattr(runtime.backend_manager, '_agents_json_global', None), agent_cfg.extra)
            facade = WorkerKernelFacade(
                peer=self.peer,
                paths=self.paths,
                global_cfg=global_cfg,
                skill_manager=skill_manager,
                agent_name=self.agent_name,
                topology=self.bootstrap.get("topology") or {},
            )
            runtime.orchestrator = facade
            runtime._runtime_fingerprint = self.expected_runtime
            runtime._worker_version_metadata = {
                "agent": self.agent_name,
                "pid": os.getpid(),
                "generation_id": self.manifest.generation_id,
                "started_at": self.started_at,
                "adopted_at": self.adopted_at,
                "phase": self.phase,
                "accepting": self.accepting,
            }
            facade.attach_runtime(runtime)
            runtime.agent_directory = facade.agent_directory
            runtime.bind_handlers()

        with span("worker.initialize_runtime"):
            initialized = await runtime.initialize()
        if not initialized:
            raise FunctionWorkerStateError(
                f"Backend initialization returned false for {self.agent_name!r}"
            )
        runtime.backend_ready = True
        self.runtime = runtime
        self.facade = facade
        self._bridge_request_completions(runtime)
        self.phase = "READY"
        with span("worker.publish_ready"):
            await self.peer.emit("worker.ready", self.metadata())

    def _install_generation_import_paths(self) -> None:
        """Install exact manifest routing without shadowing protected Core."""

        finder = _GenerationModuleFinder(
            generation_root=self.generation_root,
            code_root=self.code_root,
            manifest=self.manifest,
        )
        sys.meta_path.insert(0, finder)
        self.generation_finder = finder

    def _bridge_request_completions(self, runtime: Any) -> None:
        # The runtime remains the sole owner of queue/generation state.  Give
        # its lifecycle a narrow way to republish that live state through the
        # existing Worker metadata event whenever those values transition.
        runtime._publish_worker_metadata = self.publish_metadata
        original = runtime._notify_request_listeners

        async def notify(request_id: str, payload: dict) -> None:
            await original(request_id, payload)
            await self.peer.emit(
                "runtime.request_completed",
                {
                    "request_id": str(request_id),
                    "result": json_value(payload),
                },
            )
            await self.publish_metadata()

        runtime._notify_request_listeners = notify

    def _require_runtime(self) -> Any:
        if self.runtime is None:
            raise FunctionWorkerStateError("Agent runtime is not prepared")
        return self.runtime

    def _disarm_reboot_capture(self, runtime: Any, operation_id: str) -> dict[str, Any]:
        """Drop the capture of an operation that will not cut over."""
        if not operation_id:
            return {"disarmed": False, "operation_id": ""}
        reboot_capture.disarm(runtime, operation_id)
        return {"disarmed": True, "operation_id": operation_id}

    def _arm_reboot_capture(self, runtime: Any, operation_id: str) -> dict[str, Any]:
        """Let this operation's stop record exactly what it removes.

        Armed before ``/stop`` is sent: the record is written by the stop itself,
        at the point of removal, so no queue difference has to be interpreted
        afterwards.
        """
        capture = reboot_capture.arm(runtime, operation_id)
        return {
            "armed": True,
            "operation_id": capture.operation_id,
            "durable": capture.path is not None,
        }

    def _canonical_binding(
        self, runtime: Any, entry: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        """Owner, session generation and delivery route from the frozen records.

        The captured payload only holds what the stop could see. The canonical
        Session/Run rows say who the work belongs to and which context
        generation it was accepted in, so a resumed item is either re-admitted
        with its real binding or reported instead of being migrated silently.
        """
        binding: dict[str, Any] = {}
        request_id = str(entry.get("request_id") or "").strip()
        session_id = str(entry.get("session_id") or "").strip()
        agent_id = str(getattr(runtime, "name", "") or "")
        store = getattr(runtime, "session_store", None)
        if store is None:
            return binding, None
        run: dict[str, Any] = {}
        if request_id:
            try:
                run = dict(
                    store.get_run_by_request(request_id, agent_id=agent_id) or {}
                )
            except Exception:
                run = {}
        if run:
            state = str(run.get("state") or "")
            if state in {"completed", "failed"}:
                # It finished on its own during the stop: never run it again.
                return binding, "already_finished"
            session_id = str(run.get("session_id") or session_id)
            try:
                generation = int(run.get("context_generation") or 0)
            except (TypeError, ValueError):
                generation = 0
            if generation:
                binding["session_context_generation"] = generation
            route = run.get("delivery_route")
            destination = None
            if isinstance(route, Mapping):
                primary = route.get("primary")
                destination = primary if isinstance(primary, Mapping) else route
            if isinstance(destination, Mapping):
                # Admission rebuilds the delivery route from the accepted source
                # channel, so hand it that channel rather than a frozen route
                # object it would replace. Connector checks still apply.
                surface = str(destination.get("surface") or "").strip()
                channel_key = str(destination.get("channel_key") or "").strip()
                if surface and surface != "unknown":
                    binding["session_surface"] = surface
                if channel_key:
                    binding["session_channel_key"] = channel_key
        if not session_id:
            return binding, None
        binding["session_id"] = session_id
        session: dict[str, Any] = {}
        try:
            session = dict(store.get_session(session_id, agent_id=agent_id) or {})
        except Exception:
            session = {}
        if session:
            owner = str(session.get("owner_id") or "")
            if owner:
                binding["owner_id"] = owner
            try:
                current = int(session.get("context_generation") or 0)
            except (TypeError, ValueError):
                current = 0
            expected = int(binding.get("session_context_generation") or 0)
            if current and expected and current != expected:
                # The session started a fresh context after this work was
                # accepted; submitting it here would silently migrate it.
                return binding, "context_generation_changed"
        return binding, None

    @staticmethod
    def _resume_metadata(
        entry: Mapping[str, Any],
        binding: Mapping[str, Any],
        *,
        stop_epoch: int,
        operation_id: str,
    ) -> dict[str, Any]:
        """Metadata for a re-admission this operation is explicitly allowed to make."""
        metadata = dict(entry.get("request_metadata") or {})
        # The canonical binding wins: it is the record the turn was accepted with.
        metadata.update(dict(binding))
        for captured in ("owner_id", "session_surface", "session_channel_key"):
            value = entry.get(captured)
            if value and not metadata.get(captured):
                metadata[captured] = value
        session_id = str(
            entry.get("session_id") or metadata.get("session_id") or ""
        ).strip()
        if session_id:
            metadata["session_id"] = session_id
        if "session_context_generation" not in metadata:
            try:
                captured_generation = int(entry.get("context_generation") or 0)
            except (TypeError, ValueError):
                captured_generation = 0
            if captured_generation:
                metadata["session_context_generation"] = captured_generation
        # The stop that produced this record advanced the durable fence, so the
        # captured epoch is stale by construction. This operation re-admits its
        # own captured work against the current epoch; every other request keeps
        # meeting the unchanged fence.
        metadata["agent_stop_epoch"] = int(stop_epoch)
        metadata[_REBOOT_RESUME_KEY] = operation_id
        return metadata

    @staticmethod
    def _resume_idempotency_key(operation_id: str, marker: str) -> str:
        """One original request keeps one key, whether it was queued or a turn."""
        return f"reboot-resume:{operation_id}:{marker}"

    @staticmethod
    def _admission_kwargs(
        entry: Mapping[str, Any], metadata: Mapping[str, Any]
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            key: entry[key]
            for key in (
                "chat_id",
                "prompt",
                "source",
                "summary",
                "silent",
                "is_retry",
                "deliver_to_telegram",
                "skip_memory_injection",
                "habit_learning_eligible",
                "skill_id",
                "scheduler_context",
                "request_content",
            )
            if key in entry
        }
        kwargs.setdefault("source", "reboot_force")
        kwargs.setdefault("summary", "")
        kwargs["request_metadata"] = dict(metadata)
        return kwargs

    async def _resume_after_reboot(
        self, runtime: Any, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Re-admit exactly the work this operation's stop removed.

        Nothing is rediscovered from history: every item carries the identity the
        manifest recorded before the destructive stop, and an item only counts as
        restored once admission returns a real request id.
        """
        from orchestrator import runtime_pending
        from orchestrator.agent_stop_fence import current_runtime_epoch

        operation_id = str(params.get("operation_id") or "")
        # The stop this record belongs to is over; later stops must not write
        # into it.
        reboot_capture.disarm(runtime)
        stop_epoch = current_runtime_epoch(runtime)
        pending = [
            dict(item)
            for item in (params.get("pending") or ())
            if isinstance(item, Mapping)
        ]
        interrupted = [
            dict(item)
            for item in (params.get("interrupted") or ())
            if isinstance(item, Mapping)
        ]
        queued_ids = {
            str(getattr(item, "request_id", "") or "")
            for item in runtime_pending.ready_items(runtime)
        }

        unconfirmed: list[dict[str, Any]] = []
        # One original request is handed back once, whether it was queued work or
        # the turn the stop interrupted.
        handled: set[str] = set()

        pending_resumed = 0
        for entry in pending:
            request_id = str(entry.get("request_id") or "")
            marker = request_id or f"pending:{str(entry.get('prompt') or '')[:80]}"
            if request_id and request_id in queued_ids:
                # It survived the stop: re-queueing it would run it twice.
                continue
            if marker in handled:
                continue
            handled.add(marker)
            binding, conflict = self._canonical_binding(runtime, entry)
            if conflict:
                unconfirmed.append(
                    {"kind": "pending", "entry": entry, "reason": conflict}
                )
                continue
            metadata = self._resume_metadata(
                entry, binding, stop_epoch=stop_epoch, operation_id=operation_id
            )
            kwargs = self._admission_kwargs(entry, metadata)
            receipt = None
            try:
                receipt = await runtime.enqueue_request(
                    **kwargs,
                    idempotency_key=self._resume_idempotency_key(
                        operation_id, marker
                    ),
                )
            except Exception:
                logger.warning(
                    "Captured request could not be resumed for %s", self.agent_name
                )
            if not receipt:
                unconfirmed.append({"kind": "pending", "entry": entry})
                continue
            pending_resumed += 1

        turns_resumed = 0
        for payload in interrupted:
            request_id = str(payload.get("request_id") or "")
            marker = request_id or "turn:{0}:{1}".format(
                str(payload.get("session_id") or ""),
                str(payload.get("prompt") or "")[:80],
            )
            if marker in handled:
                continue
            handled.add(marker)
            chat_id = payload.get("chat_id")
            prompt = str(payload.get("prompt") or "")
            if chat_id is None or not prompt:
                unconfirmed.append({"kind": "turn", "entry": payload})
                continue
            binding, conflict = self._canonical_binding(runtime, payload)
            if conflict:
                unconfirmed.append(
                    {"kind": "turn", "entry": payload, "reason": conflict}
                )
                continue
            metadata = self._resume_metadata(
                payload, binding, stop_epoch=stop_epoch, operation_id=operation_id
            )
            metadata["resumed_interrupted_task"] = dict(payload)
            receipt = None
            try:
                receipt = await runtime.enqueue_request(
                    int(chat_id),
                    prompt,
                    str(payload.get("source") or "reboot_force"),
                    str(payload.get("summary") or "Resumed after reboot"),
                    request_metadata=metadata,
                    request_content=payload.get("request_content") or None,
                    idempotency_key=self._resume_idempotency_key(
                        operation_id, marker
                    ),
                )
            except Exception:
                logger.warning(
                    "Interrupted turn could not be resumed for %s", self.agent_name
                )
            if not receipt:
                unconfirmed.append({"kind": "turn", "entry": payload})
                continue
            turns_resumed += 1

        # Delayed messages are owned by Core's Scheduler, not by the Worker, so
        # this Agent only re-admits queue entries and interrupted turns.
        return {
            "pending_resumed": pending_resumed,
            "pending_total": len(pending),
            "turns_resumed": turns_resumed,
            "turn_resumed": turns_resumed > 0,
            "turns_total": len(interrupted),
            "unconfirmed": unconfirmed,
        }

    def metadata(self) -> dict[str, Any]:
        runtime = self._require_runtime()
        from orchestrator.agent_incarnation import lifecycle_id_from_config
        from orchestrator.runtime_transfer import transfer_redirect_snapshot
        from orchestrator.telegram_delivery_failover import telegram_bot_fingerprint
        from orchestrator.runtime_execution import queue_reasons
        from orchestrator.telegram_access import SCOPED_ACCESS_PROTOCOL_VERSION

        result = dict(runtime.get_runtime_metadata())
        agent_mode = str(
            getattr(getattr(runtime, "backend_manager", None), "agent_mode", "")
            or ""
        ).strip().lower()
        if agent_mode:
            result["mode"] = agent_mode
        command_registry_notices: list[dict[str, Any]] = []
        try:
            from orchestrator.admin_local_testing import supported_commands

            commands = supported_commands(runtime)
        except Exception:
            commands = []
        # ``commands`` is the handler registry, which other callers keep using
        # as-is.  The Core's command catalog needs the extra step: the subset
        # this Agent's own policy still allows, evaluated here where the policy
        # actually lives.  ``None`` means "no policy to evaluate", not "deny".
        try:
            from orchestrator.admin_local_testing import allowed_commands

            allowed = allowed_commands(runtime)
        except Exception:
            allowed = None
        try:
            from orchestrator.command_registry import runtime_registry_notices

            command_registry_notices = runtime_registry_notices()
        except Exception:
            command_registry_notices = []
        native_audio: dict[str, bool] = {}
        manager = getattr(runtime, "voice_manager", None)
        native_enabled = getattr(manager, "native_audio_enabled", None)
        for terminal in ("session-api", "workbench", "browser", "telegram"):
            try:
                enabled = bool(native_enabled(terminal))
            except (TypeError, AttributeError):
                enabled = False
            if enabled:
                try:
                    from orchestrator.runtime_media import (
                        _backend_supports_native_audio_chat,
                    )

                    backend = getattr(
                        getattr(runtime, "backend_manager", None),
                        "current_backend",
                        None,
                    )
                    enabled = bool(
                        _backend_supports_native_audio_chat(
                            runtime,
                            backend,
                            terminal=terminal,
                        )
                    )
                except Exception:
                    enabled = False
            native_audio[terminal] = enabled
        result.update(
            {
                "startup_success": bool(runtime.startup_success),
                "backend_ready": bool(runtime.backend_ready),
                "telegram_async_connectors": True,
                "telegram_connected": bool(runtime.telegram_connected),
                # Only application preparation owns outbound readiness. Receiver
                # connectivity arrives independently over worker.telegram_status.
                "telegram_outbound_connected": bool(
                    runtime.telegram_connected
                    and getattr(getattr(runtime, "app", None), "running", False)
                ),
                "telegram_connector_attempts": int(
                    getattr(runtime, "_telegram_connector_attempts", 0) or 0
                ),
                "telegram_connector_permanent_failure": getattr(
                    runtime, "_telegram_connector_permanent_failure", None
                ),
                "telegram_ingress_connected": bool(
                    getattr(runtime, "telegram_ingress_connected", False)
                ),
                "primary_chat_id": int(runtime._primary_chat_id()),
                "media_dir": str(runtime.media_dir),
                "transcript_log_path": str(runtime.transcript_log_path),
                "core_transcript_log_path": str(runtime.core_transcript_log_path),
                "session_id": str(runtime.session_id_dt),
                "worker_pid": os.getpid(),
                "worker_protocol": FUNCTION_WORKER_PROTOCOL_VERSION,
                "telegram_scoped_access_protocol": SCOPED_ACCESS_PROTOCOL_VERSION,
                "parked_topic_guarded_writes": callable(
                    getattr(getattr(runtime, "parked_topics", None), "delete_if_unchanged", None)
                ),
                "workzone_revisioned_profile": all(
                    callable(getattr(getattr(runtime, "session_store", None), name, None))
                    for name in ("get_agent_workzone_set", "set_agent_workzone_slot", "delete_agent_workzone_slot")
                ) and callable(getattr(runtime, "_sync_workzone_to_backend_config", None)),
                "worker_nonce": self.nonce,
                "worker_phase": self.phase,
                "worker_accepting": self.accepting,
                "worker_started_at": self.started_at,
                "resource_health": self._resource_health_snapshot(),
                "worker_adopted_at": self.adopted_at,
                "generation_id": self.manifest.generation_id,
                "generation_module_count": len(self.manifest.entries),
                "runtime_id": self.expected_runtime.runtime_id,
                "safe_voice_enabled": bool(
                    getattr(runtime, "_safevoice_enabled", False)
                ),
                "native_audio": native_audio,
                "native_voice_policy": dict(
                    getattr(manager, "native_policy", {}) or {}
                ),
                "tui_voice_state": (
                    runtime.tui_voice_state()
                    if callable(getattr(runtime, "tui_voice_state", None))
                    else {"profile": None, "profiles": []}
                ),
                "supported_commands": commands,
                "available_commands": allowed,
                "command_registry_notices": command_registry_notices,
                "active_transfer": bool(runtime.has_active_transfer()),
                "transfer_redirect": transfer_redirect_snapshot(runtime),
                "is_generating": bool(runtime.is_generating),
                "queue_depth": len(queue_reasons(runtime)),
                "execution_queue_reasons": queue_reasons(runtime),
                "detached_request_count": len(
                    getattr(runtime, "_background_request_ids", set())
                ),
                "agent_stop_epoch": int(
                    getattr(runtime, "_agent_stop_epoch", 0) or 0
                ),
                "current_request_meta": self._current_request_metadata(runtime),
                "org_id": getattr(runtime, "org_id", None),
                "agent_lifecycle_id": lifecycle_id_from_config(runtime.config),
                "telegram_bot_fingerprint": telegram_bot_fingerprint(
                    getattr(runtime, "token", None)
                ),
                "telegram_token_key": str(
                    getattr(runtime.config, "telegram_token_key", runtime.name)
                ),
                # Raw configured backends: the public catalogue above hides
                # her-v2 provider details, but instance-wide services (local
                # model warm-up) need the configured hli base_url/model pairs.
                "allowed_backends": _json_safe_backends(runtime.config),
            }
        )
        return json_value(result)

    @staticmethod
    def _current_request_metadata(runtime: Any) -> dict[str, Any]:
        raw = getattr(runtime, "current_request_meta", None)
        if not isinstance(raw, Mapping):
            return {}
        allowed = {
            "request_id",
            "chat_id",
            "source",
            "summary",
            "session_id",
            "run_id",
            "agent_stop_epoch",
        }
        return {
            str(key): value
            for key, value in raw.items()
            if key in allowed
            and (value is None or isinstance(value, (str, int, float, bool)))
        }

    async def emit_metadata(self) -> None:
        await self.peer.emit("worker.metadata", self.metadata())

    async def publish_metadata(self) -> None:
        """Best-effort lifecycle publication over the existing metadata event."""

        try:
            await self.emit_metadata()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Worker metadata publication dropped for %s: %s: %s",
                self.agent_name,
                type(exc).__name__,
                exc,
            )

    async def _sync_telegram_command_menus(self, runtime: Any) -> None:
        """Retry presentation setup without demoting a connected Telegram Worker."""

        from orchestrator.runtime_command_binding import (
            register_flexible_bot_commands,
        )
        from orchestrator.telegram_delivery_errors import (
            classify_telegram_delivery_error,
        )

        delay = MENU_SYNC_RETRY_INITIAL_SECONDS
        attempt = 0
        while True:
            attempt += 1
            try:
                await register_flexible_bot_commands(runtime)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failure = classify_telegram_delivery_error(exc)
                wait = max(delay, failure.retry_after_s or 0)
                logger.warning(
                    "Telegram command menu sync failed for %s: attempt=%s "
                    "code=%s error_type=%s retry_after_s=%s next_attempt_s=%s",
                    self.agent_name,
                    attempt,
                    failure.code,
                    failure.error_type,
                    failure.retry_after_s,
                    None if failure.permanent else wait,
                )
                if failure.permanent:
                    return
                await asyncio.sleep(wait)
                delay = min(delay * 2, MENU_SYNC_RETRY_MAX_SECONDS)
            else:
                if attempt > 1:
                    logger.info(
                        "Telegram command menu sync recovered for %s after %s attempts",
                        self.agent_name,
                        attempt,
                    )
                return

    async def _reset_telegram_application(self, runtime) -> None:
        """Reset partial PTB initialization before the next background attempt."""
        if getattr(runtime.app, "running", False):
            await asyncio.wait_for(runtime.app.stop(), timeout=5)
        await asyncio.wait_for(runtime.app.shutdown(), timeout=5)
        # Application.shutdown skips a partially initialized Application.
        bot = getattr(runtime.app, "bot", None)
        if bot is not None:
            await asyncio.wait_for(bot.shutdown(), timeout=5)
        self._telegram_cleanup_required = False

    @staticmethod
    def _resource_health_snapshot() -> dict[str, Any]:
        from orchestrator.frontend_database import database_work_health_snapshot

        return database_work_health_snapshot()

    async def _prepare_telegram_application(self) -> bool:
        """Validate and start handlers; Core alone owns long polling."""

        runtime = self._require_runtime()
        if runtime.token == LOCAL_MODE_TOKEN:
            runtime.telegram_connected = False
            return False
        try:
            if getattr(self, "_telegram_cleanup_required", False):
                await self._reset_telegram_application(runtime)
            if not getattr(runtime.app, "running", False):
                await runtime.app.initialize()
                await runtime.app.start()
            else:
                # Reconnect a previously started application only after an
                # actual successful API request, not a cached Bot identity.
                await runtime.app.bot.get_me()
            from orchestrator.telegram_freshness_gate import restore_telegram_confirmation_state
            from orchestrator.frontend_incremental_delivery import (
                notify_incremental_telegram_delivery,
            )

            await restore_telegram_confirmation_state(runtime)
            runtime.telegram_connected = True
            notify_incremental_telegram_delivery(runtime)
            self.command_menu_task = asyncio.create_task(
                self._sync_telegram_command_menus(runtime),
                name=f"telegram-command-menu:{self.agent_name}",
            )
            return True
        except asyncio.CancelledError:
            # Quiesce fences effects immediately. The retiring runtime owns
            # potentially slow client cleanup; local cutover never awaits it.
            runtime.telegram_connected = False
            self._telegram_cleanup_required = True
            raise
        except Exception:
            runtime.telegram_connected = False
            self._telegram_cleanup_required = True
            try:
                await self._reset_telegram_application(runtime)
            except Exception:
                logger.warning("Telegram client cleanup deferred for %s", self.agent_name)
            raise

    def _start_connector_task(self) -> None:
        from orchestrator.telegram_worker_lifecycle import start_connector_task
        start_connector_task(self)

    async def _cancel_connector_tasks(self) -> None:
        from orchestrator.telegram_worker_lifecycle import cancel_connector_tasks
        await cancel_connector_tasks(self)

    async def _reconcile_interrupted_session_runs(self, runtime: Any) -> list[dict]:
        """Fence only this Worker's Agent Runs before accepting new work."""

        # This Worker is the sole executor for its Agent.  Before it accepts a
        # new request, fence durable queued/running Runs left by the previous
        # Worker process.  The Agent filter is essential: another Agent's live
        # Worker may be serving the same Session database concurrently.
        from orchestrator import agent_stop_fence, runtime_session

        session_store = runtime_session.ensure_store(runtime)
        user_stopped_at = None
        user_stop_request_id = None
        fence_store = agent_stop_fence.store_for_runtime(runtime)
        if fence_store is not None:
            fence = fence_store.current(self.agent_name)
            if fence.reason == "user_stop" and fence.stopped_at:
                user_stopped_at = fence.stopped_at
                user_stop_request_id = fence.request_id or None
        reconciled = await asyncio.to_thread(
            session_store.reconcile_incomplete_runs,
            agent_id=self.agent_name,
            user_stopped_at=user_stopped_at,
            user_stop_request_id=user_stop_request_id,
        )
        if reconciled:
            logger.warning(
                "Reconciled %s interrupted Session Run(s) before activating "
                "Function Worker %s pid=%s",
                len(reconciled),
                self.agent_name,
                os.getpid(),
            )
        return list(reconciled)

    def _schedule_peer_telegram_wake(self, target_agent_id: str) -> None:
        target = str(target_agent_id or "").strip().lower()
        if not target or target == self.agent_name.lower() or self.phase in {"STOPPING", "STOPPED"}:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        async def _emit() -> None:
            try:
                await self.peer.emit(
                    "worker.telegram_delivery_wake",
                    {"agent_id": target},
                )
            except Exception:
                pass
        task = loop.create_task(_emit(), name=f"worker-tg-wake:{target}")
        self._peer_telegram_wake_tasks.add(task)
        task.add_done_callback(self._peer_telegram_wake_tasks.discard)

    def _install_resource_alert_bridge(self) -> None:
        from orchestrator import frontend_database

        self._remove_resource_alert_bridge()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _schedule_publish() -> None:
            if self.phase in {"STOPPING", "STOPPED"} or self.runtime is None:
                return
            pending = self._resource_metadata_publish_task
            if isinstance(pending, asyncio.Task) and not pending.done():
                return
            self._resource_metadata_publish_task = loop.create_task(
                self.publish_metadata(),
                name=f"worker-resource-health:{self.agent_name}",
            )

        def _on_alert_change(_alerts: list[dict[str, Any]]) -> None:
            if loop.is_closed():
                return
            try:
                loop.call_soon_threadsafe(_schedule_publish)
            except RuntimeError:
                pass

        frontend_database.register_resource_alert_listener(_on_alert_change)
        self._resource_alert_listener = _on_alert_change

    def _remove_resource_alert_bridge(self) -> None:
        listener = getattr(self, "_resource_alert_listener", None)
        if listener is not None:
            from orchestrator import frontend_database

            frontend_database.unregister_resource_alert_listener(listener)
            self._resource_alert_listener = None
        pending = getattr(self, "_resource_metadata_publish_task", None)
        if isinstance(pending, asyncio.Task) and not pending.done():
            pending.cancel()
        self._resource_metadata_publish_task = None

    def _install_session_event_bridge(self, runtime: Any) -> None:
        self._remove_session_event_bridge()
        try:
            from orchestrator.runtime_session import ensure_store

            store = ensure_store(runtime)
            loop = asyncio.get_running_loop()
        except Exception:
            return
        register = getattr(store, "register_session_change_listener", None)
        if not callable(register):
            return

        def _schedule_emit(
            agent_id: str, session_id: str, kind: str, run_id: str | None
        ) -> None:
            if self.phase in {"STOPPING", "STOPPED"}:
                return

            async def _emit() -> None:
                try:
                    await self.peer.emit(
                        "worker.session_event",
                        {
                            "agent_id": agent_id,
                            "session_id": session_id,
                            "kind": kind,
                            "run_id": run_id,
                        },
                    )
                except Exception:
                    pass

            task = loop.create_task(_emit(), name=f"worker-session-event:{kind}")
            self._session_event_emit_tasks.add(task)
            task.add_done_callback(self._session_event_emit_tasks.discard)

        def _on_session_change(
            agent_id: str, session_id: str, kind: str, run_id: str | None
        ) -> None:
            if loop.is_closed():
                return
            try:
                loop.call_soon_threadsafe(
                    _schedule_emit, agent_id, session_id, kind, run_id
                )
            except RuntimeError:
                pass

        register(_on_session_change)
        self._session_event_store_binding = (store, _on_session_change)

    def _remove_session_event_bridge(self) -> None:
        binding = getattr(self, "_session_event_store_binding", None)
        if isinstance(binding, tuple) and len(binding) == 2:
            store, listener = binding
            unregister = getattr(store, "unregister_session_change_listener", None)
            if callable(unregister):
                try:
                    unregister(listener)
                except Exception:
                    pass
        self._session_event_store_binding = None
        for task in tuple(getattr(self, "_session_event_emit_tasks", ())):
            task.cancel()

    @timed("worker.activate")
    async def activate(self) -> dict[str, Any]:
        if self.phase != "READY":
            raise FunctionWorkerStateError(
                f"activate requires READY, current phase={self.phase}"
            )
        runtime = self._require_runtime()
        self.phase = "ACTIVATING"
        await self._reconcile_interrupted_session_runs(runtime)
        # External connectors start only after the stable route is committed.
        runtime.telegram_connected = False
        runtime._telegram_reconnect = self._start_connector_task
        runtime.startup_success = True
        if hasattr(runtime, "prepare_post_start_state"):
            runtime.prepare_post_start_state()
        from orchestrator.frontend_incremental_delivery import (
            bind_telegram_delivery_wakeup,
        )

        bind_telegram_delivery_wakeup(
            runtime, peer_notifier=self._schedule_peer_telegram_wake
        )
        self._install_resource_alert_bridge()
        self._install_session_event_bridge(runtime)
        runtime.process_task = asyncio.create_task(
            runtime.process_queue(),
            name=f"queue-{runtime.name}",
        )
        self.accepting = True
        self.phase = "ACTIVE"
        self.adopted_at = datetime.now().astimezone().isoformat()
        runtime._worker_version_metadata.update(
            adopted_at=self.adopted_at,
            phase=self.phase,
            accepting=True,
        )
        await self.emit_metadata()
        self._start_legacy_reboot_bridge()
        return {
            "ok": True,
            "local_mode": not bool(runtime.telegram_connected),
            "metadata": self.metadata(),
        }

    def _start_legacy_reboot_bridge(self) -> None:
        """Let one new Worker bootstrap legacy broad reboot into shared adoption."""

        if self.legacy_reboot_bridge_task is not None:
            return
        topology = self.facade.version_topology() if self.facade is not None else {}
        shared = topology.get("shared_functions") or {}
        try:
            shared_pid = int(shared.get("pid") or 0)
        except (TypeError, ValueError):
            shared_pid = 0
        shared_generation = str(shared.get("generation_id") or "")

        async def run() -> None:
            try:
                await bridge_legacy_broad_reboot(
                    self.bridge_home,
                    agent_name=self.agent_name,
                    worker_pid=os.getpid(),
                    generation_id=self.manifest.generation_id,
                    shared_pid=shared_pid,
                    shared_generation_id=shared_generation,
                    worker_started_at=self.started_wall_time,
                    stop_event=self.stop_event,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Legacy broad reboot bridge failed for %s", self.agent_name
                )

        self.legacy_reboot_bridge_task = asyncio.create_task(
            run(), name=f"legacy-reboot-bridge:{self.agent_name}"
        )

    async def quiesce(self, timeout: float) -> dict[str, Any]:
        if self.phase != "ACTIVE":
            raise FunctionWorkerStateError(
                f"quiesce requires ACTIVE, current phase={self.phase}"
            )
        runtime = self._require_runtime()
        self.phase = "DRAINING"
        self.accepting = False
        self.was_telegram_connected = bool(runtime.telegram_connected)
        runtime.telegram_connected = False
        await self._cancel_connector_tasks()
        runtime_background_status.cancel_for_quiesce(runtime)
        # Let cooperative optional tasks settle without waiting for a Provider.
        await asyncio.sleep(0)
        deadline = time.monotonic() + max(0.1, float(timeout))
        while True:
            active_background = any(
                not task.done()
                for task in getattr(runtime, "_background_tasks", ())
            )
            if (
                runtime.queue.empty()
                and not bool(runtime.is_generating)
                and not active_background
            ):
                break
            if time.monotonic() >= deadline:
                await self.resume()
                raise TimeoutError(
                    f"Agent {self.agent_name!r} did not drain within {timeout:.1f}s"
                )
            await asyncio.sleep(0.05)
        persist = getattr(runtime, "_persist_transfer_state", None)
        if callable(persist):
            persist()
        self.phase = "QUIESCED"
        await self.emit_metadata()
        return {"ok": True, "metadata": self.metadata()}

    async def resume(self) -> dict[str, Any]:
        if self.phase not in {"DRAINING", "QUIESCED"}:
            raise FunctionWorkerStateError(
                f"resume requires DRAINING or QUIESCED, current phase={self.phase}"
            )
        runtime = self._require_runtime()
        runtime._persona_background_status_paused = False
        if self.was_telegram_connected:
            runtime.telegram_connected = True
            from orchestrator.frontend_incremental_delivery import (
                notify_incremental_telegram_delivery,
            )

            notify_incremental_telegram_delivery(runtime)
        self.accepting = True
        self.phase = "ACTIVE"
        if getattr(self, "connector_owner", False):
            self._start_connector_task()
        await self.emit_metadata()
        return {"ok": True, "metadata": self.metadata()}

    async def shutdown(self) -> dict[str, Any]:
        if self.phase in {"STOPPING", "STOPPED"}:
            return {"ok": True}
        self.phase = "STOPPING"
        self.accepting = False
        self._remove_resource_alert_bridge()
        self._remove_session_event_bridge()
        for task in tuple(getattr(self, "_peer_telegram_wake_tasks", ())):
            task.cancel()
        await self._cancel_connector_tasks()
        command_menu_task = getattr(self, "command_menu_task", None)
        if command_menu_task is not None:
            command_menu_task.cancel()
            await asyncio.gather(command_menu_task, return_exceptions=True)
            self.command_menu_task = None
        if self.legacy_reboot_bridge_task is not None:
            self.legacy_reboot_bridge_task.cancel()
            await asyncio.gather(
                self.legacy_reboot_bridge_task, return_exceptions=True
            )
            self.legacy_reboot_bridge_task = None
        runtime = self.runtime
        if runtime is not None:
            process_task = getattr(runtime, "process_task", None)
            if process_task is not None:
                process_task.cancel()
            try:
                await asyncio.wait_for(runtime.shutdown(), timeout=20.0)
            except asyncio.TimeoutError:
                logger.warning("Worker shutdown timed out for %s", self.agent_name)
            except Exception as exc:
                logger.warning(
                    "Worker shutdown warning for %s: %s: %s",
                    self.agent_name,
                    type(exc).__name__,
                    exc,
                )
        for task in tuple(self.audio_transcript_tasks):
            task.cancel()
        if self.audio_transcript_tasks:
            await asyncio.gather(*self.audio_transcript_tasks, return_exceptions=True)
        self.phase = "STOPPED"
        asyncio.get_running_loop().call_later(0.1, self.stop_event.set)
        return {"ok": True}

    async def handle_event(self, event: str, payload: dict[str, Any]) -> None:
        if event == "core.topology":
            if self.facade is not None:
                self.facade.update_topology(payload)
            return
        if event == "core.telegram_delivery_wake":
            if self.runtime is not None:
                from orchestrator.frontend_incremental_delivery import (
                    notify_incremental_telegram_delivery,
                )

                notify_incremental_telegram_delivery(self.runtime)
            return
        raise FunctionWorkerStateError(f"unknown Core event: {event}")

    async def handle_request(self, method: str, params: dict[str, Any]) -> Any:
        if method == "worker.telegram_delivery_wake":
            if self.runtime is not None:
                from orchestrator.frontend_incremental_delivery import (
                    notify_incremental_telegram_delivery,
                )

                notify_incremental_telegram_delivery(self.runtime)
            return {"ok": True}
        if method == "worker.ping":
            return {
                "pid": os.getpid(),
                "phase": self.phase,
                "protocol": FUNCTION_WORKER_PROTOCOL_VERSION,
            }
        if method == "worker.metadata":
            return self.metadata()
        if method == "worker.topology":
            if self.facade is not None:
                self.facade.update_topology(params)
            return self.metadata()
        if method == "worker.connectors_start":
            if (self.phase != "ACTIVE" or not self.accepting
                    or params.get("worker_nonce") != self.nonce
                    or params.get("generation_id") != self.manifest.generation_id):
                raise FunctionWorkerStateError("Connector owner is not the current active Worker")
            self.connector_owner = True
            self._start_connector_task()
            return {"ok": True}
        if method == "worker.activate":
            return await self.activate()
        if method == "worker.quiesce":
            return await self.quiesce(
                float(params.get("timeout") or WORKER_DRAIN_TIMEOUT_SECONDS)
            )
        if method == "worker.resume":
            return await self.resume()
        if method == "worker.shutdown":
            return await self.shutdown()
        if method == "worker.telegram_status":
            runtime = self._require_runtime()
            runtime.telegram_ingress_connected = bool(params.get("connected"))
            await self.emit_metadata()
            return {"ok": True, "metadata": self.metadata()}
        if method == "worker.telegram_disconnect":
            # Stop THIS Worker's Telegram connector only: cancel the connect
            # retry loop and command-menu task, fence re-arming, drop the
            # in-memory credential and close the Application (outbound sends,
            # connection pool). The Agent, its local work and any queued
            # request stay untouched.
            runtime = self._require_runtime()
            await self._cancel_connector_tasks()
            self.connector_owner = False
            runtime.telegram_connected = False
            runtime.telegram_ingress_connected = False
            runtime.token = LOCAL_MODE_TOKEN
            runtime._telegram_connector_permanent_failure = "disconnected"
            runtime._telegram_connector_failure_token_revision = None
            self._telegram_cleanup_required = True
            application_stopped = True
            try:
                await self._reset_telegram_application(runtime)
            except Exception:
                application_stopped = False
                logger.warning(
                    "Telegram application stop after disconnect incomplete for %s",
                    self.agent_name,
                )
            await self.emit_metadata()
            return {
                "ok": True,
                "telegram_stopped": True,
                "application_stopped": application_stopped,
            }
        if method == "worker.identity.refresh":
            runtime = self._require_runtime()
            extra = dict(getattr(runtime.config, "extra", None) or {})
            extra["display_name"] = str(params["display_name"])
            extra["emoji"] = str(params["emoji"])
            runtime.config.extra = extra
            await self.emit_metadata()
            return {"ok": True}

        runtime = self._require_runtime()
        if self.phase != "ACTIVE" or not self.accepting:
            raise FunctionWorkerStateError(
                f"Agent {self.agent_name!r} is not accepting requests (phase={self.phase})"
            )
        if method == "runtime.enqueue_request":
            content = params.get("request_content")
            request_metadata = params.get("request_metadata")
            metadata = (
                request_metadata if isinstance(request_metadata, Mapping) else {}
            )
            transcript_state = await self._begin_native_voice_transcription(
                content,
                terminal=str(
                    metadata.get("session_surface")
                    or params.get("source")
                    or ""
                ),
            )
            request_id = await runtime.enqueue_request(
                int(params["chat_id"]),
                str(params.get("prompt") or ""),
                str(params.get("source") or "api"),
                str(params.get("summary") or ""),
                silent=bool(params.get("silent", False)),
                is_retry=bool(params.get("is_retry", False)),
                deliver_to_telegram=bool(params.get("deliver_to_telegram", True)),
                skip_memory_injection=bool(params.get("skip_memory_injection", False)),
                habit_learning_eligible=bool(
                    params.get("habit_learning_eligible", True)
                ),
                skill_id=params.get("skill_id"),
                scheduler_context=params.get("scheduler_context"),
                request_metadata=request_metadata,
                request_content=content,
                idempotency_key=params.get("idempotency_key"),
            )
            if request_id and transcript_state is not None:
                self._bind_native_voice_transcription(
                    transcript_state,
                    str(request_id),
                )
            await self.emit_metadata()
            return request_id
        if method == "runtime.reboot_capture_arm":
            return self._arm_reboot_capture(
                runtime, str(params.get("operation_id") or "")
            )
        if method == "runtime.reboot_capture_disarm":
            return self._disarm_reboot_capture(
                runtime, str(params.get("operation_id") or "")
            )
        if method == "runtime.reboot_resume":
            return await self._resume_after_reboot(runtime, params)
        if method == "runtime.telegram_update":
            from telegram import Update

            update_payload = params.get("update")
            if not isinstance(update_payload, Mapping):
                raise FunctionWorkerStateError(
                    "runtime.telegram_update requires an update object"
                )
            if not runtime.telegram_connected:
                raise FunctionWorkerStateError("Telegram handlers are not ready; retain the update")
            update = Update.de_json(dict(update_payload), runtime.app.bot)
            from orchestrator.telegram_update_ack import dispatch_update
            await dispatch_update(runtime, update)
            # Metadata is diagnostic. Its failure must not replay an already
            # processed update after the canonical admission has succeeded.
            try:
                await self.emit_metadata()
            except Exception:
                logger.warning("Telegram metadata publication deferred for %s", self.agent_name)
            return True
        if method == "runtime.enqueue_api_text":
            result = await runtime.enqueue_api_text(
                str(params.get("text") or ""),
                source=str(params.get("source") or "api"),
                deliver_to_telegram=bool(params.get("deliver_to_telegram", True)),
                chat_id=params.get("chat_id"),
                request_metadata=params.get("request_metadata"),
                idempotency_key=params.get("idempotency_key"),
            )
            await self.emit_metadata()
            return result
        if method == "runtime.enqueue_startup_bootstrap":
            await runtime.enqueue_startup_bootstrap(int(params["chat_id"]))
            return True
        if method == "runtime.enqueue_api_media":
            from orchestrator.runtime_media import VoiceIngressError
            from orchestrator.voice_transcription_result import TranscriptionFailure

            try:
                result = await runtime.enqueue_api_media(
                    local_path=Path(str(params["local_path"])),
                    media_kind=str(params["media_kind"]),
                    filename=str(params["filename"]),
                    caption=str(params.get("caption") or ""),
                    emoji=str(params.get("emoji") or ""),
                    source=str(params.get("source") or "api"),
                    deliver_to_telegram=bool(params.get("deliver_to_telegram", True)),
                    request_metadata=params.get("request_metadata"),
                    idempotency_key=params.get("idempotency_key"),
                )
            except VoiceIngressError as error:
                failure = TranscriptionFailure.from_dict(error.failure)
                if failure is None or str(error) not in {"voice_transcription_unavailable", "voice_transcription_empty"}:
                    raise
                return {"type": "hashi.voice-admission-rejection", "version": 1,
                        "code": str(error), "failure": failure.as_dict()}
            await self.emit_metadata()
            return result
        if method == "runtime.send_text":
            from orchestrator.telegram_delivery_errors import (
                classify_telegram_delivery_error,
            )

            kwargs = dict(params.get("kwargs") or {})
            kwargs["_raise_delivery_error"] = True
            try:
                message = await runtime._send_text(
                    int(params["chat_id"]),
                    str(params.get("text") or ""),
                    **kwargs,
                )
            except Exception as exc:
                error = classify_telegram_delivery_error(exc)
                return {"sent": False, "error": error.to_mapping()}
            if message is None:
                return {
                    "sent": False,
                    "error": {
                        "code": "delivery_not_confirmed",
                        "retryable": True,
                        "permanent": False,
                        "retry_after_s": None,
                        "error_type": "UnconfirmedDelivery",
                        "reason": "telegram_send_returned_no_receipt",
                    },
                }
            return {"sent": True}
        if method == "runtime.send_long_message":
            result = await runtime.send_long_message(
                int(params["chat_id"]),
                str(params.get("text") or ""),
                request_id=params.get("request_id"),
                purpose=str(params.get("purpose") or "response"),
                parse_mode=params.get("parse_mode"),
                **(
                    {"publication_key": str(params["publication_key"])}
                    if params.get("publication_key")
                    else {}
                ),
            )
            return list(result)
        if method == "runtime.run_job_now":
            # The definition that runs is this Worker's own registered one; the
            # payload only names which job, so a request that arrives through
            # any route cannot substitute its own text for a scheduled task.
            received = params.get("job")
            job_id = (
                str(received.get("id") or "").strip()
                if isinstance(received, Mapping)
                else ""
            )
            resolved = _registered_job_for(runtime, params.get("kind"), job_id)
            if resolved is None:
                return [
                    False,
                    f"Job {job_id or '?'} is not registered for this Agent",
                ]
            result = await runtime._run_job_now(resolved, kind=params.get("kind"))
            return list(result)
        if method == "runtime.archive_hchat_reply":
            # The reply is stored by the Agent that received it; this Worker
            # owns that session store, so the write runs here.
            archived = runtime.archive_hchat_reply(
                from_agent=str(params.get("from_agent") or ""),
                from_instance=str(params.get("from_instance") or ""),
                text=str(params.get("text") or ""),
                message_id=str(params.get("message_id") or ""),
            )
            if inspect.isawaitable(archived):
                archived = await archived
            return bool(archived)
        if method == "runtime.invoke_scheduler_skill":
            result = await runtime.invoke_scheduler_skill(
                str(params["skill_id"]),
                str(params.get("args") or ""),
                str(params["task_id"]),
                scheduler_context=params.get("scheduler_context"),
            )
            return list(result)
        if method == "runtime.invoke_scheduler_automation":
            result = await runtime.invoke_scheduler_automation(
                str(params["automation_id"]),
                str(params.get("args") or ""),
                str(params["task_id"]),
            )
            return list(result)
        if method == "runtime.invoke_her_dream":
            result = await runtime.invoke_her_dream(
                task_id=str(params["task_id"]),
                scheduled_for=params.get("scheduled_for"),
            )
            return list(result)
        if method == "runtime.export_daily_transcript":
            return bool(
                runtime.export_daily_transcript(
                    datetime.fromisoformat(str(params["cutoff_dt"]))
                )
            )
        if method == "runtime.cos_query":
            return await runtime.cos_query(str(params.get("question") or ""))
        if method == "runtime.phone_action":
            from orchestrator.frontend_call.contract import PHONE_ACTION_ERROR_KEY
            from orchestrator.frontend_live_voice.worker_actions import handle_phone_action_operation

            try:
                return await handle_phone_action_operation(runtime, str(params.get("operation") or ""),
                                                           dict(params.get("payload") or {}))
            except Exception as exc:
                # The Core protocol sends only a type name and a message, so a
                # phone failure keeps its Call facts in the result instead.
                code = getattr(exc, "code", "")
                if not isinstance(code, str) or not code:
                    raise
                return {
                    PHONE_ACTION_ERROR_KEY: {
                        "code": code,
                        "status": int(getattr(exc, "status", 500) or 500),
                        "message": str(getattr(exc, "message", "") or ""),
                    }
                }
        if method == "runtime.cancel_session_run":
            from orchestrator.runtime_cancel import cancel_session_run

            return await cancel_session_run(
                runtime,
                owner_id=str(params.get("owner_id") or ""),
                session_id=str(params.get("session_id") or ""),
                run_id=str(params.get("run_id") or ""),
                request_id=str(params.get("request_id") or ""),
                reason=str(params.get("reason") or "cancelled_by_user"),
            )
        if method == "runtime.slash":
            from orchestrator.admin_local_testing import (
                try_execute_slash_command_text,
            )

            result = await try_execute_slash_command_text(
                runtime,
                str(params.get("text") or ""),
                source_channel=str(params.get("source_channel") or "api_chat"),
                chat_id=params.get("chat_id"),
                session_metadata=params.get("session_metadata"),
            )
            await self.emit_metadata()
            return result
        if method == "runtime.activity.poll":
            return runtime.request_activity.poll(
                str(params["request_id"]),
                after_sequence=int(params.get("after_sequence") or 0),
                limit=int(params.get("limit") or 100),
            )
        if method == "runtime.has_active_transfer":
            return bool(runtime.has_active_transfer())
        if method == "runtime.set_command_menu":
            from telegram import BotCommandScopeChat
            from orchestrator.runtime_command_binding import fit_telegram_bot_commands

            await runtime.app.bot.set_my_commands(
                fit_telegram_bot_commands(
                    runtime.get_bot_commands(locale=str(params["locale"]))
                ),
                scope=BotCommandScopeChat(chat_id=int(params["chat_id"])),
            )
            return True
        if method == "runtime.native_transcript_decide":
            return self._decide_native_transcript(params)
        if method == "runtime.tui_voice_state":
            return runtime.tui_voice_state()
        if method == "runtime.tui_voice_profile":
            result = runtime.set_tui_voice_profile(str(params.get("profile") or ""))
            await self.emit_metadata()
            return result
        if method == "runtime.tui_speech":
            from orchestrator.voice_synthesizer import VoiceSynthesisError

            try:
                return await runtime.synthesize_tui_speech(
                    str(params.get("text") or ""),
                    str(params.get("request_id") or ""),
                    str(params.get("source_language") or "") or None,
                    **{
                        key: params[key]
                        for key in (
                            "operation",
                            "performance_context",
                            "retry_of",
                            "voice",
                            "publish",
                        )
                        if key in params
                    },
                )
            except VoiceSynthesisError as error:
                return error.as_wire_result()
        raise FunctionWorkerStateError(f"unknown Worker request: {method}")

    async def _begin_native_voice_transcription(
        self,
        canonical_content: Any,
        *,
        terminal: str | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(canonical_content, Mapping):
            return None
        runtime = self._require_runtime()
        voice_parts = [
            dict(part)
            for part in canonical_content.get("parts", ())
            if isinstance(part, Mapping)
            and part.get("type") == "media"
            and part.get("modality") == "audio"
            and part.get("semantic_role") == "voice_message"
        ]
        if not voice_parts:
            return None
        registry = runtime._native_voice_transcripts
        attachment_ids = [str(part["attachment_id"]) for part in voice_parts]
        existing = [registry.get(item) for item in attachment_ids]
        if existing and all(
            isinstance(item, dict) and item is existing[0] for item in existing
        ):
            return existing[0]

        async def transcribe_part(part: dict[str, Any]) -> dict[str, Any]:
            from orchestrator.voice_transcriber import get_transcriber
            from orchestrator.voice_transcription_result import transcribe_audio

            result = await transcribe_audio(get_transcriber(), Path(str(part["local_ref"])))
            return result.attachment_result(str(part["attachment_id"]))

        async def transcribe_all() -> list[dict[str, Any]]:
            return list(
                await asyncio.gather(*(transcribe_part(part) for part in voice_parts))
            )

        task = asyncio.create_task(transcribe_all())
        manager = getattr(runtime, "voice_manager", None)
        native_enabled = getattr(manager, "native_audio_enabled", None)
        native_authorized = False
        if callable(native_enabled):
            try:
                native_authorized = bool(native_enabled(terminal))
            except TypeError:
                native_authorized = bool(native_enabled())

        state: dict[str, Any] = {
            "task": task,
            "ready_event": asyncio.Event(),
            "release_event": asyncio.Event(),
            "gate_lock": asyncio.Lock(),
            "status": "pending",
            "attachment_id": attachment_ids[0],
            "attachment_ids": attachment_ids,
            "transcript_decisions": {},
            "native_audio_authorized": native_authorized,
            "safe_voice": bool(
                runtime._safevoice_enabled and not native_authorized
            ),
            "confirmation_requested": False,
            "confirmation_presented": False,
            "native_audio_completed": False,
            "text": "",
        }
        for attachment_id in attachment_ids:
            registry[attachment_id] = state
        return state

    def _bind_native_voice_transcription(
        self,
        state: dict[str, Any],
        request_id: str,
    ) -> None:
        from orchestrator.voice_transcript_gate import state_after_transcription

        runtime = self._require_runtime()
        registry = runtime._native_voice_transcripts
        state["request_id"] = request_id
        registry[request_id] = state

        async def request_confirmation() -> None:
            recorded = runtime.session_store.require_voice_transcript_confirmation(
                request_id=request_id
            )
            state["status"] = "pending_confirmation"
            decisions = state["transcript_decisions"]
            for transcript_id, decision in tuple(decisions.items()):
                if decision == "ready":
                    decisions[transcript_id] = "pending_confirmation"
            decisions[str(recorded["transcript_id"])] = "pending_confirmation"

        async def auto_release() -> None:
            recorded = runtime.session_store.release_ready_voice_transcript(
                request_id=request_id
            )
            decisions = state["transcript_decisions"]
            for transcript_id, decision in tuple(decisions.items()):
                if decision == "ready":
                    decisions[transcript_id] = "released"
            decisions[str(recorded["transcript_id"])] = "released"

        state["request_confirmation"] = request_confirmation
        state["auto_release"] = auto_release

        async def finalize() -> None:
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
                    state["status"] = "unavailable" if unavailable else successful_state
                for result in results:
                    text = str(result.get("text") or "").strip()
                    part_state = "unavailable" if not text else successful_state
                    recorded = runtime.session_store.record_voice_transcript(
                        request_id=request_id,
                        attachment_id=str(result["attachment_id"]),
                        text=text,
                        provenance="local_stt",
                        safe_voice_state=part_state,
                        **({"failure": result["failure"]} if result.get("failure") else {}),
                    )
                    state["transcript_decisions"][str(recorded["transcript_id"])] = part_state
            except asyncio.CancelledError:
                raise
            except Exception as error:
                state["text"] = ""
                state["status"] = "unavailable"
                state["failure"] = transcription_failure(error, phase="record").as_dict()
            finally:
                state["ready_event"].set()
                if state["status"] in {"released", "discarded", "unavailable"}:
                    state["release_event"].set()

        task = asyncio.create_task(
            finalize(),
            name=f"worker-native-transcript:{request_id}",
        )
        self.audio_transcript_tasks.add(task)
        task.add_done_callback(self.audio_transcript_tasks.discard)

    def _decide_native_transcript(self, params: Mapping[str, Any]) -> bool:
        runtime = self._require_runtime()
        request_id = str(params.get("request_id") or "")
        transcript_id = str(params.get("transcript_id") or "")
        decision = str(params.get("decision") or "")
        state = runtime._native_voice_transcripts.get(request_id)
        if not isinstance(state, dict):
            return False
        decisions = state.get("transcript_decisions")
        if isinstance(decisions, dict):
            decisions[transcript_id] = (
                "released" if decision == "confirm"
                else "draft" if decision == "keep" else "discarded"
            )
            if decision == "discard":
                state["status"] = "discarded"
            elif decisions and all(value in {"released", "draft"} for value in decisions.values()):
                state["status"] = "draft" if "draft" in decisions.values() else "released"
        if state.get("status") in {"released", "discarded", "draft", "unavailable"}:
            release = state.get("release_event")
            if isinstance(release, asyncio.Event):
                release.set()
        return True


async def run_function_worker(connection: Any, bootstrap: Mapping[str, Any]) -> None:
    # The spawned interpreter runs isolated (-I), so the UTF-8 environment Core
    # exports is ignored here and the inherited redirected stdio would encode
    # against the ANSI code page.  Adopt Core's standard-stream policy before
    # any Worker output or product import can write to it.
    from orchestrator.bootstrap_logging import (
        configure_standard_stream_encoding,
        setup_worker_logging,
    )
    configure_standard_stream_encoding()

    host = FunctionWorkerHost(connection, bootstrap)
    host.peer.start()
    from orchestrator.function_worker_features import worker_log_relay_enabled

    log_relay = setup_worker_logging(
        host.bridge_home,
        host.peer,
        relay_enabled=worker_log_relay_enabled(bootstrap),
    )
    try:
        await asyncio.wait_for(host.prepare(), timeout=WORKER_PREPARE_TIMEOUT_SECONDS)
    except Exception as exc:
        try:
            await host.peer.emit(
                "worker.failed",
                {
                    "agent_name": host.agent_name,
                    "nonce": host.nonce,
                    "pid": os.getpid(),
                    "phase": host.phase,
                    "error_type": type(exc).__name__,
                    "error": str(exc)[:4000],
                },
            )
        except Exception:
            pass
        await log_relay.drain()
        await host.peer.close()
        return

    stop_wait = asyncio.create_task(host.stop_event.wait())
    closed_wait = asyncio.create_task(host.peer.wait_closed())
    done, pending = await asyncio.wait(
        {stop_wait, closed_wait},
        return_when=asyncio.FIRST_COMPLETED,
    )
    del done
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    if host.phase != "STOPPED":
        await host.shutdown()
    await log_relay.drain()
    await host.peer.close()
