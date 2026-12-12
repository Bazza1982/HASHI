"""Shared Functions process: PAO services and Frontend Connectors.

The independent Core owns only this process's lifetime. Per-Agent rollouts
retain the existing stable handles and isolated worker transaction.
"""

from __future__ import annotations

import asyncio
import argparse
import importlib
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from orchestrator.function_generation import (
    FUNCTION_GENERATION_ENTRYPOINTS,
    candidate_import_guard,
)
from orchestrator.function_contract import validate_function_contract
from orchestrator.function_worker_protocol import JsonConnectionPeer
from orchestrator.kernel_artifact import validate_artifact_identity
from orchestrator.runtime_contract import CORE_HOST_ROLE, RuntimeContractError, RuntimeFingerprint
from orchestrator import runtime_handoff
from orchestrator.lifecycle_timing import timed

LOGGER = logging.getLogger("BridgeU.Orchestrator")
# One stalled transport, ingress or Worker is a local defect. Each local
# stop is bounded and logged instead of vetoing the whole replacement.
INGRESS_PAUSE_TIMEOUT_SECONDS = 45.0
# Leave time for the reply on Core's existing 45-second stop RPC.
FUNCTIONS_STOP_TIMEOUT_SECONDS = 40.0
WORKER_QUIESCE_CALL_TIMEOUT_SECONDS = 130.0
WORKER_QUIESCE_DEADLINE_SECONDS = 170.0


def import_function_contract_modules() -> None:
    """Import the declared Function entrypoints and validate the contract.

    Qualification already imported this exact closure in a disposable process
    and the installed artifact bytes are hash-sealed, so the shared process does
    not re-import every manifest module (700+) on each /reboot and /restart.
    """

    for module in FUNCTION_GENERATION_ENTRYPOINTS:
        importlib.import_module(module)
    validate_function_contract()


class RuntimeAppHost:
    def __init__(self, peer, bootstrap):
        self.peer, self.bootstrap = peer, bootstrap
        self.app = None
        self.task = None
        self._stop_task: asyncio.Task | None = None
        self.stopping = asyncio.Event()
        self.quiesced = []
        self.ingress = []
        self.whatsapp_paused = False
        self.connector_task = None
        self._warmup_task: asyncio.Task | None = None
        self.connector_lock = asyncio.Lock()
        self.bootstrapped_agents = set()
        self.onboarding_paths = None
        self.onboarding_done = False
        # What the exit path could still settle of a committed cutover.
        self.committed_finish_settlement = None

    @timed("shared.prepare")
    async def prepare(self):
        core_receipt = self.bootstrap.get("core_runtime")
        core_runtime = (
            RuntimeFingerprint.from_mapping(core_receipt)
            if core_receipt is not None else None
        )
        if core_runtime is not None and core_runtime.role != CORE_HOST_ROLE:
            raise RuntimeContractError("Admitted Core receipt has the wrong runtime role")
        manifest = self.bootstrap["manifest"]
        validate_artifact_identity(
            Path(self.bootstrap["generation_root"]), manifest
        )
        with candidate_import_guard():
            import_function_contract_modules()
        from orchestrator.pathing import build_bridge_paths
        from orchestrator.runtime_app import UniversalOrchestrator
        from orchestrator.bootstrap_logging import configure_terminal_console

        paths = build_bridge_paths(
            Path(self.bootstrap["code_root"]),
            self.bootstrap["bridge_home"],
            canonical_home=True,
        )
        configure_terminal_console(paths.bridge_home)
        from orchestrator.onboarding_gate import needs_onboarding

        if needs_onboarding(paths):
            if not self.bootstrap.get("initial"):
                raise RuntimeError(
                    "Candidate has no configured Agents; onboarding is a cold-start action"
                )
            self.onboarding_paths = paths
            return {
                "pid": os.getpid(),
                "generation_id": manifest["generation_id"],
                "interactive": True,
            }
        args = self.bootstrap.get("arguments", {})
        if "argv" in args:
            parser = argparse.ArgumentParser(add_help=False)
            parser.add_argument("--agents", nargs="*")
            parser.add_argument("--api-gateway", action="store_true")
            try:
                args = vars(parser.parse_args(args["argv"]))
            except SystemExit as exc:
                raise ValueError("invalid Function command-line options") from exc
        agents = args.get("agents")
        self.app = UniversalOrchestrator(
            paths,
            selected_agents=set(agents) if agents else None,
            enable_api_gateway=bool(args.get("api_gateway")),
        )
        # Candidate config validation does not initialize providers or bind ports.
        self.app._load_config_bundle(
            bootstrap_local_api_credential=True,
        )
        self.app.kernel_pid = self.bootstrap["kernel_pid"]
        self.app.core_runtime_fingerprint = core_runtime
        self.app.shared_generation_id = manifest["generation_id"]
        self.app.function_release_adoption = dict(
            self.bootstrap.get("adoption") or {"status": "unknown", "reason_code": None}
        )
        self.app.function_release_timing = dict(
            self.bootstrap.get("qualification_timing") or {}
        )
        from orchestrator.function_worker_supervisor import (
            generation_artifact_source_commit,
            generation_from_dict,
        )

        generation_root = Path(self.bootstrap["generation_root"])
        artifact_source_commit = generation_artifact_source_commit(
            generation_root,
            manifest,
        )
        source_commit = str(
            self.bootstrap.get("source_commit") or artifact_source_commit
        ).lower()
        if len(source_commit) not in {40, 64} or any(
            character not in "0123456789abcdef" for character in source_commit
        ):
            raise ValueError("qualified Function source commit is invalid")
        startup_generation = generation_from_dict(
            {
                "code_root": self.bootstrap["code_root"],
                "manifest": manifest,
                "receipt": {
                    "generation_id": manifest["generation_id"],
                    "module_names": [e["module"] for e in manifest["entries"]],
                    "runtime": self.bootstrap["runtime"],
                    "probe_pid": 0,
                    "source_commit": source_commit,
                },
            }
        )
        self.app._startup_artifact = (
            startup_generation,
            generation_root,
        )
        self.app._shared_replacement_candidate = not any(
            self.bootstrap.get(flag) for flag in ("initial", "recovery", "restore")
        )
        self.app._handoff_draining = True
        # This process is supervised; it must never exit around IPC cleanup.
        self.app.shutdown_manager.start_exit_watchdog = lambda: None
        return {
            "pid": os.getpid(),
            "generation_id": manifest["generation_id"],
            "core_runtime_id": core_runtime.runtime_id if core_runtime else None,
            "functions_runtime_id": self.app.runtime_fingerprint.runtime_id,
            "project_root": str(self.app.global_cfg.project_root),
            "bridge_home": str(paths.bridge_home),
        }

    @timed("shared.activate")
    async def activate(self, handoff):
        if self.onboarding_paths is not None:
            from orchestrator.onboarding_gate import run_onboarding_gate

            await asyncio.to_thread(
                run_onboarding_gate,
                self.onboarding_paths,
                Path(self.bootstrap["code_root"]),
                terminal=self.bootstrap.get("stdin_terminal"),
            )
            self.onboarding_done = True
            return {"exit_requested": True}
        if self.app is None or self.task is not None:
            raise RuntimeError("shared Functions are not prepared or already active")
        handoff = handoff or self.bootstrap.get("handoff", {})
        if self.bootstrap.get("recovery"):
            handoff = runtime_handoff.load(self.app)
        self.app.agent_lifecycle.manually_stopped_agents = set(
            handoff.get("manually_stopped_agents", ())
        )
        if self.bootstrap.get("recovery") or self.bootstrap.get("restore"):
            self.app._startup_agent_artifacts = runtime_handoff.agent_artifacts(
                self.app, handoff
            )
        required_serving = handoff.get("serving_agents")
        if "agents" in handoff:
            self.app._allow_empty_start = not handoff["agents"]
            self.app.selected_agents = set(handoff["agents"])
            # An older handoff cannot identify what served. A rollback with
            # an explicitly empty baseline restores the shared services that
            # were available before the attempt, even if its Workers still fail.
            self.app._tolerate_start_without_workers = bool(
                (getattr(self.app, "_shared_replacement_candidate", False)
                 and required_serving is None)
                or (self.bootstrap.get("restore") and required_serving == [])
            )
        self.app._handoff_offsets = handoff.get("telegram_offsets", {})
        self.app._handoff_bot_offsets = handoff.get("telegram_bot_offsets", {})
        if self.bootstrap.get("recovery"):
            for name in handoff["agents"]:
                self.app._handoff_offsets.setdefault(name, None)
        self.task = asyncio.create_task(self.app.run(), name="shared-functions")
        while not self.task.done():
            status = self.app.startup_status
            if status.get("services_ready"):
                if "agents" in handoff:
                    # The Agents list is the retry set: an Agent that was
                    # already offline is started again. Only what served
                    # before the drain may decide whether this candidate
                    # came back.
                    # A retained runtime object is not proof of a served Agent:
                    # only a Worker the startup readiness rule still accepts
                    # (alive, ACTIVE, accepting, backend ready) counts.
                    serving = set(
                        runtime_handoff.live_agent_names(
                            self.app, status.get("agent_states")
                        )
                    )
                    stopped = set(
                        self.app.agent_lifecycle.manually_stopped_agents
                    )
                    if required_serving is None or (
                        self.app._tolerate_start_without_workers and not serving
                    ):
                        # Report which retry targets are missing without making
                        # them a condition of restoring shared services.
                        previous = set(handoff["agents"]) - stopped
                        missing = previous - serving
                        if missing:
                            self._record_partial_restore(
                                status, sorted(missing)
                            )
                    else:
                        previous = set(required_serving) - stopped
                        missing = previous - serving
                        if previous and not (previous & serving):
                            # Nothing from the pre-replacement baseline came
                            # back: the candidate really failed and must be
                            # rolled back. This generation writes that
                            # handoff, so the rollback names only the Agents
                            # that served and cannot be blocked by one that
                            # was already down.
                            raise RuntimeError(
                                f"replacement failed to restore agents: "
                                f"{sorted(missing)}"
                            )
                        if missing:
                            self._record_partial_restore(
                                status, sorted(missing)
                            )
                for name in handoff.get("services", []):
                    svc = getattr(self.app, name, None)
                    if svc is None:
                        raise RuntimeError(
                            f"replacement failed to restore service: {name}"
                        )
                    if name == "workbench_api" and not await svc.ensure_listener_alive():
                        raise RuntimeError(
                            "replacement failed to restore live workbench_api listener"
                        )
                return {"pid": os.getpid(), "status": status["phase"]}
            await asyncio.sleep(0.1)
        await self.task
        raise RuntimeError("shared Functions stopped before services became ready")

    @staticmethod
    def _record_partial_restore(status, missing):
        """Report Agents that were live before the replacement but not after.

        The restore baseline is the set that actually ran before the handover.
        One Agent that cannot come back is a local defect: it is reported, the
        restored Agents keep serving, and the instance is never rolled back.
        """

        message = (
            "replacement restored only part of the previous Agents; "
            f"unavailable: {missing}"
        )
        LOGGER.warning(message)
        # One Agent is one failure: record it in the state map and recount, so an
        # Agent the candidate already failed is not counted a second time.
        states = status.get("agent_states")
        if isinstance(states, dict):
            added = [name for name in missing if name not in states]
            for name in missing:
                states[name] = "failed"
            if added:
                order = status.get("agent_order")
                if isinstance(order, list):
                    order.extend(name for name in added if name not in order)
                status["total"] = int(status.get("total") or 0) + len(added)
            status["failed_agents"] = sum(
                1 for state in states.values() if state == "failed"
            )
        else:
            status["failed_agents"] = int(status.get("failed_agents") or 0) + len(
                missing
            )
        issues = status.get("issues")
        if isinstance(issues, list) and not any(
            isinstance(issue, dict) and issue.get("code") == "agent_restore_partial"
            for issue in issues
        ):
            issues.append(
                {
                    "code": "agent_restore_partial",
                    "component": "function_workers",
                    "severity": "warning",
                    "summary": (
                        f"{len(missing)} Agent(s) did not come back after the "
                        "Functions replacement."
                    ),
                    "cause": (
                        "A Worker that was running before the replacement could "
                        "not be restored in the candidate."
                    ),
                    "impact": (
                        "The affected Agents are unavailable; every restored "
                        "Agent and service keeps running."
                    ),
                    "automatic_retry": False,
                    "actions": [
                        "Review the per-Agent startup errors, then start the "
                        "affected Agent again."
                    ],
                    "details": {"agents": list(missing)},
                }
            )
        return message

    @timed("shared.activate_connectors")
    async def _activate_connectors(self):
        app = self.app
        errors = {}

        async def activate_ingress(name, ingress):
            try:
                await asyncio.wait_for(
                    ingress.start(
                        drop_pending_updates=getattr(
                            ingress, "drop_pending_on_start", False
                        )
                    ),
                    timeout=45,
                )
                if name not in self.bootstrapped_agents:
                    handle = app._runtime_map().get(name)
                    if handle is not None:
                        await handle.enqueue_startup_bootstrap(
                            app.global_cfg.authorized_id
                        )
                    self.bootstrapped_agents.add(name)
            except Exception as exc:
                from orchestrator.telegram_ingress_diagnostics import safe_error

                failure = safe_error(exc, stage="activation")
                reason = str(failure.get("reason") or "connector_error")
                message = str(failure.get("message") or reason)
                errors[name] = f"{type(exc).__name__}: {message}"
                if reason in {"invalid_token", "forbidden"}:
                    if hasattr(ingress, "permanent_failure_reason"):
                        ingress.permanent_failure_reason = reason

        async with self.connector_lock:
            app._connector_activation_pending = True
            try:
                app.startup_manager.reconcile_connector_status(pending=True, publish=False)
                # Worker-local outbound connectors are granted independently of
                # topology publication. The RPC only starts the selected
                # Worker's own connector task and never gates local readiness.
                activate_workers = getattr(
                    app.function_workers, "activate_worker_connectors", None
                )
                if callable(activate_workers):
                    activate_workers()
                await asyncio.gather(
                    *(
                        activate_ingress(name, ingress)
                        for name, ingress in app.function_workers._telegram_ingress.items()
                    )
                )
                try:
                    _, whatsapp = app._load_whatsapp_cfg()
                    if whatsapp.get("enabled") and app.whatsapp is None:
                        ok, message = await app.start_whatsapp_transport(
                            persist_enabled=False
                        )
                        if not ok:
                            errors["whatsapp"] = message
                except Exception as exc:
                    errors["whatsapp"] = str(exc)
            finally:
                app._connector_activation_pending = False
            app.startup_manager.reconcile_connector_status(errors)
        return errors

    @timed("shared.commit")
    async def commit(self):
        if self.onboarding_done:
            await self.peer.emit("application.stopped", {})
            asyncio.get_running_loop().call_later(0.1, self.stopping.set)
            return {"exit_requested": True}
        app = self.app
        if self.task is None or self.task.done():
            raise RuntimeError("shared Functions are not active")
        app._handoff_draining = False
        app._shared_committed = True
        app._shared_replacement_continuity = bool(
            getattr(app, "_shared_replacement_candidate", False)
        )
        app._shared_replacement_candidate = False
        app.shared_adopted_at = datetime.now().astimezone().isoformat()
        schedule_topology = getattr(app.function_workers, "schedule_topology", None)
        if callable(schedule_topology):
            schedule_topology()
        if app.api_gateway:
            app.api_gateway._accepting_requests = True
        # Checkpoint before opening external connectors: recovery must know the
        # exact installed set even if a connector crashes during activation.
        runtime_handoff.persist(app)
        # Local activation is already verified. External network initialization
        # must never hold Core's commit RPC or the lifecycle completion receipt.
        app._connector_activation_pending = True
        app.startup_manager.reconcile_connector_status(pending=True, publish=False)
        if self.connector_task is None or self.connector_task.done():
            self.connector_task = asyncio.create_task(
                self._start_committed_connectors(), name="connector-activation"
            )
        # Opt-in local model warm-up: off by default, background, best effort.
        if self._warmup_task is None or self._warmup_task.done():
            self._warmup_task = asyncio.create_task(
                self._maybe_warm_local_models(), name="local-model-warmup"
            )
        errors = dict(app.startup_status.get("connector_errors") or {})
        # Starting an ingress schedules its own connection/retry loop. A clean
        # activation call is not evidence of a successful poll; use the health
        # owner's reconciled state for the commit receipt as well.
        return {
            "committed": True,
            "degraded": bool(errors or app.startup_status.get("degraded") or app._connector_activation_pending),
            "connector_errors": errors,
        }

    async def _maybe_warm_local_models(self):
        """Warm the local HLI model when the owner turned /localmodelwarmup on.

        Strictly best effort: any failure is logged and recorded, never raised
        into the commit or connector path.
        """
        try:
            from orchestrator import local_model_warmup
            from orchestrator.connector_delivery_preferences import (
                get_instance_preference,
            )

            app = self.app
            bridge_home = getattr(getattr(app, "global_cfg", None), "bridge_home", None)
            if bridge_home is None:
                return
            enabled = get_instance_preference(
                bridge_home,
                "localmodelwarmup",
                "enabled",
                default=local_model_warmup.DEFAULT_ENABLED,
            )
            if not enabled:
                return
            task = local_model_warmup.schedule_instance_warmup(
                bridge_home, app.runtimes
            )
            if task is not None:
                await task
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning(
                "Local model warm-up skipped after startup failure", exc_info=True
            )

    async def _start_committed_connectors(self):
        try:
            await self._activate_connectors()
            runtime_handoff.persist(self.app)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Preserve local availability and let the normal retry owner recover.
            import logging
            logging.getLogger("BridgeU.Orchestrator").exception(
                "Committed connector activation failed; local services remain online")

    @staticmethod
    def _shared_drain_blockers(app):
        gateway = getattr(app, "api_gateway", None)
        monitor_tasks = getattr(
            getattr(app, "background_job_manager", None),
            "_monitor_tasks",
            {},
        )
        api = getattr(app, "workbench_api", None)
        media_calls = 0
        for service in (
            getattr(api, "call_service", None),
            getattr(api, "live_voice_manager", None),
        ):
            if service is None:
                continue
            try:
                media_calls += int(service.active_call_count() or 0)
            except Exception:
                # An optional service that cannot report its calls is a local
                # defect. The retired process tears it down with the rest of
                # its work, so this must not veto the replacement.
                LOGGER.warning(
                    "Optional media service could not report active calls",
                    exc_info=True,
                )
        return {
            "media_calls": media_calls,
            "backend_requests": max(
                0, int(getattr(app, "_handoff_requests", 0) or 0)
            ),
            "gateway_requests": len(
                getattr(gateway, "_active_requests", {}) or {}
            ),
            "background_jobs": sum(
                1 for task in monitor_tasks.values() if not task.done()
            ),
        }

    @classmethod
    def _require_shared_drain_idle(cls, app):
        blockers = cls._shared_drain_blockers(app)
        if any(blockers.values()):
            detail = ", ".join(
                f"{name}={count}" for name, count in blockers.items() if count
            )
            raise RuntimeError(f"shared Functions are busy ({detail})")

    async def quiesce(self):
        app = self.app
        if (
            self.task is None
            or self.task.done()
            or app._restart_request is not None
            or getattr(getattr(app, "reboot_manager", None), "active_operation", None)
            or any(not task.done() for task in app._startup_tasks.values())
        ):
            raise RuntimeError("shared Functions cannot drain in this lifecycle phase")
        self._require_shared_drain_idle(app)
        app._handoff_draining = True
        if self.connector_task is not None:
            self.connector_task.cancel()
            await asyncio.gather(self.connector_task, return_exceptions=True)
        try:
            # Stop new external intake, retain in-flight work until it completes.
            if app.whatsapp is not None:
                try:
                    ok, message = await app.stop_whatsapp_transport(
                        persist_enabled=False
                    )
                except Exception as exc:
                    ok, message = False, f"{type(exc).__name__}: {exc}"
                if not ok:
                    LOGGER.warning(
                        "Optional WhatsApp transport did not stop during "
                        "quiesce: %s",
                        message,
                    )
                self.whatsapp_paused = True
            gateway = app.api_gateway
            if gateway:
                gateway._accepting_requests = False
            self.ingress = []
            ingresses = list(app.function_workers._telegram_ingress.values())
            pauses = await asyncio.gather(
                *(self._pause_ingress(ingress) for ingress in ingresses),
                return_exceptions=True,
            )
            for ingress, result in zip(ingresses, pauses, strict=True):
                if isinstance(result, BaseException):
                    LOGGER.warning(
                        "Telegram intake did not drain; continuing: %s",
                        result,
                    )
                else:
                    self.ingress.append(ingress)
            # Side-effecting requests and background jobs are an admission
            # condition, not work to wait on after external intake is closed.
            self._require_shared_drain_idle(app)
            # Record what served BEFORE draining. Draining leaves every Worker
            # DRAINING/QUIESCED on purpose, so probing readiness afterwards
            # could not tell an Agent that never served from one we just paused.
            baseline = runtime_handoff.live_agent_names(
                app, self._startup_agent_states(app)
            )
            await self._quiesce_runtimes(app)
            self._require_shared_drain_idle(app)
            handoff = runtime_handoff.snapshot(app)
            # Only what actually served decides whether the candidate came back.
            # The Agents list stays the retry set instead, so a Worker that was
            # already offline keeps its slot in the next recovery checkpoint
            # rather than disappearing because of one replacement.
            handoff["serving_agents"] = sorted(baseline)
            return handoff
        except BaseException:
            await self.resume()
            raise

    @staticmethod
    def _startup_agent_states(app) -> dict:
        """The last startup verdict per Agent, as a readiness input."""

        status = getattr(app, "startup_status", None) or {}
        return dict(status.get("agent_states") or {})

    @staticmethod
    async def _pause_ingress(ingress):
        return await asyncio.wait_for(
            ingress.pause(), timeout=INGRESS_PAUSE_TIMEOUT_SECONDS
        )

    async def _quiesce_runtimes(self, app):
        """Drain every Worker concurrently; one stalled Worker only warns."""

        async def quiesce_one(handle):
            old = await handle.begin_cutover()
            self.quiesced.append((handle, old))
            await old.call(
                "worker.quiesce",
                {"timeout": 120},
                timeout=WORKER_QUIESCE_CALL_TIMEOUT_SECONDS,
            )

        handles = list(app.runtimes)
        results = await asyncio.gather(
            *(
                asyncio.wait_for(
                    quiesce_one(handle), timeout=WORKER_QUIESCE_DEADLINE_SECONDS
                )
                for handle in handles
            ),
            return_exceptions=True,
        )
        for handle, result in zip(handles, results, strict=True):
            if isinstance(result, BaseException):
                LOGGER.warning(
                    "Worker %s did not quiesce; replacement continues "
                    "without it: %s",
                    getattr(handle, "name", "?"),
                    result,
                )

    async def resume(self):
        failures = []
        for handle, old in self.quiesced:
            try:
                status = await old.call("worker.ping", timeout=10)
                if status.get("phase") in {"DRAINING", "QUIESCED"}:
                    await old.call("worker.resume", timeout=30)
            except Exception as exc:
                failures.append(str(exc))
            finally:
                await handle.abort_cutover()
        self.quiesced.clear()
        for ingress in self.ingress:
            ingress.drop_pending_on_start = False
        self.ingress.clear()
        if self.app:
            if self.whatsapp_paused:
                self.whatsapp_paused = False
            self.app._handoff_draining = False
            if self.app.api_gateway:
                self.app.api_gateway._accepting_requests = True
            await self.commit()
        return {"resumed": not failures, "errors": failures}

    async def settle_committed_reboots(self, *, timeout: float) -> dict[str, Any]:
        """Let a committed cutover finish before this host closes the loop.

        The reboot tail runs on its own task so a caller cancellation cannot
        drop it, but closing the event loop would cancel it anyway: the new
        generation is already published while the connector hand-over and the
        Worker retirement are still owed. The exit path settles it here, while
        the loop and the IPC pipe are still up, and reports a bounded miss.
        """
        manager = getattr(self.app, "reboot_manager", None) if self.app else None
        drain = getattr(manager, "drain_committed_finishes", None)
        if not callable(drain):
            return {"pending": 0, "finished": 0, "timed_out": False}
        try:
            return await drain(timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - exit must not hang on a bad tail
            LOGGER.exception("Committed cutover tail could not be settled")
            return {
                "pending": 0,
                "finished": 0,
                "timed_out": True,
                "error": type(exc).__name__,
            }

    async def stop(self):
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop_within_budget())
        return await asyncio.shield(self._stop_task)

    async def _stop_within_budget(self):
        clock = asyncio.get_running_loop().time
        deadline = clock() + FUNCTIONS_STOP_TIMEOUT_SECONDS

        def remaining():
            return max(0.0, deadline - clock())

        self.committed_finish_settlement = await self.settle_committed_reboots(
            timeout=remaining()
        )
        if self.connector_task is not None:
            self.connector_task.cancel()
            await asyncio.wait((self.connector_task,), timeout=remaining())
            if self.connector_task.done() and not self.connector_task.cancelled():
                self.connector_task.exception()
        if self.task is not None and not self.task.done():
            self.app.request_shutdown(reason="shared-functions-stop", source="kernel")
            done, _ = await asyncio.wait((self.task,), timeout=remaining())
            if done and not self.task.cancelled():
                self.task.result()
        pending = [name for name, task in (
            ("connector", self.connector_task), ("application", self.task)
        ) if task is not None and not task.done()]
        if pending:
            LOGGER.warning("Shared Functions shutdown deadline reached: %s", ", ".join(pending))
        self.stopping.set()
        return {"stopped": not pending}

    async def request(self, method, params):
        if method == "prepare":
            return await self.prepare()
        if method == "activate":
            return await self.activate(params.get("handoff"))
        if method == "commit":
            return await self.commit()
        if method == "quiesce":
            return await self.quiesce()
        if method == "resume":
            return await self.resume()
        if method == "stop":
            return await self.stop()
        raise ValueError(f"unsupported process operation: {method}")


async def serve(connection, bootstrap):
    peer = JsonConnectionPeer(connection, label="kernel")
    host = RuntimeAppHost(peer, bootstrap)
    peer.request_handler = host.request
    peer.start()
    try:
        while not peer.is_closed:
            if host._stop_task is not None:
                # Core closes the pipe after it receives the stop reply. Keep
                # the dispatch task alive until that handoff is complete.
                await peer.wait_closed()
                break
            if host.stopping.is_set():
                break
            if host.task is not None and host.task.done():
                await host.task
                await peer.emit("application.stopped", {})
                break
            await asyncio.sleep(0.1)
    finally:
        try:
            await host.stop()
        finally:
            await peer.close()
# HASHI-Fingerprint: hfp_b54b525a9fcd48a6ac589aace91654ac
