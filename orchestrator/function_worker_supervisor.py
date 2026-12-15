"""Stable Core supervisor for isolated, per-Agent Function Workers."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import shutil
import stat
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from orchestrator.build_provenance import capture_build_provenance
from orchestrator.runtime_settings import get_setting
from orchestrator.function_generation import (
    CandidateProbeReceipt,
    FUNCTION_GENERATION_SCHEMA_VERSION,
    SourceManifest,
    VerifiedFunctionGeneration,
    compare_function_candidate_runtime,
    probe_function_generation,
    verify_manifest_source_commit,
    verify_qualified_manifest_bytes,
)
from orchestrator.function_worker_features import WORKER_LOG_RELAY_FEATURE
from orchestrator.function_worker_protocol import (
    FUNCTION_WORKER_PROTOCOL_VERSION,
    FunctionWorkerDisconnected,
    FunctionWorkerProtocolError,
    JsonConnectionPeer,
)
from orchestrator.runtime_process import RuntimeProcess, launch_function_process_async
from orchestrator.telegram_ingress import CoreTelegramIngress
from orchestrator.telegram_ingress_diagnostics import TelegramIngressDiagnostics, safe_error
from orchestrator.telegram_delivery_errors import TelegramDeliveryError
from orchestrator.telegram_delivery_state import telegram_bot_fingerprint
from orchestrator.lifecycle_timing import timed, span

logger = logging.getLogger("BridgeU.Orchestrator")
bridge_logger = logging.getLogger("BridgeU.Bridge")

WORKER_READY_TIMEOUT_SECONDS = 240.0
WORKER_REQUEST_TIMEOUT_SECONDS = 180.0
WORKER_SHUTDOWN_TIMEOUT_SECONDS = 30.0
WORKER_DRAIN_TIMEOUT_SECONDS = 120.0
WORKER_RECOVERY_ATTEMPTS = 3
QUALIFIED_GENERATION_CACHE_SCHEMA_VERSION = 1
TELEGRAM_STATUS_WARNING_DEBOUNCE_SECONDS = 0.5
TELEGRAM_STATUS_WARNING_COOLDOWN_SECONDS = 30.0


class FunctionWorkerError(RuntimeError):
    """A Function Worker could not be prepared, switched, or recovered."""


class PhoneActionFailed(RuntimeError):
    """A phone action failed inside the Worker; carries its Call facts."""

    def __init__(self, code: str, status: int, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.status = status
        self.message = message or None


def _manifest_receipt_from_dict(value: Mapping[str, Any]) -> CandidateProbeReceipt:
    runtime_value = value["runtime"]
    from orchestrator.runtime_contract import RuntimeFingerprint

    return CandidateProbeReceipt(
        generation_id=str(value["generation_id"]),
        module_names=tuple(str(item) for item in value["module_names"]),
        runtime=RuntimeFingerprint.from_mapping(runtime_value),
        probe_pid=int(value["probe_pid"]),
        source_commit=str(value.get("source_commit") or ""),
    )


def generation_from_dict(value: Mapping[str, Any]) -> VerifiedFunctionGeneration:
    return VerifiedFunctionGeneration(
        code_root=Path(str(value["code_root"])).resolve(),
        manifest=SourceManifest.from_mapping(value["manifest"]),
        receipt=_manifest_receipt_from_dict(value["receipt"]),
    )


def _generation_receipt_source_commit(value: Any) -> str:
    commit = str(
        getattr(getattr(value, "receipt", None), "source_commit", "") or ""
    ).strip().casefold()
    if len(commit) not in {40, 64}:
        return ""
    if any(character not in "0123456789abcdef" for character in commit):
        return ""
    return commit


def _kernel_startup_source_commit(kernel: Any) -> str:
    pinned = getattr(kernel, "_startup_artifact", None)
    if isinstance(pinned, (tuple, list)) and pinned:
        return _generation_receipt_source_commit(pinned[0])
    return ""


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _artifact_manifest_path(root: Path) -> Path:
    return root / "function-generation.json"


def generation_artifact_source_commit(
    root: Path,
    manifest: SourceManifest | Mapping[str, Any],
) -> str:
    """Read validated source provenance from an immutable generation artifact."""

    root = Path(root).resolve()
    metadata_path = _artifact_manifest_path(root)
    if not metadata_path.is_file():
        raise FunctionWorkerError(f"Function generation artifact has no manifest: {root}")
    try:
        stored = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FunctionWorkerError(
            f"Function generation artifact manifest is unreadable: {root}"
        ) from exc
    if stored.get("schema_version") != FUNCTION_GENERATION_SCHEMA_VERSION:
        raise FunctionWorkerError(
            f"Function generation artifact schema mismatch: {root}"
        )
    expected_manifest = (
        manifest.to_dict()
        if isinstance(manifest, SourceManifest)
        else SourceManifest.from_mapping(manifest).to_dict()
    )
    if stored.get("manifest") != expected_manifest:
        raise FunctionWorkerError(
            f"Function generation artifact manifest mismatch: {root}"
        )
    source_commit = str(stored.get("source_commit") or "")
    if len(source_commit) not in {40, 64} or any(
        character not in "0123456789abcdef" for character in source_commit.lower()
    ):
        raise FunctionWorkerError(
            f"Function generation artifact source commit is invalid: {root}"
        )
    return source_commit


def verify_generation_artifact(
    root: Path,
    generation: VerifiedFunctionGeneration,
) -> None:
    root = Path(root).resolve()
    generation_artifact_source_commit(root, generation.manifest)
    verify_qualified_manifest_bytes(generation.manifest, code_root=root)


def materialize_generation_artifact(
    bridge_home: Path,
    generation: VerifiedFunctionGeneration,
) -> Path:
    """Copy verified function bytes into a content-addressed immutable tree."""

    state_root = Path(bridge_home).resolve() / "state" / "function_generations"
    state_root.mkdir(parents=True, exist_ok=True)
    source_commit = verify_manifest_source_commit(
        generation.manifest,
        code_root=generation.code_root,
    )
    if source_commit != generation.receipt.source_commit:
        raise FunctionWorkerError(
            "Function generation source commit changed before artifact build"
        )
    slug = generation.manifest.generation_id.removeprefix("sha256:")
    destination = state_root / slug
    if destination.exists():
        verify_generation_artifact(destination, generation)
        return destination

    temporary = state_root / f".{slug}.staging-{os.getpid()}-{uuid4().hex[:8]}"
    temporary.mkdir(parents=True, exist_ok=False)
    try:
        for entry in generation.manifest.entries:
            source = generation.code_root / entry.relative_path
            target = temporary / entry.relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            if _file_sha256(target) != entry.sha256:
                raise FunctionWorkerError(
                    f"Function source changed while building artifact: {entry.module}"
                )

        for asset in generation.manifest.assets:
            source = generation.code_root / asset.relative_path
            target = temporary / asset.relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            if _file_sha256(target) != asset.sha256:
                raise FunctionWorkerError(
                    "Function asset changed while building artifact: "
                    f"{asset.relative_path}"
                )
            if asset.executable:
                target.chmod(target.stat().st_mode | stat.S_IXUSR)

        metadata = {
            "schema_version": FUNCTION_GENERATION_SCHEMA_VERSION,
            "generation_id": generation.manifest.generation_id,
            "source_commit": source_commit,
            "created_at": datetime.now().astimezone().isoformat(),
            "provenance": capture_build_provenance(
                generation.code_root,
                artifact_kind="function-generation",
                generation_id=generation.manifest.generation_id,
            ),
            "manifest": generation.manifest.to_dict(),
            "probe": {
                "pid": generation.receipt.probe_pid,
                "runtime_id": generation.receipt.runtime.runtime_id,
            },
        }
        _artifact_manifest_path(temporary).write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        try:
            temporary.replace(destination)
        except OSError:
            # A concurrent source stage or Agent startup may have won publication.
            if not destination.is_dir():
                raise
            verify_generation_artifact(destination, generation)
            shutil.rmtree(temporary, ignore_errors=True)
            return destination
        if os.name != "nt":
            for path in destination.rglob("*"):
                if path.is_file():
                    try:
                        path.chmod(
                            path.stat().st_mode
                            & ~stat.S_IWUSR
                            & ~stat.S_IWGRP
                            & ~stat.S_IWOTH
                        )
                    except OSError:
                        pass
        return destination
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def _qualified_generation_cache_path(bridge_home: Path, *, staged: bool = False) -> Path:
    return (
        Path(bridge_home).resolve()
        / "state"
        / "function_generations"
        / ("staged-generation.json" if staged else "qualified-generation.json")
    )


def _read_qualified_generation_cache(
    bridge_home: Path,
    code_root: Path,
    *,
    verify_artifact_bytes: bool = True,
    staged: bool = False,
) -> tuple[VerifiedFunctionGeneration, Path] | None:
    cache_path = _qualified_generation_cache_path(bridge_home, staged=staged)
    if not cache_path.is_file():
        return None
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    if (
        int(payload.get("schema_version", -1))
        != QUALIFIED_GENERATION_CACHE_SCHEMA_VERSION
    ):
        return None
    generation_value = dict(payload["generation"])
    # The immutable artifact is portable across a moved or promoted checkout.
    # The current root remains authority for runtime-policy comparison only.
    generation_value["code_root"] = str(Path(code_root).resolve())
    generation = generation_from_dict(generation_value)
    if generation.receipt.generation_id != generation.manifest.generation_id:
        return None
    if generation.receipt.module_names != generation.manifest.module_names:
        return None
    slug = generation.manifest.generation_id.removeprefix("sha256:")
    if str(payload.get("artifact_slug") or "") != slug:
        return None
    artifact = cache_path.parent / slug
    # The artifact is content-addressed.  Its stored commit records when those
    # exact bytes were first materialized; a later equivalent qualification
    # can legitimately bind the same bytes to a newer checkout commit.
    if verify_artifact_bytes:
        verify_generation_artifact(artifact, generation)
    return generation, artifact


def persist_qualified_generation_cache(
    bridge_home: Path,
    generation: VerifiedFunctionGeneration,
    artifact: Path,
    *,
    staged: bool = False,
) -> None:
    """Keep unadopted release candidates separate from the recovery receipt."""

    cache_path = _qualified_generation_cache_path(bridge_home, staged=staged)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": QUALIFIED_GENERATION_CACHE_SCHEMA_VERSION,
        "saved_at": datetime.now().astimezone().isoformat(),
        "artifact_slug": Path(artifact).resolve().name,
        "generation": generation.to_dict(),
    }
    temporary = cache_path.with_name(
        f".{cache_path.name}.staging-{os.getpid()}-{uuid4().hex[:8]}"
    )
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(cache_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def load_qualified_generation_cache(
    bridge_home: Path,
    code_root: Path,
    expected_runtime: Any,
) -> tuple[VerifiedFunctionGeneration, Path] | None:
    """Load a prior probe receipt only when runtime and every byte still match."""

    # Staging has already run the isolated probe. Require an exact checkout
    # and runtime match before accepting it. Recovery never reads this slot.
    try:
        staged = _read_qualified_generation_cache(
            bridge_home, code_root, staged=True, verify_artifact_bytes=False,
        )
        if staged is not None:
            generation, artifact = staged
            generation.verify_qualification_seal(expected_runtime)
            verify_generation_artifact(artifact, generation)
            return generation, artifact
    except Exception as exc:
        bridge_logger.info("Staged generation rejected: %s: %s", type(exc).__name__, exc)

    try:
        cached = _read_qualified_generation_cache(bridge_home, code_root, verify_artifact_bytes=False)
        if cached is None:
            return None
        generation, artifact = cached
        refreshed = generation.refresh_qualification_seal(expected_runtime)
        # A changed checkout cannot reuse this artifact. Reject it before reading
        # every old artifact byte; fallback loading still verifies it independently.
        verify_generation_artifact(artifact, refreshed)
        if refreshed is not generation:
            try:
                persist_qualified_generation_cache(
                    bridge_home,
                    refreshed,
                    artifact,
                )
            except Exception as exc:
                bridge_logger.warning(
                    "Equivalent Function generation was accepted but its refreshed "
                    "cache receipt could not be saved: %s: %s",
                    type(exc).__name__,
                    exc,
                )
        generation = refreshed
        return generation, artifact
    except Exception as exc:
        bridge_logger.info(
            "Qualified generation cache rejected; running isolated probe: %s: %s",
            type(exc).__name__,
            exc,
        )
        return None


def load_bootable_generation_cache(
    bridge_home: Path,
    code_root: Path,
    expected_runtime: Any,
) -> tuple[VerifiedFunctionGeneration, Path] | None:
    """Return the last immutable generation when a new candidate is unusable.

    This is a cold-start availability fallback, not an adoption shortcut.  It
    never executes checkout bytes that failed qualification: the artifact and
    its receipt are reverified, and the cached runtime must still match the
    current Core contract.  Checkout drift is intentionally irrelevant because
    the fallback's purpose is to keep the last known-good product behavior
    online while the new Function candidate is repaired.
    """

    try:
        cached = _read_qualified_generation_cache(bridge_home, code_root)
        if cached is None:
            return None
        generation, artifact = cached
        compare_function_candidate_runtime(
            expected_runtime,
            generation.receipt.runtime,
            code_root=Path(code_root).resolve(),
        )
        return generation, artifact
    except Exception as exc:
        bridge_logger.info(
            "Boot fallback generation rejected: %s: %s",
            type(exc).__name__,
            exc,
        )
        return None


class _RemoteVoiceManagerView:
    def __init__(self, handle: AgentRuntimeHandle) -> None:
        self.handle = handle

    def native_audio_enabled(self, terminal: str | None = None) -> bool:
        key = str(terminal or "workbench")
        return bool(self.handle.metadata.get("native_audio", {}).get(key, False))

    def native_policy_for_terminal(self, terminal: str) -> dict[str, Any]:
        del terminal
        return dict(self.handle.metadata.get("native_voice_policy") or {})

    @property
    def native_policy(self) -> dict[str, Any]:
        return dict(self.handle.metadata.get("native_voice_policy") or {})

    def get_voice_profile_id(self) -> str | None:
        value = dict(self.handle.metadata.get("tui_voice_state") or {}).get("profile")
        return str(value) if value else None

    def get_voice_profiles(self) -> list[tuple[str, dict[str, Any]]]:
        rows = dict(self.handle.metadata.get("tui_voice_state") or {}).get("profiles")
        return [
            (str(row["id"]), {"label": str(row.get("label") or row["id"])})
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, Mapping) and str(row.get("id") or "").strip()
        ]


class FunctionWorkerClient:
    """One candidate or active worker process and its private IPC peer."""

    def __init__(
        self,
        *,
        supervisor: FunctionWorkerSupervisor,
        agent_name: str,
        generation: VerifiedFunctionGeneration,
        generation_root: Path,
        nonce: str,
        process: RuntimeProcess,
        connection: Any,
    ) -> None:
        self.supervisor = supervisor
        self.agent_name = agent_name
        self.generation = generation
        self.generation_root = Path(generation_root)
        self.nonce = nonce
        self.process = process
        self.metadata: dict[str, Any] = {}
        self.ready = asyncio.get_running_loop().create_future()
        self.peer = JsonConnectionPeer(
            connection,
            label=f"core:{agent_name}:{process.pid}",
            request_handler=self._handle_request,
            event_handler=self._handle_event,
        )
        self.monitor_task: asyncio.Task[None] | None = None
        self.closed = False
        self.expected_exit = False

    @property
    def pid(self) -> int:
        return int(self.process.pid or 0)

    @property
    def generation_id(self) -> str:
        return self.generation.manifest.generation_id

    def start(self) -> None:
        self.peer.start()
        self.monitor_task = asyncio.create_task(
            self._monitor_process(),
            name=f"function-worker-monitor:{self.agent_name}:{self.pid}",
        )

    async def wait_ready(self, timeout: float = WORKER_READY_TIMEOUT_SECONDS) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(asyncio.shield(self.ready), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise FunctionWorkerError(
                f"Function Worker {self.agent_name!r} did not become READY within {timeout:.1f}s"
            ) from exc

    async def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float = WORKER_REQUEST_TIMEOUT_SECONDS,
    ) -> Any:
        if self.closed or not self.process.is_alive():
            raise FunctionWorkerDisconnected(
                f"Function Worker {self.agent_name!r} pid={self.pid} is not alive"
            )
        return await self.peer.request(method, params, timeout=timeout)

    async def _handle_request(self, method: str, params: dict[str, Any]) -> Any:
        return await self.supervisor.handle_worker_request(self, method, params)

    async def _handle_event(self, event: str, payload: dict[str, Any]) -> None:
        if event == "worker.ready":
            try:
                if (
                    int(payload.get("worker_protocol", -1))
                    != FUNCTION_WORKER_PROTOCOL_VERSION
                ):
                    raise FunctionWorkerProtocolError(
                        f"Worker protocol mismatch for {self.agent_name!r}"
                    )
                if (
                    str(payload.get("name") or payload.get("id") or "")
                    != self.agent_name
                ):
                    raise FunctionWorkerProtocolError(
                        "Worker READY identity mismatch"
                    )
                if str(payload.get("generation_id") or "") != self.generation_id:
                    raise FunctionWorkerProtocolError(
                        "Worker READY generation mismatch"
                    )
                if int(payload.get("worker_pid") or 0) != self.pid:
                    raise FunctionWorkerProtocolError("Worker READY pid mismatch")
                if str(payload.get("worker_nonce") or "") != self.nonce:
                    raise FunctionWorkerProtocolError("Worker READY nonce mismatch")
            except FunctionWorkerProtocolError as exc:
                if not self.ready.done():
                    self.ready.set_exception(exc)
                raise
            self.metadata = dict(payload)
            if not self.ready.done():
                self.ready.set_result(dict(payload))
            return
        if event == "worker.failed":
            error = FunctionWorkerError(
                f"Function Worker {self.agent_name!r} rejected generation "
                f"{self.generation_id}: {payload.get('error_type')}: {payload.get('error')}"
            )
            if not self.ready.done():
                self.ready.set_exception(error)
            return
        if event == "worker.metadata":
            self.metadata = dict(payload)
            self.supervisor.update_active_metadata(self, payload)
            return
        await self.supervisor.handle_worker_event(self, event, payload)

    async def _monitor_process(self) -> None:
        peer_closed = getattr(getattr(self, "peer", None), "_closed", None)
        while self.process.is_alive() and not self.closed:
            if isinstance(peer_closed, asyncio.Event) and not peer_closed.is_set():
                try:
                    await asyncio.wait_for(peer_closed.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    continue
            else:
                await asyncio.sleep(2.0)
        try:
            await asyncio.to_thread(self.process.join, 0.2)
        except (AssertionError, RuntimeError):
            pass
        if not self.ready.done():
            self.ready.set_exception(
                FunctionWorkerError(
                    f"Function Worker {self.agent_name!r} exited before READY "
                    f"(pid={self.pid}, exit={self.process.exitcode})"
                )
            )
        if not self.closed and not self.expected_exit:
            await self.supervisor.handle_worker_exit(self)

    async def shutdown(self, *, force: bool = True) -> None:
        if self.closed:
            return
        self.expected_exit = True
        try:
            if self.process.is_alive() and not self.peer.is_closed:
                await self.call(
                    "worker.shutdown",
                    timeout=WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                )
        except Exception:
            pass
        deadline = asyncio.get_running_loop().time() + WORKER_SHUTDOWN_TIMEOUT_SECONDS
        while self.process.is_alive() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        if force and self.process.is_alive():
            self.process.terminate()
            await asyncio.to_thread(self.process.join, 5.0)
            if self.process.is_alive() and hasattr(self.process, "kill"):
                self.process.kill()
                await asyncio.to_thread(self.process.join, 5.0)
        self.closed = True
        await self.peer.close()
        monitor = self.monitor_task
        if monitor is not None and monitor is not asyncio.current_task():
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

        close_process = getattr(self.process, "close", None)
        if callable(close_process) and not self.process.is_alive():
            close_process()


class AgentRuntimeHandle:
    """Stable Core object whose active Worker target changes atomically."""

    is_function_worker_proxy = True

    def __init__(
        self,
        kernel: Any,
        client: FunctionWorkerClient,
        metadata: Mapping[str, Any],
    ) -> None:
        self.kernel = kernel
        self.name = client.agent_name
        self._client = client
        self.metadata = dict(metadata)
        self._condition = asyncio.Condition()
        self._cutover = False
        self._reboot_fence = False
        self._reboot_reject_new = False
        self._offline_error: str | None = None
        self._route_inflight = 0
        self._request_listeners: dict[str, list[Any]] = {}
        self._pending_request_results: dict[str, dict[str, Any]] = {}
        self._outstanding_request_ids: set[str] = set()
        self.logger = logging.getLogger(f"FunctionWorkerProxy.{self.name}")
        self.voice_manager = _RemoteVoiceManagerView(self)
        self._native_voice_transcripts: dict[str, Any] = {}
        self.process_task = None

    @property
    def client(self) -> FunctionWorkerClient:
        return self._client

    @property
    def worker_pid(self) -> int:
        return self._client.pid

    @property
    def generation_id(self) -> str:
        return self._client.generation_id

    @property
    def startup_success(self) -> bool:
        return bool(self.metadata.get("startup_success", True))

    @property
    def backend_ready(self) -> bool:
        return bool(self.metadata.get("backend_ready", self.metadata.get("online", True)))

    @property
    def telegram_connected(self) -> bool:
        # Retain a conservative legacy signal for lifecycle rollback guards.
        # Public readiness below requires explicit application-owned evidence.
        return bool(self.metadata.get(
            "telegram_outbound_connected", self.metadata.get("telegram_connected", False)
        ))

    @property
    def workspace_dir(self) -> Path:
        return Path(str(self.metadata.get("workspace_dir") or "."))

    @property
    def media_dir(self) -> Path:
        return Path(str(self.metadata.get("media_dir") or self.workspace_dir / "media"))

    @property
    def transcript_log_path(self) -> str:
        return str(
            self.metadata.get("transcript_log_path")
            or self.metadata.get("transcript_path")
            or self.workspace_dir / "transcript.jsonl"
        )

    @property
    def session_id_dt(self) -> str:
        return str(self.metadata.get("session_id") or "")

    @property
    def core_transcript_log_path(self) -> str:
        return str(
            self.metadata.get("core_transcript_log_path")
            or self.workspace_dir / "core_transcript.jsonl"
        )

    @property
    def global_config(self) -> Any:
        return self.kernel.global_cfg

    @property
    def skill_manager(self) -> Any:
        return self.kernel.skill_manager

    @property
    def current_request_meta(self) -> dict[str, Any]:
        return dict(self.metadata.get("current_request_meta") or {})

    @property
    def _safevoice_enabled(self) -> bool:
        return bool(self.metadata.get("safe_voice_enabled", False))

    @property
    def runtime_id(self) -> str:
        return self.kernel.runtime_fingerprint.runtime_id

    @property
    def python(self) -> str:
        return self.kernel.runtime_fingerprint.python

    @property
    def platform_abi(self) -> str:
        return self.kernel.runtime_fingerprint.platform_abi

    @property
    def core_api(self) -> int:
        return self.kernel.runtime_fingerprint.core_api

    @property
    def function_api(self) -> int:
        return self.kernel.runtime_fingerprint.function_api

    @property
    def dependency_digest(self) -> str:
        return self.kernel.runtime_fingerprint.dependency_digest

    @property
    def core_source_digest(self) -> str:
        return self.kernel.runtime_fingerprint.core_source_digest

    def get_runtime_metadata(self) -> dict[str, Any]:
        from orchestrator.startup_manager import StartupManager

        metadata = dict(self.metadata)
        metadata["online"] = StartupManager._runtime_is_online(
            self, str(metadata.get("status") or ("online" if metadata.get("online") else "offline"))
        )
        workers = getattr(self.kernel, "function_workers", None)
        snapshot = getattr(workers, "telegram_ingress_snapshot", None)
        ingress = dict(snapshot(self.name) or {}) if callable(snapshot) else {}
        # Older Workers coupled telegram_connected to ingress. Do not use the
        # lifecycle compatibility flag as proof of outbound application readiness.
        outbound = bool(metadata.get("telegram_outbound_connected", False))
        bot = metadata.get("telegram_bot_fingerprint")
        inbound = bool(
            bot and ingress.get("bot_fingerprint") == bot
            and ingress.get("running") and ingress.get("connected")
        )
        metadata["telegram_outbound_connected"] = outbound
        metadata["telegram_ingress"] = ingress
        metadata["telegram_connected"] = bool(metadata["online"] and outbound and inbound)
        channels = dict(metadata.get("channels") or {})
        channels["telegram"] = metadata["telegram_connected"]
        metadata["channels"] = channels
        if not metadata["online"]:
            metadata["status"] = "offline"
        return metadata

    def get_display_name(self) -> str:
        return str(self.metadata.get("display_name") or self.name)

    def get_agent_emoji(self) -> str:
        return str(self.metadata.get("emoji") or "🤖")

    def get_current_model(self) -> str:
        return str(self.metadata.get("model") or "unknown")

    def get_current_provider(self) -> str:
        return str(self.metadata.get("provider") or "unknown")

    @property
    def config(self) -> Any:
        return SimpleNamespace(
            active_backend=str(self.metadata.get("active_backend") or "unknown"),
            type=str(self.metadata.get("type") or "assistant"),
            telegram_token_key=str(
                self.metadata.get("telegram_token_key") or self.name
            ),
            extra={
                "agent_lifecycle_id": self.metadata.get("agent_lifecycle_id")
            },
        )

    @property
    def backend_manager(self) -> Any:
        return SimpleNamespace(active_backend=self.config.active_backend)

    @property
    def org_id(self) -> str | None:
        value = self.metadata.get("org_id")
        return None if value is None else str(value)

    def _primary_chat_id(self) -> int:
        return int(self.metadata.get("primary_chat_id") or 0)

    def has_active_transfer(self) -> bool:
        return bool(self.metadata.get("active_transfer", False))

    def supported_commands(self) -> list[str]:
        return [str(item) for item in self.metadata.get("supported_commands", ())]

    def native_audio_ready(self, terminal: str | None = None) -> bool:
        return self.voice_manager.native_audio_enabled(terminal)

    def fence_for_reboot(self, *, reject_new: bool = False) -> None:
        """Stop new FC routes at reboot admission without waiting for old work."""
        if self._cutover:
            raise FunctionWorkerError(f"Agent {self.name!r} is already cutting over")
        self._cutover = True
        self._reboot_fence = True
        self._reboot_reject_new = reject_new

    @property
    def route_is_gated(self) -> bool:
        return self._cutover

    async def release_reboot_fence(self) -> None:
        async with self._condition:
            if self._reboot_fence:
                self._reboot_fence = False
                self._cutover = False
                self._reboot_reject_new = False
                self._condition.notify_all()

    async def begin_cutover(self) -> FunctionWorkerClient:
        async with self._condition:
            if self._cutover and not self._reboot_fence:
                raise FunctionWorkerError(f"Agent {self.name!r} is already cutting over")
            self._cutover = True
            self._reboot_fence = False
            try:
                while self._route_inflight:
                    await self._condition.wait()
                return self._client
            except BaseException:
                self._cutover = False
                self._reboot_fence = False
                self._reboot_reject_new = False
                self._condition.notify_all()
                raise

    async def commit_cutover(
        self,
        client: FunctionWorkerClient,
        metadata: Mapping[str, Any],
    ) -> None:
        async with self._condition:
            if not self._cutover:
                raise FunctionWorkerError(f"Agent {self.name!r} has no active cutover")
            self._client = client
            self.metadata = dict(metadata)
            self._offline_error = None
            self._cutover = False
            self._reboot_fence = False
            self._reboot_reject_new = False
            self._condition.notify_all()

    async def abort_cutover(self) -> None:
        async with self._condition:
            self._cutover = False
            self._reboot_fence = False
            self._reboot_reject_new = False
            self._condition.notify_all()

    async def close_route(self, message: str) -> None:
        async with self._condition:
            self._offline_error = str(message)
            self._cutover = False
            self._reboot_fence = False
            self._reboot_reject_new = False
            self._condition.notify_all()

    async def _route(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float = WORKER_REQUEST_TIMEOUT_SECONDS,
    ) -> Any:
        async with self._condition:
            while self._cutover:
                if self._reboot_reject_new:
                    raise FunctionWorkerDisconnected(
                        f"Agent {self.name!r} is rebooting; retry after it is online"
                    )
                await self._condition.wait()
            if self._offline_error is not None:
                raise FunctionWorkerDisconnected(self._offline_error)
            client = self._client
            self._route_inflight += 1
        try:
            return await client.call(method, params, timeout=timeout)
        finally:
            async with self._condition:
                self._route_inflight -= 1
                if self._route_inflight == 0:
                    self._condition.notify_all()

    async def refresh_identity_metadata(
        self,
        *,
        display_name: str,
        emoji: str,
    ) -> None:
        await self._route(
            "worker.identity.refresh",
            {
                "display_name": str(display_name),
                "emoji": str(emoji),
            },
        )

    async def enqueue_request(
        self,
        chat_id: int,
        prompt: str,
        source: str,
        summary: str,
        silent: bool = False,
        is_retry: bool = False,
        deliver_to_telegram: bool = True,
        skip_memory_injection: bool = False,
        habit_learning_eligible: bool = True,
        skill_id: str | None = None,
        scheduler_context: Mapping[str, str] | None = None,
        request_metadata: Mapping[str, Any] | None = None,
        request_content: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> str | None:
        result = await self._route(
            "runtime.enqueue_request",
            {
                "chat_id": int(chat_id),
                "prompt": str(prompt),
                "source": str(source),
                "summary": str(summary),
                "silent": bool(silent),
                "is_retry": bool(is_retry),
                "deliver_to_telegram": bool(deliver_to_telegram),
                "skip_memory_injection": bool(skip_memory_injection),
                "habit_learning_eligible": bool(habit_learning_eligible),
                "skill_id": skill_id,
                "scheduler_context": dict(scheduler_context or {}),
                "request_metadata": dict(request_metadata or {}),
                "request_content": dict(request_content or {}) if request_content else None,
                "idempotency_key": idempotency_key,
            },
        )
        if result:
            self._outstanding_request_ids.add(str(result))
        return None if result is None else str(result)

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
        result = await self._route(
            "runtime.enqueue_api_text",
            {
                "text": str(text),
                "source": str(source),
                "deliver_to_telegram": bool(deliver_to_telegram),
                "chat_id": chat_id,
                "request_metadata": dict(request_metadata or {}),
                "idempotency_key": idempotency_key,
            },
        )
        if result:
            self._outstanding_request_ids.add(str(result))
        return None if result is None else str(result)

    async def enqueue_startup_bootstrap(self, chat_id: int) -> bool:
        return bool(
            await self._route(
                "runtime.enqueue_startup_bootstrap",
                {"chat_id": int(chat_id)},
            )
        )

    async def deliver_telegram_update(self, update: Mapping[str, Any]) -> bool:
        return bool(
            await self._route(
                "runtime.telegram_update",
                {"update": dict(update)},
            )
        )

    async def enqueue_api_media(
        self,
        local_path: Path,
        media_kind: str,
        filename: str,
        caption: str = "",
        emoji: str = "",
        source: str = "api",
        deliver_to_telegram: bool = True,
        request_metadata: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> str | None:
        result = await self._route(
            "runtime.enqueue_api_media",
            {
                "local_path": str(local_path),
                "media_kind": str(media_kind),
                "filename": str(filename),
                "caption": str(caption),
                "emoji": str(emoji),
                "source": str(source),
                "deliver_to_telegram": bool(deliver_to_telegram),
                "request_metadata": dict(request_metadata or {}),
                "idempotency_key": idempotency_key,
            },
        )
        if isinstance(result, Mapping):
            from orchestrator.runtime_media import VoiceIngressError
            from orchestrator.voice_transcription_result import TranscriptionFailure

            failure = TranscriptionFailure.from_dict(result.get("failure"))
            if (result.get("type") == "hashi.voice-admission-rejection"
                    and type(result.get("version")) is int and result.get("version") == 1
                    and isinstance(result.get("code"), str)
                    and result.get("code") in {"voice_transcription_unavailable", "voice_transcription_empty"}
                    and failure is not None):
                raise VoiceIngressError(str(result["code"]), failure=failure.as_dict())
            raise FunctionWorkerError("Invalid media admission result; verify the original request")
        if result:
            self._outstanding_request_ids.add(str(result))
        return None if result is None else str(result)

    async def _send_text(self, chat_id: int, text: str, **kwargs: Any) -> bool:
        result = await self._route(
            "runtime.send_text",
            {"chat_id": int(chat_id), "text": str(text), "kwargs": kwargs},
        )
        if isinstance(result, Mapping):
            if result.get("sent") is True:
                return True
            error = result.get("error")
            if isinstance(error, Mapping):
                raise TelegramDeliveryError.from_mapping(error)
            raise TelegramDeliveryError(
                "delivery_not_confirmed",
                retryable=True,
                permanent=False,
                reason="worker_returned_no_delivery_receipt",
            )
        # Compatibility with an older Function generation during cutover.
        return bool(result)

    async def send_long_message(
        self,
        chat_id: int,
        text: str,
        request_id: str | None = None,
        purpose: str = "response",
        parse_mode: str | None = None,
        publication_key: str | None = None,
    ) -> tuple[float, int]:
        result = await self._route(
            "runtime.send_long_message",
            {
                "chat_id": int(chat_id),
                "text": str(text),
                "request_id": request_id,
                "purpose": str(purpose),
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
        result = await self._route(
            "runtime.run_job_now",
            {"job": dict(job), "kind": kind},
        )
        return bool(result[0]), str(result[1])

    async def archive_hchat_reply(
        self,
        *,
        from_agent: str,
        from_instance: str = "",
        text: str,
        message_id: str = "",
    ) -> bool:
        """Store an HChat reply in the Agent's own Worker."""

        return bool(
            await self._route(
                "runtime.archive_hchat_reply",
                {
                    "from_agent": str(from_agent),
                    "from_instance": str(from_instance),
                    "text": str(text),
                    "message_id": str(message_id),
                },
            )
        )

    async def invoke_scheduler_skill(
        self,
        skill_id: str,
        args: str,
        task_id: str,
        *,
        scheduler_context: Mapping[str, str] | None = None,
    ) -> tuple[bool, str | None]:
        result = await self._route(
            "runtime.invoke_scheduler_skill",
            {
                "skill_id": skill_id,
                "args": args,
                "task_id": task_id,
                "scheduler_context": dict(scheduler_context or {}),
            },
        )
        return bool(result[0]), result[1]

    async def invoke_scheduler_automation(
        self,
        automation_id: str,
        args: str,
        task_id: str,
    ) -> tuple[bool, str | None]:
        result = await self._route(
            "runtime.invoke_scheduler_automation",
            {"automation_id": automation_id, "args": args, "task_id": task_id},
        )
        return bool(result[0]), result[1]

    async def invoke_her_dream(
        self,
        *,
        task_id: str,
        scheduled_for: str | None = None,
    ) -> tuple[bool, str | None]:
        result = await self._route(
            "runtime.invoke_her_dream",
            {"task_id": task_id, "scheduled_for": scheduled_for},
        )
        return bool(result[0]), result[1]

    def export_daily_transcript(self, cutoff_dt: datetime) -> bool:
        # Scheduler calls this synchronous compatibility method.  The worker's
        # transcript is already a shared durable file, so export locally using
        # the stable path while execution remains isolated.
        from orchestrator.transcript_export import export_daily_transcript

        return export_daily_transcript(
            Path(self.transcript_log_path),
            self.workspace_dir / "journals",
            cutoff_dt,
        )

    async def cos_query(self, question: str) -> dict[str, Any]:
        return dict(
            await self._route(
                "runtime.cos_query",
                {"question": str(question)},
            )
            or {}
        )

    async def phone_action_operation(self, operation: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        from orchestrator.frontend_call.contract import PHONE_ACTION_ERROR_KEY

        result = dict(
            await self._route(
                "runtime.phone_action",
                {"operation": operation, "payload": dict(payload)},
                timeout=(
                    get_setting("call.speak_rpc_timeout_s")
                    if operation == "call_speak"
                    else 12
                ),
            )
            or {}
        )
        failure = result.get(PHONE_ACTION_ERROR_KEY)
        if isinstance(failure, Mapping):
            raise PhoneActionFailed(
                str(failure.get("code") or ""),
                int(failure.get("status") or 502),
                str(failure.get("message") or ""),
            )
        return result

    async def cancel_session_run(
        self, *, owner_id: str, session_id: str, run_id: str,
        request_id: str, reason: str,
    ) -> dict[str, Any]:
        return dict(await self._route("runtime.cancel_session_run", {
            "owner_id": owner_id, "session_id": session_id, "run_id": run_id,
            "request_id": request_id, "reason": reason,
        }, timeout=12) or {})

    async def arm_reboot_capture(
        self, operation_id: str, *, timeout: float = 12
    ) -> dict[str, Any]:
        """Let this operation's stop record exactly what it removes."""
        return dict(
            await self._route(
                "runtime.reboot_capture_arm",
                {"operation_id": str(operation_id)},
                timeout=timeout,
            )
            or {}
        )

    async def disarm_reboot_capture(
        self, operation_id: str, *, timeout: float = 12
    ) -> dict[str, Any]:
        """Drop the record of an operation that will not cut over."""
        return dict(
            await self._route(
                "runtime.reboot_capture_disarm",
                {"operation_id": str(operation_id)},
                timeout=timeout,
            )
            or {}
        )

    async def resume_after_reboot(
        self,
        pending: Sequence[Mapping[str, Any]] = (),
        *,
        interrupted: Sequence[Mapping[str, Any]] = (),
        operation_id: str = "",
        timeout: float = 60,
    ) -> dict[str, Any]:
        """Re-admit the exact work an operation's stop removed."""
        return dict(
            await self._route(
                "runtime.reboot_resume",
                {
                    "pending": [dict(item) for item in pending],
                    "interrupted": [dict(item) for item in interrupted],
                    "operation_id": str(operation_id),
                },
                timeout=timeout,
            )
            or {}
        )

    async def execute_slash_command(
        self,
        text: str,
        *,
        source_channel: str,
        chat_id: int | str | None = None,
        session_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        result = await self._route(
            "runtime.slash",
            {
                "text": text,
                "source_channel": source_channel,
                "chat_id": chat_id,
                "session_metadata": dict(session_metadata or {}),
            },
        )
        return None if result is None else dict(result)

    async def poll_request_activity(
        self,
        request_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return dict(
            await self._route(
                "runtime.activity.poll",
                {
                    "request_id": request_id,
                    "after_sequence": int(after_sequence),
                    "limit": int(limit),
                },
            )
            or {}
        )

    async def decide_native_voice_transcript(
        self,
        *,
        request_id: str,
        transcript_id: str,
        decision: str,
    ) -> bool:
        return bool(
            await self._route(
                "runtime.native_transcript_decide",
                {
                    "request_id": request_id,
                    "transcript_id": transcript_id,
                    "decision": decision,
                },
            )
        )

    async def tui_voice_state(self) -> dict[str, Any]:
        return dict(await self._route("runtime.tui_voice_state") or {})

    async def set_tui_voice_profile(self, profile: str) -> dict[str, Any]:
        return dict(
            await self._route(
                "runtime.tui_voice_profile",
                {"profile": str(profile)},
            )
            or {}
        )

    async def synthesize_tui_speech(
        self,
        text: str,
        request_id: str,
        source_language: str | None = None,
        *,
        operation: str = "generate",
        performance_context: dict | None = None,
        retry_of: str | None = None,
        voice: Mapping[str, Any] | None = None,
        publish: bool = True,
    ) -> dict[str, Any]:
        from orchestrator.voice_synthesizer import VoiceSynthesisError

        result = await self._route(
            "runtime.tui_speech",
            {
                "text": str(text),
                "request_id": str(request_id),
                "source_language": str(source_language or ""),
                "operation": operation,
                "performance_context": performance_context,
                **({"retry_of": retry_of} if retry_of is not None else {}),
                # An explicit selection and a silent synthesis are optional
                # extensions of the same Worker speech call; omitting them keeps
                # every existing caller on the original behaviour.
                **({"voice": dict(voice)} if voice else {}),
                **({"publish": False} if not publish else {}),
            },
            timeout=120,
        )
        try:
            failure = VoiceSynthesisError.from_wire_result(result)
        except ValueError:
            raise FunctionWorkerError("Invalid speech result; verify the original request") from None
        if failure is not None:
            raise failure
        return dict(result or {})

    async def set_command_menu(self, *, chat_id: int, locale: str) -> bool:
        return bool(
            await self._route(
                "runtime.set_command_menu",
                {"chat_id": int(chat_id), "locale": locale},
            )
        )

    def register_request_listener(self, request_id: str, callback: Any) -> None:
        key = str(request_id)
        self._request_listeners.setdefault(key, []).append(callback)
        pending = self._pending_request_results.pop(key, None)
        if pending is not None:
            result = callback(pending)
            if inspect.isawaitable(result):
                asyncio.create_task(result)

    def unregister_request_listener(self, request_id: str, callback: Any) -> None:
        key = str(request_id)
        callbacks = self._request_listeners.get(key)
        if not callbacks:
            return
        self._request_listeners[key] = [item for item in callbacks if item is not callback]
        if not self._request_listeners[key]:
            self._request_listeners.pop(key, None)

    async def notify_request_completed(
        self,
        request_id: str,
        payload: Mapping[str, Any],
    ) -> None:
        key = str(request_id)
        self._outstanding_request_ids.discard(key)
        callbacks = self._request_listeners.pop(key, [])
        result_payload = dict(payload)
        if not callbacks:
            self._pending_request_results[key] = result_payload
            return
        for callback in callbacks:
            result = callback(result_payload)
            if inspect.isawaitable(result):
                await result

    async def fail_outstanding(self, message: str) -> None:
        for request_id in tuple(self._outstanding_request_ids):
            await self.notify_request_completed(
                request_id,
                {
                    "request_id": request_id,
                    "success": False,
                    "text": None,
                    "error": message,
                    "source": "function-worker",
                    "summary": "Worker interrupted",
                },
            )

    def update_metadata(self, client: FunctionWorkerClient, value: Mapping[str, Any]) -> None:
        if client is self._client:
            self.metadata = dict(value)


class FunctionWorkerSupervisor:
    def __init__(self, kernel: Any) -> None:
        self.kernel = kernel
        self._candidates: set[FunctionWorkerClient] = set()
        self._shutting_down = False
        self._recovery_tasks: dict[str, asyncio.Task[Any]] = {}
        self._topology_task: asyncio.Task[Any] | None = None
        self._topology_revision = 0
        self._topology_publish_lock = asyncio.Lock()
        self._published_topology: dict[int, str] = {}
        self._connector_start_tasks: dict[int, asyncio.Task[Any]] = {}
        self._connector_activation_attempted: set[int] = set()
        self._activity = {
            "topology_requests": 0,
            "topology_worker_rpcs": 0,
            "topology_publications": 0,
            "topology_unchanged_skips": 0,
            "topology_suppressed_draining": 0,
            "connector_activation_requests": 0,
            "connector_worker_rpcs": 0,
            "connector_activation_suppressed_draining": 0,
        }
        self._retirement_tasks: dict[FunctionWorkerClient, asyncio.Task[Any]] = {}
        self._qualification_lock = asyncio.Lock()
        self._artifact_lock = asyncio.Lock()
        self._cached_generation: VerifiedFunctionGeneration | None = None
        self._cached_artifact: tuple[str, Path] | None = None
        self.last_qualification_stats: dict[str, Any] = {}
        self.last_materialization_stats: dict[str, Any] = {}
        self.candidate_prepare_timings_ms: dict[str, float] = {}
        self._telegram_ingress: dict[str, CoreTelegramIngress] = {}
        self._telegram_ingress_locks: dict[str, asyncio.Lock] = {}
        self._telegram_ingress_diagnostics: dict[str, TelegramIngressDiagnostics] = {}
        self._telegram_status_failures: dict[str, tuple[str, str]] = {}
        self._telegram_status_warning_task: asyncio.Task[Any] | None = None
        self._last_telegram_status_warning: (
            tuple[tuple[tuple[str, str], ...], float] | None
        ) = None

    def _count_activity(self, name: str, amount: int = 1) -> None:
        activity = getattr(self, "_activity", None)
        if activity is None:
            activity = self._activity = {}
        activity[name] = int(activity.get(name, 0) or 0) + int(amount)

    def qualify_generation(self) -> VerifiedFunctionGeneration:
        started = time.perf_counter()
        observed_stages: list[str] = []

        def observe_stage(name: str, _elapsed_ms: float) -> None:
            observed_stages.append(name)

        generation = probe_function_generation(
            self.kernel,
            timing_callback=observe_stage,
        )
        self.last_qualification_stats = {
            "source": "probe",
            "manifest_hash_count": sum(
                name
                in {
                    "initial_manifest",
                    "final_manifest",
                    "isolated_probe.manifest",
                }
                for name in observed_stages
            ),
            "full_closure_import_count": observed_stages.count(
                "isolated_probe.imports_contract"
            ),
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        return generation

    async def qualified_generation(self) -> VerifiedFunctionGeneration:
        lookup_started = time.perf_counter()
        async with self._qualification_lock:
            cached = self._cached_generation
            if cached is not None:
                try:
                    refreshed = cached.refresh_qualification_seal(
                        self.kernel.runtime_fingerprint
                    )
                except Exception:
                    self._cached_generation = None
                    self._cached_artifact = None
                else:
                    self._cached_generation = refreshed
                    self.last_qualification_stats = {
                        "source": "memory_cache",
                        "manifest_hash_count": int(refreshed is not cached),
                        "full_closure_import_count": 0,
                        "duration_ms": round(
                            (time.perf_counter() - lookup_started) * 1000, 1
                        ),
                    }
                    return refreshed
            disk_cached = await asyncio.to_thread(
                load_qualified_generation_cache,
                self.kernel.paths.bridge_home,
                self.kernel.paths.code_root,
                self.kernel.runtime_fingerprint,
            )
            if disk_cached is not None:
                generation, artifact = disk_cached
                self._cached_generation = generation
                self._cached_artifact = (
                    generation.manifest.generation_id,
                    artifact,
                )
                bridge_logger.info(
                    "Reused qualified Function generation: generation=%s "
                    "modules=%s artifact=%s",
                    generation.manifest.generation_id,
                    len(generation.manifest.entries),
                    artifact,
                )
                self.last_qualification_stats = {
                    "source": "disk_cache",
                    "manifest_hash_count": 1,
                    "full_closure_import_count": 0,
                    "duration_ms": round(
                        (time.perf_counter() - lookup_started) * 1000, 1
                    ),
                }
                return generation
            generation = await asyncio.to_thread(self.qualify_generation)
            self._cached_generation = generation
            self._cached_artifact = None
            return generation

    def remember_generation(self, generation: VerifiedFunctionGeneration) -> None:
        if (
            self._cached_generation is None
            or self._cached_generation.manifest.generation_id
            != generation.manifest.generation_id
        ):
            self._cached_artifact = None
        self._cached_generation = generation

    async def prepare_generation(
        self,
        generation: VerifiedFunctionGeneration | None = None,
        *,
        source_already_verified: bool = False,
    ) -> tuple[VerifiedFunctionGeneration, Path]:
        """Qualify and materialize one generation for any number of Workers.

        ``source_already_verified`` is valid only for the immediate result of
        ``qualified_generation()`` in the same reboot preparation flow.
        """

        preparation_started = time.perf_counter()
        if generation is None:
            generation = await self.qualified_generation()
            source_already_verified = True
        if not source_already_verified:
            await asyncio.to_thread(
                generation.verify_qualified_source,
                self.kernel.runtime_fingerprint,
            )
        generation_id = generation.manifest.generation_id
        async with self._artifact_lock:
            cached = self._cached_artifact
            if (
                cached is not None
                and cached[0] == generation_id
                and cached[1].exists()
            ):
                artifact = cached[1]
                self.last_materialization_stats = {
                    "reused": True,
                    "manifest_hash_count": 0,
                    "duration_ms": round(
                        (time.perf_counter() - preparation_started) * 1000, 1
                    ),
                }
            else:
                artifact = await asyncio.to_thread(
                    materialize_generation_artifact,
                    self.kernel.paths.bridge_home,
                    generation,
                )
                self._cached_artifact = (generation_id, artifact)
                self.last_materialization_stats = {
                    "reused": False,
                    "manifest_hash_count": 1,
                    "duration_ms": round(
                        (time.perf_counter() - preparation_started) * 1000, 1
                    ),
                }
            await asyncio.to_thread(
                persist_qualified_generation_cache,
                self.kernel.paths.bridge_home,
                generation,
                artifact,
            )
        return generation, artifact

    async def reconcile_interrupted_session_runs(
        self,
        agent_name: str,
        *,
        lifecycle_reason: str,
    ) -> list[dict[str, Any]]:
        """Fence durable Runs after an Agent executor disappears.

        The replacement Worker repeats this check before activation.  Doing it
        here as well gives Workbench/API clients an immediate terminal record
        while crash recovery is still preparing.  During early boot the
        Workbench store may not exist yet; in that case activation remains the
        fail-closed reconciliation boundary.
        """

        workbench = getattr(self.kernel, "workbench_api", None)
        store = getattr(workbench, "session_store", None)
        reconcile = getattr(store, "reconcile_incomplete_runs", None)
        if not callable(reconcile):
            return []
        reconciled = await asyncio.to_thread(
            reconcile,
            agent_id=str(agent_name),
        )
        if reconciled:
            bridge_logger.warning(
                "%s: reconciled %s interrupted Session Run(s) at %s",
                agent_name,
                len(reconciled),
                lifecycle_reason,
            )
        return list(reconciled)

    def publish_generation_state(self) -> None:
        per_agent = {
            handle.name: {
                "generation_id": handle.generation_id,
                "source_commit": _generation_receipt_source_commit(
                    handle.client.generation
                ),
                "worker_pid": handle.worker_pid,
                "module_count": int(
                    handle.metadata.get("generation_module_count") or 0
                ),
                "runtime_id": str(handle.metadata.get("runtime_id") or ""),
                "phase": str(handle.metadata.get("worker_phase") or ""),
                "accepting": bool(handle.metadata.get("worker_accepting", False)),
                "adopted_at": handle.metadata.get("worker_adopted_at"),
            }
            for handle in self.kernel.runtimes
            if isinstance(handle, AgentRuntimeHandle)
        }
        generations = {value["generation_id"] for value in per_agent.values()}
        source_commits = {
            value["source_commit"]
            for value in per_agent.values()
            if value["source_commit"]
        }
        aggregate_source_commit = (
            next(iter(source_commits))
            if len(source_commits) == 1
            else "mixed" if source_commits else None
        )
        aggregate = (
            next(iter(generations))
            if len(generations) == 1
            else "mixed"
            if generations
            else "none"
        )
        self.kernel.function_generation = {
            "generation_id": aggregate,
            "source_commit": aggregate_source_commit,
            "worker_model": "per-agent-process",
            "worker_protocol": FUNCTION_WORKER_PROTOCOL_VERSION,
            "per_agent": per_agent,
            "runtime_id": self.kernel.runtime_fingerprint.runtime_id,
        }
        from orchestrator.runtime_handoff import persist
        persist(self.kernel)

    def topology_snapshot(self, *, agent_name: str | None = None) -> dict[str, Any]:
        runtimes = [runtime.get_runtime_metadata() for runtime in self.kernel.runtimes]
        scheduler_snapshot: dict[str, Any] = {}
        scheduler = getattr(self.kernel, "scheduler", None)
        if scheduler is not None and agent_name:
            delayed_reader = getattr(scheduler, "list_delayed_messages_now", None)
            recovery_builder = getattr(scheduler, "build_recovery_context", None)
            if callable(delayed_reader):
                scheduler_snapshot["delayed_messages"] = list(
                    delayed_reader(agent_name) or ()
                )
            if callable(recovery_builder):
                scheduler_snapshot["recovery_context"] = str(
                    recovery_builder(agent_name) or ""
                )
        service_manager = getattr(self.kernel, "service_manager", None)
        api_gateway: dict[str, Any] = {}
        if service_manager is not None:
            snapshot = getattr(service_manager, "api_gateway_state_snapshot", None)
            if callable(snapshot):
                api_gateway = dict(snapshot())
        endpoint_registry = getattr(self.kernel, "endpoint_registry", None)
        service_endpoints = (
            endpoint_registry.snapshot() if endpoint_registry is not None else {}
        )
        capability_broker = getattr(self.kernel, "capability_broker", None)
        if capability_broker is None:
            capabilities = {}
        else:
            topology_status = getattr(capability_broker, "topology_status", None)
            capabilities = (
                topology_status()
                if callable(topology_status)
                else capability_broker.status()
            )
        return {
            "runtimes": runtimes,
            "shared_functions": {
                "pid": os.getpid(),
                "generation_id": getattr(self.kernel, "shared_generation_id", None),
                "source_commit": _kernel_startup_source_commit(self.kernel) or None,
                "adopted_at": getattr(self.kernel, "shared_adopted_at", None),
            },
            "function_workers": [
                {
                    "agent": handle.name,
                    "pid": handle.worker_pid,
                    "generation_id": handle.generation_id,
                    "source_commit": _generation_receipt_source_commit(
                        handle.client.generation
                    ),
                    "adopted_at": handle.metadata.get("worker_adopted_at"),
                    "phase": handle.metadata.get("worker_phase"),
                    "accepting": bool(handle.metadata.get("worker_accepting", False)),
                }
                for handle in self.kernel.runtimes
                if isinstance(handle, AgentRuntimeHandle)
            ],
            "runtime": self.kernel.runtime_fingerprint.to_dict(),
            "kernel_pid": getattr(self.kernel, "kernel_pid", None),
            "core_runtime": (
                self.kernel.core_runtime_fingerprint.to_dict()
                if getattr(self.kernel, "core_runtime_fingerprint", None) is not None else None
            ),
            "starting": sorted(getattr(self.kernel, "_startup_tasks", {})),
            "whatsapp_connected": bool(getattr(self.kernel, "whatsapp", None)),
            "scheduler": scheduler_snapshot,
            "services": {"api_gateway": api_gateway},
            "service_endpoints": service_endpoints,
            "capabilities": capabilities,
        }

    async def start_telegram_ingress(
        self,
        agent_name: str,
        token: str,
        *,
        drop_pending_updates: bool,
    ) -> bool:
        lock = self._telegram_ingress_locks.setdefault(str(agent_name), asyncio.Lock())
        async with lock:
            return await self._start_telegram_ingress(
                agent_name, token, drop_pending_updates=drop_pending_updates
            )

    async def _start_telegram_ingress(
        self, agent_name: str, token: str, *, drop_pending_updates: bool
    ) -> bool:
        name = str(agent_name)
        if not str(token or "").strip():
            return False
        from orchestrator.telegram_transport import bot_api_root, bot_api_kwargs
        handle = self.kernel._runtime_map().get(name)
        projection = self._telegram_summary()
        if projection is not None:
            projection.refresh_configuration()
            projection.update_handle(name, handle)
        config = getattr(handle, "config", None)
        # A route handle exposes only a partial configuration descriptor.
        # Connector endpoints come from the trusted instance-config owner.
        load_raw = getattr(self.kernel, "_load_raw_config", None)
        if callable(load_raw):
            raw = load_raw()
            row = next((a for a in raw.get("agents", ()) if a.get("name") == name), None)
            if row is not None:
                config = SimpleNamespace(extra=dict(row.get("extra") or {}))
        api_root = bot_api_root(config)
        existing = self._telegram_ingress.get(name)
        if projection is not None and existing is not None:
            projection.update_ingress(name, existing)
        if (existing is not None and existing.token == str(token)
                and getattr(existing, "api_root", None) == api_root
                and (
                    existing.is_running
                    or getattr(existing, "permanent_failure_reason", None) is not None
                    or getattr(self.kernel, "_handoff_draining", False)
                )):
            return True
        same_bot = existing is not None and existing.token == str(token)
        previous_offset = None
        if existing is not None:
            await existing.stop()
            if same_bot:
                previous_offset = getattr(existing, "acknowledged_offset", existing.offset)

        diagnostics = TelegramIngressDiagnostics(bridge_home=self.kernel.paths.bridge_home,
            instance_id=str(getattr(self.kernel.global_cfg, "instance_id", "unknown")),
            agent=name, generation_id=str(getattr(self.kernel, "shared_generation_id", "unknown")), token=str(token))
        self._telegram_ingress_diagnostics[name] = diagnostics
        if projection is not None:
            projection.update_diagnostics(name, diagnostics)
        transport = {}
        if api_root:
            from telegram import Bot
            transport["bot_factory"] = lambda bot_token: Bot(bot_token, **bot_api_kwargs(config))
        ingress = CoreTelegramIngress(
            **transport,
            agent_name=name,
            token=str(token),
            handle_lookup=lambda target: self.kernel._runtime_map().get(target),
            status_callback=lambda connected: self.set_worker_telegram_status(name, connected),
            checkpoint_callback=lambda offset: self._checkpoint_telegram_offset(
                name, offset, bot_fingerprint=telegram_bot_fingerprint(token)
            ),
            diagnostics=diagnostics,
            diagnostic_home=self.kernel.paths.bridge_home,
            instance_id=str(getattr(self.kernel.global_cfg, "instance_id", "unknown")),
            generation_id=str(getattr(self.kernel, "shared_generation_id", "unknown")),
        )
        offsets = getattr(self.kernel, "_handoff_offsets", {})
        bot_offsets = getattr(self.kernel, "_handoff_bot_offsets", {})
        if same_bot:
            ingress.offset = previous_offset
            drop_pending_updates = False
        elif existing is None and name in bot_offsets:
            saved = bot_offsets[name]
            if saved.get("bot_fingerprint") == telegram_bot_fingerprint(token):
                ingress.offset = saved.get("offset")
            drop_pending_updates = False
        elif existing is None and name in offsets:
            ingress.offset = offsets[name]
            drop_pending_updates = False
        ingress.api_root = api_root
        ingress.drop_pending_on_start = drop_pending_updates
        # Register before start so a failed initialization remains queryable.
        self._telegram_ingress[name] = ingress
        if projection is not None:
            projection.update_ingress(name, ingress)
        self._checkpoint_telegram_offset(
            name, ingress.offset, bot_fingerprint=telegram_bot_fingerprint(token)
        )
        if not getattr(self.kernel, "_handoff_draining", False):
            await ingress.start(drop_pending_updates=drop_pending_updates)
        return True

    def _checkpoint_telegram_offset(
        self, name: str, offset: int | None, *, bot_fingerprint: str | None = None
    ) -> None:
        if getattr(self.kernel, "_shared_committed", False):
            from orchestrator.runtime_handoff import checkpoint_offset
            checkpoint_offset(
                self.kernel.paths.bridge_home, name, offset, bot_fingerprint=bot_fingerprint
            )

    async def stop_telegram_ingress(self, agent_name: str) -> None:
        lock = self._telegram_ingress_locks.setdefault(str(agent_name), asyncio.Lock())
        async with lock:
            ingress = self._telegram_ingress.pop(str(agent_name), None)
            if ingress is not None:
                await ingress.stop(notify_status=False)
            projection = self._telegram_summary()
            if projection is not None:
                projection.update_ingress(str(agent_name), None)

    async def _disconnect_telegram_ingress(self, agent_name: str) -> None:
        """Stop one Agent's ingress and clear every trace of its credential.

        ``stop_telegram_ingress`` alone leaves the diagnostics entry behind, so
        ``telegram_ingress_snapshot`` would still report ``configured`` and a
        later connector activation could resurrect the ingress from the
        in-memory token. The committed removal must instead clear diagnostics,
        failure evidence and the in-memory token under the same lock.
        """
        name = str(agent_name)
        lock = self._telegram_ingress_locks.setdefault(name, asyncio.Lock())
        async with lock:
            ingress = self._telegram_ingress.pop(name, None)
            if ingress is not None:
                await ingress.stop(notify_status=False)
            self._telegram_ingress_diagnostics.pop(name, None)
            self._telegram_status_failures.pop(name, None)
            handle = self.kernel._runtime_map().get(name)
            token_key = getattr(
                getattr(handle, "config", None), "telegram_token_key", None
            ) or name
            secrets = getattr(self.kernel, "secrets", None)
            if isinstance(secrets, dict):
                secrets.pop(token_key, None)
            projection = self._telegram_summary()
            if projection is not None:
                projection.update_ingress(name, None)
                projection.update_diagnostics(name, None)

    def telegram_ingress_running(self, agent_name: str) -> bool:
        ingress = self._telegram_ingress.get(str(agent_name))
        return bool(ingress is not None and ingress.is_running)

    async def disconnect_agent_telegram(self, agent_name: str) -> tuple[bool, str]:
        """Kernel-side cleanup plus a confirmed Worker-side connector stop.

        The kernel cleanup (ingress, diagnostics, failure evidence, in-memory
        token) runs first so a Worker that is already gone cannot resurrect the
        connection. The running Worker is then told to stop its own Telegram
        connector - connect retry loop, command-menu task, outbound
        Application and in-memory credential - without touching the Agent's
        local work. Success is only reported once the Worker confirms.
        """
        name = str(agent_name or "").strip()
        await self._disconnect_telegram_ingress(name)
        projection = self._telegram_summary()
        if projection is not None:
            projection.refresh_configuration()
        # The credential removal is already committed: ingress, diagnostics,
        # failure evidence and the in-memory token are gone. Re-derive the
        # published startup issues from that committed state here, in the
        # lifecycle both entries share (the Workbench removal handler and the
        # /telegram disconnect command). Waiting for an unrelated connector
        # event left the removed Agent advertised as telegram-unavailable -
        # a Worker-side permanent-failure reason change cannot trigger it
        # because the connected/permanent-failure pair stays the same.
        self._reconcile_connector_health("telegram_disconnect")
        # The kernel runtime map is keyed by the canonical Agent name.
        handle = self.kernel._runtime_map().get(name)
        if handle is None:
            handle = self.kernel._runtime_map().get(name.casefold())
        client = getattr(handle, "client", None) if handle is not None else None
        call = getattr(client, "call", None)
        if not callable(call):
            # No live Worker means no live connector: nothing left to stop, so
            # the runtime side of the disconnect is complete by construction.
            return True, "telegram disconnected; runtime not active"
        try:
            receipt = await call("worker.telegram_disconnect", {})
        except Exception as exc:
            bridge_logger.warning(
                "Worker telegram stop request failed: agent=%s error_type=%s",
                name,
                type(exc).__name__,
            )
            return False, f"telegram_disconnect_worker_error:{type(exc).__name__}"
        if (
            isinstance(receipt, dict)
            and receipt.get("ok")
            and receipt.get("telegram_stopped")
            and receipt.get("application_stopped") is True
        ):
            return True, "telegram disconnected"
        return False, "telegram_disconnect_runtime_unconfirmed"

    def _reconcile_connector_health(self, reason: str) -> None:
        """Recompute the published startup/connector health after a runtime change.

        ``StartupManager.reconcile_connector_status`` owns the startup issues
        that the Agent overview and the terminal summary read. The connector
        projections refreshed by a disconnect are a different view, so without
        this call a committed removal keeps advertising a connector that is
        already gone.

        Mirrors the guard used by the metadata-driven callers: while a handoff
        is draining or a connector activation is still in flight the startup
        health belongs to that lifecycle and an out-of-band recompute would
        race it. The recomputation is idempotent and only re-renders when a
        degradation actually flips, so a redundant call is harmless.
        """
        if not getattr(self.kernel, "_shared_committed", False):
            return
        if getattr(self.kernel, "_handoff_draining", False):
            return
        if getattr(self.kernel, "_connector_activation_pending", False):
            return
        startup = getattr(self.kernel, "startup_manager", None)
        reconcile = getattr(startup, "reconcile_connector_status", None)
        if not callable(reconcile):
            return
        try:
            reconcile()
        except Exception as exc:
            # The credential/stop change is already committed; a health view
            # failure must never turn it into a retryable failure.
            bridge_logger.warning(
                "Startup health reconcile after %s failed: error_type=%s",
                reason,
                type(exc).__name__,
            )

    def _telegram_summary(self):
        projection = getattr(self, "_telegram_summary_projection", None)
        if projection is not None:
            return projection
        paths = getattr(self.kernel, "paths", None)
        config_path = getattr(paths, "config_path", None)
        secrets_path = getattr(paths, "secrets_path", None)
        if not config_path or not secrets_path:
            return None
        from orchestrator.telegram_status_projection import TelegramStatusProjection

        projection = TelegramStatusProjection(config_path, secrets_path)
        self._telegram_summary_projection = projection
        return projection

    def telegram_ingress_snapshot(self, agent_name: str) -> dict[str, Any]:
        ingress = self._telegram_ingress.get(str(agent_name))
        diagnostics = self._telegram_ingress_diagnostics.get(str(agent_name))
        fingerprint = telegram_bot_fingerprint(ingress.token) if ingress is not None else None
        handle = self.kernel._runtime_map().get(str(agent_name))
        expected = getattr(handle, "metadata", {}).get("telegram_bot_fingerprint")
        return {
            "configured": ingress is not None or diagnostics is not None or bool(self._telegram_token(agent_name)),
            "running": bool(ingress is not None and ingress.is_running),
            "connected": bool(ingress is not None and ingress.connected
                              and expected and fingerprint == expected),
            "bot_fingerprint": fingerprint,
            "offset": None if ingress is None else ingress.offset,
            "diagnostics": None if diagnostics is None else diagnostics.snapshot(),
        }

    def _telegram_token(self, agent_name: str) -> str:
        handle = self.kernel._runtime_map().get(str(agent_name))
        config = getattr(handle, "config", None)
        key = getattr(config, "telegram_token_key", str(agent_name))
        token = str(getattr(self.kernel, "secrets", {}).get(key) or "").strip()
        fingerprint = getattr(handle, "metadata", {}).get("telegram_bot_fingerprint")
        if fingerprint and telegram_bot_fingerprint(token) != fingerprint:
            # A save is not adoption. Keep the previous Bot's transport until
            # its Worker has switched; never feed new-Bot updates to an old Bot.
            existing = self._telegram_ingress.get(str(agent_name))
            if existing is not None and telegram_bot_fingerprint(existing.token) == fingerprint:
                return existing.token
            return ""
        return token

    def telegram_ingress_diagnostics(self, agent_name: str, *, limit: int = 20) -> dict[str, Any]:
        diagnostics = self._telegram_ingress_diagnostics.get(str(agent_name))
        if diagnostics is None:
            return {"ok": False, "code": "telegram_ingress_not_configured"}
        return diagnostics.read(limit=limit)

    def _queue_telegram_status_warning(self, agent_name: str, exc: Exception) -> None:
        name = str(agent_name)
        error = safe_error(exc, stage="status_propagation")
        diagnostics = self._telegram_ingress_diagnostics.get(name)
        if diagnostics is not None:
            diagnostics.failure(exc, stage="status_propagation", retry_seconds=None)
        self._telegram_status_failures[name] = (error["type"], error["reason"])
        bridge_logger.debug(
            "Function Worker Telegram status propagation failed: agent=%s error=%s: %s",
            name,
            error["type"],
            error["reason"],
        )
        task = self._telegram_status_warning_task
        if task is None or task.done():
            self._telegram_status_warning_task = asyncio.create_task(
                self._publish_telegram_status_warning(),
                name="telegram-status-warning",
            )

    async def _publish_telegram_status_warning(self) -> None:
        await asyncio.sleep(TELEGRAM_STATUS_WARNING_DEBOUNCE_SECONDS)
        if self._shutting_down or bool(getattr(self.kernel, "is_stopping", False)):
            self._telegram_status_failures.clear()
            return
        failures = dict(self._telegram_status_failures)
        self._telegram_status_failures.clear()
        if not failures:
            return
        names = tuple(sorted(failures))
        signature = tuple(
            sorted((name, details[0]) for name, details in failures.items())
        )
        now = asyncio.get_running_loop().time()
        previous = self._last_telegram_status_warning
        if (
            previous is not None
            and previous[0] == signature
            and now - previous[1] < TELEGRAM_STATUS_WARNING_COOLDOWN_SECONDS
        ):
            return
        self._last_telegram_status_warning = (signature, now)
        global_cfg = getattr(self.kernel, "global_cfg", None)
        instance_id = str(
            getattr(global_cfg, "instance_id", None)
            or getattr(getattr(self.kernel, "paths", None), "instance_id", None)
            or "HASHI"
        ).upper()
        agents = ", ".join(names)
        error_types = ", ".join(
            sorted({details[0] for details in failures.values()})
        )
        message = (
            f"{instance_id} Telegram status synchronisation was interrupted for "
            f"{len(names)} Function Worker(s): {agents}.\n"
            "Cause: Core could not deliver the Telegram connection-state update "
            f"to those Worker IPC channels ({error_types}).\n"
            "Impact: Worker Telegram availability metadata may be temporarily stale. "
            "This status update failure does not itself stop an active task; a disconnected Worker may still affect its own task.\n"
            "System response: Core Telegram ingress keeps its normal retry loop active and will resynchronise status on the next connection transition; Worker recovery is handled separately.\n"
            "Action: no immediate action is required. If this persists, check the function_workers and telegram_ingress fields in /api/health.\n"
            "Diagnostic code: telegram_status_channel_disconnected"
        )
        logger.warning(message)
        bridge_logger.warning(message)

    async def set_worker_telegram_status(
        self,
        agent_name: str,
        connected: bool,
    ) -> None:
        name = str(agent_name)
        handle = self.kernel._runtime_map().get(name)
        if not isinstance(handle, AgentRuntimeHandle):
            return
        if self._shutting_down or bool(getattr(self.kernel, "is_stopping", False)):
            handle.metadata["telegram_ingress_connected"] = bool(connected)
            bridge_logger.debug(
                "Skipped Function Worker Telegram status propagation during shutdown: agent=%s connected=%s",
                name,
                bool(connected),
            )
            return
        failed = False
        try:
            client = handle.client
            result = await client.call(
                "worker.telegram_status",
                {"connected": bool(connected)},
                timeout=2.0,
            )
        except Exception as exc:
            failed = True
            self._queue_telegram_status_warning(name, exc)
        else:
            self._telegram_status_failures.pop(name, None)
            metadata = dict(result.get("metadata") or {})
            if metadata:
                handle.update_metadata(client, metadata)
        # Ingress truth still changes when Worker IPC cannot refresh metadata.
        startup = getattr(self.kernel, "startup_manager", None)
        reconcile = getattr(startup, "reconcile_connector_status", None)
        if (callable(reconcile) and getattr(self.kernel, "_shared_committed", False)
                and not getattr(self.kernel, "_handoff_draining", False)
                and not getattr(self.kernel, "_connector_activation_pending", False)):
            reconcile()
        return not failed

    @timed("supervisor.prepare_worker")
    async def prepare_worker(
        self,
        agent_name: str,
        generation: VerifiedFunctionGeneration | None = None,
        *,
        generation_root: Path | None = None,
    ) -> FunctionWorkerClient:
        preparation_started = time.perf_counter()
        if generation_root is None:
            generation, artifact = await self.prepare_generation(generation)
        else:
            if generation is None:
                raise FunctionWorkerError(
                    "A reused Function Worker artifact requires its generation receipt"
                )
            artifact = generation_root
        nonce = uuid4().hex
        worker_runtime = self.kernel.runtime_fingerprint.to_dict()
        bootstrap = {
            "entrypoint": "orchestrator.function_worker_host:run_function_worker",
            "protocol": FUNCTION_WORKER_PROTOCOL_VERSION,
            "protocol_features": [WORKER_LOG_RELAY_FEATURE],
            "nonce": nonce,
            "agent_name": str(agent_name),
            "code_root": str(self.kernel.paths.code_root),
            "bridge_home": str(self.kernel.paths.bridge_home),
            "generation_root": str(artifact),
            "runtime": worker_runtime,
            "manifest": generation.manifest.to_dict(),
            "topology": self.topology_snapshot(agent_name=agent_name),
        }
        with span("worker.launch_and_admission", agent=agent_name):
            # The supervisor qualified/materialized this exact generation once
            # before admitting any Agent.  Worker launches reuse that
            # in-process fact and retain private-channel identity admission.
            process, parent_connection = await launch_function_process_async(
                bootstrap,
                generation_already_verified=True,
            )
        client = FunctionWorkerClient(
            supervisor=self,
            agent_name=agent_name,
            generation=generation,
            generation_root=artifact,
            nonce=nonce,
            process=process,
            connection=parent_connection,
        )
        self._candidates.add(client)
        client.start()
        try:
            with span("worker.wait_ready", agent=agent_name, worker_pid=getattr(client, "pid", None)):
                await client.wait_ready()
        except (Exception, asyncio.CancelledError):
            await client.shutdown(force=True)
            self._candidates.discard(client)
            raise
        self.candidate_prepare_timings_ms[agent_name] = round(
            (time.perf_counter() - preparation_started) * 1000,
            1,
        )
        return client

    @timed("supervisor.activate_worker")
    async def activate_new_worker(
        self,
        client: FunctionWorkerClient,
    ) -> dict[str, Any]:
        result = await client.call("worker.activate")
        metadata = dict(result.get("metadata") or {})
        if metadata.get("worker_phase") != "ACTIVE":
            raise FunctionWorkerError(
                f"Worker {client.agent_name!r} activation returned no ACTIVE receipt"
            )
        client.metadata = metadata
        self._candidates.discard(client)
        return metadata

    async def create_active_handle(
        self,
        agent_name: str,
        generation: VerifiedFunctionGeneration | None = None,
        *,
        generation_root: Path | None = None,
    ) -> AgentRuntimeHandle:
        client = await self.prepare_worker(
            agent_name,
            generation,
            generation_root=generation_root,
        )
        try:
            metadata = await self.activate_new_worker(client)
        except Exception:
            await client.shutdown(force=True)
            raise
        return AgentRuntimeHandle(self.kernel, client, metadata)

    async def cutover_handle(
        self,
        handle: AgentRuntimeHandle,
        candidate: FunctionWorkerClient,
        *,
        drain_timeout: float = WORKER_DRAIN_TIMEOUT_SECONDS,
    ) -> tuple[FunctionWorkerClient, dict[str, Any]]:
        old = await handle.begin_cutover()
        old_quiesced = False
        try:
            await old.call(
                "worker.quiesce",
                {"timeout": float(drain_timeout)},
                timeout=float(drain_timeout) + 10.0,
            )
            old_quiesced = True
            verify = getattr(
                candidate.generation,
                "verify_qualification_seal",
                candidate.generation.verify_qualified_source,
            )
            await asyncio.to_thread(verify, self.kernel.runtime_fingerprint)
            metadata = await self.activate_new_worker(candidate)
            await handle.commit_cutover(candidate, metadata)
            return old, metadata
        except Exception:
            try:
                if old_quiesced and old.process.is_alive():
                    await old.call("worker.resume", timeout=30.0)
            finally:
                await handle.abort_cutover()
                await candidate.shutdown(force=True)
                self._candidates.discard(candidate)
            raise

    async def commit_handles_atomically(
        self,
        assignments: Mapping[
            AgentRuntimeHandle,
            tuple[FunctionWorkerClient, Mapping[str, Any]],
        ],
    ) -> None:
        """Publish every new route before waking any waiting request."""

        prepared = [
            (handle, client, dict(metadata))
            for handle, (client, metadata) in assignments.items()
        ]
        prepared.sort(key=lambda item: item[0].name)
        acquired: list[asyncio.Condition] = []
        try:
            # Acquire every route gate before changing the first pointer.  A
            # cancellation while acquiring therefore leaves every generation
            # untouched.  Once all gates are held, the commit and notifications
            # contain no await point and cannot be observed half-applied.
            for handle, _client, _metadata in prepared:
                await handle._condition.acquire()
                acquired.append(handle._condition)
            for handle, _client, _metadata in prepared:
                if not handle._cutover:
                    raise FunctionWorkerError(
                        f"Agent {handle.name!r} has no active cutover"
                    )

            previous = [
                (
                    handle,
                    handle._client,
                    handle.metadata,
                    handle._offline_error,
                    handle._cutover,
                )
                for handle, _client, _metadata in prepared
            ]
            try:
                for handle, client, metadata in prepared:
                    handle._client = client
                    handle.metadata = metadata
                    handle._offline_error = None
                    handle._cutover = False
            except BaseException:
                for handle, client, metadata, offline_error, cutover in previous:
                    handle._client = client
                    handle.metadata = metadata
                    handle._offline_error = offline_error
                    handle._cutover = cutover
                raise
            for handle, _client, _metadata in prepared:
                handle._condition.notify_all()
        finally:
            for condition in reversed(acquired):
                condition.release()

    def schedule_topology(self) -> None:
        """Coalesce post-commit notifications; no peer/network on the caller path."""
        if self._shutting_down:
            return
        if getattr(self.kernel, "_handoff_draining", False):
            return
        FunctionWorkerSupervisor._count_activity(self, "topology_requests")
        self._topology_revision += 1
        if self._topology_task is None or self._topology_task.done():
            self._topology_task = asyncio.create_task(
                self._refresh_topology(), name="worker-topology-refresh"
            )

    async def _refresh_topology(self) -> None:
        while not self._shutting_down:
            revision = self._topology_revision
            try:
                published = await self.broadcast_topology()
                if published is False:
                    await asyncio.sleep(2)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                bridge_logger.exception("Topology refresh deferred")
                await asyncio.sleep(2)
                continue
            if revision == self._topology_revision:
                return

    def retire_workers(self, clients) -> None:
        """Retain ownership until each already-fenced Worker has exited."""
        for client in clients:
            if client in self._retirement_tasks:
                continue
            key = id(client)
            getattr(self, "_published_topology", {}).pop(key, None)
            getattr(self, "_connector_activation_attempted", set()).discard(key)
            task = asyncio.create_task(client.shutdown(force=True),
                                       name=f"worker-retire:{client.agent_name}")
            self._retirement_tasks[client] = task
            def settled(done, client=client):
                self._retirement_tasks.pop(client, None)
                if not done.cancelled() and done.exception() is not None:
                    bridge_logger.error("Retired Worker cleanup failed for %s: %s",
                                        client.agent_name, type(done.exception()).__name__)
            task.add_done_callback(settled)

    async def _publish_worker_topology(
        self, handle, client, snapshot, snapshot_digest
    ) -> None:
        if handle.client is not client or self._shutting_down:
            return
        FunctionWorkerSupervisor._count_activity(self, "topology_worker_rpcs")
        await client.call("worker.topology", snapshot, timeout=30.0)
        if handle.client is client and not self._shutting_down:
            self._published_topology[id(client)] = snapshot_digest

    def activate_worker_connectors(self, agent_name: Any = None) -> None:
        """Grant connector ownership explicitly after a committed route change.

        Topology publication deliberately does not call this method.  Connector
        recovery is a separate lifecycle operation and therefore cannot turn an
        unchanged topology notification into external network work.
        """

        # Initial and replacement Agent routes are assembled while the shared
        # Functions process is fenced.  Each Agent lifecycle reaches this
        # owner, but no connector may be granted until the shared commit.  Do
        # not traverse every installed route for those guaranteed no-ops; the
        # one post-commit activation owns the complete installed set.
        if getattr(self.kernel, "_handoff_draining", False):
            FunctionWorkerSupervisor._count_activity(
                self, "connector_activation_suppressed_draining"
            )
            return
        FunctionWorkerSupervisor._count_activity(
            self, "connector_activation_requests"
        )
        if agent_name is None:
            selected = None
        elif isinstance(agent_name, str):
            selected = {agent_name}
        else:
            selected = {str(name) for name in agent_name}
        for handle in list(self.kernel.runtimes):
            if not isinstance(handle, AgentRuntimeHandle):
                continue
            if selected is not None and handle.name not in selected:
                continue
            self._schedule_worker_connectors(handle, handle.client)

    async def activate_committed_connectors(
        self,
        agent_name: Any = None,
        *,
        refresh_configuration: bool = False,
    ) -> None:
        """Reconcile only connectors owned by committed Agent routes.

        A focused reboot may adopt a new credential revision.  Refreshing the
        instance configuration belongs here, not in topology publication.  A
        healthy ingress with the same token is reused by ``start_telegram_ingress``.
        """

        if agent_name is None:
            selected = None
        elif isinstance(agent_name, str):
            selected = {agent_name}
        else:
            selected = {str(name) for name in agent_name}

        if refresh_configuration:
            reload_configuration = getattr(self.kernel, "_load_config_bundle", None)
            if callable(reload_configuration):
                try:
                    reload_configuration()
                except Exception as exc:
                    bridge_logger.warning(
                        "Connector configuration refresh failed: error_type=%s",
                        type(exc).__name__,
                    )

        projection = self._telegram_summary()
        if projection is not None:
            projection.refresh_configuration()
        selected_names: list[str] = []
        for handle in list(self.kernel.runtimes):
            if not isinstance(handle, AgentRuntimeHandle):
                continue
            if selected is not None and handle.name not in selected:
                continue
            selected_names.append(handle.name)
            if projection is not None:
                projection.update_handle(handle.name, handle)
            token = self._telegram_token(handle.name)
            try:
                if token:
                    await self.start_telegram_ingress(
                        handle.name,
                        token,
                        drop_pending_updates=False,
                    )
                elif refresh_configuration:
                    await self.stop_telegram_ingress(handle.name)
            except Exception as exc:
                bridge_logger.warning(
                    "Shared Telegram ingress activation failed: agent=%s error=%s",
                    handle.name,
                    type(exc).__name__,
                )
        self.activate_worker_connectors(selected_names)

    def activity_snapshot(self) -> dict[str, int]:
        """Return small monotonic counters for idle/control-plane acceptance."""

        return dict(getattr(self, "_activity", {}))

    def _schedule_worker_connectors(self, handle, client) -> None:
        """Start Worker-local connectors without gating topology publication."""
        if (handle.client is client and not handle.route_is_gated
                and not getattr(self.kernel, "_handoff_draining", False)
                and handle.metadata.get("telegram_async_connectors")):
            key = id(client)
            if key in self._connector_activation_attempted:
                return
            existing = self._connector_start_tasks.get(key)
            if existing is not None and not existing.done():
                return
            self._connector_activation_attempted.add(key)

            async def activate() -> None:
                try:
                    FunctionWorkerSupervisor._count_activity(
                        self, "connector_worker_rpcs"
                    )
                    await client.call("worker.connectors_start", {
                        "worker_nonce": client.nonce,
                        "generation_id": client.generation_id,
                    }, timeout=10.0)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    bridge_logger.warning(
                        "Worker-local connector activation failed: agent=%s error=%s",
                        handle.name,
                        type(exc).__name__,
                    )

            task = asyncio.create_task(
                activate(), name=f"worker-connectors:{handle.name}"
            )
            self._connector_start_tasks[key] = task
            task.add_done_callback(
                lambda _done, key=key: self._connector_start_tasks.pop(key, None)
            )

    async def broadcast_topology(self) -> bool:
        async with self._topology_publish_lock:
            return await self._broadcast_topology_once()

    async def _broadcast_topology_once(self) -> bool:
        # Topology is a pure, generation/revision-deduplicated publication.
        # Credential loading and connector lifecycle are owned by their explicit
        # configuration and route-commit paths, never by this broadcast.
        # Direct service/configuration notifications can arrive while a shared
        # replacement is still fenced.  Publishing those transient snapshots
        # used to send the same 24-Worker topology several times during one
        # adoption.  The committed owner schedules one final publication.
        if getattr(self.kernel, "_handoff_draining", False):
            FunctionWorkerSupervisor._count_activity(
                self, "topology_suppressed_draining"
            )
            return True
        calls = []
        for handle in list(self.kernel.runtimes):
            if not isinstance(handle, AgentRuntimeHandle):
                continue
            snapshot = self.topology_snapshot(agent_name=handle.name)
            snapshot_digest = hashlib.sha256(
                json.dumps(
                    snapshot,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            ).hexdigest()
            if self._published_topology.get(id(handle.client)) == snapshot_digest:
                continue
            calls.append(
                self._publish_worker_topology(
                    handle, handle.client, snapshot, snapshot_digest
                )
            )
        if calls:
            FunctionWorkerSupervisor._count_activity(
                self, "topology_publications"
            )
            results = await asyncio.gather(*calls, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    bridge_logger.warning("Function Worker topology refresh failed: %s", result)
            return not any(isinstance(result, BaseException) for result in results)
        FunctionWorkerSupervisor._count_activity(
            self, "topology_unchanged_skips"
        )
        return True

    def update_active_metadata(
        self,
        client: FunctionWorkerClient,
        metadata: Mapping[str, Any],
    ) -> None:
        handle = self.kernel._runtime_map().get(client.agent_name)
        if isinstance(handle, AgentRuntimeHandle):
            previous_connector_health = (
                handle.telegram_connected,
                bool(handle.metadata.get("telegram_connector_permanent_failure")),
            )
            handle.update_metadata(client, metadata)
            current_connector_health = (
                handle.telegram_connected,
                bool(handle.metadata.get("telegram_connector_permanent_failure")),
            )
            if current_connector_health == previous_connector_health:
                return
            startup = getattr(self.kernel, "startup_manager", None)
            reconcile = getattr(startup, "reconcile_connector_status", None)
            if (callable(reconcile) and getattr(self.kernel, "_shared_committed", False)
                    and not getattr(self.kernel, "_handoff_draining", False)
                    and not getattr(self.kernel, "_connector_activation_pending", False)):
                reconcile()

    def notify_telegram_delivery(self, agent_id: str) -> None:
        """Forward a committed Telegram deliverable wakeup to the owning Worker.

        Reuses the existing Function Worker IPC channel (one-way event) and
        skips disconnected Workers completely. Does not drop concurrent wakeups
        while a previous emit Task is still settling; the Worker's asyncio.Event
        coalesces signals safely on the receiving side.
        """
        target = str(agent_id or "").strip().lower()
        if not target:
            return
        runtime_map = self.kernel._runtime_map()
        handle = None
        for name, candidate in runtime_map.items():
            if str(name or "").strip().lower() == target:
                handle = candidate
                break
        if handle is None:
            return
        if not isinstance(handle, AgentRuntimeHandle):
            from orchestrator.frontend_incremental_delivery import (
                notify_incremental_telegram_delivery,
            )

            notify_incremental_telegram_delivery(handle)
            return
        if not getattr(handle, "telegram_connected", False):
            return
        client = getattr(handle, "client", None)
        if client is None or getattr(client, "closed", True):
            return
        peer = getattr(client, "peer", None)
        if peer is None or getattr(peer, "is_closed", True):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        tasks = getattr(self, "_telegram_wake_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            self._telegram_wake_tasks = tasks

        async def _emit() -> None:
            try:
                await peer.emit(
                    "core.telegram_delivery_wake",
                    {"agent_id": target},
                )
            except Exception:
                pass

        task = loop.create_task(_emit(), name=f"core-tg-wake:{target}")
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def handle_worker_event(
        self,
        client: FunctionWorkerClient,
        event: str,
        payload: dict[str, Any],
    ) -> None:
        if event == "worker.telegram_delivery_wake":
            self.notify_telegram_delivery(str(payload.get("agent_id") or ""))
            return
        if event == "worker.session_event":
            workbench = getattr(self.kernel, "workbench_api", None)
            publisher = getattr(workbench, "publish_frontend_session_event", None)
            if callable(publisher):
                publisher(
                    agent_id=str(payload.get("agent_id") or client.agent_name),
                    session_id=str(payload.get("session_id") or ""),
                    kind=str(payload.get("kind") or ""),
                    run_id=payload.get("run_id"),
                )
            return
        if event == "worker.log":
            from orchestrator.bootstrap_logging import receive_worker_log

            receive_worker_log(payload)
            return
        if event == "runtime.request_completed":
            handle = self.kernel._runtime_map().get(client.agent_name)
            if isinstance(handle, AgentRuntimeHandle):
                await handle.notify_request_completed(
                    str(payload.get("request_id") or ""),
                    dict(payload.get("result") or {}),
                )
            return
        if event == "core.restart_requested":
            self.kernel.request_restart(
                mode=str(payload.get("mode") or "same"),
                agent_name=str(payload.get("agent_name") or client.agent_name),
                agent_number=(
                    int(payload["agent_number"])
                    if payload.get("agent_number") is not None
                    else None
                ),
            )
            return
        if event == "core.config_changed":
            projection = self._telegram_summary()
            if projection is not None:
                projection.refresh_configuration()
            directory = getattr(self.kernel, "agent_directory", None)
            if directory is not None:
                directory.refresh()
            await self.broadcast_topology()
            return
        raise FunctionWorkerProtocolError(
            f"Unknown event from Worker {client.agent_name!r}: {event}"
        )

    async def handle_worker_request(
        self,
        client: FunctionWorkerClient,
        method: str,
        params: dict[str, Any],
    ) -> Any:
        if method in {"core.reboot.submit", "core.reboot.status"}:
            handle = self.kernel._runtime_map().get(client.agent_name)
            if handle is None or handle.client is not client:
                raise FunctionWorkerProtocolError("Reboot request came from an inactive Worker")
            if method == "core.reboot.status":
                return self.kernel.reboot_manager.latest(actor_id=params.get("actor_id"), chat_id=params.get("chat_id"), thread_id=params.get("thread_id"), surface=params.get("surface") or "telegram")
            allowed = {
                key: params[key]
                for key in (
                    "mode",
                    "agent_number",
                    "targets",
                    "origin",
                    "locale",
                    "request_key",
                    "delay_seconds",
                    "cancel",
                    "force",
                )
                if key in params
            }
            return self.kernel.reboot_manager.submit({**allowed, "agent_name": client.agent_name})
        if method == "core.remote.catch_up":
            # /remote restart cannot run on the Worker: the Remote manager lives
            # in this instance's shared runtime, and the Worker only holds a
            # facade. The Worker therefore asks Core, exactly like /reboot does,
            # so the restart happens under the same audited supervision and the
            # owner binding is decided here rather than by the caller.
            handle = self.kernel._runtime_map().get(client.agent_name)
            if handle is None or handle.client is not client:
                raise FunctionWorkerProtocolError(
                    "Remote catch-up request came from an inactive Worker"
                )
            owner = str(params.get("owner_id") or "").strip()
            if not owner or len(owner) > 256:
                raise ValueError("invalid Remote catch-up owner")
            requested = params.get("operation_id")
            if requested is not None:
                if type(requested) is not str or not 0 < len(requested) <= 64:
                    raise ValueError("invalid Remote catch-up operation")
            manager = getattr(self.kernel, "reboot_manager", None)
            if manager is None or not hasattr(manager, "request_remote_catch_up"):
                return {"status": "refused", "reason": "remote_manager_unavailable"}
            return await manager.request_remote_catch_up(
                owner_id=owner, operation_id=(requested or None)
            )
        if method == "core.telegram.summary":
            handle = self.kernel._runtime_map().get(client.agent_name)
            if handle is None or handle.client is not client:
                raise FunctionWorkerProtocolError("Telegram summary came from an inactive Worker")
            owner = str(params.get("owner_id") or "").strip()
            actor = params.get("actor_id")
            if not owner or len(owner) > 256 or (actor is not None and
                    (type(actor) is not int or not 0 < actor < 2**52)):
                raise ValueError("invalid Telegram summary owner")
            from orchestrator.connector_delivery_preferences import get_connector_preference_snapshot

            preference = get_connector_preference_snapshot(
                self.kernel.paths.bridge_home, owner, "telegram", "mirror", default=True
            )
            projection = self._telegram_summary()
            if preference is None or projection is None:
                return {"ok": False, "reason": "status_unavailable"}
            from orchestrator.connector_delivery_preferences import (
                instance_telegram_mirror_enabled,
                instance_telegram_silenced,
            )

            silenced = instance_telegram_silenced(
                self.kernel.paths.bridge_home, default=False
            )
            summary = projection.snapshot(
                owner,
                actor_id=actor,
                mirror_enabled=preference["value"],
                mirror_global_off=(
                    silenced
                    or not instance_telegram_mirror_enabled(
                        self.kernel.paths.bridge_home, default=True
                    )
                ),
            )
            summary["instance"] = str(getattr(self.kernel.global_cfg, "instance_id", "HASHI") or "HASHI")
            summary["silenced"] = silenced
            return summary
        if method == "core.telegram.disconnect":
            handle = self.kernel._runtime_map().get(client.agent_name)
            if handle is None or handle.client is not client:
                raise FunctionWorkerProtocolError(
                    "Telegram disconnect came from an inactive Worker"
                )
            agent_name = str(params.get("agent_name") or "").strip()
            if not agent_name or len(agent_name) > 160:
                raise ValueError("invalid Telegram disconnect target")
            # The credential removal is already committed; stopping a missing
            # target is a no-op, so an unknown Agent name must not fail here.
            # A confirmed Worker-side stop is required before success.
            return await self.disconnect_agent_telegram(agent_name)
        if method == "core.start_agent":
            return list(await self.kernel.start_agent(str(params["agent_name"])))
        if method == "core.stop_agent":
            return list(
                await self.kernel.stop_agent(
                    str(params["agent_name"]),
                    reason=str(params.get("reason") or "worker-command"),
                )
            )
        if method == "core.whatsapp.start":
            return list(
                await self.kernel.start_whatsapp_transport(
                    persist_enabled=bool(params.get("persist_enabled", True))
                )
            )
        if method == "core.whatsapp.stop":
            return list(
                await self.kernel.stop_whatsapp_transport(
                    persist_enabled=bool(params.get("persist_enabled", True))
                )
            )
        if method == "core.whatsapp.send":
            return list(
                await self.kernel.send_whatsapp_text(
                    str(params["phone_number"]),
                    str(params["text"]),
                )
            )
        if method == "core.cos.query":
            return await self._chief_of_staff_query(client, params)
        if method == "core.agent_move.preflight":
            return await self._agent_move_preflight(client, params)
        if method in {"core.agent_move.submit", "core.agent_move.status"}:
            handle = self.kernel._runtime_map().get(client.agent_name)
            if handle is None or handle.client is not client:
                raise FunctionWorkerProtocolError(
                    "Agent move request came from an inactive Worker"
                )
            manager = getattr(self.kernel, "agent_move_manager", None)
            if manager is None:
                raise FunctionWorkerError("Agent move manager is unavailable")
            package_id = str(params.get("package_id") or "").strip()
            if method == "core.agent_move.status":
                return manager.status(package_id)
            return manager.submit(
                package_id,
                params.get("instances") or {},
                requested_by=client.agent_name,
                origin=params.get("origin") or {},
                locale=str(params.get("locale") or ""),
            )
        if method.startswith("core.service."):
            return await self._service_request(method, params)
        if method.startswith("core.background_jobs."):
            return await self._background_job_request(method, params)
        if method.startswith("core.route."):
            return await self._route_worker_request(client, method, params)
        if method.startswith("core.scheduler."):
            return await self._scheduler_request(client, method, params)
        if method.startswith("core.capability."):
            return await self._capability_request(client, method, params)
        raise FunctionWorkerProtocolError(
            f"Unknown Core request from Worker {client.agent_name!r}: {method}"
        )

    async def _agent_move_preflight(
        self,
        client: FunctionWorkerClient,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Expose move guards without exposing another Agent's Scheduler records."""

        source = self.kernel._runtime_map().get(client.agent_name)
        if source is None or source.client is not client:
            raise FunctionWorkerProtocolError(
                "Agent move preflight came from an inactive Worker"
            )
        agent_name = str(params.get("agent_name") or "").strip()
        if not agent_name:
            raise ValueError("agent move preflight requires agent_name")

        target = self.kernel._runtime_map().get(agent_name)
        metadata = (
            target.get_runtime_metadata()
            if target is not None
            else {}
        )
        try:
            queue_depth = max(0, int(metadata.get("queue_depth") or 0))
        except (TypeError, ValueError):
            queue_depth = 0
        busy = bool(metadata.get("is_generating")) or queue_depth > 0

        delayed_count = 0
        scheduler = getattr(self.kernel, "scheduler", None)
        counter = getattr(scheduler, "count_delayed_messages", None)
        if callable(counter):
            result = counter(agent_name)
            if inspect.isawaitable(result):
                result = await result
            delayed_count = max(0, int(result or 0))

        return {
            "agent_name": agent_name,
            "busy": busy,
            "delayed_count": delayed_count,
        }

    async def _capability_request(
        self,
        client: FunctionWorkerClient,
        method: str,
        params: Mapping[str, Any],
    ) -> Any:
        broker = getattr(self.kernel, "capability_broker", None)
        if broker is None:
            raise FunctionWorkerError("Core capability broker is unavailable")
        if method == "core.capability.status":
            return broker.status()
        task_id = str(params.get("task_id") or params.get("request_id") or "").strip()
        if not task_id:
            raise ValueError("capability request task_id is required")
        if method == "core.capability.invoke":
            capability_args = dict(params.get("args") or {})
            authority_roots = getattr(
                self.kernel,
                "agent_authority_roots",
                {},
            )
            authority_root = str(
                authority_roots.get(client.agent_name) or ""
                if isinstance(authority_roots, Mapping)
                else ""
            ).strip()
            if not authority_root:
                handle = self.kernel._runtime_map().get(client.agent_name)
                authority_root = str(
                    getattr(handle, "workspace_dir", "") or ""
                ).strip()
            if not authority_root:
                raise FunctionWorkerError(
                    "Core filesystem authority is unavailable for capability request"
                )
            # A Function Worker may request a path, but it may not widen its
            # own root.  Core replaces any caller-supplied authority metadata.
            capability_args["_authorized_roots"] = [authority_root]
            return await broker.invoke(
                str(params.get("capability_kind") or ""),
                str(params.get("action") or ""),
                capability_args,
                agent_id=client.agent_name,
                task_id=task_id,
                request_id=(
                    str(params["request_id"])
                    if params.get("request_id") is not None
                    else None
                ),
                authorization=str(
                    params.get("authorization") or "tool_registry"
                ),
                timeout_seconds=float(params.get("timeout_seconds") or 60.0),
                lease_id=(
                    str(params["lease_id"])
                    if params.get("lease_id") is not None
                    else None
                ),
            )
        if method == "core.capability.acquire":
            lease = broker.acquire_for_task(
                str(params.get("capability_kind") or ""),
                action=(
                    str(params["action"])
                    if params.get("action") is not None
                    else None
                ),
                agent_id=client.agent_name,
                task_id=task_id,
                window_id=(
                    str(params["window_id"])
                    if params.get("window_id") is not None
                    else None
                ),
                ttl_seconds=float(params.get("ttl_seconds") or 30.0),
            )
            return lease.to_dict()
        if method == "core.capability.handoff":
            lease = broker.handoff(
                str(params.get("source_lease_id") or ""),
                target_capability_kind=str(
                    params.get("target_capability_kind") or ""
                ),
                agent_id=client.agent_name,
                task_id=task_id,
                window_id=(
                    str(params["window_id"])
                    if params.get("window_id") is not None
                    else None
                ),
            )
            return lease.to_dict()
        if method == "core.capability.cancel":
            return broker.cancel_task(
                agent_id=client.agent_name,
                task_id=task_id,
                reason="worker-cancelled",
            )
        if method == "core.capability.release":
            return broker.release_task_lease(
                str(params.get("lease_id") or ""),
                agent_id=client.agent_name,
                task_id=task_id,
                reason="worker-released",
            )
        raise FunctionWorkerProtocolError(f"Unknown Core capability method: {method}")

    async def _service_request(
        self,
        method: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        manager = getattr(self.kernel, "service_manager", None)
        if manager is None:
            raise FunctionWorkerError("Core service manager is unavailable")
        if method == "core.service.api_gateway.start":
            ok, message = await manager.start_api_gateway_runtime()
        elif method == "core.service.api_gateway.stop":
            ok, message = await manager.stop_api_gateway_runtime()
        elif method == "core.service.api_gateway.model":
            result = manager.set_api_gateway_default_model(str(params.get("model") or ""))
            if inspect.isawaitable(result):
                result = await result
            ok, message = result
        else:
            raise FunctionWorkerProtocolError(f"Unknown Core service method: {method}")
        snapshot = dict(manager.api_gateway_state_snapshot())
        await self.broadcast_topology()
        return {"ok": bool(ok), "message": str(message), "snapshot": snapshot}

    async def _background_job_request(
        self,
        method: str,
        params: Mapping[str, Any],
    ) -> Any:
        manager = getattr(self.kernel, "background_job_manager", None)
        if manager is None:
            raise FunctionWorkerError("Core BackgroundJobManager is unavailable")
        if method == "core.background_jobs.start":
            allowed = {
                "agent",
                "cwd",
                "argv",
                "command",
                "shell",
                "origin",
                "notify_on_complete",
                "notify_on_failure",
                "trigger_agent_on_complete",
                "trigger_agent_on_failure",
                "max_stdout_bytes",
                "max_stderr_bytes",
            }
            kwargs = {key: value for key, value in params.items() if key in allowed}
            record = await manager.start_job(**kwargs)
            return record.to_dict()
        if method == "core.background_jobs.list":
            states = params.get("states")
            requested_limit = int(params.get("limit") or 50)
            # Internal lifecycle consumers use -1 for the complete snapshot.
            limit = -1 if requested_limit == -1 else max(1, min(requested_limit, 1000))
            records = manager.list(
                agent=(str(params["agent"]) if params.get("agent") else None),
                states=(set(str(item) for item in states) if states else None),
                limit=limit,
            )
            return [record.to_dict() for record in records]
        job_id = str(params.get("job_id") or "")
        if not job_id:
            raise ValueError("background job id is required")
        if method == "core.background_jobs.get":
            record = manager.get(job_id)
            return None if record is None else record.to_dict()
        if method == "core.background_jobs.tail":
            return manager.tail(
                job_id,
                stream=str(params.get("stream") or "stdout"),
                lines=max(1, min(int(params.get("lines") or 80), 1000)),
            )
        if method == "core.background_jobs.cancel":
            record = await manager.cancel(
                job_id,
                grace_seconds=max(0.0, float(params.get("grace_seconds") or 2.0)),
            )
            return record.to_dict()
        raise FunctionWorkerProtocolError(
            f"Unknown Core background-job method: {method}"
        )

    async def _chief_of_staff_query(
        self,
        client: FunctionWorkerClient,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        source_agent = str(params.get("source_agent") or client.agent_name)
        question = str(params.get("question") or "").strip()
        if not question:
            return {"answered": False, "response": None, "reason": "empty_question"}
        target = self.kernel._runtime_map().get("lily")
        if not isinstance(target, AgentRuntimeHandle) or not target.startup_success:
            return {"answered": False, "response": None, "reason": "lily_offline"}
        from uuid import uuid4

        cos_id = f"cos-{uuid4().hex[:12]}"
        prompt = (
            f"[cos query from {source_agent}] (ID: {cos_id})\n"
            "An agent needs a decision. Search your memory for precedent.\n"
            "If you find clear precedent, reply with: COS_APPROVED: <your recommendation>\n"
            "If no clear precedent exists, reply with: COS_DECLINED: <reason>\n\n"
            f"Question: {question}"
        )
        request_id = await target.enqueue_api_text(
            prompt,
            source=f"cos-query:{source_agent}",
            deliver_to_telegram=True,
        )
        if not request_id:
            return {"answered": False, "response": None, "reason": "enqueue_failed"}
        future = asyncio.get_running_loop().create_future()

        def completed(payload: Mapping[str, Any]) -> None:
            if not future.done():
                future.set_result(dict(payload))

        target.register_request_listener(request_id, completed)
        try:
            result = await asyncio.wait_for(future, timeout=540.0)
        except asyncio.TimeoutError:
            return {"answered": False, "response": None, "reason": "timeout"}
        finally:
            target.unregister_request_listener(request_id, completed)
        response = str(result.get("text") or "").strip()
        if not result.get("success"):
            return {
                "answered": False,
                "response": response or None,
                "reason": "execution_failed",
            }
        if response.startswith("COS_DECLINED"):
            return {"answered": False, "response": response, "reason": "declined"}
        return {
            "answered": True,
            "response": response,
            "reason": "approved",
            "cos_id": cos_id,
        }

    async def _route_worker_request(
        self,
        client: FunctionWorkerClient,
        method: str,
        params: dict[str, Any],
    ) -> Any:
        target = self.kernel._runtime_map().get(str(params["agent_name"]))
        if target is None:
            raise FunctionWorkerError(f"Target Agent is offline: {params['agent_name']}")
        if method == "core.route.enqueue_api_text":
            return await target.enqueue_api_text(
                str(params.get("text") or ""),
                source=str(params.get("source") or "api"),
                deliver_to_telegram=bool(params.get("deliver_to_telegram", True)),
                chat_id=params.get("chat_id"),
                request_metadata=params.get("request_metadata"),
                idempotency_key=params.get("idempotency_key"),
            )
        if method == "core.route.send_long_message":
            return list(
                await target.send_long_message(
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
            )
        if method == "core.route.set_command_menu":
            return await target.set_command_menu(
                chat_id=int(params["chat_id"]),
                locale=str(params["locale"]),
            )
        if method == "core.route.archive_hchat_reply":
            # A reply belongs to the receiving Agent's session store, so only
            # that Agent's Worker can store it.  Core owns the handle, so this
            # hop names the target and lets its Worker do the write.
            archive = getattr(target, "archive_hchat_reply", None)
            if not callable(archive):
                raise FunctionWorkerError(
                    f"Target Agent cannot archive replies: {params['agent_name']}"
                )
            archived = archive(
                from_agent=str(params.get("from_agent") or ""),
                from_instance=str(params.get("from_instance") or ""),
                text=str(params.get("text") or ""),
                message_id=str(params.get("message_id") or ""),
            )
            if inspect.isawaitable(archived):
                archived = await archived
            return bool(archived)
        if method == "core.route.run_job":
            # One Agent's control panel starts another Agent's scheduled job.
            # The Core owns every Worker handle, so it is the only hop that can
            # reach the owning runtime; the owning Worker then runs the job in
            # its own scope, exactly as if it had been started locally.
            return list(
                await self._run_registered_job(client, params, target)
            )
        raise FunctionWorkerProtocolError(f"Unknown Agent route method: {method}")

    async def _run_registered_job(
        self,
        client: FunctionWorkerClient,
        params: Mapping[str, Any],
        target: Any,
    ) -> tuple[bool, str]:
        """Start a scheduled job exactly as the Scheduler registered it.

        The caller names a job; it never supplies the definition that will run.
        Core resolves that definition from its own persistent job registry,
        confirms the job belongs to the Agent it is about to wake, and only then
        hands it over.  Anything the caller sends as a definition is ignored on
        purpose: otherwise one Agent could ask another to execute arbitrary text
        under that Agent's identity.
        """

        agent_name = str(params.get("agent_name") or "").strip()
        kind = str(params.get("kind") or "").strip().casefold()
        job_id = str(params.get("job_id") or "").strip()
        if not job_id:
            # Compatibility with a caller from before the id was named
            # explicitly: read the id, never the definition.
            supplied = params.get("job")
            if isinstance(supplied, Mapping):
                job_id = str(supplied.get("id") or "").strip()
        if kind not in {"cron", "heartbeat", "nudge"}:
            raise FunctionWorkerProtocolError(
                f"core.route.run_job requires a known job kind, got {kind!r}"
            )
        if not job_id:
            raise FunctionWorkerProtocolError(
                "core.route.run_job requires a registered job id"
            )
        # Dispatch permission: only the Worker currently registered for its
        # Agent may dispatch, so a stale connection or a forger cannot ask on
        # another Agent's behalf.
        source = self.kernel._runtime_map().get(client.agent_name)
        if source is None or getattr(source, "client", None) is not client:
            raise FunctionWorkerProtocolError(
                "Scheduled job dispatch came from an inactive Worker"
            )
        registry = getattr(self.kernel, "skill_manager", None)
        resolver = getattr(registry, "get_job", None)
        job = resolver(kind, job_id) if callable(resolver) else None
        if not isinstance(job, Mapping):
            raise FunctionWorkerError(f"Job {job_id} is not registered")
        if str(job.get("agent") or "") != agent_name:
            raise FunctionWorkerProtocolError(
                f"Job {job_id} does not belong to Agent {agent_name!r}"
            )
        runner = getattr(target, "_run_job_now", None)
        if not callable(runner):
            raise FunctionWorkerError(
                f"Target Agent cannot start jobs: {agent_name}"
            )
        return await runner(dict(job), kind=kind)

    async def _scheduler_request(
        self,
        client: FunctionWorkerClient,
        method: str,
        params: dict[str, Any],
    ) -> Any:
        agent_name = str(params.get("agent_name") or "")
        if agent_name != client.agent_name:
            raise FunctionWorkerProtocolError(
                f"Worker {client.agent_name!r} cannot access Scheduler state "
                f"for Agent {agent_name!r}"
            )
        scheduler = getattr(self.kernel, "scheduler", None)
        if scheduler is None:
            if method == "core.scheduler.schedule_delayed_message":
                raise FunctionWorkerError("Scheduler is unavailable")
            return []
        if method == "core.scheduler.schedule_delayed_message":
            options = {
                key: params[key]
                for key in (
                    "chat_id",
                    "prompt",
                    "delay_minutes",
                    "idempotency_key",
                    "request_metadata",
                    "deliver_to_telegram",
                )
                if key in params
            }
            return await scheduler.schedule_delayed_message(
                agent_name=agent_name,
                **options,
            )
        if method == "core.scheduler.list_delayed_messages":
            call = getattr(scheduler, "list_delayed_messages", None)
            if not callable(call):
                return []
            result = call(agent_name)
            return await result if inspect.isawaitable(result) else result
        if method == "core.scheduler.cancel_delayed_messages":
            return await scheduler.cancel_delayed_messages(
                agent_name,
                delay_ids=set(str(item) for item in params.get("delay_ids", ())),
            )
        raise FunctionWorkerProtocolError(f"Unknown scheduler method: {method}")

    async def handle_worker_exit(self, client: FunctionWorkerClient) -> None:
        self._candidates.discard(client)
        capability_broker = getattr(self.kernel, "capability_broker", None)
        if capability_broker is not None:
            capability_broker.cancel_agent(
                client.agent_name,
                reason="function-worker-exited",
            )
        if client.closed or self._shutting_down:
            return
        handle = self.kernel._runtime_map().get(client.agent_name)
        if not isinstance(handle, AgentRuntimeHandle) or handle.client is not client:
            return
        message = (
            f"Function Worker {client.agent_name!r} exited unexpectedly "
            f"(pid={client.pid}, exit={client.process.exitcode})"
        )
        logger.error(message)
        bridge_logger.error(message)
        await handle.fail_outstanding(message)
        try:
            await self.reconcile_interrupted_session_runs(
                client.agent_name,
                lifecycle_reason="function-worker-exit",
            )
        except Exception as exc:
            # Recovery activation retries reconciliation before the new Worker
            # can accept traffic.  Keep recovery alive while surfacing the
            # immediate durable-store failure.
            bridge_logger.exception(
                "%s: Session Run reconciliation failed after Worker exit: %s",
                client.agent_name,
                exc,
            )
        if client.agent_name in self._recovery_tasks:
            return
        task = asyncio.create_task(
            self._recover_active_worker(handle, client),
            name=f"function-worker-recover:{client.agent_name}",
        )
        self._recovery_tasks[client.agent_name] = task
        task.add_done_callback(
            lambda _task, name=client.agent_name: self._recovery_tasks.pop(name, None)
        )

    async def _recover_active_worker(
        self,
        handle: AgentRuntimeHandle,
        failed: FunctionWorkerClient,
    ) -> None:
        try:
            await handle.begin_cutover()
        except Exception as exc:
            bridge_logger.error(
                "Function Worker recovery could not close the route gate for %s: %s",
                handle.name,
                exc,
            )
            return
        for attempt in range(1, WORKER_RECOVERY_ATTEMPTS + 1):
            if self._shutting_down:
                await handle.abort_cutover()
                return
            try:
                candidate = await self.prepare_worker(
                    handle.name,
                    failed.generation,
                    generation_root=failed.generation_root,
                )
                metadata = await self.activate_new_worker(candidate)
                await handle.commit_cutover(candidate, metadata)
                await self.broadcast_topology()
                self.activate_worker_connectors(handle.name)
                bridge_logger.info(
                    "Function Worker recovered: agent=%s old_pid=%s new_pid=%s generation=%s",
                    handle.name,
                    failed.pid,
                    candidate.pid,
                    candidate.generation_id,
                )
                return
            except Exception as exc:
                bridge_logger.error(
                    "Function Worker recovery %s/%s failed for %s: %s",
                    attempt,
                    WORKER_RECOVERY_ATTEMPTS,
                    handle.name,
                    exc,
                )
                if attempt < WORKER_RECOVERY_ATTEMPTS:
                    await asyncio.sleep(float(attempt))
        handle.metadata["startup_success"] = False
        handle.metadata["online"] = False
        handle.metadata["worker_phase"] = "FAILED"
        await handle.close_route(
            f"Function Worker {handle.name!r} could not be recovered after "
            f"{WORKER_RECOVERY_ATTEMPTS} attempts"
        )
        self.publish_generation_state()

    async def shutdown_all(self) -> None:
        self._shutting_down = True
        topology_task = self._topology_task
        if topology_task is not None:
            topology_task.cancel()
            await asyncio.gather(topology_task, return_exceptions=True)
        connector_tasks = list(self._connector_start_tasks.values())
        self._connector_start_tasks.clear()
        self._connector_activation_attempted.clear()
        self._published_topology.clear()
        for task in connector_tasks:
            task.cancel()
        if connector_tasks:
            await asyncio.gather(*connector_tasks, return_exceptions=True)
        retirement_tasks = list(self._retirement_tasks.values())
        if retirement_tasks:
            await asyncio.gather(*retirement_tasks, return_exceptions=True)
        warning_task = self._telegram_status_warning_task
        self._telegram_status_warning_task = None
        if warning_task is not None:
            warning_task.cancel()
            await asyncio.gather(warning_task, return_exceptions=True)
        self._telegram_status_failures.clear()
        ingresses = list(self._telegram_ingress.values())
        self._telegram_ingress.clear()
        if ingresses:
            await asyncio.gather(
                *(ingress.stop(notify_status=False) for ingress in ingresses),
                return_exceptions=True,
            )
        recovery_tasks = list(self._recovery_tasks.values())
        for task in recovery_tasks:
            task.cancel()
        if recovery_tasks:
            await asyncio.gather(*recovery_tasks, return_exceptions=True)
        clients = {
            handle.client
            for handle in self.kernel.runtimes
            if isinstance(handle, AgentRuntimeHandle)
        }
        await asyncio.gather(
            *(
                handle.close_route(
                    f"Function Worker {handle.name!r} is stopping with HASHI Core"
                )
                for handle in self.kernel.runtimes
                if isinstance(handle, AgentRuntimeHandle)
            ),
            return_exceptions=True,
        )
        clients.update(self._candidates)
        await asyncio.gather(
            *(client.shutdown(force=True) for client in clients),
            return_exceptions=True,
        )
        self._candidates.clear()
# HASHI-Fingerprint: hfp_8a9dedbc49894a62b8752f6a72c44f2d
